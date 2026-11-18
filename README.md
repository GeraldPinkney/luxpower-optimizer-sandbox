# LuxPower optimizer and Home Assistant monitoring

This repository plans battery charging and peak export for a LuxPower inverter,
compares plans with Home Assistant history, and monitors solar forecasts and trial
health. The two optimizer passes **produce plans and publish HA sensors; they do
not automatically write inverter settings**. A Stage 2 executor is not deployed.
Manual write-proof tools exist and can change settings: do not run them without
explicit owner approval, even during an outage. See [control-path evidence](docs/stage2-control-path.md).

## Operational status (snapshot: 7 Nov 2026)

The W000 battery communication fault remains open according to the latest daily
review. The morning and evening passes and trial log are paused; do not resume
or change inverter settings without the owner's approval and a verified return
to service. The known-outage window ended 31 Oct; its expiry does **not** mean
the battery recovered. The active-event watcher is also paused (owner-requested
one-week pause from 2 Nov); this is a monitoring gap, and the trial heartbeat does
not independently alert on that watcher's pause.
Check the current job store and telemetry rather than treating this dated snapshot
as live state. [Outage lifecycle and restart blockers](docs/outage-lifecycle.md)
distinguishes operator policy from checks implemented in code.

**Known trial blocker:** the deployed Stage 1 gate accepts only parser-v2 rows,
but the planner stamps parser v3. A qualifying v3 day is rejected and a v2 day
can still count. At the 7 Nov snapshot the five stored trial rows have v1 or
blank version stamps, so none qualifies; the v2 acceptance is a latent risk. The
gate is advisory, not a control interlock; do not use its
verdict to authorise Stage 2. Correct and test this mismatch separately before
resuming the trial or considering writes.

## How the planner and measurements work

- Pass 1 calculates off-peak charging needs; Pass 2 estimates peak export and a
  reserve. The model uses a 20% policy floor and a **25% commanded
  forced-discharge minimum**. These are software policy, not proof of a hardware
  limit; the last recorded inverter discharge cut-off was 10% (17 Oct).
- The planner uses a 10.0 kWh battery-model constant. That is an assumption, not
  a measured usable capacity; the installer checklist records a 9.6 kWh nominal
  bank. Do not treat either as proof of the current replacement bank's capacity.
- Forecast.Solar returns multiple dates and configurations. Parser v3 filters
  timestamps to the requested local day, sums the configured east/west (EW)
  entries, multiplies by the configured fit, then caps each hourly bucket at the
  configured AC ceiling. At this snapshot the live configuration is ×1.25 and
  3,600 W; the overlapping south baseline is excluded, not added. The fit is an
  evidence-based forecast configuration, not a battery-capacity measurement.
- `logs/forecast_plane_groups.json` is **gitignored runtime configuration**.
  If it is missing or unreadable, the planner warns on stderr and falls back to
  summing **all** Forecast.Solar entries, which can double-count the roof. Check
  that the live file exists and is correct before trusting the forecast. The
  configuration path is relative to the checkout: a fresh worktree without its
  own `logs/forecast_plane_groups.json` also falls back to all entries. Calibration
  uses current-parser rows only, excludes `NO_PASS1_ROW` and forecasts ≤0.5 kWh,
  takes at most the latest 14 ratios, defaults to 1.0 below three usable rows, and
  clamps the median to 0.6–1.8.
- Shadow scoring snapshots a solar forecast and later compares it with measured
  PV generation. It makes no inverter writes or optimizer pass and stores results
  separately (`logs/luxpower_shadow_capture.csv` and `logs/luxpower_shadow_score.csv`).
  Its `SHADOW` rows do not count as trial days; battery-dependent fields are blank.
  Per-plane probes also record separate evidence, not control actions.

## Engine policy and formulas

Moved here from PLANS.md on 12 Nov 2026 (TASK-59): the policy, the formulas and the
tariff numbers are properties of the engine, so they belong with the code rather than
in the project record.

### Priority hierarchy: spend before payout

The optimization engine prioritizes **Minimizing Grid Spend** above **Maximizing Export Payout**:

