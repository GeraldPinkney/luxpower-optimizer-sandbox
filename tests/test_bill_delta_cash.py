"""Comprehensive tests for Issue #123: Option A full bill-delta cash metric,
Octopus Flux 6-band GSP _H rates, PASS_2 DC/AC arbitrage alignment, Schema v8,
and GRADING_VERSION = 3 cohort isolation.
"""

from __future__ import annotations

import datetime
import os

import pytest

from luxpower import common as lpc
from luxpower import db as ldb
from luxpower import optimizer as lpo
from luxpower import planner
from luxpower import post_analysis as pa
from luxpower import trial_log as tl

UTC = datetime.UTC
LONDON = lpc.LONDON_TZ


# ---------------------------------------------------------------------------
# 1. Octopus Flux 6-band tariff table (GSP _H, Southern England)
# ---------------------------------------------------------------------------

EXPECTED_PRE = {
    "import_offpeak_p": 14.608,
    "import_day_p": 24.337,
    "import_peak_p": 34.076,
    "export_offpeak_p": 4.744,
    "export_day_p": 10.078,
    "export_peak_p": 29.005,
}
EXPECTED_POST = {
    "import_offpeak_p": 16.088,
    "import_day_p": 26.645,
    "import_peak_p": 37.203,
    "export_offpeak_p": 4.696,
    "export_day_p": 11.060,
    "export_peak_p": 30.164,
}


def test_flux_schedule_has_all_six_bands_and_matches_across_common_and_planner():
    assert lpc.FLUX_SCHEDULE["PRE_OCT_19_2026"] == EXPECTED_PRE
    assert lpc.FLUX_SCHEDULE["POST_OCT_19_2026"] == EXPECTED_POST
    assert planner.OCTOPUS_FLUX_SCHEDULE == lpc.FLUX_SCHEDULE


def test_resolve_tariffs_and_env_overrides_all_six_bands(monkeypatch):
    pre = planner.resolve_tariffs(datetime.date(2026, 10, 18))
    assert pre["schedule_tier"] == "PRE_OCT_19_2026"
    for k, v in EXPECTED_PRE.items():
        assert pre[k] == v

    post = planner.resolve_tariffs(datetime.date(2026, 10, 19))
    assert post["schedule_tier"] == "POST_OCT_19_2026"
    for k, v in EXPECTED_POST.items():
        assert post[k] == v

    monkeypatch.setenv("IMPORT_TARIFF_OFFPEAK_P", "15.1")
    monkeypatch.setenv("IMPORT_TARIFF_DAY_P", "25.2")
    monkeypatch.setenv("IMPORT_TARIFF_PEAK_P", "35.3")
    monkeypatch.setenv("EXPORT_TARIFF_OFFPEAK_P", "5.4")
    monkeypatch.setenv("EXPORT_TARIFF_DAY_P", "12.5")
    monkeypatch.setenv("EXPORT_TARIFF_PEAK_P", "31.6")
    live = lpo.get_live_tariffs(today=datetime.date(2026, 10, 20))
    assert live["import_offpeak_p"] == 15.1
    assert live["import_day_p"] == 25.2
    assert live["import_peak_p"] == 35.3
    assert live["export_offpeak_p"] == 5.4
    assert live["export_day_p"] == 12.5
    assert live["export_peak_p"] == 31.6


def test_flux_rates_for_hour_covers_all_24_hours_consistently():
    tariffs = EXPECTED_POST
    for h in range(24):
        c_rates = lpc.flux_rates_for_hour(h, tariffs)
        p_rates = planner.flux_rates_for_hour(h, tariffs)
        assert c_rates == p_rates
        if 2 <= h < 5:
            assert c_rates == (tariffs["import_offpeak_p"], tariffs["export_offpeak_p"])
        elif 16 <= h < 19:
            assert c_rates == (tariffs["import_peak_p"], tariffs["export_peak_p"])
        else:
            assert c_rates == (tariffs["import_day_p"], tariffs["export_day_p"])


# ---------------------------------------------------------------------------
# 2. PASS_2 arbitrage_savings_gbp DC/AC alignment
# ---------------------------------------------------------------------------


