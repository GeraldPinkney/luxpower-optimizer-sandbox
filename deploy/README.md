# Standalone Docker Deployment & Operations Guide

Operator quick-reference for running `luxpower-optimizer` as a standalone,
self-scheduled container via [`docker-compose.yml`](docker-compose.yml).
For full trust boundaries, Hermes read-only observer integration, and legacy
cutover steps, see [`../docs/deployment-architecture.md`](../docs/deployment-architecture.md).

---

## 1. Host Directory Layout & File Formats

Create three host directories owned by the non-root UID/GID (`1000:1000` by default):

```sh
sudo mkdir -p /opt/data/luxpower/backups /opt/data/luxpower-cfg /opt/data/luxpower-secrets
sudo chown -R 1000:1000 /opt/data/luxpower /opt/data/luxpower-cfg /opt/data/luxpower-secrets
sudo chmod 700 /opt/data/luxpower-secrets
```

### `/opt/data/luxpower/` (mounted RW at `/data`)
Runtime state managed by the container (never bind-mount individual SQLite files):
- `luxpower.db` (+ `-wal` / `-shm`) — SQLite store of record (schema v8; see `SCHEMA_VERSION` in `src/luxpower/store/migrations.py`)
- `luxpower.log` — structured JSONL run log (auto-rotates 5 MB × 3)
- `alerts.jsonl` — append-only alert stream (auto-rotates 5 MB × 3)
- `status.json` — atomically updated operational summary
- `luxpower_optimizer_plan.json`, `solar_kiosk.html`, `luxpower_dashboard.html`, `backups/`, `locks/`

### `/opt/data/luxpower-cfg/` (mounted RO at `/config`)
- **`forecast_plane_groups.json`** — Forecast.Solar EW plane selection and fit:
  ```json
  {
    "EW": {
      "entries": ["<east-entry-id>", "<west-entry-id>"],
      "forecast_scale": 1.25,
      "cap_w": 3600
    }
  }
  ```
- **`jobs_override.json`** — operator-only pause switch (read on every tick; no restart needed; malformed JSON fails loud):
  ```json
  {
    "disabled": ["luxpower_sim_pass1", "luxpower_sim_pass2", "luxpower_trial_log"],
    "reason": "W000 BMS fault open — parked pending bank replacement"
  }
  ```
  Use `{}` when all jobs are enabled.

### `/opt/data/luxpower-secrets/` (mounted RO at `/secrets`, files mode `600`)
- **`.homeassistant.env`** *(required by HA sync, optimizer, charts, trial log, HA notify)*:
  ```env
  HA_URL=http://192.168.178.84:8123
  HA_TOKEN=<long-lived-home-assistant-token>
  ```
- **`.luxpower.env`** *(required by `ha_sync` and `watch`)*:
  ```env
  LUX_USER=<portal-username>
  LUX_PASS=<portal-password>
  ```
- **`.nextcloud_dav.env`** *(optional — dashboard upload from `charts`)*:
  ```env
  NEXTCLOUD_WEBDAV_URL=https://nextcloud.example.local/remote.php/dav/files/<user>/Documents
  NEXTCLOUD_USER=<nextcloud-user>
  NEXTCLOUD_APP_PASSWORD=<nextcloud-app-password>
  ```
- **`.kitchen_display.env`** *(optional — SSH publish from `kitchen_solar_publish` and `post_analysis`)*:
  ```env
  KIOSK_SSH_HOST=hermes@192.168.178.56
  KIOSK_SSH_KEY=/secrets/id_ed25519
  KIOSK_REMOTE_PATH=.local/share/kitchen-display/solar.html
  KIOSK_PERF_REMOTE_PATH=.local/share/kitchen-display/performance.html
  # Optional explicit override; $LUXPOWER_SECRETS_DIR/known_hosts is auto-detected when present
  # KIOSK_KNOWN_HOSTS=/secrets/known_hosts
  ```
- **`id_ed25519`** *(mode `600`)* — SSH private key for the kitchen display Pi.
- **`known_hosts`** *(mode `644`)* — pinned Pi SSH host key (auto-detected from `$LUXPOWER_SECRETS_DIR/known_hosts` by `luxpower.clients.kiosk_ssh`, and also configured in container `/etc/ssh/ssh_config.d/99-luxpower.conf` so `read_only: true` works cleanly with `StrictHostKeyChecking=yes` and `UpdateHostKeys=no`):
  ```sh
  ssh-keyscan -H 192.168.178.56 > /opt/data/luxpower-secrets/known_hosts
  chmod 644 /opt/data/luxpower-secrets/known_hosts
  ```

---

## 2. Quick Start

