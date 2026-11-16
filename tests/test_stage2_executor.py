"""Offline unit tests for Stage 2 plan -> change-set dry-run executor (TASK-70).

All tests run 100% offline using ``tests/fixtures/planner_golden.json`` and
``tests/fixtures/wmanage_remote_read_*.json``.
"""

from __future__ import annotations

import copy
import json
import pathlib

import pytest

from luxpower import optimizer as lpo
from luxpower import stage2_executor as s2

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
FIXTURES_DIR = pathlib.Path(__file__).resolve().parent / "fixtures"
MODULE_PATH = REPO_ROOT / "src" / "luxpower" / "stage2_executor.py"


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def merged_snapshot() -> dict:
    snap = load_fixture("wmanage_remote_read_0_127.json")
    snap.update(load_fixture("wmanage_remote_read_127_127.json"))
    return snap


# --- AC charge plans (PASS_1_MORNING) --------------------------------------------

def test_pass1_typical_against_wmanage_snapshot_emits_exact_soc_limit_diff():
    golden = load_fixture("planner_golden.json")
    plan = golden["pass1_dry_run_typical"]["plan"]
    snapshot = load_fixture("wmanage_remote_read_0_127.json")

    cs = s2.build_change_set(plan, snapshot)

    assert cs.dry_run is True
    assert cs.mode == "PASS_1_MORNING"
    assert cs.inverter_sn == "2232005016"
    assert cs.noop is False
    assert [c.to_dict() for c in cs.changes] == [
        {
            "param": "HOLD_AC_CHARGE_SOC_LIMIT",
            "current_value": 100,
            "target_value": 58,
            "category": "ac_charge_soc_limit",
            "changed": True,
        }
    ]
    assert len(cs.unchanged) == 5
    assert all(u.changed is False for u in cs.unchanged)
    assert cs.summary["changed_count"] == 1
    assert cs.summary["unchanged_count"] == 5
    assert cs.summary["categories_changed"] == ["ac_charge_soc_limit"]


def test_pass1_calibrated_rounds_fractional_target_soc():
    golden = load_fixture("planner_golden.json")
    plan = golden["pass1_dry_run_calibrated"]["plan"]
    snapshot = merged_snapshot()

    result = s2.dry_run_plan(plan, snapshot)

    assert result["dry_run"] is True
    assert result["changes"] == [
        {
            "param": "HOLD_AC_CHARGE_SOC_LIMIT",
            "current_value": 100,
            "target_value": 57,
            "category": "ac_charge_soc_limit",
            "changed": True,
        }
    ]


def test_pass1_execute_plan_still_forces_dry_run_true():
    golden = load_fixture("planner_golden.json")
    plan = golden["pass1_execute_typical"]["plan"]
    assert plan["dry_run"] is False

    result = s2.dry_run_plan(plan, load_fixture("wmanage_remote_read_0_127.json"))

    assert result["dry_run"] is True
    assert len(result["changes"]) == 1
    assert result["changes"][0]["param"] == "HOLD_AC_CHARGE_SOC_LIMIT"