def test_pass2_arbitrage_savings_uses_ac_side_charge_units_matching_expected_arbitrage():
    day = datetime.date(2026, 10, 15)  # pre-Oct 19
    ts = datetime.datetime(2026, 10, 15, 15, 30, tzinfo=LONDON).isoformat()
    ctx = {
        "mode": "PASS_2_EVENING",
        "dry_run": True,
        "operating_day": day,
        "timestamp": ts,
        "code_version": "test",
        "physical_soc": 92.0,
        "virtual_state": {
            "virtual_soc_1530": 90.0,
            "last_update": datetime.datetime(2026, 10, 15, 2, 0, tzinfo=LONDON).isoformat(),
        },
        "previous_virtual_end_of_day": 30.0,
        **EXPECTED_PRE,
        "load_profile": {h: 0.3 for h in range(24)},
        "load_profile_source": "ha_history",
        "solar_forecast": {h: 0.0 for h in range(24)},
        "forecast_detail": {"entries": {}},
        "raw_forecast_kwh": 0.0,
        "solar_factor": 1.0,
        "calibration_days": 0,
        "calibration_source": "insufficient_days",
        "total_solar_today": 0.0,
        "min_buffer_kwh": 2.0,
        "forced_discharge_reserve": 50.0,
    }
    outcome = planner.plan_pass2(ctx, forecast_parser_version=3, allowlist=())
    exportable_dc = outcome.record["exportable_surplus_kwh"]
    assert exportable_dc > 3.0

    # PASS_2 must convert battery-side DC exportable_kwh -> grid-side AC (exportable / ETA_CHARGE)
    # before calling arbitrage_savings_gbp, aligning with PASS_1 and expected_arbitrage_cash_gbp.
    expected_ac_arb = planner.arbitrage_savings_gbp(
        exportable_dc / planner.ETA_CHARGE,
        EXPECTED_PRE["export_peak_p"],
        EXPECTED_PRE["import_offpeak_p"],
    )
    naive_dc_arb = planner.arbitrage_savings_gbp(
        exportable_dc,
        EXPECTED_PRE["export_peak_p"],
        EXPECTED_PRE["import_offpeak_p"],
    )
    assert expected_ac_arb > naive_dc_arb
    assert outcome.record["estimated_savings_gbp"] == expected_ac_arb

    # Exact identity with trial_log.expected_arbitrage_cash_gbp when delivered AC = exportable_dc * ETA_DISCHARGE.
    delivered_ac = round(exportable_dc * planner.ETA_DISCHARGE, 3)
    raw_gbp, eff_gbp = tl.expected_arbitrage_cash_gbp(None, outcome.record, delivered_ac, EXPECTED_PRE)
    assert raw_gbp == expected_ac_arb
    assert eff_gbp == pytest.approx(expected_ac_arb, abs=0.01)


# ---------------------------------------------------------------------------
# 3. Observed Option A operating-day bill-delta (including DST & edge cases)
# ---------------------------------------------------------------------------


def _hourly_series(
    day: datetime.date, watts_by_hour: dict[int, float], *, extra_next_day_hours: dict[int, float] | None = None
):
    """Build HA-style W samples starting at 00:00 D through 02:00 D+1."""
    start, _ = lpc.window_bounds(day, 0, 24, tz=LONDON)
    _, end = lpc.window_bounds(day, lpc.DAY_START_HOUR, lpc.DAY_START_HOUR + 24, tz=LONDON)
    cur = start.astimezone(UTC)
    stop = end.astimezone(UTC)
    samples = []
    while cur < stop:
        loc = cur.astimezone(LONDON)
        if loc.date() > day and extra_next_day_hours and loc.hour in extra_next_day_hours:
            w = extra_next_day_hours[loc.hour]
        else:
            w = watts_by_hour.get(loc.hour, 0.0)
        samples.append((cur, float(w)))
        cur += datetime.timedelta(hours=1)
    return samples


def test_observed_bill_delta_zero_when_no_battery_activity():
    """When grid import/export exactly matches solar-only net load every hour, bill_delta == 0.0."""
    day = datetime.date(2026, 11, 10)
    solar_w = {10: 2000.0, 11: 2000.0, 12: 2000.0}
    load_w = {h: 500.0 for h in range(24)}
    imp_w = {h: max(0.0, load_w[h] - solar_w.get(h, 0.0)) for h in range(24)}
    exp_w = {h: max(0.0, solar_w.get(h, 0.0) - load_w[h]) for h in range(24)}

    actual, baseline, delta = lpc.compute_operating_day_bill_delta(
        day,
        EXPECTED_POST,
        solar_hist=_hourly_series(day, solar_w),
        cons_hist=_hourly_series(day, load_w),
        imp_hist=_hourly_series(day, imp_w),
        exp_hist=_hourly_series(day, exp_w),
    )
    assert actual is not None and baseline is not None
    assert actual == baseline
    assert delta == 0.0