1. **Primary Constraint — Minimal Spend (Peak Import Avoidance & Self-Consumption):**
   - Reserve sufficient battery SoC ($E_{\text{reserve}}$) to cover 100% of projected household consumption ($L_h$) during peak and post-peak rate windows (16:00 to 02:00) plus a **20% safety reserve floor** ($E_{\text{min\_buffer}}$) agreed for the 17-23 Oct trial window (was 15%):
     $$E_{\text{reserve}} = \frac{\sum_{h=16}^{1} \max(0, L_h - S_h \cdot k_{\text{weather}})}{\eta_{\text{discharge}}} + E_{\text{min\_buffer}}$$
   - **Rule:** Never allow battery discharge for grid export if it reduces battery SoC below $E_{\text{reserve}}$, preventing costly peak rate grid imports.

2. **Secondary Constraint — Maximum Payout (Grid Export Arbitrage):**
   - Only export energy when genuine surplus exists ($E_{\text{battery}} > E_{\text{reserve}}$) AND export arbitrage is net profitable considering round-trip efficiency ($\eta_{\text{RTL}} = \eta_{\text{charge}} \times \eta_{\text{discharge}} \approx 86.5\%$):
     $$\text{Profitability Gate}: (T_{\text{export\_peak}} \cdot \eta_{\text{RTL}}) > T_{\text{import\_offpeak}}$$

3. **Hierarchy Principle:**
   - **Spend Minimization > Export Payout:** Avoiding peak import spend (saving ~35p–40p/kWh) yields higher net financial benefit than exporting battery energy for payout (25p/kWh) when accounting for round-trip efficiency losses.

### Backup before a run
- Copy `/opt/data/scripts/src/luxpower/optimizer.py` to `/opt/data/scripts/backups/optimizer.py.bak.$(date +%Y%m%dT%H%M%S)`.
- Ensure fallback restoration path is verified.

### SoC drift calibration
- Update `PASS_2_EVENING` in `src/luxpower/optimizer.py` to compare `virtual_soc_1530` with live `sensor.luxpower_battery_soc`.
- If drift $> 5\%$, re-calculate available discharge energy based on physical reality, logging the calibration event.

### Tariff schedule and arbitrage economics
- Attempt fetching state from `sensor.octopus_import_tariff` and `sensor.octopus_export_tariff` or `sensor.luxpower_import_rate` via HA REST API.
- **Octopus Flux Tariff Schedule (Verified from PDF `price-change-summary.pdf`):**
  - **Until 18 Oct 2026:** Off-Peak Import = `14.608 p/kWh`, Peak Export = `29.005 p/kWh`, Peak Import = `34.076 p/kWh`.
  - **From 19 Oct 2026:** Off-Peak Import = `16.088 p/kWh`, Peak Export = `30.164 p/kWh`, Peak Import = `37.203 p/kWh`.
- **Arbitrage Economics Post-Oct 19:**
  - Net Arbitrage Profit: $(30.164 \text{ p/kWh} \cdot 0.865) - 16.088 \text{ p/kWh} = 10.00 \text{ p/kWh}$.
  - Peak Avoidance Value: $37.203 \text{ p/kWh} - 16.088 \text{ p/kWh} = 21.115 \text{ p/kWh}$.
- Fall back gracefully to `IMPORT_TARIFF_OFFPEAK_P = 16.09` and `EXPORT_TARIFF_PEAK_P = 30.16` if HA sensors are unavailable.

### Load profile
- Update `get_historical_load_profile()` to compute hourly **median** values instead of simple mean over rolling 7 days.
- Filter out isolated transient spikes ($>3.5\text{ kW}$ lasting $<15\text{ mins}$) to keep baseload estimation stable.

### Test and rollback procedure

*As written in Oct 2026. Two corrections: the suites run under
`/opt/data/venvs/luxpower-tests/bin/python3` (the interpreter the tests are installed in),
and step 4 names `luxpower_post_analysis.py`, which is TASK-5 and is not built yet.*

#### Test sequence
0. **Full suites (always the venv interpreter - system python3 lacks `websockets`):**
   `tests/test_luxpower_optimizer.py`, `tests/test_luxpower_optimizer_forecast.py`,
   `tests/test_luxpower_optimizer_trial_log.py`, `tests/backtest_twin_accuracy.py`
