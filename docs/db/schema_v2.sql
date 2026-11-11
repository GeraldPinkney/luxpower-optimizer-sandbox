-- P-64 v2: consolidated SQLite store for the LuxPower optimizer.
--
-- Design rules this file encodes:
--   * A row per RUN, never a destructive upsert keyed on (day, pass). Re-runs are
--     normal (10 Oct 2026 has four PASS_1_MORNING rows), so run identity is
--     run_id and "latest" is a view, not a REPLACE that eats the audit trail.
--   * Timestamps are ISO-8601 UTC, fixed width, so lexicographic order is order.
--     operating_day is the 02:00-02:00 Europe/London day, derived with zoneinfo
--     (a fixed -2h offset is wrong for every BST run at 01:00Z).
--   * Nothing that cannot be measured gets a value. bank_epoch has no DEFAULT and
--     no invented cutover date; the epoch is stamped from bank_epoch, which the
--     owner populates when the bank history is confirmed.
--   * An audit append is never refused: write_audit has no UNIQUE key, keeps the
--     original line in raw_json, and models the log's eight shapes with nullable
--     typed columns plus extra_json.
--   * Migration/versioning is explicit: schema_migration + user_version, so the
--     next column addition does not become a row-width guessing game.
--
-- Connection setup is per-connection except journal_mode (which is stored in the
-- file). Every connection must run:
--     PRAGMA busy_timeout = 5000;
--     PRAGMA foreign_keys = ON;
--     PRAGMA synchronous = NORMAL;
--   and must never hold a write transaction across an HTTP call. WAL gives
--   concurrent readers, not two writers.

PRAGMA journal_mode = WAL;
PRAGMA user_version = 2;

CREATE TABLE IF NOT EXISTS schema_migration (
    version     INTEGER PRIMARY KEY,
    applied_at  TEXT NOT NULL,
    description TEXT NOT NULL
);
INSERT OR IGNORE INTO schema_migration (version, applied_at, description)
VALUES (2, '2026-11-11T00:00:00Z', 'P-64 v2 consolidated store');

-- Battery bank history. Populated by the owner when confirmed; no cutover date is
-- assumed here (the 31 Oct HANCHU swap relapsed five times in 30 h, see P-62).
CREATE TABLE IF NOT EXISTS bank_epoch (
    epoch     TEXT PRIMARY KEY,
    starts_on TEXT,                 -- NULL until the owner confirms the install date
    ends_on   TEXT,
    notes     TEXT
);
INSERT OR IGNORE INTO bank_epoch (epoch, starts_on, notes)
VALUES ('unassigned', NULL, 'epoch not yet confirmed; P-62 swap history unresolved');

