# Changelog

## Unreleased

- Web pages are wider on desktop: the portfolio content width is now 90rem (was 70rem).
- Web pages use the portfolio's one content width (70rem), so pages line up with each other on desktop.
- `/thermal` names the board and the BIOS version and date (`/api/thermal` returns them as `firmware`), so an outdated BIOS stays in view.
- Every snapshot and profiled run appends its stoplight results, values and the limits in force to `.tachometer/stoplight-history.jsonl` (host readings included, `view` = `host`). The file is never pruned, so a later tool can tune limits from it.
- Each repo has its own limits, set once from its history (`.tachometer/limits.json`): yellow above the 75th percentile of its successful readings, red well past anything seen. They are set on the next snapshot or run once a metric has 5 readings, then stay fixed; `tachometer limits --manifest … --reset` sets them again. `/api/status` lists them as `limits`.
- Stoplights have three lamps. Every colour seen in the last 5 readings is lit and the latest one is ringed, so a light that moves between green and yellow shows both. Rows and host chips have them, the **Lights** bar counts how many repos changed colour per metric (⇄), and the host banner gains a **Swap** chip. `/api/status` carries the same as `history` on the host and on each repo view: the latest colour and the count of each colour, overall and per light.
- Repo stoplights now use only the repo's own metrics (size, build artefacts, runs). Machine-wide CPU, memory, swap, disk and GPU readings stay on the host banner and no longer turn every repo yellow or red, or open per-repo backlog entries.
- Each dashboard row has an **Update** button that re-profiles just that repo.
- A repo whose only red light is a failed run shows **FAILED** instead of **THROTTLE**.
- CI uploads the wheel and sdist (kept 14 days) when the packaged files change.
- CI runs tests only when something other than Markdown or `docs/` changes, and the install check only when `src/`, `pyproject.toml`, `README.md`, `LICENSE` or the CI definition changes (the shared `change-detection.yml`). A new push to a branch cancels its outdated run.
- `/thermal` shows the configured temperature limits (job scheduler deferral, upscaler pause, benchmark stop) in a Temperature limits card and as dashed lines on the temperature chart, and `/api/thermal` returns them as `temperature_limits`. The job, upscaler and benchmark limits can be edited there; saving a changed upscaler limit restarts `clockwork-upscale.service`.
- Add opt-in synthetic mutation benchmarks to `service-latency`: each sample carries a unique nonce and measures both
  HTTP response and the time until that new canonical state is observable. Results are retained locally in
  `.tachometer/mutation-latency.jsonl`; unsafe, irreversible, or owner-data benchmarks are rejected by contract.
- The Service latency page has an **Update rate** column: each probe reads every service's own report of how old its pages can be from the path in the new `[update_rate]` config table; the dashboard reports its own at `/api/update-rate`.
- The dashboard re-parses a repo profile only when its file changes (mtime and size) instead of on every page load: `gather_repo_data` went from ~134 ms to ~15 ms, which was most of the dashboard's ~108 ms reply time.

- Service latency alerts now go to every `[[notify.channels]]` entry (gmail, signal, telegram, twilio, whatsapp) from `service-latency.local.toml`, and say so on stderr when an alert has no channel or a channel fails, instead of being dropped silently. A `[units]` table maps services whose unit is not `<name>.service`, so `unit_age_s` is filled for them.
- Add the dashboard's Service latency page (`/latency`, `/api/latency`): latest reply p50/p95, baseline, trend, alert state and recent startup timings per configured service, with **Probe now** and per-service **Time startup** buttons that run in the background. A manual probe keeps its samples but leaves the alert state to the scheduled run, so a notification is never swallowed.
- `service-latency probe` now prints one summary line per run (services, failures, slowest, alerts) instead of the full JSON, so the timer's journal stays readable; `--json` prints the records. Registry services default to a unit named `<name>.service`, so records carry `unit_age_s` where that unit exists (user or system scope).
- Add `tachometer service-latency` (`probe` and `startup`): per-service connect, reply (p50/p95) and time-to-ready measurements on loopback, a pruned history in `.tachometer/service-latency.jsonl`, and transition-only alerts for regressions and repeated failures through the existing shock-relay notify settings. Portable (standard library only). See `config/tachometer/service-latency.toml.example`.
- Match the portfolio type scale: take the font, size and monospace stack from the shared theme tokens (`--font`, `--font-size`, `--mono`) so the top bar's font choice applies here, and keep the page heading at the home page's scale.
- Take the dashboard's Host check from the shared portfolio site seam (re-vendored): the site's registered hostname (and `PORTFOLIO_ALLOWED_HOSTS`) are allowed automatically, so a proxied dashboard no longer needs `config/tachometer/server.local.toml`; that file, `TACHOMETER_ALLOWED_HOSTS` and `--allowed-host` still add names. A server bound beyond loopback is now checked once the site has a registered name.

- Refuse requests whose `Host` header is not a loopback name or one configured with `--allowed-host`, `TACHOMETER_ALLOWED_HOSTS` or the ignored `config/tachometer/server.local.toml` (see `server.toml.example`). A DNS-rebinding page sent a matching `Host` and `Origin` and was treated as same-origin, reaching the dashboard's state-changing endpoints. **Upgrade note:** a dashboard reached through a reverse proxy that forwards its own hostname as `Host` must list that name or it will get 403; a server bound beyond loopback with `--allow-remote` and no names listed is not checked.
- Make retention settings safe to hand-edit: a zero, negative, non-numeric or non-integer period in `settings.toml` now means the 365-day default instead of putting the prune cutoff at or after now (which would delete every sample), and a `[retention]` entry that is not a table no longer crashes the loader.

