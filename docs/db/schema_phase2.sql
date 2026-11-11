-- P-64 phase 2: the forecast and shadow artifacts. Additive only.
-- Generated from the live headers; types are the narrowest that hold every
-- non-empty value in the file, so nothing is coerced and nothing is lost.
PRAGMA user_version = 3;

CREATE TABLE IF NOT EXISTS forecast_planes_capture (
    captured_at TEXT,
    operating_day TEXT,
    entry_id TEXT,
    label TEXT,
    azimuth INTEGER,
    declination INTEGER,
    modules_power INTEGER,
    damping_morning REAL,
    damping_evening REAL,
    inverter_size INTEGER,
    forecast_kwh REAL,
    hours INTEGER,
    hourly_wh_json TEXT,
    UNIQUE(captured_at, entry_id)
);
CREATE VIEW IF NOT EXISTS v_forecast_planes_capture_csv AS
    SELECT COALESCE(captured_at, '') AS captured_at,
       COALESCE(operating_day, '') AS operating_day,
       COALESCE(entry_id, '') AS entry_id,
       COALESCE(label, '') AS label,
       COALESCE(CAST(azimuth AS TEXT), '') AS azimuth,
       COALESCE(CAST(declination AS TEXT), '') AS declination,
       COALESCE(CAST(modules_power AS TEXT), '') AS modules_power,
       COALESCE(CAST(damping_morning AS TEXT), '') AS damping_morning,
       COALESCE(CAST(damping_evening AS TEXT), '') AS damping_evening,
       COALESCE(CAST(inverter_size AS TEXT), '') AS inverter_size,
       COALESCE(CAST(forecast_kwh AS TEXT), '') AS forecast_kwh,
       COALESCE(CAST(hours AS TEXT), '') AS hours,
       COALESCE(hourly_wh_json, '') AS hourly_wh_json
    FROM forecast_planes_capture;

CREATE TABLE IF NOT EXISTS forecast_planes_scores (
    scored_at TEXT,
    operating_day TEXT,
    entry_id TEXT,
    label TEXT,
    forecast_kwh REAL,
    actual_kwh REAL,
    error_pct REAL,
    bias_ratio REAL,
    morning_forecast_kwh REAL,
    morning_actual_kwh REAL,
    evening_forecast_kwh REAL,
    evening_actual_kwh REAL,
    mae_w REAL,
    hours_scored INTEGER,
    UNIQUE(scored_at, entry_id)
);
CREATE VIEW IF NOT EXISTS v_forecast_planes_scores_csv AS
    SELECT COALESCE(scored_at, '') AS scored_at,
       COALESCE(operating_day, '') AS operating_day,
       COALESCE(entry_id, '') AS entry_id,
       COALESCE(label, '') AS label,
       COALESCE(CAST(forecast_kwh AS TEXT), '') AS forecast_kwh,
       COALESCE(CAST(actual_kwh AS TEXT), '') AS actual_kwh,
       COALESCE(CAST(error_pct AS TEXT), '') AS error_pct,
       COALESCE(CAST(bias_ratio AS TEXT), '') AS bias_ratio,
       COALESCE(CAST(morning_forecast_kwh AS TEXT), '') AS morning_forecast_kwh,
       COALESCE(CAST(morning_actual_kwh AS TEXT), '') AS morning_actual_kwh,
       COALESCE(CAST(evening_forecast_kwh AS TEXT), '') AS evening_forecast_kwh,
       COALESCE(CAST(evening_actual_kwh AS TEXT), '') AS evening_actual_kwh,
       COALESCE(CAST(mae_w AS TEXT), '') AS mae_w,
       COALESCE(CAST(hours_scored AS TEXT), '') AS hours_scored
    FROM forecast_planes_scores;

CREATE TABLE IF NOT EXISTS forecast_alt_scores (
    scored_at TEXT,
    operating_day TEXT,
    ghi_kwh_m2 REAL,
    k_used REAL,
    days_in_fit INTEGER,
    forecast_kwh REAL,
    actual_kwh REAL,
    error_pct REAL,
    UNIQUE(scored_at, operating_day)
);
CREATE VIEW IF NOT EXISTS v_forecast_alt_scores_csv AS
    SELECT COALESCE(scored_at, '') AS scored_at,
       COALESCE(operating_day, '') AS operating_day,
       COALESCE(CAST(ghi_kwh_m2 AS TEXT), '') AS ghi_kwh_m2,
       COALESCE(CAST(k_used AS TEXT), '') AS k_used,
       COALESCE(CAST(days_in_fit AS TEXT), '') AS days_in_fit,
       COALESCE(CAST(forecast_kwh AS TEXT), '') AS forecast_kwh,
       COALESCE(CAST(actual_kwh AS TEXT), '') AS actual_kwh,
       COALESCE(CAST(error_pct AS TEXT), '') AS error_pct
    FROM forecast_alt_scores;