def test_observed_bill_delta_credits_load_shifting_and_respects_0200_boundary():
    """Off-peak charge + peak/day load avoidance (0 peak export) yields exact positive bill_delta,
    and 00:00-02:00 on D+1 belongs to day D while 00:00-02:00 on D does NOT.
    """
    day = datetime.date(2026, 11, 12)  # POST_OCT_19_2026
    # Put a giant decoy load at 00:00-02:00 on day D (must be excluded from D's 02:00->02:00 window!)
    # and a distinct load at 00:00-02:00 on day D+1 (must be included!).
    load_w = {h: 0.0 for h in range(24)}
    load_w[0] = 9000.0  # D 00:00-01:00 decoy -> excluded!
    load_w[1] = 9000.0  # D 01:00-02:00 decoy -> excluded!
    load_w[16] = 1000.0  # 1 kWh peak
    load_w[17] = 1000.0  # 1 kWh peak
    load_w[18] = 1000.0  # 1 kWh peak
    load_w[19] = 1000.0  # 1 kWh day
    next_day_load = {0: 1000.0, 1: 1000.0}  # 2 kWh day on D+1 00:00-02:00

    # Battery imported 6 kWh off-peak (2kW across 02:00-05:00) and covered all peak/day load (0 other import, 0 export).
    imp_w = {2: 2000.0, 3: 2000.0, 4: 2000.0}
    zero = _hourly_series(day, {})

    actual, baseline, delta = lpc.compute_operating_day_bill_delta(
        day,
        EXPECTED_POST,
        solar_hist=zero,
        cons_hist=_hourly_series(day, load_w, extra_next_day_hours=next_day_load),
        imp_hist=_hourly_series(day, imp_w),
        exp_hist=zero,
    )
    # Actual bill: 6 kWh * 16.088p = 96.528p -> £0.97
    # Baseline bill: 3 kWh * 37.203p + 3 kWh * 26.645p = 111.609 + 79.935 = 191.544p -> £1.92
    # Delta: (191.544 - 96.528) / 100 = £0.95
    assert actual == 0.97
    assert baseline == 1.92
    assert delta == 0.95


def test_observed_bill_delta_handles_uk_dst_spring_forward_23h_and_fall_back_25h():
    # Spring forward: Sunday 2026-03-29 jumps 01:00 GMT -> 02:00 BST.
    # Operating day 2026-03-28 (02:00 GMT Sat -> 02:00 BST Sun) has exactly 23 real hours:
    # 3 off-peak (02-05), 3 peak (16-19), 17 day hours!
    spring_day = datetime.date(2026, 3, 28)
    load_1kw = {h: 1000.0 for h in range(24)}
    zero_spring = _hourly_series(spring_day, {})
    actual_s, base_s, delta_s = lpc.compute_operating_day_bill_delta(
        spring_day,
        EXPECTED_PRE,
        solar_hist=zero_spring,
        cons_hist=_hourly_series(spring_day, load_1kw, extra_next_day_hours={0: 1000.0, 1: 1000.0}),
        imp_hist=zero_spring,
        exp_hist=zero_spring,
    )
    expected_spring_base = round(
        (3 * EXPECTED_PRE["import_offpeak_p"] + 3 * EXPECTED_PRE["import_peak_p"] + 17 * EXPECTED_PRE["import_day_p"])
        / 100.0,
        2,
    )
    assert actual_s == 0.0
    assert base_s == expected_spring_base
    assert delta_s == expected_spring_base

    # Fall back: Sunday 2026-10-25 repeats 01:00 BST -> 01:00 GMT.
    # Operating day 2026-10-24 (02:00 BST Sat -> 02:00 GMT Sun) has exactly 25 real hours:
    # 3 off-peak (02-05), 3 peak (16-19), 19 day hours!
    fall_day = datetime.date(2026, 10, 24)
    zero_fall = _hourly_series(fall_day, {})
    actual_f, base_f, delta_f = lpc.compute_operating_day_bill_delta(
        fall_day,
        EXPECTED_POST,
        solar_hist=zero_fall,
        cons_hist=_hourly_series(fall_day, load_1kw, extra_next_day_hours={0: 1000.0, 1: 1000.0}),
        imp_hist=zero_fall,
        exp_hist=zero_fall,
    )
    expected_fall_base = round(
        (
            3 * EXPECTED_POST["import_offpeak_p"]
            + 3 * EXPECTED_POST["import_peak_p"]
            + 19 * EXPECTED_POST["import_day_p"]
        )
        / 100.0,
        2,
    )
    assert actual_f == 0.0
    assert base_f == expected_fall_base
    assert delta_f == expected_fall_base


