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

# Relative, not the live path: a hardcoded /opt/data/scripts made a worktree test
# import the live tree's luxpower_common, so a library change could not be tested
# from a feature branch.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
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
    # P-39: quarantine evidence. A day can only count towards the gate if these
    # say the SoC series was actually alive; a frozen reading is not a measurement.
    "data_quality", "soc_liveness",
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


def _rows_from_store(csv_path):
    """Rows for the trial file, from SQLite when that is the active read store."""
    if lpc.db_read_mode() == "sqlite":
        return lpc.db_trial_rows()
    if not os.path.exists(csv_path):
        return None
    with open(csv_path, newline="") as f:
        return list(csv.DictReader(f))


def _history_rows():
    if lpc.db_read_mode() == "sqlite":
        return lpc.db_history_rows()
    if not os.path.exists(OPT_HISTORY_CSV):
        return None
    with open(OPT_HISTORY_CSV, newline="") as f:
        return list(csv.DictReader(f))


def read_expectations(day):
    """Latest optimizer rows for the day: (pass1_row, pass2_row)."""
    rows = _history_rows()
    if rows is None:
        return None, None
    p1 = p2 = None
    if True:
        for row in rows:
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
        rows = _rows_from_store(TRIAL_CSV) or []
    # Strict parser-version gate: legacy rows predate the fix and must not count
    # towards the exit gate.
    # P-39: a faulted day is quarantined. A frozen SoC still yields a number, and
    # that number could land inside the tolerance by luck; counting it would
    # manufacture forecast skill out of a dead sensor. Rows written before this
    # column existed default to MEASURED, which is correct for them: those days
    # ran with a live battery.
    quarantined = [r for r in rows
                   if (r.get("data_quality") or "MEASURED").strip().upper() == "FAULTED"]
    usable = [r for r in rows
              if r.get("soc_err_pts") not in (None, "")
              and lpc.is_current_forecast_parser(r.get("forecast_parser_version"))
              and (r.get("data_quality") or "MEASURED").strip().upper() != "FAULTED"]
    usable = usable[-days:]
    ok = 0
    detail = []
    if not usable:
        detail.append(
            f"no qualifying days: {len(rows)} stored day(s) but none carry a SoC error "
            f"from forecast parser v{lpc.FORECAST_PARSER_VERSION} "
            f"(the gate needs rows stamped by the parser fix)")
        if quarantined:
            detail.append(f"{len(quarantined)} day(s) quarantined as FAULTED "
                          f"(frozen or missing SoC) and cannot count")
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
    rows = _rows_from_store(TRIAL_CSV)
    if rows is None:
        return False
    return any(r.get("operating_day") == day.isoformat() for r in rows)


class SchemaDriftError(RuntimeError):
    """The trial CSV was created under a different column set than FIELDS."""