1. **Syntax & Imports:** `/opt/hermes/.venv/bin/python3 -m py_compile /opt/data/scripts/bin/optimizer.py /opt/data/scripts/src/luxpower/optimizer.py`
2. **Dry Run Pass 1:** `/opt/hermes/.venv/bin/python3 /opt/data/scripts/bin/optimizer.py PASS_1_MORNING`
3. **Dry Run Pass 2:** `/opt/hermes/.venv/bin/python3 /opt/data/scripts/bin/optimizer.py PASS_2_EVENING`
4. **Analysis Script Probe:** `/opt/data/venvs/luxpower-tests/bin/python /opt/data/scripts/bin/post_analysis.py`
5. **JSON & CSV Integrity:** Verify output formatting and sensor state updates in Home Assistant.

#### Rollback
- If any test exits with non-zero exit code or fails validation, automatically restore `/opt/data/scripts/src/luxpower/optimizer.py` from backup.
- Clean up any temporary files created during testing.

## Scheduled jobs

Every cron job that runs a script in this repository, with the schedule it is
registered under. The table is a contract, not a snapshot: `tests/test_readme_jobs.py`
fails if a job in `/opt/data/cron/jobs.json` runs a script here and is missing from
this table, or if a script named here does not exist. Enabled/paused state is
deliberately absent — it changes without a commit, so read it from the job store.

| Schedule | Script | Job |
|---|---|---|
| every 2m | `bin/ha_sync.py` | LuxPower HA Sync Service |
| every 2m | `bin/sync_nextcloud_log.py` | Nextcloud Log Sync for CrowdSec |
| every 15m | `kitchen_solar_publish.sh` | Kitchen panel solar page publish |
| every 30m | `container_log_watchdog.py` | Container log watchdog (P-53) |
| every 60m | `bin/watch.py` | LuxPower active-event alert |
| every 60m | `bin/trial_heartbeat.py` | LuxPower trial heartbeat |
| 00:10 daily | `forecast_plane_probe_daily.sh` | Forecast.Solar per-plane scoring (P-43) |
| 02:00 daily | `luxpower_sim_pass1.sh` | LuxPower Optimizer Simulation - Pass 1 |
| 04:00 daily | `backup_watchdog.py` | Backup watchdog |
| 06:00 daily | `container_update_check.py` | Container Update Watchdog |
| 08:00 daily | `luxpower_trial_log.sh` | LuxPower Optimizer Trial Log (Stage 0) |
| 09:00 daily | `bin/shadow_forecast.py` | LuxPower shadow forecast score |
| 09:20 daily | `forecast_daily_review.sh` | Forecast performance daily review (P-41) |
| 15:30 daily | `luxpower_sim_pass2.sh` | LuxPower Optimizer Simulation - Pass 2 |
| 21:05 daily | `bin/charts.py` | Solar dashboard render + Nextcloud publish |
| 08:00 & 22:30 daily | `bin/post_analysis.py` | Post-pass expected vs. actual DB metrics, HA sensor & performance page |
| one-shot | `bin/verify_daily_catchup.py` | P-64 close-out check |

Prompt jobs (the daily kanban review, the Nextcloud log reviews and the resume
reminders) carry no script and are not listed here.

## Repository map

