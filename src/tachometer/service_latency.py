"""Per-service latency: how fast each local service listens, becomes ready and replies.

The numbers exist to catch the failure that a green health check hides: a service that is
"active" but slow, such as a gate that runs sixteen sequential lookups before it opens its
port. Two measurements, both standard library and portable (Linux, macOS, Windows):

``probe``
    Per service, ``samples`` TCP connects and HTTP GETs against loopback with no credentials.
    A gated site answers with its login redirect, which is the reply time that matters; any
    status below 500 counts as replying, a 5xx or a refused connection counts as failing.
    One record per service is appended to ``.tachometer/service-latency.jsonl``.

``startup``
    Polls until the service listens and replies, and reports time to listening and time to
    ready measured from the unit's own start time when the platform exposes it (``systemctl
    show`` on Linux), else from the moment the command began. Run it right after a restart.

Alerts compare a probe with the median of the service's previous records: slower than
``factor`` times that baseline (and by at least ``min_delta_ms``), or failing for
``consecutive`` runs in a row. An alert fires when a service turns bad and once more when
it recovers, never on every run while it stays bad.
"""

from __future__ import annotations

import contextlib
import dataclasses
import http.client
import json
import secrets
import socket
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]

HISTORY_NAME = "service-latency.jsonl"
MUTATION_HISTORY_NAME = "mutation-latency.jsonl"
STATE_NAME = "service-latency-state.json"
CONFIG_NAME = "service-latency.local.toml"
NONCE_TOKEN = "${TACHOMETER_NONCE}"
RATE_MAX_BYTES = 4096
RATE_TIMEOUT_S = 2.0
DEFAULTS: dict[str, Any] = {
    "samples": 5,
    "timeout_seconds": 5.0,
    "baseline_runs": 20,
    "factor": 2.0,
    "min_delta_ms": 200.0,
    "consecutive": 2,
    "keep_days": 90,
}


@dataclass(frozen=True)
class Service:
    name: str
    host: str = "127.0.0.1"
    port: int = 0
    path: str = "/"
    unit: str = ""  # systemd unit used for its start time, optional
    headers: dict[str, str] = field(default_factory=dict)  # e.g. a Host header for a virtual host
    update_rate_path: str = ""  # where the service reports how fresh its pages are, optional


@dataclass(frozen=True)
class Mutation:
    """A synthetic, repeatable mutation whose new state can be observed by nonce."""

    name: str
    service: Service
    method: str
    path: str
    body: str
    verify_path: str
    verify_contains: str
    expected_status: tuple[int, ...] = (200,)
    headers: dict[str, str] = field(default_factory=dict)


# --------------------------------------------------------------------------- config


def history_path(root: Path) -> Path:
    return root / ".tachometer" / HISTORY_NAME


def state_path(root: Path) -> Path:
    return root / ".tachometer" / STATE_NAME


def mutation_history_path(root: Path) -> Path:
    return root / ".tachometer" / MUTATION_HISTORY_NAME