CREATE TABLE IF NOT EXISTS forecast_live_shadow_capture (
    captured_at TEXT,
    operating_day TEXT,
    model_version TEXT,
    forecast_parser_version INTEGER,
    code_version TEXT,
    forecast_group_name TEXT,
    forecast_group_scale REAL,
    forecast_group_cap_w REAL,
    forecast_group_entries_json TEXT,
    v3_calibration_factor REAL,
    v3_calibration_days INTEGER,
    v3_calibration_source TEXT,
    ghi_kwh_m2 REAL,
    k_used TEXT,
    fit_days INTEGER,
    ghi_curve_json TEXT,
    openmeteo_pv_curve_json TEXT,
    forecast_solar_raw_curve_json TEXT,
    forecast_solar_curve_json TEXT,
    notes TEXT,
    UNIQUE(captured_at, operating_day)
);
CREATE VIEW IF NOT EXISTS v_forecast_live_shadow_capture_csv AS
    SELECT COALESCE(captured_at, '') AS captured_at,
       COALESCE(operating_day, '') AS operating_day,
       COALESCE(model_version, '') AS model_version,
       COALESCE(CAST(forecast_parser_version AS TEXT), '') AS forecast_parser_version,
       COALESCE(code_version, '') AS code_version,
       COALESCE(forecast_group_name, '') AS forecast_group_name,
       COALESCE(CAST(forecast_group_scale AS TEXT), '') AS forecast_group_scale,
       COALESCE(CAST(forecast_group_cap_w AS TEXT), '') AS forecast_group_cap_w,
       COALESCE(forecast_group_entries_json, '') AS forecast_group_entries_json,
       COALESCE(CAST(v3_calibration_factor AS TEXT), '') AS v3_calibration_factor,
       COALESCE(CAST(v3_calibration_days AS TEXT), '') AS v3_calibration_days,
       COALESCE(v3_calibration_source, '') AS v3_calibration_source,
       COALESCE(CAST(ghi_kwh_m2 AS TEXT), '') AS ghi_kwh_m2,
       COALESCE(k_used, '') AS k_used,
       COALESCE(CAST(fit_days AS TEXT), '') AS fit_days,
       COALESCE(ghi_curve_json, '') AS ghi_curve_json,
       COALESCE(openmeteo_pv_curve_json, '') AS openmeteo_pv_curve_json,
       COALESCE(forecast_solar_raw_curve_json, '') AS forecast_solar_raw_curve_json,
       COALESCE(forecast_solar_curve_json, '') AS forecast_solar_curve_json,
       COALESCE(notes, '') AS notes
    FROM forecast_live_shadow_capture;

