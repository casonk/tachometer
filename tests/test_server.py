from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from tachometer.server import (
    _archive_run_log,
    _build_api_payload,
    _render_dashboard,
    _same_origin_request,
    _validate_bind_host,
    gather_agent_utilization_data,
    gather_fedora_debug_data,
    gather_host_data,
    gather_repo_data,
)


@pytest.mark.unit
def test_archive_run_log_moves_existing_log(tmp_path: Path):
    log_path = tmp_path / ".tachometer" / "run-all.log"
    log_path.parent.mkdir()
    log_path.write_text("previous run\n", encoding="utf-8")

    archived = _archive_run_log(log_path)

    assert archived is not None
    assert archived.parent == log_path.parent / "logs"
    assert archived.name.startswith("run-all-")
    assert archived.read_text(encoding="utf-8") == "previous run\n"
    assert not log_path.exists()


@pytest.mark.unit
def test_archive_run_log_skips_empty_log(tmp_path: Path):
    log_path = tmp_path / ".tachometer" / "run-all.log"
    log_path.parent.mkdir()
    log_path.write_text("", encoding="utf-8")

    archived = _archive_run_log(log_path)

    assert archived is None
    assert log_path.exists()


@pytest.mark.unit
def test_archive_run_log_bundles_old_archives(tmp_path: Path):
    log_path = tmp_path / ".tachometer" / "run-all.log"
    archive_dir = log_path.parent / "logs"
    archive_dir.mkdir(parents=True)
    for i in range(3):
        (archive_dir / f"run-all-20260101T00000{i}Z.log").write_text(
            f"old {i}\n",
            encoding="utf-8",
        )
    log_path.write_text("new archive\n", encoding="utf-8")

    _archive_run_log(log_path, keep=2)

    archives = sorted(archive_dir.glob("run-all-*.log"))
    assert len(archives) == 2
    assert not (archive_dir / "run-all-20260101T000000Z.log").exists()
    bundle_path = archive_dir / "bundles" / "run-all-20260101.zip"
    assert bundle_path.exists()
    with zipfile.ZipFile(bundle_path) as bundle:
        assert "run-all-20260101T000000Z.log" in bundle.namelist()
        assert bundle.read("run-all-20260101T000000Z.log") == b"old 0\n"


@pytest.mark.unit
def test_gather_host_data_loads_canonical_summary(tmp_path: Path):
    host_summary_path = tmp_path / "host-summary.json"
    host_summary_path.write_text(
        json.dumps(
            {
                "sample_count": 3,
                "avg_cpu_percent": 42.0,
                "avg_memory_used_bytes": 6_000_000_000,
                "latest_memory_total_bytes": 12_000_000_000,
                "avg_disk_used_bytes": 200_000_000_000,
                "latest_disk_total_bytes": 400_000_000_000,
                "avg_gpu_util_percent": 11.0,
            }
        ),
        encoding="utf-8",
    )

    host = gather_host_data(host_summary_path)

    assert host["has_data"] is True
    assert host["stoplight_host"]["metrics"]["disk_utilization_ratio"] == 0.5
    assert "repo_size" not in host["stoplight_host"]["lights"]


@pytest.mark.unit
def test_build_api_payload_includes_host_summary():
    repos = [
        {
            "name": "example-repo",
            "category": "health-repos",
            "has_data": True,
            "has_delta": False,
            "has_process": False,
            "stoplight_system": {"overall_light": "green"},
            "stoplight_delta": {},
            "stoplight_process": {},
            "backlog_open": 0,
            "backlog": {},
        }
    ]
    host = {
        "has_data": True,
        "summary": {"sample_count": 1},
        "stoplight_host": {"overall_light": "yellow"},
    }
    agent_utilization = {
        "has_data": True,
        "snapshot": {
            "captured_at": 1.0,
            "overall_light": "yellow",
            "providers": {
                "codex": {
                    "display_name": "Codex",
                    "summary": "P4% / S71%",
                    "light": "yellow",
                }
            },
        },
        "overall_light": "yellow",
    }

    fedora_debug = {
        "has_data": True,
        "signals": {"overall_light": "red"},
        "overall_light": "red",
    }

    payload = _build_api_payload(repos, host, agent_utilization, fedora_debug)

    assert payload["portfolio_light"] == "green"
    assert payload["host_light"] == "yellow"
    assert payload["host"]["summary"]["sample_count"] == 1
    assert payload["agent_utilization_light"] == "yellow"
    assert payload["agent_utilization"]["snapshot"]["providers"]["codex"]["summary"] == "P4% / S71%"
    assert payload["fedora_debug_light"] == "red"


