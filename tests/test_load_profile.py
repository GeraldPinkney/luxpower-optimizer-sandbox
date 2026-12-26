"""The load profile sizes the reserve the planner must keep, so it needs to be pinned.

`get_historical_load_profile` integrates measured consumption per hour over the last seven
days and takes the median across days. Two things are easy to get wrong and expensive to get
wrong: integrating instantaneous watts instead of energy (a 3 kW kettle for two minutes is
0.1 kWh, not 3.0), and letting one unusual day, or a sensor spike, set the reserve.

The clock and the timezone are injected, so these pass at any hour and on any host — the
container runs GMT, where a Europe/London DST test would otherwise be meaningless.
"""
import datetime
from zoneinfo import ZoneInfo

import pytest

from luxpower import common as lpc
from luxpower import optimizer as opt

LONDON = ZoneInfo("Europe/London")
NOW = datetime.datetime(2026, 11, 13, 15, 0, tzinfo=datetime.UTC)


def _samples(monkeypatch, data):
    """Install a history fetch returning `data` and record the arguments it was called with."""
    calls = []

    def fake_fetch(env, entity, start, end):
        calls.append((entity, start, end))
        return list(data)

    monkeypatch.setattr(lpc, "fetch_history", fake_fetch)
    return calls


def _at(day_offset, hour, minute=0, tz=LONDON):
    """(2026-11-13 minus day_offset) at hh:mm in London, as an aware datetime."""
    base = datetime.datetime(2026, 11, 13, tzinfo=tz)
    return base - datetime.timedelta(days=day_offset) + datetime.timedelta(hours=hour, minutes=minute)


def _profile(monkeypatch, data, days=7, now=NOW, tz=LONDON):
    _samples(monkeypatch, data)
    return opt.get_historical_load_profile({}, days=days, now=now, tz=tz)


def test_no_history_returns_the_default_profile(monkeypatch, capsys):
    profile = _profile(monkeypatch, [])
    assert profile == opt.DEFAULT_HOURLY_LOAD_KWH
    assert "no consumption history" in capsys.readouterr().err


def test_a_failed_history_query_falls_back_and_says_so(monkeypatch, capsys):
    def boom(*a, **k):
        raise OSError("history API down")

    monkeypatch.setattr(lpc, "fetch_history", boom)
    profile = opt.get_historical_load_profile({}, now=NOW, tz=LONDON)
    assert profile == opt.DEFAULT_HOURLY_LOAD_KWH
    err = capsys.readouterr().err
    assert "HA History API query failed" in err and "history API down" in err


def test_a_two_minute_kettle_is_a_tenth_of_a_kwh(monkeypatch):
    """Energy, not watts: 3 kW for 2 minutes inside hour 07."""
    data = [(_at(1, 7, 0), 3000.0), (_at(1, 7, 2), 0.0)]
    profile = _profile(monkeypatch, data)
    assert profile[7] == pytest.approx(0.1, abs=0.005)
    assert profile[7] != pytest.approx(3.0, abs=0.1), "instantaneous watts would give 3.0"


def test_the_median_across_days_ignores_one_bad_day(monkeypatch):
    data = []
    for day, watts in ((1, 1000.0), (2, 1000.0), (3, 3000.0)):
        data += [(_at(day, 18, 0), watts), (_at(day, 18, 30), watts)]
    profile = _profile(monkeypatch, data)
    assert profile[18] == pytest.approx(1.0, abs=0.01)


def test_an_order_of_magnitude_outlier_does_not_move_the_median(monkeypatch):
    data = []
    for day in (1, 2, 3, 4):
        watts = 1000.0 if day < 4 else 10000.0
        data += [(_at(day, 12, 0), watts), (_at(day, 12, 30), watts)]
    profile = _profile(monkeypatch, data)
    assert profile[12] == pytest.approx(1.0, abs=0.01)


