# Standalone Docker Deployment Architecture & Cutover Runbook

This document defines the target deployment architecture for replacing the legacy
`GeraldPinkney/luxpower-optimizer` working-tree checkout (`/opt/data/scripts`) with
a standalone, self-scheduled Docker container built from this repository.

## 1. Design Goals & Trust Boundaries

In the legacy setup, `/opt/data/scripts` is simultaneously a git checkout, a live
production directory executed by Hermes cron, and a shared deploy target holding
six non-solar home-infrastructure shims (`docs/script-inventory.md`).

The replacement architecture establishes four hard boundaries:

1. **Standalone solar appliance:** `luxpower-optimizer` owns its own container,
   Python runtime, scheduler (`supercronic`), job execution history (`job_runs` in
   `luxpower.db`), and alerting. Non-solar home-infrastructure shims stay outside
   this repository and container.
2. **Hermes is strictly a read-only observer:** Hermes runs in its own Docker
   container. It must **never** receive `/var/run/docker.sock`, write mounts to
   optimizer state/code, or HTTP control endpoints. Hermes inspects health, logs,
   and alerts through read-only mounts and a read-only internal HTTP API.
3. **Immutable, tag-pinned releases:** Code is built, tested, and published as a
   versioned OCI image to GitHub Container Registry (GHCR). The running container
   uses a read-only root filesystem (`read_only: true`) with pinned image tags
   (`sha-<short>` / `vX.Y.Z`), never mutable `:latest`.
4. **Inverter safety invariants unchanged:** Stage 2 remains strictly read-only
   (no `--execute` anywhere in the schedule, entrypoint, or compose config;
   `WRITE_ALLOWLIST` unchanged). Hardware replacement (P-62) and return-to-service
   (P-42, `docs/return-to-service.md`) remain owner-supervised gates.

---

## 2. Target Architecture

```text
┌──────────────────────────────────────────────────────────────────────┐
│  luxpower-optimizer container (non-root, read_only rootfs, /tmp tmpfs)│
│                                                                      │
│  Entrypoint (`serve`):                                               │
│    1. Fail-loud DB schema check (never auto-creates / auto-migrates) │
│    2. Supervises two processes with clean SIGTERM propagation:       │
│       ├─ supercronic (TZ=Europe/London)                              │
│       │    └─► bin/job_runner.py <job>                               │
│       │          • checks /config/jobs_override.json                 │
│       │          • acquires per-job flock (no overlapping ticks)     │
│       │          • runs module, captures stdout/stderr/exit/duration │
│       │          • records row in luxpower.db (job_runs, v6+ / v8)   │
│       │          • logs JSONL event to /data/luxpower.log            │
│       │          • updates /data/status.json atomically              │
│       │          • emits alerts -> alerts.jsonl + HA notify/webhook  │
│       └─ bin/status_server.py (GET/HEAD only, internal Docker net)   │
│            GET /health   /status   /alerts   /preflight              │
│            GET /trial    /logs                                       │
└──────────┬─────────────────────┬──────────────────────┬──────────────┘
           │ RW                  │ RO                   │ RO
  /opt/data/luxpower    /opt/data/luxpower-cfg  /opt/data/luxpower-secrets
  • luxpower.db (+wal)  • forecast_plane_       • .homeassistant.env
  • luxpower.log          groups.json           • .luxpower.env
  • status.json         • jobs_override.json    • .nextcloud_dav.env
  • alerts.jsonl                                • .kitchen_display.env
  • luxpower_optimizer_                         • id_ed25519 (Pi SSH)
    plan.json                                   • known_hosts (Pi SSH)
  • solar_kiosk.html
  • luxpower_dashboard.html
  • backups/
           │
           │ RO bind mount (logs/JSON only — NOT direct SQLite reads)
           │ + internal Docker network `luxpower-monitor` (HTTP GET only)
┌──────────▼───────────────────────────────────────────────────────────┐
│  Hermes container (read-only observer)                               │
│  • Reads /mnt/luxpower/{luxpower.log,alerts.jsonl,status.json} (:ro) │
│  • Queries GET http://luxpower-optimizer:8080/{health,status,alerts, │
│    preflight,trial,logs}                                             │
│  • NO docker.sock, NO write mounts, NO job-control endpoints         │
└──────────────────────────────────────────────────────────────────────┘
```

### 2.1 Container Image Specification

