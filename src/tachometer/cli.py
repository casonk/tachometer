from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

from .agent_usage import collect_agent_utilization
from .backlog import prune_resolved_backlog, update_backlog
from .light_history import record_lights
from .manifest import load_manifest
from .notify import notify_new_red_lights, send_to_channels
from .profile import (
    append_profile_sample,
    collect_host_resource_snapshot,
    collect_repo_resource_snapshot,
    prune_profile_by_age,
    run_profiled_command,
    summarize_delta_pairs,
    summarize_run_records,
    summarize_samples,
    write_summary,
)
from .repo_limits import calibrate, thresholds_for
from .settings import load_settings, retention, settings_path
from .stoplight import (
    HOST_THRESHOLDS,
    evaluate_delta,
    evaluate_host,
    evaluate_process,
    evaluate_repo,
)


def _maybe_notify(manifest, newly_opened: list) -> None:
    if (
        newly_opened
        and manifest.notify_shock_relay_root
        and manifest.notify_service
        and manifest.notify_target
    ):
        notify_new_red_lights(
            newly_opened,
            shock_relay_root=manifest.notify_shock_relay_root,
            service=manifest.notify_service,
            target=manifest.notify_target,
            config_path=manifest.notify_config_path,
            repo_name=manifest.name,
        )


def _notify_latency(manifest, notify: dict, entries: list) -> None:
    """Latency alerts go to every ``[[notify.channels]]`` entry, else to the manifest's [notify].

    Never silent: alerts raised with nowhere to go, and channels that fail, are said on stderr
    (the journal) so a broken alert path shows up instead of looking like a quiet system.
    """
    if not entries:
        return
    channels = notify.get("channels") if isinstance(notify.get("channels"), list) else []
    root = notify.get("shock_relay_root") or manifest.notify_shock_relay_root
    if channels and root:
        for failure in send_to_channels(
            entries, shock_relay_root=root, channels=channels, repo_name=manifest.name
        ):
            print(f"service-latency: alert delivery failed: {failure}", file=sys.stderr)
        return
    if manifest.notify_shock_relay_root and manifest.notify_service and manifest.notify_target:
        _maybe_notify(manifest, entries)
        return
    print(
        f"service-latency: {len(entries)} alert(s) raised but no notify channel is configured; "
        "set [[notify.channels]] in service-latency.local.toml",
        file=sys.stderr,
    )


def _snapshot(args: argparse.Namespace) -> int:
    manifest = load_manifest(args.manifest)
    s = settings_path(args.manifest)
    ret = retention(load_settings(s))
    label = args.label or manifest.default_label
    snapshot = collect_repo_resource_snapshot(
        path=manifest.disk_path,
        repo_root=manifest.repo_root,
    )
    payload = {"name": label, "phase": args.phase, **asdict(snapshot)}
    append_profile_sample(
        manifest.profile_path,
        payload,
        repo_metadata=manifest.repo_metadata(),
    )
    prune_profile_by_age(
        manifest.profile_path,
        sample_days=ret["sample_days"],
        run_days=ret["run_days"],
    )
    summary = summarize_samples(manifest.profile_path)
    write_summary(manifest.summary_path, summary)
    own = thresholds_for(calibrate(manifest.profile_path), "system")
    record_lights(manifest.profile_path, "system", evaluate_repo, own)
    backlog_path = manifest.profile_path.parent / "backlog.json"
    _, newly_opened = update_backlog(
        backlog_path,
        "system",
        evaluate_repo(summary, own),
    )
    prune_resolved_backlog(backlog_path, resolved_days=ret["backlog_resolved_days"])
    _maybe_notify(manifest, newly_opened)
    print(json.dumps(payload, indent=2))
    return 0