def test_a_sparse_hour_falls_back_but_the_others_keep_their_measurement(monkeypatch):
    data = [(_at(1, 9, 0), 2000.0)]                       # one sample: not enough to integrate
    data += [(_at(1, 6, 0), 500.0), (_at(1, 6, 30), 500.0)]
    profile = _profile(monkeypatch, data)
    assert profile[9] == opt.DEFAULT_HOURLY_LOAD_KWH[9]
    assert profile[6] == pytest.approx(0.5, abs=0.01)


def test_a_sensor_spike_above_the_plausible_limit_is_dropped(monkeypatch, capsys):
    data = [(_at(1, 3, 0), 50000.0), (_at(1, 3, 1), 50000.0)]
    profile = _profile(monkeypatch, data)
    assert profile == opt.DEFAULT_HOURLY_LOAD_KWH
    assert "no consumption history" in capsys.readouterr().err


@pytest.mark.parametrize("transition", [datetime.date(2026, 3, 29), datetime.date(2026, 10, 25)])
def test_a_dst_changeover_day_still_yields_24_hours(monkeypatch, transition):
    now = datetime.datetime.combine(transition + datetime.timedelta(days=1),
                                    datetime.time(12), tzinfo=LONDON)
    # UTC samples cover every real instant, including both folds of the repeated hour.
    start, end = lpc.window_bounds(transition, 0, 24, tz=LONDON)
    utc = datetime.UTC
    stamp, stop = start.astimezone(utc), end.astimezone(utc)
    data = []
    while stamp < stop:
        data.append((stamp, 800.0))
        stamp += datetime.timedelta(minutes=5)
    profile = _profile(monkeypatch, data, days=1, now=now)
    assert sorted(profile) == list(range(24))
    assert profile[12] == pytest.approx(0.8, abs=0.001)
    assert profile[23] == pytest.approx(0.8, abs=0.001)
    assert all(v >= 0 for v in profile.values())


def test_one_day_looks_at_yesterday_only(monkeypatch):
    yday = [(_at(1, 10, 0), 4000.0), (_at(1, 10, 30), 4000.0)]
    today = [(_at(0, 10, 0), 9000.0), (_at(0, 10, 30), 9000.0)]
    profile = _profile(monkeypatch, yday + today, days=1)
    assert profile[10] == pytest.approx(4.0, abs=0.01), "today's samples must not be counted"


def test_the_profile_is_keyed_by_plain_hour_integers(monkeypatch):
    profile = _profile(monkeypatch, [])
    assert sorted(profile) == list(range(24))
    assert all(type(k) is int for k in profile)


def test_load_profile_defaults_to_europe_london_during_bst(monkeypatch):
    """When tz=None during BST, 14:00-15:00 UTC must bucket into London hour 15, not UTC hour 14."""
    now_utc = datetime.datetime(2026, 7, 16, 12, 0, tzinfo=datetime.UTC)
    data = [
        (datetime.datetime(2026, 7, 15, 14, 0, tzinfo=datetime.UTC), 2000.0),
        (datetime.datetime(2026, 7, 15, 14, 30, tzinfo=datetime.UTC), 2000.0),
    ]
    _samples(monkeypatch, data)
    profile = opt.get_historical_load_profile({}, days=1, now=now_utc)
    assert profile[15] == pytest.approx(2.0, abs=0.01)
    assert profile[14] == opt.DEFAULT_HOURLY_LOAD_KWH[14]