| Property | Choice | Rationale |
|---|---|---|
| Base image | `python:3.13-slim` | Matches production Python 3.13 while keeping image size small (~150 MB). |
| OS packages | `ca-certificates`, `tzdata`, `openssh-client`, `supercronic` (checksum-verified) | `ca-certificates` provides the HTTPS trust bundle; `tzdata` is mandatory for `ZoneInfo("Europe/London")` (absent in `-slim`); `openssh-client` is required by `solar_page.py` and `post_analysis.py` to stream HTML over SSH to the kitchen Pi (`192.168.178.56`). |
| Python runtime deps | `websockets` only (from `pyproject.toml` / `uv.lock`) | Everything else in `src/luxpower/` is stdlib-only. No `pytest`, `ruff`, `mypy`, or dev tools in the runtime image. |
| Excluded | Chromium / Playwright, `.git`, `.env*`, non-solar shims | `watch.py`'s `take_screenshot()` is unused by `main()`; `.git` is replaced by build-time `ARG GIT_SHA` → `ENV LUXPOWER_GIT_SHA`. |
| User & filesystem | Non-root UID/GID matching host `/opt/data` owner; `read_only: true` + `tmpfs: [/tmp]` | Prevents accidental writes inside `/app` and keeps host `sqlite3 .backup` / `rsync` permissions aligned. |
| Timezone | `TZ=Europe/London` | Aligns `supercronic` daily schedules with GMT/BST operating days. |
| Healthcheck | `GET http://127.0.0.1:8080/health` | Returns `200` when schema matches and `ha_sync` is fresh (`<= 45m`), `503` when degraded. |

### 2.2 Storage, SQLite WAL & Read-Only Safety

- **Mount parent directories, never single files:** `luxpower.db` runs in SQLite
  WAL mode (`luxpower.db-wal`, `luxpower.db-shm`), `luxpower.log` takes an `flock`
  on `luxpower.log.lock`, and `status.json` / `luxpower_optimizer_plan.json` use
  atomic temp-file + `os.replace`. Always bind-mount `/opt/data/luxpower:/data`
  as a directory.
- **Avoid the SQLite WAL `:ro` mount trap:** Opening a live WAL-mode SQLite file
  from another container over a `:ro` bind mount fails because SQLite needs write
  access to create/mmap `-shm` (and `immutable=1` is unsafe while a writer is
  active). Hermes therefore reads:
  - flat append-only / atomic JSON files (`luxpower.log`, `alerts.jsonl`,
    `status.json`, `luxpower_optimizer_plan.json`) via `/mnt/luxpower:ro`, and
  - SQLite-backed summaries (`job_runs`, `sync_state`, `trial_log`, `preflight`)
    via the container's read-only HTTP API (`GET /status`, `/preflight`, `/trial`),
    which opens `luxpower.db` locally with `mode=ro`.

### 2.3 Standalone Scheduling & Operator Control

- **Schedule source of truth:** `config/schedule.json` tracked in this repository
  declares all solar jobs (ID, cron expression in Europe/London, entry target,
  tier, default enabled state). `tests/test_repo_boundary.py` and
  `tests/test_readme_jobs.py` validate against `config/schedule.json`, so GitHub
  Actions CI enforces the full contract on every PR.
- **Operator-only pause switch:** `/opt/data/luxpower-cfg/jobs_override.json`
  (mounted `:ro` at `/config/jobs_override.json`, owned by the host operator)
  allows pausing specific jobs (e.g. Tier 4 passes during a W000 BMS fault)
  without rebuilding the image and without giving Hermes write access:
  ```json
  {
    "disabled": ["luxpower_sim_pass1", "luxpower_sim_pass2", "luxpower_trial_log"],
    "reason": "W000 BMS fault open — parked pending HANCHU replacement (P-62)"
  }
  ```
- **Execution store (`job_runs`, introduced in schema v6; current store schema is v8):** Every invocation through
  `bin/job_runner.py` records start time, finish time, exit code, duration, and
  truncated stdout/stderr in `job_runs` inside `luxpower.db`, with automatic
  retention pruning for high-frequency jobs (`ha_sync`). `trial_heartbeat.py`,
  `verify_daily_catchup.py`, and `preflight.py` read `job_runs` +
  `config/schedule.json` + `/config/jobs_override.json` instead of
  `/opt/data/cron/`.

### 2.4 Standalone Alert Delivery, Dead-Man Check & Opt-In Autoheal

Because Hermes cron will no longer capture stdout/exit codes from solar jobs,
`job_runner.py` routes alert conditions (non-zero exit or non-empty output from
silent-on-success watchdogs) through `src/luxpower/alerts.py`:

1. **Always:** append a structured JSON record to `/data/alerts.jsonl` and update
   `/data/status.json` atomically (so Hermes and `GET /alerts` see it immediately).
2. **Primary operator push (recommended):** call Home Assistant
   `POST /api/services/notify/<target>` using the existing `HA_ENV_FILE`
   credentials (`LUXPOWER_HA_NOTIFY_SERVICE`), requiring zero new secret files.
