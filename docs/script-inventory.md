# Script inventory and repository boundary (P-37)

This directory is a **deploy target**, not a single system. On 7 Nov 2026 Hermes
cron had 13 script-backed jobs here, belonging to the LuxPower optimizer and
other home infrastructure; job states below are a dated snapshot, not live status.
Until P-37 that boundary was not documented, and the refactoring round
(R1–R7) could not see it because it asked "is this code good?", never "is this code part of this
system?".

`tests/test_repo_boundary.py` now enforces the answer. Every tracked `.py`/`.sh` must be reachable
by import from a cron entry point or classified in `tests/repo_boundary_allowlist.json` with a role
and an owner. Drift fails in both directions: a cron job pointing at a file this repo no longer has,
and a file nothing runs or owns.

## Cron-deployed (the reason this matters)

| script | job | schedule | domain |
|---|---|---|---|
| `bin/watch.py` | `6ae0822d5f69` LuxPower active-event alert | hourly *(paused)* | optimizer |
| `bin/ha_sync.py` | `142cc16de963` LuxPower HA Sync | every 2m | optimizer |
| `bin/trial_heartbeat.py` | `f225ccf978c6` trial heartbeat | hourly | optimizer |
| `bin/shadow_forecast.py` | `7ffcd69b9010` shadow forecast score | 09:00 daily | optimizer |
| `forecast_plane_probe_daily.sh` | `8d9a3e13be9b` per-plane scoring | 00:10 daily | optimizer |
| `forecast_daily_review.sh` | `8ba21e13338e` forecast evidence review | 09:20 daily | optimizer |
| `luxpower_sim_pass1.sh` | `3b8531604bb2` Pass 1 *(paused)* | 02:00 | optimizer |
| `luxpower_sim_pass2.sh` | `cad8602a8489` Pass 2 *(paused)* | 15:30 | optimizer |
| `luxpower_trial_log.sh` | `63a580a194b9` Trial log *(paused)* | 08:00 | optimizer |
| `bin/charts.py` | `b632e71e891c` Solar dashboard render + Nextcloud publish | 21:05 daily | optimizer |
| `bin/verify_daily_catchup.py` | `05bb3fc9f833` P-64 close-out check | one-shot | optimizer |
| `backup_watchdog.py` | `638b38e25a40` Backup watchdog | 04:00 daily | home-infra |
| `container_update_check.py` | `32bc5dfc4bce` Container Update Watchdog | 06:00 daily | home-infra |
| `container_log_watchdog.py` | `a57e764fb3fa` Container log watchdog | every 30m | home-infra |
| `bin/sync_nextcloud_log.py` | `7ae80a8095ae` Nextcloud log sync | every 2m | home-infra (shim) |

Times above are scheduler-local and switch between GMT and BST. The daily kanban
review (`a3abce4f95dd`, 08:30) is a prompt-only job, not a script-backed job; it reads GitHub
Project #4 `OptimusPrime` (issues in `GeraldPinkney/luxpower-optimizer`) through `gh`. The old CSV
board repository `/opt/data/scripts-board` is archived and read-only.

The 09:00 shadow forecast job also runs the read-only P-60 live Open-Meteo
comparison described in [forecast-live-shadow.md](forecast-live-shadow.md).

The four non-solar scheduled entries are **shims**: Hermes cron resolves a job's `script`
inside this directory and rejects a target or symlink outside it. The original filenames,
schedules and delivery targets stay unchanged; `runpy.run_path(..., run_name="__main__")`
forwards arguments, stdout, stderr and exit status, and a missing target fails loudly.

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
  `sync_nextcloud_log.py`, `verify_daily_catchup.py`, `forecast_plane_probe.py`,
  `forecast_daily_review.py`).
- **Libraries (`src/luxpower/`):** `optimizer.py` (planner), `common.py` (HA/history/tariff
  primitives), `db.py` (SQLite store), `trial_log.py` (trial harness), `ha.py` (HA env/publish),
  `ha_sync.py`, `watch.py`, `trial_heartbeat.py`, `shadow_forecast.py`, `forecast_live_shadow.py`,
  `forecast_plane_probe.py`, `forecast_daily_review.py`, `charts.py`, `verify_daily_catchup.py`.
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
