#!/usr/bin/env python3
"""Tests for the per-plane forecast probe (P-43).

Run: python3 tests/test_forecast_plane_probe.py
"""

import datetime
import importlib.util
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

spec = importlib.util.spec_from_file_location("probe", os.path.join(ROOT, "tools", "forecast_plane_probe.py"))
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)

TZ = datetime.timezone(datetime.timedelta(hours=1))
DAY = datetime.date(2026, 10, 20)


def resp(day, wh_period, watts=None):
    return {"wh_period": {f"{day}T{h:02d}:00:00+01:00": v for h, v in wh_period.items()},
            "watts": {f"{day}T{h:02d}:00:00+01:00": v for h, v in (watts or {}).items()}}


def test_curve_filters_day_and_prefers_wh_period():
    r = {"wh_period": {"2026-10-20T10:00:00+01:00": 2500, "2026-10-21T10:00:00+01:00": 9999},
         "watts": {"2026-10-20T10:00:00+01:00": 1800, "2026-10-20T11:00:00+01:00": 900}}
    curve = probe.curve_for_day(r, DAY)
    assert curve == {10: 2500.0, 11: 900.0}, curve


def test_curve_accumulates_duplicate_hour_stamps():
    r = {"wh_period": {"2026-10-20T10:00:00+01:00": 400, "2026-10-20T10:30:00+01:00": 600}, "watts": {}}
    assert probe.curve_for_day(r, DAY) == {10: 1000.0}


def test_label_names_the_plane_settings():
    label = probe.label_for("01M33W72VYB0GG6", {"azimuth": 200, "declination": 25, "modules_power": 4000,
                                                "damping_morning": 0.35, "damping_evening": 0.0,
                                                "inverter_size": 3600})
    assert "az200" in label and "dm0.35" in label and "inv3600" in label, label
    assert "unknown plane" in probe.label_for("abc123", {"error": "boom"})


def test_capture_dedupes_per_entry_and_skips_empty_days():
    tmp = tempfile.mkdtemp()
    cap = os.path.join(tmp, "cap.csv")
    entries = [("E1", resp(DAY, {10: 1000})), ("E2", resp(DAY, {})), ("E3", resp(DAY, {11: 500}))]
    planes = {"E1": {"azimuth": 180, "declination": 25, "modules_power": 4000,
                     "damping_morning": 0.0, "damping_evening": 0.0, "inverter_size": None}}
    rows = probe.capture(DAY, env={}, fetch_fn=lambda e: entries, capture_csv=cap, planes_fn=lambda e: planes)
    assert len(rows) == 2, rows                       # E2 has no curve for the day
    assert {r["entry_id"] for r in rows} == {"E1", "E3"}
    again = probe.capture(DAY, env={}, fetch_fn=lambda e: entries, capture_csv=cap, planes_fn=lambda e: planes)
    assert again == [], "second capture must not duplicate rows"


def test_capture_stores_forecast_total_in_kwh():
    tmp = tempfile.mkdtemp()
    cap = os.path.join(tmp, "cap.csv")
    rows = probe.capture(DAY, env={}, fetch_fn=lambda e: [("E1", resp(DAY, {10: 1500, 11: 500}))],
                         capture_csv=cap, planes_fn=lambda e: {"E1": {}})
    assert rows[0]["forecast_kwh"] == 2.0, rows[0]
    assert json.loads(rows[0]["hourly_wh_json"])["10"] == 1500.0