| Path | What lives there |
|---|---|
| `bin/` | thin cron entry points (`watch.py`, `ha_sync.py`, `optimizer.py`, `trial_log.py`, `trial_heartbeat.py`, `shadow_forecast.py`, `charts.py`, `solar_page.py`, `sync_nextcloud_log.py`, `verify_daily_catchup.py`, `forecast_plane_probe.py`, `forecast_daily_review.py`) |
| `src/luxpower/` | importable library package (`optimizer.py`, `common.py`, `db.py`, `trial_log.py`, `ha_sync.py`, `watch.py`, `trial_heartbeat.py`, `shadow_forecast.py`, `forecast_live_shadow.py`, `forecast_plane_probe.py`, `forecast_daily_review.py`, `charts.py`, `solar_page.py`, `verify_daily_catchup.py`, `ha.py`) |
| `*.sh` | cron shell wrappers calling `bin/optimizer.py`, `bin/trial_log.py`, `bin/forecast_plane_probe.py`, `bin/forecast_daily_review.py` |
| `*_watchdog.py`, `container_update_check.py`, `github_device_auth_poll.py` | five-line `/opt/data/ops/` compatibility shims at repo root; `bin/sync_nextcloud_log.py` delegates to `/opt/data/nextcloud-tools/` |
| `tools/` | human-run write-path probes (`probe_write_path.py`, `test_write_propagation.py`, `test_forced_discharge_write.py`) |
| `tests/` | pytest suites (`pythonpath = src` in `pytest.ini`), plus the golden planner fixture |
| `docs/` | design notes, reviews and the DB schema |
| `logs/` | runtime store and logs (gitignored) |
| `backups/` | timestamped backups and pre-deploy tarballs (gitignored) |

The board of record is **GitHub Project #4 `OptimusPrime`** (owner `GeraldPinkney`) with its
issues in `GeraldPinkney/luxpower-optimizer` — card IDs are the `[TASK-n]`/`[P-n]` prefix of the
issue title. Nothing board-related lives in this repo. The former CSV board repository,
`GeraldPinkney/scripts-board`, was archived on 17 Nov 2026 and is read-only: do not add cards to
it, quote it as current, or reintroduce CSV board tooling here (TASK-59, board migration).

### The run log (TASK-32)

`logs/luxpower.log` — one JSON object per line, `ts` (UTC, `Z`) + `level` + `script` +
`event` + details — is the durable record of what each run did. It exists because cron
scripts are silent on success: the scheduler's execution row showed that the 2-minute sync
was running on 11 Nov, but nothing recorded the SoC/voltage it was publishing, so a healthy
sync and a run that had gone quiet looked the same from outside. `luxpower.common.log_event()`
appends it; writes take an `flock` on `luxpower.log.lock` and rotate at 5 MB keeping three
generations (`lib/logging`'s `RotatingFileHandler` can drop a line from a concurrent writer,
and the sync runs every two minutes as its own process).

It is a **mirror, never a substitute**: a diagnostic that prints to stderr still prints, so
alert bodies are unchanged, and nothing that is silent on success starts printing. Set
`LUXPOWER_LOG` to override the file, `LUXPOWER_DATA_DIR` to move the default, and
`LUXPOWER_LOG_LEVEL` (`DEBUG`/`INFO`/`WARNING`/`ERROR`, default `INFO`) to change the
threshold. Example:

```sh
jq -c 'select(.event=="sync_run") | {ts, soc, vbat, ok}' logs/luxpower.log | tail -5
jq -r 'select(.level!="INFO") | "\(.ts) \(.level) \(.script) \(.event)"' logs/luxpower.log | tail
```

## Repository and operations

- `src/luxpower/optimizer.py` — planner, forecast parser and policy constants.
- `src/luxpower/common.py` — shared history, tariff and CSV-schema helpers.
- `src/luxpower/trial_log.py` — trial measurement and advisory Stage 1 gate.
- `src/luxpower/trial_heartbeat.py` — once-per-condition alerts and recovery notices.
- `src/luxpower/shadow_forecast.py`, `src/luxpower/forecast_plane_probe.py` — solar-only evidence.
- `src/luxpower/ha_sync.py`, `src/luxpower/watch.py` — HA telemetry and event alerts.
- `tools/` — diagnostics and manual probes; some probes can write.
- `tests/` — standalone test scripts and golden planner fixture.
- The board is **not here.** It is GitHub Project #4 `OptimusPrime` plus the issues in this
  repository. The CSV board repository, `GeraldPinkney/scripts-board`, was archived on
  17 Nov 2026 and is read-only; this repo keeps only the code the board talks about.
