# Script inventory and repository boundary (P-37 / standalone container)

This repository owns **only the standalone LuxPower solar optimizer and monitoring
system**. In the legacy `/opt/data/scripts` deployment it shared a directory with
non-solar home-infrastructure shims; those shims were retired from this repository
in Phase 1 (`#5`) and stay on the host under `/opt/data/ops/` and
`/opt/data/nextcloud-tools/` (see [deployment architecture](deployment-architecture.md)).

`tests/test_repo_boundary.py` enforces the boundary on every PR: every tracked
`.py`/`.sh` must be classified in `tests/repo_boundary_allowlist.json` with a role
and owner, and every scheduled job in `config/schedule.json` must resolve inside
this repository. Drift fails in both directions.

## Scheduled contract (`config/schedule.json` & `config/crontab`)

The scheduler's source of truth is `config/schedule.json` (rendered to
`config/crontab` for `supercronic` via `bin/job_runner.py --render-crontab` and
enforced against `README.md`'s "Scheduled jobs" table by
`tests/test_readme_jobs.py`). Runtime job pausing lives in host-mounted
`jobs_override.json`.

| Domain | Scripts in this repository |
|---|---|
| Scheduled solar jobs (`config/schedule.json`, 14 jobs) | `bin/ha_sync.py`, `bin/solar_page.py`, `bin/watch.py`, `bin/trial_heartbeat.py`, `bin/forecast_plane_probe.py`, `bin/optimizer.py` (Pass 1 & Pass 2), `bin/trial_log.py`, `bin/shadow_forecast.py`, `bin/forecast_daily_review.py`, `bin/verify_daily_catchup.py`, `bin/charts.py`, `bin/post_analysis.py` (morning & evening) |
| Container runtime & operator CLIs (`bin/`) | `bin/entrypoint.py`, `bin/job_runner.py`, `bin/status_server.py`, `bin/trial_preflight.py` |
| Legacy cron shell wrappers (root `*.sh`) | `luxpower_sim_pass1.sh`, `luxpower_sim_pass2.sh`, `luxpower_trial_log.sh`, `forecast_plane_probe_daily.sh`, `forecast_daily_review.sh`, `kitchen_solar_publish.sh`, `verify_daily_catchup_daily.sh` |

The 09:00 `bin/shadow_forecast.py` job also runs the read-only P-60 live Open-Meteo
comparison described in [forecast-live-shadow.md](forecast-live-shadow.md).

## Extracted — `/opt/data/ops/` (its own local git repo, removed from this repo in `#5`)

- `backup_watchdog.py` — local and Nextcloud backup health checks.
- `container_log_watchdog.py` — CrowdSec stdout and NPM access-log freshness (P-53), unchanged.
- `container_update_check.py` — Docker registry update checks; no pulls or restarts.
- `github_device_auth_poll.py` — manual device-flow helper (also retains a compatibility shim).
- `tests/test_container_log_watchdog.py` and extraction/state-path/forwarding contract tests.

The first three and the manual helper leave only five-line forwarding scripts here.
Both `.container_*_state.json` baselines move to `/opt/data/ops/`, byte-for-byte at cutover;
archived copies remain outside this checkout for rollback. Backup input paths do not change.
Tests: `/opt/hermes/.venv/bin/python3 -m unittest discover -s /opt/data/ops/tests -v`.
The forwarding tests accept `OPS_SHIM_ROOT` to test a candidate solar worktree rather than
silently checking the deployed one. Missing external repos are a deployment error, not success.

`bin/sync_nextcloud_log.py` continues to run `/opt/data/nextcloud-tools/sync_nextcloud_log.py`;
its offset state and implementation stay in that repo.

## Extracted — `/opt/data/nextcloud-tools/` (its own git repo)

Moved out because none of it belongs to inverter control, and the CalDAV client carries a
credential path into an unrelated service:

