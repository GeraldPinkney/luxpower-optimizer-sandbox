-- Schema v4: optimizer_history gains the digital twin's own 15:30 prediction.
--
-- Why a separate column: `virtual_soc` on the history row was being read by the
-- trial harness as "the twin's 15:30 prediction", but the writer stored the 05:00
-- cutoff target (dry run) or the 02:00 measured SoC (live) in it. Overloading the
-- column again would repeat that ambiguity, so the twin's prediction gets its own
-- field and `virtual_soc` keeps its original meaning.
--
-- Additive only: historical rows keep NULL. The trial log treats NULL as "no
-- expectation recorded" and must not score the day, rather than reading 0%.
--
-- The ADD COLUMN is performed by luxpower.store.migrations.migrate_v4 (SQLite has no
-- "add column if not exists"); this file carries the idempotent view definition,
-- which has to be recreated to expose the new column.

DROP VIEW IF EXISTS v_optimizer_history_csv;

CREATE VIEW v_optimizer_history_csv AS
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
    CASE feasible WHEN 1 THEN 'True' WHEN 0 THEN 'False' END AS feasible,
    expected_soc_1530
FROM optimizer_history
ORDER BY timestamp;

CREATE TABLE IF NOT EXISTS post_analysis (
    day                TEXT PRIMARY KEY,
    expected_solar_kwh REAL,
    actual_solar_kwh   REAL,
    delta_solar_kwh    REAL,
    expected_load_kwh  REAL,
    actual_load_kwh    REAL,
    delta_load_kwh     REAL,
    expected_soc_pct   REAL,
    actual_soc_pct     REAL,
    delta_soc_pct      REAL,
    expected_gbp       REAL,
    realized_gbp       REAL,
    realization_ratio  REAL,
    data_quality       TEXT,
    updated_at         TEXT
);

