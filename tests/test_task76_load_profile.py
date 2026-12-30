import datetime
from zoneinfo import ZoneInfo


def test_get_historical_load_profile_recency_weighted_blend(monkeypatch):
    from luxpower import common as lpc
    from luxpower import optimizer as opt

    tz = ZoneInfo("Europe/London")
    now = datetime.datetime(2026, 11, 18, 12, 0, tzinfo=tz)
    today = now.date()

    # Build 28 days of synthetic samples:
    # - Days 1..7 (recent): 2000 W constant -> 2.0 kWh/h
    # - Days 8..28 (older): 1000 W constant -> 1.0 kWh/h
    samples = []
    for offset in range(1, 29):
        d = today - datetime.timedelta(days=offset)
        watts = 2000.0 if offset <= 7 else 1000.0
        for h in range(24):
            t0 = datetime.datetime(d.year, d.month, d.day, h, 0, tzinfo=tz)
            t1 = t0 + datetime.timedelta(minutes=59)
            samples.append((t0, watts))
            samples.append((t1, watts))

    monkeypatch.setattr(lpc, "fetch_history", lambda ha_env, entity, start, end: samples)

    profile = opt.get_historical_load_profile({"HA_URL": "http://ha", "HA_TOKEN": "tok"}, now=now, tz=tz)
    # 0.60 * 2.0 (recent 7d median) + 0.40 * 1.0 (28d median) = 1.600 kWh
    assert profile[12] == 1.6


def _hour_samples(today, offset, hour, watts, tz):
    d = today - datetime.timedelta(days=offset)
    t0 = datetime.datetime(d.year, d.month, d.day, hour, 0, tzinfo=tz)
    t1 = t0 + datetime.timedelta(minutes=59)
    return [(t0, watts), (t1, watts)]


def test_recency_window_filters_by_calendar_day_not_qualifying_count(monkeypatch):
    from luxpower import common as lpc
    from luxpower import optimizer as opt

    tz = ZoneInfo("Europe/London")
    now = datetime.datetime(2026, 11, 18, 12, 0, tzinfo=tz)
    today = now.date()

    # Hour 12 present on days 1..5 (1, 1, 2, 3, 3 kWh) and day 20 (10 kWh), missing on days 6..7.
    # Recent (days 1..7) median must be 2.0 (5 qualifying days), NOT 2.5 from reaching back to day 20.
    # Baseline (days 1..28) median is (2.0 + 3.0) / 2 = 2.5.
    # Blend: 0.60 * 2.0 + 0.40 * 2.5 = 2.200 kWh (buggy slice vals[:7] gave 2.500 kWh).
    samples = []
    for offset, watts in ((1, 1000.0), (2, 1000.0), (3, 2000.0), (4, 3000.0), (5, 3000.0), (20, 10000.0)):
        samples.extend(_hour_samples(today, offset, 12, watts, tz))

    monkeypatch.setattr(lpc, "fetch_history", lambda ha_env, entity, start, end: samples)
    ha_env = {"HA_URL": "http://ha", "HA_TOKEN": "tok"}

    profile = opt.get_historical_load_profile(ha_env, now=now, tz=tz)
    assert profile[12] == 2.2

    recent_only = opt.get_historical_load_profile(ha_env, recent_weight=1.0, now=now, tz=tz)
    assert recent_only[12] == 2.0

    baseline_only = opt.get_historical_load_profile(ha_env, recent_weight=0.0, now=now, tz=tz)
    assert baseline_only[12] == 2.5


def test_missing_day_contributes_nothing(monkeypatch):
    from luxpower import common as lpc
    from luxpower import optimizer as opt

    tz = ZoneInfo("Europe/London")
    now = datetime.datetime(2026, 11, 18, 12, 0, tzinfo=tz)
    today = now.date()

    # Day 1 = 1.0 kWh, day 2 = missing (no samples), day 3 = 3.0 kWh.
    # If missing day contributed 0.0, median would be 1.0; ignoring it gives median 2.0.
    samples = _hour_samples(today, 1, 14, 1000.0, tz) + _hour_samples(today, 3, 14, 3000.0, tz)

    monkeypatch.setattr(lpc, "fetch_history", lambda ha_env, entity, start, end: samples)
    profile = opt.get_historical_load_profile({"HA_URL": "http://ha", "HA_TOKEN": "tok"}, now=now, tz=tz)
    assert profile[14] == 2.0