def test_score_splits_morning_and_evening_and_is_idempotent():
    tmp = tempfile.mkdtemp()
    cap, sc = os.path.join(tmp, "cap.csv"), os.path.join(tmp, "score.csv")
    # forecast: 1 kWh at hour 9 (morning), 2 kWh at hour 17 (evening)
    probe.capture(DAY, env={}, fetch_fn=lambda e: [("E1", resp(DAY, {9: 1000, 17: 2000}))],
                  capture_csv=cap, planes_fn=lambda e: {"E1": {"azimuth": 180, "declination": 25,
                                                               "modules_power": 4000,
                                                               "damping_morning": 0.0,
                                                               "damping_evening": 0.0,
                                                               "inverter_size": None}})
    start = datetime.datetime(2026, 10, 20, 2, 0, tzinfo=TZ)
    # actual: 500 W at hour 9 held to hour 10, 2000 W at 17 held to 18
    samples = [(datetime.datetime(2026, 10, 20, 9, 0, tzinfo=TZ), 500.0),
               (datetime.datetime(2026, 10, 20, 10, 0, tzinfo=TZ), 0.0),
               (datetime.datetime(2026, 10, 20, 17, 0, tzinfo=TZ), 2000.0),
               (datetime.datetime(2026, 10, 20, 18, 0, tzinfo=TZ), 0.0)]
    rows = probe.score_day(DAY, env={}, capture_csv=cap, score_csv=sc, groups={},
                           history_fn=lambda e, entity, s, t: samples)
    assert len(rows) == 1, rows
    r = rows[0]
    assert r["forecast_kwh"] == 3.0, r
    assert r["actual_kwh"] == 2.5, r                  # 0.5 + 2.0
    assert r["bias_ratio"] == 1.2, r
    assert r["morning_actual_kwh"] == 0.5 and r["evening_actual_kwh"] == 2.0, r
    assert r["morning_forecast_kwh"] == 1.0 and r["evening_forecast_kwh"] == 2.0, r
    again = probe.score_day(DAY, env={}, capture_csv=cap, score_csv=sc, groups={},
                            history_fn=lambda e, entity, s, t: samples)
    assert again == [], "scoring twice must not duplicate rows"


def test_group_scores_planes_as_one_forecast():
    """An east-west array is two planes but one forecast: the group must sum them."""
    tmp = tempfile.mkdtemp()
    cap, sc = os.path.join(tmp, "cap.csv"), os.path.join(tmp, "score.csv")
    entries = [("EAST", resp(DAY, {8: 1000, 9: 500})), ("WEST", resp(DAY, {17: 2000}))]
    planes = {"EAST": {"azimuth": 90, "declination": 25, "modules_power": 2000,
                       "damping_morning": 0.0, "damping_evening": 0.0, "inverter_size": None},
              "WEST": {"azimuth": 270, "declination": 25, "modules_power": 2000,
                       "damping_morning": 0.0, "damping_evening": 0.0, "inverter_size": None}}
    probe.capture(DAY, env={}, fetch_fn=lambda e: entries, capture_csv=cap, planes_fn=lambda e: planes)
    samples = [(datetime.datetime(2026, 10, 20, 8, 0, tzinfo=TZ), 700.0),
               (datetime.datetime(2026, 10, 20, 10, 0, tzinfo=TZ), 0.0),
               (datetime.datetime(2026, 10, 20, 17, 0, tzinfo=TZ), 1000.0),
               (datetime.datetime(2026, 10, 20, 19, 0, tzinfo=TZ), 0.0)]
    rows = probe.score_day(DAY, env={}, capture_csv=cap, score_csv=sc,
                           groups={"EW": {"entries": ["EAST", "WEST"], "scales": [1.0], "cap_w": None}},
                           history_fn=lambda e, entity, s, t: samples)
    group = [r for r in rows if r["entry_id"] == "group:EW"]
    assert len(group) == 1, rows
    g = group[0]
    assert g["forecast_kwh"] == 3.5, g                  # 1.5 east + 2.0 west
    assert g["actual_kwh"] == 3.4, g                    # 1.4 (700W for 2h) + 2.0 (1000W for 2h)
    assert g["morning_forecast_kwh"] == 1.5 and g["morning_actual_kwh"] == 1.4, g
    assert g["evening_forecast_kwh"] == 2.0 and g["evening_actual_kwh"] == 2.0, g
    assert len([r for r in rows if r["entry_id"] in ("EAST", "WEST")]) == 2, rows


