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
import os
import sys
import urllib.parse
import urllib.request

sys.path.insert(0, "/opt/data/scripts")
import luxpower_common as lpc  # noqa: E402

HA_ENV_FILE = "/opt/data/.homeassistant.env"
OPT_HISTORY_CSV = "/opt/data/scripts/logs/luxpower_optimizer_history.csv"
TRIAL_CSV = "/opt/data/scripts/logs/luxpower_optimizer_trial.csv"

# Trial parameters. GATE_DAYS is the block of days the Stage 1 exit gate is
# judged over (Gerald: the 18-21 Oct window), applied to the most recent
# complete operating days.
TRIAL_FLOOR_PERCENT = lpc.DEFAULT_SAFETY_FLOOR_PERCENT
PEAK_WINDOW = lpc.PEAK_WINDOW
DAY_START_HOUR = lpc.DAY_START_HOUR
GATE_DAYS = 4
GATE_MAX_SOC_ERR_PTS = 5.0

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
    "ac_charge_action_expected", "forecast_ok", "forecast_parser_version",
    "stage1_gate", "notes",
]

MAX_SAMPLE_GAP_S = lpc.MAX_SAMPLE_GAP_S


def load_ha_env():
    """Re-exported from luxpower_common (single source of truth)."""
    return lpc.load_ha_env(HA_ENV_FILE)


# Home Assistant access, energy integration, lookups and tariffs all live in
# luxpower_common now; these re-exports keep this module's public API stable.
ha_get = lpc.ha_get
fetch_history = lpc.fetch_history
integrate_kwh = lpc.integrate_kwh
value_at = lpc.value_at
min_value_between = lpc.min_value_between
tariff_for = lpc.tariff_for
default_operating_day = lpc.default_operating_day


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


def stage1_gate(rows=None, days=GATE_DAYS, max_err=GATE_MAX_SOC_ERR_PTS):
    """Stage 1 exit gate over the most recent complete operating days.

    A day counts only if its row came from the current forecast parser and its
    SoC@15:30 error is within `max_err` points. Judged over a fixed block of
    `days` (the 18-21 Oct window once those days exist).
    """
    if rows is None:
        rows = []
        if os.path.exists(TRIAL_CSV):
            with open(TRIAL_CSV, newline="") as f:
                rows = list(csv.DictReader(f))
    # Strict parser-version gate: legacy rows predate the fix and must not count
    # towards the exit gate.
    usable = [r for r in rows
              if r.get("soc_err_pts") not in (None, "")
              and (r.get("forecast_parser_version") or "").strip() in ("2", "2.0")]
    usable = usable[-days:]
    ok = 0
    detail = []
    for r in usable:
        try:
            err = abs(float(r["soc_err_pts"]))
        except (KeyError, TypeError, ValueError):
            continue
        passed = err <= max_err
        ok += 1 if passed else 0
        detail.append(f"{r.get('operating_day')}: {'ok' if passed else 'FAIL'} ({err:.1f} pts)")
    return ok, len(usable), detail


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
    """Score one operating day: the planner's published expectation against what HA recorded.
    """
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
        "forecast_parser_version": (p1 or {}).get("forecast_parser_version") or "",
        "notes": "; ".join(notes),
    }
    append_row(row)
    report(row, day, actual_cons)
    return row


def report(row, day, actual_cons):
    """Print the day's human-readable report, then the Stage 1 gate line.
    """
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
    if not row.get("forecast_parser_version"):
        print("NOTE: this day's forecast came from the pre-fix parser (v1); its "
              "forecast numbers are not comparable with later days.")
    ok, considered, detail = stage1_gate()
    print(f"stage1_gate: {ok}/{GATE_DAYS} days within {GATE_MAX_SOC_ERR_PTS:.0f} pts "
          f"(considering {considered}: {'; '.join(detail) if detail else 'no parser-v2 days yet'})")
    if row["notes"]:
        print(f"Notes: {row['notes']}")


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
