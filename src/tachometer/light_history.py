"""Append-only record of stoplight results, for tuning limits later.

Each line holds one reading: its lights, its values and the limits in force at the
time, which cannot be rebuilt from the profile once a limit has been reset. The
file is never pruned.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .profile import recent_readings

HISTORY_NAME = "stoplight-history.jsonl"


def record_lights(
    profile_path: Path,
    view: str,
    evaluate: Callable[[dict[str, Any], dict[str, dict[str, float]]], dict[str, Any]],
    thresholds: dict[str, dict[str, float]],
) -> None:
    """Evaluate the newest reading of a view and append the result to the history."""
    readings = recent_readings(profile_path, view, 1)
    if not readings:
        return
    reading = readings[-1]
    result = evaluate(reading, thresholds)
    entry = {
        "recorded_at": time.time(),
        "view": view,
        "overall_light": result["overall_light"],
        "lights": result["lights"],
        "values": result["metrics"],
        "limits": thresholds,
        # A failed run turns red whatever the limits are, so a tuner must tell it apart.
        "failed": bool(reading.get("fail_count")),
        "git_commit_count": reading.get("latest_git_commit_count"),
    }
    with (profile_path.parent / HISTORY_NAME).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