def test_pass1_full_ac_charge_diff_covers_enable_window_and_soc():
    golden = load_fixture("planner_golden.json")
    plan = golden["pass1_dry_run_typical"]["plan"]
    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    snapshot["FUNC_AC_CHARGE"] = False
    snapshot["HOLD_AC_CHARGE_START_HOUR"] = "01"
    snapshot["HOLD_AC_CHARGE_START_MINUTE"] = "30"
    snapshot["HOLD_AC_CHARGE_END_HOUR"] = "04"
    snapshot["HOLD_AC_CHARGE_END_MINUTE"] = "30"

    cs = s2.build_change_set(plan, snapshot)

    assert cs.dry_run is True
    assert [c.to_dict() for c in cs.changes] == [
        {
            "param": "FUNC_AC_CHARGE",
            "current_value": False,
            "target_value": True,
            "category": "ac_charge_enable",
            "changed": True,
        },
        {
            "param": "HOLD_AC_CHARGE_START_HOUR",
            "current_value": "01",
            "target_value": "02",
            "category": "ac_charge_window",
            "changed": True,
        },
        {
            "param": "HOLD_AC_CHARGE_START_MINUTE",
            "current_value": "30",
            "target_value": "00",
            "category": "ac_charge_window",
            "changed": True,
        },
        {
            "param": "HOLD_AC_CHARGE_END_HOUR",
            "current_value": "04",
            "target_value": "05",
            "category": "ac_charge_window",
            "changed": True,
        },
        {
            "param": "HOLD_AC_CHARGE_END_MINUTE",
            "current_value": "30",
            "target_value": "00",
            "category": "ac_charge_window",
            "changed": True,
        },
        {
            "param": "HOLD_AC_CHARGE_SOC_LIMIT",
            "current_value": 100,
            "target_value": 58,
            "category": "ac_charge_soc_limit",
            "changed": True,
        },
    ]
    assert cs.unchanged == []


# --- Forced discharge plans (PASS_2_EVENING) -------------------------------------

def test_pass2_export_plan_diffs_forced_discharge_soc_limit():
    golden = load_fixture("planner_golden.json")
    plan = copy.deepcopy(golden["pass2_execute"]["plan"])
    plan["exportable_surplus_kwh"] = 2.4
    plan["forced_discharge_reserve_soc"] = 55.0
    snapshot = load_fixture("wmanage_remote_read_0_127.json")

    cs = s2.build_change_set(plan, snapshot)

    assert cs.dry_run is True
    assert cs.mode == "PASS_2_EVENING"
    assert cs.noop is False
    assert [c.to_dict() for c in cs.changes] == [
        {
            "param": "HOLD_FORCED_DISCHG_SOC_LIMIT",
            "current_value": 70,
            "target_value": 55,
            "category": "forced_discharge_soc_limit",
            "changed": True,
        }
    ]
    assert {u.param for u in cs.unchanged} == {
        "FUNC_FORCED_DISCHG_EN",
        "HOLD_FORCED_DISCHARGE_START_HOUR",
        "HOLD_FORCED_DISCHARGE_START_MINUTE",
        "HOLD_FORCED_DISCHARGE_END_HOUR",
        "HOLD_FORCED_DISCHARGE_END_MINUTE",
    }


def test_pass2_golden_no_surplus_disables_active_forced_discharge():
    golden = load_fixture("planner_golden.json")
    plan = golden["pass2_dry_run_no_drift"]["plan"]
    snapshot = load_fixture("wmanage_remote_read_0_127.json")

    cs = s2.build_change_set(plan, snapshot)

    assert cs.dry_run is True
    assert [c.to_dict() for c in cs.changes] == [
        {
            "param": "FUNC_FORCED_DISCHG_EN",
            "current_value": True,
            "target_value": False,
            "category": "forced_discharge_enable",
            "changed": True,
        }
    ]


def test_pass2_full_forced_discharge_diff_covers_enable_soc_and_window():
    golden = load_fixture("planner_golden.json")
    plan = copy.deepcopy(golden["pass2_dry_run_calibration_event"]["plan"])
    plan["exportable_surplus_kwh"] = 3.2
    plan["forced_discharge_reserve_soc"] = 60.0

    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    snapshot["FUNC_FORCED_DISCHG_EN"] = False
    snapshot["HOLD_FORCED_DISCHG_SOC_LIMIT"] = 70
    snapshot["HOLD_FORCED_DISCHARGE_START_HOUR"] = "17"
    snapshot["HOLD_FORCED_DISCHARGE_END_MINUTE"] = "30"

    cs = s2.build_change_set(plan, snapshot)

    assert [c.to_dict() for c in cs.changes] == [
        {
            "param": "FUNC_FORCED_DISCHG_EN",
            "current_value": False,
            "target_value": True,
            "category": "forced_discharge_enable",
            "changed": True,
        },
        {
            "param": "HOLD_FORCED_DISCHG_SOC_LIMIT",
            "current_value": 70,
            "target_value": 60,
            "category": "forced_discharge_soc_limit",
            "changed": True,
        },
        {
            "param": "HOLD_FORCED_DISCHARGE_START_HOUR",
            "current_value": "17",
            "target_value": "16",
            "category": "forced_discharge_window",
            "changed": True,
        },
        {
            "param": "HOLD_FORCED_DISCHARGE_END_MINUTE",
            "current_value": "30",
            "target_value": "00",
            "category": "forced_discharge_window",
            "changed": True,
        },
    ]