def _sample_host(args: argparse.Namespace) -> int:
    from . import thermal

    manifest = load_manifest(args.manifest)
    path = thermal.samples_path(manifest.repo_root)
    sample = thermal.collect_sample()
    keep_days = args.keep_days if args.keep_days else thermal.DEFAULT_KEEP_DAYS
    aggregate_days = args.aggregate_days or thermal.DEFAULT_AGGREGATE_DAYS
    kept = thermal.append_sample(path, sample, keep_days=keep_days, aggregate_days=aggregate_days)
    print(json.dumps({"path": str(path), "kept": kept, "sample": sample}, sort_keys=True))
    return 0


def _bench(args: argparse.Namespace) -> int:
    from . import bench

    manifest = load_manifest(args.manifest)
    if not args.auto and not args.tier:
        raise SystemExit("bench: give --tier short|mid|full, or --auto for the nightly timer")
    return bench.main(manifest.repo_root, args.tier, auto=args.auto)


def _service_latency(args: argparse.Namespace) -> int:
    from . import service_latency as sl

    manifest = load_manifest(args.manifest)
    config = sl.load_config(Path(args.manifest).parent / sl.CONFIG_NAME)
    if args.action == "startup":
        wanted = [s for s in config["services"] if s.name == args.service]
        if not wanted:
            raise SystemExit(
                f"service-latency: no service named {args.service!r} in {sl.CONFIG_NAME}"
            )
        result = sl.measure_startup(wanted[0], timeout=args.timeout)
        print(json.dumps(result, indent=2))
        return 0 if result["ready"] else 1
    if args.action == "mutation":
        if config["mutation_errors"]:
            raise SystemExit(
                "service-latency: invalid [[mutations]] entry: "
                + "; ".join(config["mutation_errors"])
            )
        wanted = [m for m in config["mutations"] if m.name == args.mutation]
        if not wanted:
            raise SystemExit(
                f"service-latency: no safe mutation named {args.mutation!r} in {sl.CONFIG_NAME}"
            )
        record = sl.run_mutation(manifest.repo_root, wanted[0], config["settings"])
        print(
            json.dumps(record, indent=2, sort_keys=True)
            if args.json
            else sl.mutation_summary_line(record)
        )
        return 0 if record["ok"] else 1
    if not config["services"]:
        raise SystemExit(f"service-latency: no services configured; see {sl.CONFIG_NAME}.example")
    result = sl.run_probe(manifest.repo_root, config)
    entries = sl.alert_messages(result["events"], result["records"])
    _notify_latency(manifest, config.get("notify", {}), entries)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(sl.summary_line(result["records"], result["events"]))
    return 0


def _host_snapshot(args: argparse.Namespace) -> int:
    manifest = load_manifest(args.manifest)
    s = settings_path(args.manifest)
    ret = retention(load_settings(s))
    label = args.label or "host-snapshot"
    snapshot = collect_host_resource_snapshot(path=manifest.disk_path)
    payload = {"name": label, "phase": args.phase, **asdict(snapshot)}
    append_profile_sample(manifest.host_profile_path, payload)
    prune_profile_by_age(
        manifest.host_profile_path,
        sample_days=ret["sample_days"],
        run_days=ret["run_days"],
    )
    summary = summarize_samples(manifest.host_profile_path)
    write_summary(manifest.host_summary_path, summary)
    record_lights(manifest.host_profile_path, "host", evaluate_host, HOST_THRESHOLDS)
    host_backlog_path = manifest.host_profile_path.parent / "host-backlog.json"
    _, newly_opened = update_backlog(host_backlog_path, "host", evaluate_host(summary))
    prune_resolved_backlog(host_backlog_path, resolved_days=ret["backlog_resolved_days"])
    _maybe_notify(manifest, newly_opened)
    print(json.dumps(payload, indent=2))
    return 0


def _agent_utilization(args: argparse.Namespace) -> int:
    manifest = load_manifest(args.manifest)
    summary_path = manifest.repo_root / ".tachometer" / "agent-utilization.json"
    summary = collect_agent_utilization()
    write_summary(summary_path, summary)
    print(json.dumps(summary, indent=2))
    return 0


