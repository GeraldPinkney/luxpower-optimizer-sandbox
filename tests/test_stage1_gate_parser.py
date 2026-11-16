"""P-57: the Stage 1 exit gate and the planner must agree on the forecast parser stamp.

The gate hardcoded parser v2 while the planner had moved to v3, so no row could
ever satisfy the gate - it reported "no qualifying days" forever. These tests pin
the alignment in both directions (gate counts what the planner writes; calibration
trusts the same rows) and prove the stamp comes from one constant, so the next
version bump cannot silently desynchronise them again.

Converted from the script-style runner (TASK-41). The check labels are kept
verbatim as assertion messages - including the dynamic ones that name the current
parser version - and the five-iteration legacy loop became parametrised cases so a
failure names the stamp it refused. tempfile became tmp_path, and the module-level
constant swap became monkeypatch so it cannot leak into another case.
"""
import pytest

from luxpower import common as lpc
from luxpower import db as ldb
from luxpower import optimizer as opt
from luxpower import trial_log as tl

pytestmark = pytest.mark.usefixtures("isolated_state")

CURRENT = str(lpc.FORECAST_PARSER_VERSION)


def gate_row(day, version, err="2.0", quality="MEASURED"):
    return {"operating_day": day, "soc_err_pts": err,
            "forecast_parser_version": version, "data_quality": quality}


@pytest.fixture
def trial_store():
    """Seed the trial log in the store the calibration reader consumes.

    TASK-54: the reader reads the store, so a case seeds rows there instead of
    writing a CSV it no longer opens. `ldb.write` raises if a row does not land.
    """
    def write(rows):
        for row in rows:
            ldb.write("trial", row)
    return write


# --- one constant, three readers --------------------------------------------------

def test_the_planner_re_exports_the_common_constant():
    assert opt.FORECAST_PARSER_VERSION == lpc.FORECAST_PARSER_VERSION, \
        "the planner re-exports the common constant"


def test_the_trial_harness_reads_the_same_constant():
    assert tl.lpc.FORECAST_PARSER_VERSION == lpc.FORECAST_PARSER_VERSION, \
        "the trial harness reads the same constant"


# --- the gate accepts what the planner writes ------------------------------------

def test_gate_counts_a_day_stamped_with_the_current_version():
    ok, considered, detail = tl.stage1_gate(rows=[gate_row("2026-11-10", CURRENT)])
    assert (ok, considered) == (1, 1), f"gate counts a day stamped v{CURRENT}"


def test_gate_counts_the_float_spelling_of_the_same_stamp():
    ok, considered, _ = tl.stage1_gate(rows=[gate_row("2026-11-10", f"{CURRENT}.0")])
    assert (ok, considered) == (1, 1), "gate counts the float spelling of the same stamp"


# --- and still refuses the parsers it was written to exclude ----------------------

@pytest.mark.parametrize("legacy", ["1", "2", "2.0", "", None])
def test_gate_refuses_a_legacy_row(legacy):
    ok, considered, _ = tl.stage1_gate(rows=[gate_row("2026-10-18", legacy)])
    assert (ok, considered) == (0, 0), f"gate refuses a v{legacy!r} row"


def test_the_empty_gate_message_names_the_current_parser_version():
    _, _, detail = tl.stage1_gate(rows=[gate_row("2026-10-18", "2")])
    assert f"v{CURRENT}" in " ".join(detail), \
        "the empty-gate message names the current parser version"


# --- calibration trusts exactly the same stamp -----------------------------------

