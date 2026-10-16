#!/usr/bin/env python3
"""LuxPower Optimizer Trial Harness - Stage 0 (READ-ONLY).

Logs the optimizer's published expectation for an operating day against what the
inverter and household actually did, using only Home Assistant history.

It NEVER writes to the inverter or to the optimizer's state. The only writes are:
  - logs/luxpower_optimizer_trial.csv   (one row per operating day)
  - stdout                              (daily report)

Operating day D runs 02:00 D -> 02:00 D+1 (morning charge pass -> evening peak).

Expected values are taken from the optimizer's own execution history CSV.
Actual values are independently reconstructed from HA history; nothing is taken
on trust from the optimizer's own drift/calibration fields.

Exit codes: 0 = day logged (or already logged), 1 = failure (used by cron alerting).
"""

import csv
import datetime
import json
import os
import sys
import urllib.parse
import urllib.request

HA_ENV_FILE = "/opt/data/.homeassistant.env"
OPT_HISTORY_CSV = "/opt/data/scripts/logs/luxpower_optimizer_history.csv"
TRIAL_CSV = "/opt/data/scripts/logs/luxpower_optimizer_trial.csv"

TRIAL_FLOOR_PERCENT = 20.0          # agreed safety floor for the 17-23 Oct trial
PEAK_WINDOW = (16, 19)              # evening export/peak window (hours, local)
DAY_START_HOUR = 2                  # operating day starts with the 02:00 charge pass

# Octopus Flux tariffs (p/kWh) - mirrors the optimizer's date-aware schedule.
FLUX_SCHEDULE = {
    "PRE_OCT_19_2026": {"import_offpeak_p": 14.608, "export_peak_p": 29.005},
    "POST_OCT_19_2026": {"import_offpeak_p": 16.088, "export_peak_p": 30.164},
}
TARIFF_CHANGE_DATE = datetime.date(2026, 10, 19)

ENTITY_SOC = "sensor.luxpower_battery_soc"
ENTITY_SOLAR = "sensor.luxpower_solar_power"
ENTITY_CONSUMPTION = "sensor.luxpower_home_consumption"
ENTITY_EXPORT = "sensor.luxpower_grid_export"
ENTITY_IMPORT = "sensor.luxpower_grid_import"

FIELDS = [
    "operating_day", "logged_at", "expected_solar_kwh", "actual_solar_kwh", "solar_err_pct",
    "expected_soc_1530", "actual_soc_1530", "soc_err_pts",
    "expected_export_kwh", "actual_export_kwh_peak", "export_err_pct",
    "actual_export_total_kwh", "export_outside_peak_kwh",
    "expected_savings_gbp", "actual_cash_gbp", "cash_err_gbp",
    "peak_import_kwh", "min_soc_evening", "floor_breach",
    "ac_charge_action_expected", "forecast_ok", "notes",
]

MAX_SAMPLE_GAP_S = 900              # gaps longer than 15 min are counted as data holes


def load_ha_env():
    env = {"HA_URL": "", "HA_TOKEN": ""}
    if os.path.exists(HA_ENV_FILE):
        with open(HA_ENV_FILE) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip()
    return env


def ha_get(env, path, timeout=25):
    req = urllib.request.Request(
        f"{env['HA_URL'].rstrip('/')}{path}",
        headers={"Authorization": "Bearer " + env["HA_TOKEN"]},
    )
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return json.loads(res.read().decode())


def fetch_history(env, entity, start, end):
    """Returns [(datetime_utc, float_value)] for entity between start and end."""
    q = urllib.parse.urlencode({
        "filter_entity_id": entity,
        "end_time": end.astimezone(datetime.timezone.utc).isoformat(),
        "minimal_response": "",
    })
    start_iso = start.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    data = ha_get(env, f"/api/history/period/{start_iso}?{q}")
    out = []
    if not data or not isinstance(data, list):
        return out
    for series in data:
        for entry in series:
            raw = entry.get("state")
            ts_raw = entry.get("last_updated") or entry.get("last_changed")
            if raw in (None, "", "unknown", "unavailable") or not ts_raw:
                continue
            try:
                ts = datetime.datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                out.append((ts.astimezone(datetime.timezone.utc), float(raw)))
            except (ValueError, TypeError):
                continue
    out.sort(key=lambda x: x[0])
    return out


def integrate_kwh(samples, start, end):
    """Zero-order-hold integrate a W sensor over [start, end) -> (kWh, held_seconds).

    The HA recorder only stores a row when a state *changes*, so a long gap means
    the value held constant, not that data is missing. We therefore hold the last
    known value forward and report the total held duration for audit.
    """
    total_wh = 0.0
    held_s = 0.0
    if not samples:
        return 0.0, (end - start).total_seconds()
    prev = None
    for ts, val in samples:
        if prev is not None:
            dt = (ts - prev[0]).total_seconds()
            if dt > MAX_SAMPLE_GAP_S:
                held_s += dt
            total_wh += prev[1] * dt / 3600.0
        prev = (ts, val)
    if prev is not None:
        tail = (end - prev[0]).total_seconds()
        if tail > 0:
            if tail > MAX_SAMPLE_GAP_S:
                held_s += tail
            total_wh += prev[1] * tail / 3600.0
    return round(total_wh / 1000.0, 3), round(held_s, 1)