-- 1. Optimizer run history (replaces logs/luxpower_optimizer_history.csv).
CREATE TABLE IF NOT EXISTS optimizer_history (
    run_id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp                 TEXT NOT NULL,          -- ISO-8601 UTC, fixed width
    execution_pass            TEXT NOT NULL,          -- PASS_1_MORNING / PASS_2_EVENING
    operating_day             TEXT NOT NULL          -- 02:00-02:00 Europe/London
                          CHECK (operating_day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    inverter_sn               TEXT NOT NULL DEFAULT '2232005016',
    bank_epoch                TEXT NOT NULL REFERENCES bank_epoch (epoch),
    physical_soc              REAL,
    virtual_soc               REAL,
    solar_forecast_today_kwh  REAL,
    target_cutoff_soc         REAL,
    ac_charge_action          TEXT CHECK (ac_charge_action IN ('ENABLED', 'DISABLED', 'FALLBACK_ENABLED')),
    exportable_surplus_kwh    REAL,
    export_target_watts       INTEGER,
    arbitrage_viable          INTEGER CHECK (arbitrage_viable IN (0, 1)),
    estimated_savings_gbp     REAL,
    status                    TEXT,
    soc_drift_percent         REAL,                   -- NULL on DRY_RUN rows
    calibration_event         INTEGER CHECK (calibration_event IN (0, 1)),
    forecast_parser_version   TEXT,
    anchor_soc                REAL,
    anchor_source             TEXT,
    solar_calibration_factor  REAL,
    calibration_days          INTEGER,
    feasible                  INTEGER CHECK (feasible IN (0, 1)),
    code_version              TEXT,
    UNIQUE (timestamp, execution_pass)                -- idempotent replay, lossless
);
CREATE INDEX IF NOT EXISTS idx_optimizer_history_day ON optimizer_history (operating_day, execution_pass, timestamp);

-- Latest run per (operating_day, execution_pass); replaces destructive upserts.
CREATE VIEW IF NOT EXISTS v_optimizer_latest AS
SELECT * FROM (
    SELECT h.*,
           ROW_NUMBER() OVER (PARTITION BY operating_day, execution_pass
                              ORDER BY timestamp DESC) AS rn
    FROM optimizer_history h
) WHERE rn = 1;

-- 2. Plan inputs (replaces logs/luxpower_optimizer_plan.json), one row per run.
CREATE TABLE IF NOT EXISTS optimizer_plan (
    run_id       INTEGER PRIMARY KEY REFERENCES optimizer_history (run_id) ON DELETE CASCADE,
    generated_at TEXT NOT NULL,
    inverter_sn  TEXT NOT NULL DEFAULT '2232005016',
    plan_json    TEXT NOT NULL
);

-- 3. Digital twin state, one row per publish so a reader can never see
--    last_update from Pass 1 beside virtual_soc_1530 from Pass 2.
CREATE TABLE IF NOT EXISTS virtual_battery_state (
    state_id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id                       INTEGER REFERENCES optimizer_history (run_id) ON DELETE SET NULL,
    operating_day                TEXT NOT NULL
                                 CHECK (operating_day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    execution_pass               TEXT NOT NULL,
    computed_at                  TEXT NOT NULL,
    inverter_sn                  TEXT NOT NULL DEFAULT '2232005016',
    bank_epoch                   TEXT NOT NULL REFERENCES bank_epoch (epoch),
    target_cutoff_soc            REAL,
    virtual_soc_1530             REAL,
    virtual_soc_end_of_day       REAL,
    last_calibration_drift_pct   REAL,
    last_calibration_event       INTEGER CHECK (last_calibration_event IN (0, 1)),
    UNIQUE (computed_at, execution_pass)
);
CREATE VIEW IF NOT EXISTS v_virtual_state_latest AS
SELECT s.* FROM virtual_battery_state s
JOIN (SELECT MAX(state_id) AS state_id FROM virtual_battery_state) m USING (state_id);

-- 4. Stage 1 gate record (replaces logs/luxpower_optimizer_trial.csv).
CREATE TABLE IF NOT EXISTS trial_log (
    operating_day              TEXT PRIMARY KEY
                               CHECK (operating_day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    logged_at                  TEXT,                -- write time, not the day end; backfills happen
    inverter_sn               TEXT NOT NULL DEFAULT '2232005016',
    bank_epoch                 TEXT NOT NULL REFERENCES bank_epoch (epoch),
    expected_solar_kwh         REAL,
    actual_solar_kwh           REAL,
    solar_err_pct              REAL,
    expected_soc_1530          REAL,
    actual_soc_1530            REAL,
    soc_err_pts                REAL,
    expected_export_kwh        REAL,
    actual_export_kwh_peak     REAL,
    export_err_pct             REAL,
    actual_export_total_kwh    REAL,
    export_outside_peak_kwh    REAL,
    expected_savings_gbp       REAL,
    actual_cash_gbp            REAL,
    cash_err_gbp               REAL,
    peak_import_kwh            REAL,
    min_soc_evening            REAL,
    floor_breach               INTEGER CHECK (floor_breach IN (0, 1)),
    ac_charge_action_expected  TEXT,
    forecast_ok                INTEGER CHECK (forecast_ok IN (0, 1)),
    forecast_parser_version    TEXT,
    stage1_gate                TEXT,
    notes                      TEXT,
    data_quality               TEXT,
    soc_liveness               TEXT
) WITHOUT ROWID;

-- 5. Inverter write audit (replaces logs/luxpower_write_audit.log).
--    No UNIQUE key on purpose: an audit line that cannot be stored is a lost
--    safety record, and duplicates are evidence, not noise.
CREATE TABLE IF NOT EXISTS write_audit (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp     TEXT NOT NULL,
    inverter_sn   TEXT,                        -- NULL on aggregate/verification lines
    action        TEXT NOT NULL,
    parameter     TEXT,                        -- NULL on aggregate/verification lines
    value_written TEXT,                        -- TEXT: "00", "16:00", "69" all occur
    value_before  TEXT,
    value_after   TEXT,
    read_back     TEXT,
    http_status   INTEGER,                     -- log key is "http"
    response_json TEXT,
    success_flag  INTEGER CHECK (success_flag IN (0, 1)),
    raw_json      TEXT NOT NULL,               -- the original line, verbatim
    extra_json    TEXT,                        -- shape-specific keys (changed, propagated, ...)
    source_file   TEXT
);
CREATE INDEX IF NOT EXISTS idx_write_audit_param ON write_audit (parameter, timestamp);
CREATE INDEX IF NOT EXISTS idx_write_audit_time ON write_audit (timestamp);
CREATE INDEX IF NOT EXISTS idx_write_audit_action ON write_audit (action, timestamp);

CREATE TABLE IF NOT EXISTS settings_snapshot (
    snapshot_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    taken_at      TEXT NOT NULL,
    inverter_sn   TEXT NOT NULL,
    reason        TEXT NOT NULL,
    settings_json TEXT NOT NULL,
    UNIQUE (taken_at, inverter_sn, reason)
);

-- 6. Forecast curves. curve_kind separates raw from calibrated so both survive;
--    model_source separates Forecast.Solar from Open-Meteo for the P-60 comparison.
CREATE TABLE IF NOT EXISTS solar_forecast_history (
    forecast_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    generated_at  TEXT NOT NULL,
    operating_day TEXT NOT NULL CHECK (operating_day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    target_ts     TEXT NOT NULL,              -- full UTC stamp: the curve spans 02:00->01:59
    plane_group   TEXT NOT NULL,
    model_source  TEXT NOT NULL,
    model_version TEXT,
    parser_version TEXT,
    curve_kind    TEXT NOT NULL DEFAULT 'calibrated'
                  CHECK (curve_kind IN ('raw', 'calibrated')),
    forecast_kwh  REAL NOT NULL,
    UNIQUE (generated_at, operating_day, target_ts, plane_group, model_source, curve_kind)
);
CREATE INDEX IF NOT EXISTS idx_forecast_curve ON solar_forecast_history (operating_day, plane_group, model_source, target_ts);

-- Plane geometry, so a curve stays reproducible after a config change.
CREATE TABLE IF NOT EXISTS forecast_plane (
    entry_id        TEXT PRIMARY KEY,
    label           TEXT,
    azimuth         REAL,
    declination     REAL,
    modules_power_w REAL,
    damping_morning REAL,
    damping_evening REAL,
    inverter_size   TEXT,
    first_seen_at   TEXT,
    last_seen_at    TEXT
);

CREATE TABLE IF NOT EXISTS forecast_group_fit (
    fitted_at       TEXT NOT NULL,
    operating_day   TEXT NOT NULL CHECK (operating_day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    plane_group     TEXT NOT NULL,
    inverter_sn     TEXT NOT NULL DEFAULT '2232005016',
    scale_factor    REAL NOT NULL,
    cap_w           INTEGER,
    entries_json    TEXT,
    fit_window_days INTEGER,
    UNIQUE (operating_day, plane_group)
);

CREATE TABLE IF NOT EXISTS forecast_scoring (
    scored_at     TEXT NOT NULL,
    operating_day TEXT NOT NULL CHECK (operating_day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    plane_group   TEXT NOT NULL,
    model_source  TEXT NOT NULL,
    model_version TEXT NOT NULL DEFAULT '',      -- '' not NULL: NULLs are distinct in a UNIQUE key
    error_pct     REAL,
    bias_ratio    REAL,
    morning_mae   REAL,
    evening_mae   REAL,
    mae_w         REAL,
    hours_scored  INTEGER,
    ghi_kwh_m2    REAL,
    k_used        REAL,
    days_in_fit   INTEGER,
    UNIQUE (operating_day, plane_group, model_source, model_version)
);

-- 7. Telemetry. sample_source is part of the key so the 2-min sampler and a
--    pass-time drift row can share a second without one deleting the other.
CREATE TABLE IF NOT EXISTS solar_yield_history (
    timestamp   TEXT NOT NULL,
    sample_source TEXT NOT NULL DEFAULT 'ha_history',
    operating_day TEXT NOT NULL,
    inverter_sn TEXT NOT NULL DEFAULT '2232005016',
    yield_kwh   REAL NOT NULL,
    held_sample_seconds INTEGER DEFAULT 0,
    is_held     INTEGER CHECK (is_held IN (0, 1)),
    data_quality TEXT,
    PRIMARY KEY (timestamp, sample_source)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_yield_day ON solar_yield_history (operating_day, timestamp);

CREATE TABLE IF NOT EXISTS power_usage_history (
    timestamp   TEXT NOT NULL,
    sample_source TEXT NOT NULL DEFAULT 'ha_history',
    operating_day TEXT NOT NULL CHECK (operating_day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    consumption_kwh REAL NOT NULL,
    spike_filtered INTEGER CHECK (spike_filtered IN (0, 1)),
    data_quality TEXT,
    PRIMARY KEY (timestamp, sample_source)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_usage_day ON power_usage_history (operating_day, timestamp);

CREATE TABLE IF NOT EXISTS soc_history (
    timestamp        TEXT NOT NULL,
    sample_source    TEXT NOT NULL DEFAULT 'ha_sync',
    operating_day    TEXT NOT NULL
                     CHECK (operating_day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    execution_pass   TEXT,
    run_id           INTEGER REFERENCES optimizer_history (run_id) ON DELETE SET NULL,
    inverter_sn      TEXT NOT NULL DEFAULT '2232005016',
    bank_epoch       TEXT NOT NULL REFERENCES bank_epoch (epoch),
    physical_soc     REAL NOT NULL,
    virtual_soc      REAL,
    drift_pct        REAL,
    calibration_triggered INTEGER CHECK (calibration_triggered IN (0, 1)),
    is_held          INTEGER CHECK (is_held IN (0, 1)),   -- NULL = unknown, never 0 by default
    fresh_seconds    INTEGER,
    data_quality     TEXT,
    PRIMARY KEY (timestamp, sample_source)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_soc_day ON soc_history (operating_day, timestamp);

-- 8. State machines. One row each, keyed by source, so a reader gets the current
--    state without a scan and a tick does not append a row per 2 minutes.
CREATE TABLE IF NOT EXISTS sync_state (
    source                TEXT PRIMARY KEY,
    updated_at            TEXT NOT NULL,
    consecutive_rejections INTEGER DEFAULT 0,
    last_good_at          TEXT,
    last_good_soc         REAL,
    last_rejected_at      TEXT,
    alert_sent            INTEGER CHECK (alert_sent IN (0, 1)),
    last_attempts         INTEGER,
    last_reason           TEXT
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS heartbeat_alert_state (
    condition_key TEXT PRIMARY KEY,
    alerted_at    TEXT NOT NULL,
    resolved_at   TEXT,
    meta_json     TEXT
) WITHOUT ROWID;

-- 9. Migration bookkeeping: one row per ETL run, so a silent partial import is
--    visible after the fact instead of inferred from a row count.
CREATE TABLE IF NOT EXISTS migration_run (
    migration_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at       TEXT NOT NULL,
    tool_version TEXT NOT NULL,
    source_path  TEXT NOT NULL,
    source_rows  INTEGER NOT NULL,
    stored_rows  INTEGER NOT NULL,
    lost_rows    INTEGER NOT NULL,
    status       TEXT NOT NULL,
    detail_json  TEXT
);

-- 10. CSV compatibility views. Column order matches the guarded headers exactly
--     (luxpower_common.HISTORY_CSV_FIELDS, 20 columns) and booleans render as the
--     'True'/'False' text the CSVs carry, so a dump is comparable with the source.
CREATE VIEW IF NOT EXISTS v_optimizer_history_csv AS
SELECT
    timestamp,
    execution_pass,
    physical_soc,
    virtual_soc,
    solar_forecast_today_kwh,
    target_cutoff_soc,
    ac_charge_action,
    exportable_surplus_kwh,
    export_target_watts,
    CASE arbitrage_viable WHEN 1 THEN 'True' WHEN 0 THEN 'False' END AS arbitrage_viable,
    estimated_savings_gbp,
    status,
    soc_drift_percent,
    CASE calibration_event WHEN 1 THEN 'True' WHEN 0 THEN 'False' END AS calibration_event,
    forecast_parser_version,
    anchor_soc,
    anchor_source,
    solar_calibration_factor,
    calibration_days,
    CASE feasible WHEN 1 THEN 'True' WHEN 0 THEN 'False' END AS feasible
FROM optimizer_history
ORDER BY timestamp;

CREATE VIEW IF NOT EXISTS v_trial_csv AS
SELECT
    operating_day,
    logged_at,
    expected_solar_kwh,
    actual_solar_kwh,
    solar_err_pct,
    expected_soc_1530,
    actual_soc_1530,
    soc_err_pts,
    expected_export_kwh,
    actual_export_kwh_peak,
    export_err_pct,
    actual_export_total_kwh,
    export_outside_peak_kwh,
    expected_savings_gbp,
    actual_cash_gbp,
    cash_err_gbp,
    peak_import_kwh,
    min_soc_evening,
    CASE floor_breach WHEN 1 THEN 'True' WHEN 0 THEN 'False' END AS floor_breach,
    ac_charge_action_expected,
    CASE forecast_ok WHEN 1 THEN 'True' WHEN 0 THEN 'False' END AS forecast_ok,
    forecast_parser_version,
    stage1_gate,
    notes,
    data_quality,
    soc_liveness
FROM trial_log
ORDER BY operating_day;
