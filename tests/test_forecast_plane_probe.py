#!/usr/bin/env python3
"""Tests for the per-plane forecast probe (P-43).

Converted to pytest (TASK-43). The assertions are unchanged - this suite was already
written as test functions, it just had its own runner and made its own temp dirs. Each
case now takes `tmp_path`, and the runner is gone: `pytest tests/test_forecast_plane_probe.py`.
"""

import datetime
import json

import pytest

pytestmark = pytest.mark.usefixtures("isolated_state")

from luxpower import forecast_plane_probe as probe  # noqa: E402

TZ = datetime.timezone(datetime.timedelta(hours=1))
DAY = datetime.date(2026, 10, 20)


def resp(day, wh_period, watts=None):
    return {
        "wh_period": {f"{day}T{h:02d}:00:00+01:00": v for h, v in wh_period.items()},
        "watts": {f"{day}T{h:02d}:00:00+01:00": v for h, v in (watts or {}).items()},
    }


def test_curve_filters_day_and_prefers_wh_period():
    r = {
        "wh_period": {"2026-10-20T10:00:00+01:00": 2500, "2026-10-21T10:00:00+01:00": 9999},
        "watts": {"2026-10-20T10:00:00+01:00": 1800, "2026-10-20T11:00:00+01:00": 900},
    }
    curve = probe.curve_for_day(r, DAY)
    assert curve == {10: 2500.0, 11: 900.0}, curve


def test_curve_accumulates_duplicate_hour_stamps():
    r = {"wh_period": {"2026-10-20T10:00:00+01:00": 400, "2026-10-20T10:30:00+01:00": 600}, "watts": {}}
    assert probe.curve_for_day(r, DAY) == {10: 1000.0}


def test_curve_watts_fallback_derives_interval_width_for_subhourly_stamps():
    """#119: 30-min watts-only stamps must multiply by 0.5h, not assume 1.0h per stamp."""
    r = {
        "wh_period": {},
        "watts": {
            "2026-10-20T10:00:00+01:00": 1000,
            "2026-10-20T10:30:00+01:00": 1000,
            "2026-10-20T11:00:00+01:00": 2000,
            "2026-10-20T11:30:00+01:00": 2000,
        },
    }
    assert probe.curve_for_day(r, DAY) == {10: 1000.0, 11: 2000.0}

    # Single-stamp watts fallback still defaults to 1.0 h.
    single = {"wh_period": {}, "watts": {"2026-10-20T10:00:00+01:00": 900}}
    assert probe.curve_for_day(single, DAY) == {10: 900.0}


def test_entries_falls_back_to_the_planner_without_an_explicit_fetch(monkeypatch):
    """The planner import inside _entries() is local, so probe-first import stays legal (P-72)."""
    from luxpower import optimizer as opt

    seen = []
    monkeypatch.setattr(opt, "fetch_forecast_entries", lambda env: seen.append(env) or [("entry", {})])
    assert probe._entries({"k": "v"}) == [("entry", {})]
    assert seen == [{"k": "v"}], seen


def test_label_names_the_plane_settings():
    label = probe.label_for(
        "01M33W72VYB0GG6",
        {
            "azimuth": 200,
            "declination": 25,
            "modules_power": 4000,
            "damping_morning": 0.35,
            "damping_evening": 0.0,
            "inverter_size": 3600,
        },
    )
    assert "az200" in label and "dm0.35" in label and "inv3600" in label, label
    assert "unknown plane" in probe.label_for("abc123", {"error": "boom"})


def test_capture_dedupes_per_entry_and_skips_empty_days(tmp_path):
    entries = [("E1", resp(DAY, {10: 1000})), ("E2", resp(DAY, {})), ("E3", resp(DAY, {11: 500}))]
    planes = {
        "E1": {
            "azimuth": 180,
            "declination": 25,
            "modules_power": 4000,
            "damping_morning": 0.0,
            "damping_evening": 0.0,
            "inverter_size": None,
        }
    }
    rows = probe.capture(DAY, env={}, fetch_fn=lambda e: entries, planes_fn=lambda e: planes)
    assert len(rows) == 2, rows  # E2 has no curve for the day
    assert {r["entry_id"] for r in rows} == {"E1", "E3"}
    again = probe.capture(DAY, env={}, fetch_fn=lambda e: entries, planes_fn=lambda e: planes)
    assert again == [], "second capture must not duplicate rows"


def test_capture_stores_forecast_total_in_kwh(tmp_path):
    rows = probe.capture(
        DAY, env={}, fetch_fn=lambda e: [("E1", resp(DAY, {10: 1500, 11: 500}))], planes_fn=lambda e: {"E1": {}}
    )
    assert rows[0]["forecast_kwh"] == 2.0, rows[0]
    assert json.loads(rows[0]["hourly_wh_json"])["10"] == 1500.0


