#!/usr/bin/env python3
"""Tests for the trial heartbeat guard.

Run: python3 tests/test_trial_heartbeat.py
"""

import contextlib
import csv
import datetime
import io
import json
import os
import shutil
import sys
import tempfile

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS)
import luxpower_trial_heartbeat as hb  # noqa: E402
import luxpower_watch as w  # noqa: E402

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


# --- portal fault readers: the known-fault window is derived from these ---------
# Built through luxpower_watch.active_events() on raw portal rows, i.e. the shape
# the real producer emits. Hand-written event dicts are how a field-name mismatch
# ("event" vs "code") passed the first version of these tests while production
# silently reported "no fault".
W000_START = "2026-10-19 09:00:00"


def _portal(*rows):
    return w.active_events(list(rows))


def fault_open(*_args, **_kw):
    """The BMS comms failure is active on the portal."""
    return _portal({"event": "W000", "eventText": "Communication failure with battery",
                    "status": "OPEN", "renormalTime": "", "startTime": W000_START,
                    "eventTypeText": "Notice", "plantName": "Home",
                    "serialNum": "2232005016"})


def fault_closed(*_args, **_kw):
    """No active events: the fault has cleared."""
    return _portal()


def fault_other(*_args, **_kw):
    """A different fault is active - it must not suppress the expected-state alerts."""
    return _portal({"event": "W004", "eventText": "Mains failure", "status": "OPEN",
                    "renormalTime": "", "startTime": "2026-10-19 10:00:00",
                    "eventTypeText": "Fault", "plantName": "Home",
                    "serialNum": "2232005016"})