def value_at(samples, when):
    """Last value at or before `when` (None if nothing precedes it)."""
    hit = None
    for ts, val in samples:
        if ts <= when:
            hit = val
        else:
            break
    return hit


def min_value_between(samples, start, end):
    vals = [v for ts, v in samples if start <= ts <= end]
    return min(vals) if vals else None


def tariff_for(day):
    key = "POST_OCT_19_2026" if day >= TARIFF_CHANGE_DATE else "PRE_OCT_19_2026"
    return FLUX_SCHEDULE[key]


def read_expectations(day):
    """Latest optimizer rows for the day: (pass1_row, pass2_row)."""
    if not os.path.exists(OPT_HISTORY_CSV):
        return None, None
    p1 = p2 = None
    with open(OPT_HISTORY_CSV, newline="") as f:
        for row in csv.DictReader(f):
            try:
                ts = datetime.datetime.fromisoformat(row["timestamp"])
            except (ValueError, TypeError, KeyError):
                continue
            if ts.astimezone(datetime.timezone.utc).astimezone().date() != day:
                continue
            if row.get("execution_pass") == "PASS_1_MORNING":
                p1 = row
            elif row.get("execution_pass") == "PASS_2_EVENING":
                p2 = row
    return p1, p2


def fnum(row, key, default=None):
    if not row:
        return default
    try:
        return float(row[key])
    except (KeyError, ValueError, TypeError):
        return default


def already_logged(day):
    if not os.path.exists(TRIAL_CSV):
        return False
    with open(TRIAL_CSV, newline="") as f:
        return any(r.get("operating_day") == day.isoformat() for r in csv.DictReader(f))