- `nextcloud_calendar.py` — generic CalDAV client (nothing in this repo ever imported it)
- `nextcloud_log_review.py` — scheduled at 08:00 Mon/Thu by job `e43d5502807d`; the job prompt now
  points at the new home directly
- `nextcloud_log_audit.py` — scheduled 09:00 Mon/Thu by job `e1f9d043893c`, likewise
- `sync_nextcloud_log.py`, `sync_nextcloud_log_loop.py` — CrowdSec log feed
- `tests/test_nextcloud_log_audit.py`, `tests/test_sync_nextcloud_log.py` — tests live with their subjects.
- `nextcloud_restore_drill.sh` — manual database restore drill; copied unchanged, not executed
  during extraction. It requires the backup-host environment and explicit owner approval.

All are stdlib-only with no imports from this repo, which is why the move needed no code change.

## Libraries, entry points, and tools staying here

- **Entry points (`bin/` — 16 scripts):**
  - Container runtime & operator CLIs: `entrypoint.py`, `job_runner.py`,
    `status_server.py`, `trial_preflight.py`.
  - Scheduled solar jobs: `ha_sync.py`, `solar_page.py`, `watch.py`,
    `trial_heartbeat.py`, `forecast_plane_probe.py`, `optimizer.py`,
    `trial_log.py`, `shadow_forecast.py`, `forecast_daily_review.py`,
    `verify_daily_catchup.py` (`09:40 daily`), `charts.py`, `post_analysis.py`.
- **Libraries (`src/luxpower/`):**
  - Core planner & runtime: `planner.py` (pure deterministic planner math),
    `optimizer.py` (planner I/O orchestration), `common.py` (history/tariff/bill-delta
    primitives and re-exports), `config.py` (env-driven path/config resolution),
    `logging.py` (structured JSONL run log), `alerts.py` (alert stream + HA notify/webhook),
    `entrypoint.py`, `job_runner.py`, `status_server.py`.
  - Store & external clients: `db.py` / `store/*` (`connection.py`, `migrations.py`,
    `writers.py`, `queries.py`, `legacy_import.py`), `ha.py`,
    `clients/portal.py` (read-only LuxPower portal client),
    `clients/kiosk_ssh.py` (atomic kiosk SSH HTML publisher), `wmanage_readonly.py`.
  - Telemetry, forecasts, grading & reporting: `ha_sync.py`, `watch.py`,
    `fault_window.py`, `trial_heartbeat.py`, `trial_log.py`, `post_analysis.py`,
    `preflight.py`, `shadow_forecast.py`, `forecast_live_shadow.py`,
    `forecast_plane_probe.py`, `forecast_daily_review.py`, `solar_history.py`,
    `solar_page.py`, `charts.py`, `verify_daily_catchup.py`.
  - Offline Stage 2 drill & interlocks (read-only / never scheduled):
    `stage2_executor.py`, `stage2_interlocks.py`, `stage2_rollback.py`.
- **CLI tools (`tools/`):** owner-approved write-path probes (`probe_write_path.py`,
  `test_write_propagation.py`, `test_forced_discharge_write.py`). The one-off CSV/SQLite
  migration and repair tools were retired in TASK-60 (`docs/archive/retired-tools.md`).
  Non-solar CLI implementations are listed under Extracted above.
- **Tests (`tests/`):** offline `pytest` suites, including the golden planner fixture
  (`tests/fixtures/planner_golden.json`), SHA-256 integrity manifest
  (`tests/fixture_checksums.sha256`), repo boundary allowlist, and automated doc-sync
  contract suite (`tests/test_doc_sync.py`).

## Resolved: `whatsapp-bridge/`

A separate Node application (its own `package.json` and mjs tests), never tracked here.
The earlier exclusion left it on disk; P-37 now relocates it to `/opt/data/whatsapp-bridge/`
after checking for active Node processes and Docker bind mounts. No files are deleted and
no bridge is started. Its contents are hashed before and after the move. It is not a solar
runtime dependency. Historical board notes naming NPM refer to Nginx Proxy Manager, not npm.
