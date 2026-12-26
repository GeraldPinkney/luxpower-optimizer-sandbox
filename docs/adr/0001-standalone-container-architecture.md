# 0001 — Standalone Single-Container Architecture

- **Status:** Accepted
- **Date:** 2026-12-08
- **Related Issue / PR:** #4, #5, #6, #7, #8 (PRs #20, #27, #28, #30, #33)

## Context

`luxpower-optimizer` originally ran as host-managed Linux cron jobs with hard-coded `/opt/data` paths and external agent monitoring. Moving to a portable, standalone container deployment required zero new runtime dependencies (preserving compatibility with `/opt/hermes/.venv/bin/python3`), strict read-only safety against the inverter, resilient scheduling without host cron, and a safe operational health surface.

## Decision

1. **Single-container supervisor (`entrypoint.py`):** One non-root `python:3.13-slim` container supervises two child processes — `supercronic` (running a generated crontab from `config/schedule.json` via `bin/job_runner.py` with per-job flock locking) and a stdlib `ThreadingHTTPServer` (`bin/status_server.py`, strictly `GET`/`HEAD` only). If either child exits unexpectedly, the supervisor terminates the sibling cleanly and exits non-zero so Docker's restart policy handles recovery. On planned `SIGTERM`, `entrypoint.py` drains running jobs up to `LUXPOWER_SHUTDOWN_TIMEOUT_S` (default 45 s) so normal jobs exit `0` silently, forwarding `SIGTERM` to the job process group (exit `143` + alert) only when a job overruns the drain budget. `config/crontab` deliberately retains manifest-disabled jobs (gating them in `job_runner.py`) so operators can re-enable jobs at runtime via `/config/jobs_override.json` inside the `read_only: true` image without rebuilding.
2. **Fail-loud read-only DB gate:** On `serve` startup, `entrypoint.py` verifies `luxpower.db` via an RFC 8089 `?mode=ro` URI and asserts `user_version == SCHEMA_VERSION`. It never auto-creates an empty DB or auto-migrates on boot; operators run `migrate` explicitly.
3. **Hardened runtime & pinned releases:** The image runs as non-root `USER luxpower` with `read_only: true`, `tmpfs /tmp`, `cap_drop: [ALL]`, `no-new-privileges`, `init: true`, and `ca-certificates`/`tzdata`/`openssh-client` (`UpdateHostKeys no`). `deploy/docker-compose.yml` binds the status server only on an internal Docker network (no LAN `ports:`), pins `IMAGE_TAG` (never `:latest`), and rejects `--execute` globally in `entrypoint.py`.
4. **Stdlib-only monitoring & env-driven paths:** `luxpower.config` resolves all paths at call time (`LUXPOWER_DATA_DIR`, `LUXPOWER_CONFIG_DIR`, `LUXPOWER_SECRETS_DIR`) with legacy `/opt/data` fallbacks. Alerts (`alerts.jsonl`, optional HA notify / webhook) and the HTTP status API use Python's stdlib only (`websockets` remains the sole third-party runtime dependency).

## Consequences

- **Positive:** Single deployable image (`linux/amd64` + `linux/arm64`) with deterministic SHA tags (`sha-<short>` / `vX.Y.Z`), minimal attack surface, zero runtime dependency bloat, and full parity with existing host-cron scripts and tests.
- **Negative / Trade-offs:** Operators must initialize/migrate `luxpower.db` before first `serve` boot, and if a host power loss leaves an unrecovered WAL file, a read-write open (`migrate` or `sqlite3`) is required before `?mode=ro` checks succeed.
- **Rollback / Reversal:** Legacy host cron wrappers (`*.sh`) were subsequently removed in `#6` (`1400bf2`), while `/opt/data` defaults remain intact; operators can stop the container and re-enable host cron calling `bin/*.py` directly against the same `luxpower.db` without schema reversal.

## Alternatives Considered

- **Separate scheduler and status containers:** Rejected to avoid coordinating shared SQLite WAL mounts and lockfiles across two containers for a tiny single-host workload.
- **FastAPI / Flask for the status server:** Rejected to avoid adding third-party runtime dependencies for six read-only JSON endpoints.
- **Auto-creating or auto-migrating `luxpower.db` on container boot:** Rejected because a misconfigured volume mount would silently create a blank DB and mask missing historical data.
