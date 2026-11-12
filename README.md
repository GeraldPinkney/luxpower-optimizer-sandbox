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

## Scheduled jobs

Every cron job that runs a script in this repository, with the schedule it is
registered under. The table is a contract, not a snapshot: `tests/test_readme_jobs.py`
fails if a job in `/opt/data/cron/jobs.json` runs a script here and is missing from
this table, or if a script named here does not exist. Enabled/paused state is
deliberately absent — it changes without a commit, so read it from the job store.

| Schedule | Script | Job |
|---|---|---|
| every 2m | `luxpower_ha_sync.py` | LuxPower HA Sync Service |
| every 2m | `sync_nextcloud_log.py` | Nextcloud Log Sync for CrowdSec |
| every 30m | `container_log_watchdog.py` | Container log watchdog (P-53) |
| every 60m | `luxpower_watch.py` | LuxPower active-event alert |
| every 60m | `luxpower_trial_heartbeat.py` | LuxPower trial heartbeat |
| 00:10 daily | `forecast_plane_probe_daily.sh` | Forecast.Solar per-plane scoring (P-43) |
| 02:00 daily | `luxpower_sim_pass1.sh` | LuxPower Optimizer Simulation - Pass 1 |
| 04:00 daily | `backup_watchdog.py` | Backup watchdog |
| 06:00 daily | `container_update_check.py` | Container Update Watchdog |
| 08:00 daily | `luxpower_trial_log.sh` | LuxPower Optimizer Trial Log (Stage 0) |
| 09:00 daily | `luxpower_shadow_forecast.py` | LuxPower shadow forecast score |
| 09:20 daily | `forecast_daily_review.sh` | Forecast performance daily review (P-41) |
| 15:30 daily | `luxpower_sim_pass2.sh` | LuxPower Optimizer Simulation - Pass 2 |
| one-shot | `tools/verify_daily_catchup.py` | P-64 close-out check |

Prompt jobs (the daily kanban review, the Nextcloud log reviews and the resume
reminders) carry no script and are not listed here.

## Repository map

| Path | What lives there |
|---|---|
| `luxpower_optimizer.py` | the planner: simulation, plan, CSV/HA publish |
| `luxpower_common.py` | shared HA/portal primitives, env loading, thresholds |
| `luxpower_db.py` | the SQLite store: schema, import, readers, parity |
| `luxpower_optimizer_trial_log.py` | Stage 1 trial measurement and gate |
| `luxpower_ha_sync.py` | 2-minute portal → HA telemetry sync |
| `luxpower_watch.py` | active-event alerting |
| `luxpower_trial_heartbeat.py` | trial health heartbeat |
| `luxpower_shadow_forecast.py`, `forecast_live_shadow.py` | forecast shadow capture and scoring |
| `generate_solar_charts.py` | dashboard render and Nextcloud publish |
| `ha.py` | small HA helper used by the chart tool |
| `*_watchdog.py`, `container_update_check.py`, `github_device_auth_poll.py`, `sync_nextcloud_log.py` | five-line cron shims; the implementations live in `/opt/data/ops/` |
| `tools/` | human-run gates and probes (board renderer, parity, catch-up check) |
| `tests/` | pytest suites, one per module, plus the golden planner fixture |
| `docs/` | design notes, reviews and the DB schema |
| `board/` | retired in-repo board copy; the board of record is `/opt/data/scripts-board` |
| `logs/` | runtime store and logs (gitignored) |
| `backups/` | timestamped backups and pre-deploy tarballs (gitignored) |

## Repository and operations

- `luxpower_optimizer.py` — planner, forecast parser and policy constants.
- `luxpower_common.py` — shared history, tariff and CSV-schema helpers.
- `luxpower_optimizer_trial_log.py` — trial measurement and advisory Stage 1 gate.
- `luxpower_trial_heartbeat.py` — once-per-condition alerts and recovery notices.
- `luxpower_shadow_forecast.py`, `tools/forecast_plane_probe.py` — solar-only evidence.
- `luxpower_ha_sync.py`, `luxpower_watch.py` — HA telemetry and event alerts.
- `tools/` — board tools, diagnostics and manual probes; some probes can write.
- `tests/` — standalone test scripts and golden planner fixture.
- `board/` — **not here any more.** The board of record is its own checkout,
  `/opt/data/scripts-board` (override with `LUXPOWER_BOARD`); `tools/kanban.py` and
  `tools/render_board_csv.py` resolve it from there. The copy that used to live in this
  repo went stale (62 cards against 78) and the board tests were asserting that a stale
  copy was self-consistent.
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
`LUX_USER` and `LUX_PASS`), read through `luxpower_common.load_portal_env()`; no script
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

The store family (TASK-42): `test_db_mirror`, `test_migrate_csv_to_sqlite`
and `test_phase2_forecast_store`. These used to seed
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

The board and platform family (TASK-44): `test_kanban`, `test_board_render`,
`test_repo_boundary`, `test_atomic_write_json` and `test_p64_catchup`. Three things
changed beyond the mechanics:

- **The board of record is no longer in this repo.** `board/` was a stale copy (62 cards
  against 78) and `test_board_render` was asserting that a stale copy was
  self-consistent. `tools/kanban.py` and `tools/render_board_csv.py` now resolve
  `/opt/data/scripts-board` (override with `LUXPOWER_BOARD`), and the board cases are
  `liveseed` and skip when there is no board checkout.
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