def _number(value: Any, default: float, *, minimum: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if number > minimum else default


def _path(value: Any) -> str:
    """``value`` if it is an absolute URL path, else nothing."""
    return value if isinstance(value, str) and value.startswith("/") else ""


def load_config(path: Path) -> dict[str, Any]:
    """Settings and services from the TOML file; unusable values fall back to defaults."""
    data: dict[str, Any] = {}
    if path.exists():
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    settings = {
        "samples": int(_number(data.get("samples"), DEFAULTS["samples"], minimum=0.5)),
        "timeout_seconds": _number(data.get("timeout_seconds"), DEFAULTS["timeout_seconds"]),
        "baseline_runs": int(
            _number(data.get("baseline_runs"), DEFAULTS["baseline_runs"], minimum=0.5)
        ),
        "factor": _number(data.get("factor"), DEFAULTS["factor"], minimum=1.0),
        "min_delta_ms": _number(data.get("min_delta_ms"), DEFAULTS["min_delta_ms"]),
        "consecutive": int(_number(data.get("consecutive"), DEFAULTS["consecutive"], minimum=0.5)),
        "keep_days": int(_number(data.get("keep_days"), DEFAULTS["keep_days"], minimum=0.5)),
    }
    services: dict[str, Service] = {}
    registry = data.get("registry")
    if registry:
        for service in services_from_registry(Path(str(registry)).expanduser()):
            services[service.name] = service
    for raw in data.get("services", []):
        name = str(raw.get("name", "")).strip()
        port = int(raw.get("port", 0) or 0)
        if not name or not 0 < port < 65536:
            continue
        services[name] = Service(
            name=name,
            host=str(raw.get("host", "127.0.0.1")),
            port=port,
            path=str(raw.get("path", "/")) or "/",
            unit=str(raw.get("unit", "")),
            headers={str(k): str(v) for k, v in dict(raw.get("headers", {})).items()},
            update_rate_path=_path(raw.get("update_rate_path")),
        )
    for name in data.get("exclude", []):
        services.pop(str(name), None)
    # Services whose unit is not "<name>.service": a [units] table maps name -> unit.
    units = data.get("units") if isinstance(data.get("units"), dict) else {}
    for name, unit in units.items():
        if name in services:
            services[name] = dataclasses.replace(services[name], unit=str(unit))
    # A [update_rate] table maps name -> the path that reports that service's freshness settings.
    rates = data.get("update_rate") if isinstance(data.get("update_rate"), dict) else {}
    for name, path in rates.items():
        if name in services:
            services[name] = dataclasses.replace(services[name], update_rate_path=_path(path))
    mutations: list[Mutation] = []
    mutation_errors: list[str] = []
    for raw in data.get("mutations", []):
        name = str(raw.get("name", "")).strip()
        service_name = str(raw.get("service", "")).strip()
        method = str(raw.get("method", "")).upper()
        path_value = _path(raw.get("path"))
        body = str(raw.get("body", ""))
        verify_path = _path(raw.get("verify_path"))
        verify_contains = str(raw.get("verify_contains", ""))
        expected = raw.get("expected_status", [200])
        reason = ""
        if not name:
            reason = "name is required"
        elif not raw.get("safe"):
            reason = "safe = true is required"
        elif service_name not in services:
            reason = f"unknown service {service_name!r}"
        elif method not in {"POST", "PUT", "PATCH", "DELETE"}:
            reason = "method must be POST, PUT, PATCH, or DELETE"
        elif not path_value or not verify_path:
            reason = "absolute path and verify_path are required"
        elif NONCE_TOKEN not in body or NONCE_TOKEN not in verify_contains:
            reason = f"body and verify_contains must contain {NONCE_TOKEN}"
        elif (
            not isinstance(expected, list)
            or not expected
            or not all(isinstance(status, int) and 100 <= status <= 599 for status in expected)
        ):
            reason = "expected_status must be a non-empty list of HTTP status integers"
        if reason:
            mutation_errors.append(f"{name or '<unnamed>'}: {reason}")
            continue
        mutations.append(
            Mutation(
                name=name,
                service=services[service_name],
                method=method,
                path=path_value,
                body=body,
                verify_path=verify_path,
                verify_contains=verify_contains,
                expected_status=tuple(expected),
                headers={str(k): str(v) for k, v in dict(raw.get("headers", {})).items()},
            )
        )
    notify = data.get("notify") if isinstance(data.get("notify"), dict) else {}
    return {
        "settings": settings,
        "services": list(services.values()),
        "mutations": mutations,
        "mutation_errors": mutation_errors,
        "notify": notify,
    }


def services_from_registry(services_toml: Path) -> list[Service]:
    """Loopback services from a wiring-harness ``services.toml`` merged with its ``.local`` overlay."""
    if not services_toml.exists():
        return []
    data = tomllib.loads(services_toml.read_text(encoding="utf-8"))
    overlay = services_toml.with_name(services_toml.stem + ".local.toml")
    by_name = {s["name"]: dict(s) for s in data.get("services", []) if "name" in s}
    if overlay.exists():
        for raw in tomllib.loads(overlay.read_text(encoding="utf-8")).get("services", []):
            if "name" in raw:
                by_name.setdefault(raw["name"], {}).update(raw)
    return [
        Service(name=name, port=int(site["port"]), unit=f"{name}.service")
        for name, site in by_name.items()
        if isinstance(site.get("port"), int) and 0 < site["port"] < 65536
    ]


# --------------------------------------------------------------------------- probing


@dataclass
class Sample:
    connect_ms: float | None
    reply_ms: float | None
    status: int | None
    error: str = ""


@dataclass
class MutationSample:
    response_ms: float | None
    visible_ms: float | None
    status: int | None
    error: str = ""


def probe_mutation_once(
    mutation: Mutation,
    timeout: float,
    *,
    clock=time.perf_counter,
    sleep=time.sleep,
    nonce: str | None = None,
) -> MutationSample:
    """Dispatch one synthetic mutation and wait until its unique state is observable."""
    nonce = nonce or secrets.token_hex(12)
    path = mutation.path.replace(NONCE_TOKEN, nonce)
    body = mutation.body.replace(NONCE_TOKEN, nonce).encode("utf-8")
    verify_path = mutation.verify_path.replace(NONCE_TOKEN, nonce)
    expected = mutation.verify_contains.replace(NONCE_TOKEN, nonce).encode("utf-8")
    service = mutation.service
    headers = {
        "User-Agent": "tachometer-mutation-latency",
        "Content-Type": "application/json",
        **service.headers,
        **mutation.headers,
    }
    started = clock()
    deadline = started + timeout
    conn = http.client.HTTPConnection(service.host, service.port, timeout=timeout)
    try:
        conn.request(mutation.method, path, body=body, headers=headers)
        response = conn.getresponse()
        response.read(RATE_MAX_BYTES + 1)
        response_ms = (clock() - started) * 1000
        if response.status not in mutation.expected_status:
            return MutationSample(
                response_ms,
                None,
                response.status,
                f"mutation: unexpected HTTP {response.status}",
            )
    except (OSError, http.client.HTTPException) as exc:
        return MutationSample(None, None, None, f"mutation: {exc.__class__.__name__}: {exc}"[:200])
    finally:
        conn.close()

    last_error = "verification timed out"
    while clock() < deadline:
        remaining = max(0.01, deadline - clock())
        verify = http.client.HTTPConnection(
            service.host, service.port, timeout=min(timeout, remaining)
        )
        try:
            verify.request(
                "GET",
                verify_path,
                headers={"User-Agent": "tachometer-mutation-latency", **service.headers},
            )
            observed = verify.getresponse()
            observed_body = observed.read(RATE_MAX_BYTES + 1)
            if observed.status == 200 and expected in observed_body:
                return MutationSample(response_ms, (clock() - started) * 1000, response.status)
            last_error = f"verification: HTTP {observed.status} or nonce not visible"
        except (OSError, http.client.HTTPException) as exc:
            last_error = f"verification: {exc.__class__.__name__}: {exc}"[:200]
        finally:
            verify.close()
        sleep(0.05)
    return MutationSample(response_ms, None, response.status, last_error)


def probe_once(service: Service, timeout: float, clock=time.perf_counter) -> Sample:
    """One TCP connect and one GET; never raises."""
    start = clock()
    try:
        with socket.create_connection((service.host, service.port), timeout=timeout):
            pass
    except OSError as exc:
        return Sample(None, None, None, f"connect: {exc.__class__.__name__}: {exc}"[:200])
    connect_ms = (clock() - start) * 1000
    conn = http.client.HTTPConnection(service.host, service.port, timeout=timeout)
    begin = clock()
    try:
        conn.request(
            "GET", service.path, headers={"User-Agent": "tachometer-latency", **service.headers}
        )
        response = conn.getresponse()
        response.read(1024)
        return Sample(connect_ms, (clock() - begin) * 1000, response.status)
    except (OSError, http.client.HTTPException) as exc:
        return Sample(connect_ms, None, None, f"reply: {exc.__class__.__name__}: {exc}"[:200])
    finally:
        conn.close()


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))]


