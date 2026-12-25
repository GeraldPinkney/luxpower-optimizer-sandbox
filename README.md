# LuxPower Optimizer & Home Assistant Monitoring

Plans morning off-peak battery charging (`PASS_1_MORNING`) and evening peak grid
export (`PASS_2_EVENING`) for a LuxPower inverter, compares plans against measured
Home Assistant history in SQLite (`logs/luxpower.db`), and monitors solar forecasts
and trial health.

> **New here?** Start with the **[Onboarding Guide](docs/onboarding.md)** for sandbox vs. production layout, end-to-end data flow, a credential-free offline dry-run, CLI/env-var tables, and the domain glossary.

## Safety & Operating Mode

- **Strictly read-only control plane:** The scheduled optimizer passes produce plan
  artifacts and publish Home Assistant status sensors; **they do not write inverter
  settings**. No Stage 2 write executor is deployed. Manual write-path probes under
  `tools/` require explicit owner approval before running. See
  [control-path evidence](docs/stage2-control-path.md).
- **Check live telemetry, not docs, for current plant state:** Consult `logs/luxpower.db`,
  `logs/luxpower.log` ([ADR-0003](docs/adr/0003-flock-rotated-jsonl-run-log.md)),
  the read-only status HTTP API (`status_server.py`), and GitHub Project #4
  (`OptimusPrime`, issues in `GeraldPinkney/luxpower-optimizer`). Outage policy and
  return-to-service boundaries live in [outage lifecycle](docs/outage-lifecycle.md)
  and the [return-to-service runbook](docs/return-to-service.md).
- **Advisory Stage 1 gate:** `stage1_gate()` evaluates recent qualifying `MEASURED` days
  stamped with both the current forecast parser version (`is_current_forecast_parser`,
  v3) and current grading ruleset (`is_current_grading_version`, `GRADING_VERSION = 3`);
  it is an advisory input, never an automatic write interlock.

## Planner & Policy Overview

Core planning physics live in the pure, zero-I/O `src/luxpower/planner.py` engine
(orchestrated by `src/luxpower/optimizer.py`): **peak import avoidance** always takes
precedence over **net-profitable export arbitrage**, subject to software safety floors
(`20%` reserve buffer, `25%` commanded forced-discharge minimum), Pass 2 drift
recalibration (`>5%`), fail-closed East/West forecast filtering
([ADR-0002](docs/adr/0002-fail-closed-ew-forecast-fallback.md)), and time-weighted
load profiling. See [Planner Engine, Policy & Measurement Model](docs/planner-and-policy.md)
for formulas, tariff/env overrides, calibration rules, and shadow scoring.

## Standalone Docker Quick Start

Full host directory schemas, `bin/entrypoint.py` subcommands (`serve`, `backup`,
`migrate`, `preflight`, `catchup`, `run`), read-only HTTP monitoring endpoints, alert
push channels, and troubleshooting live in [`deploy/README.md`](deploy/README.md) and
[deployment architecture](docs/deployment-architecture.md).

```sh
docker network create --internal luxpower-monitor
cp deploy/.env.example deploy/.env        # set pinned IMAGE_TAG (never :latest) & host mounts
docker compose -f deploy/docker-compose.yml run --rm luxpower-optimizer migrate
docker compose -f deploy/docker-compose.yml up -d
```

Pause individual jobs at runtime without rebuilding via host-mounted `jobs_override.json`
(`{"disabled": [...], "reason": "..."}`).

## Development & Testing

### Sandbox / Local (`uv`)

```sh
uv sync
uv run python tests/test_fixture_integrity.py
uv run python tests/test_repo_boundary.py
uv run ruff check src tests bin .agents/hooks
uv run mypy src/luxpower && uv run mypy --platform win32 src/luxpower
uv run pytest -m "not live and not liveseed"
```

### Legacy Deployment Host (`venv`)

Always run tests from a separate git worktree — never directly inside the live
`/opt/data/scripts` cron checkout (see [`AGENTS.md`](AGENTS.md) for full workflow,
worktree, fixture, and rollback rules):

```sh
/opt/data/venvs/luxpower-tests/bin/python tests/test_fixture_integrity.py
/opt/data/venvs/luxpower-tests/bin/python tests/test_repo_boundary.py
/opt/data/venvs/luxpower-tests/bin/python -m pytest -q
/opt/data/venvs/luxpower-tests/bin/python bin/verify_daily_catchup.py   # manual store freshness gate
```

