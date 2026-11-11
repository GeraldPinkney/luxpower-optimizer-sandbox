#!/usr/bin/env python3
"""Daily forecast-performance review (P-41 follow-up).

Run daily shortly after the 09:00 shadow scoring. For each operating day it:
  1. reads the latest shadow score (the optimizer's parser-v3 forecast),
  2. scores the Open-Meteo alternative: day-of historical forecast GHI
     (kWh/m2) x a productivity factor k (kWh per kWh/m2) fitted as the median
     of previously scored days - leave-one-day-out by construction, since k
     for a day never uses that day's actuals,
  3. appends both to logs/forecast_alt_scores.csv (append-only, header guard),
  4. prints a compact review: per-day errors, rolling mean |err| for v3 and
     the alternative, and the LARGE_MISS streak.

Exit is 0 on success; any failure raises (alert-on-failure cron policy).
No inverter or battery writes.
"""

import csv
import datetime
import json
import os
import statistics
import sys
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import luxpower_common as lpc  # noqa: E402

LOGS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")
ALT_SCORES_CSV = os.path.join(LOGS, "forecast_alt_scores.csv")
LAT = float(os.environ.get("HOME_LAT", "51.4357051"))
LON = float(os.environ.get("HOME_LON", "-0.9527968"))
TZ = "Europe/London"
ALT_FIELDS = ["scored_at", "operating_day", "ghi_kwh_m2", "k_used", "days_in_fit",
              "forecast_kwh", "actual_kwh", "error_pct"]
MISS_THRESHOLD_PCT = 40.0


def om_historical_forecast(day, lat=LAT, lon=LON, fetch=None):
    """{hour: GHI kWh/m2} from Open-Meteo's Historical Forecast API for `day`.

    This returns the forecast as issued at the time (not the reanalysis), so
    the comparison against actuals is honest. Raises on any fetch/parse error.
    """
    def _get(url):
        with urllib.request.urlopen(url, timeout=30) as res:
            return json.loads(res.read())

    fetch = fetch or _get
    url = ("https://historical-forecast-api.open-meteo.com/v1/forecast?"
           + urllib.parse.urlencode({
               "latitude": lat, "longitude": lon,
               "hourly": "shortwave_radiation",
               "start_date": day.isoformat(), "end_date": day.isoformat(),
               "timezone": TZ}))
    hourly = fetch(url).get("hourly", {})
    out = {}
    for t, ghi in zip(hourly.get("time", []), hourly.get("shortwave_radiation", [])):
        if t.startswith(day.isoformat()) and ghi is not None:
            out[int(t[11:13])] = ghi / 1000.0  # W/m2 over 1h -> kWh/m2
    if not out:
        raise RuntimeError(f"no Open-Meteo historical forecast rows for {day}")
    return out


_TABLES = {}


def _table(path):
    import luxpower_db as ldb
    _TABLES.setdefault(os.path.abspath(ALT_SCORES_CSV), "forecast_alt_scores")
    _TABLES.setdefault(os.path.abspath(os.path.join(LOGS, "luxpower_shadow_score.csv")),
                       "luxpower_shadow_score")
    return _TABLES.get(os.path.abspath(path))


def _read(path, fields):
    table = _table(path)
    if table:
        import luxpower_db as ldb
        if ldb.read_mode() == "sqlite":
            rows = ldb.phase2_rows_safe(table)
            if rows is not None:
                return rows
    if not os.path.exists(path):
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


HA_ENV_FILE = "/opt/data/.homeassistant.env"


def actual_kwh(day, history_fn=None):
    """Measured PV energy for `day` via the same path the plane probe uses."""
    import forecast_plane_probe as probe
    history_fn = history_fn or lpc.fetch_history
    env = lpc.load_ha_env(HA_ENV_FILE)
    if not env.get("HA_URL"):
        raise RuntimeError(f"no HA_URL in {HA_ENV_FILE}; refusing to guess")
    start, end = lpc.window_bounds(day, lpc.DAY_START_HOUR, lpc.DAY_START_HOUR + 24)
    samples = history_fn(env, probe.SOLAR_POWER_ENTITY, start, end)
    by_hour = probe.hourly_kwh(samples, start, end)
    return sum(by_hour.values())