def summarize(
    service: Service, samples: list[Sample], *, now: float, unit_age_s: float | None
) -> dict[str, Any]:
    replies = [s.reply_ms for s in samples if s.reply_ms is not None]
    connects = [s.connect_ms for s in samples if s.connect_ms is not None]
    statuses = [s.status for s in samples if s.status is not None]
    failing = [s for s in samples if s.status is None or s.status >= 500]
    errors = sorted({s.error for s in samples if s.error})
    return {
        "ts": now,
        "name": service.name,
        "port": service.port,
        "samples": len(samples),
        "failed": len(failing),
        "ok": not failing,
        "status": max(set(statuses), key=statuses.count) if statuses else None,
        "connect_p50_ms": round(statistics.median(connects), 2) if connects else None,
        "reply_p50_ms": round(statistics.median(replies), 2) if replies else None,
        "reply_p95_ms": round(_percentile(replies, 0.95), 2) if replies else None,
        "reply_max_ms": round(max(replies), 2) if replies else None,
        "unit_age_s": unit_age_s,
        "error": errors[0] if errors else "",
    }


def summarize_mutation(
    mutation: Mutation, samples: list[MutationSample], *, now: float
) -> dict[str, Any]:
    responses = [sample.response_ms for sample in samples if sample.response_ms is not None]
    visible = [sample.visible_ms for sample in samples if sample.visible_ms is not None]
    failures = [sample for sample in samples if sample.visible_ms is None]
    errors = sorted({sample.error for sample in failures if sample.error})
    return {
        "ts": now,
        "name": mutation.name,
        "service": mutation.service.name,
        "method": mutation.method,
        "path": mutation.path,
        "samples": len(samples),
        "failed": len(failures),
        "ok": not failures,
        "response_p50_ms": round(statistics.median(responses), 2) if responses else None,
        "response_p95_ms": round(_percentile(responses, 0.95), 2) if responses else None,
        "visible_p50_ms": round(statistics.median(visible), 2) if visible else None,
        "visible_p95_ms": round(_percentile(visible, 0.95), 2) if visible else None,
        "visible_max_ms": round(max(visible), 2) if visible else None,
        "error": errors[0] if errors else "",
    }


