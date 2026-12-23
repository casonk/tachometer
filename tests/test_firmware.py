"""The /thermal page names the board and BIOS, so an outdated BIOS stays in view."""

from __future__ import annotations

from tachometer import thermal


def _dmi(path, **files):
    path.mkdir()
    for name, text in files.items():
        (path / name).write_text(text + "\n", encoding="utf-8")
    return path


def test_board_and_bios_are_read_from_dmi(tmp_path):
    dmi = _dmi(tmp_path / "id", board_name="Board <1>", bios_version="42", bios_date="10/12/2021")

    assert thermal.firmware(dmi) == {
        "board_name": "Board <1>",
        "bios_version": "42",
        "bios_date": "2021-10-12",
    }


def test_missing_or_unreadable_values_are_left_out(tmp_path):
    assert thermal.firmware(tmp_path / "absent") == {}
    dmi = _dmi(tmp_path / "id", bios_version="42", bios_date="unknown", board_name="")

    assert thermal.firmware(dmi) == {"bios_version": "42", "bios_date": "unknown"}


def test_the_page_and_api_show_the_firmware_escaped(tmp_path, monkeypatch):
    dmi = _dmi(tmp_path / "id", board_name="Board <1>", bios_version="42", bios_date="10/12/2021")
    monkeypatch.setattr(thermal, "DMI_DIR", dmi)

    page = thermal.render_page(tmp_path, controls={})

    assert "Board &lt;1&gt; &middot; BIOS 42 (2021-10-12)" in page
    assert thermal.build_payload(tmp_path)["firmware"]["bios_version"] == "42"


def test_the_page_has_no_firmware_line_without_dmi(tmp_path, monkeypatch):
    monkeypatch.setattr(thermal, "DMI_DIR", tmp_path / "absent")

    page = thermal.render_page(tmp_path, controls={})

    assert "__FIRMWARE__" not in page and "BIOS " not in page
