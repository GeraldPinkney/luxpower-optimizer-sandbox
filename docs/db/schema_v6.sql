-- Schema v6: standalone job execution history (job_runs) for Phase 2 (#6).
--
-- Replaces Hermes's host-bound /opt/data/cron/executions.db and output/ logs
-- so luxpower-optimizer owns its own execution ledger inside luxpower.db.
--
-- Additive and idempotent (IF NOT EXISTS). High-frequency jobs (2m ha_sync,
-- 15m kitchen_solar_publish) are pruned by db.prune_job_runs() via job_runner.py.

CREATE TABLE IF NOT EXISTS job_runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id        TEXT    NOT NULL,
    started_at    TEXT    NOT NULL,
    finished_at   TEXT,
    duration_ms   INTEGER,
    status        TEXT    NOT NULL
                  CHECK (status IN ('ok', 'failed', 'skipped_paused', 'skipped_locked', 'timeout')),
    exit_code     INTEGER,
    stdout_tail   TEXT,
    stderr_tail   TEXT,
    code_version  TEXT
);

CREATE INDEX IF NOT EXISTS idx_job_runs_job_started
    ON job_runs (job_id, started_at DESC);
