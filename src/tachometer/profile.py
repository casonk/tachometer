from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

try:
    import tomllib as _tomllib
except ModuleNotFoundError:
    try:
        import tomli as _tomllib  # type: ignore[no-redef]
    except ModuleNotFoundError:
        _tomllib = None  # type: ignore[assignment]

from .model import ResourceSnapshot

try:
    import psutil as _psutil  # type: ignore[import-not-found]

    _PSUTIL_AVAILABLE = True
except ImportError:
    _psutil = None  # type: ignore[assignment]
    _PSUTIL_AVAILABLE = False

# `resource` is a Unix-only stdlib module: it does not exist on Windows at all.
# Importing it unconditionally made the whole package unimportable there, so
# `import tachometer` failed before any profiling was attempted.
#
# psutil already supplies richer per-process metrics and does support Windows,
# so rusage is only the fallback path when psutil is absent. On Windows without
# psutil there is no source for these numbers, and the fields are reported as
# None rather than guessed at.
try:
    import resource as _resource

    _RESOURCE_AVAILABLE = True
except ImportError:
    _resource = None  # type: ignore[assignment]
    _RESOURCE_AVAILABLE = False


def _getrusage_children() -> Any | None:
    """Child-process rusage, or None where the platform has no `resource`."""
    if not _RESOURCE_AVAILABLE or _resource is None:
        return None
    return _resource.getrusage(_resource.RUSAGE_CHILDREN)


SKIP_DIR_NAMES = {
    ".git",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".tachometer",
    "build",
    "dist",
    "node_modules",
}

_ARTEFACT_DIR_NAMES = frozenset({"dist", "build", ".eggs"})

_SOURCE_EXTENSIONS = frozenset(
    {
        ".py",
        ".sh",
        ".bash",
        ".zsh",
        ".fish",
        ".js",
        ".mjs",
        ".cjs",
        ".jsx",
        ".ts",
        ".tsx",
        ".go",
        ".rs",
        ".rb",
        ".java",
        ".c",
        ".cc",
        ".cpp",
        ".cxx",
        ".h",
        ".hpp",
        ".cs",
        ".kt",
        ".swift",
        ".lua",
    }
)
_DOC_EXTENSIONS = frozenset({".md", ".rst", ".adoc", ".asciidoc", ".txt"})
_CONFIG_EXTENSIONS = frozenset(
    {
        ".toml",
        ".yaml",
        ".yml",
        ".ini",
        ".cfg",
        ".conf",
        ".json",
    }
)
_CONFIG_EXACT_NAMES = frozenset({"Dockerfile", "Makefile", "Pipfile"})
_SKIP_EXTENSIONS = frozenset({".lock", ".pyc", ".pyo", ".whl", ".egg"})
_MAX_LINECOUNT_BYTES = 512 * 1024  # skip files larger than 512 KB
_RAPL_ENERGY_PATH = Path("/sys/class/powercap/intel-rapl/intel-rapl:0/energy_uj")


def _read_uptime() -> float | None:
    try:
        return float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
    except Exception:
        return None


def _read_process_count() -> int | None:
    try:
        return sum(1 for e in Path("/proc").iterdir() if e.name.isdigit())
    except Exception:
        return None


# Thermal zone types that report the CPU package. Anything else (the ACPI
# board zone, a wifi card, a battery) is not the CPU, whatever its index.
_CPU_THERMAL_ZONE_TYPES = ("x86_pkg_temp", "cpu-thermal", "cpu_thermal", "soc-thermal")
# hwmon driver names whose temp1 is the CPU package or die temperature.
_CPU_HWMON_NAMES = ("coretemp", "k10temp", "zenpower", "cpu_thermal")


def _read_millidegrees(path: Path) -> float | None:
    with contextlib.suppress(Exception):
        return int(path.read_text(encoding="utf-8").strip()) / 1000.0
    return None


def _read_cpu_temp(sys_class: Path = Path("/sys/class")) -> float | None:
    """CPU package temperature in Celsius, or None when no CPU sensor is found.

    A thermal zone is used only when its type names the CPU. The previous
    implementation returned the first zone that had a temperature, which on
    many desktops is `acpitz`: a board sensor that sits near room temperature
    while the processor is at its limit. An unrelated reading presented as the
    CPU temperature is worse than no reading, so there is no positional
    fallback.
    """
    with contextlib.suppress(Exception):
        for zone in sorted((sys_class / "thermal").glob("thermal_zone*")):
            zone_type = ""
            with contextlib.suppress(Exception):
                zone_type = (zone / "type").read_text(encoding="utf-8").strip()
            if zone_type in _CPU_THERMAL_ZONE_TYPES:
                temp = _read_millidegrees(zone / "temp")
                if temp is not None:
                    return temp
    with contextlib.suppress(Exception):
        for chip in sorted((sys_class / "hwmon").glob("hwmon*")):
            name = ""
            with contextlib.suppress(Exception):
                name = (chip / "name").read_text(encoding="utf-8").strip()
            if name in _CPU_HWMON_NAMES:
                temp = _read_millidegrees(chip / "temp1_input")
                if temp is not None:
                    return temp
    return None


