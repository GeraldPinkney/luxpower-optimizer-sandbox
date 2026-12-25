# Onboarding Guide

Welcome to `luxpower-optimizer`. This guide gets a new contributor oriented in ~10 minutes with zero access to live inverter credentials or `/opt/data`.

## 1. Sandbox vs. Legacy Production

This project operates across two GitHub repositories and two runtime layouts:

| Environment | Repository / Path | Role | Who mutates it |
|---|---|---|---|
| **Interactive Sandbox** (start here) | `GeraldPinkney/luxpower-optimizer-sandbox` (`origin`) | Development, TDD, Draft PRs, CI verification (`uv`) | Contributors & coding agents on `issue-<N>-<slug>` branches |
| **Upstream / Legacy Production** | `GeraldPinkney/luxpower-optimizer` (`upstream`) / `/opt/data/scripts` | Live cron deployment (read-only trial mode) | Owner-approved promotion only; **never push directly from sandbox** |
| **Standalone Docker Runtime** | `deploy/docker-compose.yml` + `bin/entrypoint.py` | Containerized `supercronic` + read-only `status_server` | Redirects all paths via `LUXPOWER_DATA_DIR`, `LUXPOWER_CONFIG_DIR`, `LUXPOWER_SECRETS_DIR` |

> **Hard Safety Boundary:** Scheduled optimizer passes are **strictly read-only** against the inverter. Only the owner may run manual write-path probes under `tools/` (and Stage 2 hardware writes remain gated and un-deployed). Never edit `.env*` secret files or files under `tests/fixtures/` without explicit approval.

## 2. "Start Here" Reading Path

1. **[`README.md`](../README.md)** — safety posture, scheduled jobs table (enforced by `tests/test_readme_jobs.py`), and repo layout.
2. **[`AGENTS.md`](../AGENTS.md)** — ground rules, sandbox vs. deployment-host commands, approval gates, and Definition of Done.
3. **[`docs/planner-and-policy.md`](planner-and-policy.md)** — physics, Octopus Flux tariffs, safety floors (`20%` reserve buffer, `25%` forced-discharge minimum), forecast parsing (`FORECAST_PARSER_VERSION = 3`), and grading (`GRADING_VERSION = 3`).
4. **[`src/luxpower/planner.py`](../src/luxpower/planner.py)** & **[`src/luxpower/optimizer.py`](../src/luxpower/optimizer.py)** — pure zero-I/O planning engine vs. I/O orchestration.
5. **[`docs/adr/README.md`](adr/README.md)** — Architecture Decision Records (`0001` Docker design, `0002` fail-closed EW forecast fallback, `0003` JSONL run log, `0004` external credentials, `0005` Option A bill-delta & grading cohorts).

## 3. End-to-End Data Flow

```mermaid
flowchart LR
    Portal["LuxPower Cloud Portal"] -->|"2m poll (read-only)"| Sync["bin/ha_sync.py"]
    Sync -->|"POST /api/states/"| HA["Home Assistant"]
    Sync -->|"soc_history + sync_state"| DB[("SQLite WAL\nlogs/luxpower.db (v8)")]
    HA -->|"history + Forecast.Solar"| Opt["bin/optimizer.py\nPASS_1 (02:00) / PASS_2 (15:30)"]
    DB --> Opt
    Opt -->|"pure math"| Planner["luxpower.planner"]
    Planner --> Opt
    Opt -->|"plan JSON + HA sensors + history"| DB
    HA -->|"measured actuals"| Trial["bin/trial_log.py (08:00)\nbin/post_analysis.py (08:00, 22:30)"]
    DB --> Trial
    Trial --> DB
    DB --> Forecasts["bin/forecast_plane_probe.py (00:10)\nbin/shadow_forecast.py (09:00)\nbin/forecast_daily_review.py (09:20)"]
    DB --> Health["bin/watch.py (hourly)\nbin/trial_heartbeat.py (hourly)\nbin/verify_daily_catchup.py (09:40)"]
    DB --> Views["bin/solar_page.py (15m -> kiosk SSH)\nbin/charts.py (21:05 -> Nextcloud WebDAV)\nbin/status_server.py (read-only HTTP)"]
```

