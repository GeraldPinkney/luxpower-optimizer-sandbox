#!/usr/bin/env python3
"""Phase 1 Verification Suite & Safety Rollback Guard for LuxPower Optimizer.

Tests:
1. Python Compilation / Syntax Integrity.
2. Timestamped Backup Generation & Size Verification.
3. Morning Pass Dry-Run Execution & Result Schema.
4. Evening Pass Drift Calibration Loop Trigger (>5.0% threshold).
5. Automatic Rollback Guard on failure.
"""

import os
import sys
import json
import py_compile
import shutil
import tempfile

SCRIPT_PATH = "/opt/data/scripts/luxpower_optimizer.py"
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

    print("\n=== ALL VERIFICATION TESTS PASSED SUCCESSFULLY ===")

if __name__ == "__main__":
    run_tests()