def _read_fan_rpm_max() -> int | None:
    hwmon = Path("/sys/class/hwmon")
    if not hwmon.exists():
        return None
    max_rpm: int | None = None
    with contextlib.suppress(Exception):
        for zone in hwmon.iterdir():
            for fan_file in zone.glob("fan*_input"):
                with contextlib.suppress(Exception):
                    rpm = int(fan_file.read_text(encoding="utf-8").strip())
                    if max_rpm is None or rpm > max_rpm:
                        max_rpm = rpm
    return max_rpm


def _read_rapl_energy_uj() -> int | None:
    try:
        return int(_RAPL_ENERGY_PATH.read_text(encoding="utf-8").strip())
    except Exception:
        return None


def _count_deps(root: Path) -> int | None:
    count = 0
    found = False
    for req_file in root.glob("requirements*.txt"):
        found = True
        with contextlib.suppress(OSError):
            for line in req_file.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and not line.startswith("-"):
                    count += 1
    pyproject = root / "pyproject.toml"
    if pyproject.exists() and _tomllib is not None:
        found = True
        with contextlib.suppress(Exception):
            data = _tomllib.loads(pyproject.read_text(encoding="utf-8"))
            proj = data.get("project", {})
            count += len(proj.get("dependencies", []))
            for extras in proj.get("optional-dependencies", {}).values():
                count += len(extras)
    return count if found else None


def _artefact_size(root: Path) -> int:
    total = 0
    with contextlib.suppress(OSError):
        for entry in root.iterdir():
            if not entry.is_dir():
                continue
            if entry.name in _ARTEFACT_DIR_NAMES or entry.name.endswith(".egg-info"):
                for art_root, _, art_files in os.walk(entry):
                    for fname in art_files:
                        with contextlib.suppress(OSError):
                            total += (Path(art_root) / fname).stat().st_size
    return total


def _read_meminfo() -> dict[str, int]:
    out: dict[str, int] = {}
    meminfo = Path("/proc/meminfo")
    if not meminfo.exists():
        return out
    for line in meminfo.read_text(encoding="utf-8").splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        parts = value.strip().split()
        if not parts:
            continue
        with contextlib.suppress(ValueError):
            out[key] = int(parts[0]) * 1024
    return out


def _cpu_percent_sample(sample_seconds: float = 0.25) -> float | None:
    stat = Path("/proc/stat")
    if not stat.exists():
        return None

    def read_cpu() -> tuple[int, int]:
        line = stat.read_text(encoding="utf-8").splitlines()[0]
        parts = [int(piece) for piece in line.split()[1:]]
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
        total = sum(parts)
        return idle, total

    idle1, total1 = read_cpu()
    time.sleep(sample_seconds)
    idle2, total2 = read_cpu()
    delta_total = total2 - total1
    delta_idle = idle2 - idle1
    if delta_total <= 0:
        return None
    return round(100.0 * (1 - delta_idle / delta_total), 2)


def _gpu_snapshot() -> dict[str, Any]:
    if shutil.which("nvidia-smi") is None:
        return {"gpu_detected": False}
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,fan.speed",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return {"gpu_detected": True}
        first = proc.stdout.strip().splitlines()[0]
        name, util, mem_used, mem_total, temp, fan = [
            value.strip() for value in first.split(",", 5)
        ]
        result: dict[str, Any] = {
            "gpu_detected": True,
            "gpu_name": name,
            "gpu_util_percent": float(util),
            "gpu_mem_used_mb": float(mem_used),
            "gpu_mem_total_mb": float(mem_total),
        }
        with contextlib.suppress(ValueError):
            result["gpu_temp_celsius"] = float(temp)
        with contextlib.suppress(ValueError):
            result["gpu_fan_pct"] = float(fan)
        return result
    except Exception:
        return {"gpu_detected": True}