@pytest.mark.unit
def test_render_dashboard_includes_host_metrics():
    repos = [
        {
            "name": "example-repo",
            "category": "health-repos",
            "has_data": False,
            "has_delta": False,
            "has_process": False,
            "stoplight_system": {},
            "stoplight_delta": {},
            "stoplight_process": {},
        }
    ]
    host = {
        "has_data": True,
        "summary": {"sample_count": 2},
        "stoplight_host": {
            "overall_light": "green",
            "metrics": {
                "cpu_percent": 12.0,
                "memory_utilization_ratio": 0.5,
                "disk_utilization_ratio": 0.25,
                "gpu_util_percent": 8.0,
            },
            "lights": {
                "cpu": "green",
                "memory": "green",
                "disk": "green",
                "gpu": "green",
            },
        },
    }
    agent_utilization = {
        "has_data": True,
        "snapshot": {
            "captured_at": 4_102_444_800,
            "providers": {
                "codex": {
                    "display_name": "Codex",
                    "summary": "P4% / S71%",
                    "light": "yellow",
                },
                "claude": {
                    "display_name": "Claude",
                    "summary": "432.0k on 2026-04-20",
                    "light": "unknown",
                },
                "copilot": {
                    "display_name": "Copilot",
                    "summary": "3 premium / 1.1M session toks",
                    "light": "unknown",
                },
            },
        },
        "overall_light": "yellow",
    }
    fedora_debug = {
        "has_data": True,
        "signals": {
            "latest_snapshot_epoch": 4_102_444_800,
            "buckets": {
                "collection": {
                    "label": "Collection",
                    "summary": "2 command failures",
                    "light": "yellow",
                },
                "display": {
                    "label": "Display",
                    "summary": "1 instability markers",
                    "light": "yellow",
                },
                "coredumps": {
                    "label": "Coredumps",
                    "summary": "history 2",
                    "light": "yellow",
                },
                "gpu": {
                    "label": "GPU",
                    "summary": "18 fault markers",
                    "light": "red",
                },
                "storage": {
                    "label": "Storage",
                    "summary": "btrfs counters",
                    "light": "yellow",
                },
                "packages": {
                    "label": "Packages",
                    "summary": "rpm 2200 / flatpak 8 / snap 1",
                    "light": "green",
                },
                "python": {
                    "label": "Python",
                    "summary": "240 pkgs / 12 envs",
                    "light": "green",
                },
                "node": {
                    "label": "Node",
                    "summary": "18 global / 4 proj",
                    "light": "green",
                },
                "go": {
                    "label": "Go",
                    "summary": "120 mods / 3 roots",
                    "light": "green",
                },
            },
        },
        "overall_light": "red",
    }

    html = _render_dashboard(repos, host, agent_utilization, fedora_debug, port=5100)

    assert "Portfolio system aggregate" in html
    assert "Host" in html
    assert "Disk" in html
    assert "25.0%" in html
    assert "AI Utilization" in html
    assert "Codex" in html
    assert "Claude" in html
    assert "Copilot" in html
    assert "Fedora Debug" in html
    assert "Collection" in html
    assert "Display" in html
    assert "Coredumps" in html
    assert "Storage" in html
    assert "Packages" in html
    assert "Python" in html
    assert "Node" in html
    assert "Go" in html


@pytest.mark.unit
def test_render_dashboard_keeps_legacy_fedora_debug_sidecar_shape():
    repos = []
    host = {
        "has_data": False,
        "summary": {},
        "stoplight_host": {},
    }
    agent_utilization = {
        "has_data": False,
        "snapshot": {},
        "overall_light": "unknown",
    }
    fedora_debug = {
        "has_data": True,
        "signals": {
            "latest_snapshot_epoch": 4_102_444_800,
            "metrics": {
                "journal_warning_count": 7,
                "current_coredump_marker_count": 1,
                "gpu_driver_alert": True,
            },
            "lights": {
                "warnings": "yellow",
                "coredumps": "red",
                "gpu": "red",
            },
        },
        "overall_light": "red",
    }

    html = _render_dashboard(repos, host, agent_utilization, fedora_debug, port=5100)

    assert "Warnings" in html
    assert "Coredumps" in html
    assert "GPU" in html