- [Script inventory](docs/script-inventory.md) — deployment boundary. Non-solar implementations
  and their tests live outside this repo: `/opt/data/ops/` (backup/container/GitHub tools) and
  `/opt/data/nextcloud-tools/` (Nextcloud tooling and the manual restore drill). The four five-line
  `*_watchdog.py` / `container_update_check.py` / `github_device_auth_poll.py` compatibility
  entry points, plus `sync_nextcloud_log.py`, only delegate there; no operational logic lives
  in those shims. Cron names and schedules are unchanged. The WhatsApp bridge is not this
  repo's: it is Hermes's own platform adapter, and Hermes resolves it to
  `/opt/data/scripts/whatsapp-bridge` (the `HERMES_HOME` mirror, because the install tree is
  read-only) — that directory is Hermes's, not a repo artefact, and deleting it only makes
  Hermes re-copy it. The stale duplicate at `/opt/data/whatsapp-bridge` was removed on
  12 Nov 2026; nothing read it.
- [Historical refactoring review](docs/refactoring-review.md) and
  [historical installer handoff](docs/installer-battery-fault-checklist.md).

Cron executes the **working tree** at `/opt/data/scripts`, not an abstract commit.
Keep it on `main`; make changes in a separate worktree, test, use a PR, then
fast-forward the clean deployment checkout. Runtime logs are gitignored. Secrets
must not be versioned. The portal login lives in `/opt/data/.luxpower.env` (mode 600,
`LUX_USER` and `LUX_PASS`), read through `luxpower.common.load_portal_env()`; no script
carries a literal (TASK-36). A missing key fails the job with one line naming the file
rather than logging in with an empty password. The old literals remain in git history
by owner decision - rotation, not deletion, is what would retire them.

Run the suite from the worktree under test. pytest lives in its own venv on the
same interpreter as cron (3.13.5) so the runtime packages are present without
adding test tooling to the Hermes venv:

```sh
/opt/data/venvs/luxpower-tests/bin/python -m pytest -q
```

Run it from a **worktree**, not the deployment checkout: the suites resolve their
state files relative to the repo root, so running them in `/opt/data/scripts` rewrites
live `.luxpower_*.json`. The shim skips in the deployment tree for that reason. The
deployment tree's own gate is the P-64 close-out check and cron itself.

Converted so far: `test_ha_sync_guard`, `test_portal_credentials`,
`test_ha_primitives` (TASK-39) and the watchdog + heartbeat family (TASK-40) -
`test_luxpower_watch`, `test_faulted_quarantine`, and `test_trial_heartbeat` split
three ways by concern: core alert lifecycle and `main()` persistence,
`test_trial_heartbeat_passes` for the operating-day `pass_missing` state machine, and
`test_trial_heartbeat_fault` for the derived known-fault window. These run as
ordinary pytest cases; the shared scenario harness is `tests/heartbeat_harness.py`,
because each case owns its tmp tree instead of inheriting the state the previous
case wrote.

Optimizer core (TASK-41): `test_luxpower_optimizer` (the twelve numbered blocks, with
cases 3 and 4 marked `live` because they exercise the real pipeline - `-m "not live"`
runs the rest offline), `test_luxpower_optimizer_trial_log`, `test_history_csv_schema`,
`test_stage1_gate_parser`, and `test_planner_golden`, whose seven scenarios are now
seven cases against an untouched fixture (`python3 tests/test_planner_golden.py
--update` still re-captures it, manually). Converting the optimizer suite also
stopped it writing real backups into `/opt/data/scripts/backups` - `BACKUP_DIR` is
sandboxed to `tmp_path` now, which is where the 250-odd accumulated files came from.

