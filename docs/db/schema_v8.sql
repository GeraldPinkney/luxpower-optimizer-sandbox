-- Schema v8: Option A full operating-day bill-delta cash metric (#123).
--
-- Why `v_trial_grading` (never `v_trial_csv` or `v_optimizer_history_csv`):
-- `v_trial_csv` (26 columns) and `v_optimizer_history_csv` (21 columns) are
-- frozen published read contracts. Additive bill-delta columns added to
-- `optimizer_history`, `trial_log`, and `post_analysis` are exposed on the
-- base tables and `v_trial_grading` while leaving both CSV views untouched.
--
-- The ADD COLUMN statements (`optimizer_history.expected_bill_delta_gbp`;
-- `trial_log.{expected_bill_delta_gbp, actual_bill_gbp, baseline_bill_gbp, bill_delta_gbp}`;
-- `post_analysis.{expected_bill_delta_gbp, actual_bill_gbp, baseline_bill_gbp, bill_delta_gbp}`)
-- are performed by `luxpower.store.migrations.migrate_v8` because SQLite has no
-- ADD COLUMN IF NOT EXISTS. This file carries only the idempotent view refresh.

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
    expected_bill_delta_gbp,
    actual_bill_gbp,
    baseline_bill_gbp,
    bill_delta_gbp,
    actual_cash_gbp,
    cash_err_gbp,
    expected_soc_1530,
    actual_soc_1530,
    soc_err_pts,
    notes
FROM trial_log
ORDER BY operating_day;
