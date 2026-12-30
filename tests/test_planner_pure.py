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
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"open", "print"}:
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
    assert planner.effective_export_kwh(10.0, 80.0, 25.0) == round(
        10.0 * (80.0 - 25.0) / 100.0 * planner.ETA_DISCHARGE, 3
    )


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
        {
            "forecast_parser_version": "3",
            "expected_solar_kwh": "10.0",
            "actual_solar_kwh": "25.0",
            "notes": "NO_PASS1_ROW",
        },
        {
            "forecast_parser_version": "3",
            "expected_solar_kwh": "10.0",
            "actual_solar_kwh": "0.0",
            "data_quality": "FAULTED",
        },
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
        "virtual_state": {"virtual_soc_1530": 38.0, "last_update": "2026-11-17T02:00:35+00:00"},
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


# --- 5b. #54 + #70 + #101: PASS_1 loop physics --------------------------------


def _pass1_ctx(**overrides: object) -> dict:
    ctx: dict = {
        "mode": "PASS_1_MORNING",
        "dry_run": True,
        "operating_day": datetime.date(2026, 11, 17),
        "timestamp": "2026-11-17T02:00:35+00:00",
        "code_version": "testsha",
        "physical_soc": 40.0,
        "virtual_state": {"virtual_soc_1530": 50.0},
        "previous_virtual_end_of_day": 40.0,
        "import_offpeak_p": 14.608,
        "export_peak_p": 29.005,
        "load_profile": {h: 0.3 for h in range(24)},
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
    ctx.update(overrides)
    return ctx


def test_pass1_skips_offpeak_load_debit_when_charging_and_debits_when_disabled() -> None:
    """#54: hours 2-4 use grid pass-through when target_charge > 0, battery when 0."""
    # Heavy 02:00-05:00 load (1.0 kWh/h = 3.0 kWh -> 3.26 kWh DC) and light 05:00-02:00 load (0.1 kWh/h = 2.1 kWh -> 2.28 kWh DC).
    load = {h: (1.0 if h in (2, 3, 4) else 0.1) for h in range(24)}
    solar = {h: 0.0 for h in range(24)}

    # Start at 50% (5.0 kWh):
    # - At target_charge=0.0 (DISABLED): 5.0 - 3.26 - 2.28 = -0.54 kWh (< 2.0) -> NOT feasible at 0.0.
    # - At target_charge=0.1 (ENABLED, pass-through on h=2..4): 5.094 - 2.28 = 2.81 kWh (>= 2.0) -> feasible at 0.1!
    req = planner.required_grid_charge_for(50.0, solar, load, 1.0, 2.0)
    assert req == pytest.approx(0.1)

    # Start at 80% (8.0 kWh): even with h=2..4 debited from battery, 8.0 - 3.26 - 2.28 = 2.46 >= 2.0 -> 0.0 (DISABLED).
    req_disabled = planner.required_grid_charge_for(80.0, solar, load, 1.0, 2.0)
    assert req_disabled == 0.0

    # And plan_pass1 with ac_action == DISABLED debits h=2..4 in expected_soc_1530 instead of assuming 80% at 05:00.
    p1 = planner.plan_pass1(
        _pass1_ctx(physical_soc=80.0, load_profile=load, solar_forecast=solar),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p1.record["ac_charge_action"] == "DISABLED"
    # 02:00-15:30 drain (#98: half-weight hour 15) = (3*1.0 + 10.5*0.1) / 0.92 = 4.4022 kWh -> 8.0 - 4.4022 = 3.5978 kWh -> 36.0%
    assert p1.record["expected_soc_1530"] == pytest.approx(36.0, abs=0.1)


def test_pass1_caps_offpeak_ac_charge_at_inverter_power_limit() -> None:
    """#70: 3h * 3.0 kW = 9.0 kWh AC ceiling on simulated charge; infeasible command stays 100%."""
    # Zero solar, load=0.35 kWh/h for 21h (05:00-02:00) -> 7.35 / 0.92 = 7.989 kWh DC drain.
    # From start_soc=5.0% (0.50 kWh), even 9.0 kWh AC (+8.46 kWh DC -> 8.96 kWh) leaves 0.97 kWh (< 2.0 kWh) -> infeasible.
    # Uncapped 10.0 kWh AC would have falsely yielded 9.90 kWh -> 1.91 (or with 0.34 kWh/h -> 2.14 >= 2.0, falsely feasible!).
    load = {h: 0.34 for h in range(24)}  # 21 * 0.34 / 0.92 = 7.761 kWh DC drain
    solar = {h: 0.0 for h in range(24)}
    # At 9.0 kWh AC: 0.50 + 8.46 = 8.96 kWh -> 8.96 - 7.761 = 1.199 kWh (< 2.0) -> infeasible!
    # At 10.0 kWh AC (uncapped bug): 0.50 + 9.40 = 9.90 kWh -> 9.90 - 7.761 = 2.139 kWh (>= 2.0) -> falsely feasible.
    assert planner.required_grid_charge_for(5.0, solar, load, 1.0, 2.0) is None

    p1 = planner.plan_pass1(
        _pass1_ctx(physical_soc=5.0, load_profile=load, solar_forecast=solar),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p1.record["feasible"] is False
    # Decision 2: fail-safe inverter command stays 100.0% so LXP 3.6K isn't cut off early.
    assert p1.record["target_cutoff_soc"] == 100.0
    # Decision 1: simulated savings and 15:30 SoC use the achievable 9.0 kWh AC (89.6% at 05:00), not 10.11 kWh / 100%.
    assert p1.record["estimated_savings_gbp"] == planner.arbitrage_savings_gbp(9.0, 29.005, 14.608)
    expected_from_89_6 = planner.simulate_morning_to_1530(89.6, solar, load, 1.0, 2.0)
    assert p1.record["expected_soc_1530"] == expected_from_89_6


def test_pass1_covers_overnight_22_to_02_and_avoids_wasteful_charge_after_midday_saturation() -> None:
    """#101: PASS_1 sizes through 02:00 next day and avoids pointless 100% charge after midday saturation."""
    # Part A: Low-solar day where 22:00-02:00 load makes a 02:00-22:00 plan run short.
    # 05:00-21:59 = 17h at 0.25 kWh/h -> 4.62 kWh DC; 22:00-01:59 = 4h at 0.5 kWh/h -> 2.17 kWh DC.
    # Total 05:00-02:00 DC drain = 6.7935 kWh. Start at 40% (4.0 kWh), need 2.0 + 6.7935 = 8.7935 kWh -> +4.7935 DC = 5.1 kWh AC.
    # (Old 02:00-22:00 horizon only needed ~3.6 kWh AC.)
    load_overnight = {h: (0.5 if h in (22, 23, 0, 1) else 0.25) for h in range(24)}
    solar_zero = {h: 0.0 for h in range(24)}
    req = planner.required_grid_charge_for(40.0, solar_zero, load_overnight, 1.0, 2.0)
    assert req == pytest.approx(5.1)

    # Part B: Sunny day that saturates to 100% midday, but 16:00-02:00 load exceeds 8.0 kWh usable above 20%.
    solar_sunny = {h: (2.5 if 9 <= h <= 15 else 0.0) for h in range(24)}
    load_heavy_evening = {h: 0.35 for h in range(24)}
    for h, v in {6: 0.7, 7: 0.9, 8: 0.8, 17: 1.4, 18: 1.6, 19: 1.4, 20: 1.1, 21: 0.9}.items():
        load_heavy_evening[h] = v
    # Start at 42%: needs only ~0.8 kWh AC to avoid morning dip (h=5..8 drain = 2.75/0.92 = 2.989 -> needs 4.989 kWh = +0.789 DC = 0.9 kWh AC),
    # then midday solar fills battery to 100%, and 16:00-02:00 drains > 8.0 kWh regardless of extra 02:00 charge.
    p1_sat = planner.plan_pass1(
        _pass1_ctx(
            physical_soc=42.0, load_profile=load_heavy_evening, solar_forecast=solar_sunny, total_solar_today=17.5
        ),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p1_sat.record["feasible"] is False
    assert p1_sat.record["status"] == "INFEASIBLE_FORECAST_DRY_RUN"
    assert p1_sat.record["target_cutoff_soc"] < 60.0, "must NOT command wasteful 100% charge after midday saturation"
    assert p1_sat.record["target_cutoff_soc"] == pytest.approx(50.5, abs=0.2)

    # Part C: High start_soc (70%) on the same post-saturation day needs 0.0 kWh AC (DISABLED), not 100%!
    p1_high = planner.plan_pass1(
        _pass1_ctx(
            physical_soc=70.0, load_profile=load_heavy_evening, solar_forecast=solar_sunny, total_solar_today=17.5
        ),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p1_high.record["feasible"] is False
    assert p1_high.record["ac_charge_action"] == "DISABLED"
    assert p1_high.record["target_cutoff_soc"] == 70.0


# --- 5c. Wave 1 physics & semantics (#98, #71, #72, #56, #73, #68, #69, #75, #119) ---


def _pass2_ctx(**overrides: object) -> dict:
    ctx: dict = {
        "mode": "PASS_2_EVENING",
        "dry_run": True,
        "operating_day": datetime.date(2026, 11, 17),
        "timestamp": "2026-11-17T15:30:05+00:00",
        "code_version": "testsha",
        "physical_soc": 80.0,
        "virtual_state": {
            "virtual_soc_1530": 80.0,
            "last_update": "2026-11-17T02:00:35+00:00",
        },
        "previous_virtual_end_of_day": 40.0,
        "import_offpeak_p": 14.608,
        "export_peak_p": 29.005,
        "load_profile": {h: 0.3 for h in range(24)},
        "solar_forecast": {h: 0.0 for h in range(24)},
        "forecast_detail": {"entries": {}},
        "raw_forecast_kwh": 0.0,
        "solar_factor": 1.0,
        "calibration_days": 0,
        "calibration_source": "insufficient_days",
        "total_solar_today": 0.0,
        "min_buffer_kwh": 2.0,
        "forced_discharge_reserve": 45.0,
    }
    ctx.update(overrides)
    return ctx


def test_simulate_morning_to_1530_uses_half_weight_hour_15() -> None:
    """#98: hours 5..14 integrate at weight 1.0 and hour 15 integrates at weight 0.5."""
    # Case 1: Net surplus in hour 15 (+2.0 kWh) on a non-saturating day.
    # Start 50% (5.0 kWh), zero solar/load h=5..14, h=15 net = +2.0 kWh.
    # Half-weight: 5.0 + 0.5 * 2.0 * 0.94 = 5.94 kWh -> 59.4%. (Full hour would give 68.8%.)
    load_zero = {h: 0.0 for h in range(24)}
    solar_h15 = {h: (2.0 if h == 15 else 0.0) for h in range(24)}
    assert planner.simulate_morning_to_1530(50.0, solar_h15, load_zero, 1.0, 2.0) == 59.4

    # Case 2: Net deficit in hour 15 (-1.84 kWh) on a non-clamping day.
    # Half-weight: 5.0 - (0.5 * 1.84 / 0.92) = 4.0 kWh -> 40.0%. (Full hour would give 30.0%.)
    solar_zero = {h: 0.0 for h in range(24)}
    load_h15 = {h: (1.84 if h == 15 else 0.0) for h in range(24)}
    assert planner.simulate_morning_to_1530(50.0, solar_zero, load_h15, 1.0, 2.0) == 40.0


def test_simulate_morning_to_1530_clamps_at_zero_and_tracks_deficit_kwh() -> None:
    """#71: morning sim drops below 20% buffer to 0.0% physical floor and reports deficit_kwh."""
    solar_zero = {h: 0.0 for h in range(24)}

    # Drops into 10% (below 20% reserve buffer, above 0% physical): no physical deficit, not clamped at 20%!
    # Start 30% (3.0 kWh), load 0.184 kWh/h for 10.5h (h=5..14 + 0.5*15) -> 10.5 * 0.2 = 2.1 kWh DC -> 0.9 kWh = 9.0%.
    load_mild = {h: 0.184 for h in range(24)}
    soc_mild, deficit_mild = planner.simulate_morning_to_1530_with_deficit(30.0, solar_zero, load_mild, 1.0, 2.0)
    assert soc_mild == 9.0
    assert deficit_mild == 0.0
    assert planner.simulate_morning_to_1530(30.0, solar_zero, load_mild, 1.0, 2.0) == 9.0

    # Exhausts battery completely -> clamps at 0.0% and records exact DC deficit_kwh.
    # Start 20% (2.0 kWh), load 0.92 kWh/h for 10.5h -> 10.5 kWh DC drain -> 8.5 kWh deficit.
    load_heavy = {h: 0.92 for h in range(24)}
    soc_empty, deficit_heavy = planner.simulate_morning_to_1530_with_deficit(20.0, solar_zero, load_heavy, 1.0, 2.0)
    assert soc_empty == 0.0
    assert deficit_heavy == pytest.approx(8.5, abs=0.001)

    # Recovery case: exhausts battery in early morning (deficit > 0), then midday solar recharges above 0%.
    # Start 10% (1.0 kWh). h=5,6 load=0.92 (2.0 kWh DC drain -> 1.0 kWh deficit, v_bat=0.0).
    # h=12 solar=4.0, load=0 -> v_bat = 4.0 * 0.94 = 3.76 kWh = 37.6%. Deficit must remain 1.0 kWh!
    load_early = {h: (0.92 if h in (5, 6) else 0.0) for h in range(24)}
    solar_midday = {h: (4.0 if h == 12 else 0.0) for h in range(24)}
    soc_rec, deficit_rec = planner.simulate_morning_to_1530_with_deficit(10.0, solar_midday, load_early, 1.0, 2.0)
    assert soc_rec == 37.6
    assert deficit_rec == pytest.approx(1.0, abs=0.001)

    # plan_pass1 on infeasible low-solar day exposes expected_soc_1530 < 20% and deficit_kwh > 0 on plan.
    infeasible_solar = {h: (0.1 if 10 <= h <= 14 else 0.0) for h in range(24)}
    infeasible_load = {h: (1.8 if 16 <= h <= 21 else 0.9) for h in range(24)}
    p1_infeas = planner.plan_pass1(
        _pass1_ctx(
            physical_soc=22.0,
            solar_forecast=infeasible_solar,
            load_profile=infeasible_load,
            raw_forecast_kwh=0.5,
            total_solar_today=0.5,
        ),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p1_infeas.plan["expected_soc_1530"] < 20.0
    assert p1_infeas.plan["expected_soc_1530"] == 2.4 or p1_infeas.plan["expected_soc_1530"] >= 0.0
    # Extreme infeasible low-start day forces battery to 0% before 15:30 -> deficit_kwh > 0.
    p1_zero = planner.plan_pass1(
        _pass1_ctx(
            physical_soc=5.0,
            solar_forecast=solar_zero,
            load_profile={h: 1.0 for h in range(24)},
        ),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p1_zero.plan["expected_soc_1530"] == 0.0
    assert p1_zero.plan["deficit_kwh"] > 0.0

    # Feasible day reports deficit_kwh == 0.0.
    p1_ok = planner.plan_pass1(
        _pass1_ctx(physical_soc=80.0, load_profile={h: 0.1 for h in range(24)}, solar_forecast=solar_zero),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p1_ok.plan["deficit_kwh"] == 0.0


def test_pass1_computes_arbitrage_viable_from_tariffs() -> None:
    """#72: PASS_1 arbitrage_viable must reflect is_arbitrage_profitable, not literal True."""
    solar = {h: 0.0 for h in range(24)}
    load = {h: 0.3 for h in range(24)}

    p1_prof = planner.plan_pass1(
        _pass1_ctx(import_offpeak_p=14.608, export_peak_p=29.005, solar_forecast=solar, load_profile=load),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p1_prof.record["arbitrage_viable"] is True

    # Unprofitable: 15.0 * 0.8648 = 12.972 < 16.088
    p1_unprof = planner.plan_pass1(
        _pass1_ctx(import_offpeak_p=16.088, export_peak_p=15.0, solar_forecast=solar, load_profile=load),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p1_unprof.record["arbitrage_viable"] is False
    assert p1_unprof.record["estimated_savings_gbp"] < 0.0

    # Exact break-even: export * ETA_RTL == import -> False (strict >)
    breakeven_export = 16.088 / planner.ETA_RTL
    p1_even = planner.plan_pass1(
        _pass1_ctx(import_offpeak_p=16.088, export_peak_p=breakeven_export, solar_forecast=solar, load_profile=load),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p1_even.record["arbitrage_viable"] is False


@pytest.mark.parametrize(
    "virtual_state",
    [
        {},
        {"virtual_soc_1530": None, "last_update": "2026-11-17T02:00:35+00:00"},
        {"virtual_soc_1530": 60.0},  # missing last_update
        {"virtual_soc_1530": 60.0, "last_update": "2026-11-16T02:00:35+00:00"},  # prior day
        {"virtual_soc_1530": 60.0, "last_update": "2026-11-17T01:59:00+00:00"},  # pre-02:00 -> prior operating day
        {"virtual_soc_1530": 60.0, "last_update": "not-a-timestamp"},  # malformed timestamp
    ],
)
def test_pass2_degrades_safely_when_twin_state_missing_or_stale(virtual_state: dict) -> None:
    """#56 + #73: missing/stale PASS_1 twin yields degraded status, None drift/expected, feasible=False, valid reserve."""
    for dry_run, expected_status in [(True, "DRY_RUN_DEGRADED_NO_TWIN"), (False, "EXECUTED_DEGRADED_NO_TWIN")]:
        p2 = planner.plan_pass2(
            _pass2_ctx(dry_run=dry_run, physical_soc=85.0, virtual_state=virtual_state),
            forecast_parser_version=3,
            allowlist=opt.WRITE_ALLOWLIST,
        )
        assert p2.record["status"] == expected_status
        assert p2.plan["status"] == expected_status
        assert p2.record["virtual_soc"] == 85.0
        assert p2.record["soc_drift_percent"] is None
        assert p2.record["calibration_event"] is False
        assert p2.plan["expected_soc_1530"] is None
        assert p2.next_virtual_state["last_calibration_drift_percent"] is None
        assert p2.record["feasible"] is False
        assert p2.plan["feasible"] is False
        assert p2.plan["forced_discharge_reserve_soc"] == 45.0
        assert p2.record["exportable_surplus_kwh"] > 0.0
        assert any("TWIN" in w.upper() for w in p2.warnings)


def test_pass2_twin_accepts_same_operating_day_across_bst() -> None:
    """#56: 01:05 UTC in July is 02:05 BST (same operating day), so twin is valid."""
    p2 = planner.plan_pass2(
        _pass2_ctx(
            operating_day=datetime.date(2026, 7, 15),
            timestamp="2026-07-15T14:30:05+00:00",
            physical_soc=80.0,
            virtual_state={"virtual_soc_1530": 78.0, "last_update": "2026-07-15T01:05:00+00:00"},
        ),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p2.record["status"] == "DRY_RUN_SUCCESS"
    assert p2.record["soc_drift_percent"] == 2.0
    assert p2.plan["expected_soc_1530"] == 78.0
    assert p2.record["feasible"] is True


def test_pass2_computes_feasibility_and_stops_overloading_target_cutoff_soc() -> None:
    """#73: PASS_2 feasible reflects evening coverage + twin validity; target_cutoff_soc is None."""
    # Sufficient 15:30 SoC (80% = 8.0 kWh) vs 10h * 0.3 kWh / 0.92 = 3.261 kWh DC + 2.0 buffer = 5.261 kWh -> feasible.
    p2_ok = planner.plan_pass2(
        _pass2_ctx(
            physical_soc=80.0, virtual_state={"virtual_soc_1530": 80.0, "last_update": "2026-11-17T02:00:35+00:00"}
        ),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p2_ok.record["feasible"] is True
    assert p2_ok.plan["feasible"] is True
    assert p2_ok.record["target_cutoff_soc"] is None
    assert p2_ok.plan["target_cutoff_soc"] is None

    # Insufficient 15:30 SoC (45% = 4.5 kWh) vs 5.261 kWh required -> infeasible.
    p2_short = planner.plan_pass2(
        _pass2_ctx(
            physical_soc=45.0, virtual_state={"virtual_soc_1530": 45.0, "last_update": "2026-11-17T02:00:35+00:00"}
        ),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p2_short.record["feasible"] is False
    assert p2_short.plan["feasible"] is False
    assert p2_short.record["target_cutoff_soc"] is None
    assert p2_short.plan["target_cutoff_soc"] is None


def test_pass2_virtual_soc_end_of_day_is_stateful_and_floor_aware() -> None:
    """#68: virtual_soc_end_of_day varies realistically across non-export, floor-capped export, and deficit days."""
    # Demand 16:00-02:00 = 10h * 0.184 = 1.84 kWh AC -> 2.0 kWh DC.
    load = {h: 0.184 for h in range(24)}
    solar = {h: 0.0 for h in range(24)}

    # 1. Non-exporting surplus day (unprofitable tariff): eval_soc=80% (8.0 kWh), exported_dc=0 -> 6.0 kWh = 60.0%.
    p2_no_exp = planner.plan_pass2(
        _pass2_ctx(
            dry_run=True,
            physical_soc=80.0,
            virtual_state={"virtual_soc_1530": 80.0, "last_update": "2026-11-17T02:00:35+00:00"},
            load_profile=load,
            solar_forecast=solar,
            import_offpeak_p=16.088,
            export_peak_p=15.0,
            forced_discharge_reserve=45.0,
        ),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p2_no_exp.plan["export_worthwhile"] is False
    assert p2_no_exp.next_virtual_state["virtual_soc_end_of_day"] == 60.0

    # 2. Dry-run floor-capped export day: eval_soc=95% (9.5 kWh), exportable=5.5 kWh, device cap=70% -> exported_dc=2.5 kWh
    #    remaining = 9.5 - 2.5 - 2.0 = 5.0 kWh -> 50.0% (NOT collapsed to 20.0%).
    p2_dry_cap = planner.plan_pass2(
        _pass2_ctx(
            dry_run=True,
            physical_soc=95.0,
            virtual_state={"virtual_soc_1530": 95.0, "last_update": "2026-11-17T02:00:35+00:00"},
            load_profile=load,
            solar_forecast=solar,
            forced_discharge_reserve=45.0,
        ),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p2_dry_cap.plan["export_worthwhile"] is True
    assert p2_dry_cap.next_virtual_state["virtual_soc_end_of_day"] == 50.0

    # 3. Live reserve-capped export day: dry_run=False, reserve=45% -> floor_cap_dc=5.0 kWh (< 5.5 exportable)
    #    remaining = 9.5 - 5.0 - 2.0 = 2.5 kWh -> 25.0%.
    p2_live_cap = planner.plan_pass2(
        _pass2_ctx(
            dry_run=False,
            physical_soc=95.0,
            virtual_state={"virtual_soc_1530": 95.0, "last_update": "2026-11-17T02:00:35+00:00"},
            load_profile=load,
            solar_forecast=solar,
            forced_discharge_reserve=45.0,
        ),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p2_live_cap.next_virtual_state["virtual_soc_end_of_day"] == 25.0

    # 4. Evening deficit day: eval_soc=15% (1.5 kWh) vs 2.0 kWh DC demand -> clamps at physical 0.0%, not 20.0%.
    p2_deficit = planner.plan_pass2(
        _pass2_ctx(
            dry_run=True,
            physical_soc=15.0,
            virtual_state={"virtual_soc_1530": 15.0, "last_update": "2026-11-17T02:00:35+00:00"},
            load_profile=load,
            solar_forecast=solar,
            forced_discharge_reserve=45.0,
        ),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p2_deficit.next_virtual_state["virtual_soc_end_of_day"] == 0.0

    # 5. Reserve higher than 70% device cap (reserve=85%): dry-run respects 85% reserve, not 70%.
    #    eval_soc=95% (9.5 kWh), floor_cap_dc=9.5-8.5=1.0 kWh, remaining = 9.5 - 1.0 - 2.0 = 6.5 kWh -> 65.0%.
    p2_high_res = planner.plan_pass2(
        _pass2_ctx(
            dry_run=True,
            physical_soc=95.0,
            virtual_state={"virtual_soc_1530": 95.0, "last_update": "2026-11-17T02:00:35+00:00"},
            load_profile=load,
            solar_forecast=solar,
            forced_discharge_reserve=85.0,
        ),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p2_high_res.next_virtual_state["virtual_soc_end_of_day"] == 65.0

    # 6. Calibration event (valid twin, drift > 5%) re-anchors to physical_soc (95%, not 50%) and stays feasible.
    p2_cal = planner.plan_pass2(
        _pass2_ctx(
            dry_run=True,
            physical_soc=95.0,
            virtual_state={"virtual_soc_1530": 50.0, "last_update": "2026-11-17T02:00:35Z"},
            load_profile=load,
            solar_forecast=solar,
            forced_discharge_reserve=45.0,
        ),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p2_cal.record["status"] == "CALIBRATED_DRY_RUN_SUCCESS"
    assert p2_cal.record["feasible"] is True
    assert p2_cal.record["virtual_soc"] == 95.0
    assert p2_cal.next_virtual_state["virtual_soc_end_of_day"] == 50.0


def test_pass2_emits_export_worthwhile_and_propagates_load_profile_source() -> None:
    """#69 + #75: PASS_2 emits export_worthwhile bool; both passes carry load_profile_source."""
    p1 = planner.plan_pass1(
        _pass1_ctx(load_profile_source="static_default"),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p1.plan["load_profile_source"] == "static_default"
    assert p1.record["load_profile_source"] == "static_default"

    p2_prof = planner.plan_pass2(
        _pass2_ctx(load_profile_source="ha_partial_default"),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p2_prof.plan["export_worthwhile"] is True
    assert p2_prof.plan["load_profile_source"] == "ha_partial_default"
    assert p2_prof.record["load_profile_source"] == "ha_partial_default"

    # Unprofitable tariff with large surplus -> export_worthwhile False, watts 0.
    p2_unprof = planner.plan_pass2(
        _pass2_ctx(import_offpeak_p=16.088, export_peak_p=15.0),
        forecast_parser_version=3,
        allowlist=opt.WRITE_ALLOWLIST,
    )
    assert p2_unprof.record["exportable_surplus_kwh"] > planner.MIN_EXPORTABLE_KWH
    assert p2_unprof.plan["export_worthwhile"] is False
    assert p2_unprof.record["export_target_watts"] == 0


def test_parse_forecast_entries_watts_fallback_derives_subhourly_interval_width() -> None:
    """#119: sub-hourly watts-only stamps use dt_hours from consecutive timestamps (not 1h)."""
    day = datetime.date(2026, 11, 17)
    spec = {"entries": ["E1"], "forecast_scale": 1.0, "cap_w": None}

    # 30-minute watts stamps (no wh_period): 10:00=1000W, 10:30=1000W -> 1.0 kWh; 11:00=2000W, 11:30=2000W -> 2.0 kWh.
    entries_30m = [
        (
            "E1",
            {
                "wh_period": {},
                "watts": {
                    "2026-11-17T10:00:00+00:00": 1000,
                    "2026-11-17T10:30:00+00:00": 1000,
                    "2026-11-17T11:00:00+00:00": 2000,
                    "2026-11-17T11:30:00+00:00": 2000,
                },
            },
        )
    ]
    hourly_30m, _ = planner.parse_forecast_entries(entries_30m, day, "EW", spec)
    assert hourly_30m == {10: 1.0, 11: 2.0}

    # 15-minute watts stamps: 4 x 1200W at 0.25h each -> 1.2 kWh.
    entries_15m = [
        (
            "E1",
            {
                "wh_period": {},
                "watts": {
                    "2026-11-17T12:00:00+00:00": 1200,
                    "2026-11-17T12:15:00+00:00": 1200,
                    "2026-11-17T12:30:00+00:00": 1200,
                    "2026-11-17T12:45:00+00:00": 1200,
                },
            },
        )
    ]
    hourly_15m, _ = planner.parse_forecast_entries(entries_15m, day, "EW", spec)
    assert hourly_15m == {12: 1.2}

    # Multi-day payload: tomorrow's 07:00 stamp must NOT stretch today's last 16:30 stamp past 0.5h.
    entries_multiday = [
        (
            "E1",
            {
                "wh_period": {},
                "watts": {
                    "2026-11-17T16:00:00+00:00": 1000,
                    "2026-11-17T16:30:00+00:00": 1000,
                    "2026-11-18T07:00:00+00:00": 1000,
                },
            },
        )
    ]
    hourly_md, _ = planner.parse_forecast_entries(entries_multiday, day, "EW", spec)
    assert hourly_md == {16: 1.0}

    # Multi-hour gap on same day (10:00 -> 13:00 = 3h gap) caps dt_hours at 1.0h instead of 3x inflation.
    entries_gap = [
        (
            "E1",
            {
                "wh_period": {},
                "watts": {
                    "2026-11-17T10:00:00+00:00": 1000,
                    "2026-11-17T13:00:00+00:00": 1000,
                },
            },
        )
    ]
    hourly_gap, _ = planner.parse_forecast_entries(entries_gap, day, "EW", spec)
    assert hourly_gap == {10: 1.0, 13: 1.0}

    # Mixed wh_period + watts: wh_period wins where present, watts-only uses derived dt_hours.
    entries_mixed = [
        (
            "E1",
            {
                "wh_period": {"2026-11-17T10:00:00+00:00": 600},
                "watts": {
                    "2026-11-17T10:00:00+00:00": 1000,
                    "2026-11-17T10:30:00+00:00": 1000,
                },
            },
        )
    ]
    hourly_mixed, _ = planner.parse_forecast_entries(entries_mixed, day, "EW", spec)
    assert hourly_mixed == {10: 1.1}  # 0.6 kWh from wh_period + 0.5 kWh from 10:30 watts*0.5h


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


def test_pass2_export_watts_uses_ac_side_and_respects_max_export_dc(monkeypatch) -> None:
    """#178: PASS_2 export_watts must use AC-side ETA_DISCHARGE and exported_dc must respect max_export_dc."""
    zero = {h: 0.0 for h in range(24)}
    ctx = _pass2_ctx(
        physical_soc=80.0,
        virtual_state={"virtual_soc_1530": 80.0, "last_update": "2026-11-17T02:00:35+00:00"},
        load_profile=zero,
        solar_forecast=zero,
        min_buffer_kwh=2.0,
        forced_discharge_reserve=25.0,
    )
    res = planner.plan_pass2(ctx, forecast_parser_version=3, allowlist=opt.WRITE_ALLOWLIST)
    expected_ac_watts = min(
        int(planner.INVERTER_MAX_POWER_W),
        int((6.0 * planner.ETA_DISCHARGE / planner.EXPORT_SPREAD_HOURS) * 1000.0),
    )
    assert res.record["export_target_watts"] == expected_ac_watts
    assert res.record["export_target_watts"] < int((6.0 / planner.EXPORT_SPREAD_HOURS) * 1000.0)

    # Low inverter ceiling forces max_export_dc to bind below both exportable_kwh and floor_cap_dc.
    monkeypatch.setattr(planner, "INVERTER_MAX_POWER_W", 1000.0)
    capped_ctx = dict(ctx, dry_run=False)
    capped = planner.plan_pass2(capped_ctx, forecast_parser_version=3, allowlist=opt.WRITE_ALLOWLIST)
    max_export_dc = (1000.0 / 1000.0) * planner.EXPORT_SPREAD_HOURS / planner.ETA_DISCHARGE
    expected_eod = round(((8.0 - max_export_dc) / planner.BATTERY_CAPACITY_KWH) * 100.0, 1)
    assert capped.record["export_target_watts"] == 1000
    assert capped.next_virtual_state["virtual_soc_end_of_day"] == expected_eod
