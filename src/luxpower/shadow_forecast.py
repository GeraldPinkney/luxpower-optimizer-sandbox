#!/usr/bin/env python3
"""Read-only shadow scoring of the solar forecast, for days the trial cannot use.

Why this exists
---------------
While the battery BMS link is down the trial cannot run: Passes 1 and 2 are
paused, no day is logged, and the Stage 1 gate clock is stopped. But the *solar*
half of the forecaster does not depend on the battery - it is a forecast compared
with generation. Those days are measurable and should not be thrown away.

Capture, then score
-------------------
Forecast.Solar only serves today and tomorrow, so a past day's forecast cannot be
reconstructed after the fact (verified: asking for 20 Oct 2026 returned 0 hourly
points while today returned 11). Scoring therefore has to be two-phase:

  1. CAPTURE today's hourly forecast now, stamped with the parser version and the
     code version, into a shadow capture CSV;
  2. SCORE a captured day once that operating day is complete, by integrating the
     actual PV series from Home Assistant and comparing.

The consequence is honest but worth stating: shadow evidence starts from the day
this first runs. It cannot recover the days already lost (18-21 Oct).

Guarantees
----------
  * reads Home Assistant only (GET history) and the local forecast parser;
  * NO inverter writes, NO optimizer pass, and it never touches the trial CSV,
    the optimizer history CSV or the virtual battery state;
  * every scored row carries data_quality=SHADOW, so it can never be counted as a
     measured day by the Stage 1 gate;
  * SoC, export and cash are left blank rather than zero - with no working
     battery they are unknown, not nil (the P-36 lesson).

The scheduled shadow job also captures tomorrow's Forecast.Solar hourly curve and
an independent Open-Meteo live hourly-GHI curve in the same 02:00–02:00 local
operating-day window. Open-Meteo's candidate PV uses a prior-only rolling median
of up to ten valid actual/GHI ratios, a minimum of five prior days, and the live
Forecast.Solar inverter cap. It remains shadow-only; no optimizer plan is changed.

Usage
-----
    python3 luxpower_shadow_forecast.py                 # capture today + score pending
    python3 luxpower_shadow_forecast.py --capture-only
    python3 luxpower_shadow_forecast.py --score-only
    python3 luxpower_shadow_forecast.py --summary 10    # median error over last N scores
    python3 luxpower_shadow_forecast.py --no-write      # report, change nothing

Daily scheduled runs report any newly scored day plus the next-day live shadow capture.
"""

import argparse
import csv
import datetime
import os
import sys

from luxpower import common as lpc  # noqa: E402
from luxpower import optimizer as opt  # noqa: E402

SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CAPTURE_CSV = os.path.join(SCRIPTS_DIR, "logs", "luxpower_shadow_capture.csv")
SCORE_CSV = os.path.join(SCRIPTS_DIR, "logs", "luxpower_shadow_score.csv")
SOLAR_POWER_ENTITY = "sensor.luxpower_solar_power"

CAPTURE_FIELDS = [
    "captured_at", "operating_day", "data_quality", "forecast_parser_version",
    "code_version", "solar_forecast_kwh", "forecast_hours", "notes",
]

SCORE_FIELDS = [
    "computed_at", "operating_day", "data_quality", "forecast_parser_version",
    "code_version", "solar_forecast_kwh", "solar_actual_kwh", "solar_error_pct",
    "held_sample_seconds", "soc_at_1530", "expected_export_kwh", "realised_cash_gbp",
    "notes",
]


_TABLES = {
    os.path.abspath(CAPTURE_CSV): "luxpower_shadow_capture",
    os.path.abspath(SCORE_CSV): "luxpower_shadow_score",
}


def _table(path):
    from luxpower import db as ldb
    return _TABLES.get(os.path.abspath(path))


