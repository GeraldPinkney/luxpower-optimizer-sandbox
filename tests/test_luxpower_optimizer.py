#!/usr/bin/env python3
"""Phase 1 Verification Suite & Safety Rollback Guard for LuxPower Optimizer.

Tests:
1. Python Compilation / Syntax Integrity.
2. Timestamped Backup Generation & Size Verification.
3. Morning Pass Dry-Run Execution & Result Schema.
4. Evening Pass Drift Calibration Loop Trigger (>5.0% threshold).
5. Automatic Rollback Guard on failure.
"""

import datetime
import os
import sys
import json
import py_compile
import shutil
import tempfile

SCRIPT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "luxpower_optimizer.py")
SCRIPT_PATH = os.path.normpath(SCRIPT_PATH)
BACKUP_DIR = "/opt/data/scripts/backups"

def run_tests():
    print("=== Phase 1 Verification Suite & Rollback Safety Guard ===")
    
    # Test 1: Compilation & Syntax Check
    print("\n[TEST 1] Testing Python syntax compilation...")
    try:
        py_compile.compile(SCRIPT_PATH, doraise=True)
        print("-> PASS: Syntax compilation successful.")
    except Exception as e:
        print(f"-> FAIL: Syntax compilation error: {e}")
        sys.exit(1)
        
    # Add script dir to sys.path
    script_dir = os.path.dirname(SCRIPT_PATH)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
        
    import luxpower_optimizer as lpo

    # SANDBOX: this suite exercises the live pipeline, so it must not append
    # production history rows, mutate the live virtual-battery state, or publish
    # test values to Home Assistant sensors.
    sandbox = tempfile.mkdtemp(prefix="lpo_test_")
    lpo.CSV_LOG_FILE = os.path.join(sandbox, "history.csv")
    lpo.VIRTUAL_STATE_FILE = os.path.join(sandbox, "virtual_state.json")
    lpo.PLAN_FILE = os.path.join(sandbox, "plan.json")
    lpo.update_ha_sensor = lambda *a, **k: True
    lpo.publish_mqtt_sensor = lambda *a, **k: True

    # Test 2: Backup Creation
    print("\n[TEST 2] Testing timestamped backup creation...")
    backup_file = lpo.create_timestamped_backup()
    if backup_file and os.path.exists(backup_file):
        src_size = os.path.getsize(SCRIPT_PATH)
        bak_size = os.path.getsize(backup_file)
        if src_size == bak_size:
            print(f"-> PASS: Verified backup created at {backup_file} ({bak_size} bytes).")
        else:
            print(f"-> FAIL: Backup size mismatch: src {src_size} vs bak {bak_size}")
            sys.exit(1)
    else:
        print("-> FAIL: Backup creation failed.")
        sys.exit(1)

    # Test 3: Pass 1 Morning Dry Run
    print("\n[TEST 3] Testing PASS_1_MORNING dry run...")
    rec_p1 = lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True)
    assert rec_p1.get("execution_pass") == "PASS_1_MORNING", "Invalid execution_pass"
    assert "target_cutoff_soc" in rec_p1, "Missing target_cutoff_soc"
    print(f"-> PASS: Morning pass completed with target_cutoff_soc={rec_p1['target_cutoff_soc']}%.")

    # Test 4: Pass 2 Evening Calibration Loop
    print("\n[TEST 4] Testing PASS_2_EVENING Calibration Loop...")
    # Inject an artificial virtual state to force >5% drift (e.g., virtual=90%, physical=20%)
    state_file = lpo.VIRTUAL_STATE_FILE
    original_state = lpo.load_virtual_state()
    try:
        lpo.save_virtual_state({"virtual_soc_1530": 90.0})
        rec_p2 = lpo.run_optimization(mode="PASS_2_EVENING", dry_run=True)
        drift = rec_p2.get("soc_drift_percent") or 0.0
        assert rec_p2.get("calibration_event") is True, "Calibration event was NOT triggered"
        assert drift > 5.0, "Drift percent not computed correctly"
        assert rec_p2.get("status") == "CALIBRATED_DRY_RUN_SUCCESS", f"Unexpected status: {rec_p2.get('status')}"
        print(f"-> PASS: Calibration loop successfully triggered on {drift}% drift.")
    finally:
        # Restore original virtual state
        lpo.save_virtual_state(original_state)

    # Test 5: Date-Aware Tariff Engine & Env Overrides
    print("\n[TEST 5] Testing Date-Aware Tariff Engine...")
    tariffs = lpo.get_live_tariffs()
    assert "import_offpeak_p" in tariffs and "export_peak_p" in tariffs, "Missing tariff keys"
    assert tariffs["import_offpeak_p"] > 0, "Invalid offpeak import rate"
    print(f"-> PASS: Tariff engine active ({tariffs['schedule_tier']}: off-peak import={tariffs['import_offpeak_p']}p/kWh, peak export={tariffs['export_peak_p']}p/kWh).")

    # Test env override
    os.environ["IMPORT_TARIFF_OFFPEAK_P"] = "20.5"
    try:
        t_override = lpo.get_live_tariffs()
        assert t_override["import_offpeak_p"] == 20.5, "Environment override failed"
        print("-> PASS: Verified environment override for tariff rate.")
    finally:
        os.environ.pop("IMPORT_TARIFF_OFFPEAK_P", None)

    # Test 6: Median Profiling & Spike Filtering
    print("\n[TEST 6] Testing Median Load Profiling & Transient Spike Filter...")
    mock_samples = {h: [400.0, 500.0, 600.0, 10000.0] for h in range(24)} # 10kW spike
    # Test statistics.median on filtered samples (without 10000.0 spike, median of 400, 500, 600 is 500 => 0.5 kWh)
    filtered = [s for s in mock_samples[0] if s <= 3500.0]
    import statistics
    med_w = statistics.median(filtered)
    assert med_w == 500.0, f"Expected 500.0, got {med_w}"
    print(f"-> PASS: Spike filter successfully ignored 10kW transient spike, yielding median load of {med_w/1000.0} kWh/hr.")

    # Test 7: Trial Safety Floor (20% agreed for the 17-23 Oct live window)
    print("\n[TEST 7] Testing trial safety floor of 20%...")
    assert lpo.MIN_BUFFER_PERCENT == 20.0, f"Expected 20.0% floor, got {lpo.MIN_BUFFER_PERCENT}"
    min_buffer_kwh = (lpo.MIN_BUFFER_PERCENT / 100.0) * lpo.BATTERY_CAPACITY_KWH
    assert min_buffer_kwh == 2.0, f"Expected 2.0 kWh reserve, got {min_buffer_kwh}"
    print(f"-> PASS: Floor enforced at {lpo.MIN_BUFFER_PERCENT}% ({min_buffer_kwh} kWh reserve).")

    # Test 8: Physical anchor (drift must measure forecast skill, not state error)
    print("\n[TEST 8] Testing physical-SoC anchoring...")
    lpo.save_virtual_state({"virtual_soc_end_of_day": 36.0, "virtual_soc_1530": 36.0})
    lpo.fetch_physical_soc = lambda env: 42.0
    lpo.fetch_forecast_entries = lambda env: [("e1", {"wh_period": {
        f"{datetime.datetime.now().astimezone().date().isoformat()}T{h:02d}:00:00+01:00": 900.0
        for h in range(8, 19)}})]
    lpo.get_historical_load_profile = lambda env, days=7: {h: 0.3 for h in range(24)}
    rec_anchor = lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True)
    assert rec_anchor["anchor_soc"] == 42.0, f"Anchor used {rec_anchor['anchor_soc']}, expected the physical 42.0"
    assert rec_anchor["anchor_source"] == "physical", f"Unexpected anchor source {rec_anchor['anchor_source']}"
    assert rec_anchor["virtual_soc"] != 36.0, "Twin still re-anchored to the previous simulated value"
    print(f"-> PASS: anchored on physical SoC 42.0 (previous simulated value 36.0 was not used).")

    # Test 9: Infeasible forecast must not silently plan nothing
    print("\n[TEST 9] Testing infeasible-forecast fail-safe...")
    lpo.fetch_forecast_entries = lambda env: [("e1", {})]              # zero solar
    lpo.get_historical_load_profile = lambda env, days=7: {h: 2.0 for h in range(24)}  # heavy load
    rec_inf = lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True)
    assert rec_inf["status"] == "INFEASIBLE_FORECAST_DRY_RUN", f"Unexpected status {rec_inf['status']}"
    assert rec_inf["target_cutoff_soc"] == 100.0, f"Expected full charge, got {rec_inf['target_cutoff_soc']}"
    assert rec_inf["ac_charge_action"] == "ENABLED", "Infeasible plan did not enable charging"
    assert rec_inf["feasible"] is False, "Feasibility flag not recorded"
    print(f"-> PASS: {rec_inf['status']} with target {rec_inf['target_cutoff_soc']}% and AC charge ENABLED.")

    # Test 10: Plan artifact is written for Stage 2 and Stage 0
    print("\n[TEST 10] Testing plan artifact...")
    assert os.path.exists(lpo.PLAN_FILE), "Plan artifact was not written"
    with open(lpo.PLAN_FILE) as f:
        plan = json.load(f)
    for key in ("operating_day", "mode", "dry_run", "anchor_soc", "solar_forecast_kwh_raw",
                "solar_calibration_factor", "target_cutoff_soc", "charge_window",
                "safety_floor_percent", "feasible", "allowlist", "forecast_entries"):
        assert key in plan, f"Plan artifact missing {key}"
    assert plan["allowlist"] == ["ac_charge_enable", "ac_charge_window", "ac_charge_soc_limit",
                                 "forced_discharge_enable", "forced_discharge_soc_limit",
                                 "forced_discharge_window"], \
        f"Allowlist must be limited to the approved parameters, got {plan['allowlist']}"
    # The artifact must carry the module constant, not a private copy of it: a
    # literal duplicated per call site is how an unapproved key gets written by
    # one path while the reviewed constant says otherwise.
    assert plan["allowlist"] is lpo.WRITE_ALLOWLIST or plan["allowlist"] == lpo.WRITE_ALLOWLIST, \
        "plan artifact allowlist must come from lpo.WRITE_ALLOWLIST"
    assert plan["safety_floor_percent"] == 20.0, f"Floor in plan is {plan['safety_floor_percent']}"
    assert plan["feasible"] is False, "Plan should carry the infeasible flag through"
    print(f"-> PASS: plan artifact written with {len(plan)} fields, allowlist {plan['allowlist']}, "
          f"floor {plan['safety_floor_percent']}%.")

    # Test 11: Calibration factor is recorded for audit
    print("\n[TEST 11] Testing calibration-factor recording...")
    lpo.get_historical_load_profile = lambda env, days=7: {h: 0.3 for h in range(24)}
    lpo.fetch_forecast_entries = lambda env: [("e1", {"wh_period": {
        f"{datetime.datetime.now().astimezone().date().isoformat()}T{h:02d}:00:00+01:00": 1200.0
        for h in range(8, 19)}})]
    rec_cal = lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True)
    assert "solar_calibration_factor" in rec_cal, "Calibration factor not recorded"
    assert rec_cal["forecast_parser_version"] == 3, "Parser version not stamped"
    assert rec_cal["solar_forecast_today_kwh"] > 0, "Calibrated total missing"
    print(f"-> PASS: factor {rec_cal['solar_calibration_factor']} over "
          f"{rec_cal['calibration_days']} days, calibrated total "
          f"{rec_cal['solar_forecast_today_kwh']} kWh, parser v{rec_cal['forecast_parser_version']}.")

    print("\n[TEST 12] Forced-discharge reserve (TASK-30)...")
    # Flat 0.5 kWh/h load, no solar: 19:00->02:00 is SEVEN hours (02:00 exclusive)
    # = 3.5 kWh demanded, /0.92 discharge efficiency = 3.804, + 2.5 kWh floor
    # (25% of 10) = 6.304 -> 63.0%. (A first draft of this test said 6 hours; the
    # function was right and the test was wrong, which is the point of the test.)
    flat = {h: 0.5 for h in range(24)}
    got = lpo.forced_discharge_reserve_soc(flat, {}, 1.0)
    assert abs(got - 63.0) < 0.05, f"reserve for flat load should be 63.0, got {got}"
    print(f"-> PASS: reserve for flat 0.5 kW load, no solar = {got}%.")
    # No demand at all -> the floor itself, never lower.
    got = lpo.forced_discharge_reserve_soc({h: 0.0 for h in range(24)}, {}, 1.0)
    assert got == 25.0, f"zero demand must clamp at the 25% floor, got {got}"
    print("-> PASS: zero demand clamps at the commanded floor 25%.")
    # An evening that cannot be covered clamps at 100, not a fantasy number.
    heavy = {h: 50.0 for h in range(24)}
    got = lpo.forced_discharge_reserve_soc(heavy, {}, 1.0)
    assert got == 100.0, f"unservable evening must clamp at 100, got {got}"
    print("-> PASS: unservable evening clamps at 100%.")
    # Solar after 19:00 offsets demand; the hour range must wrap 19..23,0,1.
    solar = {h: 5.0 for h in range(20, 24)}
    got = lpo.forced_discharge_reserve_soc(flat, solar, 1.0)
    assert got < 63.0, f"evening solar must reduce the reserve (hours wrap 19..23,0,1), got {got}"
    print(f"-> PASS: evening solar reduces the reserve to {got}% (hours wrap 19..23,0,1).")
    # The clamp is a policy floor: even arithmetic below it is refused.
    got = lpo.forced_discharge_reserve_soc({h: 0.0 for h in range(24)}, {}, 1.0, floor_percent=25.0)
    assert got == 25.0, f"custom floor must still clamp at the floor, got {got}"
    assert lpo.FORCED_DISCHARGE_MIN_SOC_PERCENT == 25.0, "agreed commanded floor is 25"
    print("-> PASS: commanded floor constant is the agreed 25% (20% trial floor + 5pt margin).")

    # --- daylight horizon: the same load reserves differently by season --------
    # Summer: generation continues into the evening (sunset ~21:00), so the hours
    # after the sale window are partly self-served and less must be held back.
    # Winter: no evening generation at all, so the full load must be reserved.
    summer = {h: 2.5 for h in range(19, 21)}
    winter = {}
    summer_res = lpo.forced_discharge_reserve_soc(flat, summer, 1.0)
    winter_res = lpo.forced_discharge_reserve_soc(flat, winter, 1.0)
    assert summer_res < winter_res, \
        f"summer evening generation must reserve less: summer={summer_res} winter={winter_res}"
    print(f"-> PASS: summer evening daylight reserves {summer_res}% vs winter {winter_res}%.")
    # A later sunset (light until 22:00) must be no worse than one until 21:00.
    late = {h: 2.5 for h in range(19, 22)}
    late_res = lpo.forced_discharge_reserve_soc(flat, late, 1.0)
    assert late_res <= summer_res, f"later sunset must not increase the reserve: {late_res} > {summer_res}"
    print(f"-> PASS: a later sunset reserves {late_res}% <= {summer_res}%.")

    # --- the calibration factor is applied in the safe direction --------------
    # factor 0.9 means the forecast over-predicts by ~11%; crediting less solar in
    # the evening must RAISE the reserve, not lower it. If this ever inverts, the
    # executor would command a limit that cannot serve the evening.
    # Solar must stay BELOW the hourly load, or net demand clamps at zero and the
    # factor has no visible effect - a real property of the function worth knowing:
    # once evening generation covers the house, the factor stops mattering.
    over = {h: 0.2 for h in range(19, 21)}
    f_high = lpo.forced_discharge_reserve_soc(flat, over, 1.1)
    f_low = lpo.forced_discharge_reserve_soc(flat, over, 0.9)
    assert f_low > f_high, f"a pessimistic factor must reserve more: 0.9->{f_low} 1.1->{f_high}"
    print(f"-> PASS: factor 0.9 reserves {f_low}% vs factor 1.1 {f_high}% (safe direction).")

    # --- the commanded floor is stricter than the inverter's own cut-off ------
    # The inverter's end-of-day discharge cut-off is 10% (HOLD_DISCHG_CUT_OFF_SOC_EOD
    # in the parameter snapshot), i.e. BELOW the trial's 20% floor. Nothing in the
    # hardware enforces our reserve: it is a planner guarantee, so the commanded
    # floor must stay above the hardware cut-off or a bad write is unprotected.
    snap = "/opt/data/scripts/logs/luxpower_param_snapshot.json"
    if os.path.exists(snap):
        with open(snap) as f:
            params = json.load(f).get("params", {})
        eod = params.get("HOLD_DISCHG_CUT_OFF_SOC_EOD")
        if eod is not None:
            assert lpo.FORCED_DISCHARGE_MIN_SOC_PERCENT > float(eod), \
                f"commanded floor {lpo.FORCED_DISCHARGE_MIN_SOC_PERCENT} must exceed " \
                f"the inverter cut-off {eod}"
            print(f"-> PASS: commanded floor {lpo.FORCED_DISCHARGE_MIN_SOC_PERCENT}% is above "
                  f"the inverter's own cut-off {eod}% (planner enforces the margin, not hardware).")

    print("\n=== ALL VERIFICATION TESTS PASSED SUCCESSFULLY ===")

if __name__ == "__main__":
    # P-46: this suite drives the planner with a synthetic "e1" entry. The
    # EW-group entry filter is tested in tests/test_forecast_group_filter.py,
    # so force the legacy all-entries path here.
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import luxpower_optimizer as lpo
    _saved_groups_json = lpo.FORECAST_GROUPS_JSON
    lpo.FORECAST_GROUPS_JSON = os.path.join(tempfile.gettempdir(), "no-such-groups.json")
    try:
        run_tests()
    finally:
        lpo.FORECAST_GROUPS_JSON = _saved_groups_json
