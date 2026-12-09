"""TDD contracts for Issue #13: pure deterministic planner engine (`luxpower.planner`).

Verifies:
1. AST purity (zero network, subprocess, filesystem, or luxpower.* imports; no open/print).
2. Clean isolated subprocess import with zero stderr and no I/O modules loaded.
3. Pure math & deterministic Pass 1 / Pass 2 behavior without any mocks or I/O.
4. Backward-compatible re-exports from `luxpower.optimizer` and untouched `WRITE_ALLOWLIST`.
"""
from __future__ import annotations

import ast
import datetime
import os
import subprocess
import sys
from pathlib import Path

import pytest

from luxpower import optimizer as opt
from luxpower import planner

REPO_ROOT = Path(__file__).resolve().parent.parent
PLANNER_PATH = REPO_ROOT / "src" / "luxpower" / "planner.py"

FORBIDDEN_IMPORTS = {
    "asyncio",
    "http",
    "io",
    "json",
    "luxpower",
    "os",
    "pathlib",
    "shutil",
    "socket",
    "sqlite3",
    "subprocess",
    "sys",
    "urllib",
    "websockets",
}


# --- 1. Purity & zero-I/O contracts -------------------------------------------

def test_planner_ast_has_zero_io_imports_or_side_effect_calls() -> None:
    tree = ast.parse(PLANNER_PATH.read_text(encoding="utf-8"), filename=str(PLANNER_PATH))
    imported_roots: set[str] = set()
    forbidden_calls: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                imported_roots.add("luxpower")
            elif node.module:
                imported_roots.add(node.module.split(".")[0])
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"open", "print"}
        ):
            forbidden_calls.append(node.func.id)

    leaked = sorted(imported_roots & FORBIDDEN_IMPORTS)
    assert not leaked, f"planner.py must not import I/O or luxpower modules: {leaked}"
    assert not forbidden_calls, f"planner.py must not call open/print: {forbidden_calls}"