def _monitor_process(
    pid: int,
    samples: list[dict[str, float]],
    stop: threading.Event,
    interval: float = 0.25,
) -> None:
    """Background thread: sample CPU and RSS of a process tree via psutil.

    cpu_percent values are normalised by logical CPU count so they represent
    0–100 % of total system capacity rather than per-core percentages.
    """
    if not _PSUTIL_AVAILABLE or _psutil is None:
        return
    cpu_count = _psutil.cpu_count(logical=True) or 1
    try:
        parent = _psutil.Process(pid)
        # Primer call — establishes cpu_percent baseline; always returns 0.0, discard.
        parent.cpu_percent(interval=None)
        for child in parent.children(recursive=True):
            with contextlib.suppress(_psutil.NoSuchProcess, _psutil.AccessDenied):
                child.cpu_percent(interval=None)
        while True:
            # stop.wait is interruptible; returns True when stop fires, False on timeout.
            stop_fired = stop.wait(interval)
            # Always collect one sample — this guarantees data for short-lived processes.
            try:
                procs = [parent] + parent.children(recursive=True)
                live = [p for p in procs if p.is_running()]
                raw_cpu = sum(p.cpu_percent(interval=None) for p in live)
                cpu = raw_cpu / cpu_count  # normalise to 0–100 % of total capacity
                rss = sum(p.memory_info().rss for p in live)
                threads = sum(p.num_threads() for p in live)
                vol_ctx = invol_ctx = 0
                for _p in live:
                    with contextlib.suppress(_psutil.NoSuchProcess, _psutil.AccessDenied):
                        _cs = _p.num_ctx_switches()
                        vol_ctx += _cs.voluntary
                        invol_ctx += _cs.involuntary
                samples.append(
                    {
                        "cpu_percent": cpu,
                        "memory_rss_bytes": rss,
                        "thread_count": threads,
                        "voluntary_ctx_switches": vol_ctx,
                        "involuntary_ctx_switches": invol_ctx,
                    }
                )
            except (_psutil.NoSuchProcess, _psutil.AccessDenied):
                break
            if stop_fired:
                break
    except (_psutil.NoSuchProcess, _psutil.AccessDenied):
        pass


def _git_metrics(repo_root: Path) -> dict[str, int | None]:
    if shutil.which("git") is None:
        return {}

    def run_git(*args: str) -> list[str] | None:
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_root), *args],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except Exception:
            return None
        if proc.returncode != 0:
            return None
        return [line for line in proc.stdout.splitlines() if line.strip()]

    tracked = run_git("ls-files")
    non_ignored = run_git("ls-files", "--cached", "--others", "--exclude-standard")
    status_lines = run_git("status", "--short", "--untracked-files=all")
    if tracked is None and status_lines is None:
        return {}

    dirty_count = None
    untracked_count = None
    if status_lines is not None:
        dirty_count = 0
        untracked_count = 0
        for line in status_lines:
            if line.startswith("?? "):
                untracked_count += 1
            else:
                dirty_count += 1

    def _sum_sizes(paths: list[str] | None) -> int | None:
        if paths is None:
            return None
        total = 0
        for rel in paths:
            with contextlib.suppress(OSError):
                total += (repo_root / rel).stat().st_size
        return total

    commit_count = None
    _commits = run_git("rev-list", "--count", "HEAD")
    if _commits:
        with contextlib.suppress(ValueError):
            commit_count = int(_commits[0])

    return {
        "git_tracked_file_count": len(tracked) if tracked is not None else None,
        "git_dirty_file_count": dirty_count,
        "git_untracked_file_count": untracked_count,
        "git_tracked_size_bytes": _sum_sizes(tracked),
        "git_non_ignored_size_bytes": _sum_sizes(non_ignored),
        "git_commit_count": commit_count,
    }


def _count_lines(root: Path) -> dict[str, int]:
    source = doc = config = 0
    for walk_root, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIR_NAMES]
        for fname in filenames:
            suffix = Path(fname).suffix.lower()
            if suffix in _SKIP_EXTENSIONS or fname.endswith(".lock"):
                continue
            if suffix in _SOURCE_EXTENSIONS:
                cat = "source"
            elif suffix in _DOC_EXTENSIONS:
                cat = "doc"
            elif suffix in _CONFIG_EXTENSIONS or fname in _CONFIG_EXACT_NAMES:
                cat = "config"
            else:
                continue
            fpath = Path(walk_root) / fname
            with contextlib.suppress(OSError):
                if fpath.stat().st_size > _MAX_LINECOUNT_BYTES:
                    continue
            with contextlib.suppress(OSError, UnicodeDecodeError):
                n = len(fpath.read_text(encoding="utf-8", errors="ignore").splitlines())
                if cat == "source":
                    source += n
                elif cat == "doc":
                    doc += n
                else:
                    config += n
    return {"source_lines": source, "doc_lines": doc, "config_lines": config}


def _repo_metrics(repo_root: str | Path | None) -> dict[str, Any]:
    if repo_root is None:
        return {}
    root = Path(repo_root).resolve()
    if not root.exists():
        return {"repo_root": str(root)}

    file_count = 0
    dir_count = 0
    total_size = 0
    for walk_root, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in SKIP_DIR_NAMES]
        dir_count += len(dirnames)
        for filename in filenames:
            file_count += 1
            path = Path(walk_root) / filename
            with contextlib.suppress(OSError):
                total_size += path.stat().st_size

    metrics: dict[str, Any] = {
        "repo_root": str(root),
        "repo_file_count": file_count,
        "repo_dir_count": dir_count,
        "repo_size_bytes": total_size,
        "dep_count": _count_deps(root),
        "artefact_size_bytes": _artefact_size(root),
    }
    metrics.update(_git_metrics(root))
    metrics.update(_count_lines(root))
    return metrics