@pytest.mark.unit
def test_gather_agent_utilization_data_loads_sidecar(tmp_path: Path):
    sidecar_path = tmp_path / "agent-utilization.json"
    sidecar_path.write_text(
        json.dumps(
            {
                "captured_at": 1.0,
                "overall_light": "yellow",
                "providers": {
                    "codex": {
                        "display_name": "Codex",
                        "summary": "P4% / S71%",
                        "light": "yellow",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    agent_utilization = gather_agent_utilization_data(sidecar_path)

    assert agent_utilization["has_data"] is True
    assert agent_utilization["overall_light"] == "yellow"
    assert agent_utilization["snapshot"]["providers"]["codex"]["summary"] == "P4% / S71%"


@pytest.mark.unit
def test_gather_fedora_debug_data_loads_sidecar(tmp_path: Path):
    sidecar_path = tmp_path / "tachometer-signals.json"
    sidecar_path.write_text(
        json.dumps(
            {
                "overall_light": "yellow",
                "buckets": {
                    "storage": {
                        "label": "Storage",
                        "summary": "btrfs counters",
                        "light": "yellow",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    fedora_debug = gather_fedora_debug_data(sidecar_path)

    assert fedora_debug["has_data"] is True
    assert fedora_debug["overall_light"] == "yellow"
    assert fedora_debug["signals"]["buckets"]["storage"]["summary"] == "btrfs counters"


@pytest.mark.unit
def test_gather_repo_data_ignores_stale_process_runs_for_no_run_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    portfolio_root = tmp_path / "portfolio"
    tachometer_root = portfolio_root / "util-repos" / "tachometer"
    repo_root = portfolio_root / "docs-only"
    profile_path = repo_root / ".tachometer" / "profile.json"
    profile_path.parent.mkdir(parents=True)
    profile_path.write_text(
        json.dumps(
            {
                "runs": [
                    {
                        "returncode": 127,
                        "proc_avg_cpu_percent": 1.0,
                        "runtime_seconds": 0.01,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "tachometer.server._load_downstream_repos",
        lambda _: [
            {
                "name": "docs-only",
                "path": "./docs-only",
                "no_run_reason": "No automated test suite",
            }
        ],
    )

    repos = gather_repo_data(tachometer_root)

    docs_repo = next(repo for repo in repos if repo["name"] == "docs-only")
    assert docs_repo["has_process"] is False
    assert docs_repo["run_summary"] == {}


@pytest.mark.unit
def test_validate_bind_host_rejects_non_loopback_without_opt_in():
    try:
        _validate_bind_host("0.0.0.0", allow_remote=False)
    except ValueError as exc:
        assert "--allow-remote" in str(exc)
    else:  # pragma: no cover - defensive
        raise AssertionError("expected ValueError for non-loopback bind")


@pytest.mark.unit
def test_validate_bind_host_allows_loopback_and_explicit_remote():
    _validate_bind_host("127.0.0.1", allow_remote=False)
    _validate_bind_host("0.0.0.0", allow_remote=True)


@pytest.mark.unit
def test_same_origin_request_requires_matching_host():
    headers = {
        "Host": "127.0.0.1:5100",
        "Origin": "http://127.0.0.1:5100",
    }
    assert _same_origin_request(headers) is True

    mismatched = {
        "Host": "127.0.0.1:5100",
        "Origin": "http://localhost:5100",
    }
    assert _same_origin_request(mismatched) is False


@pytest.mark.unit
def test_same_origin_request_accepts_forwarded_proxy_host():
    headers = {
        "Host": "127.0.0.1:5100",
        "X-Forwarded-Host": "tachometer.internal",
        "X-Forwarded-Proto": "https",
        "Origin": "https://tachometer.internal",
    }

    assert _same_origin_request(headers) is True


@pytest.mark.unit
def test_same_origin_request_rejects_forwarded_proto_mismatch():
    headers = {
        "Host": "127.0.0.1:5100",
        "X-Forwarded-Host": "tachometer.internal",
        "X-Forwarded-Proto": "https",
        "Origin": "http://tachometer.internal",
    }

    assert _same_origin_request(headers) is False


from tachometer.server import _temperature_light  # noqa: E402


def test_temperature_light_thresholds():
    assert _temperature_light(60.0, 80.0, 90.0) == "green"
    assert _temperature_light(80.0, 80.0, 90.0) == "yellow"
    assert _temperature_light(98.0, 80.0, 90.0) == "red"


@pytest.mark.unit
def test_thermal_limiter_post_applies_resamples_and_redirects(tmp_path, monkeypatch):
    import threading
    import urllib.error
    import urllib.request
    from http.server import HTTPServer

    from tachometer import limiters, thermal
    from tachometer.server import _Handler

    applied = []
    monkeypatch.setattr(
        limiters,
        "apply_setting",
        lambda kind, value: applied.append((kind, value)) or (True, "set"),
    )
    monkeypatch.setattr(thermal, "collect_sample", lambda: {"ts": 1000, "cpu": 50.0})
    handler = type("H", (_Handler,), {"tachometer_root": tmp_path})
    httpd = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_args, **_kwargs):
            return None

    opener = urllib.request.build_opener(NoRedirect)

    def post(origin):
        request = urllib.request.Request(
            base + "/thermal/limiters",
            data=b"setting=gpu_power&value=230&range=90d",
            headers={"Origin": origin},
        )
        try:
            return opener.open(request)
        except urllib.error.HTTPError as exc:
            return exc

    try:
        response = post(base)
        assert response.status == 303
        assert response.headers["Location"] == "/thermal?range=90d&msg=set&ok=1"
        assert applied == [("gpu_power", "230")]
        assert thermal.load_samples(thermal.samples_path(tmp_path))[-1]["cpu"] == 50.0

        assert post("https://evil.example").status == 403
        assert applied == [("gpu_power", "230")]

        def post_form(body: bytes):
            request = urllib.request.Request(
                base + "/thermal/limiters", data=body, headers={"Origin": base}
            )
            try:
                return opener.open(request)
            except urllib.error.HTTPError as exc:
                return exc

        # Only the fields that changed from what the page showed are applied.
        post_form(
            b"setting=disk&dev=sdb&scheduler=bfq&was_scheduler=bfq"
            b"&read_ahead=4096&was_read_ahead=8192&range=24h"
        )
        assert applied[-1] == ("disk", "sdb||4096")
        post_form(b"setting=disk_reset&dev=dm-2&range=24h")
        assert applied[-1] == ("disk_reset", "dm-2")
    finally:
        httpd.shutdown()


@pytest.mark.unit
def test_same_origin_falls_back_to_fetch_metadata_behind_no_referrer():
    # Behind Referrer-Policy: no-referrer a same-site form arrives with Origin: null.
    proxied = {"Host": "tachometer.internal", "Origin": "null", "Sec-Fetch-Site": "same-origin"}
    assert _same_origin_request(proxied) is True
    assert (
        _same_origin_request({"Host": "tachometer.internal", "Sec-Fetch-Site": "same-origin"})
        is True
    )

    for site in ("cross-site", "same-site", "none", ""):
        assert (
            _same_origin_request({"Host": "h", "Origin": "null", "Sec-Fetch-Site": site}) is False
        )
    assert _same_origin_request({"Host": "h"}) is False
    # A real foreign Origin is refused even if fetch metadata claims otherwise.
    forged = {"Host": "h", "Origin": "https://evil.example", "Sec-Fetch-Site": "same-origin"}
    assert _same_origin_request(forged) is False


@pytest.mark.unit
def test_lamps_light_every_colour_seen_in_recent_readings():
    from tachometer.server import _lamps

    def reading(light):
        return {"overall_light": light, "lights": {"proc_runtime": light}}

    html = _lamps([reading("yellow"), reading("green")])

    assert html.count('data-lit="1"') == 2
    assert html.count('data-lit="0"') == 1
    assert "Changing:" in html
    assert _lamps([]) == ""


@pytest.mark.unit
def test_light_history_evaluates_each_run_on_its_own(tmp_path: Path):
    from tachometer.server import _light_history

    profile = tmp_path / "profile.json"
    runs = [
        {"proc_avg_cpu_percent": 1.0, "runtime_seconds": seconds, "returncode": 0}
        for seconds in (10.0, 200.0)
    ]
    profile.write_text(json.dumps({"samples": [], "runs": runs}), encoding="utf-8")

    history = _light_history(profile, "process")

    assert [r["lights"]["proc_runtime"] for r in history] == ["green", "yellow"]


@pytest.mark.unit
def test_history_summary_counts_colours_and_reports_the_latest():
    from tachometer.server import _history_summary

    history = [
        {"overall_light": light, "lights": {"swap": light}}
        for light in ("yellow", "yellow", "green")
    ]

    summary = _history_summary(history)

    assert summary["readings"] == 3
    assert summary["latest"] == "green"
    assert summary["counts"] == {"green": 1, "yellow": 2, "red": 0, "unknown": 0}
    assert summary["lights"]["swap"] == {"latest": "green", "counts": summary["counts"]}
    assert _history_summary([])["latest"] == "unknown"