# --------------------------------------------------------------------------- update rate


def fetch_update_rate(service: Service, timeout: float) -> dict[str, Any]:
    """The service's own report of how fresh its pages are; never raises.

    ``{"summary": str, "settings": {name: seconds}}``, or ``{"error": str}``.  The service
    reports the values it is running with, so defaults and fallbacks are never guessed here.
    """
    conn = http.client.HTTPConnection(service.host, service.port, timeout=timeout)
    try:
        conn.request(
            "GET",
            service.update_rate_path,
            headers={"User-Agent": "tachometer-latency", **service.headers},
        )
        response = conn.getresponse()
        body = response.read(RATE_MAX_BYTES + 1)
        if response.status != 200:
            return {"error": f"HTTP {response.status}"}
        if len(body) > RATE_MAX_BYTES:
            return {"error": "reply too large"}
        data = json.loads(body)
    except (OSError, http.client.HTTPException, ValueError, RecursionError) as exc:
        return {"error": f"{exc.__class__.__name__}: {exc}"[:200]}
    finally:
        conn.close()
    summary = data.get("summary") if isinstance(data, dict) else None
    if not isinstance(summary, str) or not summary.strip():
        return {"error": "reply has no summary"}
    settings = data.get("settings") if isinstance(data.get("settings"), dict) else {}
    return {
        "summary": summary.strip()[:200],
        "settings": {
            str(name)[:80]: value
            for name, value in list(settings.items())[:12]
            if isinstance(value, int | float)
        },
    }


# --------------------------------------------------------------------------- unit start time


