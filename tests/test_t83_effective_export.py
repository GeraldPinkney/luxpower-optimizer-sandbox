"""#235 part 1 gate: expected export must be bounded by the floor actually in force.

Hermes-authored contract tests (written before the fix, must fail at 095fa18).

The defect: `expected_export_kwh` was the plan's `exportable_surplus_kwh`, i.e. every kWh
above the 20 % safety buffer. The pack cannot sell those: forced discharge stops at the
commanded floor, and on a 10 kWh pack with a 70 % limit at 99 % only
10 x 0.29 x 0.92 = 2.67 kWh can leave. So `export_err_pct` read -41 % to -67 % on five
consecutive days while the inverter was doing exactly what it was told - an artefact of the
denominator, not a control miss.

These tests pin the physics, the floor selection, the persistence and the grading switch, and
one measured replay so a "fix" that just inflates the estimate cannot pass.
"""

import pytest

from luxpower import db as ldb
from luxpower import optimizer as lpo
from luxpower import post_analysis as pa
from luxpower import trial_log as tl

# Measured plan-vs-actual for the five days with a live 15:30 SoC (13-17 Oct 2026).
# virtual_soc is the PASS_2 evaluation SoC from optimizer_history.
REPLAY = [
    # (day, exportable_kwh, eval_soc_pct, actual_peak_export_kwh)
    ("2026-10-13", 5.63, 99.0, 2.733),
    ("2026-10-14", 5.92, 98.0, 2.299),
    ("2026-10-15", 6.22, 99.0, 2.579),
    ("2026-10-16", 5.53, 100.0, 3.247),
    ("2026-10-17", 5.80, 100.0, 1.912),
]


# --- the physics -------------------------------------------------------------------


def test_clamps_plan_export_to_what_the_floor_allows():
    assert lpo.effective_export_kwh(5.63, 99.0, 70.0) == pytest.approx(2.668, abs=0.001)


def test_does_not_touch_an_export_that_already_fits_under_the_cap():
    assert lpo.effective_export_kwh(2.0, 99.0, 70.0) == pytest.approx(2.0)


@pytest.mark.parametrize("eval_soc,floor", [(70.0, 70.0), (60.0, 70.0), (20.0, 25.0)])
def test_returns_zero_when_there_is_nothing_above_the_floor(eval_soc, floor):
    assert lpo.effective_export_kwh(5.63, eval_soc, floor) == 0.0


def test_plan_reserve_above_the_device_limit_binds():
    """A plan that reserves more than the device limit can only sell the difference."""
    assert lpo.effective_export_kwh(5.63, 99.0, 80.0) == pytest.approx(1.748, abs=0.001)
    assert lpo.effective_export_kwh(5.63, 99.0, 80.0) < lpo.effective_export_kwh(5.63, 99.0, 70.0)


@pytest.mark.parametrize("args", [(None, 99.0, 70.0), (5.63, None, 70.0), (5.63, 99.0, None)])
def test_missing_input_is_none_not_zero(args):
    """None means 'unknown', 0.0 means 'nothing sellable' - they must not be confused."""
    assert lpo.effective_export_kwh(*args) is None


def test_uses_discharge_efficiency_not_round_trip():
    """Each kWh delivered to the grid draws 1/ETA_DISCHARGE from the pack, not 1/ETA_RTL."""
    value = lpo.effective_export_kwh(99.0, 99.0, 70.0)
    assert value == pytest.approx(2.668, abs=0.001)
    assert value != pytest.approx(10.0 * 0.29 * lpo.ETA_RTL, abs=0.001)


# --- which floor applies -----------------------------------------------------------


@pytest.mark.parametrize(
    "plan_reserve,expected", [(None, 70.0), (30.0, 70.0), (70.0, 70.0), (75.0, 75.0), (100.0, 100.0)]
)
def test_floor_is_the_highest_of_plan_reserve_and_device_limit(plan_reserve, expected):
    assert tl.export_floor_percent(plan_reserve) == expected


def test_floor_falls_back_to_the_command_floor_constant():
    """With no plan reserve and no device limit the 25 % command floor is the bound."""
    assert tl.export_floor_percent(None, device_limit=None) == lpo.FORCED_DISCHARGE_MIN_SOC_PERCENT
    assert lpo.DEVICE_FORCED_DISCHARGE_SOC_LIMIT == 70.0


# --- persistence and grading -------------------------------------------------------


