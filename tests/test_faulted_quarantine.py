"""Tests for P-39: faulted-day quarantine.

A day whose SoC never moved is not evidence of forecast skill: soc_liveness()
classifies it, data_quality_for() maps that to a countable/FAULTED day, and
stage1_gate() refuses to count a quarantined day.

Converted from the script-style runner (TASK-40). The check labels are kept
verbatim as assertion messages so a failure still reads the same.
"""
import datetime

import luxpower_optimizer_trial_log as tl

CUR = str(tl.lpc.FORECAST_PARSER_VERSION)  # P-57: gate counts the current stamp
DAY = datetime.date(2026, 10, 18)
START = datetime.datetime.combine(
    DAY, datetime.time(2, 0),
    tzinfo=datetime.datetime.now().astimezone().tzinfo)


def series(values, step_h=6):
    return [(START + datetime.timedelta(hours=step_h * i), v) for i, v in enumerate(values)]


def gate_rows():
    return [
        {"operating_day": "2026-10-16", "soc_err_pts": "2.0",
         "forecast_parser_version": CUR, "data_quality": "FAULTED",
         "soc_liveness": "FROZEN: single value 71.0% held for 24.0h (5 sample(s))"},
        {"operating_day": "2026-10-15", "soc_err_pts": "3.0",
         "forecast_parser_version": CUR, "data_quality": "MEASURED"},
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
    assert (tl.data_quality_for("MEASURED") == "MEASURED"
            and tl.data_quality_for("FROZEN") == "FAULTED"
            and tl.data_quality_for("MISSING") == "FAULTED"), \
        "only MEASURED maps to a countable day quality"


# --- the gate refuses quarantined days -------------------------------------------

def test_a_faulted_day_does_not_count_even_with_a_passing_error():
    ok, considered, detail = tl.stage1_gate(rows=gate_rows())
    assert considered == 1 and ok == 1, \
        "a FAULTED day does not count, even with a passing error"
    assert any("2026-10-15" in d for d in detail), \
        "the quarantined day is not the one counted"


def test_a_trial_of_only_faulted_days_counts_nothing():
    ok, considered, detail = tl.stage1_gate(rows=[gate_rows()[0]])
    assert (ok, considered) == (0, 0), "a trial of only faulted days counts nothing"
    assert any("quarantined as FAULTED" in d for d in detail), \
        "and says they are quarantined"


def test_a_legacy_row_without_the_column_still_counts():
    # legacy rows (no data_quality column at all) keep counting
    legacy = [{"operating_day": "2026-10-17", "soc_err_pts": "4.0",
               "forecast_parser_version": CUR}]
    ok, considered, _ = tl.stage1_gate(rows=legacy)
    assert (ok, considered) == (1, 1), "a legacy row without the column still counts"


# --- schema: the new columns are in FIELDS ---------------------------------------

def test_fields_carries_the_new_columns():
    assert "data_quality" in tl.FIELDS, "FIELDS carries data_quality"
    assert "soc_liveness" in tl.FIELDS, "FIELDS carries soc_liveness"
    assert len(tl.FIELDS) == 26, "FIELDS is 26 wide"