def unit_age_seconds(unit: str, *, run=subprocess.run, now: float | None = None) -> float | None:
    """Seconds since the unit entered the active state, where the platform can say (systemd)."""
    if not unit or not sys.platform.startswith("linux"):
        return None
    for scope in ([], ["--user"]):
        try:
            result = run(
                [
                    "systemctl",
                    *scope,
                    "show",
                    unit,
                    "-p",
                    "ActiveState",
                    "-p",
                    "ActiveEnterTimestampMonotonic",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        props = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        if props.get("ActiveState") == "active":
            with contextlib.suppress(ValueError):
                entered = int(props.get("ActiveEnterTimestampMonotonic", "0")) / 1e6
                if entered > 0:
                    return round(time.monotonic() - entered, 1)
    return None


# --------------------------------------------------------------------------- history and alerts


def load_history(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    with contextlib.suppress(OSError):
        for line in path.read_text(encoding="utf-8").splitlines():
            with contextlib.suppress(json.JSONDecodeError):
                record = json.loads(line)
                if isinstance(record, dict):
                    records.append(record)
    return records


def append_history(
    path: Path, records: list[dict[str, Any]], *, keep_days: int, now: float
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cutoff = now - keep_days * 86400
    kept = [r for r in load_history(path) if float(r.get("ts", 0)) >= cutoff] + records
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        "".join(json.dumps(r, sort_keys=True) + "\n" for r in kept), encoding="utf-8"
    )
    temporary.replace(path)


def baseline_ms(history: list[dict[str, Any]], name: str, runs: int) -> float | None:
    """Median reply time over the service's last healthy ``runs`` records."""
    values = [
        float(r["reply_p50_ms"])
        for r in history
        if r.get("name") == name and r.get("ok") and r.get("reply_p50_ms") is not None
    ][-runs:]
    return statistics.median(values) if len(values) >= 3 else None


def evaluate(
    record: dict[str, Any], history: list[dict[str, Any]], settings: dict[str, Any]
) -> tuple[str, str]:
    """``("bad"|"pending"|"ok", reason)``. A failure is only ``bad`` once it has repeated ``consecutive`` runs."""
    name = record["name"]
    if not record["ok"]:
        needed = settings["consecutive"] - 1
        earlier = [r for r in history if r.get("name") == name][-needed:] if needed else []
        what = record["error"] or f"HTTP {record['status']}"
        if len(earlier) == needed and all(not r.get("ok") for r in earlier):
            return "bad", f"failing {settings['consecutive']} runs in a row: {what}"
        return "pending", what
    base = baseline_ms(history, name, settings["baseline_runs"])
    reply = record.get("reply_p50_ms")
    if (
        base is not None
        and reply is not None
        and reply > base * settings["factor"]
        and reply - base >= settings["min_delta_ms"]
    ):
        return "bad", f"reply {reply:.0f} ms vs {base:.0f} ms baseline"
    return "ok", ""


def update_alert_state(
    path: Path, verdicts: dict[str, tuple[str, str]]
) -> list[tuple[str, str, str]]:
    """Transitions since the last run as ``(name, "open"|"recovered", reason)``; steady states stay quiet."""
    state: dict[str, Any] = {}
    with contextlib.suppress(OSError, json.JSONDecodeError):
        loaded = json.loads(path.read_text(encoding="utf-8"))
        state = loaded if isinstance(loaded, dict) else {}
    events: list[tuple[str, str, str]] = []
    for name, (status, reason) in verdicts.items():
        was_bad = bool(state.get(name, {}).get("bad"))
        if status == "pending":
            continue  # undecided: keep whatever was alerted before
        if status == "bad" and not was_bad:
            events.append((name, "open", reason))
        elif status == "ok" and was_bad:
            events.append((name, "recovered", ""))
        state[name] = {"bad": status == "bad", "reason": reason}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return events


# --------------------------------------------------------------------------- commands


def run_probe(
    root: Path,
    config: dict[str, Any],
    *,
    now: float | None = None,
    probe=probe_once,
    alerts: bool = True,
    rate=fetch_update_rate,
) -> dict[str, Any]:
    """Probe every service and append the records.

    ``alerts=False`` (a manual run from the dashboard) leaves the alert state alone, so the next
    scheduled run still sees a change and sends the notification instead of it being swallowed here.
    """
    settings = config["settings"]
    now = time.time() if now is None else now
    history = load_history(history_path(root))
    records, verdicts = [], {}
    for service in config["services"]:
        samples = [probe(service, settings["timeout_seconds"]) for _ in range(settings["samples"])]
        record = summarize(service, samples, now=now, unit_age_s=unit_age_seconds(service.unit))
        verdicts[service.name] = evaluate(record, history, settings)
        status, reason = verdicts[service.name]
        record["alert"] = reason if status == "bad" else ""
        if service.update_rate_path and record["ok"]:
            record["update_rate"] = rate(service, min(RATE_TIMEOUT_S, settings["timeout_seconds"]))
        records.append(record)
    append_history(history_path(root), records, keep_days=settings["keep_days"], now=now)
    events = update_alert_state(state_path(root), verdicts) if alerts else []
    return {"records": records, "events": events}


def run_mutation(
    root: Path,
    mutation: Mutation,
    settings: dict[str, Any],
    *,
    now: float | None = None,
    probe=probe_mutation_once,
) -> dict[str, Any]:
    """Benchmark one explicitly safe synthetic mutation and append its visible-state latency."""
    now = time.time() if now is None else now
    samples = [probe(mutation, settings["timeout_seconds"]) for _ in range(settings["samples"])]
    record = summarize_mutation(mutation, samples, now=now)
    append_history(mutation_history_path(root), [record], keep_days=settings["keep_days"], now=now)
    return record


def mutation_summary_line(record: dict[str, Any]) -> str:
    visible = record.get("visible_p50_ms")
    p95 = record.get("visible_p95_ms")
    if visible is None:
        return (
            f"mutation-latency: {record['name']}; FAILED {record['failed']}/{record['samples']}; "
            f"{record.get('error') or 'new state was not observed'}"
        )
    return (
        f"mutation-latency: {record['name']}; visible p50 {visible:.0f} ms; "
        f"p95 {p95:.0f} ms; {record['failed']}/{record['samples']} failed"
    )


def measure_startup(
    service: Service,
    *,
    timeout: float = 120.0,
    interval: float = 0.1,
    clock=time.monotonic,
    sleep=time.sleep,
    probe=probe_once,
    age=unit_age_seconds,
) -> dict[str, Any]:
    """Time until the service listens and replies, counted from the unit's start when known."""
    started = clock()
    already_s = age(service.unit) or 0.0
    listening: float | None = None
    ready: float | None = None
    first = True
    ready_at_first_probe = False
    while clock() - started < timeout:
        sample = probe(service, min(2.0, timeout))
        elapsed = clock() - started
        if sample.connect_ms is not None and listening is None:
            listening = elapsed
        if sample.status is not None and sample.status < 500:
            ready = elapsed
            ready_at_first_probe = first
            break
        first = False
        sleep(interval)
    base = {
        "name": service.name,
        "unit_age_at_start_s": round(already_s, 2) if already_s else None,
        "ready": ready is not None,
    }
    if ready_at_first_probe:
        # It was up before we looked, so its start-up time is unknowable; the unit age is only an upper bound.
        return {
            **base,
            "already_ready": True,
            "ready_within_s": round(already_s, 2) if already_s else None,
            "time_to_listening_s": None,
            "time_to_ready_s": None,
            "since": "unit start" if already_s else "command start",
        }
    return {
        **base,
        "already_ready": False,
        "time_to_listening_s": round(listening + already_s, 2) if listening is not None else None,
        "time_to_ready_s": round(ready + already_s, 2) if ready is not None else None,
        "since": "unit start" if already_s else "command start",
    }


def summary_line(records: list[dict[str, Any]], events: list[tuple[str, str, str]]) -> str:
    """One journal line per run: how many services, how many failing, the slowest, and any alert."""
    failing = [r["name"] for r in records if not r["ok"]]
    timed = [r for r in records if r.get("reply_p50_ms") is not None]
    slowest = max(timed, key=lambda r: r["reply_p50_ms"]) if timed else None
    parts = [
        f"{len(records)} services",
        f"{len(failing)} failing" + (f" ({', '.join(failing)})" if failing else ""),
    ]
    if slowest:
        parts.append(f"slowest {slowest['name']} p50 {slowest['reply_p50_ms']:.0f} ms")
    parts.extend(f"ALERT {kind} {name}: {reason or 'ok'}" for name, kind, reason in events)
    return "service-latency: " + "; ".join(parts)


STARTUP_NAME = "service-startup.jsonl"


def startup_path(root: Path) -> Path:
    return root / ".tachometer" / STARTUP_NAME


def record_startup(root: Path, result: dict[str, Any], *, now: float, keep: int = 200) -> None:
    """Append one ``measure_startup`` result, keeping the newest ``keep``."""
    path = startup_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    kept = load_history(path)[-(keep - 1) :] + [{"ts": now, **result}]
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        "".join(json.dumps(r, sort_keys=True) + "\n" for r in kept), encoding="utf-8"
    )
    temporary.replace(path)


def alert_messages(
    events: list[tuple[str, str, str]], records: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Entries shaped for ``notify.send_red_light_alert``."""
    by_name = {r["name"]: r for r in records}
    entries = []
    for name, kind, reason in events:
        record = by_name.get(name, {})
        entries.append(
            {
                "id": f"service-latency.{name}",
                "value": record.get("reply_p50_ms"),
                "suggestions": [f"{name}: {'recovered' if kind == 'recovered' else reason}"],
            }
        )
    return entries