def _run(args: argparse.Namespace) -> int:
    manifest = load_manifest(args.manifest)
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        raise SystemExit("tachometer run requires a command after --")

    record = run_profiled_command(
        name=args.name or manifest.default_label,
        command=command,
        profile_path=manifest.profile_path,
        repo_root=manifest.repo_root,
        path=manifest.disk_path,
        cwd=manifest.repo_root,
        repo_metadata=manifest.repo_metadata(),
    )
    write_summary(manifest.summary_path, record["summary"])
    limits = calibrate(manifest.profile_path)
    views = [("system", evaluate_repo), ("delta", evaluate_delta)]
    # A run without per-process data would log the previous run a second time.
    if "proc_avg_cpu_percent" in record:
        views.append(("process", evaluate_process))
    for view, evaluate in views:
        record_lights(manifest.profile_path, view, evaluate, thresholds_for(limits, view))
    backlog_path = manifest.profile_path.parent / "backlog.json"
    _, sys_new = update_backlog(
        backlog_path, "system", evaluate_repo(record["summary"], thresholds_for(limits, "system"))
    )
    delta_new: list = []
    delta_summary = summarize_delta_pairs(manifest.profile_path)
    if delta_summary.get("pair_count", 0) > 0:
        _, delta_new = update_backlog(
            backlog_path, "delta", evaluate_delta(delta_summary, thresholds_for(limits, "delta"))
        )
    run_new: list = []
    run_summary = summarize_run_records(manifest.profile_path)
    if run_summary.get("qualifying_run_count", 0) > 0:
        _, run_new = update_backlog(
            backlog_path,
            "process",
            evaluate_process(run_summary, thresholds_for(limits, "process")),
        )
    s = settings_path(args.manifest)
    ret = retention(load_settings(s))
    prune_profile_by_age(
        manifest.profile_path,
        sample_days=ret["sample_days"],
        run_days=ret["run_days"],
    )
    prune_resolved_backlog(backlog_path, resolved_days=ret["backlog_resolved_days"])
    _maybe_notify(manifest, sys_new + delta_new + run_new)
    print(json.dumps(record, indent=2))
    return int(record["returncode"])


def _limits(args: argparse.Namespace) -> int:
    manifest = load_manifest(args.manifest)
    print(json.dumps(calibrate(manifest.profile_path, reset=args.reset), indent=2))
    return 0


def _summarize(args: argparse.Namespace) -> int:
    manifest = load_manifest(args.manifest)
    summary = summarize_samples(manifest.profile_path)
    write_summary(manifest.summary_path, summary)
    print(json.dumps(summary, indent=2))
    return 0


def _host_summarize(args: argparse.Namespace) -> int:
    manifest = load_manifest(args.manifest)
    summary = summarize_samples(manifest.host_profile_path)
    write_summary(manifest.host_summary_path, summary)
    print(json.dumps(summary, indent=2))
    return 0