- Re-vendor the portfolio theme fallback: the top bar's theme menu offers This site / Everywhere and "Follow the global theme".
- Answer `/_portfolio/*` itself from a vendored portfolio site seam (`tachometer/portfolio/`), so the theme and top bar work with no Caddy in front: the owner-only site store first, then a pinned fallback copy. Add `/.portfolio` (ignored) and `config/portfolio-site.example.toml`. See traction-control `docs/portfolio-sites.md`.

- Follow the portfolio system themes: the dashboard, admin and thermal pages take their colours from the shared tokens (`/_portfolio/theme.css`), so the theme chosen in the top bar restyles them. Status colours, the traffic-light dots and the bars use the theme's green, yellow and red.

- Load the portfolio top bar (`<script src="/_portfolio/chrome.js" defer></script>`, served by the shared Caddy) on the dashboard, admin and thermal pages, so the global navigation and theme rotator appear here too.
- Keep the benchmark results table inside the thermal page on narrow screens
  with an accessible horizontal-scroll region.
- Document that recent Apple Silicon laptops publish no battery temperature to
  `ioreg`, so the macOS board reading stays empty there.
- Add a root-run macOS collector (`scripts/macos/powermetrics_collector.py`,
  installed by `sudo bash scripts/macos/install_powermetrics_collector.sh` as a
  root-owned copy and LaunchDaemon). Pointed at its output with
  `TACHOMETER_MACOS_POWERMETRICS`, the host sampler adds a Thermal pressure
  light on every Mac and CPU/GPU die temperature and fan speed on Intel Macs.
- The host sampler runs on macOS. It records the battery temperature from
  `ioreg` as the board reading and each physical disk's SMART verdict from
  `diskutil` for the Drive health light, all without root. The host-sampler
  template renders for `launchd-user` (it withdraws `accuracy_sec` and puts
  Homebrew's Python first on `PATH`); this needs the clockwork release that
  maps stepped-minute calendars.
- The host-sampler clockwork template now carries `TACHOMETER_SMART_DIR` (empty
  by default) in `[jobs.environment]`. Set it in the rendered
  `config/clockwork/host-sampler.toml`, which is now gitignored, instead of a
  hand-written systemd drop-in.
- The host sampler now reads SMART history when it is configured. If
  `TACHOMETER_SMART_DIR` names a directory of per-drive JSON-lines histories
  written by a root-run SMART collector, each sample includes the
  latest fresh SMART temperature per drive alongside the kernel's readings, and
  `/thermal` shows a Drive health chip: red when a drive fails its SMART
  health check, yellow when a fault counter rose since the previous snapshot.
  Snapshots older than three hours are ignored. The sampler still needs no
  root; it only reads.
- Thermal history retention is now tiered. Five-minute samples are kept for 30
  days (was 14); older ones are folded into one record per hour (minimum, mean,
  maximum) in `.tachometer/host-samples-hourly.jsonl` and kept for 90 days.
  `/thermal` gains 30d and 90d ranges drawn from hourly points: peak
  temperature and fan speed, mean load. `sample-host` accepts `--keep-days` and
  `--aggregate-days`.
- Added a host thermal history. `tachometer sample-host` (wrapper
  `scripts/sample_host.sh`, timer template
  `config/clockwork/host-sampler.toml.template`) appends CPU, GPU, board and
  per-drive temperatures, fan speed and load to
  `.tachometer/host-samples.jsonl` every five minutes and keeps 14 days. The
  dashboard serves it at `/thermal` (and `/api/thermal`) as a time series with a
  crosshair readout, 6h/24h/7d ranges, a table view, and a stoplight per
  reading. Everything is read without root; SATA drive temperatures need the
  kernel's `drivetemp` module.
- Fixed the CPU temperature reading. `_read_cpu_temp` returned the first
  thermal zone with a value, which on many desktops is the ACPI board sensor
  (`acpitz`) and sits near room temperature while the processor is at its
  limit. It now reads only a zone or hwmon chip that names the CPU package
  (`x86_pkg_temp`, `coretemp`, `k10temp`, ...) and reports no value rather than
  an unrelated sensor.
- The host banner now colours CPU and GPU temperature (yellow from 80 C / 78 C,
  red from 90 C / 85 C) instead of always showing them as neutral.
- Documented what `tachometer` can actually measure per platform. The README
  now carries a signal-by-signal table: Linux is the reference platform, macOS
  loses every `/proc` and `/sys` signal, and Windows additionally loses
  `resource`, leaving CPU percent, peak RSS and fault counts as `None` unless
  `psutil` is installed. Unmeasurable fields report `None` rather than `0`, so
  a missing signal stays distinguishable from a genuine zero.
- Added detailed Windows monitoring to `BACKLOG.md`, ordered by value per unit
  of effort. The largest win is inverting the collector precedence so `psutil`
  leads and rusage fills gaps, which would make Windows first-class without
  adding a dependency on Linux.
- Fixed the package being unimportable on Windows. `profile.py` imported the
  Unix-only `resource` module at module scope, so `import tachometer` raised
  `ModuleNotFoundError: No module named 'resource'` — despite the package
  advertising `Operating System :: OS Independent`. The import is now guarded
  the same way `psutil` already was, and the rusage-derived metrics report
  `None` where the platform cannot supply them rather than a fabricated zero.
- Added the shared `install-check` workflow, which installs the package on
  Linux, macOS and Windows and runs the console script. It is what found the
  import failure above.
- Initial `clockwork` scaffold for declarative cron and systemd rendering.
- Documented tachometer disk red lights as the trigger contract for the shared traction-control disk-pressure remediation agent.
