"""Tests for P-39: faulted-day quarantine.

A day whose SoC never moved is not evidence of forecast skill: soc_liveness()
classifies it, data_quality_for() maps that to a countable/FAULTED day, and
stage1_gate() refuses to count a quarantined day.

Converted from the script-style runner (TASK-40). The check labels are kept
verbatim as assertion messages so a failure still reads the same.
"""

import datetime

import pytest

from luxpower import trial_log as tl

pytestmark = pytest.mark.usefixtures("isolated_state")

CUR = str(tl.lpc.FORECAST_PARSER_VERSION)  # P-57: gate counts the current stamp
DAY = datetime.date(2026, 10, 18)
START = datetime.datetime.combine(DAY, datetime.time(2, 0), tzinfo=datetime.datetime.now().astimezone().tzinfo)


def series(values, step_h=6):
    return [(START + datetime.timedelta(hours=step_h * i), v) for i, v in enumerate(values)]


def gate_rows():
    return [
        {
            "operating_day": "2026-10-16",
            "soc_err_pts": "2.0",
            "forecast_parser_version": CUR,
            "grading_version": tl.lpc.GRADING_VERSION,
            "data_quality": "FAULTED",
            "soc_liveness": "FROZEN: single value 71.0% held for 24.0h (5 sample(s))",
        },
        {
            "operating_day": "2026-10-15",
            "soc_err_pts": "3.0",
            "forecast_parser_version": CUR,
            "grading_version": tl.lpc.GRADING_VERSION,
            "data_quality": "MEASURED",
        },
    ]


# --- liveness classification -----------------------------------------------------


def test_one_value_held_24h_is_frozen():
    status, detail = tl.soc_liveness(series([71.0] * 5), START, START)
    assert status == "FROZEN", "one value held 24h is FROZEN"
    assert "24.0h" in detail, "the frozen detail says how long it held"


def test_a_moving_series_is_measured():
    status, _ = tl.soc_liveness(series([71.0, 70.0, 68.0]), START, START)
    assert status == "MEASURED", "a moving series is MEASURED"


def test_no_samples_is_missing():
    status, _ = tl.soc_liveness([], START, START)
    assert status == "MISSING", "no samples is MISSING"


def test_a_flat_stretch_followed_by_a_change_is_measured():
    # a short flat stretch with a real change later is still a measurement
    status, _ = tl.soc_liveness(series([50.0, 50.0, 50.0, 51.0]), START, START)
    assert status == "MEASURED", "a flat stretch followed by a change is MEASURED"


def test_one_sample_spanning_day_window_is_frozen():
    day_end = START + datetime.timedelta(hours=24)
    samples = [(START - datetime.timedelta(hours=1), 71.0)]
    status, detail = tl.soc_liveness(samples, START, day_end)
    assert status == "FROZEN", "one sample held from before start through end is FROZEN"
    assert "25.0h" in detail, "the frozen detail includes the held stretch through end"


def test_two_samples_changing_inside_window_is_measured():
    day_end = START + datetime.timedelta(hours=24)
    samples = [(START, 71.0), (START + datetime.timedelta(hours=6), 72.0)]
    status, _ = tl.soc_liveness(samples, START, day_end)
    assert status == "MEASURED", "two differing samples inside the window stay MEASURED"


def test_constant_value_held_at_least_6h_is_still_frozen():
    day_end = START + datetime.timedelta(hours=24)
    samples = [(START, 71.0), (START + datetime.timedelta(hours=6), 71.0)]
    status, detail = tl.soc_liveness(samples, START, day_end)
    assert status == "FROZEN", "constant value held >= 6h is still FROZEN"
    assert "24.0h" in detail


def test_only_measured_maps_to_a_countable_day_quality():
    assert (
        tl.data_quality_for("MEASURED") == "MEASURED"
        and tl.data_quality_for("FROZEN") == "FAULTED"
        and tl.data_quality_for("MISSING") == "FAULTED"
    ), "only MEASURED maps to a countable day quality"


# --- the gate refuses quarantined days -------------------------------------------


def test_a_faulted_day_does_not_count_even_with_a_passing_error():
    ok, considered, detail = tl.stage1_gate(rows=gate_rows())
    assert considered == 1 and ok == 1, "a FAULTED day does not count, even with a passing error"
    assert any("2026-10-15" in d for d in detail), "the quarantined day is not the one counted"


def test_a_trial_of_only_faulted_days_counts_nothing():
    ok, considered, detail = tl.stage1_gate(rows=[gate_rows()[0]])
    assert (ok, considered) == (0, 0), "a trial of only faulted days counts nothing"
    assert any("quarantined as FAULTED" in d for d in detail), "and says they are quarantined"


def test_a_legacy_row_without_the_column_still_counts():
    # rows without data_quality default to MEASURED (still require current grading_version)
    legacy = [
        {
            "operating_day": "2026-10-17",
            "soc_err_pts": "4.0",
            "forecast_parser_version": CUR,
            "grading_version": tl.lpc.GRADING_VERSION,
        }
    ]
    ok, considered, _ = tl.stage1_gate(rows=legacy)
    assert (ok, considered) == (1, 1), "a legacy row without the column still counts"


# --- schema: the new columns are in FIELDS ---------------------------------------

# --- a frozen SoC is stored as provenance, never as a score (P-33) ----------------


