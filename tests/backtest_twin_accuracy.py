#!/usr/bin/env python3
"""Twin-accuracy backtest over recorded operating days.

Forecast.Solar only returns today and tomorrow, so the pre-fix days cannot be
re-forecast. This backtest therefore bounds the two error sources separately:

  OLD    the prediction actually recorded on the day (optimizer history CSV,
         written by the pre-fix parser that planned on a stale curve).
  ORACLE the twin replayed with *observed* solar for that day and the observed
         physical SoC anchor, i.e. the model's structural error with a perfect
         forecast. If ORACLE is small, the model structure is sound and the
         remaining work is forecast quality - which is what Stage 1 fixed.

Usage:
  /opt/hermes/.venv/bin/python3 tests/backtest_twin_accuracy.py [days...]

Read-only: touches no production state or history.
"""

import csv
import datetime
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
from luxpower import common as lpc  # noqa: E402
from luxpower import optimizer as lpo  # noqa: E402

TRIAL_CSV = "/opt/data/scripts/logs/luxpower_optimizer_trial.csv"
OPT_HISTORY_CSV = "/opt/data/scripts/logs/luxpower_optimizer_history.csv"
ENTITY_SOC = "sensor.luxpower_battery_soc"
ENTITY_SOLAR = "sensor.luxpower_solar_power"


def recorded_predictions():
    """day -> (predicted_soc_1530, observed_soc_1530) from the trial log."""
    out = {}
    if not os.path.exists(TRIAL_CSV):
        return out
    with open(TRIAL_CSV, newline="") as f:
        for row in csv.DictReader(f):
            try:
                out[row["operating_day"]] = (float(row["expected_soc_1530"]), float(row["actual_soc_1530"]))
            except (KeyError, TypeError, ValueError):
                continue
    return out


def hourly_actual_solar(env, day):
    """Observed solar energy per hour (kWh) for a local day."""
    tz = datetime.datetime.now().astimezone().tzinfo
    start, end = lpc.window_bounds(day, 0, 24, tz=tz)
    samples = lpc.fetch_history(env, ENTITY_SOLAR, start, end)
    out = {}
    for h in range(24):
        w_start, w_end = lpc.window_bounds(day, h, h + 1, tz=tz)
        in_window = [(ts, v) for ts, v in samples if w_start <= ts.astimezone(tz) < w_end]
        if len(in_window) < 2:
            out[h] = 0.0
            continue
        kwh, _ = lpc.integrate_kwh(in_window, w_start, w_end)
        out[h] = kwh
    return out


def oracle_run(env, day):
    """Replay PASS_1 with observed solar and observed anchor; return predicted 15:30 SoC."""
    tz = datetime.datetime.now().astimezone().tzinfo
    soc_samples = lpc.fetch_history(env, ENTITY_SOC, *lpc.window_bounds(day, 0, 24, tz=tz))
    anchor = lpc.value_at(soc_samples, lpc.window_bounds(day, lpc.DAY_START_HOUR, lpc.DAY_START_HOUR + 1, tz=tz)[0])
    observed_1530 = lpc.value_at(soc_samples, lpc.window_bounds(day, 15, 16, tz=tz)[0])
    if anchor is None or observed_1530 is None:
        return None, None

    solar = hourly_actual_solar(env, day)
    load = lpo.get_historical_load_profile(env)
    min_buffer = (lpo.MIN_BUFFER_PERCENT / 100.0) * lpo.BATTERY_CAPACITY_KWH

    # Same search and trajectory maths as run_optimization's PASS_1 branch.
    required = 0.0
    for target_charge in [x * 0.1 for x in range(0, int(lpo.BATTERY_CAPACITY_KWH * 10))]:
        e_bat = min(
            lpo.BATTERY_CAPACITY_KWH, (anchor / 100.0) * lpo.BATTERY_CAPACITY_KWH + target_charge * lpo.ETA_CHARGE
        )
        valid = True
        for h in range(2, 22):
            net = solar.get(h, 0.0) - load.get(h, 0.5)
            e_bat = (
                min(lpo.BATTERY_CAPACITY_KWH, e_bat + net * lpo.ETA_CHARGE)
                if net >= 0
                else e_bat + net / lpo.ETA_DISCHARGE
            )
            if e_bat < min_buffer:
                valid = False
                break
        if valid:
            required = target_charge
            break

    v_bat = min(lpo.BATTERY_CAPACITY_KWH, (anchor / 100.0) * lpo.BATTERY_CAPACITY_KWH + required * lpo.ETA_CHARGE)
    for h in range(5, 16):
        net = solar.get(h, 0.0) - load.get(h, 0.5)
        v_bat = (
            min(lpo.BATTERY_CAPACITY_KWH, v_bat + net * lpo.ETA_CHARGE)
            if net >= 0
            else max(min_buffer, v_bat + net / lpo.ETA_DISCHARGE)
        )
    predicted_1530 = round(v_bat / lpo.BATTERY_CAPACITY_KWH * 100.0, 1)
    return predicted_1530, observed_1530


