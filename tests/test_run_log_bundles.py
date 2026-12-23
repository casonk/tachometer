"""Old dashboard run logs are bundled by date."""

from __future__ import annotations

import os

from tachometer import server


def test_bundle_date_comes_from_the_name_else_the_file_time(tmp_path):
    named = tmp_path / "run-all-20260102T030405Z.log"
    assert server._run_log_bundle_path(tmp_path, named).name == "run-all-20260102.zip"

    undated = tmp_path / "run-all-old.log"
    undated.write_text("x", encoding="utf-8")
    os.utime(undated, (86_400, 86_400))  # 1970-01-02 UTC
    assert server._run_log_bundle_path(tmp_path, undated).name == "run-all-19700102.zip"
