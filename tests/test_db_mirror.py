#!/usr/bin/env python3
"""Tests for the P-64 stage 1 SQLite mirror (dual-write).

The mirror must be invisible when disabled, fail-soft when broken, and exact when
enabled. Those three properties are what make it safe to ship ahead of the reader
switch.

Run: /opt/hermes/.venv/bin/python3 tests/test_db_mirror.py
"""
import os
import sqlite3
import sys
import tempfile

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS)
import luxpower_common as lpc  # noqa: E402
import luxpower_optimizer as opt  # noqa: E402
import luxpower_db as ldb  # noqa: E402

PASSED, FAILED = 0, 0


def check(label, cond, extra=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"-> PASS: {label}")
    else:
        FAILED += 1
        print(f"-> FAIL: {label} {extra}")


RECORD = {
    "timestamp": "2026-11-11T10:05:00+00:00", "execution_pass": "PASS_1_MORNING",
    "physical_soc": "62.0", "virtual_soc": "61.5", "solar_forecast_today_kwh": "4.2",
    "target_cutoff_soc": "37.0", "ac_charge_action": "ENABLED", "exportable_surplus_kwh": "1.1",
    "export_target_watts": "400", "arbitrage_viable": "True", "estimated_savings_gbp": "0.42",
    "status": "DRY_RUN_SUCCESS", "soc_drift_percent": "", "calibration_event": "False",
    "forecast_parser_version": "3", "anchor_soc": "62.0", "anchor_source": "physical",
    "solar_calibration_factor": "1.0", "calibration_days": "0", "feasible": "True",
}


def fresh_db(tmp):
    path = os.path.join(tmp, "luxpower.db")
    con = ldb.connect(path)
    ldb.ensure_schema(con)
    con.close()
    return path


def main():
    tmp = tempfile.mkdtemp()
    os.environ.pop("LUXPOWER_DB_MIRROR", None)
    os.environ.pop("LUXPOWER_DB", None)
    os.environ.pop("LUXPOWER_BANK_EPOCH", None)

    # 1. disabled is a true no-op
    path = os.path.join(tmp, "should_not_appear.db")
    os.environ["LUXPOWER_DB"] = path
    check("disabled by default", lpc.db_mirror_enabled() is False)
    check("disabled mirror writes nothing", lpc.db_mirror_history(RECORD) is False)
    check("disabled mirror creates no database file", not os.path.exists(path))

    # 2. enabled writes the row, and re-running is idempotent per run
    db = fresh_db(tmp)
    os.environ["LUXPOWER_DB"] = db
    os.environ["LUXPOWER_DB_MIRROR"] = "1"
    check("enabled mirror reports success", lpc.db_mirror_history(RECORD) is True)
    con = ldb.connect(db)
    row = con.execute("select operating_day, physical_soc, arbitrage_viable, target_cutoff_soc"
                      " from optimizer_history").fetchone()
    check("row landed with a derived operating_day", row[0] == "2026-11-11", row)
    check("CSV booleans become 0/1", row[2] == 1, row)
    check("numbers are stored as numbers", row[1] == 62.0 and row[3] == 37.0, row)
    lpc.db_mirror_history(RECORD)
    check("replaying the same run does not duplicate",
          con.execute("select count(*) from optimizer_history").fetchone()[0] == 1)
    run2 = dict(RECORD, timestamp="2026-11-11T14:30:00+00:00")
    lpc.db_mirror_history(run2)
    check("a second run of the same pass is kept",
          con.execute("select count(*) from optimizer_history").fetchone()[0] == 2)
    check("v_optimizer_latest returns one row per pass",
          con.execute("select count(*) from v_optimizer_latest").fetchone()[0] == 1)

    # 3. the other mirrors
    check("virtual state mirrored", lpc.db_mirror_virtual_state(
        {"last_update": RECORD["timestamp"], "pass": "PASS_1_MORNING",
         "target_cutoff_soc": 37.0, "virtual_soc_1530": 62.4}) is True)
    check("virtual state links to the run",
          con.execute("select run_id from virtual_battery_state").fetchone()[0] is not None)
    trial = {"operating_day": "2026-11-11", "logged_at": "2026-11-12T08:00:00+00:00",
             "expected_solar_kwh": "4.2", "actual_solar_kwh": "3.9", "floor_breach": "False",
             "forecast_ok": "True"}
    check("trial row mirrored", lpc.db_mirror_trial(trial) is True)
    check("trial booleans become 0/1",
          con.execute("select floor_breach, forecast_ok from trial_log").fetchone() == (0, 1))
    check("sync state mirrored", lpc.db_mirror_sync_state(
        {"consecutive_rejections": 0, "last_good_at": "2026-11-11T15:44:13+00:00",
         "last_good_soc": 9, "alert_sent": False}) is True)
    check("sync state is a single row keyed by source",
          con.execute("select count(*) from sync_state where source='luxpower_portal'").fetchone()[0] == 1)
    check("heartbeat fault mirrored", lpc.db_mirror_heartbeat(
        {"known_fault": {"code": "W000", "open": True, "start": "2026-11-01 13:18:23",
                         "observed_at": "2026-11-11T14:54:11"}}) == 1)
    check("mute list form mirrored", lpc.db_mirror_mute(
        [{"key": "W000|Communication failure with battery", "muted_at": "2026-11-11T12:46:00+00:00"}]) is True)
    check("audit shape without parameter is stored", lpc.db_mirror_audit(
        {"action": "test_forced_discharge_write_collateral", "at": "2026-10-21T13:51:21+01:00",
         "inverter_sn": "2232005016", "changed": {"HOLD_TIME": ["a", "b"]}}) is True)
    check("audit keeps shape-specific keys",
          con.execute("select extra_json from write_audit").fetchone()[0].find("changed") >= 0)

    # 4. fail-soft: an unmigrated DB must not raise or block the caller
    v1 = os.path.join(tmp, "v1.db")
    other = sqlite3.connect(v1)
    other.execute("create table optimizer_history (x integer)")
    other.commit()
    other.close()
    os.environ["LUXPOWER_DB"] = v1
    check("wrong schema version is skipped, not raised", lpc.db_mirror_history(RECORD) is False)

    # 5. fail-soft: an unwritable path
    os.environ["LUXPOWER_DB"] = os.path.join(tmp, "no", "such", "dir", "x.db")
    check("unopenable database is skipped, not raised", lpc.db_mirror_history(RECORD) is False)
    os.environ.pop("LUXPOWER_DB_MIRROR", None)
    con.close()

    # --- stage 4 contract: once the flat writes are off the DB is the only copy ---
    os.environ["LUXPOWER_DB"] = os.path.join(tmp, "missing-dir", "luxpower.db")
    os.environ["LUXPOWER_FLAT_WRITE"] = "0"
    try:
        opt.save_virtual_state({"last_update": "2026-11-11T12:00:00+00:00", "pass": "PASS_1_MORNING"})
        check("a broken DB with flat writes off raises instead of losing the twin", False)
    except Exception:
        check("a broken DB with flat writes off raises instead of losing the twin", True)
    os.environ.pop("LUXPOWER_FLAT_WRITE", None)
    os.environ.pop("LUXPOWER_DB", None)

    print()
    if FAILED:
        print(f"=== {FAILED} FAILED, {PASSED} passed ===")
        return 1
    print(f"=== ALL {PASSED} MIRROR TESTS PASSED ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
