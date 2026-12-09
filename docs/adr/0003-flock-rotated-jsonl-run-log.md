# 0003 — Cross-Process Locked JSONL Run Log as Diagnostic Mirror

- **Status:** Accepted
- **Date:** 2026-11-11
- **Related Issue / PR:** #29 (captures TASK-32)

## Context

Scheduled cron jobs in this suite are intentionally silent on success and print to
`stderr` only on failure or alert conditions. While the scheduler records exit status,
a healthy 2-minute `ha_sync` run and a run that quietly stalled or published stale
telemetry looked identical from outside without structured per-run diagnostics.

Python's stdlib `logging.handlers.RotatingFileHandler` is not safe for concurrent
multi-process writers (such as a 2-minute sync overlapping with hourly/daily jobs)
and can drop lines or race on rotation.

## Decision

1. Emit structured JSONL events (`ts` UTC `Z`, `level`, `script`, `event`, plus
   key-value details) to `logs/luxpower.log` via `luxpower.logging.log_event()`
   (re-exported by `luxpower.common`).
2. Guard appends and size-based rotation (`5 MB × 3` generations) with an advisory
   cross-process lock on `luxpower.log.lock` (`fcntl.flock` on POSIX with a bounded
   Windows fallback).
3. Treat `logs/luxpower.log` strictly as a **diagnostic mirror, never a substitute**:
   scripts remain silent on `stdout` on success, and every existing `stderr` error or
   alert body continues to be emitted unchanged.
4. Support runtime overrides via `LUXPOWER_LOG`, `LUXPOWER_DATA_DIR`, and
   `LUXPOWER_LOG_LEVEL` (`DEBUG` / `INFO` / `WARNING` / `ERROR`, default `INFO`).

Example ad-hoc queries:

```sh
jq -c 'select(.event=="sync_run") | {ts, soc, vbat, ok}' logs/luxpower.log | tail -5
jq -r 'select(.level!="INFO") | "\(.ts) \(.level) \(.script) \(.event)"' logs/luxpower.log | tail
```

## Consequences

- **Positive:** Provides an inspectable, machine-parseable audit trail across
  short-lived cron processes without breaking cron silence contracts or risking
  concurrent rotation loss.
- **Negative / Trade-offs:** Adds a tiny lock-file acquisition per logged event and
  requires explicit Windows fallback handling (verified via
  `mypy --platform win32`).
- **Rollback / Reversal:** Replace calls to `luxpower.logging.log_event()` with a
  different structured sink or centralized collector behind the same function
  signature.

## Alternatives Considered

- **Stdlib `RotatingFileHandler`:** Rejected — unsafe under concurrent multi-process
  cron writers and prone to rotation races/dropped lines.
- **Printing telemetry summaries to `stdout` on every run:** Rejected — breaks the
  cron silent-on-success contract and spams scheduler/alert channels.
- **Storing all debug telemetry in SQLite (`luxpower.db`):** Rejected — unnecessary
  write amplification on the WAL store for ephemeral diagnostic traces; `job_runs`
  tracks structured execution status while `luxpower.log` carries high-frequency
  structured events.