def main():
    print("=== Twin accuracy backtest (read-only) ===")
    env = lpc.load_ha_env()
    if not env.get("HA_URL") or not env.get("HA_TOKEN"):
        print("FAIL: Home Assistant credentials unavailable", file=sys.stderr)
        return 1
    predictions = recorded_predictions()
    args = [a for a in sys.argv[1:]]
    days = (
        [datetime.date.fromisoformat(a) for a in args]
        if args
        else sorted(datetime.date.fromisoformat(d) for d in predictions)
    )

    print(f"{'day':<12} {'old pred':>9} {'oracle':>7} {'observed':>9} {'old err':>8} {'oracle err':>11}")
    old_errs, oracle_errs = [], []
    for day in days:
        old_pred, observed = predictions.get(day.isoformat(), (None, None))
        oracle_pred, observed_ha = oracle_run(env, day)
        observed = observed if observed is not None else observed_ha
        if observed is None:
            print(f"{day.isoformat():<12} {'n/a':>9} {'n/a':>7} {'no SoC data':>9}")
            continue
        old_e = abs(old_pred - observed) if old_pred is not None else None
        oracle_e = abs(oracle_pred - observed) if oracle_pred is not None else None
        if old_e is not None:
            old_errs.append(old_e)
        if oracle_e is not None:
            oracle_errs.append(oracle_e)
        print(
            f"{day.isoformat():<12} "
            f"{(f'{old_pred:.1f}%' if old_pred is not None else 'n/a'):>9} "
            f"{(f'{oracle_pred:.1f}%' if oracle_pred is not None else 'n/a'):>7} "
            f"{f'{observed:.1f}%':>9} "
            f"{(f'{old_e:.1f} pts' if old_e is not None else 'n/a'):>8} "
            f"{(f'{oracle_e:.1f} pts' if oracle_e is not None else 'n/a'):>11}"
        )

    print()
    if old_errs:
        print(
            f"OLD model MAE (stale-forecast parser): {sum(old_errs) / len(old_errs):.1f} points "
            f"over {len(old_errs)} day(s)"
        )
    if oracle_errs:
        print(
            f"ORACLE MAE (perfect forecast, fixed structure): "
            f"{sum(oracle_errs) / len(oracle_errs):.1f} points over {len(oracle_errs)} day(s)"
        )
    print()
    if oracle_errs and sum(oracle_errs) / len(oracle_errs) <= 5.0:
        print(
            "VERDICT: model structure is sound - with a correct forecast the twin lands "
            "inside the 5-point gate. Stage 1's remaining work is forecast data quality, "
            "measured forward on parser-v2 days."
        )
    elif oracle_errs:
        print(
            "VERDICT: structural error remains even with a perfect forecast - do not open "
            "the live window until the trajectory maths is corrected."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