- **Store of record:** `logs/luxpower.db` (SQLite WAL, `SCHEMA_VERSION = 8`, `MIN_SCHEMA_VERSION = 2`). Legacy CSVs are a frozen archive; `v_trial_csv` (26 columns) and `v_optimizer_history_csv` (21 columns) are frozen compatibility views.
- **Operating day:** `Europe/London` (`ZoneInfo("Europe/London")`) with a `02:00` boundary; timestamps are stored in UTC.
- **Structured logs:** `logs/luxpower.log` (JSONL mirror via `luxpower.common.log_event()`, rotated at 5 MB × 3).

## 4. Credential-Free Offline Dry-Run

You do **not** need `.homeassistant.env`, `.luxpower.env`, or network access to run tests, explore planner physics, or exercise Stage 2 dry-runs:

### Set up & verify the repo

```sh
uv sync
uv run python tests/test_fixture_integrity.py
uv run python tests/test_repo_boundary.py
uv run ruff check src tests bin .agents/hooks
uv run mypy src/luxpower && uv run mypy --platform win32 src/luxpower
uv run pytest -m "not live and not liveseed"
```

### Run the golden planner & Stage 2 rollback drills

```sh
uv run pytest -q tests/test_planner_golden.py       # 7+ canonical planner scenarios (zero I/O)
uv run pytest -q tests/test_stage2_rollback.py      # mock inverter rollback & interlock drills
```

### Call `planner.plan_pass1()` directly in Python

```sh
uv run python - <<'PY'
from luxpower import common as lpc, optimizer as lpo, planner

solar = {h: 0.0 for h in range(24)}
solar.update({9: 1.1, 10: 1.8, 11: 2.4, 12: 2.6, 13: 2.3, 14: 1.7, 15: 0.9})
load = {h: 0.35 for h in range(24)}
load.update({17: 1.2, 18: 1.6, 19: 1.4, 20: 1.0})

ctx = {
    "physical_soc": 42.0,
    "solar_forecast": solar,
    "load_profile": load,
    "solar_factor": 1.0,
    "min_buffer_kwh": planner.BATTERY_CAPACITY_KWH * planner.MIN_BUFFER_PERCENT / 100.0,
    "dry_run": True,
    "mode": "PASS_1_MORNING",
    "timestamp": "2026-11-17T02:00:35+00:00",
    "operating_day": "2026-11-17",
    "virtual_state": {"virtual_soc_end_of_day": 61.5},
    "calibration_meta": {"source": "insufficient_days", "days": 0},
    "solar_detail": {"entries": [], "stale_entries": [], "day": "2026-11-17"},
    "load_detail": {"source": "synthetic"},
    "tariffs": dict(lpo.DEFAULT_TARIFFS),
}

outcome = planner.plan_pass1(
    ctx,
    forecast_parser_version=lpc.FORECAST_PARSER_VERSION,
    allowlist=lpo.WRITE_ALLOWLIST,
)
print(outcome.plan["action"], outcome.plan["target_soc_pct"], outcome.plan["expected_bill_delta_gbp"])
PY
```

## 5. CLI Entry-Point Reference

Only `bin/*.py` scripts bootstrap `src/` onto `sys.path`. All 16 entry points are listed below alongside the database CLI:

| Command | Arguments / Flags | Role |
|---|---|---|
| `bin/ha_sync.py` | *(none)* | Poll LuxPower portal every 2m, validate payload, update HA & SQLite `soc_history` |
| `bin/solar_page.py` | `[--dry-run]` / module args | Render 1280×800 kitchen-display solar HTML and publish via SSH |
| `bin/watch.py` | *(none)* | Hourly active-event watchdog (`W000` / open portal events) |
| `bin/trial_heartbeat.py` | `[args]` | Hourly trial health & schedule freshness heartbeat |
| `bin/forecast_plane_probe.py` | `{capture,score,run,report} [--day YYYY-MM-DD]` | Per-plane Forecast.Solar scoring (P-43) |
| `bin/optimizer.py` | `[PASS_1_MORNING \| PASS_2_EVENING] [--execute]` | Optimizer pass; defaults to `PASS_1_MORNING` dry-run (`--execute` is owner-only / never scheduled) |
| `bin/trial_log.py` | `[YYYY-MM-DD] [--force]` | Stage 0 daily trial logger & Option A bill-delta grading |
| `bin/post_analysis.py` | `[YYYY-MM-DD]` | Morning/evening expected-vs-actual DB analysis & HA sensor publish |
| `bin/shadow_forecast.py` | `[args]` | Daily shadow forecast capture and scoring |
| `bin/forecast_daily_review.py` | `[args]` | Daily v3 vs. Open-Meteo historical forecast review (P-41) |
| `bin/verify_daily_catchup.py` | `[--json]` | P-64 daily job, freshness, and store parity gate |
| `bin/charts.py` | *(none)* | Render dark-theme dashboard HTML and upload via Nextcloud WebDAV |
| `bin/trial_preflight.py` | *(none)* | Read-only trial restart preflight check |
| `bin/job_runner.py` | `[job_id] [--schedule P] [--override P] [--db P] [--locks-dir P] [--render-crontab] [--check-crontab [P]] [--list] [--prune]` | Standalone job runner, lock wrapper, and `supercronic` crontab generator/checker |
| `bin/status_server.py` | `[--host H] [--port P] [--db P] [--log P] [--alerts P] [--schedule P] [--override P] [--verbose]` | Strictly read-only HTTP monitoring API (`/health`, `/trial`, `/logs`, `/jobs`, `/alerts`) |
| `bin/entrypoint.py` | `{serve,backup,migrate,preflight,catchup,run}` | Container supervisor & operational subcommands (see [`deploy/README.md`](../deploy/README.md)) |
| `python -m luxpower.db` | `{migrate,version} [--db PATH] [--create]` | Explicit schema migration & version inspection (only production path to `ensure_schema()`) |

## 6. Environment Variable Reference

Path resolution precedence (`src/luxpower/config.py`): explicit function arg → specific env var → monkeypatched module constant → base directory env var → legacy default.

### Base directories & store/log files (`src/luxpower/config.py`)

| Variable | Default | Purpose |
|---|---|---|
| `LUXPOWER_DATA_DIR` | `/opt/data/scripts/logs` | Base directory for SQLite store, logs, plans, dashboard, locks, alerts, status |
| `LUXPOWER_CONFIG_DIR` | *(none)* | Base directory for `forecast_plane_groups.json` and `jobs_override.json` |
| `LUXPOWER_SECRETS_DIR` | *(none)* | Base directory for `.homeassistant.env`, `.luxpower.env`, `.nextcloud_dav.env`, `.kitchen_display.env`, `id_ed25519`, `known_hosts` |
| `LUXPOWER_DB` | `<repo>/logs/luxpower.db` | Explicit SQLite store path |
| `LUXPOWER_LOG` | `<DATA_DIR>/luxpower.log` | Explicit structured JSONL run log path |
| `LUXPOWER_LOG_LEVEL` | `INFO` | Minimum log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `LUXPOWER_PLAN_FILE` | `<DATA_DIR>/luxpower_optimizer_plan.json` | Latest optimizer plan JSON artifact |
| `LUXPOWER_VIRTUAL_STATE_FILE` | `/opt/data/scripts/.virtual_battery_state.json` | Legacy virtual battery state JSON path |
| `LUXPOWER_BACKUP_DIR` | `/opt/data/scripts/backups` | Timestamped SQLite backup directory |
| `LUXPOWER_DASHBOARD_HTML` | `<DATA_DIR>/luxpower_dashboard.html` | Rendered dashboard HTML output |
| `LUXPOWER_SOLAR_PAGE` | `<DATA_DIR>/solar_kiosk.html` | Rendered kitchen-display solar HTML output |
| `LUXPOWER_SOLAR_PUBLISH_STATE` | `<DATA_DIR>/solar_publish_state.json` | Kitchen-display publish alert-state JSON |
| `FORECAST_GROUPS_FILE` | `<CONFIG_DIR or DATA_DIR>/forecast_plane_groups.json` | Per-plane Forecast.Solar groups config |
| `LUXPOWER_SCHEDULE_FILE` | `<repo>/config/schedule.json` | Tracked job schedule manifest (`LUXPOWER_CRON_JOBS` accepted as legacy fallback in `preflight`/`trial_heartbeat`) |
| `LUXPOWER_JOBS_OVERRIDE_FILE` | `<CONFIG_DIR or DATA_DIR>/jobs_override.json` | Runtime job pause override (`{"disabled": [...], "reason": "..."}`) |
| `LUXPOWER_LOCKS_DIR` | `<DATA_DIR>/locks` | Non-blocking per-job lock directory |
| `LUXPOWER_ALERTS_FILE` | `<DATA_DIR>/alerts.jsonl` | Append-only JSONL alert feed |
| `LUXPOWER_STATUS_FILE` | `<DATA_DIR>/status.json` | Atomic operational snapshot JSON |
| `LUXPOWER_ALERT_STATE_FILE` | `<DATA_DIR>/alert_state.json` | Per-job alert dedupe state JSON |
| `LUXPOWER_ALERT_COOLDOWN_S` | `21600` (6h) | Push-alert deduplication cooldown in seconds |
| `LUXPOWER_HA_NOTIFY_SERVICE` | *(none)* | Optional Home Assistant notify target |
| `LUXPOWER_ALERT_WEBHOOK_URL` | *(none)* | Optional out-of-band webhook alert URL |
| `LUXPOWER_STATUS_HOST` | `127.0.0.1` | Bind host for `bin/status_server.py` |
| `LUXPOWER_STATUS_PORT` | `8080` | Bind port (1–65535) for `bin/status_server.py` |
| `LUXPOWER_GIT_SHA` | *(none)* | Build-time git SHA stamp recorded in DB/logs |