def append_row(row):
    """Append one operating day, refusing to write if the file's schema has drifted.

    DictWriter appends using the *current* FIELDS order, and csv cannot tell that
    the header it wrote earlier had fewer columns. So adding a field after the
    file exists silently shifts every value after it into the wrong column and
    drops the tail - which happened once, when `forecast_parser_version` and
    `stage1_gate` were added and the next row was written with 24 values under a
    22-column header. Values afterwards read under the wrong names.

    Data collected for a trial cannot be repaired by guessing, so this now fails
    loudly and leaves the file untouched. To change the schema deliberately:
    migrate the existing rows first - see tools/repair_trial_csv_schema.py,
    which did exactly this for the 22 -> 24 column change.
    """
    if not lpc.db_flat_write():
        # P-64 stage 4: SQLite is the only store. A failed write raises so the day
        # is never silently dropped.
        lpc.db_mirror_trial(row)
        return
    os.makedirs(os.path.dirname(TRIAL_CSV), exist_ok=True)
    new = not os.path.exists(TRIAL_CSV) or os.path.getsize(TRIAL_CSV) == 0
    if not new:
        with open(TRIAL_CSV, newline="") as f:
            existing = next(csv.reader(f), [])
        if existing != FIELDS:
            raise SchemaDriftError(
                f"{TRIAL_CSV} header has {len(existing)} columns but FIELDS has {len(FIELDS)}. "
                f"Missing: {[c for c in FIELDS if c not in existing]}; "
                f"unexpected: {[c for c in existing if c not in FIELDS]}. "
                "Refusing to append a misaligned row - migrate the file first."
            )
    with open(TRIAL_CSV, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(row)
    # P-64 stage 1 dual-write (fail-soft, opt-in).
    lpc.db_mirror_trial(row)


def read_logged_row(day):
    """Return the stored row for an operating day, or None.

    A day can legitimately have more than one row: `--force` re-measures a day
    and appends. The newest measurement is the authoritative one, so take the
    last match - and say so on stderr, because a silently ambiguous row is how
    a trial report ends up quoting stale numbers.
    """
    rows = _rows_from_store(TRIAL_CSV)
    if rows is None:
        return None
    matches = [r for r in rows if r.get("operating_day") == day.isoformat()]
    if len(matches) > 1:
        print(f"WARNING: {len(matches)} rows for operating day {day}; using the newest "
              f"(logged_at {matches[-1].get('logged_at')!r})", file=sys.stderr)
    return matches[-1] if matches else None


def report_logged_day(day):
    """Re-report an operating day that is already in the CSV. True if it was there.

    The daily cron message is the operator's only view of the trial, and the row
    is written once but read many times - so a manual or earlier run having
    logged the day must not turn the scheduled report into a bare
    "nothing to do". The numbers are the stored ones; nothing is refetched.
    """
    row = read_logged_row(day)
    if not row:
        return False
    report(row, day, None)
    return True


def evaluate(env, day, force=False):
    """Score one operating day: the planner's published expectation against what HA recorded.
    """
    if already_logged(day) and not force:
        if report_logged_day(day):
            return None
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

    # P-39: is the SoC series an observation or a stuck number?
    liveness_status, liveness_detail = soc_liveness(soc_hist, solar_start, day_end)
    quality = data_quality_for(liveness_status)

    expected_solar = fnum(p1, "solar_forecast_today_kwh")
    expected_soc_1530 = fnum(p1, "virtual_soc")
    # A missing Pass 2 row means "no export was planned", not "zero export was
    # planned": defaulting to 0.0 scored every kWh actually exported as error
    # against a baseline that never existed, and made an aborted pass look like
    # a successful forecast.
    expected_export = fnum(p2, "exportable_surplus_kwh")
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
    if min_soc_evening is None:
        notes.append("NO_EVENING_SOC")
    if quality != "MEASURED":
        notes.append(f"SOC_{liveness_status}")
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
        "export_err_pct": (round((actual_export - expected_export) / expected_export * 100.0, 1)
                           if expected_export else None),
        "expected_savings_gbp": round(expected_savings, 2) if expected_savings is not None else None,
        "actual_cash_gbp": actual_cash,
        "cash_err_gbp": round(actual_cash - expected_savings, 2) if expected_savings is not None else None,
        "peak_import_kwh": actual_import_peak,
        "min_soc_evening": min_soc_evening,
        # Empty means UNKNOWN (no evening SoC samples), which is not the same
        # as "no breach": a frozen or absent SoC series used to print
        # "-> ok" and silently pass the safety check.
        "floor_breach": ("" if min_soc_evening is None
                         else bool(min_soc_evening < TRIAL_FLOOR_PERCENT)),
        "ac_charge_action_expected": charge_action,
        "forecast_ok": forecast_ok,
        "forecast_parser_version": (p1 or {}).get("forecast_parser_version") or "",
        "data_quality": quality,
        "soc_liveness": f"{liveness_status}: {liveness_detail}",
        "notes": "; ".join(notes),
    }
    append_row(row)
    report(row, day, actual_cons)
    return row


def as_bool(v):
    """Coerce a CSV-read value to a real bool.

    Rows come back from csv as strings, so `if row["floor_breach"]` is True for
    the string "False" - which printed a false floor BREACH the first time a
    stored row was re-reported. Anything that reads a boolean out of a row must
    go through this.
    """
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("true", "1", "yes")


SOC_FROZEN_HOURS = 6.0


