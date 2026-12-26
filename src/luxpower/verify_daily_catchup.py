#!/usr/bin/env python3
"""P-64 close-out check: did today's daily jobs run clean against the SQLite store?

Read-only. Prints one short line when everything checks out, and a line per
failing check when it does not. Exit 0 = all checks passed.

Checks:
  1. The three daily jobs completed today in `job_runs` (luxpower.db) with none failed
  2. Each artifact they write has a row from today in `luxpower.db`
  3. The 2-minute HA sync is still live (`sync_state` updated within 45m)
  4. The store holds everything any legacy frozen flat files hold (missing/differing = 0)
  5. Today's captured stdout/stderr tails in `job_runs` carry no failure markers
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import sqlite3
from zoneinfo import ZoneInfo

from luxpower import config as _cfg
from luxpower import db as ldb

ROOT = os.environ.get("P64_ROOT") or _cfg.REPO_ROOT
TZ = ZoneInfo("Europe/London")
_DEFAULT_DB = _cfg.DEFAULT_DB_FILE
_DEFAULT_STATUS_LOG = os.path.join(_cfg.DEFAULT_DATA_DIR, "p64_catchup.log")
DB = os.environ.get("P64_DB") or _DEFAULT_DB
STATUS_LOG = os.environ.get("P64_STATUS_LOG") or _DEFAULT_STATUS_LOG


def _db_path() -> str:
    return _cfg.db_path(os.environ.get("P64_DB") or None, module_value=DB)


def _status_log_path() -> str:
    explicit = os.environ.get("P64_STATUS_LOG")
    if explicit:
        return explicit
    if os.path.normpath(STATUS_LOG) != os.path.normpath(_DEFAULT_STATUS_LOG):
        return STATUS_LOG
    return os.path.join(_cfg.data_dir(), "p64_catchup.log")

# Logical job IDs in config/schedule.json -> (display name, earliest local slot)
JOBS = {
    "forecast_plane_probe": ("forecast_plane_probe", dt.time(0, 10)),
    "shadow_forecast": ("luxpower_shadow_forecast", dt.time(9, 0)),
    "forecast_daily_review": ("forecast_daily_review", dt.time(9, 20)),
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

# Post-switch the store is the only writer, so these tables legitimately diverge
# from any pre-switch frozen CSVs: state moves every tick, and trial_log rows
# gained columns (logged_at) that the frozen CSV never had.
KEYS_ONLY = {"sync_state", "heartbeat_alert_state", "virtual_battery_state", "trial_log"}
FAILURE_MARKERS = re.compile(
    r"Traceback|LIVE SHADOW FAILED|^FAILED|SchemaDrift|unreadable",
    re.MULTILINE,
)


def parse_ts(raw):
    if not raw:
        return None
    text = str(raw).strip().replace("Z", "+00:00")
    try:
        stamp = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=dt.UTC)


def _open_ro(path: str) -> sqlite3.Connection:
    uri = f"{pathlib.Path(os.path.abspath(path)).as_uri()}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=5.0)
    con.row_factory = sqlite3.Row
    return con


def _today_job_runs(con: sqlite3.Connection, now_local: dt.datetime, job_id: str) -> list[dict]:
    """Return `job_runs` rows for `job_id` falling on `now_local.date()` in Europe/London."""
    local_midnight = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    # 2h buffer before local midnight guarantees BST (UTC+1) and DST spring/fall days
    # never miss an early-morning UTC timestamp from the previous UTC date.
    cutoff_utc = (local_midnight - dt.timedelta(hours=2)).astimezone(dt.UTC).isoformat()
    rows = con.execute(
        "select id, job_id, started_at, finished_at, status, exit_code, stdout_tail, stderr_tail "
        "from job_runs where job_id = ? and started_at >= ? order by started_at desc, id desc",
        (job_id, cutoff_utc),
    ).fetchall()
    out: list[dict] = []
    for row in rows:
        stamp = parse_ts(row["started_at"])
        if stamp is None:
            continue
        if stamp.astimezone(TZ).date() == local_midnight.date():
            item = dict(row)
            item["_local_start"] = stamp.astimezone(TZ)
            out.append(item)
    return out


def check_jobs(now, problems):
    now = now.astimezone(TZ)
    db_file = _db_path()
    if not os.path.exists(db_file):
        problems.append(f"no store at {db_file}")
        return
    try:
        con = _open_ro(db_file)
    except sqlite3.Error as exc:
        problems.append(f"store unreadable ({exc})")
        return
    try:
        has_table = con.execute(
            "select 1 from sqlite_master where type='table' and name='job_runs'"
        ).fetchone()
        if not has_table:
            problems.append("job_runs table missing (schema < v6; run migration)")
            return
        for job_id, (name, due) in JOBS.items():
            rows = _today_job_runs(con, now, job_id)
            failed = [
                r
                for r in rows
                if r["status"] in ("failed", "timeout")
                or (r["exit_code"] is not None and r["exit_code"] != 0)
            ]
            if failed:
                problems.append(
                    f"{name}: {len(failed)} failed run(s) today ({failed[0]['status']})"
                )
            if now.time() < due:
                continue
            done = [r for r in rows if r["status"] == "ok"]
            if not done:
                if any(r["status"] == "skipped_paused" for r in rows):
                    problems.append(f"{name}: paused today (skipped_paused)")
                else:
                    problems.append(f"{name}: no completed run today ({len(rows)} run(s))")
                continue
            if not any(r["_local_start"].time() >= due for r in done):
                problems.append(f"{name}: no run at/after its {due:%H:%M} slot today")
    finally:
        con.close()


def check_freshness(now, problems):
    now = now.astimezone(TZ)
    db_file = _db_path()
    if not os.path.exists(db_file):
        problems.append(f"no store at {db_file}")
        return
    try:
        con = _open_ro(db_file)
    except sqlite3.Error as exc:
        problems.append(f"store unreadable ({exc})")
        return
    try:
        for label, (table, column, due) in FRESH.items():
            if now.time() < due:
                continue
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
                problems.append(
                    f"{label}: newest row is {local:%Y-%m-%d %H:%M}, "
                    f"expected today at/after {due:%H:%M}"
                )
        sync = con.execute("select updated_at from sync_state").fetchone()
        stamp = parse_ts(sync[0]) if sync else None
        if stamp is None:
            problems.append("sync_state: no row")
        elif (now.astimezone(dt.UTC) - stamp.astimezone(dt.UTC)) > dt.timedelta(minutes=45):
            problems.append(
                f"sync_state: last updated {stamp.astimezone(TZ):%H:%M}, "
                "the 2-minute sync has stopped"
            )
    finally:
        con.close()


def _digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def check_parity(problems):
    db_file = _db_path()
    if not os.path.exists(db_file):
        return
    con = ldb.connect_readonly(db_file)
    try:
        result, _ = ldb.parity(con, ROOT, os.path.join(ROOT, "logs"))
    finally:
        con.close()
    for table, (_src, missing, diffs, _extra, samples) in result.items():
        if missing:
            problems.append(f"{table}: {missing} row(s) from the frozen file are missing")
        elif diffs and table not in KEYS_ONLY:
            problems.append(f"{table}: {diffs} differing row(s) (first: {samples[:1]})")


def check_output_today(now, problems):
    now = now.astimezone(TZ)
    db_file = _db_path()
    if not os.path.exists(db_file):
        return
    try:
        con = _open_ro(db_file)
    except sqlite3.Error:
        return
    try:
        has_table = con.execute(
            "select 1 from sqlite_master where type='table' and name='job_runs'"
        ).fetchone()
        if not has_table:
            return
        for job_id, (name, _) in JOBS.items():
            for row in _today_job_runs(con, now, job_id):
                combined = "\n".join(
                    part for part in (row.get("stdout_tail"), row.get("stderr_tail")) if part
                )
                if not combined:
                    continue
                hit = FAILURE_MARKERS.search(combined)
                if hit:
                    problems.append(
                        f"{name}: today's output contains {hit.group(0)!r} (run #{row['id']})"
                    )
    finally:
        con.close()


def main(argv=None, now=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--json", action="store_true", help="machine-readable result")
    args = ap.parse_args([] if argv is None else argv)

    if now is None:
        now = dt.datetime.now(TZ)
    problems: list[str] = []
    created: list[str] = []
    check_jobs(now, problems)
    check_freshness(now, problems)
    check_parity(problems)
    check_output_today(now, problems)

    line = (
        f"P-64 close-out {now:%Y-%m-%d %H:%M}: "
        + (
            "all checks passed - 3 daily jobs clean, store caught up"
            if not problems
            else f"{len(problems)} problem(s): " + "; ".join(problems)
        )
    )
    try:
        with open(_status_log_path(), "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass

    if args.json:
        print(
            json.dumps(
                {
                    "ok": not problems,
                    "checked_at": now.isoformat(),
                    "problems": problems,
                    "baseline_created": created,
                },
                indent=1,
            )
        )
    else:
        print(line if not problems else "\n".join(["P-64 close-out FAILED:", *problems]))
    return 0 if not problems else 1