### Credentials & SSH (`src/luxpower/config.py`, `clients/kiosk_ssh.py`, `post_analysis.py`)

| Variable | Default | Purpose |
|---|---|---|
| `HA_ENV_FILE` | `/opt/data/.homeassistant.env` | Home Assistant URL & bearer token env file |
| `LUXPOWER_ENV_FILE` | `/opt/data/.luxpower.env` | LuxPower portal account/password env file |
| `DAV_ENV_FILE` | `/opt/data/.nextcloud_dav.env` | Nextcloud WebDAV credentials env file |
| `KIOSK_ENV_FILE` | `/opt/data/.kitchen_display.env` | Kitchen-display SSH target env file |
| `KIOSK_SSH_KEY` | `/opt/data/home/.ssh/id_ed25519` | Kitchen-display SSH private key path |
| `KIOSK_KNOWN_HOSTS` | `<SECRETS_DIR>/known_hosts` (if present) | Optional pinned SSH `known_hosts` (`""` disables pinning) |
| `KIOSK_PERF_REMOTE_PATH` | *(none)* | Remote path for post-analysis performance page |

### Domain, tariff, runtime & container overrides

| Variable | Default | Purpose |
|---|---|---|
| `IMPORT_TARIFF_OFFPEAK_P` | `planner.resolve_tariffs()` default | Octopus Flux off-peak import rate (p/kWh) |
| `IMPORT_TARIFF_DAY_P` | `planner.resolve_tariffs()` default | Octopus Flux day import rate (p/kWh) |
| `IMPORT_TARIFF_PEAK_P` | `planner.resolve_tariffs()` default | Octopus Flux peak import rate (p/kWh) |
| `EXPORT_TARIFF_OFFPEAK_P` | `planner.resolve_tariffs()` default | Octopus Flux off-peak export rate (p/kWh) |
| `EXPORT_TARIFF_DAY_P` | `planner.resolve_tariffs()` default | Octopus Flux day export rate (p/kWh) |
| `EXPORT_TARIFF_PEAK_P` | `planner.resolve_tariffs()` default | Octopus Flux peak export rate (p/kWh) |
| `LUX_SERIAL` | `2232005016` | Inverter serial number polled by `ha_sync` |
| `LUX_BASE_URL` | `https://server.luxpowertek.com` | Override WManage base URL (`wmanage_readonly.py`) |
| `LUXPOWER_BANK_EPOCH` | `unassigned` | Battery bank cohort tag stamped on `trial_log` / alerts |
| `HOME_LAT`, `HOME_LON` | `51.4357051`, `-0.9527968` | Site coordinates for Open-Meteo historical/shadow forecasts |
| `LUXPOWER_SYNC_STATE` | `<repo>/.luxpower_sync_state.json` | Legacy runtime state file for `ha_sync` |
| `LUXPOWER_SYNC_ALERT_AFTER` | `3` | Consecutive rejections before `ha_sync` emits an alert |
| `LUXPOWER_SYNC_ATTEMPTS` | `3` | Max retry attempts per `ha_sync` tick |
| `LUXPOWER_SYNC_RETRY_DEADLINE` | `75` | Retry backoff wall-clock deadline (s) |
| `LUXPOWER_SYNC_DEADLINE_S` | *(none)* | Optional hard `ha_sync` tick deadline (s) |
| `LUXPOWER_ALERT_MUTE` | `<repo>/.luxpower_alert_mute.json` | Watchdog alert mute state file |
| `LUXPOWER_SOLAR_PUBLISH_ALERT_AFTER` | module default | Consecutive publish failures before alerting |
| `LUXPOWER_ONESHOT_TIMEOUT_S` | `300.0` | Timeout (s) for `entrypoint.py` one-shot subcommands |
| `LUXPOWER_SHUTDOWN_TIMEOUT_S` | `45.0` | Graceful child shutdown timeout (s) in `entrypoint.py` |
| `LUXPOWER_REQUIRE_ALERT_DELIVERY` | *(false)* | Fail loud in `entrypoint.py` if no alert channel is configured |
| `LUXPOWER_SUPERCRONIC_BIN` | `supercronic` | Path to `supercronic` binary |
| `LUXPOWER_CRONTAB_FILE` | `<repo>/config/crontab` | Path to generated crontab checked by `entrypoint.py` |
| `TZ` | *(host)* | Container timezone (`Europe/London` expected) |
| `P64_ROOT`, `P64_DB`, `P64_STATUS_LOG` | repo / config defaults | Test/override hooks for `verify_daily_catchup.py` |
| `LUXPOWER_ALLOW_FIXTURE_EDIT` | *(unset)* | Explicit safety override required for fixture edits in `.agents/hooks/guard_pretool.py` |