def soc_liveness(samples, start, end):
    """Describe whether the SoC series moved during the window.

    The HA recorder only stores a row when a value *changes*, so a battery whose
    BMS link is dead produces a single sample that then sits there for days. A
    frozen series used to sail through the harness: the reading exists, so it was
    scored as an observation, and a frozen 71% that happened to land within five
    points of the prediction would have passed the Stage 1 gate - the one metric
    the whole trial exists to measure.

    Returns (status, detail) where status is:
      MEASURED - the value changed at least once, so it is a real observation
      FROZEN   - one distinct value held for >= SOC_FROZEN_HOURS: a dead sensor
      MISSING  - no samples in the window at all
    """
    if not samples:
        return "MISSING", "no SoC samples in the window"
    values = [v for _, v in samples]
    distinct = len(set(values))
    span_h = (samples[-1][0] - samples[0][0]).total_seconds() / 3600.0
    if distinct <= 1 and span_h >= SOC_FROZEN_HOURS:
        return "FROZEN", (f"single value {values[0]}% held for {span_h:.1f}h "
                          f"({len(samples)} sample(s))")
    return "MEASURED", (f"{distinct} distinct value(s) over {span_h:.1f}h "
                        f"({len(samples)} sample(s))")


def data_quality_for(liveness_status):
    """Trial-row quality: only MEASURED SoC can count towards the gate."""
    return "MEASURED" if liveness_status == "MEASURED" else "FAULTED"


def report(row, day, actual_cons=None):
    """Print the day's human-readable report and the Stage 1 gate line.

    `actual_cons` is None when re-reporting a stored row, which cannot carry a
    consumption figure it never stored.
    """
    cons = f"{actual_cons} kWh" if actual_cons is not None else "not stored in this row"
    print(f"=== LuxPower Optimizer Trial - operating day {day} (READ-ONLY) ===")
    print(f"Solar forecast {row['expected_solar_kwh']} kWh vs actual {row['actual_solar_kwh']} kWh "
          f"({row['solar_err_pct']}% err); consumption {cons}")
    print(f"SoC @15:30 predicted {row['expected_soc_1530']}% vs actual {row['actual_soc_1530']}% "
          f"(err {row['soc_err_pts']} pts, within 5pts: {'yes' if as_bool(row['forecast_ok']) else 'no'})")
    if str(row.get("expected_export_kwh") or "").strip() == "":
        print(f"Peak-window export: NO PLANNED TARGET (no Pass 2 row for this day) - actual "
              f"{row['actual_export_kwh_peak']} kWh in-window, "
              f"{row['actual_export_total_kwh']} kWh day total, "
              f"{row['export_outside_peak_kwh']} kWh leaked outside the peak window")
    else:
        print(f"Peak-window export predicted {row['expected_export_kwh']} kWh vs actual "
              f"{row['actual_export_kwh_peak']} kWh ({row['export_err_pct']}% err); "
              f"day total {row['actual_export_total_kwh']} kWh, "
              f"{row['export_outside_peak_kwh']} kWh leaked outside the peak window")
    print(f"Expected saving GBP{row['expected_savings_gbp']} vs realised strategy cash GBP{row['actual_cash_gbp']} "
          f"(delta GBP{row['cash_err_gbp']}); peak-window import {row['peak_import_kwh']} kWh")
    if str(row.get("min_soc_evening") or "").strip() == "":
        print(f"Evening SoC floor: UNKNOWN - no SoC samples in the evening window "
              f"(floor {TRIAL_FLOOR_PERCENT}%); this is a data gap, not a pass")
    else:
        print(f"Evening SoC floor: min {row['min_soc_evening']}% vs floor {TRIAL_FLOOR_PERCENT}% "
              f"-> {'BREACH' if as_bool(row['floor_breach']) else 'ok'}")
    quality = (row.get("data_quality") or "MEASURED").strip().upper()
    if quality == "FAULTED":
        print(f"Day quality: FAULTED - {row.get('soc_liveness') or 'no SoC liveness evidence'}")
        print("             this day is quarantined and cannot count towards the Stage 1 gate")
    else:
        print(f"Day quality: MEASURED ({row.get('soc_liveness') or 'liveness not recorded'})")
    if not row.get("forecast_parser_version"):
        print("NOTE: this day's forecast came from the pre-fix parser (v1); its "
              "forecast numbers are not comparable with later days.")
    ok, considered, detail = stage1_gate()
    verdict = (f"UNREADABLE - {ok}/{GATE_DAYS} but no day can count yet" if considered == 0
               else f"{ok}/{GATE_DAYS} days within {GATE_MAX_SOC_ERR_PTS:.0f} pts")
    print(f"stage1_gate: {verdict} (considering {considered}: "
          f"{'; '.join(detail) if detail else 'no parser-v2 days yet'})")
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
