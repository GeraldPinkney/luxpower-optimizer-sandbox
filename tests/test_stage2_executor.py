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
            "param": "HOLD_AC_CHARGE_START_MINUTE",
            "current_value": "00",
            "target_value": "05",
            "category": "ac_charge_window",
            "changed": True,
        },
        {
            "param": "HOLD_AC_CHARGE_SOC_LIMIT",
            "current_value": 100,
            "target_value": 46,
            "category": "ac_charge_soc_limit",
            "changed": True,
        },
    ]
    assert len(cs.unchanged) == 4
    assert all(u.changed is False for u in cs.unchanged)
    assert cs.summary["changed_count"] == 2
    assert cs.summary["unchanged_count"] == 4
    assert cs.summary["categories_changed"] == ["ac_charge_window", "ac_charge_soc_limit"]


def test_pass1_calibrated_rounds_fractional_target_soc():
    golden = load_fixture("planner_golden.json")
    plan = golden["pass1_dry_run_calibrated"]["plan"]
    snapshot = merged_snapshot()

    result = s2.dry_run_plan(plan, snapshot)

    assert result["dry_run"] is True
    assert result["changes"] == [
        {
            "param": "HOLD_AC_CHARGE_START_MINUTE",
            "current_value": "00",
            "target_value": "05",
            "category": "ac_charge_window",
            "changed": True,
        },
        {
            "param": "HOLD_AC_CHARGE_SOC_LIMIT",
            "current_value": 100,
            "target_value": 45,
            "category": "ac_charge_soc_limit",
            "changed": True,
        },
    ]

    # Verify fractional rounding explicitly (45.8 -> 46 on pass1_dry_run_typical).
    frac_result = s2.dry_run_plan(golden["pass1_dry_run_typical"]["plan"], snapshot)
    soc_change = [c for c in frac_result["changes"] if c["param"] == "HOLD_AC_CHARGE_SOC_LIMIT"][0]
    assert soc_change["target_value"] == 46


def test_pass1_execute_plan_still_forces_dry_run_true():
    golden = load_fixture("planner_golden.json")
    plan = golden["pass1_execute_typical"]["plan"]
    assert plan["dry_run"] is False

    result = s2.dry_run_plan(plan, load_fixture("wmanage_remote_read_0_127.json"))

    assert result["dry_run"] is True
    assert [c["param"] for c in result["changes"]] == [
        "HOLD_AC_CHARGE_START_MINUTE",
        "HOLD_AC_CHARGE_SOC_LIMIT",
    ]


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
            "target_value": "05",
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
            "target_value": 46,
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
    plan["export_worthwhile"] = True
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
    plan["export_worthwhile"] = True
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
    snapshot["HOLD_AC_CHARGE_START_MINUTE"] = "05"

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
    plan["export_worthwhile"] = True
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
    snapshot["HOLD_AC_CHARGE_START_MINUTE"] = 5
    snapshot["HOLD_AC_CHARGE_SOC_LIMIT"] = "100"

    cs = s2.build_change_set(plan, snapshot)
    assert cs.changes == []


# --- Policy, allowlist, and validation guards ------------------------------------


def test_refuses_forced_discharge_below_commanded_floor():
    golden = load_fixture("planner_golden.json")
    plan = copy.deepcopy(golden["pass2_execute"]["plan"])
    plan["exportable_surplus_kwh"] = 2.0
    plan["export_worthwhile"] = True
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
    snapshot["HOLD_AC_CHARGE_START_MINUTE"] = "05"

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


# --- Hardened coercion, validation & branch coverage (#17) -----------------------


def test_unwrap_snapshot_and_validate_allowlist_errors():
    with pytest.raises(s2.Stage2ExecutorError, match="snapshot must be a mapping"):
        s2._unwrap_snapshot("bad")  # type: ignore[arg-type]

    assert s2._validate_allowlist({}) == set(lpo.WRITE_ALLOWLIST)

    with pytest.raises(s2.AllowlistViolationError, match="must be a sequence"):
        s2._validate_allowlist({"allowlist": "ac_charge_enable"})


@pytest.mark.parametrize("bad_time", [123, "0200", "02:00:00", "ab:cd", "24:00", "12:60", "-1:00"])
def test_parse_hhmm_and_parse_window_reject_invalid_inputs(bad_time):
    with pytest.raises(s2.Stage2ExecutorError):
        s2._parse_hhmm(bad_time, field_name="charge_window.start")


def test_parse_window_rejects_non_mapping():
    with pytest.raises(s2.Stage2ExecutorError, match="must be a mapping"):
        s2._parse_window(["02:00", "05:00"], field_name="charge_window")


