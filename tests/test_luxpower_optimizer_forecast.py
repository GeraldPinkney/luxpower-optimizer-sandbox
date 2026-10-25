#!/usr/bin/env python3
"""Verification suite for the Stage 1 forecast and load-model fixes.

Covers the defects that produced the 60-point afternoon SoC error:
1. Forecast stamps filtered to the requested day (today AND tomorrow are
   returned by the service; a stalled entry returns days from the past).
2. Per-hour values accumulated across entries, never overwritten, so the last
   entry processed cannot discard the live one.
3. wh_period (integrated Wh) preferred over watts.
4. Calibration factor: parser-version gating, median, clamping, minimum days.
5. Load profile is time-weighted energy, not median instantaneous power.

Run: /opt/hermes/.venv/bin/python3 tests/test_luxpower_optimizer_forecast.py
"""
import csv
import datetime
import os
import sys
import tempfile

sys.path.insert(0, "/opt/data/scripts")
import luxpower_optimizer as lpo  # noqa: E402
import luxpower_common as lpc    # noqa: E402

FAILURES = []


def check(name, cond, detail=""):
    if cond:
        print(f"-> PASS: {name}{(' - ' + detail) if detail else ''}")
    else:
        print(f"-> FAIL: {name}{(' - ' + detail) if detail else ''}")
        FAILURES.append(name)


TODAY = datetime.datetime.now().astimezone().date()
TOMORROW = TODAY + datetime.timedelta(days=1)
STALE_DAY = TODAY - datetime.timedelta(days=4)


def stamp(day, hour, offset="+01:00"):
    return f"{day.isoformat()}T{hour:02d}:00:00{offset}"


def fake_entries(entries):
    """Replace the HA fetch with canned per-entry responses."""
    return lambda ha_env: entries


def patch_entries(entries):
    lpo.fetch_forecast_entries = fake_entries(entries)


def run_forecast_tests():
    print("\n[TEST 1] Forecast stamps are filtered to the requested day...")
    live = {
        "wh_period": {stamp(TODAY, h): 1000.0 for h in range(8, 19)},
        "watts": {stamp(TODAY, h): 1000.0 for h in range(8, 19)},
    }
    # The service returns tomorrow too - these must not leak into today's plan.
    for h in range(8, 19):
        ts = stamp(TOMORROW, h)
        live["wh_period"][ts] = 2000.0
        live["watts"][ts] = 2000.0
    patch_entries([("liveentry01", live)])
    fc = lpo.get_hourly_solar_forecast({"HA_URL": "x", "HA_TOKEN": "y"}, day=TODAY)
    check("today-only total = 11 kWh (not 11 + tomorrow's 22)",
          abs(sum(fc.values()) - 11.0) < 1e-6, f"got {sum(fc.values())}")
    check("tomorrow's 2 kWh hours were excluded", all(v == 1.0 for v in fc.values()))

    print("\n[TEST 2] Accumulate across entries, never overwrite...")
    a = {"wh_period": {stamp(TODAY, h): 500.0 for h in range(8, 11)}}
    b = {"wh_period": {stamp(TODAY, h): 250.0 for h in range(8, 11)}}
    patch_entries([("entryA", a), ("entryB", b)])
    fc = lpo.get_hourly_solar_forecast({"HA_URL": "x", "HA_TOKEN": "y"}, day=TODAY)
    check("two entries sum per hour (0.75 kWh), not last-wins (0.25)",
          all(abs(v - 0.75) < 1e-6 for v in fc.values()), f"got {fc}")
    check("three hours present", len(fc) == 3, f"got {len(fc)}")

    print("\n[TEST 3] A stalled entry is ignored and reported as stale...")
    stale = {"wh_period": {stamp(STALE_DAY, h): 5000.0 for h in range(8, 19)}}
    live = {"wh_period": {stamp(TODAY, h): 800.0 for h in range(8, 19)}}
    patch_entries([("liveentry01", live), ("staleentry1", stale)])
    fc, detail = lpo.get_hourly_solar_forecast({"HA_URL": "x", "HA_TOKEN": "y"},
                                               day=TODAY, return_detail=True)
    check("stale entry contributes nothing",
          abs(sum(fc.values()) - 8.8) < 1e-6, f"got {sum(fc.values())}")
    check("stale entry flagged", detail["entries"]["staleentry1"]["stale"] is True)
    check("live entry flagged fresh", detail["entries"]["liveentry01"]["stale"] is False)
    check("stale entry did not consume stamps for the day",
          detail["entries"]["staleentry1"]["stamps_used_for_day"] == 0)

    print("\n[TEST 4] wh_period preferred over watts...")
    mixed = {
        "wh_period": {stamp(TODAY, 12): 900.0},
        "watts": {stamp(TODAY, 12): 4000.0},   # would read as 4 kWh if used
    }
    patch_entries([("entryX", mixed)])
    fc = lpo.get_hourly_solar_forecast({"HA_URL": "x", "HA_TOKEN": "y"}, day=TODAY)
    check("hour 12 = 0.9 kWh from wh_period, not 4.0 from watts",
          abs(fc[12] - 0.9) < 1e-6, f"got {fc[12]}")

    print("\n[TEST 5] Playback of the recorded defect: live + stale entry pair...")
    live = {"wh_period": {stamp(TODAY, h): wh for h, wh in
                          zip(range(7, 19), [0, 38, 240, 522, 1037, 1513, 1770, 1813, 1559, 1148, 683, 281])}}
    stale = {"wh_period": {stamp(STALE_DAY, h): wh for h, wh in
                           zip(range(7, 19), [0, 160, 341, 489, 607, 975, 1553, 1481, 1402, 1022, 513, 115])}}
    patch_entries([("liveentry01", live), ("staleentry1", stale)])
    fc = lpo.get_hourly_solar_forecast({"HA_URL": "x", "HA_TOKEN": "y"}, day=TODAY)
    check("planner now sees 10.60 kWh (the live curve), not 8.66 kWh (the stale one)",
          abs(sum(fc.values()) - 10.604) < 0.01, f"got {round(sum(fc.values()), 3)}")