```sh
# 1. Create the shared internal monitoring network once
docker network create --internal luxpower-monitor

# 2. Configure deploy/.env (gitignored; never commit)
cp deploy/.env.example deploy/.env
# Set IMAGE_TAG to an immutable tag (e.g. sha-627f870 or v1.0.0; never :latest).
# When testing images published by the sandbox repo, set:
#   LUXPOWER_IMAGE=ghcr.io/geraldpinkney/luxpower-optimizer-sandbox

# 3. Log in to GHCR if the package is private
echo "$GHCR_READ_PAT" | docker login ghcr.io -u <github-username> --password-stdin

# 4. Pull the pinned image and apply explicit schema migration
docker compose -f deploy/docker-compose.yml pull
docker compose -f deploy/docker-compose.yml run --rm luxpower-optimizer migrate
# (For a brand-new empty /opt/data/luxpower/ directory, pass: migrate --create)

# 5. Start detached
docker compose -f deploy/docker-compose.yml up -d

# 6. Verify health and running build SHA
docker compose -f deploy/docker-compose.yml ps
docker compose -f deploy/docker-compose.yml exec luxpower-optimizer python3 -c \
  "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/health').read().decode())"
```

---

## 3. Operational Subcommands (`bin/entrypoint.py`)

All subcommands are strictly read-only with respect to the inverter (`--execute` is rejected with exit `2`):

```sh
# Run preflight gate (JSON or human output)
docker compose -f deploy/docker-compose.yml run --rm luxpower-optimizer preflight
docker compose -f deploy/docker-compose.yml run --rm luxpower-optimizer preflight --json

# Run daily store-freshness check
docker compose -f deploy/docker-compose.yml run --rm luxpower-optimizer catchup

# Trigger one scheduled job manually (honours jobs_override.json and per-job lock)
docker compose -f deploy/docker-compose.yml run --rm luxpower-optimizer run ha_sync
docker compose -f deploy/docker-compose.yml run --rm luxpower-optimizer run --prune verify_daily_catchup

# Take a verified online SQLite backup (no host sqlite3 CLI required)
# Writes /data/backups/luxpower.db.bak.<YYYYMMDDTHHMMSSZ>[-<label>]
docker compose -f deploy/docker-compose.yml run --rm luxpower-optimizer backup --label pre-v8

# Explicit DB schema upgrade (run `backup` first)
docker compose -f deploy/docker-compose.yml run --rm luxpower-optimizer migrate
```

### Quiet Upgrade Windows & Graceful Stop Drain

- **Scheduled daily pass times (`Europe/London`):** `00:10` (`forecast_plane_probe`), `02:00` (`PASS_1_MORNING`), `08:00` (`luxpower_trial_log`, `post_analysis_morning`), `09:00`–`09:40` (`shadow_forecast`, `forecast_daily_review`, `verify_daily_catchup`), `15:30` (`PASS_2_EVENING`), `21:05` (`charts`), `22:30` (`post_analysis_evening`).
- **Recommended quiet windows for upgrades/restarts:** **`10:00–15:20`** or **`16:00–20:55`** `Europe/London` (between daily passes).
- **Graceful drain on `docker compose stop`:** Compose waits up to `stop_grace_period: 60s` and `entrypoint.py` drains `supercronic` + active `/data/locks/*.lock` holders for up to `45s` (`LUXPOWER_SHUTDOWN_TIMEOUT_S`). If an in-flight job receives `SIGTERM`, `job_runner.py` records a `job_runs` failure (`exit_code=143`, `"terminated by SIGTERM"`) and emits an alert so interrupted passes are never silent.

### Read-only HTTP Monitoring API (internal `luxpower-monitor` network only)

Bound on `0.0.0.0:${LUXPOWER_STATUS_PORT:-8080}` inside Docker, exposed only to
containers attached to `luxpower-monitor` (never published to LAN `ports:`).
Accepts `GET` and `HEAD` only (`405` + `Allow: GET, HEAD` on all other methods):

- `GET http://luxpower-optimizer:8080/health` (`200` healthy / `503` degraded)
- `GET http://luxpower-optimizer:8080/status` (includes non-secret `alert_delivery: {"configured": ..., "channels": [...]}`)
- `GET http://luxpower-optimizer:8080/alerts?limit=50&since=2026-11-29T00:00:00Z`
- `GET http://luxpower-optimizer:8080/preflight`
- `GET http://luxpower-optimizer:8080/trial?limit=30`
- `GET http://luxpower-optimizer:8080/logs?tail=100&level=WARNING`

### Alert Push Delivery, External Dead-Man Check & Opt-In Autoheal

1. **Require push alert delivery in production:** Without `LUXPOWER_HA_NOTIFY_SERVICE` or `LUXPOWER_ALERT_WEBHOOK_URL`, alerts are written only to `/data/alerts.jsonl` and `entrypoint.py serve` logs a startup `WARNING` (`alert_delivery_unconfigured`). For production, configure at least one push channel in `deploy/.env`, set `LUXPOWER_REQUIRE_ALERT_DELIVERY=1` (fails closed with exit `2` if neither channel is validly configured), and verify `"alert_delivery": {"configured": true, "channels": [...]}` in `GET /status`.
2. **External dead-man check (mandatory for silence detection):** A stopped or wedged container cannot alert on itself. Run an external observer:
   - **Hermes observer job (recommended):** poll `GET http://luxpower-optimizer:8080/health` (and optionally `/alerts?since=...`) every 10–15 minutes over `luxpower-monitor` and alert via Hermes's chat channel (e.g. Telegram/WhatsApp) on non-`200`, timeout, or connection refused.
   - **Host cron / systemd fallback (without Hermes):**
     ```sh
     state="$(docker inspect -f '{{.State.Running}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' luxpower-optimizer 2>/dev/null || echo 'missing')"
     [ "$state" = "true healthy" ] || echo "ALERT: luxpower-optimizer state=$state"
     ```