def test_load_profile_return_detail_reports_provenance_and_logs_warnings(monkeypatch):
    """#75: return_detail=True reports ha_history / ha_partial_default / static_default + WARNING log."""
    events: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(
        opt.lpc,
        "log_event",
        lambda level, event, **fields: events.append((level, event, fields)),
    )

    # 1. All 24 hours measured -> ha_history, no fallback warning.
    full_day = []
    for h in range(24):
        full_day.append((_at(1, h, 0), 500.0))
        full_day.append((_at(1, h, 30), 500.0))
    _samples(monkeypatch, full_day)
    prof_full, src_full = opt.get_historical_load_profile({}, days=1, now=NOW, tz=LONDON, return_detail=True)
    assert src_full == "ha_history"
    assert all(v == pytest.approx(0.5, abs=0.01) for v in prof_full.values())
    assert not any(ev == "load_profile_fallback" for _, ev, _ in events)

    # Default return_detail=False preserves plain dict[int, float] return for existing callers.
    assert isinstance(opt.get_historical_load_profile({}, days=1, now=NOW, tz=LONDON), dict)

    # 2. Partial hours measured -> ha_partial_default + WARNING event.
    events.clear()
    _samples(monkeypatch, [(_at(1, 10, 0), 1000.0), (_at(1, 10, 30), 1000.0)])
    prof_part, src_part = opt.get_historical_load_profile({}, days=1, now=NOW, tz=LONDON, return_detail=True)
    assert src_part == "ha_partial_default"
    assert prof_part[10] == pytest.approx(1.0, abs=0.01)
    assert prof_part[11] == opt.DEFAULT_HOURLY_LOAD_KWH[11]
    assert any(lvl == "WARNING" and ev == "load_profile_fallback" and f.get("source") == "ha_partial_default"
               for lvl, ev, f in events)

    # 3. Empty samples -> static_default + WARNING event.
    events.clear()
    _samples(monkeypatch, [])
    prof_empty, src_empty = opt.get_historical_load_profile({}, days=1, now=NOW, tz=LONDON, return_detail=True)
    assert src_empty == "static_default"
    assert prof_empty == dict(opt.DEFAULT_HOURLY_LOAD_KWH)
    assert any(lvl == "WARNING" and ev == "load_profile_fallback" and f.get("source") == "static_default"
               for lvl, ev, f in events)

    # 4. HA exception -> static_default + WARNING event.
    events.clear()
    monkeypatch.setattr(opt.lpc, "fetch_history", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("ha timeout")))
    prof_err, src_err = opt.get_historical_load_profile({}, days=1, now=NOW, tz=LONDON, return_detail=True)
    assert src_err == "static_default"
    assert prof_err == dict(opt.DEFAULT_HOURLY_LOAD_KWH)
    assert any(lvl == "WARNING" and ev == "load_profile_fallback" and f.get("source") == "static_default"
               for lvl, ev, f in events)

    # 5. Insufficient samples (< 2 per hour across all 24h) -> static_default (not ha_partial_default) + WARNING event.
    events.clear()
    _samples(monkeypatch, [(_at(1, 10, 0), 1000.0)])  # only 1 sample -> 0 integrated hours
    prof_sparse, src_sparse = opt.get_historical_load_profile({}, days=1, now=NOW, tz=LONDON, return_detail=True)
    assert src_sparse == "static_default"
    assert prof_sparse == dict(opt.DEFAULT_HOURLY_LOAD_KWH)
    assert any(lvl == "WARNING" and ev == "load_profile_fallback" and f.get("source") == "static_default"
               for lvl, ev, f in events)


def test_load_profile_preserves_pre_window_zoh_sample(monkeypatch):
    """#174: a measured hour with a prior sample before w_start must carry forward ZOH into the head gap."""
    from luxpower import optimizer as lpo
    now = datetime.datetime(2026, 11, 17, 2, 0, tzinfo=datetime.UTC)
    day_prev = datetime.datetime(2026, 11, 16, 0, 0, tzinfo=datetime.UTC)
    # 09:50 UTC = 1000 W (pre-window), 10:30 UTC = 0 W, 10:45 UTC = 0 W.
    # Hour 10 must hold 1000 W from 10:00 to 10:30 = 0.5 kWh (not 0.0 kWh!).
    samples = [
        (day_prev + datetime.timedelta(hours=9, minutes=50), 1000.0),
        (day_prev + datetime.timedelta(hours=10, minutes=30), 0.0),
        (day_prev + datetime.timedelta(hours=10, minutes=45), 0.0),
    ]
    monkeypatch.setattr(lpo.lpc, "fetch_history", lambda *_a, **_k: samples)
    profile, source = lpo.get_historical_load_profile({}, days=1, now=now, return_detail=True)
    assert profile[10] == pytest.approx(0.5, abs=0.002)
    assert source == "ha_partial_default"
