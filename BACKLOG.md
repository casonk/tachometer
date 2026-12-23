# Profiling Backlog

All originally-planned items are now implemented.

## Open

- [x] **Reject unexpected `Host` headers on the dashboard.** `_same_origin_request` compares `Origin` with the request's own `Host`, so a DNS-rebinding page (attacker hostname resolving to 127.0.0.1) sends matching `Host` and `Origin` and is treated as same-origin, which reaches the state-changing POSTs (`/api/run-all`, `/admin/settings`, `/thermal/limiters`). Add an allowed-host list (loopback names by default; the private edge's name via config) and refuse other `Host` values. (done: `_host_header_allowed`, `--allowed-host`)

## Implemented

### System view
- ✅ **Load average** — `avg_loadavg_1m` normalised by `cpu_count`, subline in CPU cell; stoplight green <70%, yellow <90%
- ✅ **Swap usage** — `/proc/meminfo` SwapTotal/SwapFree, swap% subline in Memory cell; green <10%, yellow <40%
- ✅ **GPU memory used** — `avg_gpu_mem_used_mb`, VRAM% subline in GPU cell; green <70%, yellow <90%
- ✅ **Git commit count** — `git rev-list --count HEAD`, shown in Repo cell
- ✅ **Dependency count** — scans `requirements*.txt` + `pyproject.toml`, shown in Repo cell
- ✅ **Build artefact size** — scans `dist/`, `build/`, `*.egg-info/`, shown in Repo Size cell; green <100 MB, yellow <1 GB

### Delta view
- ✅ **Disk I/O** — `psutil.disk_io_counters()` delta, combined ΔDisk I/O cell (↓read / ↑write)
- ✅ **Network I/O** — `psutil.net_io_counters()` delta, ΔNetwork cell (↓recv / ↑sent)

### Process view
- ✅ **Runtime duration trend** — `avg_runtime_seconds` with latest/max subline; green <60s, yellow <300s
- ✅ **Thread count peak** — sampled in `_monitor_process`, shown in Extras cell; green <100, yellow <500
- ✅ **Page faults** — rusage `ru_majflt` delta, major faults in Extras cell; green <500, yellow <5000
- ✅ **Context switches** — cumulative `num_ctx_switches()` delta from first→last psutil sample, involuntary count in Extras cell; green <10k, yellow <100k
- ✅ **Energy / power** — Intel RAPL `/sys/class/powercap/intel-rapl/intel-rapl:0/energy_uj` delta, shown as joules in Extras cell (informational, no stoplight)

## Future ideas

- [ ] [manual:2026-10-15] **Ask GitHub Support to purge pre-rewrite commits** — this
  repository's published history was rewritten (most recently on 2026-10-15,
  to remove per-commit AI attribution trailers). GitHub keeps serving the old
  commits to anyone with a hash, and through the read-only `refs/pull/*` refs
  of earlier pull requests, until Support garbage-collects them. The request
  is filed once for the whole portfolio from traction-control's backlog; mark
  this done when an old hash returns 404 here. Never push an old clone's
  history back.