def read_csv(path):
    """Rows for a capture/score path, from the store (TASK-55: there is no CSV)."""
    table = _table(path)
    if table is None:
        raise ValueError(f"no store table for {path!r}; the CSV fallback is gone (TASK-55)")
    from luxpower import db as ldb
    return ldb.phase2_rows_safe(table) or []
    if not os.path.exists(path):
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def append_row(path, row, dry_run=False):
    """Store one capture/score row.

    TASK-54: the CSV is no longer written, so `fields` is gone with it and `path` is
    only used to resolve the table. A path that maps to no table is a programming
    error now - it used to fall through to a CSV write that nothing reads.
    """
    if dry_run:
        return
    table = _table(path)
    if table is None:
        raise ValueError(f"no store table for {path!r}; the CSV fallback is gone (TASK-54)")
    from luxpower import db as ldb
    ldb.write(table, row)


# --------------------------------------------------------------------------
# capture
# --------------------------------------------------------------------------
def capture(day=None, env=None, forecast_fn=None, dry_run=False, version=None):
    """Snapshot `day`'s hourly forecast once. Returns the row, or None if already captured."""
    day = day or datetime.datetime.now().astimezone().date()
    if any((r.get("operating_day") or "").strip() == day.isoformat()
           for r in read_csv(CAPTURE_CSV)):
        return None                                   # already captured today
    forecast_fn = forecast_fn or (lambda e, d: opt.get_hourly_solar_forecast(e, day=d))
    hourly = forecast_fn(env or {}, day) or {}
    total = round(sum(hourly.values()), 3)
    notes = []
    if not hourly:
        notes.append("NO_FORECAST_ENTRIES")           # e.g. every config entry stale
    elif total <= 0:
        notes.append("ZERO_FORECAST")
    row = {
        "captured_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "operating_day": day.isoformat(),
        "data_quality": "SHADOW_CAPTURE",
        "forecast_parser_version": opt.FORECAST_PARSER_VERSION,
        "code_version": version or lpc.code_version(),
        "solar_forecast_kwh": total,
        "forecast_hours": len(hourly),
        "notes": ";".join(notes),
    }
    append_row(CAPTURE_CSV, row, dry_run=dry_run)
    return row


# --------------------------------------------------------------------------
# score
# --------------------------------------------------------------------------
def build_score_row(day, forecast_kwh, parser_version, env, history_fn=None,
                    version=None):
    """Compare a captured forecast with the generated energy for that operating day."""
    history_fn = history_fn or lpc.fetch_history
    start, end = lpc.window_bounds(day, lpc.DAY_START_HOUR, lpc.DAY_START_HOUR + 24)
    samples = history_fn(env, SOLAR_POWER_ENTITY, start, end)
    actual, held_s = lpc.integrate_kwh(samples, start, end)

    notes = []
    error_pct = None
    if actual <= 0.05:
        notes.append("NO_GENERATION_DATA")
    elif float(forecast_kwh or 0) <= 0:
        notes.append("NO_CAPTURED_FORECAST")
    else:
        error_pct = round((float(forecast_kwh) - actual) / actual * 100.0, 1)
        if abs(error_pct) > 30:
            notes.append("LARGE_MISS")
    if held_s > 3600:
        notes.append("LONG_SAMPLE_HOLDS")

    return {
        "computed_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "operating_day": day.isoformat(),
        "data_quality": "SHADOW",
        "forecast_parser_version": parser_version,
        "code_version": version or lpc.code_version(),
        "solar_forecast_kwh": round(float(forecast_kwh or 0), 3),
        "solar_actual_kwh": actual,
        "solar_error_pct": "" if error_pct is None else error_pct,
        "held_sample_seconds": held_s,
        # unknown, not zero: there is no working battery to measure them from
        "soc_at_1530": "",
        "expected_export_kwh": "",
        "realised_cash_gbp": "",
        "notes": ";".join(notes),
    }


def pending_captures(now=None):
    """Captured days that are complete and not yet scored."""
    last_complete = lpc.default_operating_day(now)
    scored = {(r.get("operating_day") or "").strip() for r in read_csv(SCORE_CSV)}
    out = []
    for r in read_csv(CAPTURE_CSV):
        day_s = (r.get("operating_day") or "").strip()
        if not day_s or day_s in scored:
            continue
        # A capture that never held a forecast cannot be scored later: there is
        # nothing to compare against, and writing a blank row would look like a
        # measured day that failed.
        if (r.get("notes") or "").strip() in ("NO_FORECAST_ENTRIES", "ZERO_FORECAST"):
            continue
        if float(r.get("solar_forecast_kwh") or 0) <= 0:
            continue
        try:
            if datetime.date.fromisoformat(day_s) <= last_complete:
                out.append(r)
        except ValueError:
            continue
    return out


