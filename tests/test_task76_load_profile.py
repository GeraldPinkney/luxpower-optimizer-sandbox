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

    pts = pa.compute_rolling_24h_usage({"HA_URL": "http://ha", "HA_TOKEN": "tok"}, load_profile=load_profile, now=now, tz=tz)
    assert len(pts) == 24
    assert all("hour" in p and "expected_kwh" in p and "actual_kwh" in p for p in pts)
    assert any(p["actual_kwh"] > 1.2 for p in pts)


def test_render_performance_page_includes_rolling_24h_chart():
    from luxpower import post_analysis as pa

    rolling = [{"hour": f"{h:02d}", "expected_kwh": 1.0, "actual_kwh": 1.3} for h in range(24)]
    html = pa.render_performance_page([], rolling_24h=rolling)
    assert "Rolling 24h Usage" in html
    assert "<svg" in html
