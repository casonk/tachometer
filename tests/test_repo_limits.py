from __future__ import annotations

import json
from pathlib import Path

from tachometer.repo_limits import calibrate, limit_from, thresholds_for


def _write_runs(profile: Path, runtimes: list[float], failed: float | None = None) -> None:
    runs = [
        {"proc_avg_cpu_percent": 1.0, "runtime_seconds": seconds, "returncode": 0}
        for seconds in runtimes
    ]
    if failed is not None:
        runs.append({"proc_avg_cpu_percent": 1.0, "runtime_seconds": failed, "returncode": 1})
    profile.write_text(json.dumps({"samples": [], "runs": runs}), encoding="utf-8")


def test_limit_leaves_a_quarter_of_readings_in_yellow():
    limit = limit_from([10, 11, 12, 13, 14, 15, 16, 17], shared_green_max=60)

    assert limit == {"green_max": 15, "yellow_max": 30}


def test_limits_are_set_once_from_successful_runs(tmp_path: Path):
    profile = tmp_path / "profile.json"
    _write_runs(profile, [10, 10, 10, 20, 20], failed=900)
    first = calibrate(profile)["process"]["proc_avg_runtime_seconds"]
    assert first == {"green_max": 20, "yellow_max": 40}

    _write_runs(profile, [90, 90, 90, 90, 90])
    assert calibrate(profile)["process"]["proc_avg_runtime_seconds"] == first
    reset = calibrate(profile, reset=True)["process"]["proc_avg_runtime_seconds"]
    assert reset["green_max"] == 90


def test_too_little_history_keeps_the_shared_limits(tmp_path: Path):
    profile = tmp_path / "profile.json"
    _write_runs(profile, [10, 10])

    limits = calibrate(profile)

    assert limits == {}
    assert thresholds_for(limits, "process")["proc_avg_runtime_seconds"]["green_max"] == 60
