"""Portfolio-wide stoplight dashboard server.

Serves a human-readable gauge page at / and a machine-readable JSON status
feed at /api/status.  Red-light repos are flagged for throttle / hard-backoff
so that consuming services can self-regulate.

Three metric views are available via ?view=system|delta|process:
  system  — system-wide snapshots (CPU/mem/GPU from /proc & nvidia-smi)
  delta   — how much system resources changed pre→post during run subcommands
  process — actual per-process-tree resource use via psutil during run

Usage (via CLI):
    tachometer serve --manifest config/tachometer/profile.toml --port 5100
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import subprocess
import threading
import time
import zipfile
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - python < 3.11
    import tomli as tomllib  # type: ignore[no-redef]

from dataclasses import asdict

from .backlog import load_backlog, open_items
from .profile import (
    collect_host_resource_snapshot,
    recent_readings,
    summarize_delta_pairs,
    summarize_run_records,
)
from .repo_limits import LIMITS_NAME, load_limits, thresholds_for
from .settings import load_settings, save_settings
from .stoplight import (
    DEFAULT_THRESHOLDS,
    backoff_action,
    evaluate_delta,
    evaluate_host,
    evaluate_process,
    evaluate_repo,
    light_max,
    worst_light,
)


def _portfolio_site():
    """Where the portfolio theme files come from (resolved per request, so a new link is seen)."""
    from tachometer.portfolio import site

    here = Path(__file__).resolve()
    return site.resolve(here.parents[2], vendored=here.parent / "portfolio")


# ---------------------------------------------------------------------------
# Background snapshot runner
# ---------------------------------------------------------------------------

_RUN_LOCK = threading.Lock()
_RUN_STATE: dict[str, Any] = {
    "running": False,
    "started_at": None,
    "last_exit": None,
    "last_finished": None,
    "log_path": None,
}

_RUN_LOG_ARCHIVE_COUNT = 10


def _run_log_bundle_path(archive_dir: Path, archived_log: Path) -> Path:
    date_part = archived_log.stem.split("-", 2)[-1][:8]
    if len(date_part) != 8 or not date_part.isdigit():
        date_part = datetime.fromtimestamp(archived_log.stat().st_mtime, UTC).strftime("%Y%m%d")
    return archive_dir / "bundles" / f"run-all-{date_part}.zip"


def _bundle_old_run_logs(archive_dir: Path, *, keep: int = _RUN_LOG_ARCHIVE_COUNT) -> None:
    if keep <= 0:
        old_logs = sorted(archive_dir.glob("run-all-*.log"))
    else:
        old_logs = sorted(archive_dir.glob("run-all-*.log"))[:-keep]
    if not old_logs:
        return

    bundle_dir = archive_dir / "bundles"
    bundle_dir.mkdir(parents=True, exist_ok=True)
    for old_log in old_logs:
        bundle_path = _run_log_bundle_path(archive_dir, old_log)
        with zipfile.ZipFile(bundle_path, "a", compression=zipfile.ZIP_DEFLATED) as bundle:
            if old_log.name not in bundle.namelist():
                bundle.write(old_log, arcname=old_log.name)
        old_log.unlink()


def _archive_run_log(log_path: Path, *, keep: int = _RUN_LOG_ARCHIVE_COUNT) -> Path | None:
    """Move the previous dashboard run log into loose archives and bundle older logs."""
    if not log_path.exists() or log_path.stat().st_size == 0:
        return None

    archive_dir = log_path.parent / "logs"
    archive_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    archive_path = archive_dir / f"{log_path.stem}-{stamp}{log_path.suffix}"
    counter = 1
    while archive_path.exists():
        archive_path = archive_dir / f"{log_path.stem}-{stamp}-{counter}{log_path.suffix}"
        counter += 1
    log_path.replace(archive_path)

    _bundle_old_run_logs(archive_dir, keep=keep)
    return archive_path


def _is_loopback_host(host: str) -> bool:
    candidate = host.strip()
    if not candidate:
        return False
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if candidate.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def _validate_bind_host(host: str, *, allow_remote: bool) -> None:
    if _is_loopback_host(host) or allow_remote:
        return
    raise ValueError(
        "Refusing to bind tachometer serve to a non-loopback host without --allow-remote."
    )


def _host_name(value: object) -> str:
    """The lower-case hostname in a ``Host`` value (shared portfolio seam)."""
    from tachometer.portfolio import site

    return site.host_name(value)


def _host_header_allowed(headers: Any, allowed_hosts: frozenset[str]) -> bool:
    """True when the request's own ``Host`` is a loopback name or one that was configured.

    This is what stops DNS rebinding: a page on an attacker's hostname that resolves to
    127.0.0.1 sends that hostname as ``Host`` (and as ``Origin``), so the Origin comparison
    alone cannot tell it from a genuine request. Only ``Host`` is consulted; forwarded
    headers come from the edge and are never enough to authorise a request. The check itself
    is the portfolio seam's ``host_allowed``.
    """
    from tachometer.portfolio import site

    return site.host_allowed(headers.get("Host", ""), allowed_hosts)


def _load_allowed_hosts(tachometer_root: Path, extra: Any = ()) -> frozenset[str]:
    """Extra hostnames (besides loopback) the dashboard answers to.

    This site's registered hostname (and ``PORTFOLIO_ALLOWED_HOSTS``) from the portfolio site
    store, plus ``--allowed-host``, ``TACHOMETER_ALLOWED_HOSTS`` (comma separated) and the
    ignored ``config/tachometer/server.local.toml`` (``[server] allowed_hosts = [...]``) for
    anything else, so the private edge's name never appears in a tracked file. A malformed
    file adds nothing.
    """
    names: list[str] = [str(item) for item in extra]
    names += sorted(_portfolio_site().allowed_hosts())
    names += os.environ.get("TACHOMETER_ALLOWED_HOSTS", "").split(",")
    path = tachometer_root / "config" / "tachometer" / "server.local.toml"
    if path.exists():
        with contextlib.suppress(Exception):
            section = tomllib.loads(path.read_text(encoding="utf-8")).get("server")
            configured = section.get("allowed_hosts") if isinstance(section, dict) else None
            if isinstance(configured, str):
                configured = [configured]
            if isinstance(configured, list):
                names += [item for item in configured if isinstance(item, str)]
    return frozenset(filter(None, (_host_name(name) for name in names)))


def _same_origin_request(headers: Any) -> bool:
    source = str(headers.get("Origin") or headers.get("Referer") or "").strip()
    if not source or source == "null":
        # The private edge sends Referrer-Policy: no-referrer, so browsers post
        # same-site forms with no Referer and "Origin: null". Fall back to the
        # browser's own Sec-Fetch-Site, which a page on another site cannot forge.
        return str(headers.get("Sec-Fetch-Site") or "").strip() == "same-origin"
    parsed = urlparse(source)
    if not parsed.scheme or not parsed.netloc:
        return False
    for scheme, netloc in _accepted_origin_targets(headers):
        if parsed.netloc != netloc:
            continue
        if scheme and parsed.scheme != scheme:
            continue
        return True
    return False


def _accepted_origin_targets(headers: Any) -> tuple[tuple[str, str], ...]:
    targets: list[tuple[str, str]] = []
    host = _first_header_value(headers.get("Host", ""))
    if host:
        targets.append(("", host))
    forwarded_host = _first_header_value(headers.get("X-Forwarded-Host", ""))
    if forwarded_host:
        targets.append((_first_header_value(headers.get("X-Forwarded-Proto", "")), forwarded_host))
    return tuple(dict.fromkeys(targets))


def _first_header_value(value: object) -> str:
    return str(value or "").split(",", 1)[0].strip()


def _start_snapshot_run(tachometer_root: Path, repo: str | None = None) -> bool:
    """Launch run_all_tachometer_snapshots.sh in the background, for one repo if named.

    Returns True if the run was started, False if one is already in progress.
    stdout+stderr are written to .tachometer/run-all.log for debugging.
    """
    with _RUN_LOCK:
        if _RUN_STATE["running"]:
            return False
        _RUN_STATE["running"] = True
        _RUN_STATE["started_at"] = time.time()
        _RUN_STATE["last_exit"] = None

    log_path = tachometer_root / ".tachometer" / "run-all.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    _archive_run_log(log_path)
    _RUN_STATE["log_path"] = log_path
    script = tachometer_root / "scripts" / "run_all_tachometer_snapshots.sh"

    def _run() -> None:
        with open(log_path, "w", encoding="utf-8") as log_f:
            proc = subprocess.Popen(
                ["bash", str(script), *([repo] if repo else [])],
                cwd=str(tachometer_root),
                stdout=log_f,
                stderr=subprocess.STDOUT,
            )
            proc.wait()
        with _RUN_LOCK:
            _RUN_STATE["running"] = False
            _RUN_STATE["last_exit"] = proc.returncode
            _RUN_STATE["last_finished"] = time.time()

    threading.Thread(target=_run, daemon=True).start()
    return True


# ---------------------------------------------------------------------------
# Data gathering
# ---------------------------------------------------------------------------


def _load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _load_downstream_repos(tachometer_root: Path) -> list[dict[str, Any]]:
    config_dir = tachometer_root / "config"
    repos: list[dict[str, Any]] = []
    # The tracked file is public and lists only public consumers. Private
    # consumers live in the gitignored .local overlay, merged here when present,
    # so private repository names never appear in a tracked file.
    for name in ("downstream-repos.toml", "downstream-repos.local.toml"):
        config_path = config_dir / name
        if not config_path.exists():
            continue
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
        repos.extend(data.get("repos", []))
    return repos


def _portfolio_root(tachometer_root: Path) -> Path:
    # Standard layout: portfolio/util-repos/tachometer
    return tachometer_root.parent.parent


def _category_from_path(path_str: str) -> str:
    stripped = path_str.lstrip("./")
    return stripped.split("/")[0] if "/" in stripped else stripped


_VIEW_EVALUATORS = {
    "system": evaluate_repo,
    "delta": evaluate_delta,
    "process": evaluate_process,
    "host": evaluate_host,
}


def _light_history(
    profile_path: Path, view: str, thresholds: dict[str, dict[str, float]] | None = None
) -> list[dict[str, Any]]:
    """Stoplight results for each recent reading of a view, oldest first."""
    evaluate = _VIEW_EVALUATORS[view]
    return [evaluate(reading, thresholds) for reading in recent_readings(profile_path, view)]


def gather_repo_data(tachometer_root: Path) -> list[dict[str, Any]]:
    portfolio_root = _portfolio_root(tachometer_root)
    repos = _load_downstream_repos(tachometer_root)
    repos.append(
        {
            "name": "tachometer",
            "path": "./util-repos/tachometer",
            "role": "service",
            "reason": "Self-profile.",
            "run_command": "python3 -m pytest tests/ -q",
        }
    )

    results = []
    for repo in repos:
        path_str = repo.get("path", "")
        repo_dir = portfolio_root / path_str.lstrip("./")
        profile_path = repo_dir / ".tachometer" / "profile.json"
        summary = _load_json(repo_dir / ".tachometer" / "summary.json")
        has_data = bool(summary.get("sample_count", 0))

        limits = load_limits(repo_dir / ".tachometer" / LIMITS_NAME)
        thresholds = {view: thresholds_for(limits, view) for view in ("system", "delta", "process")}

        # Repo stoplight — the repo's own metrics from summary.json
        stoplight_system = evaluate_repo(summary, thresholds["system"]) if has_data else {}

        # Delta stoplight — from pre/post sample pairs in profile.json
        delta_summary = summarize_delta_pairs(profile_path)
        has_delta = delta_summary.get("pair_count", 0) > 0
        stoplight_delta = evaluate_delta(delta_summary, thresholds["delta"]) if has_delta else {}

        # Process stoplight — from psutil run records in profile.json
        run_summary = summarize_run_records(profile_path) if repo.get("run_command") else {}
        has_process = run_summary.get("qualifying_run_count", 0) > 0
        stoplight_process = (
            evaluate_process(run_summary, thresholds["process"]) if has_process else {}
        )

        backlog = load_backlog(repo_dir / ".tachometer" / "backlog.json")
        results.append(
            {
                "name": repo["name"],
                "category": _category_from_path(path_str),
                "role": repo.get("role", "script"),
                "has_data": has_data,
                "has_delta": has_delta,
                "has_process": has_process,
                "run_command": repo.get("run_command", ""),
                "no_run_reason": repo.get("no_run_reason", ""),
                "summary": summary,
                "delta_summary": delta_summary,
                "run_summary": run_summary,
                "stoplight_system": stoplight_system,
                "stoplight_delta": stoplight_delta,
                "stoplight_process": stoplight_process,
                "history": {
                    view: _light_history(profile_path, view, thresholds[view])
                    for view in ("system", "delta", "process")
                    if view != "process" or repo.get("run_command")
                },
                "limits": limits,
                "backlog": backlog,
                "backlog_open": len(open_items(backlog)),
                "last_run_ts": summary.get("latest_sample_at"),
            }
        )

    return sorted(results, key=lambda r: (r["category"], r["name"]))


def gather_host_data(host_summary_path: Path) -> dict[str, Any]:
    summary = _load_json(host_summary_path)
    has_data = bool(summary.get("sample_count", 0))
    stoplight_host = evaluate_host(summary) if has_data else {}
    host_backlog = load_backlog(host_summary_path.parent / "host-backlog.json")
    return {
        "has_data": has_data,
        "summary": summary,
        "stoplight_host": stoplight_host,
        "history": _light_history(host_summary_path.parent / "host-profile.json", "host"),
        "backlog": host_backlog,
        "backlog_open": len(open_items(host_backlog)),
    }


def _agent_utilization_sidecar_path(tachometer_root: Path) -> Path:
    return tachometer_root / ".tachometer" / "agent-utilization.json"


def gather_agent_utilization_data(sidecar_path: Path) -> dict[str, Any]:
    snapshot = _load_json(sidecar_path)
    providers = snapshot.get("providers", {}) if isinstance(snapshot, dict) else {}
    if not isinstance(providers, dict):
        providers = {}
    return {
        "has_data": bool(providers),
        "snapshot": snapshot,
        "overall_light": snapshot.get("overall_light", "unknown"),
    }


def _fedora_debug_sidecar_path(tachometer_root: Path) -> Path:
    return (
        _portfolio_root(tachometer_root)
        / "util-repos"
        / "fedora-debugg"
        / "artifacts"
        / "latest"
        / "tachometer-signals.json"
    )


def gather_fedora_debug_data(sidecar_path: Path) -> dict[str, Any]:
    signals = _load_json(sidecar_path)
    has_data = bool(signals)
    return {
        "has_data": has_data,
        "signals": signals,
        "overall_light": signals.get("overall_light", "unknown"),
    }


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------


def _fmt_bytes(b: float | None) -> str:
    if b is None:
        return "—"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if b < 1024:
            return f"{b:.1f} {unit}"
        b /= 1024
    return f"{b:.1f} PB"


def _fmt_pct(v: float | None) -> str:
    return f"{v:.1f}%" if v is not None else "—"


def _fmt_uptime(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    s = int(seconds)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m = s // 60
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    return f"{m}m"


def _fmt_age(ts: float | None) -> str:
    """Format a unix timestamp as a human-readable age (e.g. '3h ago')."""
    if ts is None:
        return "—"
    seconds = max(0.0, time.time() - ts)
    d, rem = divmod(int(seconds), 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d}d ago"
    if h:
        return f"{h}h ago"
    if m:
        return f"{m}m ago"
    return "just now"


def _fmt_ratio_pct(v: float | None) -> str:
    return _fmt_pct(v * 100 if v is not None else None)


def _fmt_rel_time(seconds: float) -> str:
    """Format a relative time delta (positive = future, negative = past)."""
    future = seconds >= 0
    secs = abs(int(seconds))
    if secs < 60:
        s = f"{secs}s"
    elif secs < 3600:
        m, rem = divmod(secs, 60)
        s = f"{m}m {rem}s" if rem else f"{m}m"
    elif secs < 86400:
        h, rem = divmod(secs, 3600)
        m = rem // 60
        s = f"{h}h {m}m"
    else:
        d, rem = divmod(secs, 86400)
        h = rem // 3600
        s = f"{d}d {h}h"
    return f"in {s}" if future else f"{s} ago"


def _load_schedule_hours(tachometer_root: Path) -> list[int]:
    """Read scheduled hours from portfolio-snapshot.toml; fallback to [0,6,12,18]."""
    config_path = tachometer_root / "config" / "clockwork" / "portfolio-snapshot.toml"
    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
        on_calendar = data.get("on_calendar", "")
        # Format: "*-*-* 0,6,12,18:00:00" — extract the hours part
        if ":" in on_calendar and " " in on_calendar:
            time_part = on_calendar.split(" ")[-1]  # "0,6,12,18:00:00"
            hours_str = time_part.split(":")[0]  # "0,6,12,18"
            return [int(h.strip()) for h in hours_str.split(",")]
    except Exception:
        pass
    return [0, 6, 12, 18]


def _next_schedule_ts(hours: list[int]) -> float:
    """Return the Unix timestamp of the next scheduled run."""
    now = datetime.now()
    for offset in range(2):
        day = now.date() + timedelta(days=offset)
        for h in sorted(hours):
            candidate = datetime(day.year, day.month, day.day, h, 0, 0)
            if candidate > now:
                return candidate.timestamp()
    return (now + timedelta(hours=6)).timestamp()


_LIGHT_COLOR = {
    "green": "var(--green)",
    "yellow": "var(--yellow)",
    "red": "var(--red)",
    "unknown": "var(--muted)",
}

_LIGHT_LABEL = {
    "green": "OK",
    "yellow": "WATCH",
    "red": "THROTTLE",
    "unknown": "—",
}


def _dot(light: str) -> str:
    c = _LIGHT_COLOR.get(light, "var(--muted)")
    return (
        f'<span style="display:inline-block;width:12px;height:12px;border-radius:50%;'
        f'background:{c};vertical-align:middle;margin-right:5px"></span>'
    )


def _badge(light: str, label: str | None = None) -> str:
    c = _LIGHT_COLOR.get(light, "var(--muted)")
    label = label or _LIGHT_LABEL.get(light, "—")
    return (
        f'<span style="background:{c};color:var(--accent-ink);padding:2px 8px;border-radius:4px;'
        f'font-size:0.7rem;font-weight:700;letter-spacing:.04em">{label}</span>'
    )


# (yellow at or above, red at or above) in Celsius. Deliberately generic:
# sustained operation above the yellow line is worth a look on any desktop
# part, and the red line sits a little under typical throttle points.
_CPU_TEMP_LIMITS = (80.0, 90.0)
_GPU_TEMP_LIMITS = (78.0, 85.0)


def _temperature_light(value: float, yellow_at: float, red_at: float) -> str:
    if value >= red_at:
        return "red"
    if value >= yellow_at:
        return "yellow"
    return "green"


def _seen(history: list[dict[str, Any]], light_key: str | None = None) -> set[str]:
    """Colours a light (the overall one when no key) showed across recent readings."""
    colours = {
        result.get("lights", {}).get(light_key) if light_key else result.get("overall_light")
        for result in history
    }
    return colours & {"green", "yellow", "red"}


def _count_readings(colours: list[Any]) -> dict[str, Any]:
    return {
        "latest": colours[-1] if colours else "unknown",
        "counts": {c: colours.count(c) for c in ("green", "yellow", "red", "unknown")},
    }


def _history_summary(history: list[dict[str, Any]]) -> dict[str, Any]:
    """Latest colour and per-colour counts over the recent readings, overall and per light."""
    keys = history[-1].get("lights", {}) if history else {}
    return {
        "readings": len(history),
        **_count_readings([result.get("overall_light", "unknown") for result in history]),
        "lights": {
            key: _count_readings(
                [result.get("lights", {}).get(key, "unknown") for result in history]
            )
            for key in keys
        },
    }


def _lamps(history: list[dict[str, Any]], light_key: str | None = None) -> str:
    """Three-lamp stoplight: every colour seen is lit, the latest one is ringed."""
    if not history:
        return ""
    seen = _seen(history, light_key)
    latest = history[-1]
    now = latest.get("lights", {}).get(light_key) if light_key else latest.get("overall_light")
    lamps = "".join(
        f'<span class="lamp{" now" if colour == now else ""}" data-lit="{int(colour in seen)}" '
        f'style="display:inline-block;width:10px;height:10px;border-radius:50%;margin:0 2px;'
        f"background:{_LIGHT_COLOR[colour]};opacity:{1 if colour in seen else 0.15};"
        f'{"outline:1px solid var(--text);outline-offset:1px;" if colour == now else ""}"></span>'
        for colour in ("green", "yellow", "red")
    )
    flicker = [
        _METRIC_LABELS.get(key, key)
        for key in latest.get("lights", {})
        if len(_seen(history, key)) > 1
    ]
    counts = _history_summary(history)
    counts = (counts["lights"].get(light_key, {}) if light_key else counts).get("counts", {})
    tallies = ", ".join(
        f"{colour} {counts.get(colour, 0)}" for colour in ("green", "yellow", "red")
    )
    title = f"Last {len(history)} readings: {tallies}. Ringed is the latest."
    if flicker and not light_key:
        title += f" Changing: {', '.join(flicker)}."
    return (
        f'<span title="{title}" style="display:inline-block;margin-right:6px;'
        f'white-space:nowrap;vertical-align:middle">{lamps}</span>'
    )


def _status_cell(repo: dict[str, Any], view: str) -> str:
    """Lamps for the recent readings, labelled with the latest one."""
    history = repo.get("history", {}).get(view, [])
    current = history[-1] if history else repo[f"stoplight_{view}"]
    light = current.get("overall_light", "unknown")
    label = "FAILED" if _only_run_failed(current) else None
    return f"{_lamps(history) or _dot(light)}{_badge(light, label)}"


def _banner_metric(label: str, value: str, light: str, lamps: str = "") -> str:
    c = _LIGHT_COLOR.get(light, "var(--muted)")
    return (
        f'<span style="padding:6px 10px;border:1px solid var(--border);border-radius:999px;'
        f'background:var(--bg);font-size:0.78rem;color:var(--text)">{lamps}{label}&nbsp;'
        f'<strong style="color:{c}">{value}</strong></span>'
    )


def _render_host_banner(host: dict[str, Any]) -> str:
    if not host["has_data"]:
        return (
            '<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
            f"{_banner_metric('Host', 'Awaiting snapshot', 'unknown')}"
            "</div>"
        )

    stoplight = host["stoplight_host"]
    lights = stoplight.get("lights", {})
    metrics = stoplight.get("metrics", {})
    backlog_open = host.get("backlog_open", 0)
    host_badge = (
        f'<span title="{backlog_open} open host backlog item(s)" '
        f'style="background:var(--red);color:var(--accent-ink);border-radius:10px;'
        f'padding:1px 6px;font-size:0.65rem;font-weight:700;margin-left:4px"> '
        f"{backlog_open}</span>"
        if backlog_open
        else ""
    )
    summary = host.get("summary", {})
    hostname = summary.get("latest_hostname")
    uptime = summary.get("latest_uptime_seconds")
    procs = summary.get("latest_process_count")
    temp = summary.get("latest_cpu_temp_celsius")
    gpu_temp = summary.get("avg_gpu_temp_celsius")
    gpu_fan = summary.get("avg_gpu_fan_pct")
    fan_rpm = summary.get("avg_fan_rpm_max")

    history = host.get("history", [])
    chips = [
        _banner_metric(
            "Host" + host_badge,
            hostname or _LIGHT_LABEL.get(stoplight.get("overall_light", "unknown"), "—"),
            stoplight.get("overall_light", "unknown"),
            _lamps(history),
        ),
        _banner_metric("Up", _fmt_uptime(uptime), "unknown"),
        _banner_metric(
            "CPU",
            _fmt_pct(metrics.get("cpu_percent")),
            lights.get("cpu", "unknown"),
            _lamps(history, "cpu"),
        ),
        _banner_metric(
            "Memory",
            _fmt_ratio_pct(metrics.get("memory_utilization_ratio")),
            lights.get("memory", "unknown"),
            _lamps(history, "memory"),
        ),
        _banner_metric(
            "Swap",
            _fmt_ratio_pct(metrics.get("swap_utilization_ratio")),
            lights.get("swap", "unknown"),
            _lamps(history, "swap"),
        ),
        _banner_metric(
            "Disk",
            _fmt_ratio_pct(metrics.get("disk_utilization_ratio")),
            lights.get("disk", "unknown"),
            _lamps(history, "disk"),
        ),
        _banner_metric(
            "GPU",
            _fmt_pct(metrics.get("gpu_util_percent")),
            lights.get("gpu", "unknown"),
            _lamps(history, "gpu"),
        ),
        _banner_metric("Procs", f"{int(procs):,}" if procs is not None else "—", "unknown"),
    ]
    if temp is not None:
        chips.append(
            _banner_metric("CPU°C", f"{temp:.0f}°C", _temperature_light(temp, *_CPU_TEMP_LIMITS))
        )
    if gpu_temp is not None:
        chips.append(
            _banner_metric(
                "GPU°C", f"{gpu_temp:.0f}°C", _temperature_light(gpu_temp, *_GPU_TEMP_LIMITS)
            )
        )
    if gpu_fan is not None:
        chips.append(_banner_metric("GPU Fan", f"{gpu_fan:.0f}%", "unknown"))
    if fan_rpm is not None:
        chips.append(_banner_metric("Fan", f"{int(fan_rpm):,} RPM", "unknown"))

    return (
        '<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
        + "".join(chips)
        + "</div>"
    )


def _snapshot_age_light(snapshot_epoch: int | float | None) -> str:
    if snapshot_epoch is None:
        return "unknown"
    age_seconds = max(0, time.time() - float(snapshot_epoch))
    if age_seconds <= 6 * 3600:
        return "green"
    if age_seconds <= 24 * 3600:
        return "yellow"
    return "red"


_FEDORA_DEBUG_BUCKET_ORDER = (
    "collection",
    "display",
    "coredumps",
    "gpu",
    "storage",
    "packages",
    "python",
    "node",
    "go",
)


def _legacy_fedora_debug_buckets(signals: dict[str, Any]) -> list[dict[str, str]]:
    lights = signals.get("lights", {})
    metrics = signals.get("metrics", {})
    return [
        {
            "label": "Warnings",
            "summary": str(metrics.get("journal_warning_count", "—")),
            "light": lights.get("warnings", "unknown"),
        },
        {
            "label": "Coredumps",
            "summary": str(metrics.get("current_coredump_marker_count", "—")),
            "light": lights.get("coredumps", "unknown"),
        },
        {
            "label": "GPU",
            "summary": "alert" if metrics.get("gpu_driver_alert") else "ok",
            "light": lights.get("gpu", "unknown"),
        },
    ]


def _fedora_debug_buckets(signals: dict[str, Any]) -> list[dict[str, str]]:
    raw_buckets = signals.get("buckets")
    if not isinstance(raw_buckets, dict):
        return _legacy_fedora_debug_buckets(signals)

    buckets: list[dict[str, str]] = []
    for key in _FEDORA_DEBUG_BUCKET_ORDER:
        bucket = raw_buckets.get(key)
        if not isinstance(bucket, dict):
            continue
        buckets.append(
            {
                "label": str(bucket.get("label", key.title())),
                "summary": str(bucket.get("summary", "—")),
                "light": str(bucket.get("light", "unknown")),
            }
        )

    for key, bucket in raw_buckets.items():
        if key in _FEDORA_DEBUG_BUCKET_ORDER or not isinstance(bucket, dict):
            continue
        buckets.append(
            {
                "label": str(bucket.get("label", key.title())),
                "summary": str(bucket.get("summary", "—")),
                "light": str(bucket.get("light", "unknown")),
            }
        )

    return buckets or _legacy_fedora_debug_buckets(signals)


def _render_fedora_debug_banner(fedora_debug: dict[str, Any]) -> str:
    if not fedora_debug["has_data"]:
        return (
            '<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
            f"{_banner_metric('Fedora Debug', 'Awaiting workflow', 'unknown')}"
            "</div>"
        )

    signals = fedora_debug["signals"]
    snapshot_epoch = signals.get("latest_snapshot_epoch")
    snapshot_light = _snapshot_age_light(snapshot_epoch)
    snapshot_label = (
        _fmt_rel_time(float(snapshot_epoch) - time.time())
        if snapshot_epoch is not None
        else "unknown"
    )
    display_light = worst_light(
        {
            0: fedora_debug.get("overall_light", "unknown"),
            1: snapshot_light,
        }
    )
    chips = [
        _banner_metric(
            "Fedora Debug",
            _LIGHT_LABEL.get(display_light, "—"),
            display_light,
        ),
        _banner_metric(
            "Snapshot",
            snapshot_label,
            snapshot_light,
        ),
    ]
    for bucket in _fedora_debug_buckets(signals):
        chips.append(
            _banner_metric(
                bucket["label"],
                bucket["summary"],
                bucket["light"],
            )
        )
    return (
        '<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
        + "".join(chips)
        + "</div>"
    )


def _render_agent_utilization_banner(agent_utilization: dict[str, Any]) -> str:
    if not agent_utilization["has_data"]:
        return (
            '<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
            f"{_banner_metric('AI Utilization', 'Awaiting snapshot', 'unknown')}"
            "</div>"
        )

    snapshot = agent_utilization["snapshot"]
    captured_at = snapshot.get("captured_at")
    snapshot_label = (
        _fmt_rel_time(float(captured_at) - time.time())
        if isinstance(captured_at, int | float)
        else "unknown"
    )
    snapshot_light = _snapshot_age_light(captured_at)
    display_light = worst_light(
        {
            0: agent_utilization.get("overall_light", "unknown"),
            1: snapshot_light,
        }
    )
    chips = [
        _banner_metric(
            "AI Utilization",
            _LIGHT_LABEL.get(display_light, "—"),
            display_light,
        ),
        _banner_metric("Snapshot", snapshot_label, snapshot_light),
    ]
    providers = snapshot.get("providers", {})
    if isinstance(providers, dict):
        for key in ("codex", "claude", "copilot"):
            provider = providers.get(key)
            if not isinstance(provider, dict):
                continue
            chips.append(
                _banner_metric(
                    str(provider.get("display_name", key.title())),
                    str(provider.get("summary", "unknown")),
                    str(provider.get("light", "unknown")),
                )
            )
    return (
        '<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
        + "".join(chips)
        + "</div>"
    )


def _gauge(
    value: float | None,
    max_val: float,
    light: str,
    label: str | None = None,
    green_max: float | None = None,
    yellow_max: float | None = None,
) -> str:
    if value is None:
        return '<span style="color:var(--muted)">—</span>'
    pct = min(100.0, value / max_val * 100.0)
    c = _LIGHT_COLOR.get(light, "var(--muted)")
    display = label if label is not None else f"{value:.1f}"

    markers = ""
    if green_max is not None and max_val > 0:
        gp = min(100.0, green_max / max_val * 100.0)
        markers += (
            f'<div title="yellow threshold: {green_max}" style="position:absolute;top:-1px;'
            f"left:{gp:.1f}%;width:1.5px;height:8px;background:var(--yellow);"
            f'border-radius:1px;transform:translateX(-50%)"></div>'
        )
    if yellow_max is not None and max_val > 0:
        yp = min(100.0, yellow_max / max_val * 100.0)
        markers += (
            f'<div title="red threshold: {yellow_max}" style="position:absolute;top:-1px;'
            f"left:{yp:.1f}%;width:1.5px;height:8px;background:var(--red);"
            f'border-radius:1px;transform:translateX(-50%)"></div>'
        )

    return (
        f'<div style="font-size:0.78rem">{display}</div>'
        f'<div style="position:relative;width:80px;height:6px;background:var(--surface2);'
        f'border-radius:3px;margin-top:2px;overflow:visible">'
        f'<div style="width:{pct:.1f}%;height:6px;background:{c};border-radius:3px"></div>'
        f"{markers}"
        f"</div>"
    )


# ---------------------------------------------------------------------------
# HTML dashboard
# ---------------------------------------------------------------------------

_VIEW_LABELS = {
    "system": "System (sys)",
    "delta": "Delta (pre→post)",
    "process": "Process (psutil)",
}

_METRIC_LABELS: dict[str, str] = {
    # system
    "cpu": "CPU",
    "loadavg": "Load",
    "memory": "Memory",
    "swap": "Swap",
    "disk": "Disk",
    "gpu": "GPU",
    "gpu_mem": "VRAM",
    "repo_size": "Repo Size",
    "artefact_size": "Artefacts",
    # delta
    "delta_cpu": "\u0394CPU",
    "delta_memory": "\u0394Mem",
    "delta_gpu": "\u0394GPU",
    "delta_disk_read": "\u0394Disk\u2193",
    "delta_disk_write": "\u0394Disk\u2191",
    "delta_net_recv": "\u0394Net\u2193",
    "delta_net_sent": "\u0394Net\u2191",
    # process
    "proc_avg_cpu": "CPU avg",
    "proc_peak_cpu": "CPU peak",
    "proc_avg_rss": "RSS avg",
    "proc_peak_rss": "RSS peak",
    "proc_runtime": "Runtime",
    "proc_threads": "Threads",
    "proc_major_faults": "Faults",
    "proc_invol_ctx": "Ctx Sw",
}


def _compute_light_tally(repos: list[dict[str, Any]], view: str) -> dict[str, dict[str, int]]:
    stoplight_key = f"stoplight_{view}"
    has_key = "has_data" if view == "system" else f"has_{view}"
    tally: dict[str, dict[str, int]] = {}
    for repo in repos:
        if not repo.get(has_key):
            continue
        for light_key, light in repo.get(stoplight_key, {}).get("lights", {}).items():
            bucket = tally.setdefault(light_key, {"green": 0, "yellow": 0, "red": 0, "unknown": 0})
            bucket[light] = bucket.get(light, 0) + 1
    return tally


def _compute_flicker_tally(repos: list[dict[str, Any]], view: str) -> dict[str, int]:
    """How many repos saw each light change colour across their recent readings."""
    flicker: dict[str, int] = {}
    for repo in repos:
        history = repo.get("history", {}).get(view, [])
        for key in history[-1].get("lights", {}) if history else ():
            if len(_seen(history, key)) > 1:
                flicker[key] = flicker.get(key, 0) + 1
    return flicker


def _render_light_tally(
    tally: dict[str, dict[str, int]], flicker: dict[str, int] | None = None
) -> str:
    if not tally:
        return ""
    chips = []
    for light_key, counts in tally.items():
        label = _METRIC_LABELS.get(light_key, light_key)
        parts = []
        for color in ("red", "yellow", "green"):
            n = counts.get(color, 0)
            if n:
                c = _LIGHT_COLOR[color]
                parts.append(f'<strong style="color:{c}">{n}</strong>')
        if not parts:
            continue
        changing = (flicker or {}).get(light_key)
        if changing:
            parts.append(f'<span title="repos where this light changed colour">⇄{changing}</span>')
        chips.append(
            f'<span style="padding:3px 8px;border:1px solid var(--border);border-radius:999px;'
            f'font-size:0.72rem;color:var(--muted);background:var(--surface);white-space:nowrap">'
            f"{label}&nbsp;{'&thinsp;'.join(parts)}</span>"
        )
    if not chips:
        return ""
    return (
        '<div style="display:flex;gap:5px;flex-wrap:wrap;margin:10px 0 6px;'
        "padding:8px 12px;background:var(--bg);border:1px solid var(--border);border-radius:8px;"
        'align-items:center">'
        '<span style="font-size:0.7rem;color:var(--muted);margin-right:4px;white-space:nowrap">'
        "Lights:</span>" + "".join(chips) + "</div>"
    )


def _fmt_loc(n: int | None) -> str:
    if n is None:
        return "—"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _render_loc_aggregate(repos: list[dict[str, Any]]) -> str:
    service_src = script_src = total_doc = total_cfg = 0
    service_src_repos = script_src_repos = 0
    for repo in repos:
        if not repo.get("has_data"):
            continue
        s = repo["summary"]
        src = s.get("latest_source_lines") or 0
        doc = s.get("latest_doc_lines") or 0
        cfg = s.get("latest_config_lines") or 0
        if repo.get("role") == "service":
            service_src += src
            if src:
                service_src_repos += 1
        else:
            script_src += src
            if src:
                script_src_repos += 1
        total_doc += doc
        total_cfg += cfg

    if not (service_src or script_src or total_doc or total_cfg):
        return ""

    def _chip(label: str, value: str, note: str = "") -> str:
        note_html = (
            f'<span style="font-size:0.65rem;color:var(--muted);margin-left:4px">{note}</span>'
            if note
            else ""
        )
        return (
            f'<span style="padding:4px 10px;border:1px solid var(--border);border-radius:999px;'
            f'background:var(--surface);font-size:0.75rem;color:var(--text);white-space:nowrap">'
            f'{label}&nbsp;<strong style="color:var(--text)">{value}</strong>{note_html}</span>'
        )

    chips = [
        _chip("Service src", _fmt_loc(service_src), f"{service_src_repos} repos"),
        _chip("Script src", _fmt_loc(script_src), f"{script_src_repos} repos"),
        _chip("Docs", _fmt_loc(total_doc)),
        _chip("Config", _fmt_loc(total_cfg)),
    ]
    total_src = service_src + script_src
    chips.insert(
        0,
        _chip("Total src", _fmt_loc(total_src)),
    )
    return (
        '<div style="display:flex;gap:6px;flex-wrap:wrap;margin:10px 0 6px;'
        "padding:8px 12px;background:var(--bg);border:1px solid var(--border);border-radius:8px;"
        'align-items:center">'
        '<span style="font-size:0.7rem;color:var(--muted);margin-right:4px;white-space:nowrap">'
        "Lines of Code:</span>" + "".join(chips) + "</div>"
    )


_VIEW_DESCRIPTIONS = {
    "system": "System-wide snapshots — CPU/mem/GPU from /proc &amp; nvidia-smi, averaged across all samples",
    "delta": "Resource change during <code>run</code> subcommand — how much the system shifted pre→post",
    "process": "Per-process-tree consumption via psutil — actual CPU &amp; RSS used by the spawned command",
}


def _tab_bar(current_view: str, port: int) -> str:
    tabs = []
    for view, label in _VIEW_LABELS.items():
        active = view == current_view
        bg = "var(--text)" if active else "var(--surface2)"
        color = "var(--surface)" if active else "var(--text)"
        tabs.append(
            f'<a href="/?view={view}" style="padding:6px 16px;border-radius:6px;'
            f"background:{bg};color:{color};text-decoration:none;font-size:0.8rem;"
            f'font-weight:{"700" if active else "500"}">{label}</a>'
        )
    return '<div style="display:flex;gap:6px;flex-wrap:wrap">' + "".join(tabs) + "</div>"


def _render_system_row(
    repo: dict[str, Any],
    max_repo_bytes: float,
    next_run_ts: float = 0.0,
) -> str:
    s = repo["summary"]
    st = repo["stoplight_system"]
    lights = st.get("lights", {})
    metrics = st.get("metrics", {})

    cpu = metrics.get("cpu_percent")
    load_ratio = metrics.get("loadavg_ratio")
    mem_ratio = metrics.get("memory_utilization_ratio")
    swap_ratio = metrics.get("swap_utilization_ratio")
    gpu = metrics.get("gpu_util_percent")
    gpu_mem_ratio = metrics.get("gpu_mem_utilization_ratio")
    repo_size = metrics.get("repo_size_bytes")
    mem_pct = mem_ratio * 100 if mem_ratio is not None else None
    swap_pct = swap_ratio * 100 if swap_ratio is not None else None
    gpu_mem_pct = gpu_mem_ratio * 100 if gpu_mem_ratio is not None else None
    load_pct = load_ratio * 100 if load_ratio is not None else None

    non_ignored_size = s.get("latest_git_non_ignored_size_bytes")
    tracked_size = s.get("latest_git_tracked_size_bytes")
    files = s.get("latest_git_tracked_file_count")
    dirty = s.get("latest_git_dirty_file_count")
    commits = s.get("latest_git_commit_count")
    dep_count = s.get("latest_dep_count")
    artefact_size = s.get("latest_artefact_size_bytes")
    source_lines = s.get("latest_source_lines")
    doc_lines = s.get("latest_doc_lines")
    config_lines = s.get("latest_config_lines")

    _cpu_t = DEFAULT_THRESHOLDS["cpu_percent"]
    _load_t = DEFAULT_THRESHOLDS["loadavg_ratio"]
    _mem_t = DEFAULT_THRESHOLDS["memory_utilization_ratio"]
    _swap_t = DEFAULT_THRESHOLDS["swap_utilization_ratio"]
    _gpu_t = DEFAULT_THRESHOLDS["gpu_util_percent"]
    _gpu_mem_t = DEFAULT_THRESHOLDS["gpu_mem_utilization_ratio"]
    own = thresholds_for(repo.get("limits", {}), "system")
    _sz_t = own["repo_size_bytes"]
    _art_t = own["artefact_size_bytes"]

    def _size_row(label: str, val: float | None, light: str = "unknown") -> str:
        bar = _gauge(val, max_repo_bytes, light, label=_fmt_bytes(val), **_sz_t)
        return (
            f'<div style="font-size:0.68rem;color:var(--muted);margin-top:4px">{label}</div>{bar}'
        )

    def _sub_gauge(label: str, pct: float | None, light: str, t: dict) -> str:
        green_max_pct = t["green_max"] * 100
        yellow_max_pct = t["yellow_max"] * 100
        g = _gauge(pct, 100, light, green_max=green_max_pct, yellow_max=yellow_max_pct)
        return f'<div style="font-size:0.65rem;color:var(--muted);margin-top:5px">{label}</div>{g}'

    dirty_span = f', <span style="color:var(--red)">{int(dirty)}\u2717</span>' if dirty else ""
    commit_span = (
        f'<div style="font-size:0.65rem;color:var(--muted)">{int(commits):,} commits</div>'
        if commits
        else ""
    )
    dep_span = (
        f'<div style="font-size:0.65rem;color:var(--muted)">{int(dep_count)} deps</div>'
        if dep_count
        else ""
    )
    loc_parts = []
    if source_lines:
        loc_parts.append(f"{_fmt_loc(int(source_lines))} src")
    if doc_lines:
        loc_parts.append(f"{_fmt_loc(int(doc_lines))} doc")
    if config_lines:
        loc_parts.append(f"{_fmt_loc(int(config_lines))} cfg")
    loc_span = (
        f'<div style="font-size:0.65rem;color:var(--muted)">{" · ".join(loc_parts)}</div>'
        if loc_parts
        else ""
    )
    repo_cell = (
        f'<div style="font-size:0.7rem;color:var(--muted)">'
        f"{int(files) if files else '—'} tracked{dirty_span}</div>"
        + commit_span
        + dep_span
        + loc_span
    )

    art_light = light_max(artefact_size, **_art_t) if artefact_size else "unknown"
    size_cell = (
        _size_row("total", repo_size, lights.get("repo_size", "unknown"))
        + _size_row("non-ignored", non_ignored_size, light_max(non_ignored_size, **_sz_t))
        + _size_row("tracked", tracked_size, light_max(tracked_size, **_sz_t))
        + (
            f'<div style="font-size:0.68rem;color:var(--muted);margin-top:4px">artefacts</div>'
            f"{_gauge(artefact_size, 1e9, art_light, label=_fmt_bytes(artefact_size), **_art_t)}"
            if artefact_size
            else ""
        )
    )

    mem_green = _mem_t["green_max"] * 100
    mem_yellow = _mem_t["yellow_max"] * 100
    mem_cell = _gauge(
        mem_pct, 100, lights.get("memory", "unknown"), green_max=mem_green, yellow_max=mem_yellow
    ) + _sub_gauge("swap", swap_pct, lights.get("swap", "unknown"), _swap_t)

    cpu_cell = _gauge(cpu, 100, lights.get("cpu", "unknown"), **_cpu_t) + _sub_gauge(
        "load avg", load_pct, lights.get("loadavg", "unknown"), _load_t
    )

    gpu_cell = _gauge(gpu, 100, lights.get("gpu", "unknown"), **_gpu_t) + _sub_gauge(
        "VRAM", gpu_mem_pct, lights.get("gpu_mem", "unknown"), _gpu_mem_t
    )

    return (
        f"<tr>"
        f"<td>{_name_cell(repo)}</td>"
        f"<td>{_status_cell(repo, 'system')}</td>"
        f"<td>{cpu_cell}</td>"
        f"<td>{mem_cell}</td>"
        f"<td>{gpu_cell}</td>"
        f"<td>{size_cell}</td>"
        f"<td>{repo_cell}</td>"
        f"<td>{_schedule_cell(repo, next_run_ts)}</td>"
        f"</tr>"
    )


def _name_cell(repo: dict[str, Any]) -> str:
    """Repo name with a red backlog badge when there are open items."""
    name = repo["name"]
    count = repo.get("backlog_open", 0)
    if count:
        badge = (
            f'<span title="{count} open backlog item(s)" '
            f'style="background:var(--red);color:var(--accent-ink);border-radius:10px;'
            f"padding:1px 6px;font-size:0.65rem;font-weight:700;"
            f'margin-left:6px;vertical-align:middle">{count}</span>'
        )
        return f"<strong>{name}</strong>{badge}"
    return f"<strong>{name}</strong>"


def _no_run_cell(repo: dict[str, Any], colspan: int) -> str:
    no_run_reason = repo.get("no_run_reason", "")
    run_command = repo.get("run_command", "")
    if no_run_reason:
        msg = f'<span style="color:var(--muted)">{no_run_reason}</span>'
    elif run_command:
        msg = f"Awaiting first run &mdash; <code>{run_command}</code>"
    else:
        msg = "No run command configured"
    return (
        f"<tr><td>{_name_cell(repo)}</td>"
        f'<td colspan="{colspan}" style="font-size:0.8rem">{msg}</td></tr>'
    )


def _schedule_cell(repo: dict[str, Any], next_run_ts: float, view: str = "system") -> str:
    """Render last-run and next-run schedule info for a repo."""
    now = time.time()
    last_ts = repo.get("last_run_ts")

    if last_ts is not None:
        last_rel = _fmt_rel_time(last_ts - now)  # negative → "X ago"
        last_str = f'<div style="font-size:0.72rem;color:var(--muted)">\u25b6 {last_rel}</div>'
    else:
        last_str = '<div style="font-size:0.72rem;color:var(--muted)">no data yet</div>'

    next_rel = _fmt_rel_time(next_run_ts - now)  # positive → "in X"
    next_str = (
        f'<div style="font-size:0.72rem;color:var(--text);margin-top:3px">\u23f0 {next_rel}</div>'
    )
    disabled = "disabled" if _RUN_STATE["running"] else ""
    query = urlencode({"repo": repo["name"], "view": view})
    update = (
        f'<form method="POST" action="/api/run-repo?{query.replace("&", "&amp;")}" '
        f'style="margin-top:4px"><button type="submit" {disabled} '
        f'style="font-size:0.7rem;cursor:pointer">Update</button></form>'
    )
    return last_str + next_str + update


def _fmt_signed_bytes(v: float | None) -> str | None:
    if v is None:
        return None
    sign = "+" if v >= 0 else ""
    return f"{sign}{_fmt_bytes(abs(v))}"


def _render_delta_row(repo: dict[str, Any], next_run_ts: float = 0.0) -> str:
    if not repo["has_delta"]:
        return _no_run_cell(repo, colspan=8)

    st = repo["stoplight_delta"]
    lights = st.get("lights", {})
    metrics = st.get("metrics", {})
    pair_count = repo["delta_summary"].get("pair_count", 0)

    cpu = metrics.get("avg_delta_cpu_percent")
    mem = metrics.get("avg_delta_memory_used_bytes")
    gpu = metrics.get("avg_delta_gpu_util_percent")
    disk_read = metrics.get("avg_delta_disk_io_read_bytes")
    disk_write = metrics.get("avg_delta_disk_io_write_bytes")
    net_recv = metrics.get("avg_delta_net_recv_bytes")
    net_sent = metrics.get("avg_delta_net_sent_bytes")

    cpu_label = f"{'+' if (cpu or 0) >= 0 else ''}{cpu:.1f}%" if cpu is not None else None
    gpu_label = f"{'+' if (gpu or 0) >= 0 else ''}{gpu:.1f}%" if gpu is not None else None

    def _clamp(v: float | None) -> float | None:
        return max(0.0, v) if v is not None else None

    _dt = thresholds_for(repo.get("limits", {}), "delta")

    def _delta_sub(
        label: str, v: float | None, max_v: float, light_key: str, thresh_key: str
    ) -> str:
        g = _gauge(
            _clamp(v),
            max_v,
            lights.get(light_key, "unknown"),
            label=_fmt_bytes(v),
            **_dt[thresh_key],
        )
        return f'<div style="font-size:0.65rem;color:var(--muted);margin-top:5px">{label}</div>{g}'

    cpu_gauge = _gauge(
        _clamp(cpu),
        100,
        lights.get("delta_cpu", "unknown"),
        label=cpu_label,
        **_dt["delta_cpu_percent"],
    )
    mem_gauge = _gauge(
        _clamp(mem),
        2e9,
        lights.get("delta_memory", "unknown"),
        label=_fmt_signed_bytes(mem),
        **_dt["delta_memory_used_bytes"],
    )
    gpu_gauge = _gauge(
        _clamp(gpu),
        100,
        lights.get("delta_gpu", "unknown"),
        label=gpu_label,
        **_dt["delta_gpu_util_percent"],
    )

    disk_cell = _delta_sub(
        "↓ read", disk_read, 5e9, "delta_disk_read", "delta_disk_io_read_bytes"
    ) + _delta_sub("↑ write", disk_write, 2e9, "delta_disk_write", "delta_disk_io_write_bytes")
    net_cell = _delta_sub(
        "↓ recv", net_recv, 500e6, "delta_net_recv", "delta_net_recv_bytes"
    ) + _delta_sub("↑ sent", net_sent, 500e6, "delta_net_sent", "delta_net_sent_bytes")

    return (
        f"<tr>"
        f"<td>{_name_cell(repo)}</td>"
        f"<td>{_status_cell(repo, 'delta')}</td>"
        f"<td>{cpu_gauge}</td>"
        f"<td>{mem_gauge}</td>"
        f"<td>{gpu_gauge}</td>"
        f"<td>{disk_cell}</td>"
        f"<td>{net_cell}</td>"
        f'<td style="color:var(--muted);font-size:0.75rem">{pair_count} pairs</td>'
        f"<td>{_schedule_cell(repo, next_run_ts, 'delta')}</td>"
        f"</tr>"
    )


def _fmt_runtime(s: float | None) -> str:
    if s is None:
        return "—"
    if s < 60:
        return f"{s:.1f}s"
    m, rem = divmod(int(s), 60)
    return f"{m}m {rem}s"


def _only_run_failed(stoplight: dict[str, Any]) -> bool:
    """True when a failed run is the only thing red, so nothing needs throttling."""
    red = [key for key, light in stoplight.get("lights", {}).items() if light == "red"]
    return red == ["run_failures"]


def _render_process_row(repo: dict[str, Any], next_run_ts: float = 0.0) -> str:
    if not repo["has_process"]:
        return _no_run_cell(repo, colspan=9)

    st = repo["stoplight_process"]
    lights = st.get("lights", {})
    metrics = st.get("metrics", {})
    rs = repo["run_summary"]
    qualifying = rs.get("qualifying_run_count", 0)

    avg_cpu = metrics.get("avg_proc_cpu_percent")
    peak_cpu = metrics.get("avg_proc_peak_cpu_percent")
    avg_rss = metrics.get("avg_proc_memory_rss_bytes")
    peak_rss = metrics.get("avg_proc_peak_memory_rss_bytes")
    avg_runtime = metrics.get("avg_runtime_seconds")
    peak_threads = metrics.get("avg_proc_peak_thread_count")
    major_faults = metrics.get("avg_proc_major_faults")
    invol_ctx = metrics.get("avg_proc_involuntary_ctx_switches")
    energy_j = rs.get("avg_proc_energy_joules")
    latest_rt = rs.get("latest_runtime_seconds")
    run_count = rs.get("run_count", 0)
    fail_count = rs.get("fail_count", 0)
    last_failed_at = rs.get("last_failed_at")
    last_failed_rc = rs.get("last_failed_returncode")
    last_run_at = rs.get("last_run_at")

    rt_sublabel = (
        f'<div style="font-size:0.65rem;color:var(--muted)">latest {_fmt_runtime(latest_rt)}</div>'
        if latest_rt is not None
        else ""
    )

    _pt = thresholds_for(repo.get("limits", {}), "process")
    rt_gauge = (
        _gauge(
            avg_runtime,
            300,
            lights.get("proc_runtime", "unknown"),
            label=_fmt_runtime(avg_runtime),
            **_pt["proc_avg_runtime_seconds"],
        )
        + rt_sublabel
    )

    def _extras_row(label: str, val: float | None, light: str, t: dict, fmt_fn=None) -> str:
        display = (
            fmt_fn(val)
            if (fmt_fn and val is not None)
            else (f"{int(val):,}" if val is not None else "—")
        )
        c = _LIGHT_COLOR.get(light, "var(--muted)")
        return (
            f'<div style="font-size:0.65rem;color:var(--muted);margin-top:4px">{label}</div>'
            f'<div style="font-size:0.78rem;color:{c}">{display}</div>'
        )

    def _fmt_energy(j: float) -> str:
        return f"{j:.1f} J" if j >= 1.0 else f"{j * 1000:.0f} mJ"

    extras_cell = (
        _extras_row(
            "threads peak",
            peak_threads,
            lights.get("proc_threads", "unknown"),
            _pt["proc_peak_thread_count"],
        )
        + _extras_row(
            "major faults",
            major_faults,
            lights.get("proc_major_faults", "unknown"),
            _pt["proc_major_faults"],
        )
        + _extras_row(
            "invol ctx sw",
            invol_ctx,
            lights.get("proc_invol_ctx", "unknown"),
            _pt["proc_involuntary_ctx_switches"],
        )
        + _extras_row("energy", energy_j, "unknown", {}, fmt_fn=_fmt_energy)
    )

    # Last-run / failure summary appended below the numeric extras.
    if last_failed_at is not None:
        fail_color = "var(--red)"
        fail_label = f"exit {last_failed_rc}" if last_failed_rc is not None else "failed"
        extras_cell += (
            f'<div style="font-size:0.65rem;color:var(--muted);margin-top:6px">last fail</div>'
            f'<div style="font-size:0.78rem;color:{fail_color}">'
            f"{_fmt_age(last_failed_at)} ({fail_label})</div>"
        )
    success_count = run_count - fail_count
    if run_count:
        rate_pct = round(success_count / run_count * 100)
        rate_color = (
            "var(--green)"
            if rate_pct == 100
            else ("var(--yellow)" if rate_pct >= 80 else "var(--red)")
        )
        extras_cell += (
            f'<div style="font-size:0.65rem;color:var(--muted);margin-top:4px">success rate</div>'
            f'<div style="font-size:0.78rem;color:{rate_color}">'
            f"{rate_pct}% ({success_count}/{run_count})</div>"
        )
    last_run_suffix = ""
    if last_run_at:
        last_run_suffix = f"<br><span style='color:var(--muted)'>{_fmt_age(last_run_at)}</span>"

    return (
        f"<tr>"
        f"<td>{_name_cell(repo)}</td>"
        f"<td>{_status_cell(repo, 'process')}</td>"
        f"<td>{_gauge(avg_cpu, 100, lights.get('proc_avg_cpu', 'unknown'), **_pt['proc_avg_cpu_percent'])}</td>"
        f"<td>{_gauge(peak_cpu, 100, lights.get('proc_peak_cpu', 'unknown'), **_pt['proc_peak_cpu_percent'])}</td>"
        f"<td>{_gauge(avg_rss, 4e9, lights.get('proc_avg_rss', 'unknown'), label=_fmt_bytes(avg_rss), **_pt['proc_avg_memory_rss_bytes'])}</td>"
        f"<td>{_gauge(peak_rss, 4e9, lights.get('proc_peak_rss', 'unknown'), label=_fmt_bytes(peak_rss), **_pt['proc_peak_memory_rss_bytes'])}</td>"
        f"<td>{rt_gauge}</td>"
        f"<td>{extras_cell}</td>"
        f'<td style="color:var(--muted);font-size:0.75rem">{qualifying} runs'
        f"{last_run_suffix}"
        f"</td>"
        f"<td>{_schedule_cell(repo, next_run_ts, 'process')}</td>"
        f"</tr>"
    )


def _tail_log(log_path: Path | None, lines: int = 1) -> str:
    """Return the last N non-empty lines from a log file, HTML-escaped."""
    if not log_path or not log_path.exists():
        return ""
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
        tail = [ln for ln in text.splitlines() if ln.strip()][-lines:]
        return " &mdash; ".join(
            ln.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") for ln in tail
        )
    except OSError:
        return ""


def _run_button(view: str = "system") -> str:
    """Render the 'Run All Snapshots' button with current run state."""
    running = _RUN_STATE["running"]
    last_exit = _RUN_STATE["last_exit"]
    last_finished = _RUN_STATE["last_finished"]
    started_at = _RUN_STATE["started_at"]
    log_path: Path | None = _RUN_STATE["log_path"]

    if running:
        elapsed = int(time.time() - (started_at or time.time()))
        label = f"Running\u2026 {elapsed}s"
        btn_style = "background:var(--muted);color:var(--accent-ink);cursor:not-allowed"
        disabled = "disabled"
        last_line = _tail_log(log_path)
        status = (
            f'<span style="color:var(--muted);font-size:0.72rem;margin-left:10px">{last_line}</span>'
            if last_line
            else ""
        )
    else:
        label = "Run All Snapshots"
        btn_style = "background:var(--text);color:var(--surface);cursor:pointer"
        disabled = ""
        status = ""
        if last_finished is not None:
            finished_str = time.strftime("%H:%M:%S", time.localtime(last_finished))
            if last_exit == 0:
                status = f'<span style="color:var(--green);font-size:0.75rem;margin-left:10px">\u2713 OK at {finished_str}</span>'
            else:
                last_line = _tail_log(log_path)
                detail = f" &mdash; {last_line}" if last_line else ""
                status = (
                    f'<span style="color:var(--red);font-size:0.75rem;margin-left:10px">'
                    f"\u2717 Failed (exit {last_exit}) at {finished_str}{detail}</span>"
                )

    return (
        f'<form method="POST" action="/api/run-all?view={view}" style="display:inline">'
        f'<button type="submit" {disabled} style="padding:6px 14px;border:none;border-radius:6px;'
        f'font-size:0.8rem;font-weight:600;{btn_style}">{label}</button>'
        f"</form>{status}"
    )


def _build_live_payload(disk_path: str | None = None) -> dict[str, Any]:
    snap = collect_host_resource_snapshot(path=disk_path or "/")
    d = asdict(snap)
    # Derived ratios for easy JS consumption
    if d.get("memory_used_bytes") and d.get("memory_total_bytes"):
        d["memory_pct"] = d["memory_used_bytes"] / d["memory_total_bytes"] * 100
    if d.get("disk_used_bytes") and d.get("disk_total_bytes"):
        d["disk_pct"] = d["disk_used_bytes"] / d["disk_total_bytes"] * 100
    if d.get("swap_used_bytes") and d.get("swap_total_bytes"):
        d["swap_pct"] = d["swap_used_bytes"] / d["swap_total_bytes"] * 100
    if d.get("gpu_mem_used_mb") and d.get("gpu_mem_total_mb"):
        d["gpu_mem_pct"] = d["gpu_mem_used_mb"] / d["gpu_mem_total_mb"] * 100
    cpu_count = d.get("cpu_count") or 1
    if d.get("loadavg_1m") is not None:
        d["loadavg_ratio_pct"] = d["loadavg_1m"] / cpu_count * 100
    return d


_LIVE_PANEL_HTML = """\
<div id="live-panel" style="margin:10px 0 6px;padding:10px 14px;background:var(--bg);
  border:1px solid var(--accent);border-radius:8px">
  <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:8px">
    <span id="live-dot" style="width:8px;height:8px;border-radius:50%;background:var(--green);
      display:inline-block;flex-shrink:0"></span>
    <strong style="font-size:0.8rem;color:var(--accent)">Live System</strong>
    <select id="live-interval-select"
      onchange="window._tachLive.setInterval(this.value)"
      style="font-size:0.75rem;padding:2px 6px;border:1px solid var(--accent);
        border-radius:4px;background:var(--surface);color:var(--text)">
      <option value="5">5 s</option>
      <option value="10">10 s</option>
      <option value="30">30 s</option>
      <option value="60" selected>60 s</option>
      <option value="120">2 m</option>
      <option value="300">5 m</option>
      <option value="0">Off</option>
    </select>
    <span id="live-age" style="font-size:0.7rem;color:var(--muted)">—</span>
  </div>
  <div id="live-metrics" style="font-size:0.78rem;color:var(--text);
    display:flex;gap:6px 16px;flex-wrap:wrap;align-items:baseline">
    <span style="color:var(--muted)">Awaiting first poll…</span>
  </div>