def test_trial_fields_carry_both_raw_and_effective_export():
    for field in (
        "expected_export_kwh",
        "expected_export_effective_kwh",
        "actual_export_kwh_peak",
        "export_err_pct",
        "export_err_effective_pct",
    ):
        assert field in tl.FIELDS


def test_unscored_fields_null_the_new_columns_too():
    """A FAULTED day must not publish an effective export or its error.

    The pre-existing nulling set is unchanged: `expected_export_kwh` and
    `actual_export_kwh_peak` are raw provenance and stay (tests/test_luxpower_optimizer_trial_log.py
    pins that). Only the scored columns and the two new ones are cleared.
    """
    row = {
        "expected_export_kwh": 5.63,
        "expected_export_effective_kwh": 2.668,
        "actual_export_kwh_peak": 2.733,
        "export_err_pct": -51.5,
        "export_err_effective_pct": 2.4,
        "cash_err_gbp": -0.2,
        "soc_err_pts": 60.0,
    }
    out = tl.null_unscored_fields(dict(row))

    for field in ("export_err_pct", "export_err_effective_pct", "cash_err_gbp", "soc_err_pts"):
        assert out[field] is None, field
    assert out["expected_export_kwh"] == 5.63, "raw plan figure is not scored, so it stays"
    assert out["actual_export_kwh_peak"] == 2.733


def test_ratio_grades_against_the_effective_denominator():
    m = pa.compute_metrics(
        expected_solar_kwh=10.0,
        actual_solar_kwh=10.0,
        expected_load_kwh=10.0,
        actual_load_kwh=10.0,
        expected_soc_pct=98.0,
        actual_soc_pct=98.0,
        expected_gbp=0.95,
        realized_gbp=0.35,
        expected_gbp_effective=0.54,
    )
    assert m["expected_gbp"] == 0.95, "the raw plan expectation is retained beside the graded one"
    assert m["expected_gbp_effective"] == 0.54
    assert m["realization_ratio"] == pytest.approx(0.648, abs=0.001)


def test_ratio_falls_back_to_the_raw_expectation_when_no_effective_figure_exists():
    m = pa.compute_metrics(
        expected_solar_kwh=1.0,
        actual_solar_kwh=1.0,
        expected_load_kwh=1.0,
        actual_load_kwh=1.0,
        expected_soc_pct=50.0,
        actual_soc_pct=50.0,
        expected_gbp=0.50,
        realized_gbp=0.25,
    )
    assert m["realization_ratio"] == pytest.approx(0.5)
    assert m["expected_gbp_effective"] is None


def test_schema_v5_adds_the_columns_and_is_idempotent(tmp_path):
    path = str(tmp_path / "v5.db")
    con = ldb.connect(path)
    try:
        ldb.ensure_schema(con)
        ldb.ensure_schema(con)  # a second open must be a no-op, not an ALTER crash

        def cols(table):
            return {r[1] for r in con.execute(f"pragma table_info({table})")}

        assert {"expected_export_effective_kwh", "export_err_effective_pct"} <= cols("trial_log")
        assert "expected_gbp_effective" in cols("post_analysis")
        assert "forced_discharge_reserve_soc" in cols("optimizer_history")
        assert con.execute("pragma user_version").fetchone()[0] == ldb.SCHEMA_VERSION
        # The published 21-column CSV view is a read contract: it must not grow.
        assert len([r for r in con.execute("pragma table_info(v_optimizer_history_csv)")]) == 21
    finally:
        con.close()


# --- measured replay ---------------------------------------------------------------


def test_replay_13_to_17_oct_effective_error_collapses():
    """Hand-checked against the live store: the cap explains ~all of the export miss.

    Tolerances are post-hoc, not tuned to the fix: 17 Oct still misses by -31 % because the
    peak window was cut short that evening, which no floor-aware estimate can see. The test
    only demands that the artefact class (mean |error| 56 points) becomes noise (<= 20).
    """
    raw, effective = [], []
    for day, exportable, eval_soc, actual in REPLAY:
        floor = tl.export_floor_percent(None)
        eff = lpo.effective_export_kwh(exportable, eval_soc, floor)
        assert eff is not None
        raw.append(abs((actual - exportable) / exportable * 100.0))
        effective.append(abs((actual - eff) / eff * 100.0))
        assert abs((actual - eff) / eff * 100.0) <= 35.0, f"{day}: effective estimate still {eff}"

    assert sum(raw) / len(raw) == pytest.approx(55.9, abs=0.5), "the recorded artefact"
    assert sum(effective) / len(effective) <= 20.0
    assert sum(raw) / len(raw) - sum(effective) / len(effective) >= 25.0