def test_calibration_counts_only_the_current_parser_rows(trial_store):
    trial_store([
        {"operating_day": "2026-11-08", "forecast_parser_version": CURRENT,
         "expected_solar_kwh": "10.0", "actual_solar_kwh": "12.0"},
        {"operating_day": "2026-11-09", "forecast_parser_version": f"{CURRENT}.0",
         "expected_solar_kwh": "10.0", "actual_solar_kwh": "12.0"},
        {"operating_day": "2026-11-07", "forecast_parser_version": "2",
         "expected_solar_kwh": "10.0", "actual_solar_kwh": "30.0"},
    ])
    factor, days, source = opt.solar_calibration_factor(min_days=2)
    assert days == 2, "calibration counts only the current-parser rows"
    assert abs(factor - 1.2) < 1e-6 and source == "trial_log", \
        "calibration reads the v3 ratios, not the v2 outlier"


# --- one bump moves every reader at once ------------------------------------------

def test_a_version_bump_moves_every_reader_at_once(monkeypatch, trial_store):
    original = lpc.FORECAST_PARSER_VERSION
    monkeypatch.setattr(lpc, "FORECAST_PARSER_VERSION", original + 1)

    ok, considered, _ = tl.stage1_gate(rows=[gate_row("2026-11-10", str(original))])
    assert (ok, considered) == (0, 0), \
        "after a version bump the old stamp stops counting in the gate"

    ok, considered, _ = tl.stage1_gate(rows=[gate_row("2026-11-10", str(original + 1))])
    assert (ok, considered) == (1, 1), "and the new stamp counts immediately"

    trial_store([{"operating_day": "2026-11-08",
                  "forecast_parser_version": str(original),
                  "expected_solar_kwh": "10.0", "actual_solar_kwh": "20.0"}])
    _, days, _ = opt.solar_calibration_factor(min_days=1)
    assert days == 0, "calibration follows the same bump in the same run"


def test_calibration_ignores_faulted_zero_actual_row(trial_store):
    healthy = {"operating_day": "2026-11-08", "forecast_parser_version": CURRENT,
               "expected_solar_kwh": "10.0", "actual_solar_kwh": "14.0",
               "data_quality": "MEASURED"}
    faulted = {"operating_day": "2026-11-09", "forecast_parser_version": CURRENT,
               "expected_solar_kwh": "10.0", "actual_solar_kwh": "0.0",
               "data_quality": "FAULTED"}
    trial_store([healthy])
    healthy_only = opt.solar_calibration_factor(min_days=1)
    assert healthy_only == (1.4, 1, "trial_log")

    trial_store([faulted])
    with_faulted = opt.solar_calibration_factor(min_days=1)
    assert with_faulted == healthy_only, \
        "FAULTED row with actual 0 must not pollute calibration"


def test_calibration_ignores_faulted_case_insensitive_and_near_zero_actual(trial_store):
    trial_store([
        {"operating_day": "2026-11-08", "forecast_parser_version": CURRENT,
         "expected_solar_kwh": "10.0", "actual_solar_kwh": "12.0"},
        {"operating_day": "2026-11-09", "forecast_parser_version": CURRENT,
         "expected_solar_kwh": "10.0", "actual_solar_kwh": "8.0",
         "data_quality": "faulted"},
        {"operating_day": "2026-11-10", "forecast_parser_version": CURRENT,
         "expected_solar_kwh": "10.0", "actual_solar_kwh": "0.05",
         "data_quality": "MEASURED"},
    ])
    factor, days, source = opt.solar_calibration_factor(min_days=1)
    assert (factor, days, source) == (1.2, 1, "trial_log")


def test_calibration_returns_store_error_on_unmigrated_store(tmp_path, monkeypatch):
    monkeypatch.setenv("LUXPOWER_DB", str(tmp_path / "unmigrated.db"))
    assert opt.solar_calibration_factor() == (1.0, 0, "store_error")


def test_calibration_returns_store_error_on_v3_store_missing_view(tmp_path, monkeypatch):
    import sqlite3
    db_path = tmp_path / "missing_view.db"
    con = sqlite3.connect(str(db_path))
    try:
        con.execute("pragma user_version = 3")
        con.commit()
    finally:
        con.close()
    monkeypatch.setenv("LUXPOWER_DB", str(db_path))
    assert opt.solar_calibration_factor() == (1.0, 0, "store_error")