## 7. Domain & Board-ID Glossary

| Term / ID | Meaning |
|---|---|
| `PASS_1_MORNING` | Daily `02:00` `Europe/London` planning pass (off-peak charge target + simulated 15:30 SoC). |
| `PASS_2_EVENING` | Daily `15:30` `Europe/London` planning pass (recalibrates on drift `> 5%` and computes peak export). |
| **Virtual twin** | Simulated battery SoC trajectory stored alongside physical SoC to track drift without writing hardware. |
| **Option A bill-delta** | Cash grading model (`GRADING_VERSION = 3`, `ADR-0005`): compares actual vs. baseline electricity bill (`expected_bill_delta_gbp`, `actual_bill_gbp`, `baseline_bill_gbp`, `bill_delta_gbp`). |
| **Octopus Flux** | 6-band UK import/export tariff (off-peak `02:00–05:00`, day, peak `16:00–19:00`). |
| `W000` | LuxPower portal active event/fault code; blocks Stage 2 interlocks when unrecovered. |
| `bank_epoch` | Cohort tag separating telemetry before and after battery bank hardware replacement (`unassigned` by default). |
| **Stage 0 / 1 / 2** | **Stage 0**: read-only shadow logging (`trial_log`). **Stage 1**: advisory readiness gate (`stage1_gate()`). **Stage 2**: interlock/executor/rollback write control plane (not deployed; read-only until bank replacement). |
| `MEASURED` / `FAULTED` / `SHADOW` | `trial_log.data_quality` labels: complete observed day, portal/data faulted day, or shadow/non-qualifying day. |
| `P-41` / `P-43` | Forecast performance review (`forecast_daily_review.py`) and per-plane Forecast.Solar scoring (`forecast_plane_probe.py`). |
| `P-42` / `P-62` | Owner-only gates guarding any future Stage 2 live inverter write activation. |
| `P-55` / `P-58` | `ha_sync.py` transient retry ladder (`3` attempts, `75 s` deadline) and empty/all-zero read rejection. |
| `P-64` | Daily catch-up & store freshness gate (`bin/verify_daily_catchup.py`). |
| `TASK-54` / `TASK-55` | SQLite-only store-of-record cutover (legacy CSV writers and fallbacks removed). |
| `TASK-70` / `TASK-71` | Offline Stage 2 plan→parameter `ChangeSet` executor (`stage2_executor.py`) and safety interlocks (`stage2_interlocks.py`). |