def run_calibration_tests():
    print("\n[TEST 6] Solar calibration factor...")
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "trial.csv")

    def write(rows):
        with open(path, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["operating_day", "expected_solar_kwh",
                                              "actual_solar_kwh", "notes", "forecast_parser_version"])
            w.writeheader()
            for r in rows:
                w.writerow(r)

    write([{"operating_day": "2026-10-17", "expected_solar_kwh": 10.0, "actual_solar_kwh": 13.0,
            "notes": "", "forecast_parser_version": 3},
           {"operating_day": "2026-10-18", "expected_solar_kwh": 10.0, "actual_solar_kwh": 12.0,
            "notes": "", "forecast_parser_version": 3},
           {"operating_day": "2026-10-19", "expected_solar_kwh": 10.0, "actual_solar_kwh": 14.0,
            "notes": "", "forecast_parser_version": 3}])
    factor, days, src = lpo.solar_calibration_factor(trial_csv=path)
    check("median of 1.2/1.3/1.4 = 1.3", abs(factor - 1.3) < 1e-9, f"got {factor}")
    check("3 usable days reported", days == 3, f"got {days}")

    print("\n[TEST 7] Parser-v1 rows must not be used as calibration data...")
    write([{"operating_day": "2026-10-13", "expected_solar_kwh": 4.82, "actual_solar_kwh": 14.105,
            "notes": "", "forecast_parser_version": 1},
           {"operating_day": "2026-10-14", "expected_solar_kwh": 8.66, "actual_solar_kwh": 11.984,
            "notes": "", "forecast_parser_version": 1},
           {"operating_day": "2026-10-15", "expected_solar_kwh": 8.66, "actual_solar_kwh": 10.707,
            "notes": "", "forecast_parser_version": 1}])
    factor, days, src = lpo.solar_calibration_factor(trial_csv=path)
    check("stale-forecast rows ignored -> no correction (1.0)", factor == 1.0, f"got {factor}")
    check("source says insufficient_days", src == "insufficient_days", f"got {src}")

    print("\n[TEST 8] Legacy rows with no parser-version column are ignored...")
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["operating_day", "expected_solar_kwh", "actual_solar_kwh", "notes"])
        w.writeheader()
        for d in (13, 14, 15):
            w.writerow({"operating_day": f"2026-10-{d}", "expected_solar_kwh": 8.66,
                        "actual_solar_kwh": 11.0, "notes": ""})
    factor, days, src = lpo.solar_calibration_factor(trial_csv=path)
    check("missing column (legacy v1 row) -> no correction",
          factor == 1.0 and days == 0, f"got {factor}/{days}")

    print("\n[TEST 8b] Clamping and minimum-day rule...")
    write([{"operating_day": "2026-10-17", "expected_solar_kwh": 10.0, "actual_solar_kwh": 10.0,
            "notes": "", "forecast_parser_version": 3}])
    factor, days, src = lpo.solar_calibration_factor(trial_csv=path)
    check("one day is below min_days -> 1.0", factor == 1.0 and days == 1, f"got {factor}/{days}")

    write([{"operating_day": f"2026-10-{d}", "expected_solar_kwh": 10.0, "actual_solar_kwh": 100.0,
            "notes": "", "forecast_parser_version": 3} for d in (17, 18, 19)])
    factor, _, _ = lpo.solar_calibration_factor(trial_csv=path)
    check("absurd ratio clamped to 1.8", factor == 1.8, f"got {factor}")

    write([{"operating_day": f"2026-10-{d}", "expected_solar_kwh": 10.0, "actual_solar_kwh": 1.0,
            "notes": "", "forecast_parser_version": 3} for d in (17, 18, 19)])
    factor, _, _ = lpo.solar_calibration_factor(trial_csv=path)
    check("absurd low ratio clamped to 0.6", factor == 0.6, f"got {factor}")

    print("\n[TEST 9] Near-zero forecasts are not calibration data...")
    write([{"operating_day": f"2026-10-{d}", "expected_solar_kwh": 0.2, "actual_solar_kwh": 9.0,
            "notes": "", "forecast_parser_version": 3} for d in (17, 18, 19)])
    factor, days, _ = lpo.solar_calibration_factor(trial_csv=path)
    check("expected <= 0.5 kWh rows skipped", factor == 1.0 and days == 0, f"got {factor}/{days}")


