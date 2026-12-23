"""Per-repo stoplight limits, set once from a repo's own history.

One limit shared by every repo leaves most of them stuck on a colour. Here the
green line is the repo's own 75th percentile, so about a quarter of its readings
land in yellow. Once written to ``.tachometer/limits.json`` a limit stays fixed,
so a repo that slowly gets worse does not drag its limit up with it; reset the
limits to set them again.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from .profile import recent_readings
from .stoplight import DEFAULT_THRESHOLDS, DELTA_THRESHOLDS, PROCESS_THRESHOLDS

LIMITS_NAME = "limits.json"
MIN_READINGS = 5
_CALIBRATION_READINGS = 50
# Readings this far under the shared green line are noise, not something to flag.
_NOISE_FLOOR = 0.05

_DEFAULTS = {
    "system": DEFAULT_THRESHOLDS,
    "delta": DELTA_THRESHOLDS,
    "process": PROCESS_THRESHOLDS,
}
# Threshold name -> key of the value in a reading, per view.
_READING_KEYS = {
    "system": {
        "repo_size_bytes": "latest_repo_size_bytes",
        "artefact_size_bytes": "latest_artefact_size_bytes",
    },
    "delta": {name: f"avg_{name}" for name in DELTA_THRESHOLDS},
    "process": {
        "proc_avg_cpu_percent": "avg_proc_cpu_percent",
        "proc_peak_cpu_percent": "avg_proc_peak_cpu_percent",
        "proc_avg_memory_rss_bytes": "avg_proc_memory_rss_bytes",
        "proc_peak_memory_rss_bytes": "avg_proc_peak_memory_rss_bytes",
        "proc_avg_runtime_seconds": "avg_runtime_seconds",
        "proc_peak_thread_count": "avg_proc_peak_thread_count",
        "proc_major_faults": "avg_proc_major_faults",
        "proc_involuntary_ctx_switches": "avg_proc_involuntary_ctx_switches",
    },
}


def limit_from(values: list[float], shared_green_max: float) -> dict[str, float]:
    """Green up to the 75th percentile; red only well past anything seen so far."""
    ordered = sorted(max(0.0, value) for value in values)
    p75 = ordered[math.ceil(0.75 * len(ordered)) - 1]
    green_max = max(p75, shared_green_max * _NOISE_FLOOR)
    return {"green_max": green_max, "yellow_max": max(2 * green_max, 1.25 * ordered[-1])}


def load_limits(path: Path) -> dict[str, dict[str, dict[str, float]]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def calibrate(profile_path: Path, *, reset: bool = False) -> dict[str, Any]:
    """Set any missing limit that now has enough readings; keep the ones already set."""
    path = profile_path.parent / LIMITS_NAME
    limits = {} if reset else load_limits(path)
    before = json.dumps(limits, sort_keys=True)
    for view, keys in _READING_KEYS.items():
        readings = recent_readings(profile_path, view, _CALIBRATION_READINGS)
        # A failed run stops early or runs long, so it says nothing about normal use.
        readings = [reading for reading in readings if not reading.get("fail_count")]
        for name, key in keys.items():
            values = [r[key] for r in readings if isinstance(r.get(key), int | float)]
            if name in limits.get(view, {}) or len(values) < MIN_READINGS:
                continue
            shared = _DEFAULTS[view][name]["green_max"]
            limits.setdefault(view, {})[name] = limit_from(values, shared)
    if reset or json.dumps(limits, sort_keys=True) != before:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(limits, indent=2), encoding="utf-8")
    return limits


def thresholds_for(
    limits: dict[str, dict[str, dict[str, float]]], view: str
) -> dict[str, dict[str, float]]:
    """The shared thresholds for a view with this repo's own limits laid over them."""
    return {**_DEFAULTS[view], **limits.get(view, {})}
