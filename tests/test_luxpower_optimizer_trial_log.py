#!/usr/bin/env python3
"""Verification suite for the Stage 0 trial harness (luxpower_optimizer_trial_log.py).

The harness decides whether live mode is safe, so its maths is tested directly:
1. Energy integration over HA recorder series (zero-order hold across state changes).
2. Value-at / min-between lookups from SoC history.
3. Operating-day tariff selection across the 19 Oct Flux change.
4. Trial floor constant and breach detection.
5. Expectation parsing from the optimizer history CSV.
6. Default operating day = the day that finished at 02:00 today.

Run with the interpreter the cron jobs use:
    /opt/hermes/.venv/bin/python3 /opt/data/scripts/tests/test_luxpower_optimizer_trial_log.py
"""

import csv
import datetime
import os
import sys
import tempfile

MODULE = "/opt/data/scripts/luxpower_optimizer_trial_log.py"
sys.path.insert(0, os.path.dirname(MODULE))
import luxpower_optimizer_trial_log as t  # noqa: E402

FAILURES = []


def check(name, cond, detail=""):
    if cond:
        print(f"-> PASS: {name}{(' - ' + detail) if detail else ''}")
    else:
        print(f"-> FAIL: {name}{(' - ' + detail) if detail else ''}")
        FAILURES.append(name)


def utc(y, m, d, hh=0, mm=0):
    return datetime.datetime(y, m, d, hh, mm, tzinfo=datetime.timezone.utc)