def test_planner_imports_cleanly_without_io_modules_in_fresh_interpreter() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    code = (
        "import sys, luxpower.planner as p; "
        "bad = [m for m in ('websockets', 'sqlite3', 'urllib.request', 'luxpower.db', 'luxpower.ha', 'luxpower.common') if m in sys.modules]; "
        "assert not bad, f'unexpected modules loaded: {bad}'; "
        "assert p.BATTERY_CAPACITY_KWH == 10.0"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert proc.stderr == "", f"importing luxpower.planner emitted stderr: {proc.stderr!r}"


# --- 2. Tariff & arbitrage math -----------------------------------------------

def test_resolve_tariffs_pre_post_and_overrides() -> None:
    pre = planner.resolve_tariffs(datetime.date(2026, 10, 18))
    assert pre["schedule_tier"] == "PRE_OCT_19_2026"
    assert pre["import_offpeak_p"] == 14.608
    assert pre["export_peak_p"] == 29.005
    assert pre["import_peak_p"] == 34.076

    post = planner.resolve_tariffs(datetime.date(2026, 10, 19))
    assert post["schedule_tier"] == "POST_OCT_19_2026"
    assert post["import_offpeak_p"] == 16.088
    assert post["export_peak_p"] == 30.164
    assert post["import_peak_p"] == 37.203

    overridden = planner.resolve_tariffs(
        datetime.date(2026, 10, 19),
        import_offpeak_override=12.5,
        export_peak_override=35.0,
        import_peak_override=40.0,
    )
    assert overridden["import_offpeak_p"] == 12.5
    assert overridden["export_peak_p"] == 35.0
    assert overridden["import_peak_p"] == 40.0


def test_arbitrage_and_effective_export_math() -> None:
    assert planner.is_arbitrage_profitable(29.005, 14.608) is True
    assert planner.is_arbitrage_profitable(15.0, 14.608) is False
    # Negative spread is reported as a real loss, never clamped to 0.
    assert planner.arbitrage_savings_gbp(5.0, 10.0, 20.0) < 0.0
    assert planner.effective_export_kwh(None, 80.0, 25.0) is None
    assert planner.effective_export_kwh(10.0, 80.0, 25.0) == round(10.0 * (80.0 - 25.0) / 100.0 * planner.ETA_DISCHARGE, 3)


# --- 3. Reserve & trajectory math ---------------------------------------------

def test_forced_discharge_reserve_and_charge_search_and_morning_sim() -> None:
    load = {h: 0.5 for h in range(24)}
    solar = {h: (1.5 if 10 <= h <= 15 else 0.0) for h in range(24)}

    reserve = planner.forced_discharge_reserve_soc(load, solar, 1.0)
    assert planner.FORCED_DISCHARGE_MIN_SOC_PERCENT <= reserve <= 100.0

    charge = planner.required_grid_charge_for(40.0, solar, load, 1.0, 2.0)
    assert charge is not None and charge >= 0.0

    infeasible = planner.required_grid_charge_for(
        20.0,
        {h: 0.0 for h in range(24)},
        {h: 2.0 for h in range(24)},
        1.0,
        2.0,
    )
    assert infeasible is None

    soc_1530 = planner.simulate_morning_to_1530(80.0, solar, load, 1.0, 2.0)
    assert 20.0 <= soc_1530 <= 100.0


# --- 4. Pure forecast parsing & calibration math ------------------------------

def test_parse_forecast_entries_filters_scales_and_caps() -> None:
    day = datetime.date(2026, 10, 20)
    entries = [
        ("EW_EAST", {"wh_period": {"2026-10-20T12:00:00+00:00": 2000, "2026-10-21T12:00:00+00:00": 5000}, "watts": {}}),
        ("EW_WEST", {"wh_period": {}, "watts": {"2026-10-20T12:00:00+00:00": 1500}}),
        ("SOUTH", {"wh_period": {"2026-10-20T12:00:00+00:00": 9000}, "watts": {}}),
    ]
    group_spec = {"entries": ["EW_EAST", "EW_WEST"], "forecast_scale": 1.25, "cap_w": 3600.0}
    hourly, detail = planner.parse_forecast_entries(entries, day, "EW", group_spec)

    # (2.0 + 1.5) * 1.25 = 4.375 -> capped at 3.6 kWh (3600 W AC ceiling)
    assert hourly == {12: 3.6}
    assert detail["entries"]["SOUTH"]["used"] is False
    assert detail["entries"]["EW_EAST"]["used"] is True
    assert detail["entries"]["EW_WEST"]["used"] is True
    assert detail["scale"] == 1.25
    assert detail["cap_w"] == 3600.0


def test_resolve_forecast_fallback_group_fails_loud_when_empty() -> None:
    name, spec = planner.resolve_forecast_fallback_group("missing")
    assert name == "EW"
    assert spec["fallback"] is True
    assert spec["forecast_scale"] == 1.0

    with pytest.raises(planner.ForecastGroupConfigError):
        planner.resolve_forecast_fallback_group("missing", fallback_group=("EW", {"entries": []}))


def test_compute_solar_calibration_factor_filters_and_clamps() -> None:
    assert planner.compute_solar_calibration_factor([], current_parser_version=3) == (1.0, 0, "no_trial_log")

    rows = [
        {"forecast_parser_version": "2", "expected_solar_kwh": "10.0", "actual_solar_kwh": "30.0"},
        {"forecast_parser_version": "3", "expected_solar_kwh": "10.0", "actual_solar_kwh": "25.0", "notes": "NO_PASS1_ROW"},
        {"forecast_parser_version": "3", "expected_solar_kwh": "10.0", "actual_solar_kwh": "0.0", "data_quality": "FAULTED"},
        {"forecast_parser_version": "3", "expected_solar_kwh": "10.0", "actual_solar_kwh": "20.0"},
        {"forecast_parser_version": "3.0", "expected_solar_kwh": "10.0", "actual_solar_kwh": "20.0"},
        {"forecast_parser_version": "3", "expected_solar_kwh": "10.0", "actual_solar_kwh": "20.0"},
    ]
    # Median ratio is 2.0 -> clamped to 1.8
    factor, days, source = planner.compute_solar_calibration_factor(rows, current_parser_version=3)
    assert (factor, days, source) == (1.8, 3, "trial_log")


# --- 5. Pure Pass 1 / Pass 2 planning -----------------------------------------

def test_plan_pass1_and_pass2_return_structured_outcomes_and_warnings() -> None:
    base_ctx = {
        "mode": "PASS_1_MORNING",
        "dry_run": True,
        "operating_day": datetime.date(2026, 11, 17),
        "timestamp": "2026-11-17T02:00:35+00:00",
        "code_version": "testsha",
        "physical_soc": 22.0,
        "virtual_state": {"virtual_soc_1530": 38.0},
        "previous_virtual_end_of_day": 24.0,
        "import_offpeak_p": 14.608,
        "export_peak_p": 29.005,
        "load_profile": {h: (1.8 if 16 <= h <= 21 else 0.9) for h in range(24)},
        "solar_forecast": {h: (0.1 if 10 <= h <= 14 else 0.0) for h in range(24)},
        "forecast_detail": {"entries": {}},
        "raw_forecast_kwh": 0.5,
        "solar_factor": 1.0,
        "calibration_days": 0,
        "calibration_source": "insufficient_days",
        "total_solar_today": 0.5,
        "min_buffer_kwh": 2.0,
        "forced_discharge_reserve": 100.0,
    }

    p1 = planner.plan_pass1(base_ctx, forecast_parser_version=3, allowlist=opt.WRITE_ALLOWLIST)
    assert p1.record["feasible"] is False
    assert p1.record["status"] == "INFEASIBLE_FORECAST_DRY_RUN"
    assert any(w.startswith("INFEASIBLE FORECAST:") for w in p1.warnings)

    p2_ctx = dict(base_ctx, mode="PASS_2_EVENING", physical_soc=82.0)
    p2 = planner.plan_pass2(p2_ctx, forecast_parser_version=3, allowlist=opt.WRITE_ALLOWLIST)
    assert p2.record["calibration_event"] is True
    assert p2.record["status"] == "CALIBRATED_DRY_RUN_SUCCESS"
    assert any(w.startswith("CALIBRATION LOOP TRIGGERED:") for w in p2.warnings)


# --- 6. Backward compatibility & untouched WRITE_ALLOWLIST --------------------

def test_optimizer_re_exports_planner_symbols_and_keeps_write_allowlist() -> None:
    assert opt.arbitrage_savings_gbp is planner.arbitrage_savings_gbp
    assert opt.effective_export_kwh is planner.effective_export_kwh
    assert opt.forced_discharge_reserve_soc is planner.forced_discharge_reserve_soc
    assert opt.required_grid_charge_for is planner.required_grid_charge_for
    assert opt._simulate_morning_to_1530 is planner.simulate_morning_to_1530
    assert opt.ForecastGroupConfigError is planner.ForecastGroupConfigError
    assert opt.BATTERY_CAPACITY_KWH == planner.BATTERY_CAPACITY_KWH == 10.0
    assert opt.MIN_BUFFER_PERCENT == planner.MIN_BUFFER_PERCENT == 20.0
    assert opt.FORCED_DISCHARGE_MIN_SOC_PERCENT == planner.FORCED_DISCHARGE_MIN_SOC_PERCENT == 25.0
    assert opt.WRITE_ALLOWLIST == [
        "ac_charge_enable",
        "ac_charge_window",
        "ac_charge_soc_limit",
        "forced_discharge_enable",
        "forced_discharge_soc_limit",
        "forced_discharge_window",
    ]