def test_coerce_soc_percent_validation_and_floor_guards():
    for bad in (True, False, None, "abc", float("nan"), float("inf"), float("-inf")):
        with pytest.raises(s2.Stage2ExecutorError, match="must be numeric|finite"):
            s2._coerce_soc_percent(bad, field_name="soc", minimum=25.0)

    with pytest.raises(s2.Stage2ExecutorError, match="exceeds maximum"):
        s2._coerce_soc_percent(105.0, field_name="soc", minimum=25.0, maximum=100.0)

    # Triggers rounded < minimum branch when minimum is fractional (e.g. 25.4 -> round(25.4)=25 < 25.4)
    with pytest.raises(s2.SafetyPolicyError, match="refusing rounded"):
        s2._coerce_soc_percent(25.4, field_name="soc", minimum=25.4)


@pytest.mark.parametrize(
    ("param", "current", "target", "expected"),
    [
        ("FUNC_AC_CHARGE", 1, True, True),
        ("FUNC_AC_CHARGE", 0, False, True),
        ("FUNC_AC_CHARGE", 1.0, True, True),
        ("FUNC_AC_CHARGE", 2, True, False),
        ("FUNC_AC_CHARGE", "true", True, True),
        ("FUNC_AC_CHARGE", "1", True, True),
        ("FUNC_AC_CHARGE", "false", False, True),
        ("FUNC_AC_CHARGE", "0", False, True),
        ("FUNC_AC_CHARGE", "maybe", True, False),
        ("FUNC_AC_CHARGE", None, False, False),
        ("HOLD_AC_CHARGE_START_HOUR", "bad", "02", False),
        ("HOLD_AC_CHARGE_START_HOUR", "02", "02", True),
        ("HOLD_AC_CHARGE_START_MINUTE", "05", "05", True),
        ("HOLD_AC_CHARGE_SOC_LIMIT", True, 1, False),
        ("HOLD_AC_CHARGE_SOC_LIMIT", "not-a-num", 50, False),
        ("HOLD_AC_CHARGE_SOC_LIMIT", "50.0", 50, True),
        ("CUSTOM_STRING", "abc", "abc", True),
        ("CUSTOM_STRING", "abc", "def", False),
    ],
)
def test_values_equal_coercion_matrix(param, current, target, expected):
    assert s2._values_equal(param, current, target) is expected


def test_desired_targets_validation_and_subset_allowlist_branches():
    snapshot = merged_snapshot()

    with pytest.raises(s2.Stage2ExecutorError, match="plan must be a mapping"):
        s2.build_change_set("not-a-dict", snapshot)  # type: ignore[arg-type]

    # Pass 1 anchor/target validation
    for bad_plan in (
        {"mode": "PASS_1_MORNING", "anchor_soc": None, "target_cutoff_soc": 50.0},
        {"mode": "PASS_1_MORNING", "anchor_soc": True, "target_cutoff_soc": 50.0},
        {"mode": "PASS_1_MORNING", "anchor_soc": 40.0, "target_cutoff_soc": None},
        {"mode": "PASS_1_MORNING", "anchor_soc": 40.0, "target_cutoff_soc": False},
        {"mode": "PASS_1_MORNING", "anchor_soc": "bad", "target_cutoff_soc": 50.0},
    ):
        with pytest.raises(s2.Stage2ExecutorError):
            s2.build_change_set(bad_plan, snapshot)

    # Pass 1 subset allowlist omitting enable & window
    cs_p1 = s2.build_change_set(
        {
            "mode": "PASS_1_MORNING",
            "anchor_soc": 30.0,
            "target_cutoff_soc": 65.0,
            "charge_window": {"start": "02:00", "end": "05:00"},
            "allowlist": ["ac_charge_soc_limit"],
        },
        snapshot,
    )
    assert [c.param for c in cs_p1.changes + cs_p1.unchanged] == ["HOLD_AC_CHARGE_SOC_LIMIT"]

    # Pass 2 exportable_surplus_kwh None / bool / non-numeric and subset allowlists
    cs_p2_none = s2.build_change_set(
        {
            "mode": "PASS_2_EVENING",
            "exportable_surplus_kwh": None,
            "export_window": {"start": "16:00", "end": "19:00"},
            "forced_discharge_reserve_soc": 40.0,
            "allowlist": ["forced_discharge_enable"],
        },
        snapshot,
    )
    assert any(
        c.param == "FUNC_FORCED_DISCHG_EN" and c.target_value is False
        for c in cs_p2_none.changes + cs_p2_none.unchanged
    )

    for bad_surplus in (True, "invalid"):
        with pytest.raises(s2.Stage2ExecutorError, match="exportable_surplus_kwh must be numeric"):
            s2.build_change_set(
                {"mode": "PASS_2_EVENING", "exportable_surplus_kwh": bad_surplus},
                snapshot,
            )

    cs_p2_window_only = s2.build_change_set(
        {
            "mode": "PASS_2_EVENING",
            "exportable_surplus_kwh": 3.0,
            "export_window": {"start": "16:00", "end": "19:00"},
            "forced_discharge_reserve_soc": 40.0,
            "allowlist": ["forced_discharge_window"],
        },
        snapshot,
    )
    assert {c.category for c in cs_p2_window_only.changes + cs_p2_window_only.unchanged} == {"forced_discharge_window"}

    cs_p2_soc_only = s2.build_change_set(
        {
            "mode": "PASS_2_EVENING",
            "exportable_surplus_kwh": 3.0,
            "export_window": {"start": "16:00", "end": "19:00"},
            "forced_discharge_reserve_soc": 40.0,
            "allowlist": ["forced_discharge_soc_limit"],
        },
        snapshot,
    )
    assert [c.param for c in cs_p2_soc_only.changes + cs_p2_soc_only.unchanged] == ["HOLD_FORCED_DISCHG_SOC_LIMIT"]