def _seed_pass1(day, expected_soc_1530):
    from luxpower import db as ldb

    local = tl.lpc.LONDON_TZ
    ldb.write(
        "history",
        {
            "timestamp": datetime.datetime.combine(day, datetime.time(2, 0), tzinfo=local).isoformat(),
            "execution_pass": "PASS_1_MORNING",
            "physical_soc": 41.0,
            "virtual_soc": 41.0,
            "expected_soc_1530": expected_soc_1530,
            "solar_forecast_today_kwh": 10.0,
            "target_cutoff_soc": 41.0,
            "ac_charge_action": "DISABLED",
            "exportable_surplus_kwh": 0.0,
            "export_target_watts": 0,
            "arbitrage_viable": True,
            "estimated_savings_gbp": 0.5,
            "status": "EXECUTED_SUCCESS",
            "forecast_parser_version": CUR,
        },
    )


def _frozen_soc(day):
    """A single 21.0% sample covering the whole operating day: FROZEN, not measured."""
    local = tl.lpc.LONDON_TZ
    return [(datetime.datetime.combine(day, datetime.time(2, 0), tzinfo=local), 21.0)]


def test_a_frozen_soc_keeps_the_value_but_withholds_the_score(monkeypatch):
    """P-33: the 2026-11-16 row stored soc_err_pts -37.4 out of a dead register.

    A consumer summing soc_err_pts inherited an 37-point "forecast error" that no
    forecast produced. The raw actual stays (it is what the sensor said); the
    derived score and its pass/fail flag do not.
    """
    day = datetime.date(2026, 11, 16)
    _seed_pass1(day, 58.4)
    samples = _frozen_soc(day)
    monkeypatch.setattr(
        tl,
        "fetch_history",
        lambda env, entity, start, end: samples if entity == tl.ENTITY_SOC else [],
    )

    row = tl.evaluate({}, day, events=[])
    assert row["data_quality"] == "FAULTED", "a frozen SoC is quarantined"
    assert row["actual_soc_1530"] == 21.0, "the measured value is still stored as provenance"
    assert row["expected_soc_1530"] == 58.4, "the plan's expectation is still stored"
    assert row["soc_err_pts"] is None, "no error is stored from a frozen SoC"
    assert row["forecast_ok"] is None, "and no pass/fail verdict either"
    assert "SOC_UNSCORED" in row["notes"], "the row says why it carries no score"


def test_a_measured_soc_still_scores(monkeypatch):
    """The counterpart: a real SoC series is scored exactly as before."""
    day = datetime.date(2026, 10, 20)
    _seed_pass1(day, 58.4)
    local = tl.lpc.LONDON_TZ
    samples = [
        (datetime.datetime.combine(day, datetime.time(hh, mm), tzinfo=local), val)
        for hh, mm, val in ((2, 0, 41.0), (15, 30, 60.0), (18, 0, 45.0))
    ]
    day_start, day_end = tl.lpc.window_bounds(day, 0, 24, tz=local)
    cons_samples = []
    cur = day_start.astimezone(datetime.UTC)
    stop = day_end.astimezone(datetime.UTC)
    while cur < stop:
        cons_samples.append((cur, 400.0))
        cur += datetime.timedelta(minutes=10)
    zero_series = [(day_start, 0.0)]

    def fake_fetch(env, entity, start, end):
        if entity == tl.ENTITY_SOC:
            return samples
        if entity == tl.ENTITY_CONSUMPTION:
            return cons_samples
        return zero_series

    monkeypatch.setattr(tl, "fetch_history", fake_fetch)

    row = tl.evaluate({}, day, events=[])
    assert row["data_quality"] == "MEASURED"
    assert row["soc_err_pts"] == 1.6, "a measured series still scores against the expectation"
    assert row["forecast_ok"] is True
    assert "SOC_UNSCORED" not in row["notes"]


def test_report_prints_a_withheld_score_as_not_scored(capsys):
    """A withheld score must not read as 'within 5pts: no' — that is a failed forecast,
    which is a different fact from a SoC that could not be measured."""
    row = {
        "operating_day": "2026-11-16",
        "expected_solar_kwh": 8.0,
        "actual_solar_kwh": 4.0,
        "solar_err_pct": -50.0,
        "expected_soc_1530": 58.4,
        "actual_soc_1530": 21.0,
        "soc_err_pts": None,
        "forecast_ok": None,
        "expected_export_kwh": 0.0,
        "actual_export_kwh_peak": 0.0,
        "export_err_pct": None,
        "actual_export_total_kwh": 0.0,
        "export_outside_peak_kwh": 0.0,
        "expected_savings_gbp": 0.5,
        "actual_cash_gbp": 0.1,
        "cash_err_gbp": -0.4,
        "peak_import_kwh": 0.0,
        "min_soc_evening": 21.0,
        "floor_breach": False,
        "data_quality": "FAULTED",
        "soc_liveness": "FROZEN: single value 21.0% held for 26.0h",
        "notes": "SOC_FROZEN; SOC_UNSCORED",
    }
    tl.report(row, DAY)
    out = capsys.readouterr().out
    assert "NOT SCORED" in out, "a withheld score says so"
    assert "within 5pts" not in out, "and is not rendered as a failed forecast"


def test_fields_carries_the_new_columns():

    assert "data_quality" in tl.FIELDS, "FIELDS carries data_quality"
    assert "soc_liveness" in tl.FIELDS, "FIELDS carries soc_liveness"
    assert len(tl.FIELDS) == 28, "FIELDS is 28 wide"
