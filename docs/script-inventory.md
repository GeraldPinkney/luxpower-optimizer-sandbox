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
| `luxpower_watch.py` | `6ae0822d5f69` LuxPower active-event alert | hourly *(paused)* | optimizer |
| `luxpower_ha_sync.py` | `142cc16de963` LuxPower HA Sync | every 2m | optimizer |
| `luxpower_trial_heartbeat.py` | `f225ccf978c6` trial heartbeat | hourly | optimizer |
| `luxpower_shadow_forecast.py` | `7ffcd69b9010` shadow forecast score | 09:00 daily | optimizer |
| `forecast_plane_probe_daily.sh` | `8d9a3e13be9b` per-plane scoring | 00:10 daily | optimizer |
| `forecast_daily_review.sh` | `8ba21e13338e` forecast evidence review | 09:20 daily | optimizer |
| `luxpower_sim_pass1.sh` | `3b8531604bb2` Pass 1 *(paused)* | 02:00 | optimizer |
| `luxpower_sim_pass2.sh` | `cad8602a8489` Pass 2 *(paused)* | 15:30 | optimizer |
| `luxpower_trial_log.sh` | `63a580a194b9` Trial log *(paused)* | 08:00 | optimizer |
| `backup_watchdog.py` | `638b38e25a40` Backup watchdog | 04:00 daily | home-infra |
| `container_update_check.py` | `32bc5dfc4bce` Container Update Watchdog | 06:00 daily | home-infra |
| `container_log_watchdog.py` | `a57e764fb3fa` Container log watchdog | every 30m | home-infra |
| `sync_nextcloud_log.py` | `7ae80a8095ae` Nextcloud log sync | every 2m | home-infra (shim) |

Times above are scheduler-local and switch between GMT and BST. The daily kanban
review (`a3abce4f95dd`, 08:30) is a prompt-only job, not a script-backed job; its
board worktree is `/opt/data/scripts-board`. See `board/README.md`.

The 09:00 shadow forecast job also runs the read-only P-60 live Open-Meteo
comparison described in [forecast-live-shadow.md](forecast-live-shadow.md).

`sync_nextcloud_log.py` is a **shim**: Hermes cron resolves a job's `script` relative to this
directory, so it cannot point at the extracted repo directly. The shim runs
`/opt/data/nextcloud-tools/sync_nextcloud_log.py` and nothing else.

## Extracted — `/opt/data/nextcloud-tools/` (its own git repo)

Moved out because none of it belongs to inverter control, and the CalDAV client carries a
credential path into an unrelated service:

- `nextcloud_calendar.py` — generic CalDAV client (nothing in this repo ever imported it)
- `nextcloud_log_review.py` — scheduled at 08:00 Mon/Thu by job `e43d5502807d`; the job prompt now
  points at the new home directly
- `nextcloud_log_audit.py` — scheduled 09:00 Mon/Thu by job `e1f9d043893c`, likewise
- `sync_nextcloud_log.py`, `sync_nextcloud_log_loop.py` — CrowdSec log feed
- `tests/test_nextcloud_log_audit.py`

All are stdlib-only with no imports from this repo, which is why the move needed no code change.

## Libraries and tools staying here

- **Libraries:** `luxpower_optimizer.py` (planner), `luxpower_common.py` (HA/history/tariff
  primitives), `luxpower_optimizer_trial_log.py` (trial harness), `ha.py` (HA env/publish).
- **CLI tools:** `generate_solar_charts.py` (dashboard), `tools/*` (write-path probes, CSV repairs,
  the P-43 plane probe), `github_device_auth_poll.py` (dev helper).
- **Ops:** `nextcloud_restore_drill.sh` (manual drill, not scheduled).
- **Tests:** `tests/*`, including the golden planner fixture.

## Resolved: `whatsapp-bridge/`

A separate Node application (its own `package.json` and mjs tests), untracked, with **no running
process, no systemd unit, and no reference outside the review documents**. It was never deployed
from here. Decision: **gitignored**, kept on disk, owned by nobody in this repo. If it is revived it
gets its own repository, like the Nextcloud tooling.