def test_observed_bill_delta_missing_series_returns_none_honestly():
    day = datetime.date(2026, 11, 14)
    valid = _hourly_series(day, {h: 500.0 for h in range(24)})

    actual, baseline, delta = lpc.compute_operating_day_bill_delta(
        day, EXPECTED_POST, solar_hist=[], cons_hist=valid, imp_hist=valid, exp_hist=valid
    )
    assert actual is not None
    assert baseline is None
    assert delta is None

    actual2, baseline2, delta2 = lpc.compute_operating_day_bill_delta(
        day, EXPECTED_POST, solar_hist=valid, cons_hist=valid, imp_hist=[], exp_hist=valid
    )
    assert actual2 is None
    assert baseline2 is not None
    assert delta2 is None


# ---------------------------------------------------------------------------
# 4. Planner expected_bill_delta_gbp (Option A apples-to-apples)
# ---------------------------------------------------------------------------


def test_planner_expected_bill_delta_zero_when_battery_idle_at_floor():
    planned, baseline, delta = planner.estimate_operating_day_bill(
        start_soc=20.0,
        required_grid_charge=0.0,
        ac_action="DISABLED",
        solar_forecast={h: 0.0 for h in range(24)},
        load_profile={h: 0.5 for h in range(24)},
        solar_factor=1.0,
        min_buffer_kwh=2.0,
        forced_discharge_reserve=70.0,
        dry_run=True,
        tariffs=EXPECTED_POST,
    )
    assert planned == baseline
    assert delta == 0.0


def test_plan_pass1_emits_expected_bill_delta_in_record_and_plan():
    day = datetime.date(2026, 11, 15)
    ts = datetime.datetime(2026, 11, 15, 2, 0, tzinfo=LONDON).isoformat()
    solar = {h: (2.0 if 10 <= h <= 14 else 0.0) for h in range(24)}
    load = {h: (1.2 if 16 <= h <= 19 else 0.4) for h in range(24)}
    ctx = {
        "mode": "PASS_1_MORNING",
        "dry_run": True,
        "operating_day": day,
        "timestamp": ts,
        "code_version": "test",
        "physical_soc": 40.0,
        "virtual_state": {"virtual_soc_end_of_day": 40.0},
        "previous_virtual_end_of_day": 40.0,
        **EXPECTED_POST,
        "load_profile": load,
        "load_profile_source": "ha_history",
        "solar_forecast": solar,
        "forecast_detail": {"entries": {}},
        "raw_forecast_kwh": sum(solar.values()),
        "solar_factor": 1.0,
        "calibration_days": 0,
        "calibration_source": "insufficient_days",
        "total_solar_today": sum(solar.values()),
        "min_buffer_kwh": 2.0,
        "forced_discharge_reserve": planner.forced_discharge_reserve_soc(load, solar, 1.0),
    }
    outcome = planner.plan_pass1(ctx, forecast_parser_version=3, allowlist=())
    assert outcome.record["expected_bill_delta_gbp"] is not None
    assert outcome.record["expected_bill_delta_gbp"] > 0.5
    assert outcome.plan["expected_bill_delta_gbp"] == outcome.record["expected_bill_delta_gbp"]


# ---------------------------------------------------------------------------
# 5. Schema v8 migration & frozen views
# ---------------------------------------------------------------------------


def _cols(con, name):
    return [r[1] for r in con.execute(f"pragma table_info({name})")]