def score_alt_day(day, ghi_by_hour, actual, history_k=None):
    """Score one day's Open-Meteo forecast; append and return the row.

    `history_k` is a list of previously measured productivities (kWh per
    kWh/m2) from earlier rows; the fitted k is their median, so a day is never
    scored against a factor that includes its own actual.
    """
    ghi_total = sum(ghi_by_hour.values())
    k = statistics.median(history_k) if history_k else None
    if not k or actual < 0.05:
        return None
    forecast = ghi_total * k
    row = {
        "scored_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "operating_day": day.isoformat(),
        "ghi_kwh_m2": round(ghi_total, 3),
        "k_used": round(k, 2),
        "days_in_fit": len(history_k or []),
        "forecast_kwh": round(forecast, 3),
        "actual_kwh": round(actual, 3),
        "error_pct": round((forecast - actual) / actual * 100.0, 1),
    }
    import luxpower_db as ldb
    if not ldb.flat_write():
        ldb.write("forecast_alt_scores", row)
        return row
    lpc.guard_csv_header(ALT_SCORES_CSV, ALT_FIELDS, label="alternative forecast scores")
    is_new = not os.path.exists(ALT_SCORES_CSV) or os.path.getsize(ALT_SCORES_CSV) == 0
    with open(ALT_SCORES_CSV, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=ALT_FIELDS)
        if is_new:
            w.writeheader()
        w.writerow(row)
    ldb.write("forecast_alt_scores", row)
    return row


def review(shadow_csv=os.path.join(LOGS, "luxpower_shadow_score.csv"),
           alt_csv=ALT_SCORES_CSV, window=7):
    """Compact daily review string over the last `window` scored days."""
    shadow = _read(shadow_csv, None)
    alt = _read(alt_csv, ALT_FIELDS)
    if not shadow:
        return "no shadow scores yet"
    latest_day = shadow[-1]["operating_day"]
    recent_shadow = [r for r in shadow if r["operating_day"] <= latest_day][-window:]
    alt_by_day = {r["operating_day"]: r for r in alt}
    lines = [f"forecast review (to {latest_day})"]
    lines.append("day | v3 err% | openmeteo err%")
    for r in recent_shadow:
        d = r["operating_day"]
        a = alt_by_day.get(d)
        lines.append(f"{d} | {r['solar_error_pct']} | "
                     f"{a['error_pct'] if a else '-'}")
    def mean_abs(rows, key):
        vals = [abs(float(r[key])) for r in rows if r.get(key) not in ("", None)]
        return sum(vals) / len(vals) if vals else None
    v3_mae = mean_abs(recent_shadow, "solar_error_pct")
    om_mae = mean_abs([alt_by_day[r["operating_day"]] for r in recent_shadow
                       if r["operating_day"] in alt_by_day], "error_pct")
    lines.append(f"mean |err| {window}d: v3 {v3_mae:.1f}%"
                 + (f" vs openmeteo {om_mae:.1f}%" if om_mae is not None else ""))
    streak = 0
    for r in reversed(recent_shadow):
        if r.get("notes") and "LARGE_MISS" in r["notes"]:
            streak += 1
        else:
            break
    lines.append(f"v3 LARGE_MISS streak: {streak}")
    return "\n".join(lines)


def main(argv):
    day = datetime.date.today() - datetime.timedelta(days=1)
    shadow_csv = os.path.join(LOGS, "luxpower_shadow_score.csv")
    shadow = _read(shadow_csv, None)
    done_days = {r["operating_day"] for r in _read(ALT_SCORES_CSV, ALT_FIELDS)}
    if day.isoformat() in done_days:
        pass  # idempotent: never re-append a scored day
    else:
        ghi = om_historical_forecast(day)
        actual = actual_kwh(day)
        history_k = []
        for r in _read(ALT_SCORES_CSV, ALT_FIELDS):
            if r["actual_kwh"] and float(r["actual_kwh"]) > 0.05:
                history_k.append(float(r["actual_kwh"]) / float(r["ghi_kwh_m2"]))
        score_alt_day(day, ghi, actual, history_k=history_k)
    print(review(shadow_csv=shadow_csv))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))