</div>
<script>
(function() {
  var _timer = null, _ageTimer = null, _lastMs = null;

  function _c(pct, g, y) {
    return pct == null ? 'var(--muted)' : pct <= g ? 'var(--green)' : pct <= y ? 'var(--yellow)' : 'var(--red)';
  }
  function _bar(pct, g, y) {
    if (pct == null) return '';
    var clamped = Math.min(100, Math.max(0, pct));
    return '<span style="display:inline-block;width:52px;height:5px;background:var(--surface2);' +
      'border-radius:3px;vertical-align:middle;margin:0 3px">' +
      '<span style="display:block;width:' + clamped + '%;height:100%;background:' +
      _c(pct, g, y) + ';border-radius:3px"></span></span>';
  }
  function _m(label, val, bar) {
    return '<span style="white-space:nowrap">' + label + '&thinsp;' +
      (bar || '') + '<strong>' + val + '</strong></span>';
  }
  function _pct(v) { return v == null ? '—' : v.toFixed(1) + '%'; }
  function _uptime(s) {
    if (s == null) return '—';
    s = Math.floor(s);
    var d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
    return d ? d + 'd ' + h + 'h' : h ? h + 'h ' + m + 'm' : m + 'm';
  }

  function render(d) {
    var parts = [];
    var cpu = d.cpu_percent;
    parts.push(_m('CPU', _pct(cpu), _bar(cpu, 60, 85)));
    var load = d.loadavg_ratio_pct;
    parts.push(_m('Load', _pct(load), _bar(load, 70, 90)));
    var mem = d.memory_pct;
    parts.push(_m('Mem', _pct(mem), _bar(mem, 70, 85)));
    var swp = d.swap_pct;
    if (swp != null && swp > 0) parts.push(_m('Swap', _pct(swp), _bar(swp, 10, 40)));
    var dsk = d.disk_pct;
    parts.push(_m('Disk', _pct(dsk), _bar(dsk, 75, 90)));
    if (d.gpu_detected) {
      parts.push(_m('GPU', _pct(d.gpu_util_percent), _bar(d.gpu_util_percent, 50, 80)));
      parts.push(_m('VRAM', _pct(d.gpu_mem_pct), _bar(d.gpu_mem_pct, 70, 90)));
      if (d.gpu_temp_celsius != null) parts.push(_m('GPU°C', d.gpu_temp_celsius.toFixed(0) + '°', null));
      if (d.gpu_fan_pct != null) parts.push(_m('GPU Fan', d.gpu_fan_pct.toFixed(0) + '%', null));
    }
    if (d.cpu_temp_celsius != null) parts.push(_m('CPU°C', d.cpu_temp_celsius.toFixed(0) + '°', null));
    if (d.fan_rpm_max != null) parts.push(_m('Fan', d.fan_rpm_max.toLocaleString() + ' RPM', null));
    parts.push(_m('Procs', d.process_count != null ? d.process_count.toLocaleString() : '—', null));
    parts.push(_m('Up', _uptime(d.uptime_seconds), null));
    document.getElementById('live-metrics').innerHTML = parts.join(
      '<span style="color:var(--surface);margin:0 2px">|</span>');
  }

  function poll() {
    fetch('/api/live')
      .then(function(r) { return r.json(); })
      .then(function(d) { _lastMs = Date.now(); render(d); })
      .catch(function() {});
  }

  window._tachLive = {
    setInterval: function(secs) {
      if (_timer) clearInterval(_timer);
      var n = parseInt(secs, 10);
      document.getElementById('live-interval-select').value = secs;
      if (n > 0) { poll(); _timer = setInterval(poll, n * 1000); }
    }
  };

  // Age counter
  _ageTimer = setInterval(function() {
    var el = document.getElementById('live-age');
    if (!el || !_lastMs) return;
    var s = Math.round((Date.now() - _lastMs) / 1000);
    el.textContent = s < 3 ? 'just now' : s + 's ago';
  }, 1000);

  // Kick off at 60 s
  window._tachLive.setInterval(60);
})();
</script>"""


def _settings_path(tachometer_root: Path) -> Path:
    return tachometer_root / "config" / "tachometer" / "settings.toml"


def _render_admin_page(tachometer_root: Path, saved: bool = False) -> str:
    s_path = _settings_path(tachometer_root)
    cfg = load_settings(s_path)
    ret = cfg.get("retention", {})
    sample_days = int(ret.get("sample_days", 365))
    run_days = int(ret.get("run_days", 365))
    backlog_days = int(ret.get("backlog_resolved_days", 365))
    saved_banner = (
        '<div style="background:var(--green-dim);border:1px solid var(--green);border-radius:6px;'
        'padding:8px 14px;margin-bottom:16px;color:var(--green);font-size:0.82rem">'
        "&#10003; Settings saved successfully.</div>"
        if saved
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Tachometer — Admin</title>
<link rel="stylesheet" href="/_portfolio/theme.css">
<script src="/_portfolio/theme.js"></script>
<style>
  *{{box-sizing:border-box;margin:0;padding:0}}
  body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
        background:var(--bg);color:var(--text);padding:24px;font-size:14px;max-width:640px}}
  h1{{font-size:1.3rem;font-weight:700;margin-bottom:4px}}
  .sub{{color:var(--muted);font-size:0.8rem;margin-bottom:20px}}
  .card{{background:var(--surface);border:1px solid var(--border);border-radius:10px;
         padding:20px 24px;box-shadow:0 1px 3px rgba(0,0,0,.06)}}
  h2{{font-size:0.9rem;font-weight:700;text-transform:uppercase;letter-spacing:.05em;
      color:var(--text);margin-bottom:14px}}
  .field{{margin-bottom:16px}}
  label{{display:block;font-size:0.82rem;font-weight:600;color:var(--text);margin-bottom:4px}}
  .hint{{font-size:0.72rem;color:var(--muted);margin-top:3px}}
  input[type=number]{{width:120px;padding:6px 10px;border:1px solid var(--border);
    border-radius:6px;font-size:0.85rem;color:var(--text)}}
  input[type=number]:focus{{outline:2px solid var(--accent);border-color:var(--accent)}}
  .actions{{display:flex;gap:10px;align-items:center;margin-top:20px}}
  button{{padding:8px 18px;background:var(--text);color:var(--surface);border:none;
          border-radius:6px;font-size:0.82rem;font-weight:600;cursor:pointer}}
  button:hover{{background:var(--text)}}
  a.back{{color:var(--muted);font-size:0.8rem;text-decoration:none}}
  a.back:hover{{color:var(--text)}}
  code{{background:var(--bg);padding:1px 5px;border-radius:3px;font-size:0.75rem}}
</style>
  <script src="/_portfolio/chrome.js" defer></script>
</head>
<body>
<h1>&#9881;&#65039; Tachometer Admin</h1>
<div class="sub"><a class="back" href="/">&#8592; Back to dashboard</a></div>
{saved_banner}
<div class="card">
  <h2>Data Retention</h2>
  <p style="font-size:0.78rem;color:var(--muted);margin-bottom:16px">
    Controls how long historical data is kept in <code>.tachometer/</code> directories.
    Settings are stored in <code>config/tachometer/settings.toml</code>.
  </p>
  <form method="POST" action="/admin/settings">
    <div class="field">
      <label for="sample_days">Snapshot sample retention (days)</label>
      <input type="number" id="sample_days" name="sample_days" min="1" max="3650"
             value="{sample_days}">
      <div class="hint">How long to keep individual snapshot samples in profile.json.</div>
    </div>
    <div class="field">
      <label for="run_days">Run record retention (days)</label>
      <input type="number" id="run_days" name="run_days" min="1" max="3650"
             value="{run_days}">
      <div class="hint">How long to keep profiled-run records (pre/post pairs and psutil data).</div>
    </div>
    <div class="field">
      <label for="backlog_resolved_days">Resolved backlog entry retention (days)</label>
      <input type="number" id="backlog_resolved_days" name="backlog_resolved_days"
             min="1" max="3650" value="{backlog_days}">
      <div class="hint">How long to keep auto-resolved backlog items before they are pruned.</div>
    </div>
    <div class="actions">
      <button type="submit">Save Settings</button>
      <a class="back" href="/">Cancel</a>
    </div>
  </form>
</div>
<div style="margin-top:12px;font-size:0.7rem;color:var(--muted)">
  Settings file: {s_path}
</div>
</body>
</html>"""