def test_schema_v8_migration_idempotent_preserves_v2_rows_and_freezes_csv_views(tmp_path):
    assert ldb.SCHEMA_VERSION == 8
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    assert os.path.exists(os.path.join(root, "docs", "db", "schema_v8.sql"))

    db_path = str(tmp_path / "v7_to_v8.db")
    con = ldb.connect(db_path)
    try:
        for sql_path in (ldb.SCHEMA_PATH, ldb.PHASE2_SCHEMA_PATH):
            with open(sql_path, encoding="utf-8") as fh:
                con.executescript(fh.read())
        ldb.migrate_v4(con)
        ldb.migrate_v5(con)
        with open(ldb.SCHEMA_V5_PATH, encoding="utf-8") as fh:
            con.executescript(fh.read())
        ldb.migrate_v6(con)
        ldb.migrate_v7(con)
        assert ldb.schema_version(con) == 7

        con.execute(
            "insert into trial_log (operating_day, bank_epoch, data_quality, grading_version)"
            " values ('2026-11-10', 'unassigned', 'MEASURED', 2)"
        )
        con.commit()

        assert ldb.migrate_v8(con) == 1
        assert ldb.schema_version(con) == 8

        # Frozen published CSV views MUST stay untouched.
        assert len(_cols(con, "v_trial_csv")) == 26
        assert len(_cols(con, "v_optimizer_history_csv")) == 21
        assert "bill_delta_gbp" not in _cols(con, "v_trial_csv")
        assert "expected_bill_delta_gbp" not in _cols(con, "v_optimizer_history_csv")

        # Additive columns exist on base tables and v_trial_grading.
        assert "expected_bill_delta_gbp" in _cols(con, "optimizer_history")
        bill_cols = {"expected_bill_delta_gbp", "actual_bill_gbp", "baseline_bill_gbp", "bill_delta_gbp"}
        assert bill_cols <= set(_cols(con, "trial_log"))
        assert bill_cols <= set(_cols(con, "post_analysis"))
        assert bill_cols <= set(_cols(con, "v_trial_grading"))

        # Existing v2 row retains grading_version=2 (isolated from v3 gate).
        row = con.execute(
            "select grading_version, bill_delta_gbp from trial_log where operating_day='2026-11-10'"
        ).fetchone()
        assert row == (2, None)

        # Idempotent second run.
        assert ldb.migrate_v8(con) == 0
        assert ldb.schema_version(con) == 8
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 6. End-to-end parity (trial_log + post_analysis + GRADING_VERSION == 3)
# ---------------------------------------------------------------------------