# --- Hold / no-op plans ----------------------------------------------------------

def test_pass1_infeasible_matching_snapshot_is_noop():
    golden = load_fixture("planner_golden.json")
    plan = golden["pass1_infeasible_low_solar"]["plan"]
    snapshot = load_fixture("wmanage_remote_read_0_127.json")

    cs = s2.build_change_set(plan, snapshot)

    assert cs.dry_run is True
    assert cs.changes == []
    assert cs.noop is True
    assert len(cs.unchanged) == 6
    assert cs.summary["noop"] is True
    assert cs.summary["changed_count"] == 0
    assert "no-op" in cs.summary["message"]


def test_pass1_hold_when_ac_charge_already_disabled_is_noop():
    golden = load_fixture("planner_golden.json")
    plan = copy.deepcopy(golden["pass1_dry_run_typical"]["plan"])
    plan["anchor_soc"] = 75.0
    plan["target_cutoff_soc"] = 75.0

    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    snapshot["FUNC_AC_CHARGE"] = False

    cs = s2.build_change_set(plan, snapshot)

    assert cs.dry_run is True
    assert cs.changes == []
    assert cs.noop is True
    assert [u.to_dict() for u in cs.unchanged] == [
        {
            "param": "FUNC_AC_CHARGE",
            "current_value": False,
            "target_value": False,
            "category": "ac_charge_enable",
            "changed": False,
        }
    ]


def test_pass2_no_surplus_when_already_disabled_is_noop():
    golden = load_fixture("planner_golden.json")
    plan = golden["pass2_dry_run_no_drift"]["plan"]
    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    snapshot["FUNC_FORCED_DISCHG_EN"] = False

    cs = s2.build_change_set(plan, snapshot)

    assert cs.dry_run is True
    assert cs.changes == []
    assert cs.noop is True


def test_pass2_export_matching_snapshot_is_noop():
    golden = load_fixture("planner_golden.json")
    plan = copy.deepcopy(golden["pass2_execute"]["plan"])
    plan["exportable_surplus_kwh"] = 1.8
    plan["forced_discharge_reserve_soc"] = 70.0
    snapshot = load_fixture("wmanage_remote_read_0_127.json")

    cs = s2.build_change_set(plan, snapshot)

    assert cs.dry_run is True
    assert cs.changes == []
    assert cs.noop is True
    assert len(cs.unchanged) == 6


# --- Determinism, input immutability & snapshot formats --------------------------

def test_output_is_deterministic_json_and_never_mutates_inputs():
    golden = load_fixture("planner_golden.json")
    plan = golden["pass1_dry_run_typical"]["plan"]
    snapshot = {"success": True, "params": load_fixture("wmanage_remote_read_0_127.json")}

    plan_before = copy.deepcopy(plan)
    snap_before = copy.deepcopy(snapshot)

    first = s2.dry_run_plan(plan, snapshot)
    second = s2.dry_run_plan(plan, snapshot)

    assert first == second
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    assert first["dry_run"] is True
    assert plan == plan_before
    assert snapshot == snap_before