def _render_dashboard(
    repos: list[dict[str, Any]],
    host: dict[str, Any],
    agent_utilization: dict[str, Any],
    fedora_debug: dict[str, Any],
    port: int,
    view: str = "system",
    tachometer_root: Path = Path("."),
) -> str:
    view = view if view in _VIEW_LABELS else "system"

    # Portfolio light — use the active view's repo stoplights
    stoplight_key = f"stoplight_{view}"
    has_key = f"has_{view}" if view != "system" else "has_data"
    all_lights = {r[stoplight_key].get("overall_light", "unknown") for r in repos if r.get(has_key)}
    portfolio_light = worst_light({i: light for i, light in enumerate(all_lights)})  # type: ignore[arg-type]
    portfolio_color = _LIGHT_COLOR.get(portfolio_light, "var(--muted)")
    portfolio_label = {
        "green": "All Systems Normal",
        "yellow": "Watch — Pressure Detected",
        "red": "Throttle — Overloaded",
        "unknown": "Awaiting Data",
    }.get(portfolio_light, "Awaiting Data")
    red = [r[stoplight_key] for r in repos if r[stoplight_key].get("overall_light") == "red"]
    if red and all(_only_run_failed(stoplight) for stoplight in red):
        portfolio_label = "Failing — A Profiled Run Failed"
    host_banner = _render_host_banner(host)
    agent_utilization_banner = _render_agent_utilization_banner(agent_utilization)
    fedora_debug_banner = _render_fedora_debug_banner(fedora_debug)
    tally_html = _render_light_tally(
        _compute_light_tally(repos, view), _compute_flicker_tally(repos, view)
    )
    loc_html = _render_loc_aggregate(repos)
    live_panel = _LIVE_PANEL_HTML

    # Dynamic gauge scale — largest total repo size = 100% bar width.
    max_repo_bytes = (
        max(
            (r["summary"].get("latest_repo_size_bytes") or 0 for r in repos if r["has_data"]),
            default=1,
        )
        or 1
    )

    # Schedule: compute once, share across all rows
    schedule_hours = _load_schedule_hours(tachometer_root)
    next_run_ts = _next_schedule_ts(schedule_hours)

    # Column headers per view
    if view == "system":
        headers = "<th>Repository</th><th>Status</th><th>CPU % (sys)</th><th>Memory % (sys)</th><th>GPU % (sys)</th><th>Repo Size</th><th>Repo</th><th>Schedule</th>"
    elif view == "delta":
        headers = "<th>Repository</th><th>Status</th><th>ΔCPU %</th><th>ΔMemory</th><th>ΔGPU %</th><th>ΔDisk I/O</th><th>ΔNetwork</th><th>Pairs</th><th>Schedule</th>"
    else:
        headers = "<th>Repository</th><th>Status</th><th>Avg CPU %</th><th>Peak CPU %</th><th>Avg RSS</th><th>Peak RSS</th><th>Avg Runtime</th><th>Extras</th><th>Runs</th><th>Schedule</th>"

    rows = []
    current_category = None
    col_count = headers.count("<th>")
    for repo in repos:
        cat = repo["category"]
        if cat != current_category:
            current_category = cat
            rows.append(
                f'<tr><td colspan="{col_count}" style="background:var(--bg);font-size:0.7rem;'
                f"font-weight:700;color:var(--muted);text-transform:uppercase;"
                f'letter-spacing:.08em;padding:6px 14px">{cat}</td></tr>'
            )

        if view == "system":
            if not repo["has_data"]:
                rows.append(
                    f"<tr><td>{_name_cell(repo)}</td>"
                    f'<td colspan="{col_count - 1}" style="color:var(--muted);font-size:0.8rem">No data — '
                    f"run ./scripts/run_tachometer_profile.sh snapshot</td></tr>"
                )
                continue
            rows.append(_render_system_row(repo, max_repo_bytes, next_run_ts=next_run_ts))
        elif view == "delta":
            rows.append(_render_delta_row(repo, next_run_ts=next_run_ts))
        else:
            rows.append(_render_process_row(repo, next_run_ts=next_run_ts))

    rows_html = "\n".join(rows)
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    tab_bar = _tab_bar(view, port)
    view_desc = _VIEW_DESCRIPTIONS[view]
    run_btn = _run_button(view)
    refresh_interval = 3 if _RUN_STATE["running"] else 60

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="{refresh_interval}">
<title>Tachometer — Portfolio Dashboard</title>
<link rel="stylesheet" href="/_portfolio/theme.css">
<script src="/_portfolio/theme.js"></script>
<style>
  *{{box-sizing:border-box;margin:0;padding:0}}
  body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
        background:var(--bg);color:var(--text);padding:24px;font-size:14px}}
  h1{{font-size:1.4rem;font-weight:700}}
  .sub{{color:var(--muted);font-size:0.8rem;margin-top:2px;margin-bottom:12px}}
  .desc{{color:var(--muted);font-size:0.78rem;margin-bottom:14px;font-style:italic}}
  .banner{{display:flex;align-items:center;gap:12px;padding:12px 18px;
           border-radius:10px;background:var(--surface);margin-bottom:22px;
           border:2px solid {portfolio_color};box-shadow:0 1px 3px rgba(0,0,0,.07)}}
  .bdot{{width:18px;height:18px;border-radius:50%;background:{portfolio_color};flex-shrink:0}}
  .blabel{{font-size:1rem;font-weight:600;color:{portfolio_color}}}
  table{{width:100%;border-collapse:collapse;background:var(--surface);border-radius:10px;
         box-shadow:0 1px 3px rgba(0,0,0,.07);overflow:hidden}}
  th{{background:var(--text);color:var(--surface);padding:9px 14px;text-align:left;
      font-size:0.7rem;font-weight:600;text-transform:uppercase;letter-spacing:.06em}}
  td{{padding:9px 14px;border-bottom:1px solid var(--border);vertical-align:middle}}
  tr:last-child td{{border-bottom:none}}
  tr:hover td{{background:var(--bg)}}
  .table-scroll{{max-width:100%;overflow-x:auto;overscroll-behavior-inline:contain}}
  @media (max-width:600px){{
    body{{padding:12px}}
    th,td{{padding:7px 8px}}
  }}
  .foot{{color:var(--muted);font-size:0.7rem;text-align:right;margin-top:10px}}
  a{{color:var(--accent)}}
  code{{background:var(--bg);padding:1px 4px;border-radius:3px;font-size:0.75rem}}
