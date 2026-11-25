-- Schema v5: floor-aware grading view (v_trial_grading) without altering v_trial_csv.
--
-- Why a separate view: `v_trial_csv` is a published 26-column read contract and
-- must stay unchanged so position-based readers do not break. The v5 columns
-- therefore never reach `v_trial_csv`, leaving nightly reviews showing only
-- `export_err_pct` (which read -41 % to -67 % while the inverter obeyed the
-- commanded floor). `v_trial_grading` places the raw plan figures and the
-- floor-aware effective figures side by side so a reader sees both the plan's
-- optimism and the corrected expectation without choosing.
--
-- Additive only: historical rows keep NULL, which means "unknown / no
-- expectation recorded" rather than 0.0.
--
-- The ADD COLUMN statements for the four v5 columns
-- (`trial_log.expected_export_effective_kwh`, `trial_log.export_err_effective_pct`,
-- `post_analysis.expected_gbp_effective`, and
-- `optimizer_history.forced_discharge_reserve_soc`) are performed by
-- `db.migrate_v5` because SQLite has no ADD COLUMN IF NOT EXISTS. This file
-- carries only the idempotent view definition, executed unconditionally by
-- `db.ensure_schema` so stores already at v5 receive and refresh the view.

DROP VIEW IF EXISTS v_trial_grading;

CREATE VIEW v_trial_grading AS
SELECT
    operating_day,
    data_quality,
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
