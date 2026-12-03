# LESSONSLEARNED.md

Tracked durable lessons for `tachometer`.
Unlike `CHATHISTORY.md`, this file should keep only reusable lessons that
should change how future sessions work in this repo.

## How To Use

- Read this file after `AGENTS.md` and before `CHATHISTORY.md` when resuming
  work.
- Add lessons that generalize beyond a single session.
- Keep entries concise and action-oriented.
- Do not use this file for transient status updates or full session logs.

## Lessons

- Benchmark a web mutation through canonical-state visibility, not only its HTTP reply. Give every sample a unique
  nonce and require the verifier to observe that nonce, or a pre-existing state can satisfy the wait and hide the
  latency users actually experience. Repeated probes must use isolated synthetic state and explicit safe opt-in.

- Dashboard log files that are overwritten at the start of a background run
  need rotation before opening the new log. Keep the active log stable for UI
  tailing, keep a small number of loose archives for quick inspection, and
  compress older logs into dated bundles so failed or long-running
  investigations are not lost when a user retries.
- Disk red-light backlog entries are a cross-repo automation contract. Keep
  `system.disk` and `host.disk` suggestions pointed at the shared
  traction-control disk-pressure agentic remediation job and reversible
  repo-local archive automation, rather than manual deletion.
- Keep heterogeneous host-level telemetry, such as local AI-provider token
  usage, in a dedicated sidecar instead of forcing it into the repo snapshot
  summary schema.
- Dashboard servers that expose action endpoints should keep loopback defaults
  in both the CLI and the server layer, and require an explicit opt-in before
  binding on non-loopback interfaces.
- Browser-triggered POST actions on lightweight `http.server` dashboards still
  need origin checks when the UI is meant to be used interactively.
- Clockwork/systemd entries that target shell scripts should invoke them via
  `bash` or keep the execute bit under test; a missing executable bit turns
  into a `203/EXEC` unit failure even when the script body itself is fine.
- Portfolio runner metadata streams with optional fields must use a
  non-whitespace delimiter or a structured format; Bash `read` with whitespace
  `IFS` collapses empty fields and can accidentally execute `no_run_reason`
  prose as a command.

- Keep repo-local manifests and examples free of machine-specific absolute
  paths; tracked profiling conventions should travel cleanly between portfolio
  repos and fresh clones.
- Preserve the origin profiler's field names in shared summaries unless a
  downstream migration explicitly coordinates a schema change.
- Keep profiling outputs local-only under `.tachometer/` so tracked repos do
  not accumulate host-specific resource histories by default.
- Keep wide telemetry tables inside a labeled, keyboard-focusable horizontal
  scroll region rather than letting them expand a dashboard beyond the mobile
  viewport.