3. **Optional out-of-band fallback:** `LUXPOWER_ALERT_WEBHOOK_URL` (e.g. `ntfy` /
   Pushover) for alerting when Home Assistant itself is unreachable.
4. **Deploy-time visibility & fail-closed gate:** If neither push channel is
   validly configured, `entrypoint.py serve` emits a loud startup `WARNING`
   (`alert_delivery_unconfigured`) to stderr and `/data/luxpower.log`. Setting
   `LUXPOWER_REQUIRE_ALERT_DELIVERY=1` in `deploy/.env` refuses to start (exit
   `2`) unless at least one valid push channel is configured. `status.json` and
   `GET /status` expose non-secret `alert_delivery: {"configured": bool, "channels": [...]}`
   (channel names only — never URLs, targets, or tokens).
5. **External dead-man check (required for stopped/wedged detection):** A container
   cannot alert when stopped or wedged. Run an external observer:
   - **Hermes observer job (primary):** poll `GET http://luxpower-optimizer:8080/health`
     and `/alerts?since=...` every 10–15 minutes over `luxpower-monitor` and alert
     via Hermes's chat channel (e.g. Telegram/WhatsApp) on non-`200`, connection
     failure, or timeout — without granting Hermes any control capability.
   - **Host cron / systemd fallback:** verify `docker inspect` reports
     `Running=true` and `Health.Status=healthy` when running without Hermes.
6. **Opt-in autoheal for `unhealthy` containers:** Docker's
   `restart: unless-stopped` restarts *exited* containers only; it ignores
   `HEALTHCHECK` `unhealthy` transitions. Neither `luxpower-optimizer` nor Hermes
   ever receives `/var/run/docker.sock`. Operators who want automatic recovery of
   a wedged container can enable either:
   - a host cron/systemd watchdog that alerts the operator first and then runs
     `docker compose -f deploy/docker-compose.yml restart luxpower-optimizer` when
     `Health.Status == unhealthy`, or
   - a separate operator-managed `willfarrell/autoheal` sidecar scoped to
     `AUTOHEAL_CONTAINER_LABEL=autoheal` (matching `labels: ["autoheal=true"]`
     on `luxpower-optimizer` in `deploy/docker-compose.yml`).

### 2.5 Read-Only HTTP API Contract (Internal Network Only)

Inside the container `LUXPOWER_STATUS_HOST=0.0.0.0` binds the status server for Docker
networking, while `deploy/docker-compose.yml` publishes **no host `ports:`** — it is
reachable only on the internal `luxpower-monitor` Docker network. Rejects any method
other than `GET`/`HEAD` with `405`. (For day-to-day commands and troubleshooting, see
[`deploy/README.md`](../deploy/README.md).)

| Endpoint | Purpose |
|---|---|
| `GET /health` | `200` if DB schema matches `SCHEMA_VERSION` and `ha_sync` is fresh (`<= 45m`); `503` otherwise. |
| `GET /status` | Build `git_sha`, `bank_epoch`, latest `sync_state`, paused jobs from `jobs_override.json`, last `job_runs` row per job, non-secret `alert_delivery` channel status. |
| `GET /alerts?limit=50&since=...` | Recent alert records from `alerts.jsonl`. |
| `GET /preflight` | Read-only JSON output of `preflight.collect()` + `preflight.evaluate()`. |
| `GET /trial` | Latest `trial_log` rows and computed advisory `stage1_gate` (`N/4`) verdict. |
| `GET /logs?tail=100&level=WARNING` | Filtered tail of `/data/luxpower.log`. |

No endpoint exposes secret values, env files, or raw credentials.

---

## 3. Cutover Runbook (Legacy `/opt/data/scripts` → Standalone Container)

> **Rule:** Never run both the legacy Hermes solar cron jobs and the live
> container against the same `luxpower.db` or Home Assistant sensors at the same
> time (duplicate writes and race conditions). Shadow-test against an isolated
> copy first, then perform a clean switchover.

### 3.1 Work Required Outside This Repository (Host & Sibling Systems)

Before live cutover, prepare these items on the host and neighbouring systems:

1. **Host directories & permissions (one-time setup):**
   - `/opt/data/luxpower/` (RW data volume, including `/opt/data/luxpower/backups/`)
   - `/opt/data/luxpower-cfg/` (RO config volume: copy live
     `forecast_plane_groups.json` here; create `jobs_override.json` with `{}` or
     currently parked jobs)
   - `/opt/data/luxpower-secrets/` (RO, directory mode `700`, files mode `600`):
     copy or hardlink/mount `.homeassistant.env`, `.luxpower.env`,
     `.nextcloud_dav.env`, `.kitchen_display.env`, and the Pi SSH private key
     (`id_ed25519`)
   - Create the shared internal Docker network:
     ```sh
     docker network create --internal luxpower-monitor
     ```
     *(Note: `luxpower-optimizer` joins **both** its default outbound bridge
     network for LAN/WAN access to HA, Nextcloud, Pi, LuxPower portal,
     Forecast.Solar, Open-Meteo **and** `luxpower-monitor` for Hermes read-only
     HTTP queries.)*

2. **Kitchen Pi SSH host-key pinning (`192.168.178.56`):**
   - Generate a dedicated `known_hosts` file so `openssh-client` inside the
     container verifies the Pi's host key without interactive prompts or
     disabling host-key checking:
     ```sh
     ssh-keyscan -H 192.168.178.56 > /opt/data/luxpower-secrets/known_hosts
     chmod 644 /opt/data/luxpower-secrets/known_hosts
     ```

3. **Non-solar home-infrastructure shims (`/opt/data/ops` & `/opt/data/nextcloud-tools`):**
   - The non-solar shims (`backup_watchdog.py`, `container_log_watchdog.py`,
     `container_update_check.py`, `github_device_auth_poll.py`,
     `kitchen_panel_watch.py`, `sync_nextcloud_log.py`) are not present in this
     optimizer repository (removed in `#5`).
   - Keep them under `/opt/data/ops/` and `/opt/data/nextcloud-tools/` on the host
     (and point Hermes's 5 non-solar jobs there), plus Hermes's `whatsapp-bridge/`.
   - Verify `/opt/data/ops/tests` still passes against the host ops directory.

4. **Backups (`/opt/data/ops/backup_watchdog.py` & `dockerpi` rsync):**
   - Update the backup script / `dockerpi` rsync job to back up
     `/opt/data/luxpower/` (using `sqlite3 /opt/data/luxpower/luxpower.db ".backup ..."`
     rather than raw file copy of a live WAL DB) and `/opt/data/luxpower-cfg/`.
   - Confirm `/opt/data/ops/backup_watchdog.py` validates the new backup target
     and age threshold.

5. **Push alerting setup (recommended for production):**
   - Verify the target notify service (e.g. `notify.mobile_app_<device>`) exists
     in HA and that the token in `.homeassistant.env` can POST to
     `/api/services/notify/<target>`, and/or provision an out-of-band webhook
     (`LUXPOWER_ALERT_WEBHOOK_URL`).
   - Set `LUXPOWER_HA_NOTIFY_SERVICE` (and/or `LUXPOWER_ALERT_WEBHOOK_URL`) and
     `LUXPOWER_REQUIRE_ALERT_DELIVERY=1` in `deploy/.env`, then verify
     `"alert_delivery": {"configured": true, ...}` in `GET /status`.

6. **GitHub Container Registry (GHCR) pull auth on the host:**
   - If the package/repo is private, create a read-only GitHub PAT (`read:packages`)
     and run `docker login ghcr.io` on the host so `docker compose pull` succeeds.

### 3.2 Exact Changes Required in Hermes

Because Hermes runs as a Docker container and becomes a **read-only observer**,
apply these three changes to Hermes at cutover:

1. **Hermes Docker Compose / container configuration:**
   - Attach the Hermes container to the `luxpower-monitor` Docker network so it
     can reach `http://luxpower-optimizer:8080/...`.
   - Add a **read-only** bind mount for log/snapshot inspection:
     ```yaml
     volumes:
       - /opt/data/luxpower:/mnt/luxpower:ro
     ```
   - Ensure Hermes has **no** `/var/run/docker.sock` mount and **no** write mount
     to `/opt/data/luxpower`, `/opt/data/luxpower-cfg`, or `/opt/data/luxpower-secrets`.
   - Keep Hermes's existing mounts for `/opt/data/ops`, `/opt/data/nextcloud-tools`,
     and the trimmed `/opt/data/scripts` shim directory (plus `whatsapp-bridge/`)
     untouched.

2. **Hermes cron store (`/opt/data/cron/jobs.json`):**
   - **Disable (during burn-in) and then remove** all **14 solar jobs**:
     - `142cc16de963` — `bin/ha_sync.py` (every 2m)
     - `6ae0822d5f69` — `bin/watch.py` (every 60m)
     - `f225ccf978c6` — `bin/trial_heartbeat.py` (every 60m)
     - `8d9a3e13be9b` — `bin/forecast_plane_probe.py` (00:10)
     - `3b8531604bb2` — `bin/optimizer.py PASS_1_MORNING` (02:00)
     - `63a580a194b9` — `bin/trial_log.py` (08:00)
     - `7ffcd69b9010` — `bin/shadow_forecast.py` (09:00)
     - `8ba21e13338e` — `bin/forecast_daily_review.py` (09:20)
     - `a493964768da` — `bin/verify_daily_catchup.py` (09:40)
     - `cad8602a8489` — `bin/optimizer.py PASS_2_EVENING` (15:30)
     - `89853d99b294` — `bin/solar_page.py` (every 15m)
     - `b632e71e891c` — `bin/charts.py` (21:05)
     - `000e16b72111` — `bin/post_analysis.py` (08:00)
     - `2c9bafa0d6a2` — `bin/post_analysis.py` (22:30)
   - **Leave enabled** the 5 non-solar host jobs (living outside this repo under
     `/opt/data/nextcloud-tools/` and `/opt/data/ops/`: `sync_nextcloud_log.py`,
     `container_log_watchdog.py`, `backup_watchdog.py`,
     `container_update_check.py`, `kitchen_panel_watch.py`) and Hermes's
     prompt-only jobs (daily kanban review, Nextcloud log reviews).
   - **Mandatory dead-man observer (required before Step C retirement):** Add a
     single lightweight read-only observer job in Hermes (e.g. every 10–15 minutes)
     that polls `GET http://luxpower-optimizer:8080/health` and `/alerts?since=...`
     over `luxpower-monitor` and alerts via Hermes's chat channel (e.g.
     Telegram/WhatsApp) on non-`200`, connection failure, or timeout (or deploy
     the host `docker inspect` fallback in `deploy/README.md` if running without
     Hermes). This matches §2.4 item 5 and `deploy/README.md` and must pass a
     controlled test alert before Step C retires the 14 legacy solar jobs.