def run_load_tests():
    print("\n[TEST 10] Load profile is time-weighted energy, not median power...")
    day = TODAY - datetime.timedelta(days=1)
    tz = datetime.datetime.now().astimezone().tzinfo
    samples = []
    # hour 12: 3000 W for 10 minutes, then 0 W for 50 minutes = 0.5 kWh
    start = datetime.datetime.combine(day, datetime.time(12, 0), tzinfo=tz)
    for minute, watts in [(0, 3000.0), (10, 0.0)]:
        samples.append(((start + datetime.timedelta(minutes=minute)).astimezone(datetime.timezone.utc), watts))
    # hour 13: 500 W steady for the hour = 0.5 kWh
    start13 = datetime.datetime.combine(day, datetime.time(13, 0), tzinfo=tz)
    for minute in (0, 30):
        samples.append(((start13 + datetime.timedelta(minutes=minute)).astimezone(datetime.timezone.utc), 500.0))
    samples.sort()

    original = lpc.fetch_history
    lpc.fetch_history = lambda env, entity, s, e: [(ts, v) for ts, v in samples if s <= ts <= e]
    try:
        profile = lpo.get_historical_load_profile({"HA_URL": "x", "HA_TOKEN": "y"}, days=1)
        check("hour 12 duty-cycled load = 0.5 kWh (median power would say 3.0 or 0.0)",
              abs(profile[12] - 0.5) < 1e-6, f"got {profile[12]}")
        check("hour 13 steady 500 W = 0.5 kWh", abs(profile[13] - 0.5) < 1e-6, f"got {profile[13]}")
        check("hours with no data fall back to the default profile",
              profile[3] == lpo.DEFAULT_HOURLY_LOAD_KWH[3], f"got {profile[3]}")
    finally:
        lpc.fetch_history = original

    print("\n[TEST 11] Implausible-load glitch filtering...")
    glitch = [((start).astimezone(datetime.timezone.utc), 40000.0)]   # 40 kW: sensor glitch
    original = lpc.fetch_history
    lpc.fetch_history = lambda env, entity, s, e: glitch
    try:
        profile = lpo.get_historical_load_profile({"HA_URL": "x", "HA_TOKEN": "y"}, days=1)
        check("40 kW sample dropped, profile falls back to defaults",
              profile[12] == lpo.DEFAULT_HOURLY_LOAD_KWH[12], f"got {profile[12]}")
    finally:
        lpc.fetch_history = original


if __name__ == "__main__":
    print("=== Stage 1 Forecast & Load Model Verification Suite ===")
    # P-46: these tests verify the per-entry mechanics (day filter, accumulate,
    # staleness) using synthetic entry ids. The EW-group filter is a separate
    # concern covered by tests/test_forecast_group_filter.py, so force the
    # legacy all-entries path here by pointing the group config at nothing.
    saved_groups_json = lpo.FORECAST_GROUPS_JSON
    lpo.FORECAST_GROUPS_JSON = os.path.join(tempfile.gettempdir(), "no-such-groups.json")
    try:
        run_forecast_tests()
        run_calibration_tests()
        run_load_tests()
    finally:
        lpo.FORECAST_GROUPS_JSON = saved_groups_json
    print()
    if FAILURES:
        print(f"=== {len(FAILURES)} TEST(S) FAILED: {', '.join(FAILURES)} ===")
        sys.exit(1)
    print("=== ALL FORECAST & LOAD TESTS PASSED ===")