def score_pending(env, history_fn=None, dry_run=False, now=None, version=None):
    rows = []
    has_ha = bool((env or {}).get("HA_URL") and (env or {}).get("HA_TOKEN"))
    base_history_fn = history_fn or lpc.fetch_history
    for cap in pending_captures(now):
        day = datetime.date.fromisoformat(cap["operating_day"])
        captured_samples = []

        def _fetch(e, ent, s, t):
            res = base_history_fn(e, ent, s, t)
            captured_samples.extend(res)
            return res

        row = build_score_row(day, cap.get("solar_forecast_kwh"),
                              cap.get("forecast_parser_version"), env,
                              history_fn=_fetch, version=version)
        append_row(SCORE_CSV, row, dry_run=dry_run)
        if not dry_run:
            from luxpower import solar_history as sh
            sh.persist_yield_for_day(
                day,
                source="auto" if has_ha else "ha_history",
                samples=captured_samples,
                env=env,
            )
        rows.append(row)
    return rows


def summarise(path=SCORE_CSV, days=10):
    """(count, median error %, mean absolute error %) over the last `days` scored rows."""
    rows = [r for r in read_csv(path) if (r.get("solar_error_pct") or "").strip()][-days:]
    values = [float(r["solar_error_pct"]) for r in rows]
    if not values:
        return 0, None, None
    return len(values), lpc.median(values), round(sum(abs(v) for v in values) / len(values), 1)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", help="capture this day instead of today (YYYY-MM-DD)")
    ap.add_argument("--capture-only", action="store_true")
    ap.add_argument("--score-only", action="store_true")
    ap.add_argument("--summary", type=int, metavar="N", help="median error over the last N scores")
    ap.add_argument("--no-write", action="store_true", help="report, append nothing")
    args = ap.parse_args([] if argv is None else argv)

    if args.summary:
        n, med, mae = summarise(SCORE_CSV, args.summary)
        if n == 0:
            print("shadow: no scored days yet")
            return 0
        print(f"shadow: {n} day(s) scored - median solar forecast error {med:+.1f}%, "
              f"mean absolute error {mae:.1f}%")
        return 0

    env = lpc.load_ha_env()
    if not env.get("HA_URL") or not env.get("HA_TOKEN"):
        print("shadow: HA_URL/HA_TOKEN not configured", file=sys.stderr)
        lpc.log_event("ERROR", "shadow_credentials_missing")
        return 1

    if not args.score_only:
        day = datetime.date.fromisoformat(args.day) if args.day else None
        row = capture(day, env, dry_run=args.no_write)
        lpc.log_event("INFO", "shadow_capture", day=str(day or ""),
                      operating_day=(row or {}).get("operating_day"),
                      solar_forecast_kwh=(row or {}).get("solar_forecast_kwh"),
                      dry_run=args.no_write, captured=bool(row))
        if row and args.no_write:
            print("capture: " + ", ".join(f"{k}={v}" for k, v in row.items()))

    if not args.capture_only:
        for row in score_pending(env, dry_run=args.no_write):
            print(f"SHADOW {row['operating_day']}: forecast {row['solar_forecast_kwh']} kWh "
                  f"vs actual {row['solar_actual_kwh']} kWh "
                  f"({row['solar_error_pct']:+}%)" if row["solar_error_pct"] != ""
                  else f"SHADOW {row['operating_day']}: not scored ({row['notes']})")
    if not (args.summary or args.capture_only or args.score_only or args.day or args.no_write):
        try:
            from luxpower import forecast_live_shadow as live_shadow
            print(live_shadow.run(env=env))
        except Exception as exc:
            # Keep the existing shadow job healthy, but surface experimental
            # failures on its normal stdout delivery route.
            print(f"LIVE SHADOW FAILED: {type(exc).__name__}: {exc}")
            lpc.log_event("ERROR", "live_shadow_failed",
                          error=f"{type(exc).__name__}: {exc}")
    return 0