def test_score_splits_morning_and_evening_and_is_idempotent(tmp_path):
    # forecast: 1 kWh at hour 9 (morning), 2 kWh at hour 17 (evening)
    probe.capture(
        DAY,
        env={},
        fetch_fn=lambda e: [("E1", resp(DAY, {9: 1000, 17: 2000}))],
        planes_fn=lambda e: {
            "E1": {
                "azimuth": 180,
                "declination": 25,
                "modules_power": 4000,
                "damping_morning": 0.0,
                "damping_evening": 0.0,
                "inverter_size": None,
            }
        },
    )
    # actual: 500 W at hour 9 held to hour 10, 2000 W at 17 held to 18
    samples = [
        (datetime.datetime(2026, 10, 20, 9, 0, tzinfo=TZ), 500.0),
        (datetime.datetime(2026, 10, 20, 10, 0, tzinfo=TZ), 0.0),
        (datetime.datetime(2026, 10, 20, 17, 0, tzinfo=TZ), 2000.0),
        (datetime.datetime(2026, 10, 20, 18, 0, tzinfo=TZ), 0.0),
    ]
    rows = probe.score_day(DAY, env={}, groups={}, history_fn=lambda e, entity, s, t: samples)
    assert len(rows) == 1, rows
    r = rows[0]
    assert r["forecast_kwh"] == 3.0, r
    assert r["actual_kwh"] == 2.5, r  # 0.5 + 2.0
    assert r["bias_ratio"] == 1.2, r
    assert r["morning_actual_kwh"] == 0.5 and r["evening_actual_kwh"] == 2.0, r
    assert r["morning_forecast_kwh"] == 1.0 and r["evening_forecast_kwh"] == 2.0, r
    again = probe.score_day(DAY, env={}, groups={}, history_fn=lambda e, entity, s, t: samples)
    assert again == [], "scoring twice must not duplicate rows"


def test_group_scores_planes_as_one_forecast(tmp_path):
    """An east-west array is two planes but one forecast: the group must sum them."""
    entries = [("EAST", resp(DAY, {8: 1000, 9: 500})), ("WEST", resp(DAY, {17: 2000}))]
    planes = {
        "EAST": {
            "azimuth": 90,
            "declination": 25,
            "modules_power": 2000,
            "damping_morning": 0.0,
            "damping_evening": 0.0,
            "inverter_size": None,
        },
        "WEST": {
            "azimuth": 270,
            "declination": 25,
            "modules_power": 2000,
            "damping_morning": 0.0,
            "damping_evening": 0.0,
            "inverter_size": None,
        },
    }
    probe.capture(DAY, env={}, fetch_fn=lambda e: entries, planes_fn=lambda e: planes)
    samples = [
        (datetime.datetime(2026, 10, 20, 8, 0, tzinfo=TZ), 700.0),
        (datetime.datetime(2026, 10, 20, 10, 0, tzinfo=TZ), 0.0),
        (datetime.datetime(2026, 10, 20, 17, 0, tzinfo=TZ), 1000.0),
        (datetime.datetime(2026, 10, 20, 19, 0, tzinfo=TZ), 0.0),
    ]
    rows = probe.score_day(
        DAY,
        env={},
        groups={"EW": {"entries": ["EAST", "WEST"], "scales": [1.0], "cap_w": None}},
        history_fn=lambda e, entity, s, t: samples,
    )
    group = [r for r in rows if r["entry_id"] == "group:EW"]
    assert len(group) == 1, rows
    g = group[0]
    assert g["forecast_kwh"] == 3.5, g  # 1.5 east + 2.0 west
    assert g["actual_kwh"] == 3.4, g  # 1.4 (700W for 2h) + 2.0 (1000W for 2h)
    assert g["morning_forecast_kwh"] == 1.5 and g["morning_actual_kwh"] == 1.4, g
    assert g["evening_forecast_kwh"] == 2.0 and g["evening_actual_kwh"] == 2.0, g
    assert len([r for r in rows if r["entry_id"] in ("EAST", "WEST")]) == 2, rows