3. **Hermes prompts, skills & runbooks:**
   - Update any Hermes prompt or skill that previously inspected
     `/opt/data/scripts/logs/luxpower.log`, `/opt/data/scripts/logs/luxpower.db`,
     or ran commands in `/opt/data/scripts` to read `/mnt/luxpower/luxpower.log`,
     `/mnt/luxpower/status.json`, or `GET http://luxpower-optimizer:8080/{status,alerts,preflight,trial,logs}`
     instead.
   - Remind Hermes operators/prompts that Hermes **cannot** pause jobs, run
     migrations, or deploy new optimizer images — those are host-operator actions.

### 3.3 Step-by-Step Cutover Procedure

#### Step A: Shadow Verification (Zero Impact on Live)
1. Copy `/opt/data/scripts/logs/luxpower.db` via online backup into a temporary
   staging folder `/opt/data/luxpower-shadow/luxpower.db` and copy
   `forecast_plane_groups.json` into `/opt/data/luxpower-shadow-cfg/`.
2. **Verify shadow bind mounts first** (never run Compose without overriding
   `LUXPOWER_HOST_DATA_DIR` and `LUXPOWER_HOST_CONFIG_DIR`, or `deploy/docker-compose.yml`
   will default to the live `/opt/data/luxpower` and `/opt/data/luxpower-cfg` directories):
   ```sh
   LUXPOWER_HOST_DATA_DIR=/opt/data/luxpower-shadow \
   LUXPOWER_HOST_CONFIG_DIR=/opt/data/luxpower-shadow-cfg \
     docker compose -f deploy/docker-compose.yml config | grep -E '/opt/data/luxpower'
   ```
   Confirm the rendered volume mounts point strictly to
   `/opt/data/luxpower-shadow:/data` and `/opt/data/luxpower-shadow-cfg:/config:ro`
   (and `/opt/data/luxpower-secrets:/secrets:ro`), with zero references to
   `/opt/data/luxpower:/data` or `/opt/data/luxpower-cfg:/config`.
3. Run schema migration against the shadow DB using the same explicit overrides:
   ```sh
   LUXPOWER_HOST_DATA_DIR=/opt/data/luxpower-shadow \
   LUXPOWER_HOST_CONFIG_DIR=/opt/data/luxpower-shadow-cfg \
     docker compose -f deploy/docker-compose.yml run --rm luxpower-optimizer migrate
   ```
   Confirm `schema v8 (expected v8)` (matching `SCHEMA_VERSION`) and `PRAGMA integrity_check;` = `ok`.
4. Run one-shot read-only checks against the shadow copy with the same overrides
   (`preflight`, `status_server` smoke check, `ZoneInfo("Europe/London")`, `ssh`
   connectivity check to Pi, HA REST read, LuxPower portal read, and optional
   dead-man observer test against the shadow container):
   ```sh
   LUXPOWER_HOST_DATA_DIR=/opt/data/luxpower-shadow \
   LUXPOWER_HOST_CONFIG_DIR=/opt/data/luxpower-shadow-cfg \
     docker compose -f deploy/docker-compose.yml run --rm luxpower-optimizer preflight
   ```