def test_build_change_set_refuses_injected_unallowlisted_target(monkeypatch):
    snapshot = merged_snapshot()
    monkeypatch.setattr(
        s2,
        "_desired_targets_pass1",
        lambda plan, allowed: [("bad_cat", "BAD_PARAM", 1)],
    )
    with pytest.raises(s2.AllowlistViolationError, match="refusing unallowlisted target"):
        s2.build_change_set({"mode": "PASS_1_MORNING"}, snapshot)


def test_pass2_export_worthwhile_gates_forced_discharge_enable():
    """#69: export_worthwhile=False must refuse FUNC_FORCED_DISCHG_EN even with surplus > 0.5 kWh."""
    snapshot = merged_snapshot()
    snapshot["FUNC_FORCED_DISCHG_EN"] = True

    base_plan = {
        "mode": "PASS_2_EVENING",
        "exportable_surplus_kwh": 3.5,
        "export_window": {"start": "16:00", "end": "19:00"},
        "forced_discharge_reserve_soc": 40.0,
        "allowlist": list(s2.lpo.WRITE_ALLOWLIST),
    }

    # Unprofitable surplus -> must disable forced discharge (not enable it).
    cs_unprofitable = s2.build_change_set({**base_plan, "export_worthwhile": False}, snapshot)
    assert [c.to_dict() for c in cs_unprofitable.changes] == [
        {
            "param": "FUNC_FORCED_DISCHG_EN",
            "current_value": True,
            "target_value": False,
            "category": "forced_discharge_enable",
            "changed": True,
        }
    ]
    assert cs_unprofitable.unchanged == []

    # Profitable surplus -> enables forced discharge and emits reserve + window.
    snapshot_off = dict(snapshot, FUNC_FORCED_DISCHG_EN=False)
    cs_profitable = s2.build_change_set({**base_plan, "export_worthwhile": True}, snapshot_off)
    by_param = {c.param: c.target_value for c in cs_profitable.changes + cs_profitable.unchanged}
    assert by_param["FUNC_FORCED_DISCHG_EN"] is True
    assert by_param["HOLD_FORCED_DISCHG_SOC_LIMIT"] == 40

    # Non-bool export_worthwhile fails closed with Stage2ExecutorError.
    for bad_val in ("yes", 1, 0, None):
        with pytest.raises(s2.Stage2ExecutorError, match="export_worthwhile must be boolean"):
            s2.build_change_set({**base_plan, "export_worthwhile": bad_val}, snapshot)

    # Legacy plan without export_worthwhile key preserves backward compatibility.
    cs_legacy = s2.build_change_set(base_plan, snapshot_off)
    by_param_legacy = {c.param: c.target_value for c in cs_legacy.changes + cs_legacy.unchanged}
    assert by_param_legacy["FUNC_FORCED_DISCHG_EN"] is True

    # #120 golden scenarios directly exercise profitable vs unprofitable PASS_2 plans.
    golden = load_fixture("planner_golden.json")
    cs_gold_prof = s2.build_change_set(golden["pass2_profitable_export"]["plan"], snapshot_off)
    gold_prof_params = {c.param: c.target_value for c in cs_gold_prof.changes + cs_gold_prof.unchanged}
    assert gold_prof_params["FUNC_FORCED_DISCHG_EN"] is True

    cs_gold_unprof = s2.build_change_set(golden["pass2_unprofitable_surplus"]["plan"], snapshot)
    gold_unprof_params = {c.param: c.target_value for c in cs_gold_unprof.changes + cs_gold_unprof.unchanged}
    assert gold_unprof_params["FUNC_FORCED_DISCHG_EN"] is False
