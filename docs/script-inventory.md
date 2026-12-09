# Script inventory and repository boundary (P-37)

This directory is a **deploy target**, not a single system. Hermes cron runs
17 jobs from 16 scripts here (19 Nov 2026), belonging to the LuxPower
optimizer and other home infrastructure. Until P-37 that boundary was not
documented, and the refactoring round (R1-R7) could not see it because it
asked "is this code good?", never "is this code part of this system?".

`tests/test_repo_boundary.py` now enforces the answer. Every tracked `.py`/`.sh` must be reachable
by import from a cron entry point or classified in `tests/repo_boundary_allowlist.json` with a role
and an owner. Drift fails in both directions: a cron job pointing at a file this repo no longer has,
and a file nothing runs or owns.

## Cron-deployed (the reason this matters)

The scheduler's contract is the README's "Scheduled jobs" table, which
`tests/test_readme_jobs.py` fails if it drifts from `/opt/data/cron/jobs.json`,
and the job store itself for ids, schedules and enabled state. This document
records the boundary instead: which scripts belong to which system.

| domain | scripts |
|---|---|
| optimizer (solar) | `luxpower_sim_pass1.sh`, `luxpower_sim_pass2.sh`, `luxpower_trial_log.sh`, `bin/watch.py`, `bin/ha_sync.py`, `bin/trial_heartbeat.py`, `bin/optimizer.py`, `bin/trial_log.py`, `bin/shadow_forecast.py`, `forecast_plane_probe_daily.sh`, `forecast_daily_review.sh`, `bin/charts.py`, `bin/post_analysis.py`, `kitchen_solar_publish.sh`, `bin/verify_daily_catchup.py` (manual gate, no job) |
| home-infra (shims) | `backup_watchdog.py`, `container_update_check.py`, `container_log_watchdog.py`, `bin/sync_nextcloud_log.py` |

The home-infrastructure entries are **shims**: Hermes cron resolves a job's
`script` inside this directory and rejects a target or symlink outside it. The
original filenames, schedules and delivery targets stay unchanged;
`runpy.run_path(..., run_name="__main__")` forwards arguments, stdout, stderr
and exit status, and a missing target fails loudly. The logic lives in
`/opt/data/ops/` and `/opt/data/nextcloud-tools/`, not here.

Prompt-only jobs - the daily kanban review and the Nextcloud log reviews - run
no script here and are out of scope. The 09:00 shadow forecast job also runs the
read-only P-60 live Open-Meteo comparison described in
[forecast-live-shadow.md](forecast-live-shadow.md).

## Extracted — `/opt/data/ops/` (its own local git repo)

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

- **Entry points (`bin/`):** thin cron shims (`watch.py`, `ha_sync.py`, `optimizer.py`,
  `trial_log.py`, `trial_heartbeat.py`, `shadow_forecast.py`, `charts.py`,
  `sync_nextcloud_log.py`, `forecast_plane_probe.py`,
  `forecast_daily_review.py`) and `verify_daily_catchup.py` (manual store gate;
  no cron job, the one-shot job was removed).
- **Libraries (`src/luxpower/`):** `planner.py` (pure deterministic planner math),
  `optimizer.py` (planner I/O orchestration), `common.py` (history/tariff
  primitives and re-exports), `logging.py` (structured JSONL run log), `clients/portal.py`
  (read-only LuxPower portal client), `clients/kiosk_ssh.py` (atomic kiosk SSH HTML publisher),
  `db.py` / `store/*` (modular SQLite store + CLI), `trial_log.py` (trial harness), `ha.py` (consolidated HA env/REST/history/MQTT),
  `ha_sync.py`, `watch.py`, `trial_heartbeat.py`, `shadow_forecast.py`, `forecast_live_shadow.py`,
  `forecast_plane_probe.py`, `forecast_daily_review.py`, `charts.py`,
  `verify_daily_catchup.py` (manual store gate).
- **CLI tools (`tools/`):** write-path probes (`probe_write_path.py`,
  `test_write_propagation.py`, `test_forced_discharge_write.py`). The one-off CSV/SQLite
  migration and repair tools were retired in TASK-60 (`docs/archive/retired-tools.md`).
  Non-solar CLI implementations are listed under Extracted above.
- **Tests (`tests/`):** pytest suites, including the golden planner fixture.

## Resolved: `whatsapp-bridge/`

A separate Node application (its own `package.json` and mjs tests), never tracked here.
The earlier exclusion left it on disk; P-37 now relocates it to `/opt/data/whatsapp-bridge/`
after checking for active Node processes and Docker bind mounts. No files are deleted and
no bridge is started. Its contents are hashed before and after the move. It is not a solar
runtime dependency. Historical board notes naming NPM refer to Nginx Proxy Manager, not npm.
