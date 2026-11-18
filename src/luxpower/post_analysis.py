#!/usr/bin/env python3
"""Post-pass analysis and performance reporting (TASK-5).

Computes expected vs. actual deltas and realization ratio for an operating day,
appends a row to the post-analysis CSV, and publishes
sensor.luxpower_optimizer_performance to Home Assistant.

Silent on success (exit 0); prints one diagnostic line and exits 1 on failure.
"""

import csv
import datetime
import os
import sys

from luxpower import common as lpc
from luxpower import db as ldb
from luxpower import optimizer as opt
from luxpower import trial_log as tl

DEFAULT_CSV_PATH = os.path.join(lpc.data_dir(), "luxpower_post_analysis.csv")
PERFORMANCE_ENTITY_ID = "sensor.luxpower_optimizer_performance"

DEFAULT_FIELDS = (
    "day",
    "expected_solar_kwh",
    "actual_solar_kwh",
    "delta_solar_kwh",
    "expected_load_kwh",
    "actual_load_kwh",
    "delta_load_kwh",
    "expected_soc_pct",
    "actual_soc_pct",
    "delta_soc_pct",
    "expected_gbp",
    "realized_gbp",
    "realization_ratio",
)


def _to_float(val):
    if val in (None, ""):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def compute_metrics(
    expected_solar_kwh,
    actual_solar_kwh,
    expected_load_kwh,
    actual_load_kwh,
    expected_soc_pct,
    actual_soc_pct,
    expected_gbp,
    realized_gbp,
):
    """Compute delta metrics (actual - expected) and realization_ratio (None if expected_gbp <= 0)."""
    exp_solar = _to_float(expected_solar_kwh)
    act_solar = _to_float(actual_solar_kwh)
    exp_load = _to_float(expected_load_kwh)
    act_load = _to_float(actual_load_kwh)
    exp_soc = _to_float(expected_soc_pct)
    act_soc = _to_float(actual_soc_pct)
    exp_gbp = _to_float(expected_gbp)
    real_gbp = _to_float(realized_gbp)

    delta_solar = (
        round(act_solar - exp_solar, 3)
        if (exp_solar is not None and act_solar is not None)
        else None
    )
    delta_load = (
        round(act_load - exp_load, 3)
        if (exp_load is not None and act_load is not None)
        else None
    )
    delta_soc = (
        round(act_soc - exp_soc, 1)
        if (exp_soc is not None and act_soc is not None)
        else None
    )
    if exp_gbp is None or exp_gbp <= 0 or real_gbp is None:
        realization_ratio = None
    else:
        realization_ratio = round(real_gbp / exp_gbp, 4)

    return {
        "delta_solar_kwh": delta_solar,
        "delta_load_kwh": delta_load,
        "delta_soc_pct": delta_soc,
        "realization_ratio": realization_ratio,
    }