def test_group_scale_and_cap_fit_capacity_from_actuals():
    """Doubling a plane's kWp doubles its curve; the AC cap flattens the peak."""
    tmp = tempfile.mkdtemp()
    cap, sc = os.path.join(tmp, "cap.csv"), os.path.join(tmp, "score.csv")
    # 2 kWh in one hour = 2000 W average, i.e. an unclipped hour at the cap.
    probe.capture(DAY, env={}, fetch_fn=lambda e: [("WEST", resp(DAY, {12: 2000}))],
                  capture_csv=cap, planes_fn=lambda e: {"WEST": {"azimuth": 270, "declination": 25,
                                                                "modules_power": 2000,
                                                                "damping_morning": 0.0,
                                                                "damping_evening": 0.0,
                                                                "inverter_size": None}})
    samples = [(datetime.datetime(2026, 10, 20, 12, 0, tzinfo=TZ), 2500.0),
               (datetime.datetime(2026, 10, 20, 13, 0, tzinfo=TZ), 0.0)]
    groups = {"EW": {"entries": ["WEST"], "scales": [1.0, 2.0], "cap_w": 3600}}
    rows = probe.score_day(DAY, env={}, capture_csv=cap, score_csv=sc, groups=groups,
                           history_fn=lambda e, entity, s, t: samples)
    by_id = {r["entry_id"]: r for r in rows}
    assert by_id["group:EW/cap3600"]["forecast_kwh"] == 2.0, rows   # 2000 W, under the cap
    assert by_id["group:EWx2/cap3600"]["forecast_kwh"] == 3.6, rows  # 4000 W clipped to 3600
    assert by_id["group:EWx2/cap3600"]["bias_ratio"] > by_id["group:EW/cap3600"]["bias_ratio"]


def test_hourly_kwh_uses_local_hours_not_utc():
    """fetch_history returns UTC; a 22:00Z sample on BST is 23:00 local."""
    utc = datetime.timezone.utc
    start = datetime.datetime(2026, 10, 20, 2, 0, tzinfo=TZ)
    end = start + datetime.timedelta(hours=24)
    samples = [(datetime.datetime(2026, 10, 20, 22, 0, tzinfo=utc), 1000.0),
               (datetime.datetime(2026, 10, 20, 23, 0, tzinfo=utc), 0.0)]
    by_hour = probe.hourly_kwh(samples, start, end, tz=TZ)
    assert round(by_hour.get(23, 0.0), 3) == 1.0, by_hour
    assert round(by_hour.get(22, 0.0), 3) == 0.0, by_hour


def test_hourly_kwh_does_not_integrate_into_the_future():
    """Scoring a partial day must stop at now, not hold the last value to 02:00."""
    start = datetime.datetime.now().astimezone() - datetime.timedelta(hours=3)
    end = start + datetime.timedelta(hours=24)
    samples = [(start, 1000.0)]                      # one reading, no updates since
    by_hour = probe.hourly_kwh(samples, start, end)
    assert 0 < sum(by_hour.values()) <= 3.05, by_hour


def test_hourly_kwh_splits_across_hour_boundary():
    start = datetime.datetime(2026, 10, 20, 2, 0, tzinfo=TZ)
    end = start + datetime.timedelta(hours=24)
    samples = [(datetime.datetime(2026, 10, 20, 10, 30, tzinfo=TZ), 1000.0),
               (datetime.datetime(2026, 10, 20, 11, 10, tzinfo=TZ), 0.0)]
    # Pin the tz: hourly_kwh defaults to the machine's local zone, which
    # flipped from BST to GMT on 26 Oct and made this test environment-dependent.
    by_hour = probe.hourly_kwh(samples, start, end, tz=TZ)
    assert round(by_hour.get(10, 0.0), 3) == 0.5, by_hour
    # The 1000 W sample is held until the 0.0 sample at 11:10, so the first ten
    # minutes of hour 11 belong to it: 1000 W * 10 min = 0.1667 kWh, not zero.
    assert round(by_hour.get(11, 0.0), 4) == 0.1667, by_hour
    assert round(by_hour.get(12, 0.0), 4) == 0.0, by_hour


def test_report_summarises_bias_by_plane():
    tmp = tempfile.mkdtemp()
    sc = os.path.join(tmp, "score.csv")
    with open(sc, "w") as f:
        f.write("scored_at,operating_day,entry_id,label,forecast_kwh,actual_kwh,error_pct,bias_ratio,"
                "morning_forecast_kwh,morning_actual_kwh,evening_forecast_kwh,evening_actual_kwh,mae_w,hours_scored\n")
        f.write("t,2026-10-20,E1,az180,4.0,2.0,100.0,2.0,1,1,1,1,100,10\n")
        f.write("t,2026-10-21,E1,az180,3.0,2.0,50.0,1.5,1,1,1,1,80,10\n")
    out = probe.report(sc)
    assert "az180" in out and "mean_bias_ratio=1.75" in out, out


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
        except AssertionError as e:
            failed += 1
            print(f"FAIL {t.__name__}: {e}")
        else:
            print(f"ok   {t.__name__}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
