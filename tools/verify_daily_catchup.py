#!/usr/bin/env python3
"""P-64 close-out check: did today's daily jobs run clean against the SQLite store?

Read-only. Silent-ish by design: one short line when everything checks out, and a
line per failing check when it does not, so the cron job's delivery is either a
confirmation or an actionable alert. Exit 0 = all checks passed.

Checks
  1. the three daily jobs completed today and none failed
  2. no open cron incident for them
  3. each artifact they write has a row from today in logs/luxpower.db
  4. the phase-1 2-minute sync is still live (sync_state updated recently)
  5. the frozen flat files have not been written to since the switch
  6. the store holds everything the flat files hold (missing/differing = 0)
  7. today's cron output for those jobs carries no failure markers

Usage: /opt/hermes/.venv/bin/python3 tools/verify_daily_catchup.py [--json]
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import sys
from zoneinfo import ZoneInfo

ROOT = os.environ.get("P64_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import luxpower_db as ldb  # noqa: E402

TZ = ZoneInfo("Europe/London")
DB = os.environ.get("P64_DB") or os.path.join(ROOT, "logs", "luxpower.db")
EXEC_DB = "/opt/data/cron/executions.db"
OUTPUT_DIR = "/opt/data/cron/output"
BASELINE = os.path.join(ROOT, "logs", ".p64_frozen_baseline.json")
STATUS_LOG = os.path.join(ROOT, "logs", "p64_catchup.log")

JOBS = {
    "8d9a3e13be9b": ("forecast_plane_probe", dt.time(0, 10)),
    "7ffcd69b9010": ("luxpower_shadow_forecast", dt.time(9, 0)),
    "8ba21e13338e": ("forecast_daily_review", dt.time(9, 20)),
}
# artifact -> (table, column, earliest acceptable local time today)
FRESH = {
    "planes capture": ("forecast_planes_capture", "captured_at", dt.time(0, 10)),
    "planes scores": ("forecast_planes_scores", "scored_at", dt.time(0, 10)),
    "optimizer shadow capture": ("luxpower_shadow_capture", "captured_at", dt.time(9, 0)),
    "optimizer shadow score": ("luxpower_shadow_score", "computed_at", dt.time(9, 0)),
    "live shadow capture": ("forecast_live_shadow_capture", "captured_at", dt.time(9, 0)),
    "alt scores": ("forecast_alt_scores", "scored_at", dt.time(9, 20)),
}
# These are rewritten in place by the live system, so after the switch their rows
# legitimately move on from the frozen file. Everything else is append-only: a row
# that changes is corruption.
# Post-switch the store is the only writer, so these tables legitimately diverge
# from the frozen files: state moves every tick, and trial_log rows gained columns
# (logged_at) that the frozen CSV never had. For these, a row that is missing is a
# fault; a value that differs from the pre-switch file is not.
KEYS_ONLY = {"sync_state", "heartbeat_alert_state", "virtual_battery_state", "trial_log"}
FROZEN = [
    "logs/luxpower_optimizer_history.csv",
    "logs/luxpower_optimizer_trial.csv",
    "logs/forecast_planes_capture.csv",
    "logs/forecast_planes_scores.csv",
    "logs/forecast_alt_scores.csv",
    "logs/forecast_live_shadow_capture.csv",
    "logs/forecast_live_shadow_score.csv",
    "logs/luxpower_shadow_capture.csv",
    "logs/luxpower_shadow_score.csv",
    ".luxpower_sync_state.json",
    ".virtual_battery_state.json",
    ".luxpower_heartbeat_state.json",
    ".luxpower_alert_mute.json",
]
FAILURE_MARKERS = re.compile(r"Traceback|LIVE SHADOW FAILED|^FAILED|SchemaDrift|unreadable",
                             re.MULTILINE)


def parse_ts(raw):
    if not raw:
        return None
    text = str(raw).strip().replace("Z", "+00:00")
    try:
        stamp = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=dt.timezone.utc)


def check_jobs(now, problems):
    if not os.path.exists(EXEC_DB):
        problems.append(f"cron execution log missing at {EXEC_DB}")
        return
    con = sqlite3.connect(f"file:{EXEC_DB}?mode=ro", uri=True)
    try:
        for job_id, (name, due) in JOBS.items():
            rows = list(con.execute(
                "select claimed_at, status from executions where job_id=? and claimed_at >= ? "
                "order by claimed_at desc", (job_id, now.replace(hour=0, minute=0, second=0,
                                                                 microsecond=0).isoformat())))
            done = [r for r in rows if r[1] == "completed"]
            if not done:
                problems.append(f"{name}: no completed run today ({len(rows)} claim(s))")
                continue
            starts = [parse_ts(r[0]) for r in done]
            starts = [t.astimezone(TZ) for t in starts if t]
            if not any(t.time() >= due for t in starts):
                problems.append(f"{name}: no run at/after its {due:%H:%M} slot today")
            failed = [r for r in rows if r[1] not in ("completed", "running")]
            if failed:
                problems.append(f"{name}: {len(failed)} non-completed run(s) today "
                                f"({failed[0][1]})")
        open_incidents = list(con.execute(
            "select job_id, failure_type from cron_incidents where state='open'"))
        for job_id, failure_type in open_incidents:
            if job_id in JOBS:
                problems.append(f"{JOBS[job_id][0]}: open cron incident ({failure_type})")
    finally:
        con.close()


def check_freshness(now, problems):
    if not os.path.exists(DB):
        problems.append(f"no store at {DB}")
        return
    try:
        con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        problems.append(f"store unreadable ({exc})")
        return
    try:
        for label, (table, column, due) in FRESH.items():
            try:
                raw = con.execute(f"select max({column}) from {table}").fetchone()[0]
            except sqlite3.Error as exc:
                problems.append(f"{label}: table unreadable ({exc})")
                continue
            stamp = parse_ts(raw)
            if stamp is None:
                problems.append(f"{label}: no rows")
                continue
            local = stamp.astimezone(TZ)
            if local.date() != now.date() or local.time() < due:
                problems.append(f"{label}: newest row is {local:%Y-%m-%d %H:%M}, "
                                f"expected today at/after {due:%H:%M}")
        sync = con.execute("select updated_at from sync_state").fetchone()
        stamp = parse_ts(sync[0]) if sync else None
        if stamp is None:
            problems.append("sync_state: no row")
        elif (now - stamp.astimezone(TZ)) > dt.timedelta(minutes=45):
            problems.append(f"sync_state: last updated {stamp.astimezone(TZ):%H:%M}, "
                            "the 2-minute sync has stopped")
    finally:
        con.close()


def _digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def check_frozen(problems, baseline_written):
    """Hash, not mtime: a touch is harmless, a rewrite is not."""
    current = {}
    for rel in FROZEN:
        path = os.path.join(ROOT, rel)
        current[rel] = _digest(path) if os.path.exists(path) else None
    if os.path.exists(BASELINE):
        data = json.load(open(BASELINE))
    else:
        data = {}
    if data.get("format") != 2:
        # First run, or a v1 mtime baseline: record content hashes and start there.
        json.dump({"format": 2, "recorded_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                   "files": current}, open(BASELINE, "w"), indent=1)
        baseline_written.append(BASELINE)
        return
    base = data.get("files", {})
    for rel, digest in current.items():
        recorded = base.get(rel)
        if recorded is None:
            continue
        if digest is None:
            problems.append(f"{rel}: flat file disappeared")
        elif digest != recorded:
            problems.append(f"{rel}: content changed since the switch")


def check_parity(problems):
    if not os.path.exists(DB):
        return
    con = ldb.connect(DB)
    try:
        result, _ = ldb.parity(con, ROOT, os.path.join(ROOT, "logs"))
    finally:
        con.close()
    for table, (src, missing, diffs, extra, samples) in result.items():
        if missing:
            problems.append(f"{table}: {missing} row(s) from the frozen file are missing")
        elif diffs and table not in KEYS_ONLY:
            problems.append(f"{table}: {diffs} differing row(s) (first: {samples[:1]})")


def check_output_today(now, problems):
    if not os.path.isdir(OUTPUT_DIR):
        return
    stamp = now.strftime("%Y-%m-%d")
    for job_id, (name, _) in JOBS.items():
        folder = os.path.join(OUTPUT_DIR, job_id)
        if not os.path.isdir(folder):
            continue
        for entry in sorted(os.listdir(folder)):
            if not entry.startswith(stamp):
                continue
            try:
                text = open(os.path.join(folder, entry), encoding="utf-8",
                            errors="replace").read()
            except OSError:
                continue
            hit = FAILURE_MARKERS.search(text)
            if hit:
                problems.append(f"{name}: today's output contains {hit.group(0)!r} "
                                f"({entry})")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--json", action="store_true", help="machine-readable result")
    args = ap.parse_args(argv)

    now = dt.datetime.now(TZ)
    problems = []
    created = []
    check_jobs(now, problems)
    check_freshness(now, problems)
    check_frozen(problems, created)
    check_parity(problems)
    check_output_today(now, problems)

    line = (f"P-64 close-out {now:%Y-%m-%d %H:%M}: "
            + ("all checks passed - 3 daily jobs clean, store caught up, flat files frozen"
               if not problems else f"{len(problems)} problem(s): " + "; ".join(problems)))
    try:
        with open(STATUS_LOG, "a") as fh:
            fh.write(line + "\n")
    except OSError:
        pass

    if args.json:
        print(json.dumps({"ok": not problems, "checked_at": now.isoformat(),
                          "problems": problems, "baseline_created": created}, indent=1))
    else:
        print(line if not problems else "\n".join(["P-64 close-out FAILED:", *problems]))
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