def test_end_to_end_bill_delta_parity_and_grading_v3_cohort_isolation(tmp_path, monkeypatch):
    assert lpc.GRADING_VERSION == 3

    db_file = str(tmp_path / "e2e_v8.db")
    con = ldb.connect(db_file)
    try:
        ldb.ensure_schema(con)
        # Seed a legacy grading_version=2 row to confirm v3 gate excludes it.
        ldb.upsert_trial(
            con,
            {
                "operating_day": "2026-11-09",
                "logged_at": "2026-11-10T02:30:00+00:00",
                "expected_soc_1530": 60.0,
                "actual_soc_1530": 60.0,
                "soc_err_pts": 0.0,
                "forecast_ok": True,
                "forecast_parser_version": str(lpc.FORECAST_PARSER_VERSION),
                "grading_version": 2,
                "data_quality": "MEASURED",
            },
        )
        con.commit()
    finally:
        con.close()

    monkeypatch.setenv("LUXPOWER_DB", db_file)

    day = datetime.date(2026, 11, 15)
    ldb.write(
        "history",
        {
            "timestamp": datetime.datetime(2026, 11, 15, 2, 0, tzinfo=LONDON).isoformat(),
            "execution_pass": "PASS_1_MORNING",
            "physical_soc": 40.0,
            "virtual_soc": 40.0,
            "expected_soc_1530": 60.0,
            "solar_forecast_today_kwh": 10.0,
            "solar_calibration_factor": 1.0,
            "target_cutoff_soc": 50.0,
            "ac_charge_action": "ENABLED",
            "exportable_surplus_kwh": 0.0,
            "export_target_watts": 0,
            "arbitrage_viable": True,
            "estimated_savings_gbp": 0.15,
            "expected_bill_delta_gbp": 1.50,
            "status": "DRY_RUN_SUCCESS",
            "forecast_parser_version": str(lpc.FORECAST_PARSER_VERSION),
            "load_profile_source": "ha_history",
        },
        path=db_file,
    )
    ldb.write(
        "history",
        {
            "timestamp": datetime.datetime(2026, 11, 15, 15, 30, tzinfo=LONDON).isoformat(),
            "execution_pass": "PASS_2_EVENING",
            "physical_soc": 61.0,
            "virtual_soc": 60.0,
            "solar_forecast_today_kwh": 10.0,
            "target_cutoff_soc": None,
            "ac_charge_action": "DISABLED",
            "exportable_surplus_kwh": 2.0,
            "export_target_watts": 666,
            "arbitrage_viable": True,
            "estimated_savings_gbp": 0.21,
            "expected_bill_delta_gbp": None,
            "status": "DRY_RUN_SUCCESS",
            "forecast_parser_version": str(lpc.FORECAST_PARSER_VERSION),
            "load_profile_source": "ha_history",
        },
        path=db_file,
    )

    # Dense healthy consumption + known solar/import/export.
    start_d, end_d = lpc.window_bounds(day, 0, 24, tz=LONDON)
    _, end_op = lpc.window_bounds(day, 2, 26, tz=LONDON)
    dense_cons = []
    cur = start_d.astimezone(UTC)
    while cur < end_op.astimezone(UTC):
        dense_cons.append((cur, 500.0))
        cur += datetime.timedelta(minutes=10)

    soc_pts = [
        (datetime.datetime(2026, 11, 15, 2, 0, tzinfo=LONDON), 40.0),
        (datetime.datetime(2026, 11, 15, 15, 30, tzinfo=LONDON), 61.0),
        (datetime.datetime(2026, 11, 15, 18, 0, tzinfo=LONDON), 35.0),
    ]
    solar_pts = _hourly_series(day, {10: 2000.0, 11: 2000.0, 12: 2000.0})
    imp_pts = _hourly_series(day, {2: 1000.0, 3: 1000.0})
    exp_pts = _hourly_series(day, {16: 1000.0, 17: 1000.0})

    series_map = {
        tl.ENTITY_SOC: soc_pts,
        tl.ENTITY_SOLAR: solar_pts,
        tl.ENTITY_CONSUMPTION: dense_cons,
        tl.ENTITY_IMPORT: imp_pts,
        tl.ENTITY_EXPORT: exp_pts,
    }
    monkeypatch.setattr(tl, "fetch_history", lambda env, ent, s, e: series_map[ent])
    monkeypatch.setattr(pa.lpc, "fetch_history", lambda env, ent, s, e: series_map[ent])
    monkeypatch.setattr(pa.opt, "get_historical_load_profile", lambda env, now=None: {h: 0.5 for h in range(24)})

    tl_row = tl.evaluate({}, day, events=[])
    pa_row = pa.evaluate_day({}, day, db_path=db_file, events=[])
    pa.upsert_row(pa_row, db_path=db_file)

    expected_actual, expected_base, expected_delta = lpc.compute_operating_day_bill_delta(
        day, EXPECTED_POST, solar_hist=solar_pts, cons_hist=dense_cons, imp_hist=imp_pts, exp_hist=exp_pts
    )
    assert tl_row["grading_version"] == 3
    assert tl_row["expected_bill_delta_gbp"] == 1.50
    assert pa_row["expected_bill_delta_gbp"] == 1.50
    assert tl_row["actual_bill_gbp"] == pa_row["actual_bill_gbp"] == expected_actual
    assert tl_row["baseline_bill_gbp"] == pa_row["baseline_bill_gbp"] == expected_base
    assert tl_row["bill_delta_gbp"] == pa_row["bill_delta_gbp"] == expected_delta
    assert tl_row["actual_cash_gbp"] == pa_row["realized_gbp"] == expected_delta
    assert tl_row["cash_err_gbp"] == round(expected_delta - 1.50, 2)
    assert pa_row["realization_ratio"] == round(expected_delta / 1.50, 4)

    # Verify persistence in SQLite trial_log, v_trial_grading, and post_analysis.
    stored_tl = tl.read_logged_row(day)
    assert stored_tl is not None
    assert stored_tl["bill_delta_gbp"] == expected_delta
    assert stored_tl["expected_bill_delta_gbp"] == 1.50
    stored_pa = ldb.post_analysis_rows(db_file)
    assert stored_pa[-1]["bill_delta_gbp"] == expected_delta
    assert stored_pa[-1]["expected_bill_delta_gbp"] == 1.50

    # Stage 1 gate counts ONLY the v3 day (1/1), excluding the legacy v2 day.
    ok, considered, _ = tl.stage1_gate()
    assert (ok, considered) == (1, 1)