5. Tear down shadow stack and remove `/opt/data/luxpower-shadow*`.

#### Step B: Live Switchover
Perform live switchover inside a documented §4.2/§4.3 quiet window
(`10:00–15:20` or `16:00–20:55` Europe/London) so no daily pass (`00:10`,
`02:00`, `08:00`, `09:00–09:40`, `15:30`, `21:05`, `22:30`) is in flight.
1. **Pause all 14 solar jobs in Hermes** (`/opt/data/cron/jobs.json`) and wait
   ~2 minutes for any in-flight `ha_sync.py` to exit cleanly.
2. **Take a clean online backup of the live SQLite store:**
   ```sh
   mkdir -p /opt/data/luxpower/backups
   # Uses Python's stdlib sqlite3 backup API (no host sqlite3 CLI needed).
   # backup_db opens the DB strictly read-only (?mode=ro); the directory mount
   # is writable only so SQLite can create a transient -shm file for WAL mode:
   docker compose -f deploy/docker-compose.yml run --rm \
     -v /opt/data/scripts/logs:/tmp/legacy-logs \
     luxpower-optimizer backup --db /tmp/legacy-logs/luxpower.db --label pre-docker
   ```
   *(Writes `/opt/data/luxpower/backups/luxpower.db.bak.<YYYYMMDDTHHMMSSZ>-pre-docker`, verified with `PRAGMA quick_check`.)*
3. **Seed `/opt/data/luxpower/luxpower.db`** from that backup and confirm
   per-table row counts match `/opt/data/scripts/logs/luxpower.db`.
4. **Copy runtime config** (`forecast_plane_groups.json`, initial
   `jobs_override.json`) into `/opt/data/luxpower-cfg/` and verify secrets in
   `/opt/data/luxpower-secrets/` (mode `600`; exact `KEY=VALUE` schemas are in
   `deploy/README.md`).
5. **Run explicit schema migration (to current `SCHEMA_VERSION`, `v8`):**
   ```sh
   docker compose -f deploy/docker-compose.yml run --rm luxpower-optimizer migrate
   ```
6. **Start the standalone container (pinned tag in `deploy/.env`):**
   ```sh
   docker compose -f deploy/docker-compose.yml up -d luxpower-optimizer
   ```
7. **Verify immediately:**
   - Container health turns `healthy` (`GET /health` returns `200`).
   - `GET /status` shows expected `git_sha`, `bank_epoch`, and fresh `ha_sync`
     within 2 minutes (`ok: true`, `published: 7`).
   - `docker compose -f deploy/docker-compose.yml run --rm luxpower-optimizer preflight` reports expected status.
8. **Apply Hermes changes & enable mandatory dead-man observer (Section 3.2):**
   recreate Hermes container with the `luxpower-monitor` network and
   `/opt/data/luxpower:/mnt/luxpower:ro` mount; verify Hermes can
   `curl -sf http://luxpower-optimizer:8080/health` and read
   `/mnt/luxpower/luxpower.log`, while confirming writes to `/mnt/luxpower` fail
   with `Read-only file system`. Deploy the mandatory external dead-man observer
   (Hermes observer job or host `docker inspect` fallback).

#### Step C: Burn-In & Legacy Solar Job Retirement
1. **Complete one full burn-in cycle** after switchover — explicitly defined as
   **one full contiguous `00:10 → 22:30` Europe/London operating day** (`00:10`
   → `02:00` → `08:00` → `09:00` → `09:20` → `09:40` → `15:30` → `21:05` →
   `22:30`) **plus the next-day `08:00` `trial_log` and `09:40`
   `verify_daily_catchup` runs** (for example, switching over during a
   `10:00–15:20` or `16:00–20:55` quiet window on Day 0 means observing all of
   Day 1 `00:10 → 22:30` through Day 2 `09:40`):
   - `job_runs` in `luxpower.db` records clean `exit_code = 0` runs for all
     enabled jobs across the full cycle.
   - Kitchen Pi kiosk (`solar_kiosk.html`) and Nextcloud dashboard
     (`luxpower_dashboard.html`) update on schedule.
   - Next-day `08:00` `trial_log` and `09:40` `verify_daily_catchup` pass with
     zero problems.
   - Container alert delivery is verified via a controlled test alert.
   - **Mandatory dead-man observer test alert is verified** (against the shadow
     container in Step A or the newly cut-over container in Step B/C — confirming
     an external notification fires when `/health` is unreachable or non-`200`).