def _serve(args: argparse.Namespace) -> int:
    from .server import serve

    manifest = load_manifest(args.manifest)
    serve(
        manifest.repo_root,
        host=args.host,
        host_summary_path=manifest.host_summary_path,
        port=args.port,
        allow_remote=args.allow_remote,
        allowed_hosts=tuple(args.allowed_host or ()),
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Shared repo and resource profiling helpers")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    snapshot_parser = subparsers.add_parser("snapshot", help="Collect one repo snapshot")
    snapshot_parser.add_argument("--manifest", required=True)
    snapshot_parser.add_argument("--label", default=None)
    snapshot_parser.add_argument("--phase", default="snapshot")
    snapshot_parser.set_defaults(func=_snapshot)

    host_snapshot_parser = subparsers.add_parser(
        "host-snapshot",
        help="Collect one canonical host snapshot",
    )
    host_snapshot_parser.add_argument("--manifest", required=True)
    host_snapshot_parser.add_argument("--label", default=None)
    host_snapshot_parser.add_argument("--phase", default="snapshot")
    host_snapshot_parser.set_defaults(func=_host_snapshot)

    sample_host_parser = subparsers.add_parser(
        "sample-host",
        help="Append one host temperature and load sample to the thermal history",
    )
    sample_host_parser.add_argument("--manifest", required=True)
    sample_host_parser.add_argument(
        "--keep-days",
        type=float,
        default=None,
        help="Days of five-minute samples to keep (default: 30).",
    )
    sample_host_parser.add_argument(
        "--aggregate-days",
        type=float,
        default=None,
        help="Days of hourly min/mean/max records to keep (default: 90).",
    )
    sample_host_parser.set_defaults(func=_sample_host)

    bench_parser = subparsers.add_parser(
        "bench",
        help="Run a benchmark tier (short/mid/full), or the overdue one with --auto",
    )
    bench_parser.add_argument("--manifest", required=True)
    bench_parser.add_argument("--tier", choices=["short", "mid", "full"], default=None)
    bench_parser.add_argument(
        "--auto",
        action="store_true",
        help="Nightly mode: run the most overdue tier, only inside 02:00-05:00",
    )
    bench_parser.set_defaults(func=_bench)

    latency_parser = subparsers.add_parser(
        "service-latency",
        help="Probe per-service listen/ready/reply latency and alert on regressions",
    )
    latency_parser.add_argument("action", choices=["probe", "startup", "mutation"])
    latency_parser.add_argument("--manifest", required=True)
    latency_parser.add_argument(
        "--service", help="startup: the service to time (run right after a restart)"
    )
    latency_parser.add_argument(
        "--mutation", help="mutation: the explicitly safe synthetic mutation to benchmark"
    )
    latency_parser.add_argument(
        "--timeout", type=float, default=120.0, help="startup: give up after this many seconds"
    )
    latency_parser.add_argument(
        "--json", action="store_true", help="probe: print the full records, not one summary line"
    )
    latency_parser.set_defaults(func=_service_latency)

    agent_utilization_parser = subparsers.add_parser(
        "agent-utilization",
        help="Collect local AI provider utilization from CLI caches",
    )
    agent_utilization_parser.add_argument("--manifest", required=True)
    agent_utilization_parser.set_defaults(func=_agent_utilization)

    run_parser = subparsers.add_parser("run", help="Profile a command with pre/post samples")
    run_parser.add_argument("--manifest", required=True)
    run_parser.add_argument("--name", default=None)
    run_parser.add_argument("command", nargs=argparse.REMAINDER)
    run_parser.set_defaults(func=_run)

    limits_parser = subparsers.add_parser(
        "limits", help="Print this repo's own stoplight limits, setting any that are missing"
    )
    limits_parser.add_argument("--manifest", required=True)
    limits_parser.add_argument(
        "--reset", action="store_true", help="Set every limit again from the current history"
    )
    limits_parser.set_defaults(func=_limits)

    summarize_parser = subparsers.add_parser("summarize", help="Print the current JSON summary")
    summarize_parser.add_argument("--manifest", required=True)
    summarize_parser.set_defaults(func=_summarize)

    host_summarize_parser = subparsers.add_parser(
        "host-summarize",
        help="Print the canonical host JSON summary",
    )
    host_summarize_parser.add_argument("--manifest", required=True)
    host_summarize_parser.set_defaults(func=_host_summarize)

    serve_parser = subparsers.add_parser("serve", help="Start the portfolio dashboard web server")
    serve_parser.add_argument("--manifest", required=True, help="Path to tachometer profile.toml")
    serve_parser.add_argument("--host", default="127.0.0.1")
    serve_parser.add_argument("--port", type=int, default=5100)
    serve_parser.add_argument("--allow-remote", action="store_true")
    serve_parser.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        metavar="NAME",
        help="Extra Host name the dashboard answers to besides loopback (repeatable); "
        "see config/tachometer/server.toml.example.",
    )
    serve_parser.set_defaults(func=_serve)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