def test_group_scale_and_cap_fit_capacity_from_actuals(tmp_path):
    """Doubling a plane's kWp doubles its curve; the AC cap flattens the peak."""
    # 2 kWh in one hour = 2000 W average, i.e. an unclipped hour at the cap.
    probe.capture(
        DAY,
        env={},
        fetch_fn=lambda e: [("WEST", resp(DAY, {12: 2000}))],
        planes_fn=lambda e: {
            "WEST": {
                "azimuth": 270,
                "declination": 25,
                "modules_power": 2000,
                "damping_morning": 0.0,
                "damping_evening": 0.0,
                "inverter_size": None,
            }
        },
    )
    samples = [
        (datetime.datetime(2026, 10, 20, 12, 0, tzinfo=TZ), 2500.0),
        (datetime.datetime(2026, 10, 20, 13, 0, tzinfo=TZ), 0.0),
    ]
    groups = {"EW": {"entries": ["WEST"], "scales": [1.0, 2.0], "cap_w": 3600}}
    rows = probe.score_day(DAY, env={}, groups=groups, history_fn=lambda e, entity, s, t: samples)
    by_id = {r["entry_id"]: r for r in rows}
    assert by_id["group:EW/cap3600"]["forecast_kwh"] == 2.0, rows  # 2000 W, under the cap
    assert by_id["group:EWx2/cap3600"]["forecast_kwh"] == 3.6, rows  # 4000 W clipped to 3600
    assert by_id["group:EWx2/cap3600"]["bias_ratio"] > by_id["group:EW/cap3600"]["bias_ratio"]


def test_hourly_kwh_uses_local_hours_not_utc():
    """fetch_history returns UTC; a 22:00Z sample on BST is 23:00 local."""
    utc = datetime.UTC
    start = datetime.datetime(2026, 10, 20, 2, 0, tzinfo=TZ)
    end = start + datetime.timedelta(hours=24)
    samples = [
        (datetime.datetime(2026, 10, 20, 22, 0, tzinfo=utc), 1000.0),
        (datetime.datetime(2026, 10, 20, 23, 0, tzinfo=utc), 0.0),
    ]
    by_hour = probe.hourly_kwh(samples, start, end, tz=TZ)
    assert round(by_hour.get(23, 0.0), 3) == 1.0, by_hour
    assert round(by_hour.get(22, 0.0), 3) == 0.0, by_hour


def test_hourly_kwh_does_not_integrate_into_the_future():
    """Scoring a partial day must stop at now, not hold the last value to 02:00."""
    start = datetime.datetime.now().astimezone() - datetime.timedelta(hours=3)
    end = start + datetime.timedelta(hours=24)
    samples = [(start, 1000.0)]  # one reading, no updates since
    by_hour = probe.hourly_kwh(samples, start, end)
    assert 0 < sum(by_hour.values()) <= 3.05, by_hour


def test_hourly_kwh_splits_across_hour_boundary():
    start = datetime.datetime(2026, 10, 20, 2, 0, tzinfo=TZ)
    end = start + datetime.timedelta(hours=24)
    samples = [
        (datetime.datetime(2026, 10, 20, 10, 30, tzinfo=TZ), 1000.0),
        (datetime.datetime(2026, 10, 20, 11, 10, tzinfo=TZ), 0.0),
    ]
    # Pin the tz: hourly_kwh defaults to the machine's local zone, which
    # flipped from BST to GMT on 26 Oct and made this test environment-dependent.
    by_hour = probe.hourly_kwh(samples, start, end, tz=TZ)
    assert round(by_hour.get(10, 0.0), 3) == 0.5, by_hour
    # The 1000 W sample is held until the 0.0 sample at 11:10, so the first ten
    # minutes of hour 11 belong to it: 1000 W * 10 min = 0.1667 kWh, not zero.
    assert round(by_hour.get(11, 0.0), 4) == 0.1667, by_hour
    assert round(by_hour.get(12, 0.0), 4) == 0.0, by_hour


def test_report_summarises_bias_by_plane():
    # TASK-54: the score rows live in the store, not a CSV. The key is
    # (scored_at, entry_id), so the two days need distinct stamps.
    from luxpower import db as ldb

    ldb.write(
        "forecast_planes_scores",
        {
            "scored_at": "t1",
            "operating_day": "2026-10-20",
            "entry_id": "E1",
            "label": "az180",
            "forecast_kwh": 4.0,
            "actual_kwh": 2.0,
            "error_pct": 100.0,
            "bias_ratio": 2.0,
            "morning_forecast_kwh": 1,
            "morning_actual_kwh": 1,
            "evening_forecast_kwh": 1,
            "evening_actual_kwh": 1,
            "mae_w": 100,
            "hours_scored": 10,
        },
    )
    ldb.write(
        "forecast_planes_scores",
        {
            "scored_at": "t2",
            "operating_day": "2026-10-21",
            "entry_id": "E1",
            "label": "az180",
            "forecast_kwh": 3.0,
            "actual_kwh": 2.0,
            "error_pct": 50.0,
            "bias_ratio": 1.5,
            "morning_forecast_kwh": 1,
            "morning_actual_kwh": 1,
            "evening_forecast_kwh": 1,
            "evening_actual_kwh": 1,
            "mae_w": 80,
            "hours_scored": 10,
        },
    )
    out = probe.report()
    assert "az180" in out and "mean_bias_ratio=1.75" in out, out