def fault_unreadable(*_args, **_kw):
    """The portal cannot be read this run."""
    raise RuntimeError("portal unreachable")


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
        day = datetime.date(2026, 10, 19)
        noon = datetime.datetime.combine(day, datetime.time(12, 0))
        evening = datetime.datetime.combine(day, datetime.time(18, 0))

        def run(now, soc=healthy_soc, jobs_file=None, fault=fault_closed):
            paths = hb.resolve_paths(data_dir=data, jobs_file=jobs_file or jobs)
            return hb.check(now=now, env={}, paths=paths, soc_reader=soc, fault_reader=fault)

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

        # 8. the operating-day boundary must not clear a real miss --------------
        # Live evidence (10 Nov): the 00:05 run printed "recovered - pass_missing"
        # while 9 Nov's Pass 2 row was still absent; it stayed "recovered" through
        # the 02:00 rollover and only re-alerted at 04:09 when the next pass fell
        # due. Three defects: the due-time compare used the wall clock (00:30 is
        # not "< 17:00" on the *checked* day), the 02:00 day switch dropped the
        # previous day's unresolved miss, and a carried miss that aged out was
        # announced as "recovered" although its row had never been written.
        day1 = day + datetime.timedelta(days=1)
        day2 = day + datetime.timedelta(days=2)
        morning_d = [{"timestamp": f"{day}T03:00:00+01:00",
                      "execution_pass": "PASS_1_MORNING"}]
        evening_d = {"timestamp": f"{day}T16:30:00+01:00", "execution_pass": "PASS_2_EVENING"}
        both_d1 = [
            {"timestamp": f"{day1}T03:00:00+01:00", "execution_pass": "PASS_1_MORNING"},
            {"timestamp": f"{day1}T16:30:00+01:00", "execution_pass": "PASS_2_EVENING"},
        ]
        morning_d2 = [{"timestamp": f"{day2}T03:00:00+01:00", "execution_pass": "PASS_1_MORNING"}]
        both_d2 = morning_d2 + [
            {"timestamp": f"{day2}T16:30:00+01:00", "execution_pass": "PASS_2_EVENING"}]

        def reset_state():
            p = hb.resolve_paths(data_dir=data)["state"]
            if os.path.exists(p):
                os.remove(p)
            return p

        def at(d, hh, mm=0):
            return datetime.datetime.combine(d, datetime.time(hh, mm))

        def miss_msgs(conds):
            return [m for k, msgs in conds if k == "pass_missing" for m in msgs]

        write_jobs(jobs, healthy_jobs)

        # --- A. the live 10 Nov sequence ---------------------------------------
        st_path = reset_state()
        write_history(hist, morning_d)          # Pass 2 of `day` missing
        linesA1, condsA1, stA1 = run(at(day, 17, 30))
        check("8a an evening miss alerts on the operating day",
              any(k == "pass_missing" for k, _ in condsA1), str(condsA1))
        check("8a the alert names the missing pass and day",
              any("PASS_2_EVENING" in m and str(day) in m for m in miss_msgs(condsA1)),
              str(condsA1))
        hb.save_state(st_path, stA1)

        linesA2, condsA2, stA2 = run(at(day1, 0, 5))          # 00:05
        check("8b 00:05 does not announce a recovery while the row is missing",
              not any("recovered - pass_missing" in l for l in linesA2), str(linesA2))
        check("8b 00:05 still sees the missing evening pass",
              any("PASS_2_EVENING" in m and str(day) in m for m in miss_msgs(condsA2)),
              str(condsA2))
        check("8b 00:05 is silent, the alert having already been delivered",
              linesA2 == [], str(linesA2))
        hb.save_state(st_path, stA2)

        linesA3, condsA3, stA3 = run(at(day1, 2, 5))          # 02:05, after rollover
        check("8c the 02:00 rollover does not clear the previous day's miss",
              any(k == "pass_missing" for k, _ in condsA3)
              and not any("recovered - pass_missing" in l for l in linesA3),
              str((linesA3, condsA3)))
        check("8c the carried miss still names the previous operating day",
              any(str(day) in m and "PASS_2_EVENING" in m for m in miss_msgs(condsA3)),
              str(condsA3))
        hb.save_state(st_path, stA3)

        write_history(hist, morning_d + both_d1[:1])
        linesA4, condsA4, stA4 = run(at(day1, 4, 5))          # 04:05, today's Pass 1 exists
        check("8d today's morning pass does not clear yesterday's missing evening pass",
              any(k == "pass_missing" for k, _ in condsA4), str(condsA4))
        check("8d the surviving condition is about yesterday, not today",
              any(str(day) in m for m in miss_msgs(condsA4)), str(condsA4))
        hb.save_state(st_path, stA4)

        # 48h on and the trial is still logging nothing: no message a day
        write_history(hist, morning_d + both_d1)
        linesA5, condsA5, stA5 = run(at(day2, 2, 5))
        check("8e an aged-out miss is still not called recovered",
              not any("recovered - pass_missing" in l for l in linesA5), str(linesA5))
        check("8e nothing is claimed while the trial is still not logging",
              linesA5 == [], str(linesA5))
        check("8e the unverified miss is still carried in state",
              bool(stA5.get("pass_missing")) or bool(stA5.get("pass_missing_earlier")),
              str(stA5))
        hb.save_state(st_path, stA5)

        # rows are logging again, so the current check is clear - but the old row
        # was never written, and that is exactly what the heartbeat must say
        write_history(hist, morning_d + both_d1 + morning_d2)
        linesA6, condsA6, stA6 = run(at(day2, 4, 5))
        check("8f an aged-out miss is never announced as recovered",
              not any("recovered - pass_missing" in l for l in linesA6), str(linesA6))
        check("8f it is reported once as unresolved",
              any("pass_missing_unresolved" in l for l in linesA6), str(linesA6))
        check("8f the report names the pass and the day that were never logged",
              any("PASS_2_EVENING" in l and str(day) in l for l in linesA6), str(linesA6))
        check("8f the report says the current check is clear but the row is unverified",
              any("current" in l and ("not verified" in l or "unverified" in l)
                  for l in linesA6), str(linesA6))
        check("8f closing the alert drops every pass_missing state key",
              not any(k.startswith("pass_missing") for k in stA6), str(stA6))
        hb.save_state(st_path, stA6)

        linesA7, _, _ = run(at(day2, 4, 5))
        check("8f the unresolved report is not repeated", linesA7 == [], str(linesA7))

        # --- B. a row that really appears is a genuine recovery ----------------
        st_path = reset_state()
        write_history(hist, morning_d + both_d1 + morning_d2)
        _, condsB1, stB1 = run(at(day, 17, 30))
        check("8g a miss alerts even when later rows exist",
              any(k == "pass_missing" for k, _ in condsB1), str(condsB1))
        hb.save_state(st_path, stB1)
        write_history(hist, [morning_d[0], evening_d] + both_d1 + morning_d2)
        linesB2, _, stB2 = run(at(day1, 4, 5))
        check("8h a row that really appears is announced as recovered",
              any("recovered - pass_missing" in l for l in linesB2), str(linesB2))
        check("8h the recovery clears the alert state",
              not any(k.startswith("pass_missing") for k in stB2), str(stB2))

        # --- C. a healthy following day does not clear a historical miss -------
        st_path = reset_state()
        write_history(hist, morning_d)
        _, _, stC = run(at(day, 17, 30))
        hb.save_state(st_path, stC)
        # the following day logs both its passes; `day`'s evening row is still absent
        write_history(hist, morning_d + both_d1)
        linesC, condsC, stC2 = run(at(day1, 17, 30))
        check("8i a healthy following day does not announce a recovery",
              not any("recovered - pass_missing" in l for l in linesC), str(linesC))
        check("8i the historical miss is still reported as open",
              any(k == "pass_missing" for k, _ in condsC), str(condsC))
        check("8i the alert stays silent, having already been delivered",
              linesC == [], str(linesC))
        check("8i state still tracks the dated miss",
              str(day) in (stC2.get("pass_missing_rows") or {}), str(stC2))

        # --- D. a continuous outage is one message, not one per day ------------
        st_path = reset_state()
        write_history(hist, morning_d)
        msgs = []
        for when in (at(day, 17, 30), at(day1, 18, 0), at(day2, 18, 0)):
            ls, _, stD = run(when)
            hb.save_state(st_path, stD)
            msgs.extend(ls)
        check("8j a continuous outage is one message, not one per day",
              sum(1 for m in msgs if m.startswith("TRIAL HEARTBEAT")) == 1, str(msgs))
        check("8j no recovery is claimed at any point in the outage",
              not any("recovered - pass_missing" in m for m in msgs), str(msgs))

        # --- E. a derived known-fault window suppresses the open alert -----------
        st_path = reset_state()
        write_history(hist, morning_d)
        _, _, stE = run(at(day, 17, 30))
        hb.save_state(st_path, stE)
        linesE, _, stE2 = run(at(day1, 18, 0), fault=fault_open)
        check("8k an active known fault keeps the pass_missing alert quiet",
              linesE == [], str(linesE))
        check("8k no recovery is claimed while the fault is open",
              not any("recovered" in l for l in linesE), str(linesE))
        check("8k the open fault leaves no pass_missing alert history",
              not any(k.startswith("pass_missing") for k in stE2), str(stE2))
        check("8k the derived window is recorded as an observation",
              (stE2.get("known_fault") or {}).get("open") is True, str(stE2.get("known_fault")))

        # --- F. legacy state: bare string timestamps only ----------------------
        st_path = reset_state()
        write_history(hist, morning_d + both_d1)
        with open(st_path, "w") as f:
            json.dump({"jobs_paused": "2026-10-18T09:00:00",
                       "pass_missing": f"{day}T18:05:13"}, f)
        linesF, condsF, stF = run(at(day1, 2, 5))
        check("8l a legacy string-timestamp alert is not replayed",
              not any("TRIAL HEARTBEAT [pass_missing]" in l for l in linesF), str(linesF))
        check("8l the legacy alert is upgraded to a dated miss",
              str(day) in (stF.get("pass_missing_rows") or {}), str(stF))
        hb.save_state(st_path, stF)
        linesF2, _, _ = run(at(day1, 18, 0))
        check("8l the upgraded miss is still never called recovered",
              not any("recovered - pass_missing" in l for l in linesF2), str(linesF2))

        st_path = reset_state()
        write_history(hist, [morning_d[0], evening_d] + both_d1)
        with open(st_path, "w") as f:
            json.dump({"pass_missing": f"{day}T18:05:13"}, f)
        linesF3, _, _ = run(at(day1, 2, 5))
        check("8m a legacy alert whose row exists now is a real recovery",
              any("recovered - pass_missing" in l for l in linesF3), str(linesF3))

        st_path = reset_state()
        write_history(hist, both + both_d1)
        with open(st_path, "w") as f:
            json.dump({"pass_missing": "not-a-timestamp"}, f)
        linesF4, _, _ = run(at(day1, 4, 5))
        check("8n an unreadable legacy alert is reported unresolved, not recovered",
              not any("recovered - pass_missing" in l for l in linesF4)
              and any("pass_missing_unresolved" in l for l in linesF4), str(linesF4))

        # --- G. an unreadable history file is not evidence of recovery ---------
        st_path = reset_state()
        write_history(hist, morning_d)
        _, _, stH = run(at(day, 17, 30))
        hb.save_state(st_path, stH)
        os.remove(hist)
        linesH, condsH, stH2 = run(at(day1, 4, 5))
        check("8o an unreadable history file alerts",
              any(k == "history_unreadable" for k, _ in condsH), str(condsH))
        check("8o an unreadable history file is not a pass_missing recovery",
              not any("recovered - pass_missing" in l for l in linesH), str(linesH))
        check("8o the open alert survives an unreadable history file",
              bool(stH2.get("pass_missing")) or bool(stH2.get("pass_missing_earlier")),
              str(stH2))
        write_history(hist, both + both_d1)

        # --- H. main(): persistence, and read-only diagnostics -----------------
        # No network in tests: the SoC probe is the only live call.
        hb.soc_state = healthy_soc

        def run_main(argv):
            # --offline keeps this hermetic: a real portal read would let the live
            # W000 fault suppress the alerts these checks are about.
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = hb.main(list(argv) + ["--offline"])
            return rc, buf.getvalue()

        st_path = reset_state()
        write_jobs(jobs, healthy_jobs)
        write_history(hist, morning_d)
        rc, out = run_main(["--now", at(day, 17, 30).isoformat(),
                            "--data-dir", data, "--jobs-file", jobs])
        check("8p main() exits 0 and prints the alert",
              rc == 0 and "pass_missing" in out, f"rc={rc} out={out!r}")
        check("8p main() persists the alert state", os.path.exists(st_path), st_path)
        rc2, out2 = run_main(["--now", at(day, 17, 45).isoformat(),
                              "--data-dir", data, "--jobs-file", jobs])
        check("8p the persisted alert is not repeated by the next run",
              rc2 == 0 and out2.strip() == "", f"rc={rc2} out={out2!r}")

        # a run that records a new day's miss while the alert is already open
        # prints nothing, so state must be saved on change and not only on output
        rc3, out3 = run_main(["--now", at(day1, 18, 0).isoformat(),
                              "--data-dir", data, "--jobs-file", jobs])
        with open(st_path) as f:
            disk = json.load(f)
        check("8p a silent run still persists newly recorded misses",
              rc3 == 0 and out3.strip() == ""
              and str(day1) in (disk.get("pass_missing_rows") or {}),
              f"out={out3!r} state={disk}")

        live_state = os.path.join(hb.CANONICAL_DATA_DIR, ".luxpower_heartbeat_state.json")

        def digest(p):
            try:
                with open(p, "rb") as f:
                    return f.read()
            except OSError:
                return None

        before = digest(live_state)
        rc4, out4 = run_main(["--no-state", "--now", at(day, 17, 30).isoformat(),
                              "--data-dir", hb.CANONICAL_DATA_DIR, "--jobs-file", jobs])
        check("8q --no-state leaves the live state file byte-identical",
              digest(live_state) == before)
        check("8q --no-state leaves no temp file behind",
              not os.path.exists(live_state + ".tmp"))

        # ...and a diagnostic run over test data reports truthfully while writing
        # nothing at all
        st_path = reset_state()
        write_history(hist, morning_d)
        rc4, out4 = run_main(["--no-state", "--now", at(day, 17, 30).isoformat(),
                              "--data-dir", data, "--jobs-file", jobs])
        check("8q a --no-state diagnostic still reports a real miss",
              rc4 == 0 and "pass_missing" in out4, out4)
        check("8q a --no-state diagnostic writes no state file",
              not os.path.exists(st_path))

        st_path = reset_state()
        write_history(hist, both)
        run(at(day1, 4, 5))
        check("8r check() writes no state file by itself", not os.path.exists(st_path))

        # Independent-review regressions: do not claim current knowledge of an
        # aged-out miss, or crash on an unreadable or malformed history file.
        notice = " ".join(hb.unresolved_notice({"count": 1, "first": str(day),
                                                 "last": str(day), "names": ["PASS_2_EVENING"]}))
        check("aged-out notice does not claim the row is still absent",
              "still absent" not in notice and "never appeared" not in notice, notice)
        bad = os.path.join(tmpdir, "history-directory")
        os.mkdir(bad)
        try:
            _, err = hb.read_passes(day, bad)
            check("a directory as history is reported unreadable", bool(err), str(err))
        except Exception as exc:
            check("a directory as history is reported unreadable", False, repr(exc))
        bad_csv = os.path.join(tmpdir, "bad-history.csv")
        with open(bad_csv, "w", encoding="utf-8") as f:
            f.write("wrong,columns\n1,2\n")
        _, err = hb.read_passes(day, bad_csv)
        check("a malformed history header is reported unreadable", bool(err), str(err))
        with open(bad_csv, "w", encoding="utf-8-sig") as f:
            f.write(f"timestamp,execution_pass\n{day}T03:00:00+00:00,PASS_1_MORNING\n")
        seen, err = hb.read_passes(day, bad_csv)
        check("a BOM-prefixed CSV is parsed correctly",
              not err and "PASS_1_MORNING" in seen, str((seen, err)))
        st_path = reset_state()
        with open(st_path, "w") as f:
            json.dump({"pass_missing": f"{day}T18:05:13+00:00"}, f)
        write_history(hist, morning_d)
        try:
            _, _, mixed_state = run(at(day1, 2, 5))
            check("aware legacy alert and naive clock do not crash",
                  bool(mixed_state.get("pass_missing")), str(mixed_state))
        except Exception as exc:
            check("aware legacy alert and naive clock do not crash", False, repr(exc))

        # --- derived known-fault window -----------------------------------------
        # The window is the portal state, not a date: open while W000 is active,
        # closed when it is not, so it never needs extending by hand.
        st_path = reset_state()
        # The derivation must read the producer's real shape, not a hand-built dict.
        produced = w.active_events([{"event": "W000",
                                     "eventText": "Communication failure with battery",
                                     "status": "OPEN", "renormalTime": "",
                                     "startTime": W000_START}])
        derived = hb.fault_state_from_events(produced, noon)
        check("8n the known fault is found in the producer's real shape",
              derived.get("open") is True, str(derived))
        check("8n the derived fault code is W000", derived.get("code") == "W000", str(derived))
        check("8n a key-only event still identifies the fault",
              hb.fault_state_from_events(
                  [{"key": "W000|Communication failure with battery",
                    "message": "W000: Communication failure with battery",
                    "start": W000_START}], noon).get("open") is True,
              "key fallback broken")
        check("8n an unrelated active event is not the known fault",
              hb.fault_state_from_events(fault_other(), noon).get("open") is False,
              str(hb.fault_state_from_events(fault_other(), noon)))
        write_jobs(jobs, paused)
        write_history(hist, both[:1])
        lines8, conds8, st8 = run(evening, soc=stale_soc, fault=fault_open)
        check("8n during an open known fault the expected conditions are silent",
              lines8 == [], str(lines8))
        check("8n the conditions were still detected, just not alerted",
              {"jobs_paused", "soc_stale", "pass_missing"} <= {k for k, _ in conds8},
              str(conds8))
        check("8n the fault observation is cached in state",
              (st8.get("known_fault") or {}).get("open") is True,
              str(st8.get("known_fault")))

        lines9, _, _ = run(evening, soc=broken_soc, fault=fault_open)
        check("8n a surprise still alerts during an open fault",
              any("soc_unreadable" in l for l in lines9), str(lines9))
        check("8n the alert names the active fault as context",
              any(f"[active fault: W000: Communication failure with battery "
                  f"(since {W000_START})]" in l for l in lines9), str(lines9))
        check("8n no dict repr leaks into the context",
              not any("{'key'" in l or "'muted_at'" in l for l in lines9), str(lines9))

        # a different fault must not explain away the expected-state alerts
        hb.save_state(st_path, {})
        lines9b, _, _ = run(evening, soc=stale_soc, fault=fault_other)
        check("8n a non-W000 fault does not suppress the expected-state alerts",
              any("soc_stale" in l for l in lines9b), str(lines9b))

        # the fault closing brings alerting back, once, with the evidence
        hb.save_state(st_path, st8)
        lines10, _, st10 = run(evening, soc=stale_soc, fault=fault_closed)
        check("8n the fault clearing is reported once",
              any("known fault cleared" in l for l in lines10), str(lines10))
        check("8n the cleared notice carries the evidence",
              any(f"W000 since {W000_START}" in l for l in lines10), str(lines10))
        check("8n suppression lifts when the fault closes",
              any("soc_stale" in l for l in lines10), str(lines10))
        hb.save_state(st_path, st10)
        lines10b, _, _ = run(evening, soc=stale_soc, fault=fault_closed)
        check("8n the cleared notice does not repeat",
              not any("known fault cleared" in l for l in lines10b), str(lines10b))
        check("8n an already-alerted condition stays silent",
              lines10b == [], str(lines10b))

        # --- unreadable portal: tolerance, then fall back to alerting -----------
        st_path = reset_state()
        write_jobs(jobs, healthy_jobs)
        write_history(hist, both)

        def cached(observed):
            return {"known_fault": {"open": True, "code": "W000",
                                    "message": "W000: Communication failure with battery",
                                    "start": W000_START,
                                    "observed_at": observed.isoformat()}}

        hb.save_state(st_path, cached(evening - datetime.timedelta(hours=1)))
        lines12, conds12, _ = run(evening, soc=stale_soc, fault=fault_unreadable)
        check("8o a failed read inside the tolerance keeps the suppression",
              lines12 == [], str(lines12))
        check("8o the tolerance does not invent a fault-state alert",
              not any(k == "fault_state_unreadable" for k, _ in conds12), str(conds12))

        hb.save_state(st_path, cached(evening - datetime.timedelta(hours=4)))
        lines13, _, _ = run(evening, soc=stale_soc, fault=fault_unreadable)
        check("8o an unverifiable fault state stops suppressing",
              any("soc_stale" in l for l in lines13), str(lines13))
        check("8o the unreadable fault state is reported",
              any("fault_state_unreadable" in l for l in lines13), str(lines13))
        check("8o the failure says suppression was not applied",
              any("must not silence" in l for l in lines13), str(lines13))

        st_path = reset_state()
        lines14, _, _ = run(evening, soc=stale_soc, fault=fault_unreadable)
        check("8o a first failed read with no cache does not suppress",
              any("soc_stale" in l for l in lines14), str(lines14))
        check("8o a failed read never claims the fault cleared",
              not any("known fault cleared" in l for l in lines14), str(lines14))

        # --- main() wiring ------------------------------------------------------
        rc = hb.main(["--no-state", "--offline", "--now", noon.isoformat(), "--data-dir", data,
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