- [ ] [manual:2026-10-18] **PCIe link rev limiters.** Add a row per NVMe drive and GPU
  to the `/thermal` Rev limiters table with the current link speed and width
  against the device's and port's maximum (`/sys/bus/pci/devices/*/current_link_speed`,
  `current_link_width`, `max_link_*`, no root needed), amber when a link trains
  below what both ends support. On the workstation both NVMe drives run PCIe 3.0
  x2 although they are x4 devices; this was found only by hand while tuning
  read-ahead (see fedora-debugg's backlog for the hardware review).
- [ ] [manual:2026-10-18] **Firmware in the host view.** Show the board and BIOS
  version and date (`/sys/class/dmi/id/{board_name,bios_version,bios_date}`,
  readable without root) on `/thermal` or the host banner, so an outdated BIOS
  (currently 3006 from 2021-10-12) stays visible.

### CPU temperature on Apple Silicon

The root-run powermetrics collector gives Intel Macs CPU and GPU die
temperatures and every Mac a thermal-pressure light, but Apple Silicon
`powermetrics` reports no temperatures. Its die sensors are reachable only
through private IOKit HID interfaces; add a reader only if one proves stable
across macOS releases, and keep it in the root collector rather than the
user-run sampler.

### Detailed monitoring on Windows

The package installs and runs on Windows, but measures very little there. The
`resource` module does not exist, and every `/proc` and `/sys` signal is
Linux-only, so without `psutil` a profiled command reports `None` for CPU
percent, peak RSS and fault counts. See the platform table in `README.md`.

Worth supporting properly if anything in the portfolio is ever profiled on
Windows. Roughly in order of value per unit of effort:

- **Make `psutil` the primary collector rather than the fallback** — it already
  supports Windows and supplies per-process CPU, memory, I/O and context
  switches. Today rusage is preferred and psutil fills gaps; inverting that
  would make Windows a first-class path without new dependencies on Linux.
  Largest win, and mostly a reordering of existing code.
- **Declare `psutil` as an optional extra** — `pip install tachometer[metrics]`,
  so the richer path is discoverable instead of relying on the user happening
  to have it. Currently it is an undeclared soft dependency.
- **Windows peak working set** — `GetProcessMemoryInfo` via `ctypes`, or
  `psutil.Process.memory_info().peak_wset`, as the analogue of `ru_maxrss`.
- **Windows CPU time** — `GetProcessTimes` for kernel/user split, the analogue
  of `ru_utime`/`ru_stime`.
- **Windows counterparts for the host snapshot** — load average has no direct
  equivalent; the closest is the processor queue length from performance
  counters. Uptime, process count and memory detail are all available through
  `psutil` without `/proc`.
- **Energy** — no RAPL equivalent is exposed on Windows. Intel Power Gadget is
  discontinued, so this may simply stay Linux-only, and saying so explicitly is
  a better outcome than leaving the field silently empty.

Non-goal for now: temperature and fan RPM. Both need vendor-specific WMI
providers or kernel drivers, and the payoff does not justify that surface.

### Other

- **Per-process network I/O** — `/proc/<pid>/net/dev` delta for the process tree; more precise than system-wide counters
- **Dependency vulnerability scan** — run `pip-audit` or `safety` in the background and surface CVE counts
- **Test coverage trend** — parse `.coverage` or `coverage.xml` and track line/branch coverage over time
- **Cold-start time** — measure time-to-first-output for CLI tools (import overhead)

## Done

- [x] [manual:2026-10-26] **Keep thermal benchmark results accessible on mobile.**
  Put the wide results table in a labeled, keyboard-focusable horizontal-scroll
  region so it no longer expands the page beyond the viewport.

- [x] [manual:2026-10-18] **Benchmark suite (longer, repeatable)** — `tachometer bench` with weekly short / monthly mid / quarterly full tiers, nightly timer template, guardrails (quiet window, streaming check, upscaler paused, idle check, 78/72 °C stage stops with cool-down, lock, low priority, read-only), history in `.tachometer/bench-history.jsonl` and a Benchmarks card on `/thermal`. Follow-ups: charts of the history over time; fio-based random I/O if fio is installed.

## Pending

- [ ] [manual:2026-12-23] **Move CI change detection to the shared workflow.** `ci.yml` and `scripts/ci_changes.sh`
  are the first version; switch to the one in `casonk/.github` once it exists.
- [ ] [manual:2026-12-23] **Upload build artifacts from CI.** Attach the wheel and sdist to CI runs when the install-check
  paths changed, with a short `retention-days`; release publishing stays as it is.
- [ ] [codecov:2026-11-25] **Raise patch coverage on PR #64: 72.973% patched, 10 changed lines have no test coverage.** Files: src/tachometer/cli.py (10 missing, 37.5%). Add tests for the uncovered lines. (codecov-pr:64, https://github.com/casonk/tachometer/pull/64#issuecomment-7155208775)
- [ ] [codecov:2026-11-20] **Raise patch coverage on PR #58: 66.6667% patched, 1 changed lines have no test coverage.** Files: src/tachometer/server.py (1 missing, 66.66%). Add tests for the uncovered lines. (codecov-pr:58, https://github.com/casonk/tachometer/pull/58#issuecomment-7048948548)