def append_row(row):
    os.makedirs(os.path.dirname(TRIAL_CSV), exist_ok=True)
    new = not os.path.exists(TRIAL_CSV)
    with open(TRIAL_CSV, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(row)


def evaluate(env, day, force=False):
    if already_logged(day) and not force:
        print(f"{day} already logged - nothing to do.")
        return None

    local = datetime.datetime.now().astimezone().tzinfo
    day_start = datetime.datetime.combine(day, datetime.time(DAY_START_HOUR), tzinfo=local)
    day_end = day_start + datetime.timedelta(days=1)
    solar_start = datetime.datetime.combine(day, datetime.time(0, 0), tzinfo=local)
    solar_end = solar_start + datetime.timedelta(days=1)
    p15_30 = datetime.datetime.combine(day, datetime.time(15, 30), tzinfo=local)
    peak_start_time = datetime.time(PEAK_WINDOW[0], 0)
    peak_end_time = datetime.time(PEAK_WINDOW[1], 0)
    peak_start = datetime.datetime.combine(day, peak_start_time, tzinfo=local)
    peak_end = datetime.datetime.combine(day, peak_end_time, tzinfo=local)

    p1, p2 = read_expectations(day)
    tariffs = tariff_for(day)

    soc_hist = fetch_history(env, ENTITY_SOC, solar_start, day_end)
    solar_hist = fetch_history(env, ENTITY_SOLAR, solar_start, solar_end)
    cons_hist = fetch_history(env, ENTITY_CONSUMPTION, solar_start, solar_end)
    exp_hist = fetch_history(env, ENTITY_EXPORT, peak_start, peak_end)
    exp_day_hist = fetch_history(env, ENTITY_EXPORT, solar_start, solar_end)
    imp_hist = fetch_history(env, ENTITY_IMPORT, peak_start, peak_end)

    actual_solar, held_solar = integrate_kwh(solar_hist, solar_start, solar_end)
    actual_cons, held_cons = integrate_kwh(cons_hist, solar_start, solar_end)
    actual_export, held_export_peak = integrate_kwh(exp_hist, peak_start, peak_end)
    actual_export_day, held_export_day = integrate_kwh(exp_day_hist, solar_start, solar_end)
    actual_import_peak, held_import_peak = integrate_kwh(imp_hist, peak_start, peak_end)

    actual_soc_1530 = value_at(soc_hist, p15_30)
    min_soc_evening = min_value_between(soc_hist, peak_start, day_end)

    expected_solar = fnum(p1, "solar_forecast_today_kwh")
    expected_soc_1530 = fnum(p1, "virtual_soc")
    expected_export = fnum(p2, "exportable_surplus_kwh", 0.0)
    expected_savings = None
    for r in (p1, p2):
        v = fnum(r, "estimated_savings_gbp")
        if v is not None:
            expected_savings = (expected_savings or 0.0) + v

    # Realised cash flow of the strategy itself: peak export revenue minus
    # off-peak energy bought in by the morning charge pass.
    charge_action = (p1 or {}).get("ac_charge_action", "")
    offpeak_start = datetime.datetime.combine(day, datetime.time(DAY_START_HOUR), tzinfo=local)
    offpeak_end = datetime.datetime.combine(day, datetime.time(5, 0), tzinfo=local)
    imp_off_hist = fetch_history(env, ENTITY_IMPORT, offpeak_start, offpeak_end)
    offpeak_import, off_gap = integrate_kwh(imp_off_hist, offpeak_start, offpeak_end)

    actual_cash = round(
        (actual_export * tariffs["export_peak_p"] - offpeak_import * tariffs["import_offpeak_p"]) / 100.0, 2
    )

    notes = []
    if held_import_peak:
        notes.append(f"peak import held {int(held_import_peak)}s")
    if p1 is None:
        notes.append("NO_PASS1_ROW")
    if p2 is None:
        notes.append("NO_PASS2_ROW")
    if actual_soc_1530 is None:
        notes.append("NO_SOC_AT_1530")
    if held_solar:
        notes.append(f"solar held {int(held_solar)}s")
    if held_export_peak:
        notes.append(f"export held {int(held_export_peak)}s")

    forecast_ok = None
    soc_err = None
    if expected_soc_1530 is not None and actual_soc_1530 is not None:
        soc_err = round(actual_soc_1530 - expected_soc_1530, 1)
        forecast_ok = abs(soc_err) <= 5.0

    row = {
        "operating_day": day.isoformat(),
        "logged_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "expected_solar_kwh": expected_solar,
        "actual_solar_kwh": actual_solar,
        "solar_err_pct": round((actual_solar - expected_solar) / expected_solar * 100.0, 1) if expected_solar else None,
        "expected_soc_1530": expected_soc_1530,
        "actual_soc_1530": actual_soc_1530,
        "soc_err_pts": soc_err,
        "expected_export_kwh": expected_export,
        "actual_export_kwh_peak": actual_export,
        "actual_export_total_kwh": actual_export_day,
        "export_outside_peak_kwh": round(actual_export_day - actual_export, 3),
        "export_err_pct": round((actual_export - expected_export) / expected_export * 100.0, 1) if expected_export else None,
        "expected_savings_gbp": round(expected_savings, 2) if expected_savings is not None else None,
        "actual_cash_gbp": actual_cash,
        "cash_err_gbp": round(actual_cash - expected_savings, 2) if expected_savings is not None else None,
        "peak_import_kwh": actual_import_peak,
        "min_soc_evening": min_soc_evening,
        "floor_breach": (min_soc_evening is not None and min_soc_evening < TRIAL_FLOOR_PERCENT),
        "ac_charge_action_expected": charge_action,
        "forecast_ok": forecast_ok,
        "notes": "; ".join(notes),
    }
    append_row(row)
    report(row, day, actual_cons)
    return row


def report(row, day, actual_cons):
    print(f"=== LuxPower Optimizer Trial - operating day {day} (READ-ONLY) ===")
    print(f"Solar forecast {row['expected_solar_kwh']} kWh vs actual {row['actual_solar_kwh']} kWh "
          f"({row['solar_err_pct']}% err); consumption {actual_cons} kWh")
    print(f"SoC @15:30 predicted {row['expected_soc_1530']}% vs actual {row['actual_soc_1530']}% "
          f"(err {row['soc_err_pts']} pts, within 5pts: {row['forecast_ok']})")
    print(f"Peak-window export predicted {row['expected_export_kwh']} kWh vs actual "
          f"{row['actual_export_kwh_peak']} kWh ({row['export_err_pct']}% err); "
          f"day total {row['actual_export_total_kwh']} kWh, "
          f"{row['export_outside_peak_kwh']} kWh leaked outside the peak window")
    print(f"Expected saving GBP{row['expected_savings_gbp']} vs realised strategy cash GBP{row['actual_cash_gbp']} "
          f"(delta GBP{row['cash_err_gbp']}); peak-window import {row['peak_import_kwh']} kWh")
    print(f"Evening SoC floor: min {row['min_soc_evening']}% vs floor {TRIAL_FLOOR_PERCENT}% "
          f"-> {'BREACH' if row['floor_breach'] else 'ok'}")
    if row["notes"]:
        print(f"Notes: {row['notes']}")


def default_operating_day(now=None):
    """Most recently *completed* operating day.

    Operating day D runs 02:00 D -> 02:00 D+1, so before 02:00 the current day's
    window is still open and the last completed day is two days back.
    """
    now = now or datetime.datetime.now().astimezone()
    if now.hour < DAY_START_HOUR:
        return (now - datetime.timedelta(days=2)).date()
    return (now - datetime.timedelta(days=1)).date()


def main():
    args = [a for a in sys.argv[1:]]
    force = "--force" in args
    days = [a for a in args if not a.startswith("--")]
    if days:
        day = datetime.date.fromisoformat(days[0])
    else:
        day = default_operating_day()
    env = load_ha_env()
    if not env.get("HA_URL") or not env.get("HA_TOKEN"):
        print("FAIL: Home Assistant credentials unavailable", file=sys.stderr)
        return 1
    try:
        evaluate(env, day, force=force)
        return 0
    except Exception as e:
        print(f"FAIL: trial harness error for {day}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