def run():
    print("=== Stage 0 Trial Harness Verification Suite ===")

    print("\n[TEST 1] Zero-order-hold energy integration...")
    # 1000 W held for a full hour -> 1.0 kWh, with one state change plus tail.
    samples = [(utc(2026, 10, 15, 0, 0), 1000.0), (utc(2026, 10, 15, 0, 30), 1000.0)]
    kwh, held = t.integrate_kwh(samples, utc(2026, 10, 15, 0, 0), utc(2026, 10, 15, 1, 0))
    check("constant 1 kW over 1 h = 1.0 kWh", kwh == 1.0, f"got {kwh}")
    # Both the 30-min inter-sample gap and the 30-min tail exceed the 15-min
    # threshold, so the whole hour is flagged as held-by-assumption.
    check("held-by-assumption duration = 3600s", held == 3600.0, f"got {held}")

    # A long constant plateau must NOT be discarded (HA only records changes).
    samples = [(utc(2026, 10, 15, 0, 0), 2000.0), (utc(2026, 10, 15, 3, 0), 2000.0)]
    kwh, held = t.integrate_kwh(samples, utc(2026, 10, 15, 0, 0), utc(2026, 10, 15, 3, 0))
    check("2 kW plateau over 3 h = 6.0 kWh (no dropped energy)", kwh == 6.0, f"got {kwh}")

    # Zero values integrate to zero energy.
    samples = [(utc(2026, 10, 15, 0, 0), 0.0)]
    kwh, _ = t.integrate_kwh(samples, utc(2026, 10, 15, 0, 0), utc(2026, 10, 15, 2, 0))
    check("0 W for 2 h = 0.0 kWh", kwh == 0.0, f"got {kwh}")

    # Empty series = whole window held unknown.
    kwh, held = t.integrate_kwh([], utc(2026, 10, 15, 0, 0), utc(2026, 10, 15, 1, 0))
    check("empty series -> 0 kWh and full window flagged", kwh == 0.0 and held == 3600.0, f"got {kwh}/{held}")

    print("\n[TEST 2] SoC history lookups...")
    soc = [(utc(2026, 10, 15, 12, 0), 80.0), (utc(2026, 10, 15, 15, 0), 95.0),
           (utc(2026, 10, 15, 16, 30), 90.0), (utc(2026, 10, 15, 18, 0), 60.0)]
    at_1530 = t.value_at(soc, utc(2026, 10, 15, 15, 30))
    check("value at 15:30 = last sample at/before (95.0)", at_1530 == 95.0, f"got {at_1530}")
    mn = t.min_value_between(soc, utc(2026, 10, 15, 16, 0), utc(2026, 10, 16, 2, 0))
    check("min SoC 16:00-02:00 = 60.0", mn == 60.0, f"got {mn}")
    check("nothing before first sample -> None", t.value_at(soc, utc(2026, 10, 15, 11, 0)) is None)

    print("\n[TEST 3] Tariff tier across the 19 Oct Flux change...")
    pre = t.tariff_for(datetime.date(2026, 10, 18))
    post = t.tariff_for(datetime.date(2026, 10, 19))
    check("18 Oct uses pre-change rates", pre["export_peak_p"] == 29.005, f"got {pre['export_peak_p']}")
    check("19 Oct uses post-change rates", post["export_peak_p"] == 30.164, f"got {post['export_peak_p']}")

    print("\n[TEST 4] Trial floor (20% agreed) and breach detection...")
    check("trial floor constant is 20.0", t.TRIAL_FLOOR_PERCENT == 20.0, f"got {t.TRIAL_FLOOR_PERCENT}")
    check("19.9% counts as a breach", 19.9 < t.TRIAL_FLOOR_PERCENT)
    check("20.1% does not breach", not (20.1 < t.TRIAL_FLOOR_PERCENT))

    print("\n[TEST 5] Expectation parsing from optimizer history CSV...")
    tmpdir = tempfile.mkdtemp()
    original = t.OPT_HISTORY_CSV
    try:
        path = os.path.join(tmpdir, "hist.csv")
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["timestamp", "execution_pass", "physical_soc", "virtual_soc",
                        "solar_forecast_today_kwh", "target_cutoff_soc", "ac_charge_action",
                        "exportable_surplus_kwh", "export_target_watts", "arbitrage_viable",
                        "estimated_savings_gbp", "status"])
            w.writerow(["2026-10-15T01:00:46+00:00", "PASS_1_MORNING", 41, 36.0, 8.66, 36.0,
                        "ENABLED", 0, 0, True, 0.3, "DRY_RUN_SUCCESS"])
            w.writerow(["2026-10-15T14:30:46+00:00", "PASS_2_EVENING", 99, 99.0, 8.66, 99.0,
                        "DISABLED", 6.22, 2072, True, 0.65, "CALIBRATED_DRY_RUN_SUCCESS"])
            w.writerow(["2026-10-14T14:30:46+00:00", "PASS_2_EVENING", 98, 98.0, 8.66, 98.0,
                        "DISABLED", 9.9, 3000, True, 9.9, "DRY_RUN_SUCCESS"])
        t.OPT_HISTORY_CSV = path
        p1, p2 = t.read_expectations(datetime.date(2026, 10, 15))
        check("Pass 1 row found for 15 Oct", p1 is not None and p1["ac_charge_action"] == "ENABLED")
        check("Pass 2 row is 15 Oct, not the newer 14 Oct row",
              p2 is not None and t.fnum(p2, "exportable_surplus_kwh") == 6.22,
              f"got {t.fnum(p2, 'exportable_surplus_kwh')}")
        check("fnum returns None on missing key", t.fnum(p1, "does_not_exist") is None)
        p1_other, p2_other = t.read_expectations(datetime.date(2026, 10, 13))
        check("day with no rows -> (None, None)", p1_other is None and p2_other is None)
    finally:
        t.OPT_HISTORY_CSV = original

    print("\n[TEST 6] Default operating day window...")
    day_start_hour = t.DAY_START_HOUR
    check("operating day starts at 02:00", day_start_hour == 2)
    check("peak window is 16:00-19:00", t.PEAK_WINDOW == (16, 19))
    tz = datetime.timezone.utc
    check("at 08:00 on 17 Oct the last completed day is 16 Oct",
          t.default_operating_day(datetime.datetime(2026, 10, 17, 8, 0, tzinfo=tz)) == datetime.date(2026, 10, 16),
          f"got {t.default_operating_day(datetime.datetime(2026, 10, 17, 8, 0, tzinfo=tz))}")
    check("at 15:00 on 16 Oct the last completed day is 15 Oct",
          t.default_operating_day(datetime.datetime(2026, 10, 16, 15, 0, tzinfo=tz)) == datetime.date(2026, 10, 15),
          f"got {t.default_operating_day(datetime.datetime(2026, 10, 16, 15, 0, tzinfo=tz))}")
    check("at 01:00 on 17 Oct (window still open) last completed day is 15 Oct",
          t.default_operating_day(datetime.datetime(2026, 10, 17, 1, 0, tzinfo=tz)) == datetime.date(2026, 10, 15),
          f"got {t.default_operating_day(datetime.datetime(2026, 10, 17, 1, 0, tzinfo=tz))}")
    check("at 03:00 on 17 Oct the day that just closed is 16 Oct",
          t.default_operating_day(datetime.datetime(2026, 10, 17, 3, 0, tzinfo=tz)) == datetime.date(2026, 10, 16),
          f"got {t.default_operating_day(datetime.datetime(2026, 10, 17, 3, 0, tzinfo=tz))}")

    print()
    if FAILURES:
        print(f"=== {len(FAILURES)} TEST(S) FAILED: {', '.join(FAILURES)} ===")
        return 1
    print("=== ALL TRIAL HARNESS TESTS PASSED ===")
    return 0


if __name__ == "__main__":
    sys.exit(run())