def test_fewer_than_recent_days_qualify_uses_qualifying_days_only(monkeypatch):
    from luxpower import common as lpc
    from luxpower import optimizer as opt

    tz = ZoneInfo("Europe/London")
    now = datetime.datetime(2026, 11, 18, 12, 0, tzinfo=tz)
    today = now.date()

    # Only 3 days in 1..7 qualify (days 1, 3, 5 -> 1.0, 2.0, 6.0 kWh); day 15 has 10.0 kWh.
    # Recent median over the 3 qualifying days = 2.0; baseline median over all 4 = (2.0 + 6.0) / 2 = 4.0.
    # Blend: 0.60 * 2.0 + 0.40 * 4.0 = 2.800 kWh.
    samples = (
        _hour_samples(today, 1, 15, 1000.0, tz)
        + _hour_samples(today, 3, 15, 2000.0, tz)
        + _hour_samples(today, 5, 15, 6000.0, tz)
        + _hour_samples(today, 15, 15, 10000.0, tz)
    )

    monkeypatch.setattr(lpc, "fetch_history", lambda ha_env, entity, start, end: samples)
    ha_env = {"HA_URL": "http://ha", "HA_TOKEN": "tok"}

    profile = opt.get_historical_load_profile(ha_env, now=now, tz=tz)
    assert profile[15] == 2.8

    recent_only = opt.get_historical_load_profile(ha_env, recent_weight=1.0, now=now, tz=tz)
    assert recent_only[15] == 2.0


def test_baseline_median_spans_full_window_when_recent_window_empty(monkeypatch):
    from luxpower import common as lpc
    from luxpower import optimizer as opt

    tz = ZoneInfo("Europe/London")
    now = datetime.datetime(2026, 11, 18, 12, 0, tzinfo=tz)
    today = now.date()

    # Days 1..7 all missing for hour 16; days 10, 15, 20 have 1.0, 4.0, 9.0 kWh.
    # Recent window is empty (recent_med is None); baseline spans 1..28 -> median 4.0 kWh.
    samples = (
        _hour_samples(today, 10, 16, 1000.0, tz)
        + _hour_samples(today, 15, 16, 4000.0, tz)
        + _hour_samples(today, 20, 16, 9000.0, tz)
    )

    monkeypatch.setattr(lpc, "fetch_history", lambda ha_env, entity, start, end: samples)
    profile = opt.get_historical_load_profile({"HA_URL": "http://ha", "HA_TOKEN": "tok"}, now=now, tz=tz)
    assert profile[16] == 4.0


def test_compute_rolling_24h_usage_pairs_expected_and_actual(monkeypatch):
    from luxpower import common as lpc
    from luxpower import post_analysis as pa

    tz = ZoneInfo("Europe/London")
    now = datetime.datetime(2026, 11, 18, 14, 30, tzinfo=tz)
    start = now - datetime.timedelta(hours=24)

    samples = []
    cur = start.replace(minute=0, second=0, microsecond=0)
    while cur <= now:
        samples.append((cur, 1500.0))
        samples.append((cur + datetime.timedelta(minutes=30), 1500.0))
        cur += datetime.timedelta(hours=1)

    monkeypatch.setattr(lpc, "fetch_history", lambda ha_env, entity, s, e: samples)
    load_profile = {h: 1.0 for h in range(24)}

    pts = pa.compute_rolling_24h_usage(
        {"HA_URL": "http://ha", "HA_TOKEN": "tok"}, load_profile=load_profile, now=now, tz=tz
    )
    assert len(pts) == 24
    assert all("hour" in p and "expected_kwh" in p and "actual_kwh" in p for p in pts)
    assert any(p["actual_kwh"] > 1.2 for p in pts)


def test_render_performance_page_includes_rolling_24h_chart():
    from luxpower import post_analysis as pa

    rolling = [{"hour": f"{h:02d}", "expected_kwh": 1.0, "actual_kwh": 1.3} for h in range(24)]
    html = pa.render_performance_page([], rolling_24h=rolling)
    assert "Rolling 24h Usage" in html
    assert "<svg" in html
