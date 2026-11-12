"""Tests for P-39: faulted-day quarantine.

A day whose SoC never moved is not evidence of forecast skill: soc_liveness()
classifies it, data_quality_for() maps that to a countable/FAULTED day, and
stage1_gate() refuses to count a quarantined day. The schema repair tool is pinned
here too, because it is what puts the two new columns into a legacy CSV.

Converted from the script-style runner (TASK-40). The check labels are kept
verbatim as assertion messages so a failure still reads the same.
"""
import csv
import datetime
import importlib.util
import os

import pytest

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


# --- migration tool ---------------------------------------------------------------

@pytest.fixture(scope="module")
def repair_tool():
    tool_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "tools", "repair_trial_csv_schema.py")
    spec = importlib.util.spec_from_file_location("repair_trial", tool_path)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    return tool


@pytest.fixture
def legacy_csv(tmp_path, repair_tool):
    """A 24-wide trial CSV, the width the frozen file has today."""
    path = tmp_path / "trial.csv"
    old = repair_tool.SCHEMAS[24]
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(old)
        row = {c: "" for c in old}
        row.update({"operating_day": "2026-10-17", "soc_err_pts": "4.0",
                    "forecast_parser_version": "2", "notes": "legacy"})
        writer.writerow([row[c] for c in old])
    return path


def test_the_migration_plans_a_24_wide_file(legacy_csv, repair_tool):
    rows_out, _, unres = repair_tool.plan(str(legacy_csv))
    assert not unres and len(rows_out) == 1, "the migration reads 24-wide rows"
    assert all(len(r) == 26 for r in rows_out), "migrated rows are 26 wide"
    assert rows_out[0][repair_tool.CURRENT.index("notes")] == "legacy", \
        "the legacy notes value survives"
    assert rows_out[0][repair_tool.CURRENT.index("data_quality")] == "", \
        "new columns are left empty, not invented"


def test_applying_the_migration_rewrites_the_header(legacy_csv, repair_tool):
    rc = repair_tool.main(["--file", str(legacy_csv), "--apply"])
    assert rc == 0, "apply exits 0"
    with open(legacy_csv, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        stored = list(reader)
    assert reader.fieldnames == repair_tool.CURRENT, \
        "after migration the header is current"
    assert stored[0]["soc_err_pts"] == "4.0" and stored[0]["data_quality"] == "", \
        "the migrated row is readable by column name"
    assert any(f.startswith("trial.csv.bak.trial-schema.")
               for f in os.listdir(legacy_csv.parent)), "a backup was written"