def collect_resource_snapshot(
    path: str | Path = "/", repo_root: str | Path | None = None
) -> ResourceSnapshot:
    mem = _read_meminfo()
    disk = shutil.disk_usage(path)
    load1, load5, load15 = (None, None, None)
    with contextlib.suppress(Exception):
        load1, load5, load15 = os.getloadavg()

    _swap_total = mem.get("SwapTotal")
    _swap_free = mem.get("SwapFree")
    base = {
        "timestamp": time.time(),
        "cpu_percent": _cpu_percent_sample(),
        "loadavg_1m": load1,
        "loadavg_5m": load5,
        "loadavg_15m": load15,
        "memory_total_bytes": mem.get("MemTotal"),
        "memory_available_bytes": mem.get("MemAvailable"),
        "memory_used_bytes": (
            (mem.get("MemTotal", 0) - mem.get("MemAvailable", 0)) if mem else None
        ),
        "swap_total_bytes": _swap_total,
        "swap_used_bytes": (
            (_swap_total - _swap_free) if (_swap_total and _swap_free is not None) else None
        ),
        "disk_total_bytes": disk.total,
        "disk_used_bytes": disk.used,
        "disk_free_bytes": disk.free,
    }
    if _PSUTIL_AVAILABLE:
        with contextlib.suppress(Exception):
            _io = _psutil.disk_io_counters()
            if _io:
                base["disk_io_read_bytes"] = _io.read_bytes
                base["disk_io_write_bytes"] = _io.write_bytes
        with contextlib.suppress(Exception):
            _net = _psutil.net_io_counters()
            if _net:
                base["net_sent_bytes"] = _net.bytes_sent
                base["net_recv_bytes"] = _net.bytes_recv
        with contextlib.suppress(Exception):
            base["cpu_count"] = _psutil.cpu_count(logical=True)
    else:
        with contextlib.suppress(Exception):
            base["cpu_count"] = os.cpu_count()
    base.update(_gpu_snapshot())
    base.update(_repo_metrics(repo_root))
    base["uptime_seconds"] = _read_uptime()
    base["process_count"] = _read_process_count()
    base["cpu_temp_celsius"] = _read_cpu_temp()
    base["fan_rpm_max"] = _read_fan_rpm_max()
    with contextlib.suppress(Exception):
        base["hostname"] = socket.gethostname()
    return ResourceSnapshot(**base)


def collect_host_resource_snapshot(path: str | Path = "/") -> ResourceSnapshot:
    return collect_resource_snapshot(path=path, repo_root=None)


def collect_repo_resource_snapshot(
    *, path: str | Path = "/", repo_root: str | Path
) -> ResourceSnapshot:
    return collect_resource_snapshot(path=path, repo_root=repo_root)


def _load_profile_document(profile_path: Path) -> dict[str, Any]:
    if not profile_path.exists():
        return {"samples": [], "runs": []}
    data = json.loads(profile_path.read_text(encoding="utf-8"))
    data.setdefault("samples", [])
    data.setdefault("runs", [])
    return data


_read_cache: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}
_read_cache_lock = threading.Lock()


def _read_profile_document(profile_path: Path) -> dict[str, Any]:
    """Read-only view of a profile, re-parsed only when its mtime or size changes.

    The dashboard summarises ~45 profiles per page load, and parsing them was most of its ~100 ms.
    The result is shared: callers must not modify it (writers use ``_load_profile_document``).
    """
    try:
        info = profile_path.stat()
    except OSError:
        return {"samples": [], "runs": []}
    signature = (info.st_mtime_ns, info.st_size)
    key = str(profile_path)
    with _read_cache_lock:
        cached = _read_cache.get(key)
    if cached and cached[0] == signature:
        return cached[1]
    data = _load_profile_document(profile_path)
    with _read_cache_lock:
        _read_cache[key] = (signature, data)
    return data


