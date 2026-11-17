#!/usr/bin/env python3
"""Backfill solar_forecast_history and solar_yield_history from captures + HA (TASK-73 / #100).

Dry-run by default; pass --apply to take a safe sqlite backup and persist rows.
Pre-2026-11-09 has only per-plane raw and EW-group raw curves; calibrated and Open-Meteo
curves are left absent before that date.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sqlite3
import sys
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from luxpower import common as lpc  # noqa: E402
from luxpower import db as ldb  # noqa: E402
from luxpower import optimizer as opt  # noqa: E402
from luxpower import solar_history as sh  # noqa: E402

CALIBRATED_START_DAY = "2026-11-09"
RECONCILE_TOLERANCE_KWH = 0.05


def reconcile_day(yield_total: float | None, scored_actual: float | None,
                  threshold: float = RECONCILE_TOLERANCE_KWH) -> dict:
    """Compare backfilled daily yield against scored forecast_planes_scores.actual_kwh."""
    if yield_total is None or scored_actual is None:
        return {"diff_kwh": None, "mismatch": False, "flag": None}
    diff = round(float(yield_total) - float(scored_actual), 6)
    mismatch = abs(diff) > threshold
    return {
        "diff_kwh": diff,
        "mismatch": mismatch,
        "flag": "RECONCILE_MISMATCH" if mismatch else "OK",
    }


def backup_store(src_path: str, when: dt.datetime | None = None) -> str:
    """Create a WAL-safe SQLite backup next to `src_path` via the backup API."""
    stamp = (when or dt.datetime.now(dt.timezone.utc)).strftime("%Y%m%dT%H%M")
    dst_path = f"{src_path}.bak.{stamp}"
    src = ldb.connect(src_path)
    dst = sqlite3.connect(dst_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return dst_path


def _earliest_capture_day(con: sqlite3.Connection) -> dt.date | None:
    days: list[dt.date] = []
    for table in ("forecast_planes_capture", "forecast_live_shadow_capture"):
        for (raw,) in con.execute(f"select distinct operating_day from {table}"):
            text = (raw or "").strip()
            if not text:
                continue
            try:
                days.append(dt.date.fromisoformat(text))
            except ValueError:
                continue
    return min(days) if days else None


def _scored_actual_for_day(con: sqlite3.Connection, day_str: str) -> float | None:
    row = con.execute(
        "select actual_kwh from forecast_planes_scores "
        "where operating_day = ? and actual_kwh is not null "
        "order by scored_at desc limit 1",
        (day_str,),
    ).fetchone()
    return float(row[0]) if row and row[0] is not None else None


def _table_rows_for_day(con: sqlite3.Connection, table: str, day_str: str) -> list[dict]:
    cur = con.execute(f"select * from {table} where operating_day = ?", (day_str,))
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur]


def _format_counts(counts: Counter) -> str:
    if not counts:
        return "none"
    return ",".join(f"{pg}/{kind}={n}" for (pg, kind), n in sorted(counts.items()))


def format_day_line(summary: dict, apply: bool) -> str:
    mode = "apply" if apply else "dry-run"
    counts = _format_counts(summary["forecast_counts"])
    yield_str = (
        f"{summary['yield_kwh']:.3f}kWh({summary['yield_rows']}h)"
        if summary["yield_kwh"] is not None
        else "skipped"
    )
    scored_str = (
        f"{summary['scored_actual_kwh']:.3f}kWh"
        if summary["scored_actual_kwh"] is not None
        else "none"
    )
    diff_str = (
        f"{summary['diff_kwh']:+.3f}kWh"
        if summary["diff_kwh"] is not None
        else "n/a"
    )
    flag = f" {summary['flag']}" if summary["flag"] == "RECONCILE_MISMATCH" else ""
    return (
        f"{summary['operating_day']} [{mode}] forecast=({counts}) "
        f"yield={yield_str} scored={scored_str} diff={diff_str}{flag}"
    )


def run_backfill(db_path: str | None = None, from_day: dt.date | None = None,
                 to_day: dt.date | None = None, apply: bool = False,
                 do_forecast: bool = True, do_yield: bool = True,
                 fetch_fn=None, history_fn=None, env: dict | None = None,
                 ew_entries=None) -> dict:
    """Run forecast and/or yield backfill across [from_day, to_day] inclusive."""
    target = ldb.db_path(db_path)
    if not os.path.exists(target):
        raise FileNotFoundError(f"store not found at {target}")

    con = ldb.connect(target)
    try:
        version = ldb.schema_version(con)
        if apply and version != ldb.SCHEMA_VERSION:
            raise RuntimeError(
                f"refusing --apply: {target} is schema v{version}, expected v{ldb.SCHEMA_VERSION}"
            )
        if version < 3:
            raise RuntimeError(
                f"refusing: {target} is schema v{version}, expected at least v3"
            )
        earliest = _earliest_capture_day(con)
    finally:
        con.close()

    yesterday = dt.datetime.now(lpc.LONDON_TZ).date() - dt.timedelta(days=1)
    end_day = to_day or yesterday
    start_day = from_day or earliest
    if start_day is None or start_day > end_day:
        return {"db": target, "backup": None, "days": []}

    backup_path = backup_store(target) if apply else None
    if ew_entries is None:
        ew_entries = sh._resolve_group_entries(opt.FORECAST_GROUP_NAME)

    summaries = []
    cur_day = start_day
    while cur_day <= end_day:
        day_str = cur_day.isoformat()
        con = ldb.connect(target)
        try:
            plane_captures = _table_rows_for_day(con, "forecast_planes_capture", day_str) if do_forecast else []
            shadow_captures = _table_rows_for_day(con, "forecast_live_shadow_capture", day_str) if do_forecast else []
            scored_actual = _scored_actual_for_day(con, day_str)
        finally:
            con.close()

        forecast_rows: list[dict] = []
        if do_forecast:
            plane_rows: list[dict] = []
            for rec in plane_captures:
                plane_rows.extend(sh.rows_from_plane_capture(rec))
            group_rows = sh.group_plane_rows(plane_rows, ew_entries, opt.FORECAST_GROUP_NAME)
            shadow_rows: list[dict] = []
            for rec in shadow_captures:
                for r in sh.rows_from_live_shadow(rec):
                    # Pre-2026-11-09 never captured calibrated or Open-Meteo curves; never fake them.
                    if day_str < CALIBRATED_START_DAY and (
                        r["curve_kind"] == "calibrated" or r["model_source"] == "open-meteo"
                    ):
                        continue
                    shadow_rows.append(r)
            forecast_rows = plane_rows + group_rows + shadow_rows
            if apply and forecast_rows:
                sh.persist_forecast_rows(forecast_rows, path=target)

        forecast_counts = Counter((r["plane_group"], r["curve_kind"]) for r in forecast_rows)

        yield_rows: list[dict] = []
        yield_total: float | None = None
        if do_yield:
            yield_rows = sh.yield_rows_for_day(
                cur_day,
                source="auto",
                fetch_fn=fetch_fn,
                history_fn=history_fn,
                env=env,
            )
            yield_total = round(sum(r["yield_kwh"] for r in yield_rows), 6)
            if apply and yield_rows:
                sh.persist_yield_rows(yield_rows, path=target)

        rec_status = reconcile_day(yield_total, scored_actual)
        summaries.append({
            "operating_day": day_str,
            "forecast_rows": len(forecast_rows),
            "forecast_counts": forecast_counts,
            "yield_rows": len(yield_rows),
            "yield_kwh": yield_total,
            "scored_actual_kwh": scored_actual,
            "diff_kwh": rec_status["diff_kwh"],
            "mismatch": rec_status["mismatch"],
            "flag": rec_status["flag"],
        })
        cur_day += dt.timedelta(days=1)

    return {"db": target, "backup": backup_path, "days": summaries}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--from", dest="from_day", help="start operating_day (YYYY-MM-DD)")
    parser.add_argument("--to", dest="to_day", help="end operating_day (YYYY-MM-DD)")
    parser.add_argument("--apply", action="store_true", help="take backup and persist to store")
    parser.add_argument("--db", default=None, help="SQLite store path (default: LUXPOWER_DB or logs/luxpower.db)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--forecast", action="store_true", help="backfill forecasts only")
    mode.add_argument("--yield", dest="yield_only", action="store_true", help="backfill yield only")
    mode.add_argument("--both", action="store_true", help="backfill both forecasts and yield (default)")
    args = parser.parse_args(argv)

    do_forecast = not args.yield_only
    do_yield = not args.forecast
    from_day = dt.date.fromisoformat(args.from_day) if args.from_day else None
    to_day = dt.date.fromisoformat(args.to_day) if args.to_day else None

    try:
        result = run_backfill(
            db_path=args.db,
            from_day=from_day,
            to_day=to_day,
            apply=args.apply,
            do_forecast=do_forecast,
            do_yield=do_yield,
        )
    except (FileNotFoundError, RuntimeError, ValueError, sqlite3.Error) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if result["backup"]:
        print(f"Backup written: {result['backup']}")
    for summary in result["days"]:
        print(format_day_line(summary, apply=args.apply))
    if not result["days"]:
        print("No days in backfill range.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