## Scheduled jobs

Every scheduled solar job in `config/schedule.json`, with the `Europe/London`
schedule it runs under via `bin/job_runner.py`. This table is enforced by
`tests/test_readme_jobs.py` against `config/schedule.json` and `config/crontab`.
Runtime pause state lives in host-mounted `jobs_override.json`.

| Schedule | Script | Job |
|---|---|---|
| every 2m | `bin/ha_sync.py` | LuxPower HA Sync Service |
| every 15m | `bin/solar_page.py` | Kitchen panel solar page publish |
| every 60m | `bin/watch.py` | LuxPower active-event alert |
| every 60m | `bin/trial_heartbeat.py` | LuxPower trial heartbeat |
| 00:10 daily | `bin/forecast_plane_probe.py` | Forecast.Solar per-plane scoring |
| 02:00 & 15:30 daily | `bin/optimizer.py` | LuxPower Optimizer Simulation - Pass 1 & Pass 2 |
| 08:00 daily | `bin/trial_log.py` | LuxPower Optimizer Trial Log (Stage 0) |
| 09:00 daily | `bin/shadow_forecast.py` | LuxPower shadow forecast score |
| 09:20 daily | `bin/forecast_daily_review.py` | Forecast performance daily review |
| 09:40 daily | `bin/verify_daily_catchup.py` | LuxPower store freshness gate |
| 21:05 daily | `bin/charts.py` | Solar dashboard render + Nextcloud publish |
| 08:00 & 22:30 daily | `bin/post_analysis.py` | Post-pass expected vs. actual DB metrics, HA sensor & performance page |

Times are scheduler-local (`Europe/London`), shifting automatically between GMT and BST.

## Repository Layout & Documentation

| Path | Role |
|---|---|
| `src/luxpower/` | Library package: `planner.py` (pure math), `optimizer.py` (I/O orchestration), `store/` & `db.py` (SQLite WAL store + CLI), `clients/` (`portal.py`, `kiosk_ssh.py`), `ha.py`, `logging.py`, `config.py`, `common.py`, `entrypoint.py`, `job_runner.py`, `alerts.py`, `status_server.py`, plus forecast/trial/telemetry/reporting modules. |
| `bin/` | Thin cron and manual CLI entry points (`entrypoint.py`, `job_runner.py`, `status_server.py`, `optimizer.py`, etc.). |
| `config/` | Standalone solar schedule manifest (`schedule.json`) and generated `supercronic` crontab (`crontab`). |
| `deploy/` | Standalone Docker Compose template (`docker-compose.yml`), `.env.example`, and [`deploy/README.md`](deploy/README.md). |
| `tools/` | Owner-approved manual write-path probes (never scheduled). |
| `tests/` | Offline `pytest` suites, `tests/fixtures/planner_golden.json`, `fixture_checksums.sha256`, and `repo_boundary_allowlist.json`. |
| `docs/` | Domain specs, deployment/recovery runbooks, ADRs, DB schemas, and historical archive. |
| `logs/`, `backups/` | Gitignored runtime SQLite store, JSONL logs, and timestamped backups. |

### Documentation Index

- [Contributor onboarding guide](docs/onboarding.md) — sandbox vs. production, data flow, offline dry-run, CLI & env-var reference, domain glossary.
- [Planner engine, policy & measurement model](docs/planner-and-policy.md) — formulas, floors, tariffs, forecast parsing, load profile, shadow scoring.
- [Standalone Docker deployment & operations guide](deploy/README.md) & [architecture / cutover runbook](docs/deployment-architecture.md).
- [Outage lifecycle & boundaries](docs/outage-lifecycle.md), [return-to-service runbook](docs/return-to-service.md), and [control-path evidence](docs/stage2-control-path.md).
- [Architecture Decision Records (ADRs)](docs/adr/README.md) — container design (`0001`), fail-closed EW forecast fallback (`0002`), JSONL run log (`0003`), external credentials & rotation (`0004`), Option A bill-delta & grading cohorts (`0005`).
- [Script inventory & repo boundary](docs/script-inventory.md), [agent & workflow brief](AGENTS.md), [dated code reviews](docs/reviews/README.md), and [historical archive](docs/archive/test-conversion-history.md).