CREATE TABLE IF NOT EXISTS forecast_live_shadow_score (
    scored_at TEXT,
    operating_day TEXT,
    data_quality TEXT,
    model_version TEXT,
    forecast_parser_version INTEGER,
    code_version TEXT,
    actual_kwh REAL,
    actual_coverage_hours INTEGER,
    max_sample_gap_seconds REAL,
    ghi_kwh_m2 REAL,
    openmeteo_valid TEXT,
    k_used TEXT,
    fit_days INTEGER,
    forecast_group_name TEXT,
    v3_calibration_factor REAL,
    v3_calibration_days INTEGER,
    v3_calibration_source TEXT,
    forecast_solar_raw_kwh REAL,
    forecast_solar_raw_error_pct REAL,
    forecast_solar_kwh REAL,
    forecast_solar_error_pct REAL,
    forecast_solar_hourly_mae_w REAL,
    openmeteo_kwh TEXT,
    openmeteo_error_pct TEXT,
    openmeteo_hourly_mae_w TEXT,
    notes TEXT,
    UNIQUE(scored_at, operating_day)
);
CREATE VIEW IF NOT EXISTS v_forecast_live_shadow_score_csv AS
    SELECT COALESCE(scored_at, '') AS scored_at,
       COALESCE(operating_day, '') AS operating_day,
       COALESCE(data_quality, '') AS data_quality,
       COALESCE(model_version, '') AS model_version,
       COALESCE(CAST(forecast_parser_version AS TEXT), '') AS forecast_parser_version,
       COALESCE(code_version, '') AS code_version,
       COALESCE(CAST(actual_kwh AS TEXT), '') AS actual_kwh,
       COALESCE(CAST(actual_coverage_hours AS TEXT), '') AS actual_coverage_hours,
       COALESCE(CAST(max_sample_gap_seconds AS TEXT), '') AS max_sample_gap_seconds,
       COALESCE(CAST(ghi_kwh_m2 AS TEXT), '') AS ghi_kwh_m2,
       COALESCE(openmeteo_valid, '') AS openmeteo_valid,
       COALESCE(k_used, '') AS k_used,
       COALESCE(CAST(fit_days AS TEXT), '') AS fit_days,
       COALESCE(forecast_group_name, '') AS forecast_group_name,
       COALESCE(CAST(v3_calibration_factor AS TEXT), '') AS v3_calibration_factor,
       COALESCE(CAST(v3_calibration_days AS TEXT), '') AS v3_calibration_days,
       COALESCE(v3_calibration_source, '') AS v3_calibration_source,
       COALESCE(CAST(forecast_solar_raw_kwh AS TEXT), '') AS forecast_solar_raw_kwh,
       COALESCE(CAST(forecast_solar_raw_error_pct AS TEXT), '') AS forecast_solar_raw_error_pct,
       COALESCE(CAST(forecast_solar_kwh AS TEXT), '') AS forecast_solar_kwh,
       COALESCE(CAST(forecast_solar_error_pct AS TEXT), '') AS forecast_solar_error_pct,
       COALESCE(CAST(forecast_solar_hourly_mae_w AS TEXT), '') AS forecast_solar_hourly_mae_w,
       COALESCE(openmeteo_kwh, '') AS openmeteo_kwh,
       COALESCE(openmeteo_error_pct, '') AS openmeteo_error_pct,
       COALESCE(openmeteo_hourly_mae_w, '') AS openmeteo_hourly_mae_w,
       COALESCE(notes, '') AS notes
    FROM forecast_live_shadow_score;

CREATE TABLE IF NOT EXISTS luxpower_shadow_capture (
    captured_at TEXT,
    operating_day TEXT,
    data_quality TEXT,
    forecast_parser_version INTEGER,
    code_version TEXT,
    solar_forecast_kwh REAL,
    forecast_hours INTEGER,
    notes TEXT,
    UNIQUE(captured_at, operating_day)
);
CREATE VIEW IF NOT EXISTS v_luxpower_shadow_capture_csv AS
    SELECT COALESCE(captured_at, '') AS captured_at,
       COALESCE(operating_day, '') AS operating_day,
       COALESCE(data_quality, '') AS data_quality,
       COALESCE(CAST(forecast_parser_version AS TEXT), '') AS forecast_parser_version,
       COALESCE(code_version, '') AS code_version,
       COALESCE(CAST(solar_forecast_kwh AS TEXT), '') AS solar_forecast_kwh,
       COALESCE(CAST(forecast_hours AS TEXT), '') AS forecast_hours,
       COALESCE(notes, '') AS notes
    FROM luxpower_shadow_capture;

CREATE TABLE IF NOT EXISTS luxpower_shadow_score (
    computed_at TEXT,
    operating_day TEXT,
    data_quality TEXT,
    forecast_parser_version INTEGER,
    code_version TEXT,
    solar_forecast_kwh REAL,
    solar_actual_kwh REAL,
    solar_error_pct REAL,
    held_sample_seconds REAL,
    soc_at_1530 TEXT,
    expected_export_kwh TEXT,
    realised_cash_gbp TEXT,
    notes TEXT,
    UNIQUE(computed_at, operating_day)
);
CREATE VIEW IF NOT EXISTS v_luxpower_shadow_score_csv AS
    SELECT COALESCE(computed_at, '') AS computed_at,
       COALESCE(operating_day, '') AS operating_day,
       COALESCE(data_quality, '') AS data_quality,
       COALESCE(CAST(forecast_parser_version AS TEXT), '') AS forecast_parser_version,
       COALESCE(code_version, '') AS code_version,
       COALESCE(CAST(solar_forecast_kwh AS TEXT), '') AS solar_forecast_kwh,
       COALESCE(CAST(solar_actual_kwh AS TEXT), '') AS solar_actual_kwh,
       COALESCE(CAST(solar_error_pct AS TEXT), '') AS solar_error_pct,
       COALESCE(CAST(held_sample_seconds AS TEXT), '') AS held_sample_seconds,
       COALESCE(soc_at_1530, '') AS soc_at_1530,
       COALESCE(expected_export_kwh, '') AS expected_export_kwh,
       COALESCE(realised_cash_gbp, '') AS realised_cash_gbp,
       COALESCE(notes, '') AS notes
    FROM luxpower_shadow_score;