2. Only after every item above is green, delete the **14 disabled solar job
   entries** from Hermes's `/opt/data/cron/jobs.json` (**preserving** the 5
   non-solar jobs listed in §3.2 — including `backup_watchdog.py` and
   `container_log_watchdog.py` — plus the mandatory dead-man observer).
3. Remove legacy solar files from `/opt/data/scripts/` (leaving only the non-solar
   shims if still required by Hermes) and **archive `GeraldPinkney/luxpower-optimizer`**
   on GitHub as read-only historical reference.

#### Step D: Cutover Rollback (If Anything Fails During Burn-In)
1. Stop the container: `docker compose -f deploy/docker-compose.yml down`.
2. If any new trial rows must be discarded, restore the
   `/opt/data/luxpower/backups/luxpower.db.bak.<ts>-pre-docker` snapshot back to
   `/opt/data/scripts/logs/luxpower.db` (or keep the untouched pre-cutover file).
3. Re-enable the 14 solar jobs in Hermes `/opt/data/cron/jobs.json` in Tier 2 → 3 → 4
   dependency order (`docs/return-to-service.md`).

---

## 4. Ongoing Deployment Lifecycle (Post-Cutover)

### 4.1 CI/CD Pipeline (From PR to Versioned Image)
1. Work on a dedicated issue branch (`issue-<N>-<slug>`) using TDD.
2. Pull request triggers `.github/workflows/ci.yml` (Ubuntu + Windows, Python 3.12 + 3.13)
   and `.github/workflows/release.yml`:
   - Golden fixture SHA-256 integrity check (`tests/test_fixture_integrity.py` against
     `tests/fixture_checksums.sha256`)
   - `tests/test_repo_boundary.py` (validating against `config/schedule.json`)
   - `ruff check` + `mypy src/luxpower` (Linux + `--platform win32`)
   - Crontab sync check (`bin/job_runner.py --check-crontab`)
   - Offline `pytest` suite (`0 failed`, `0 ResourceWarning` leaks)
   - Docker image build + `--read-only --tmpfs /tmp` container smoke test (non-root user,
     `ZoneInfo`, CA bundle, `ssh -V`, `supercronic -test`, fail-loud check on missing DB,
     `migrate --create`, live `/health` `200`, `POST /health` `405`, clean `SIGTERM` exit `0`)
3. Rebase-merge PR to `main` → `.github/workflows/release.yml` builds and pushes
   multi-arch (`linux/amd64,linux/arm64`) immutable images to
   `ghcr.io/<owner>/<repo>:sha-<short>` (and `vX.Y.Z` on version tags).

### 4.2 Container Subcommands & Routine Release (No Schema Migration)

The image entrypoint (`bin/entrypoint.py`) supports six operational subcommands
(all strictly read-only against the inverter; `--execute` is rejected):

- `serve` *(default)*: fail-loud DB schema gate (`?mode=ro`), then supervises `supercronic` + `status_server`.
- `backup [--label SLUG] [--output PATH] [--db PATH]`: atomic, `PRAGMA quick_check`-verified online SQLite backup to `/data/backups/luxpower.db.bak.<ts>[-<label>]` (no host `sqlite3` CLI required).
- `migrate [--create] [--db PATH]`: explicit schema upgrade via `python3 -m luxpower.db migrate`.
- `preflight [args]`: runs `bin/trial_preflight.py`.
- `catchup [args]`: runs `bin/verify_daily_catchup.py`.
- `run [--prune] <job_id>`: one-shot execution via `bin/job_runner.py`.