def test_legacy_history_without_expected_bill_delta_does_not_mix_arbitrage_into_variance(tmp_path, monkeypatch):
    """When PASS_1 predates schema v8 (expected_bill_delta_gbp is None), cash_err_gbp and
    realization_ratio must be None rather than subtracting arbitrage from full bill-delta.
    """
    db_file = str(tmp_path / "legacy_p1.db")
    con = ldb.connect(db_file)
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()
    monkeypatch.setenv("LUXPOWER_DB", db_file)

    day = datetime.date(2026, 11, 16)
    ldb.write(
        "history",
        {
            "timestamp": datetime.datetime(2026, 11, 16, 2, 0, tzinfo=LONDON).isoformat(),
            "execution_pass": "PASS_1_MORNING",
            "physical_soc": 40.0,
            "virtual_soc": 40.0,
            "expected_soc_1530": 60.0,
            "solar_forecast_today_kwh": 10.0,
            "solar_calibration_factor": 1.0,
            "target_cutoff_soc": 50.0,
            "ac_charge_action": "ENABLED",
            "estimated_savings_gbp": 0.30,
            "status": "DRY_RUN_SUCCESS",
            "forecast_parser_version": str(lpc.FORECAST_PARSER_VERSION),
        },
        path=db_file,
    )

    start_d, _ = lpc.window_bounds(day, 0, 24, tz=LONDON)
    _, end_op = lpc.window_bounds(day, 2, 26, tz=LONDON)
    dense_cons = []
    cur = start_d.astimezone(UTC)
    while cur < end_op.astimezone(UTC):
        dense_cons.append((cur, 500.0))
        cur += datetime.timedelta(minutes=10)
    soc_pts = [
        (datetime.datetime(2026, 11, 16, 2, 0, tzinfo=LONDON), 40.0),
        (datetime.datetime(2026, 11, 16, 15, 30, tzinfo=LONDON), 60.0),
        (datetime.datetime(2026, 11, 16, 18, 0, tzinfo=LONDON), 35.0),
    ]
    zero = _hourly_series(day, {})
    series_map = {
        tl.ENTITY_SOC: soc_pts,
        tl.ENTITY_SOLAR: zero,
        tl.ENTITY_CONSUMPTION: dense_cons,
        tl.ENTITY_IMPORT: zero,
        tl.ENTITY_EXPORT: zero,
    }
    monkeypatch.setattr(tl, "fetch_history", lambda env, ent, s, e: series_map[ent])
    monkeypatch.setattr(pa.lpc, "fetch_history", lambda env, ent, s, e: series_map[ent])
    monkeypatch.setattr(pa.opt, "get_historical_load_profile", lambda env, now=None: {h: 0.5 for h in range(24)})

    tl_row = tl.evaluate({}, day, events=[])
    pa_row = pa.evaluate_day({}, day, db_path=db_file, events=[])

    assert tl_row["data_quality"] == "MEASURED"
    assert tl_row["expected_bill_delta_gbp"] is None
    assert tl_row["actual_cash_gbp"] is not None
    assert tl_row["cash_err_gbp"] is None
    assert pa_row["expected_bill_delta_gbp"] is None
    assert pa_row["realized_gbp"] == tl_row["actual_cash_gbp"]
    assert pa_row["realization_ratio"] is None


def test_upsert_post_analysis_refuses_v7_store_cleanly(tmp_path):
    """#168: upsert_post_analysis writes v8 columns so it must refuse schema < v8."""
    db_file = str(tmp_path / "v7_store.db")
    con = ldb.connect(db_file)
    try:
        for sql_path in (ldb.SCHEMA_PATH, ldb.PHASE2_SCHEMA_PATH):
            with open(sql_path, encoding="utf-8") as fh:
                con.executescript(fh.read())
        ldb.migrate_v4(con)
        ldb.migrate_v5(con)
        with open(ldb.SCHEMA_V5_PATH, encoding="utf-8") as fh:
            con.executescript(fh.read())
        ldb.migrate_v6(con)
        ldb.migrate_v7(con)
        assert ldb.schema_version(con) == 7
    finally:
        con.close()

    with pytest.raises(RuntimeError, match=r"v7.*v8|at least v8"):
        ldb.upsert_post_analysis(
            {"day": "2026-11-16", "data_quality": "MEASURED", "realized_gbp": 0.5},
            db_path=db_file,
        )
