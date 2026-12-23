from __future__ import annotations

import json
from pathlib import Path

from tachometer.cli import main
from tachometer.light_history import HISTORY_NAME


def test_snapshots_and_runs_append_to_the_history(tmp_path: Path):
    manifest = tmp_path / "config" / "tachometer" / "profile.toml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        '[repo]\nname = "demo"\ncategory = "util-repos"\nkind = "python"\n[paths]\ndisk_path = "."\n'
        'profile_path = ".tachometer/profile.json"\nsummary_path = ".tachometer/summary.json"\n',
        encoding="utf-8",
    )

    assert main(["snapshot", "--manifest", str(manifest)]) == 0
    assert main(["run", "--manifest", str(manifest), "--", "python3", "-c", "pass"]) == 0
    assert main(["host-snapshot", "--manifest", str(manifest)]) == 0

    files = list(tmp_path.rglob(HISTORY_NAME))
    entries = [json.loads(line) for f in files for line in f.read_text().splitlines()]
    views = [entry["view"] for entry in entries]
    assert views.count("system") == 2
    assert views.count("delta") == 1
    assert "host" in views
    assert all(entry["limits"] and entry["lights"] for entry in entries)