def test_all_golden_scenarios_execute_cleanly_offline():
    golden = load_fixture("planner_golden.json")
    snapshot = merged_snapshot()

    for name, scenario in golden.items():
        result = s2.dry_run_plan(scenario["plan"], snapshot)
        assert result["dry_run"] is True, name
        assert isinstance(result["changes"], list), name
        assert isinstance(result["unchanged"], list), name


def test_equivalent_types_in_snapshot_do_not_produce_spurious_diffs():
    golden = load_fixture("planner_golden.json")
    plan = golden["pass1_infeasible_low_solar"]["plan"]
    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    snapshot["HOLD_AC_CHARGE_START_HOUR"] = 2
    snapshot["HOLD_AC_CHARGE_START_MINUTE"] = 0
    snapshot["HOLD_AC_CHARGE_SOC_LIMIT"] = "100"

    cs = s2.build_change_set(plan, snapshot)
    assert cs.changes == []


# --- Policy, allowlist, and validation guards ------------------------------------

def test_refuses_forced_discharge_below_commanded_floor():
    golden = load_fixture("planner_golden.json")
    plan = copy.deepcopy(golden["pass2_execute"]["plan"])
    plan["exportable_surplus_kwh"] = 2.0
    plan["forced_discharge_reserve_soc"] = lpo.FORCED_DISCHARGE_MIN_SOC_PERCENT - 1.0
    snapshot = load_fixture("wmanage_remote_read_0_127.json")

    with pytest.raises(s2.SafetyPolicyError, match="safety floor"):
        s2.build_change_set(plan, snapshot)


def test_refuses_unallowlisted_category_in_plan():
    golden = load_fixture("planner_golden.json")
    plan = copy.deepcopy(golden["pass1_dry_run_typical"]["plan"])
    plan["allowlist"] = [*plan["allowlist"], "grid_export_power"]
    snapshot = load_fixture("wmanage_remote_read_0_127.json")

    with pytest.raises(s2.AllowlistViolationError, match="unapproved categories"):
        s2.build_change_set(plan, snapshot)


def test_restricted_plan_allowlist_skips_omitted_categories():
    golden = load_fixture("planner_golden.json")
    plan = copy.deepcopy(golden["pass1_dry_run_typical"]["plan"])
    plan["allowlist"] = ["ac_charge_enable", "ac_charge_window"]
    snapshot = load_fixture("wmanage_remote_read_0_127.json")

    cs = s2.build_change_set(plan, snapshot)
    assert cs.changes == []


def test_missing_parameter_in_snapshot_raises_missing_parameter_error():
    golden = load_fixture("planner_golden.json")
    plan = golden["pass1_dry_run_typical"]["plan"]
    # Registers 127+ only do not carry 0-127 AC charge parameters.
    snapshot_127 = load_fixture("wmanage_remote_read_127_127.json")

    with pytest.raises(s2.MissingParameterError, match="missing from snapshot"):
        s2.build_change_set(plan, snapshot_127)


def test_rejects_failed_snapshot_and_unknown_mode():
    golden = load_fixture("planner_golden.json")
    plan = copy.deepcopy(golden["pass1_dry_run_typical"]["plan"])
    snapshot = load_fixture("wmanage_remote_read_0_127.json")

    with pytest.raises(s2.Stage2ExecutorError, match="success=false"):
        s2.build_change_set(plan, {"success": False})

    plan["mode"] = "UNKNOWN_PASS"
    with pytest.raises(s2.Stage2ExecutorError, match="unsupported plan mode"):
        s2.build_change_set(plan, snapshot)


# --- No write endpoints / no network invariant -----------------------------------

def test_module_contains_no_write_endpoints_or_network_clients():
    source = MODULE_PATH.read_text(encoding="utf-8")
    for forbidden in (
        "remoteSet",
        "functionControl",
        "bitParamControl",
        "writeTime",
        "urllib",
        "http.client",
        "socket",
        "websockets",
    ):
        assert forbidden not in source, f"unexpected token {forbidden!r} in {MODULE_PATH}"