```sh
# Perform routine upgrades during quiet windows (10:00-15:20 or 16:00-20:55 Europe/London),
# avoiding daily passes (00:10, 02:00, 08:00, 09:00-09:40, 15:30, 21:05, 22:30).
# Compose waits up to 60s (`stop_grace_period: 60s`) while `entrypoint.py` drains
# `supercronic` + active `/data/locks/*.lock` holders (45s budget, `LUXPOWER_SHUTDOWN_TIMEOUT_S`).

# 1. Pin new tag in deploy/.env (e.g. IMAGE_TAG=sha-abc1234 or v1.2.0)
# 2. Pull and recreate container
docker compose -f deploy/docker-compose.yml pull luxpower-optimizer
docker compose -f deploy/docker-compose.yml up -d luxpower-optimizer

# 3. Verify health & running commit
docker compose -f deploy/docker-compose.yml ps
docker compose -f deploy/docker-compose.yml exec luxpower-optimizer python3 -c \
  "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/status').read().decode())"
```
Keep at least the previous known-good image tag locally on the host so rollback
works even offline.

### 4.3 Release With a SQLite Schema Migration
The container refuses to start if `luxpower.db` is behind `SCHEMA_VERSION`, so
schema changes follow an explicit, zero-race sequence (prefer quiet windows
`10:00–15:20` or `16:00–20:55` Europe/London):
```sh
# 1. Stop container (drains active jobs up to 45s / 60s stop_grace_period)
docker compose -f deploy/docker-compose.yml stop luxpower-optimizer

# 2. Verified online SQLite backup (writes /data/backups/luxpower.db.bak.<ts>-pre-vN)
docker compose -f deploy/docker-compose.yml run --rm luxpower-optimizer backup --label pre-vN

# 3. Update IMAGE_TAG in deploy/.env and pull new image
docker compose -f deploy/docker-compose.yml pull luxpower-optimizer

# 4. Run explicit idempotent migration
docker compose -f deploy/docker-compose.yml run --rm luxpower-optimizer migrate

# 5. Start updated container and verify preflight + health
docker compose -f deploy/docker-compose.yml up -d luxpower-optimizer
docker compose -f deploy/docker-compose.yml run --rm luxpower-optimizer preflight
```

### 4.4 Config Changes, Outage Parking & Secret Rotation (No Image Rebuild)
- **Solar fit (`forecast_plane_groups.json`) or job parking (`jobs_override.json`):**
  Edit the file under `/opt/data/luxpower-cfg/` on the host. Jobs read both files
  at execution time; no rebuild or restart required.
- **Credentials / SSH keys:** Update the mode-`600` file under
  `/opt/data/luxpower-secrets/` on the host (`docker compose restart` only if an
  env var from `deploy/.env` changed).

### 4.5 Fast Rollback
- **Code-only rollback:** Change `IMAGE_TAG` in `deploy/.env` back to the previous
  known-good tag and run `docker compose -f deploy/docker-compose.yml up -d luxpower-optimizer`.
- **Schema rollback:** `docker compose -f deploy/docker-compose.yml stop luxpower-optimizer` → restore the
  pre-migration `/opt/data/luxpower/backups/luxpower.db.bak.<ts>-pre-vN` file back to
  `/opt/data/luxpower/luxpower.db` (removing any stale `-wal`/`-shm` sidecars)
  → revert `IMAGE_TAG` → `docker compose -f deploy/docker-compose.yml up -d luxpower-optimizer`.

### 4.6 Ongoing Operational Hygiene
- **Database backups:** Automated host backup job (`/opt/data/ops/`) takes daily
  online `.backup` snapshots synced off-box (`dockerpi` rsync).
- **`job_runs` & log retention:** `job_runner.py` prunes aged `job_runs` rows
  (keeping 30 days of 2-minute sync rows and 180+ days of daily jobs via `--prune`
  on `verify_daily_catchup`); `luxpower.log` and `alerts.jsonl` self-rotate;
  Docker uses `json-file` with `max-size: "10m"` and `max-file: "5"`.
- **Image pruning:** Periodic `docker image prune` keeping the current and
  previous pinned tags.

---

## 5. Implementation Roadmap

All containerization work is implemented in scoped, test-driven issues in
`GeraldPinkney/luxpower-optimizer-sandbox` without altering planner math or
`tests/fixtures/planner_golden.json`:

| Issue | Phase | Status | Summary |
|---|---|---|---|
| **#4** | Docs | Done | This deployment architecture, cutover runbook, and ongoing release workflow. |
| **#5** | Phase 1 | Done | Centralize env-driven paths (`src/luxpower/config.py`), `LUXPOWER_GIT_SHA` fallback, retire non-solar shims & unused Chromium constants. |
| **#6** | Phase 2 | Done | Add `config/schedule.json`, `jobs_override.json`, `job_runner.py` (`flock` + `job_runs` schema v6), and decouple monitors/tests from `/opt/data/cron/`. |
| **#7** | Phase 3a | Done | Add standalone alert delivery (`alerts.jsonl` + HA notify/webhook) and strictly read-only HTTP status server (`/health`, `/status`, `/alerts`, `/preflight`, `/trial`, `/logs`). |
| **#8** | Phase 3b | Done | Add `Dockerfile`, entrypoint supervisor (`serve`/`migrate`/`backup`/`preflight`/`catchup`/`run`), `deploy/docker-compose.yml`, and multi-arch GHCR build/smoke-test/publish CI. |

Related baseline hygiene issues (completed):
- **#2** — Native Windows local test execution and `windows-latest` CI.
- **#3** — Static analysis (`ruff` F821/B023, `mypy`) and metadata/doc drift cleanup.