3. **Opt-in autoheal for `unhealthy` containers:** Docker's `restart: unless-stopped` only restarts *exited* containers — it does **not** restart a running container stuck in `HEALTHCHECK` `unhealthy`. `luxpower-optimizer` never mounts `/var/run/docker.sock`. Choose one opt-in recovery path on the host:
   - **Host watchdog (zero third-party images):** alert the operator first, then restart when `Health.Status == unhealthy` (prefer a cooldown/rate-limit so crash loops don't hide faults):
     ```sh
     if [ "$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{end}}' luxpower-optimizer 2>/dev/null)" = "unhealthy" ]; then
       # notify operator first, then restart
       docker compose -f deploy/docker-compose.yml restart luxpower-optimizer
     fi
     ```
   - **Separate `willfarrell/autoheal` sidecar (opt-in):** `deploy/docker-compose.yml` labels `luxpower-optimizer` with `autoheal=true`. You can run a separate operator-managed `willfarrell/autoheal` container (`AUTOHEAL_CONTAINER_LABEL=autoheal`) that holds the socket isolated from both `luxpower-optimizer` and Hermes.

---

## 4. Building & Shadow-Testing Locally (Without GHCR)

```sh
SHA="$(git rev-parse --short HEAD)"
docker build --build-arg "GIT_SHA=${SHA}" -t "luxpower-optimizer:sha-${SHA}" .

# Point deploy/.env at the local image:
#   LUXPOWER_IMAGE=luxpower-optimizer
#   IMAGE_TAG=sha-<SHA>
# (Pass --build-arg APP_UID=$(id -u) --build-arg APP_GID=$(id -g) if host UID != 1000)
```

---

## 5. Troubleshooting

| Symptom | Likely Cause | Check / Fix |
|---|---|---|
| Container exits immediately with code `2` (`refusing to start — database missing` or behind `SCHEMA_VERSION`) | `/data/luxpower.db` is missing or behind `SCHEMA_VERSION` (`v8`). Container never auto-creates or auto-migrates. | Run `docker compose -f deploy/docker-compose.yml run --rm luxpower-optimizer backup --label pre-v8`, then `migrate` (or `migrate --create` for a fresh DB). |
| Container exits immediately with code `2` (`LUXPOWER_REQUIRE_ALERT_DELIVERY is enabled`) | `LUXPOWER_REQUIRE_ALERT_DELIVERY=1` is set in `deploy/.env` without a valid `LUXPOWER_HA_NOTIFY_SERVICE` or `LUXPOWER_ALERT_WEBHOOK_URL`. | Configure a valid HA notify target (e.g. `notify.mobile_app_phone`) or `http(s)://` webhook URL in `deploy/.env`, or set `LUXPOWER_REQUIRE_ALERT_DELIVERY=0` for local dev. |
| Container shows `unhealthy` (`GET /health` returns `503`) | `ha_sync` `last_good_at` is missing or older than 45 min, or DB schema mismatch. | Inspect `reasons` from `GET /health` and check `docker compose -f deploy/docker-compose.yml logs --tail=100` or `/opt/data/luxpower/alerts.jsonl`. Note `restart: unless-stopped` does not auto-restart `unhealthy` containers unless an external watchdog/autoheal is configured. |
| `kitchen_solar_publish` / `post_analysis` SSH fails | Missing `/opt/data/luxpower-secrets/known_hosts`, wrong key permissions, or runtime UID not in `/etc/passwd`. | Run `ssh-keyscan -H <pi-ip> > /opt/data/luxpower-secrets/known_hosts`, verify `id_ed25519` is mode `600` owned by `LUXPOWER_UID`, and rebuild with `APP_UID`/`APP_GID` if host UID != `1000`. |
| `job_runner` fails with exit `2` (`configuration error`) | Malformed JSON in `/opt/data/luxpower-cfg/jobs_override.json` (fails loud so paused jobs never run silently). | Validate with `python3 -m json.tool /opt/data/luxpower-cfg/jobs_override.json` and check `schedule_error` in `/data/status.json`. |
| `PermissionError` writing `/data/...` | Host `/opt/data/luxpower` ownership does not match `LUXPOWER_UID:LUXPOWER_GID` in `deploy/.env`. | Align `LUXPOWER_UID`/`LUXPOWER_GID` or `chown -R` `/opt/data/luxpower`. |