</style>
  <script src="/_portfolio/chrome.js" defer></script>
</head>
<body>
<h1>&#127950; Tachometer</h1>
<div class="sub">
  Portfolio resource monitor &middot; auto-refreshes every 60 s &middot;
  <a href="/api/status">JSON API</a> &middot;
  <a href="/thermal">Thermal history</a> &middot;
  <a href="/latency">Service latency</a> &middot;
  <a href="/admin">Admin</a>
</div>
<div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:12px;flex-wrap:wrap;gap:8px">
  {tab_bar}
  {run_btn}
</div>
<div class="desc">{view_desc}</div>
<div class="banner">
  <div style="display:flex;align-items:center;gap:12px;justify-content:space-between;flex-wrap:wrap;width:100%">
    <div style="display:flex;align-items:center;gap:12px">
      <div class="bdot"></div>
      <div>
        <div class="blabel">{portfolio_label}</div>
        <div style="font-size:0.78rem;color:var(--muted)">Portfolio {view} aggregate</div>
      </div>
    </div>
    <div style="display:flex;flex-direction:column;align-items:flex-end;gap:8px">
      {host_banner}
      {agent_utilization_banner}
      {fedora_debug_banner}
    </div>
  </div>
</div>
{live_panel}
{loc_html}
{tally_html}
<div class="table-scroll" role="region" aria-label="Repository metrics" tabindex="0">
<table>
<thead>
<tr>
  {headers}
