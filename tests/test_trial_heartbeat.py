#!/usr/bin/env python3
"""Tests for the trial heartbeat guard.

Run: python3 tests/test_trial_heartbeat.py
"""

import csv
import datetime
import json
import os
import shutil
import sys
import tempfile

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS)
import luxpower_common as lpc  # noqa: E402
import luxpower_trial_heartbeat as hb  # noqa: E402

PASSED, FAILED = 0, 0


def check(label, cond, extra=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"-> PASS: {label}")
    else:
        FAILED += 1
        print(f"-> FAIL: {label} {extra}")


def write_history(path, rows):
    fields = ["timestamp", "execution_pass", "physical_soc", "virtual_soc",
              "solar_forecast_today_kwh", "target_cutoff_soc", "ac_charge_action",
              "exportable_surplus_kwh", "export_target_watts", "arbitrage_viable",
              "estimated_savings_gbp", "status"]
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow(r)


def write_jobs(path, jobs):
    with open(path, "w") as f:
        json.dump({"jobs": jobs}, f)


def healthy_soc(env):
    return 55.0, 0.2, None


def stale_soc(env):
    return 71.0, 31.5, None


def broken_soc(env):
    return None, None, "cannot read sensor.luxpower_battery_soc: timed out"


def main():
    tmpdir = tempfile.mkdtemp(prefix="heartbeat-smoke-")
    try:
        hist = os.path.join(tmpdir, "history.csv")
        jobs = os.path.join(tmpdir, "jobs.json")
        state = os.path.join(tmpdir, "state.json")
        day = datetime.date(2026, 10, 19)
        noon = datetime.datetime.combine(day, datetime.time(12, 0))

        passes_both = [
            {"timestamp": f"{day}T03:00:00+01:00", "execution_pass": "PASS_1_MORNING"},
            {"timestamp": f"{day}T16:30:00+01:00", "execution_pass": "PASS_2_EVENING"},
        ]
        paused = [{"name": "LuxPower Optimizer Simulation - Pass 1 Morning", "enabled": False},
                  {"name": "LuxPower active-event alert", "enabled": True}]

        # 1. healthy system is silent
        write_history(hist, passes_both)
        write_jobs(jobs, [{"name": "LuxPower Optimizer Simulation - Pass 1 Morning",
                           "enabled": True}])
        lines, conds, st = hb.check(now=noon, env={}, state_path=state, history=hist,
                                    jobs=jobs, soc_reader=healthy_soc)
        check("a healthy trial prints nothing", lines == [], str(lines))
        check("a healthy trial has no conditions", conds == [], str(conds))

        # 2. a paused optimizer job alerts, once
        write_jobs(jobs, paused)
        lines, conds, st = hb.check(now=noon, env={}, state_path=state, history=hist,
                                    jobs=jobs, soc_reader=healthy_soc)
        check("a paused optimizer job alerts", any("jobs_paused" in l for l in lines), str(lines))
        check("the alert names the paused job",
              any("Pass 1 Morning" in l for l in lines), str(lines))
        hb.save_state(state, st)
        lines2, _, _ = hb.check(now=noon, env={}, state_path=state, history=hist,
                                jobs=jobs, soc_reader=healthy_soc)
        check("the same paused job does not alert twice", lines2 == [], str(lines2))

        # 3. re-enabling announces recovery, and a recurrence alerts again
        write_jobs(jobs, [{"name": "LuxPower Optimizer Simulation - Pass 1 Morning",
                           "enabled": True}])
        lines3, _, st3 = hb.check(now=noon, env={}, state_path=state, history=hist,
                                  jobs=jobs, soc_reader=healthy_soc)
        check("recovery is announced", any("recovered - jobs_paused" in l for l in lines3), str(lines3))
        hb.save_state(state, st3)
        write_jobs(jobs, paused)
        lines4, _, _ = hb.check(now=noon, env={}, state_path=state, history=hist,
                                jobs=jobs, soc_reader=healthy_soc)
        check("a recurrence alerts again", any("jobs_paused" in l for l in lines4), str(lines4))

        # 4. a missing pass row alerts
        write_jobs(jobs, [{"name": "LuxPower active-event alert", "enabled": True}])
        write_history(hist, passes_both[:1])          # Pass 2 never ran
        os.path.exists(state) and os.remove(state)
        evening = datetime.datetime.combine(day, datetime.time(18, 0))
        lines5, conds5, _ = hb.check(now=evening, env={}, state_path=state, history=hist,
                                     jobs=jobs, soc_reader=healthy_soc)
        check("a missing Pass 2 row alerts", any("pass_missing" in l for l in lines5), str(lines5))
        check("the alert says which pass and which day",
              any("PASS_2_EVENING" in l and str(day) in l for l in lines5), str(lines5))

        # 5. a pass that is not yet due does not alert
        early = datetime.datetime.combine(day, datetime.time(3, 30))
        write_history(hist, passes_both[:1])
        if os.path.exists(state):
            os.remove(state)
        lines6, _, _ = hb.check(now=early, env={}, state_path=state, history=hist,
                                jobs=jobs, soc_reader=healthy_soc)
        check("a pass that is not due yet is not reported missing", lines6 == [], str(lines6))

        # 6. stale SoC alerts - the 30-hour freeze that went unnoticed
        write_history(hist, passes_both)
        if os.path.exists(state):
            os.remove(state)
        lines7, _, _ = hb.check(now=noon, env={}, state_path=state, history=hist,
                                jobs=jobs, soc_reader=stale_soc)
        check("a frozen SoC alerts", any("soc_stale" in l for l in lines7), str(lines7))
        check("the alert quantifies the staleness",
              any("h" in l and "31.5" in l for l in lines7), str(lines7))

        # 7. an unreadable SoC sensor is its own alert, not silence
        if os.path.exists(state):
            os.remove(state)
        write_history(hist, passes_both[:1])
        lines8, _, _ = hb.check(now=noon, env={}, state_path=state, history=hist,
                                jobs=jobs, soc_reader=broken_soc)
        check("an unreadable SoC sensor alerts", any("soc_unreadable" in l for l in lines8),
              str(lines8))

        # 8. an active muted fault is reported as context, not as a new alert
        mute = os.path.join(tmpdir, "mute.json")
        with open(mute, "w") as f:
            json.dump({"muted": {"W000|Communication failure with battery": True}}, f)
        old_mute = hb.MUTE_FILE
        hb.MUTE_FILE = mute
        try:
            if os.path.exists(state):
                os.remove(state)
            write_history(hist, passes_both)
            lines9, _, _ = hb.check(now=evening, env={}, state_path=state, history=hist,
                                    jobs=jobs, soc_reader=stale_soc)
            check("the active fault appears as context",
                  any("active suppressed fault: W000" in l for l in lines9), str(lines9))
            check("the fault alone is not an alert",
                  disagree(lines9) == 0, str(lines9))
        finally:
            hb.MUTE_FILE = old_mute

        # 9. no alerts means nothing is printed by main()
        write_history(hist, passes_both)
        write_jobs(jobs, [{"name": "LuxPower active-event alert", "enabled": True}])
        rc = hb.main(["--no-state", "--now", noon.isoformat()])
        check("main() exits 0", rc == 0, f"rc={rc}")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    print()
    if FAILED:
        print(f"=== {FAILED} FAILED, {PASSED} passed ===")
        return 1
    print(f"=== ALL {PASSED} HEARTBEAT TESTS PASSED ===")
    return 0


def disagree(lines):
    return sum(1 for l in lines if l.startswith("TRIAL HEARTBEAT") and "soc_stale" not in l)


if __name__ == "__main__":
    sys.exit(main())
