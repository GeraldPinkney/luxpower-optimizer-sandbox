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
    os.makedirs(os.path.dirname(path), exist_ok=True)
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


def write_outage(path, until, suppresses=None):
    payload = {"reason": "test outage", "until": until}
    if suppresses is not None:
        payload["suppresses"] = suppresses
    with open(path, "w") as f:
        json.dump(payload, f)


def healthy_soc(env):
    return 55.0, 0.2, None


def stale_soc(env):
    return 71.0, 31.5, None


def broken_soc(env):
    return None, None, "cannot read sensor.luxpower_battery_soc: timed out"


def main():
    tmpdir = tempfile.mkdtemp(prefix="heartbeat-smoke-")
    try:
        data = os.path.join(tmpdir, "data")
        os.makedirs(os.path.join(data, "logs"))
        hist = os.path.join(data, "logs", "luxpower_optimizer_history.csv")
        jobs = os.path.join(tmpdir, "jobs.json")
        outage = os.path.join(data, ".luxpower_known_outage.json")
        day = datetime.date(2026, 10, 19)
        noon = datetime.datetime.combine(day, datetime.time(12, 0))
        evening = datetime.datetime.combine(day, datetime.time(18, 0))

        def run(now, soc=healthy_soc, jobs_file=None):
            paths = hb.resolve_paths(data_dir=data, jobs_file=jobs_file or jobs)
            return hb.check(now=now, env={}, paths=paths, soc_reader=soc)

        both = [
            {"timestamp": f"{day}T03:00:00+01:00", "execution_pass": "PASS_1_MORNING"},
            {"timestamp": f"{day}T16:30:00+01:00", "execution_pass": "PASS_2_EVENING"},
        ]
        paused = [{"name": "LuxPower Optimizer Simulation - Pass 1 Morning", "enabled": False},
                  {"name": "LuxPower active-event alert", "enabled": True}]
        healthy_jobs = [{"name": "LuxPower Optimizer Simulation - Pass 1 Morning", "enabled": True}]

        # --- data dir is not the code dir ---------------------------------------
        paths = hb.resolve_paths()
        check("default data dir is the live tree, not the code dir",
              paths["data_dir"] == hb.CANONICAL_DATA_DIR, paths["data_dir"])
        check("default history path is under the live tree",
              paths["history"].startswith(hb.CANONICAL_DATA_DIR), paths["history"])
        worktree_dir = os.path.dirname(os.path.abspath(hb.__file__))
        if worktree_dir != hb.CANONICAL_DATA_DIR:
            check("history path does not follow __file__ (the worktree bug)",
                  not paths["history"].startswith(worktree_dir), paths["history"])
        else:
            check("history path does not follow __file__ (running from the live tree)",
                  paths["history"].startswith(hb.CANONICAL_DATA_DIR), paths["history"])

        # 1. healthy system is silent
        write_history(hist, both)
        write_jobs(jobs, healthy_jobs)
        lines, conds, st = run(noon)
        check("a healthy trial prints nothing", lines == [], str(lines))
        check("a healthy trial has no conditions", conds == [], str(conds))

        # 2. a history file found in a worktree-shaped dir is read, not reported missing
        write_history(hist, both[:1])
        lines, conds, _ = run(evening)
        check("a history file in the configured data dir is found",
              not any("history_unreadable" in k for k, _ in conds), str(conds))

        # 3. a paused optimizer job alerts, once
        write_jobs(jobs, paused)
        lines, _, st = run(noon)
        check("a paused optimizer job alerts", any("jobs_paused" in l for l in lines), str(lines))
        check("the alert names the paused job",
              any("Pass 1 Morning" in l for l in lines), str(lines))
        hb.save_state(hb.resolve_paths(data_dir=data, jobs_file=jobs)["state"], st)
        lines2, _, _ = run(noon)
        check("the same paused job does not alert twice", lines2 == [], str(lines2))

        # 4. recovery is announced, and a recurrence alerts again
        write_jobs(jobs, healthy_jobs)
        lines3, _, st3 = run(noon)
        check("recovery is announced", any("recovered - jobs_paused" in l for l in lines3), str(lines3))
        hb.save_state(hb.resolve_paths(data_dir=data, jobs_file=jobs)["state"], st3)
        write_jobs(jobs, paused)
        lines4, _, _ = run(noon)
        check("a recurrence alerts again", any("jobs_paused" in l for l in lines4), str(lines4))

        # 5. a missing pass row alerts (whether or not it is due varies by time)
        os.path.exists(hb.resolve_paths(data_dir=data)["state"]) and os.remove(
            hb.resolve_paths(data_dir=data)["state"])
        write_jobs(jobs, healthy_jobs)
        write_history(hist, both[:1])
        lines5, _, _ = run(evening)
        check("a missing Pass 2 row alerts", any("pass_missing" in l for l in lines5), str(lines5))
        check("the alert says which pass and which day",
              any("PASS_2_EVENING" in l and str(day) in l for l in lines5), str(lines5))

        # 6. a pass that is not yet due does not alert
        st_path = hb.resolve_paths(data_dir=data)["state"]
        if os.path.exists(st_path):
            os.remove(st_path)
        lines6, _, _ = run(datetime.datetime.combine(day, datetime.time(3, 30)))
        check("a pass that is not due yet is not reported missing", lines6 == [], str(lines6))

        # 7. stale SoC alerts
        write_history(hist, both)
        if os.path.exists(st_path):
            os.remove(st_path)
        lines7, _, _ = run(noon, soc=stale_soc)
        check("a frozen SoC alerts", any("soc_stale" in l for l in lines7), str(lines7))
        check("the alert quantifies the staleness",
              any("81" not in l and "31.5" in l for l in lines7), str(lines7))

        # --- known outage window ------------------------------------------------
        write_outage(outage, "2026-10-31")
        if os.path.exists(st_path):
            os.remove(st_path)
        write_jobs(jobs, paused)
        write_history(hist, both[:1])
        lines8, conds8, _ = run(evening, soc=stale_soc)
        check("during a known outage the expected conditions are silent",
              lines8 == [], str(lines8))
        check("the conditions were still detected, just not alerted",
              {"jobs_paused", "soc_stale", "pass_missing"} <= {k for k, _ in conds8}, str(conds8))

        lines9, _, _ = run(evening, soc=broken_soc)
        check("a surprise still alerts during a known outage",
              any("soc_unreadable" in l for l in lines9), str(lines9))

        # outage expiry brings alerting back
        write_outage(outage, "2026-10-18")
        if os.path.exists(st_path):
            os.remove(st_path)
        lines10, _, _ = run(evening, soc=stale_soc)
        check("an expired outage window is reported",
              any("outage_expired" in l for l in lines10), str(lines10))
        check("suppression lifts when the window has expired",
              any("soc_stale" in l for l in lines10), str(lines10))

        # --- fault context uses the watcher's mute format -----------------------
        mute = os.path.join(data, ".luxpower_alert_mute.json")
        with open(mute, "w") as f:
            json.dump({"muted": [{"key": "W000|Communication failure with battery",
                                  "muted_at": "2026-10-18T11:30:00+01:00"}]}, f)
        os.remove(outage)
        if os.path.exists(st_path):
            os.remove(st_path)
        lines11, _, _ = run(noon, soc=stale_soc)
        check("the active fault appears as clean text, not a Python dict",
              any("active suppressed fault: W000|Communication failure with battery" in l
                  for l in lines11), str(lines11))
        check("no dict repr leaks into the output",
              not any("'muted_at'" in l or "{'key'" in l for l in lines11), str(lines11))

        # --- main() wiring ------------------------------------------------------
        rc = hb.main(["--no-state", "--now", noon.isoformat(), "--data-dir", data,
                      "--jobs-file", jobs])
        check("main() exits 0", rc == 0, f"rc={rc}")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    print()
    if FAILED:
        print(f"=== {FAILED} FAILED, {PASSED} passed ===")
        return 1
    print(f"=== ALL {PASSED} HEARTBEAT TESTS PASSED ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