</tr>
</thead>
<tbody>
{rows_html}
</tbody>
</table>
</div>
<div class="foot">Updated {now} &middot; :{port}</div>
</body>
</html>"""


# ---------------------------------------------------------------------------
# JSON API
# ---------------------------------------------------------------------------


def _build_api_payload(
    repos: list[dict[str, Any]],
    host: dict[str, Any],
    agent_utilization: dict[str, Any],
    fedora_debug: dict[str, Any],
) -> dict[str, Any]:
    all_lights = {
        r["stoplight_system"].get("overall_light", "unknown") for r in repos if r["has_data"]
    }
    portfolio_light = worst_light({i: light for i, light in enumerate(all_lights)})  # type: ignore[arg-type]
    return {
        "timestamp": time.time(),
        "system_light": portfolio_light,
        "system_backoff_action": backoff_action(portfolio_light),
        "portfolio_light": portfolio_light,
        "portfolio_backoff_action": backoff_action(portfolio_light),
        "host_light": host["stoplight_host"].get("overall_light", "unknown"),
        "host": {
            "has_data": host["has_data"],
            "summary": host["summary"],
            "stoplight": host["stoplight_host"],
            "history": _history_summary(host.get("history", [])),
        },
        "agent_utilization_light": agent_utilization.get("overall_light", "unknown"),
        "agent_utilization": {
            "has_data": agent_utilization["has_data"],
            "snapshot": agent_utilization["snapshot"],
            "overall_light": agent_utilization.get("overall_light", "unknown"),
        },
        "fedora_debug_light": fedora_debug.get("overall_light", "unknown"),
        "fedora_debug": {
            "has_data": fedora_debug["has_data"],
            "signals": fedora_debug["signals"],
            "overall_light": fedora_debug.get("overall_light", "unknown"),
        },
        "repos": [
            {
                "name": r["name"],
                "category": r["category"],
                "has_data": r["has_data"],
                "has_delta": r["has_delta"],
                "has_process": r["has_process"],
                "stoplight_system": r["stoplight_system"],
                "stoplight_delta": r["stoplight_delta"],
                "stoplight_process": r["stoplight_process"],
                "history": {
                    view: _history_summary(history)
                    for view, history in r.get("history", {}).items()
                },
                "limits": r.get("limits", {}),
                "backlog_open": r["backlog_open"],
                "backlog": r["backlog"],
            }
            for r in repos
        ],
    }


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------


class _Handler(BaseHTTPRequestHandler):
    tachometer_root: Path = Path(".")
    host_summary_path: Path = Path(".tachometer/host-summary.json")
    port: int = 5100

    def _send(
        self, body: str, content_type: str = "text/html; charset=utf-8", status: int = 200
    ) -> None:
        encoded = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _send_portfolio(self) -> None:
        """The portfolio theme and top bar files, when no Caddy in front answers them."""
        asset = _portfolio_site().response(self.path)
        if asset is None:
            self._send("not found", "text/plain; charset=utf-8", 404)
            return
        body, content_type = asset
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    # Hostnames besides loopback that this server answers to, and whether to check at all.
    allowed_hosts: frozenset[str] = frozenset()
    enforce_host: bool = True

    def _host_refused(self) -> bool:
        """Answer 403 and return True when the request's Host is not expected."""
        # The site's own names are re-read per request, so a store change needs no restart.
        allowed = self.allowed_hosts | _portfolio_site().allowed_hosts()
        if not self.enforce_host or _host_header_allowed(self.headers, allowed):
            return False
        self._send("Forbidden: unexpected Host header", "text/plain", 403)
        return True

    def do_GET(self) -> None:
        if self._host_refused():
            return
        if self.path.startswith("/_portfolio/"):
            self._send_portfolio()
            return
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        view = qs.get("view", ["system"])[0]

        if parsed.path == "/api/update-rate":
            summary = "current: files are re-read when they change"
            self._send(json.dumps({"summary": summary, "settings": {}}), "application/json")
            return

        if parsed.path == "/api/live":
            self._send(
                json.dumps(
                    _build_live_payload(str(self.__class__.tachometer_root)),
                    indent=2,
                ),
                "application/json",
            )
            return

        if parsed.path in ("/thermal", "/api/thermal"):
            from . import thermal

            range_key = qs.get("range", ["24h"])[0]
            root = self.__class__.tachometer_root
            if parsed.path == "/thermal":
                message = qs.get("msg", [""])[0][:300] or None
                self._send(
                    thermal.render_page(
                        root, range_key, message=message, message_ok=qs.get("ok") == ["1"]
                    )
                )
            else:
                self._send(
                    json.dumps(thermal.build_payload(root, range_key), indent=2),
                    "application/json",
                )
            return

        if parsed.path in ("/latency", "/api/latency"):
            from . import latency_page

            root = self.__class__.tachometer_root
            if parsed.path == "/latency":
                message = qs.get("msg", [""])[0][:300] or None
                self._send(
                    latency_page.render_page(
                        root, message=message, message_ok=qs.get("ok") == ["1"]
                    )
                )
            else:
                self._send(
                    json.dumps(latency_page.build_payload(root), indent=2), "application/json"
                )
            return

        if parsed.path == "/admin":
            saved = "saved" in qs
            self._send(_render_admin_page(self.__class__.tachometer_root, saved=bool(saved)))
            return

        repos = gather_repo_data(self.__class__.tachometer_root)
        host = gather_host_data(self.__class__.host_summary_path)
        agent_utilization = gather_agent_utilization_data(
            _agent_utilization_sidecar_path(self.__class__.tachometer_root)
        )
        fedora_debug = gather_fedora_debug_data(
            _fedora_debug_sidecar_path(self.__class__.tachometer_root)
        )
        if parsed.path == "/api/status":
            self._send(
                json.dumps(
                    _build_api_payload(repos, host, agent_utilization, fedora_debug),
                    indent=2,
                ),
                "application/json",
            )
        elif parsed.path in ("/", "/index.html"):
            self._send(
                _render_dashboard(
                    repos,
                    host,
                    agent_utilization,
                    fedora_debug,
                    self.__class__.port,
                    view=view,
                    tachometer_root=self.__class__.tachometer_root,
                )
            )
        else:
            self._send("Not Found", "text/plain", 404)

    def do_POST(self) -> None:
        if self._host_refused():
            return
        if not _same_origin_request(self.headers):
            self._send("Forbidden", "text/plain", 403)
            return
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        view = qs.get("view", ["system"])[0]
        if parsed.path == "/api/run-all":
            _start_snapshot_run(self.__class__.tachometer_root)
            # Redirect back to dashboard (303 See Other so browser does a GET)
            self.send_response(303)
            self.send_header("Location", f"/?view={view}")
            self.end_headers()
        elif parsed.path == "/api/run-repo":
            root = self.__class__.tachometer_root
            name = qs.get("repo", [""])[0]
            known = {"tachometer", *(r.get("name") for r in _load_downstream_repos(root))}
            if name not in known:
                self._send("Unknown repo", "text/plain", 404)
                return
            _start_snapshot_run(root, name)
            self.send_response(303)
            self.send_header("Location", f"/?{urlencode({'view': view})}")
            self.end_headers()
        elif parsed.path in ("/latency/probe", "/latency/startup"):
            from . import latency_page

            length = min(int(self.headers.get("Content-Length", "0")), 4096)
            form = parse_qs(self.rfile.read(length).decode("utf-8") if length else "")
            root = self.__class__.tachometer_root
            if parsed.path == "/latency/probe":
                ok, message = latency_page.start_probe(root)
            else:
                ok, message = latency_page.start_startup(root, form.get("service", [""])[0])
            query = urlencode({"msg": message, "ok": "1" if ok else "0"})
            self.send_response(303)
            self.send_header("Location", f"/latency?{query}")
            self.end_headers()
        elif parsed.path == "/thermal/limiters":
            length = int(self.headers.get("Content-Length", "0"))
            form = parse_qs(self.rfile.read(length).decode("utf-8") if length else "")
            self._change_limiter(form)
        elif parsed.path == "/thermal/temperature-limits":
            length = int(self.headers.get("Content-Length", "0"))
            form = parse_qs(self.rfile.read(length).decode("utf-8") if length else "")
            self._change_temperature_limits(form)
        elif parsed.path == "/admin/settings":
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length).decode("utf-8") if length else ""
            form = parse_qs(body)

            def _int_field(key: str, default: int) -> int:
                vals = form.get(key, [])
                try:
                    return max(1, int(vals[0])) if vals else default
                except (ValueError, IndexError):
                    return default

            new_settings = {
                "retention": {
                    "sample_days": _int_field("sample_days", 365),
                    "run_days": _int_field("run_days", 365),
                    "backlog_resolved_days": _int_field("backlog_resolved_days", 365),
                }
            }
            save_settings(_settings_path(self.__class__.tachometer_root), new_settings)
            self.send_response(303)
            self.send_header("Location", "/admin?saved=1")
            self.end_headers()
        else:
            self._send("Not Found", "text/plain", 404)

    def _change_temperature_limits(self, form: dict[str, list[str]]) -> None:
        """Write edited temperature limits to the configuration files that hold them."""
        from . import thermal

        range_key = form.get("range", ["24h"])[0]
        range_key = range_key if range_key in thermal.RANGES else "24h"
        ok, message = thermal.save_temperature_limits(
            self.__class__.tachometer_root, {key: value[0] for key, value in form.items()}
        )
        query = urlencode({"range": range_key, "msg": message, "ok": "1" if ok else "0"})
        self.send_response(303)
        self.send_header("Location", f"/thermal?{query}")
        self.end_headers()

    def _change_limiter(self, form: dict[str, list[str]]) -> None:
        """Apply one limiter change through the root helper, then resample the host."""
        from . import limiters, thermal

        range_key = form.get("range", ["24h"])[0]
        range_key = range_key if range_key in thermal.RANGES else "24h"
        setting = form.get("setting", [""])[0]
        value = form.get("value", [""])[0]
        if setting == "disk":
            # Only fields that differ from what the page showed are applied.
            changed = [
                (
                    form.get(field, [""])[0]
                    if form.get(field, [""])[0] != form.get(f"was_{field}", [""])[0]
                    else ""
                )
                for field in ("scheduler", "read_ahead")
            ]
            value = "|".join([form.get("dev", [""])[0], *changed])
        elif setting == "disk_reset":
            value = form.get("dev", [""])[0]
        ok, message = limiters.apply_setting(setting, value)
        if ok:
            # Record the new state now instead of waiting up to five minutes.
            with contextlib.suppress(Exception):
                root = self.__class__.tachometer_root
                thermal.append_sample(thermal.samples_path(root), thermal.collect_sample())
        query = urlencode({"range": range_key, "msg": message, "ok": "1" if ok else "0"})
        self.send_response(303)
        self.send_header("Location", f"/thermal?{query}")
        self.end_headers()

    def log_message(self, fmt: str, *args: Any) -> None:  # silence default access log
        pass


def serve(
    tachometer_root: Path,
    *,
    host: str = "127.0.0.1",
    host_summary_path: Path | None = None,
    port: int = 5100,
    allow_remote: bool = False,
    allowed_hosts: Any = (),
) -> None:
    """Start the dashboard HTTP server (blocking)."""
    _validate_bind_host(host, allow_remote=allow_remote)
    hosts = _load_allowed_hosts(tachometer_root, allowed_hosts)
    handler = type(
        "Handler",
        (_Handler,),
        {
            "tachometer_root": tachometer_root,
            "host_summary_path": host_summary_path
            or (tachometer_root / ".tachometer" / "host-summary.json"),
            "port": port,
            "allowed_hosts": hosts,
            # A server bound beyond loopback cannot know the names it is reached by, so it is
            # only checked once the operator has listed them.
            "enforce_host": not (allow_remote and not hosts),
        },
    )
    httpd = HTTPServer((host, port), handler)
    print(f"Tachometer dashboard : http://{host}:{port}/")
    print(f"JSON status API      : http://{host}:{port}/api/status")
    print("Press Ctrl-C to stop.")
    with contextlib.suppress(KeyboardInterrupt):
        httpd.serve_forever()