The store family (TASK-42): `test_db_mirror` and `test_phase2_forecast_store`
(the migration suite went with its tool in TASK-60). These used to seed
themselves from the live tree, so on a clean checkout they skipped and their case count
depended on production data. They now run against `tests/fixtures/store_sample` - a
frozen, reviewed slice of real artifacts plus four deliberately constructed rows (see
that directory's README for provenance and for which rows are load-bearing). One case
keeps a live view: `test_the_live_tree_still_imports_cleanly` is marked `liveseed`, reads
`LUXPOWER_LIVE` read-only, skips when there is no deployment tree, and is deselected by
`-m "not live and not liveseed"`.

The forecast family (TASK-43): `test_forecast_plane_probe` and
`test_forecast_daily_review` were already written as test functions and only needed
`tmp_path` and their runners removed. `test_shadow_forecast`,
`test_forecast_group_filter` and `test_luxpower_optimizer_forecast` were `check()`
runners and are now ordinary cases. `test_forecast_live_shadow` was one 483-line
unittest module covering three concerns, and is split accordingly:
`test_forecast_live_shadow_capture` (the operating window, the incumbent curve, the
Open-Meteo request, the measured actuals), `..._fit` (which days may train the candidate
and the curve it produces) and `..._score` (pairing both forecasts to one measured curve,
the comparison summary, the idempotent run). Two things in that family were not doing
what they claimed: `test_luxpower_optimizer_forecast` put `/opt/data/scripts` on
`sys.path`, so in a worktree it verified the deployment module rather than the checkout,
and the group-filter check labelled "the live group config resolves" re-read the runner's
own temp config, so it would have passed with the deployed config missing. The first now
imports from the checkout; the second is a `liveseed` case that reads the deployment file
by path and skips without one.

The board and platform family (TASK-44): `test_repo_boundary`, `test_atomic_write_json` and
`test_p64_catchup`. The board's own suites (`test_kanban`, `test_board_render`) left with the
board in TASK-59. Three things changed beyond the mechanics:

- **The board of record is no longer in this repo.** `board/` was a stale copy (62 cards
  against 78) and `test_board_render` was asserting that a stale copy was
  self-consistent. The board then left entirely in TASK-59: it is its own repository,
  `GeraldPinkney/scripts-board` (archived 17 Nov 2026 — the board is now GitHub Project #4
  `OptimusPrime`), and this repo no longer carries the renderer or its tests.
- **`test_p64_catchup` no longer writes to the live tree.** It used to append a byte to
  the live `logs/luxpower_optimizer_trial.csv`, bump its mtime and rewrite the live
  baseline, restoring in a `finally` — a crash there left the live trial CSV modified.
  The frozen-file cases now run on a tmp root with its own `logs/` and baseline, and the
  parity cases run on the `store_sample` fixture. The healthy-store verdict stays a
  `liveseed` monitor and is expected to be red while P-62 keeps the jobs paused.
- **`test_repo_boundary` has tests of its own.** It is still a gate script (`check()` and
  `main()` unchanged, the shim and manual runs still call it), but each error class is
  now pinned by a case on a synthetic repo. Writing them found that the `JOB_DRIFT`
  branch is unreachable: a file whose job runs it is reachable, so it never reaches the
  classification loop.

## The conversion scaffolding is gone (TASK-37 close-out)

`tests/test_legacy_shim.py`, the `LEGACY_SUITES` list, `collect_ignore`, the `CONVERTED`
registry and the autouse `isolated_state_paths` redirect have all been deleted.

What replaced the redirect is an **opt-in** fixture, `isolated_state`, and six files
declare that they need it with `pytestmark = pytest.mark.usefixtures("isolated_state")`:
`test_luxpower_watch`, `test_db_mirror`, `test_luxpower_optimizer_trial_log`,
`test_trial_heartbeat`, `test_forecast_daily_review` and `test_luxpower_optimizer`. The
dependency is now visible per file instead of global.

That distinction is the whole point of the close-out. Deleting the autouse fixture and
running in a worktree still passed - and running in the **deployment** tree failed 15
cases, because the production code resolves these paths at call time from the repo root:
a real `.luxpower_alert_mute.json`, a real store, real logs. The redirect had been hiding that ambient dependency, not
preventing a write. Two smaller leaks surfaced the same way:
`test_ha_sync_guard.test_stdout_contract` calls `run_cli()`, which takes no state path and
resolves `sync.STATE_FILE` at call time, so it wrote `.luxpower_sync_state.json` into the
repo root; it now monkeypatches that constant to `tmp_path`.

The proof is now both trees: `pytest -q` in a worktree and in the deployment tree both
give 392 passed / 1 failed (the real P-62 store verdict), and the deployment tree's state
files, logs, store row counts and backups directory are byte-identical across the run.

The golden planner fixture must remain byte-identical for documentation-only or
behaviour-preserving work. `tests/test_repo_boundary.py` checks that each tracked
Python/shell script is reachable from cron or classified; untracked files are not
covered.
