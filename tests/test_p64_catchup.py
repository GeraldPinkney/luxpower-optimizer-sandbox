#!/usr/bin/env python3
"""Tests for the P-64 close-out check: it must pass on a healthy store and bite on a
stale, frozen-broken or corrupted one.

Run: /opt/hermes/.venv/bin/python3 tests/test_p64_catchup.py
"""
import datetime as dt
import importlib.util
import os
import shutil
import sqlite3
import sys
import tempfile

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIVE = os.environ.get("LUXPOWER_LIVE", "/opt/data/scripts")
LIVE_DB = os.path.join(LIVE, "logs", "luxpower.db")
PASSED = FAILED = SKIPPED = 0


def check(label, cond, extra=None):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"-> PASS: {label}")
    else:
        FAILED += 1
        print(f"-> FAIL: {label} {extra}")


def load(root=LIVE, db=LIVE_DB):
    os.environ["P64_ROOT"] = root
    os.environ["P64_DB"] = db
    os.environ["LUXPOWER_LIVE"] = root
    spec = importlib.util.spec_from_file_location(
        "verify_daily_catchup", os.path.join(SCRIPTS, "tools", "verify_daily_catchup.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main():
    if not os.path.exists(LIVE_DB):
        print("=== 0 passed, 0 failed, 1 skipped (no live store) ===")
        return 0

    m = load()
    now = dt.datetime.now(m.TZ)
    problems = []
    m.check_freshness(now, problems)
    m.check_jobs(now, problems)
    m.check_frozen(problems, [])
    m.check_parity(problems)
    check("a healthy live store passes every check", not problems, problems[:2])

    later = now + dt.timedelta(days=1)
    stale = []
    m.check_freshness(later, stale)
    check("a day without runs is reported", len(stale) >= 5, len(stale))

    jobs = []
    m.check_jobs(later, jobs)
    check("missing runs for the three daily jobs are reported", len(jobs) >= 3, jobs)

    # a flat file rewritten after the switch must be caught; a touch must not
    victim = os.path.join(LIVE, "logs", "luxpower_optimizer_trial.csv")
    if os.path.exists(m.BASELINE) and os.path.exists(victim):
        before = open(m.BASELINE).read()
        original = open(victim, "rb").read()
        stat = os.stat(victim)
        try:
            os.utime(victim, (stat.st_atime, stat.st_mtime + 120))
            touched = []
            m.check_frozen(touched, [])
            check("a touched flat file is not an alarm", not touched, touched[:1])

            with open(victim, "ab") as fh:
                fh.write(b"\n")
            rewritten = []
            m.check_frozen(rewritten, [])
            check("a rewritten flat file is caught",
                  any("content changed" in p for p in rewritten), rewritten[:1])
        finally:
            # restore the file byte for byte: this test must not trip the next real run
            with open(victim, "wb") as fh:
                fh.write(original)
            os.utime(victim, (stat.st_atime, stat.st_mtime))
            open(m.BASELINE, "w").write(before)
    else:
        print("-> SKIP: frozen-file check (no baseline yet)")

    # a corrupted append-only row must be caught; a moved live row must not
    tmp = tempfile.mkdtemp()
    copy = os.path.join(tmp, "copy.db")
    shutil.copy2(LIVE_DB, copy)
    con = sqlite3.connect(copy)
    con.execute("update optimizer_history set estimated_savings_gbp = 999.5 "
                "where rowid = (select min(rowid) from optimizer_history)")
    con.commit()
    con.close()
    broken = load(db=copy)
    bad = []
    broken.check_parity(bad)
    check("a rewritten history row is caught", any("optimizer_history" in p for p in bad), bad[:1])
    check("a live state row moving on is not counted",
          not any(p.startswith(("sync_state", "heartbeat_alert_state")) for p in bad), bad[:3])

    absent = load(db=os.path.join(tmp, "absent.db"))
    missing = []
    absent.check_freshness(now, missing)
    check("a missing store is reported, not raised", any("no store" in p for p in missing), missing)

    print()
    if FAILED:
        print(f"=== {FAILED} FAILED, {PASSED} passed ===")
        return 1
    print(f"=== ALL {PASSED} CATCH-UP CHECKS PASSED ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