def append_profile_sample(
    profile_path: str | Path,
    payload: dict[str, Any],
    *,
    repo_metadata: dict[str, Any] | None = None,
) -> None:
    profile_path = Path(profile_path)
    profile_path.parent.mkdir(parents=True, exist_ok=True)
    data = _load_profile_document(profile_path)
    if repo_metadata and "repo" not in data:
        data["repo"] = repo_metadata
    data["samples"].append(payload)
    profile_path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def append_run_record(
    profile_path: str | Path,
    payload: dict[str, Any],
    *,
    repo_metadata: dict[str, Any] | None = None,
) -> None:
    profile_path = Path(profile_path)
    profile_path.parent.mkdir(parents=True, exist_ok=True)
    data = _load_profile_document(profile_path)
    if repo_metadata and "repo" not in data:
        data["repo"] = repo_metadata
    data["runs"].append(payload)
    profile_path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def prune_profile_by_age(
    profile_path: str | Path,
    *,
    sample_days: int = 365,
    run_days: int = 365,
) -> None:
    """Remove samples and run records older than the given thresholds and rewrite."""
    profile_path = Path(profile_path)
    if not profile_path.exists():
        return
    data = _load_profile_document(profile_path)
    cutoff_samples = time.time() - sample_days * 86400
    cutoff_runs = time.time() - run_days * 86400

    before_s = len(data["samples"])
    data["samples"] = [s for s in data["samples"] if (s.get("timestamp") or 0) >= cutoff_samples]
    before_r = len(data["runs"])
    data["runs"] = [
        r for r in data["runs"] if (r.get("started_at") or r.get("timestamp") or 0) >= cutoff_runs
    ]
    if len(data["samples"]) != before_s or len(data["runs"]) != before_r:
        profile_path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _avg(samples: list[dict[str, Any]], key: str) -> float | None:
    values = [sample.get(key) for sample in samples if isinstance(sample.get(key), int | float)]
    return round(sum(values) / len(values), 3) if values else None


def _max(samples: list[dict[str, Any]], key: str) -> float | None:
    values = [sample.get(key) for sample in samples if isinstance(sample.get(key), int | float)]
    return max(values, default=None)


def _latest_numeric(samples: list[dict[str, Any]], key: str) -> int | float | None:
    for sample in reversed(samples):
        value = sample.get(key)
        if isinstance(value, int | float):
            return value
    return None


def summarize_samples(profile_path: str | Path) -> dict[str, Any]:
    profile_path = Path(profile_path)
    if not profile_path.exists():
        return {"sample_count": 0}

    data = _read_profile_document(profile_path)
    samples = data.get("samples", [])
    if not samples:
        return {"sample_count": 0}

    return {
        "sample_count": len(samples),
        "avg_cpu_percent": _avg(samples, "cpu_percent"),
        "avg_loadavg_1m": _avg(samples, "loadavg_1m"),
        "avg_memory_used_bytes": _avg(samples, "memory_used_bytes"),
        "avg_swap_used_bytes": _avg(samples, "swap_used_bytes"),
        "avg_disk_used_bytes": _avg(samples, "disk_used_bytes"),
        "avg_gpu_util_percent": _avg(samples, "gpu_util_percent"),
        "avg_gpu_mem_used_mb": _avg(samples, "gpu_mem_used_mb"),
        "avg_gpu_temp_celsius": _avg(samples, "gpu_temp_celsius"),
        "avg_gpu_fan_pct": _avg(samples, "gpu_fan_pct"),
        "avg_fan_rpm_max": _avg(samples, "fan_rpm_max"),
        "avg_repo_size_bytes": _avg(samples, "repo_size_bytes"),
        "max_cpu_percent": _max(samples, "cpu_percent"),
        "max_gpu_util_percent": _max(samples, "gpu_util_percent"),
        "latest_memory_total_bytes": _latest_numeric(samples, "memory_total_bytes"),
        "latest_swap_total_bytes": _latest_numeric(samples, "swap_total_bytes"),
        "latest_disk_total_bytes": _latest_numeric(samples, "disk_total_bytes"),
        "latest_gpu_mem_total_mb": _latest_numeric(samples, "gpu_mem_total_mb"),
        "latest_cpu_count": _latest_numeric(samples, "cpu_count"),
        "latest_repo_size_bytes": _latest_numeric(samples, "repo_size_bytes"),
        "latest_repo_file_count": _latest_numeric(samples, "repo_file_count"),
        "latest_repo_dir_count": _latest_numeric(samples, "repo_dir_count"),
        "latest_git_tracked_file_count": _latest_numeric(samples, "git_tracked_file_count"),
        "latest_git_dirty_file_count": _latest_numeric(samples, "git_dirty_file_count"),
        "latest_git_untracked_file_count": _latest_numeric(samples, "git_untracked_file_count"),
        "latest_git_tracked_size_bytes": _latest_numeric(samples, "git_tracked_size_bytes"),
        "latest_git_non_ignored_size_bytes": _latest_numeric(samples, "git_non_ignored_size_bytes"),
        "latest_git_commit_count": _latest_numeric(samples, "git_commit_count"),
        "latest_dep_count": _latest_numeric(samples, "dep_count"),
        "latest_artefact_size_bytes": _latest_numeric(samples, "artefact_size_bytes"),
        "latest_source_lines": _latest_numeric(samples, "source_lines"),
        "latest_doc_lines": _latest_numeric(samples, "doc_lines"),
        "latest_config_lines": _latest_numeric(samples, "config_lines"),
        "latest_uptime_seconds": _latest_numeric(samples, "uptime_seconds"),
        "latest_process_count": _latest_numeric(samples, "process_count"),
        "latest_cpu_temp_celsius": _latest_numeric(samples, "cpu_temp_celsius"),
        "latest_hostname": next(
            (s.get("hostname") for s in reversed(samples) if s.get("hostname")), None
        ),
        "latest_sample_at": samples[-1].get("timestamp") if samples else None,
    }


