"""Where a latency alert goes: every channel, else the manifest's [notify], else stderr."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tachometer import cli

ENTRIES = [{"title": "slow"}]


def _manifest(**overrides):
    fields = {
        "name": "demo",
        "notify_shock_relay_root": None,
        "notify_service": None,
        "notify_target": None,
    }
    return SimpleNamespace(**{**fields, **overrides})


@pytest.fixture
def sent(monkeypatch):
    calls = []

    def channels(entries, **kwargs):
        calls.append(("channels", entries, kwargs))
        return ["signal: refused"]

    monkeypatch.setattr(cli, "send_to_channels", channels)
    monkeypatch.setattr(
        cli, "_maybe_notify", lambda manifest, entries: calls.append(("manifest", entries))
    )
    return calls


def test_no_alerts_send_nothing_and_stay_quiet(sent, capsys):
    cli._notify_latency(_manifest(), {}, [])

    assert sent == []
    assert capsys.readouterr().err == ""


def test_alerts_go_to_the_channels_and_failures_are_reported(sent, capsys):
    channels = [{"service": "signal"}]

    cli._notify_latency(_manifest(), {"channels": channels, "shock_relay_root": "relay"}, ENTRIES)

    assert sent == [
        (
            "channels",
            ENTRIES,
            {"shock_relay_root": "relay", "channels": channels, "repo_name": "demo"},
        )
    ]
    assert "alert delivery failed: signal: refused" in capsys.readouterr().err


def test_without_channels_the_manifest_notify_settings_are_used(sent):
    manifest = _manifest(
        notify_shock_relay_root="relay", notify_service="signal", notify_target="someone"
    )

    cli._notify_latency(manifest, {"channels": "not-a-list"}, ENTRIES)

    assert sent == [("manifest", ENTRIES)]


def test_alerts_with_nowhere_to_go_are_said_on_stderr(sent, capsys):
    cli._notify_latency(_manifest(), {}, ENTRIES)

    assert sent == []
    assert "1 alert(s) raised but no notify channel is configured" in capsys.readouterr().err