def append_csv_row(row, csv_path=None):
    """Append `row` to `csv_path`, writing the header first if the file does not exist."""
    target = csv_path or os.path.join(lpc.data_dir(), "luxpower_post_analysis.csv")
    directory = os.path.dirname(os.path.abspath(target))
    if directory:
        os.makedirs(directory, exist_ok=True)
    need_header = not os.path.exists(target) or os.path.getsize(target) == 0
    if not need_header:
        with open(target, newline="", encoding="utf-8") as fh:
            reader = csv.reader(fh)
            fieldnames = next(reader, None) or list(row.keys())
    else:
        fieldnames = list(row.keys()) or list(DEFAULT_FIELDS)
    with open(target, "a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        if need_header:
            writer.writeheader()
        writer.writerow(row)
    return target


def publish_performance_sensor(env, row):
    """Publish sensor.luxpower_optimizer_performance to Home Assistant."""
    return lpc.update_ha_sensor(
        env,
        PERFORMANCE_ENTITY_ID,
        row.get("realization_ratio"),
        row,
    )


def _resolve_day(day):
    if day is None:
        return lpc.default_operating_day()
    if isinstance(day, datetime.date):
        return day
    return datetime.date.fromisoformat(str(day).strip())


def evaluate_day(env, day, db_path=None):
    """Build the post-analysis row for operating `day` from store expectations and HA history."""
    day = _resolve_day(day)
    local_tz = lpc.LONDON_TZ
    day_start = datetime.datetime.combine(day, datetime.time(lpc.DAY_START_HOUR), tzinfo=local_tz)
    day_end = day_start + datetime.timedelta(days=1)
    solar_start = datetime.datetime.combine(day, datetime.time(0, 0), tzinfo=local_tz)
    solar_end = solar_start + datetime.timedelta(days=1)
    p15_30 = datetime.datetime.combine(day, datetime.time(15, 30), tzinfo=local_tz)
    peak_start = datetime.datetime.combine(day, datetime.time(lpc.PEAK_WINDOW[0], 0), tzinfo=local_tz)
    peak_end = datetime.datetime.combine(day, datetime.time(lpc.PEAK_WINDOW[1], 0), tzinfo=local_tz)
    offpeak_start = datetime.datetime.combine(day, datetime.time(lpc.DAY_START_HOUR, 0), tzinfo=local_tz)
    offpeak_end = datetime.datetime.combine(day, datetime.time(5, 0), tzinfo=local_tz)

    history = ldb.history_rows(db_path) if db_path else lpc.db_history_rows()
    by_pass = {"PASS_1_MORNING": [], "PASS_2_EVENING": []}
    for r in history or []:
        ts_utc = tl._parse_row_timestamp_utc(r)
        if ts_utc is None or lpc.operating_day_for(ts_utc) != day:
            continue
        ep = r.get("execution_pass")
        if ep in by_pass:
            by_pass[ep].append((ts_utc, r))
    p1 = tl._select_pass_row(by_pass["PASS_1_MORNING"], day, "PASS_1_MORNING")
    p2 = tl._select_pass_row(by_pass["PASS_2_EVENING"], day, "PASS_2_EVENING")

    expected_solar = tl.fnum(p1, "solar_forecast_today_kwh", 0.0)
    expected_soc = tl.fnum(p1, "expected_soc_1530", 0.0)
    expected_gbp = 0.0
    for r in (p1, p2):
        v = tl.fnum(r, "estimated_savings_gbp")
        if v is not None:
            expected_gbp += v
    expected_gbp = round(expected_gbp, 2)

    load_profile = opt.get_historical_load_profile(env, now=day_start)
    expected_load = round(sum(load_profile.values()), 3)

    solar_hist = lpc.fetch_history(env, tl.ENTITY_SOLAR, solar_start, solar_end)
    cons_hist = lpc.fetch_history(env, tl.ENTITY_CONSUMPTION, solar_start, solar_end)
    soc_hist = lpc.fetch_history(env, tl.ENTITY_SOC, solar_start, day_end)
    exp_hist = lpc.fetch_history(env, tl.ENTITY_EXPORT, peak_start, peak_end)
    imp_off_hist = lpc.fetch_history(env, tl.ENTITY_IMPORT, offpeak_start, offpeak_end)

    actual_solar, _ = lpc.integrate_kwh(solar_hist, solar_start, solar_end)
    actual_load, _ = lpc.integrate_kwh(cons_hist, solar_start, solar_end)
    actual_soc = lpc.value_at(soc_hist, p15_30)
    if actual_soc is None:
        actual_soc = expected_soc
    actual_export, _ = lpc.integrate_kwh(exp_hist, peak_start, peak_end)
    offpeak_import, _ = lpc.integrate_kwh(imp_off_hist, offpeak_start, offpeak_end)

    tariffs = lpc.tariff_for(day)
    realized_gbp = round(
        (actual_export * tariffs["export_peak_p"] - offpeak_import * tariffs["import_offpeak_p"]) / 100.0,
        2,
    )

    metrics = compute_metrics(
        expected_solar_kwh=expected_solar,
        actual_solar_kwh=actual_solar,
        expected_load_kwh=expected_load,
        actual_load_kwh=actual_load,
        expected_soc_pct=expected_soc,
        actual_soc_pct=actual_soc,
        expected_gbp=expected_gbp,
        realized_gbp=realized_gbp,
    )
    return {
        "day": day.isoformat(),
        "expected_solar_kwh": expected_solar,
        "actual_solar_kwh": actual_solar,
        "delta_solar_kwh": metrics["delta_solar_kwh"],
        "expected_load_kwh": expected_load,
        "actual_load_kwh": actual_load,
        "delta_load_kwh": metrics["delta_load_kwh"],
        "expected_soc_pct": expected_soc,
        "actual_soc_pct": actual_soc,
        "delta_soc_pct": metrics["delta_soc_pct"],
        "expected_gbp": expected_gbp,
        "realized_gbp": realized_gbp,
        "realization_ratio": metrics["realization_ratio"],
    }


def main(day=None, ha_env_file=None, csv_path=None, db_path=None):
    """Run post-pass analysis for `day`: silent on success (0), 1-line print and exit 1 on failure."""
    env_path = ha_env_file or os.environ.get("HA_ENV_FILE") or lpc.HA_ENV_FILE
    env = lpc.load_ha_env(env_path)
    if not env.get("HA_URL") or not env.get("HA_TOKEN"):
        print(f"FAIL: missing Home Assistant credentials in {env_path}")
        lpc.log_event("ERROR", "post_analysis_credentials_missing", path=env_path)
        return 1
    try:
        target_day = _resolve_day(day)
        row = evaluate_day(env, target_day, db_path=db_path)
        append_csv_row(row, csv_path=csv_path)
        publish_performance_sensor(env, row)
        lpc.log_event(
            "INFO",
            "post_analysis_complete",
            day=row.get("day"),
            realization_ratio=row.get("realization_ratio"),
        )
        return 0
    except Exception as exc:
        print(f"FAIL: post_analysis error ({type(exc).__name__}: {exc})")
        lpc.log_event("ERROR", "post_analysis_failed", error=str(exc))
        return 1


if __name__ == "__main__":
    arg_day = sys.argv[1] if len(sys.argv) > 1 else None
    sys.exit(main(day=arg_day))
