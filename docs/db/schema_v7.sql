-- Schema v7: consolidated grading-version, raw-solar-calibration, and load-profile provenance (#55, #121, #75).
--
-- Why `v_trial_grading` (never `v_trial_csv`): `v_trial_csv` is a frozen 26-column
-- published read contract (`docs/db/schema_v5.sql`). New columns added to `trial_log`
-- (`expected_solar_raw_kwh`, `grading_version`) are exposed exclusively via `trial_log`
-- and `v_trial_grading`, leaving `v_trial_csv` untouched.
--
-- The ADD COLUMN statements (`trial_log.expected_solar_raw_kwh`,
-- `trial_log.grading_version`, and `optimizer_history.load_profile_source`) plus the
-- one-time `grading_version = 1` backfill on pre-v7 rows are performed by
-- `luxpower.store.migrations.migrate_v7` because SQLite has no ADD COLUMN IF NOT EXISTS.
-- This file carries only the idempotent view definition, executed unconditionally by
-- `ensure_schema` so already-v7 stores always refresh `v_trial_grading`.

DROP VIEW IF EXISTS v_trial_grading;

CREATE VIEW v_trial_grading AS
SELECT
    operating_day,
    bank_epoch,
    data_quality,
    forecast_parser_version,
    grading_version,
    expected_solar_kwh,
    expected_solar_raw_kwh,
    actual_solar_kwh,
    solar_err_pct,
    expected_export_kwh,
    expected_export_effective_kwh,
    actual_export_kwh_peak,
    export_err_pct,
    export_err_effective_pct,
    expected_savings_gbp,
    actual_cash_gbp,
    cash_err_gbp,
    expected_soc_1530,
    actual_soc_1530,
    soc_err_pts,
    notes
FROM trial_log
ORDER BY operating_day;