def write_summary(summary_path: str | Path, summary: dict[str, Any]) -> None:
    summary_path = Path(summary_path)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")


def _delta_pairs(samples: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Post-minus-pre changes for each matched pre/post sample pair, oldest first."""
    pending_pre: dict[str, dict[str, Any]] = {}
    deltas: list[dict[str, Any]] = []
    for sample in samples:
        name = sample.get("name", "")
        phase = sample.get("phase", "")
        if phase == "pre":
            pending_pre[name] = sample
        elif phase == "post" and name in pending_pre:
            pre = pending_pre.pop(name)
            delta: dict[str, Any] = {}
            for key in (
                "cpu_percent",
                "memory_used_bytes",
                "gpu_util_percent",
                "disk_io_read_bytes",
                "disk_io_write_bytes",
                "net_recv_bytes",
                "net_sent_bytes",
            ):
                pv, sv = pre.get(key), sample.get(key)
                if isinstance(pv, int | float) and isinstance(sv, int | float):
                    delta[key] = sv - pv
            if delta:
                deltas.append(delta)
    return deltas


_LIGHT_WINDOW = 5  # number of most-recent readings a stoplight remembers


def recent_readings(
    profile_path: str | Path, view: str, limit: int = _LIGHT_WINDOW
) -> list[dict[str, Any]]:
    """The last readings of one view, oldest first, each shaped like that view's summary.

    Feeding one to the view's evaluate function gives the lights for that reading
    alone, so a light that moves between colours is not averaged away.
    """
    profile_path = Path(profile_path)
    if not profile_path.exists():
        return []
    data = _read_profile_document(profile_path)

    if view == "process":
        readings = []
        for run in [r for r in data.get("runs", []) if "proc_avg_cpu_percent" in r][-limit:]:
            readings.append(
                {
                    "avg_proc_cpu_percent": run.get("proc_avg_cpu_percent"),
                    "avg_proc_peak_cpu_percent": run.get("proc_peak_cpu_percent"),
                    "avg_proc_memory_rss_bytes": run.get("proc_avg_memory_rss_bytes"),
                    "avg_proc_peak_memory_rss_bytes": run.get("proc_peak_memory_rss_bytes"),
                    "avg_runtime_seconds": run.get("runtime_seconds"),
                    "avg_proc_peak_thread_count": run.get("proc_peak_thread_count"),
                    "avg_proc_major_faults": run.get("proc_major_faults"),
                    "avg_proc_involuntary_ctx_switches": run.get("proc_involuntary_ctx_switches"),
                    "fail_count": int(run.get("returncode", 0) != 0),
                }
            )
        return readings

    samples = data.get("samples", [])
    if view == "delta":
        return [
            {f"avg_delta_{key}": value for key, value in delta.items()}
            for delta in _delta_pairs(samples)[-limit:]
        ]
    return [
        {
            **{f"avg_{key}": value for key, value in sample.items()},
            **{f"latest_{key}": value for key, value in sample.items()},
        }
        for sample in samples[-limit:]
    ]


def summarize_delta_pairs(profile_path: str | Path) -> dict[str, Any]:
    """Compute resource deltas from matched pre/post sample pairs.

    Pairs are matched sequentially per name: each 'post' sample consumes the
    most recent 'pre' sample with the same name.  Snapshot-only profiles that
    lack pre/post pairs return ``{"pair_count": 0}``.
    """
    profile_path = Path(profile_path)
    if not profile_path.exists():
        return {"pair_count": 0}

    data = _read_profile_document(profile_path)
    samples = data.get("samples", [])

    deltas = _delta_pairs(samples)

    if not deltas:
        return {"pair_count": 0}

    def _avg_delta(key: str) -> float | None:
        vals = [d[key] for d in deltas if isinstance(d.get(key), int | float)]
        return round(sum(vals) / len(vals), 3) if vals else None

    return {
        "pair_count": len(deltas),
        "avg_delta_cpu_percent": _avg_delta("cpu_percent"),
        "avg_delta_memory_used_bytes": _avg_delta("memory_used_bytes"),
        "avg_delta_gpu_util_percent": _avg_delta("gpu_util_percent"),
        "avg_delta_disk_io_read_bytes": _avg_delta("disk_io_read_bytes"),
        "avg_delta_disk_io_write_bytes": _avg_delta("disk_io_write_bytes"),
        "avg_delta_net_recv_bytes": _avg_delta("net_recv_bytes"),
        "avg_delta_net_sent_bytes": _avg_delta("net_sent_bytes"),
    }


_RUN_WINDOW = 10  # number of most-recent qualifying runs to aggregate


def summarize_run_records(profile_path: str | Path) -> dict[str, Any]:
    """Aggregate per-process metrics from the most recent qualifying run records.

    Only the last ``_RUN_WINDOW`` runs that contain psutil data are used so
    that stale or pre-normalisation records age out naturally.
    """
    profile_path = Path(profile_path)
    if not profile_path.exists():
        return {"run_count": 0, "qualifying_run_count": 0}

    data = _read_profile_document(profile_path)
    runs = data.get("runs", [])
    qualifying = [r for r in runs if "proc_avg_cpu_percent" in r][-_RUN_WINDOW:]

    if not qualifying:
        return {"run_count": len(runs), "qualifying_run_count": 0}

    def _qa(key: str) -> float | None:
        vals = [r[key] for r in qualifying if isinstance(r.get(key), int | float)]
        return round(sum(vals) / len(vals), 3) if vals else None

    rt_vals = [
        r["runtime_seconds"]
        for r in qualifying
        if isinstance(r.get("runtime_seconds"), int | float)
    ]

    # Active failure stats: a later successful run clears earlier failures from
    # the dashboard health indicator while raw history remains in profile.json.
    fail_count = 0
    for run in reversed(runs):
        if run.get("returncode", 0) == 0:
            break
        fail_count += 1
    last_failed = next((r for r in reversed(runs) if r.get("returncode", 0) != 0), None)
    last_run = runs[-1] if runs else None

    return {
        "run_count": len(runs),
        "fail_count": fail_count,
        "last_returncode": last_run.get("returncode") if last_run else None,
        "last_run_at": last_run.get("started_at") if last_run else None,
        "last_failed_at": last_failed.get("started_at") if last_failed else None,
        "last_failed_returncode": last_failed.get("returncode") if last_failed else None,
        "qualifying_run_count": len(qualifying),
        "avg_proc_cpu_percent": _qa("proc_avg_cpu_percent"),
        "avg_proc_peak_cpu_percent": _qa("proc_peak_cpu_percent"),
        "avg_proc_memory_rss_bytes": _qa("proc_avg_memory_rss_bytes"),
        "avg_proc_peak_memory_rss_bytes": _qa("proc_peak_memory_rss_bytes"),
        "avg_proc_peak_thread_count": _qa("proc_peak_thread_count"),
        "avg_proc_minor_faults": _qa("proc_minor_faults"),
        "avg_proc_major_faults": _qa("proc_major_faults"),
        "avg_proc_involuntary_ctx_switches": _qa("proc_involuntary_ctx_switches"),
        "avg_proc_energy_joules": _qa("proc_energy_joules"),
        "avg_runtime_seconds": round(sum(rt_vals) / len(rt_vals), 3) if rt_vals else None,
        "latest_runtime_seconds": qualifying[-1].get("runtime_seconds") if qualifying else None,
        "max_runtime_seconds": max(rt_vals, default=None),
    }


def run_profiled_command(
    *,
    name: str,
    command: list[str],
    profile_path: str | Path,
    repo_root: str | Path | None = None,
    path: str | Path = "/",
    cwd: str | Path | None = None,
    repo_metadata: dict[str, Any] | None = None,
    capture_output_bytes: int = 4000,
) -> dict[str, Any]:
    start_snapshot = collect_resource_snapshot(path=path, repo_root=repo_root)
    append_profile_sample(
        profile_path,
        {"name": name, "phase": "pre", **asdict(start_snapshot)},
        repo_metadata=repo_metadata,
    )

    started = time.time()
    _rapl_before = _read_rapl_energy_uj()
    # rusage snapshot before spawn — delta gives exact CPU time of the child tree.
    # None on platforms without `resource` (Windows); handled after the run.
    _rusage_before = _getrusage_children()
    proc = subprocess.Popen(
        command,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    _proc_samples: list[dict[str, float]] = []
    _stop_event = threading.Event()
    _monitor_thread: threading.Thread | None = None
    if _PSUTIL_AVAILABLE:
        _monitor_thread = threading.Thread(
            target=_monitor_process,
            args=(proc.pid, _proc_samples, _stop_event),
            daemon=True,
        )
        _monitor_thread.start()

    stdout, stderr = proc.communicate()
    runtime = round(time.time() - started, 3)
    _stop_event.set()
    if _monitor_thread is not None:
        _monitor_thread.join(timeout=2.0)

    # rusage after — captures CPU time even for processes too fast to psutil-sample.
    _rusage_after = _getrusage_children()
    _cpu_time: float | None = None
    _rusage_peak_rss: int | None = None
    if _rusage_before is not None and _rusage_after is not None:
        _cpu_time = (_rusage_after.ru_utime - _rusage_before.ru_utime) + (
            _rusage_after.ru_stime - _rusage_before.ru_stime
        )
        # ru_maxrss is in kilobytes on Linux.
        _rusage_peak_rss = int(_rusage_after.ru_maxrss) * 1024
    _rapl_after = _read_rapl_energy_uj()
    _energy_joules: float | None = None
    if _rapl_before is not None and _rapl_after is not None:
        _delta_uj = _rapl_after - _rapl_before
        if _delta_uj >= 0:  # skip wraparound
            _energy_joules = round(_delta_uj / 1e6, 3)

    _minor_faults: int | None = None
    _major_faults: int | None = None
    if _rusage_before is not None and _rusage_after is not None:
        _minor_faults = int(_rusage_after.ru_minflt - _rusage_before.ru_minflt)
        _major_faults = int(_rusage_after.ru_majflt - _rusage_before.ru_majflt)

    if _proc_samples:
        cpu_vals = [s["cpu_percent"] for s in _proc_samples]
        rss_vals = [s["memory_rss_bytes"] for s in _proc_samples]
        thr_vals = [s["thread_count"] for s in _proc_samples if "thread_count" in s]
        # Context switch delta: last cumulative reading minus first
        _invol_delta: int | None = None
        _vol_delta: int | None = None
        if len(_proc_samples) >= 1 and "involuntary_ctx_switches" in _proc_samples[0]:
            _invol_delta = int(
                _proc_samples[-1].get("involuntary_ctx_switches", 0)
                - _proc_samples[0].get("involuntary_ctx_switches", 0)
            )
            _vol_delta = int(
                _proc_samples[-1].get("voluntary_ctx_switches", 0)
                - _proc_samples[0].get("voluntary_ctx_switches", 0)
            )
        proc_metrics: dict[str, Any] = {
            "proc_avg_cpu_percent": round(sum(cpu_vals) / len(cpu_vals), 3),
            "proc_peak_cpu_percent": round(max(cpu_vals), 3),
            "proc_avg_memory_rss_bytes": int(sum(rss_vals) / len(rss_vals)),
            "proc_peak_memory_rss_bytes": int(max(rss_vals)),
            "proc_peak_thread_count": int(max(thr_vals)) if thr_vals else None,
            "proc_involuntary_ctx_switches": _invol_delta,
            "proc_voluntary_ctx_switches": _vol_delta,
            "proc_sample_count": len(_proc_samples),
        }
    else:
        # Fallback: derive avg CPU% from rusage wall-clock accounting,
        # normalised by cpu_count to match the psutil path (0–100 % of total capacity).
        # With neither psutil nor `resource` — a bare Windows install — there is
        # no source for these numbers, so they are reported as None instead of a
        # fabricated zero, which would read as "measured, and idle".
        _cpu_count = os.cpu_count() or 1
        _avg_cpu: float | None = None
        if _cpu_time is not None:
            _avg_cpu = round(_cpu_time / runtime * 100 / _cpu_count, 3) if runtime > 0 else 0.0
        proc_metrics = {
            "proc_avg_cpu_percent": _avg_cpu,
            "proc_peak_cpu_percent": _avg_cpu,
            "proc_avg_memory_rss_bytes": _rusage_peak_rss,
            "proc_peak_memory_rss_bytes": _rusage_peak_rss,
            "proc_peak_thread_count": None,
            "proc_involuntary_ctx_switches": None,
            "proc_voluntary_ctx_switches": None,
            "proc_sample_count": 0,
        }

    proc_metrics["proc_minor_faults"] = _minor_faults
    proc_metrics["proc_major_faults"] = _major_faults
    proc_metrics["proc_energy_joules"] = _energy_joules

    end_snapshot = collect_resource_snapshot(path=path, repo_root=repo_root)
    append_profile_sample(
        profile_path,
        {
            "name": name,
            "phase": "post",
            "runtime_seconds": runtime,
            **asdict(end_snapshot),
        },
        repo_metadata=repo_metadata,
    )

    summary = summarize_samples(profile_path)
    record = {
        "name": name,
        "command": command,
        "cwd": str(cwd) if cwd else None,
        "started_at": started,
        "returncode": proc.returncode,
        "runtime_seconds": runtime,
        "stdout_tail": stdout[-capture_output_bytes:] if capture_output_bytes else "",
        "stderr_tail": stderr[-capture_output_bytes:] if capture_output_bytes else "",
        "summary": summary,
        **proc_metrics,
    }
    append_run_record(profile_path, record, repo_metadata=repo_metadata)
    return record
