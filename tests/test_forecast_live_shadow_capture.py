#!/usr/bin/env python3
"""Live-shadow capture: the operating window, the incumbent curve, the Open-Meteo
request, and the measured actuals that a capture freezes.

Split out of tests/test_forecast_live_shadow.py (TASK-43), which was one 483-line
unittest module covering capture, fit and scoring. The assertions are unchanged; the
class setUp patchers are autouse fixtures, the unittest methods are plain cases, and
the temp dirs are pytest's tmp_path."""

import asyncio
import datetime
import os
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from luxpower import forecast_live_shadow as shadow

pytestmark = pytest.mark.usefixtures("isolated_state")


@pytest.fixture(autouse=True)
def group(monkeypatch):
    """The EW group the capture path reads: two planes, 1.25 scale, 3600 W cap."""
    monkeypatch.setattr(
        shadow.opt,
        "load_forecast_group",
        lambda *a, **k: ("EW", {"cap_w": 3600.0, "forecast_scale": 1.25, "entries": ["east", "west"]}),
    )


@pytest.fixture(autouse=True)
def factor(monkeypatch):
    """No calibration correction unless a case asks for one."""
    monkeypatch.setattr(shadow.opt, "solar_calibration_factor", lambda *a, **k: (1.0, 0, "insufficient_days"))


@pytest.fixture
def entries():
    """One forecast snapshot for both planes, as the HA service returns it."""
    stamp = "2026-11-08T07:00:00+00:00"
    return [("east", {"wh_period": {stamp: 200}}), ("west", {"wh_period": {stamp: 300}})]


def test_operating_hours_are_local_02_to_next_day_02_as_utc_slots():
    day = datetime.date(2026, 11, 8)
    slots = shadow.operating_slots(day)
    start = datetime.datetime(2026, 11, 8, 2, tzinfo=ZoneInfo("Europe/London"))
    end = datetime.datetime(2026, 11, 9, 2, tzinfo=ZoneInfo("Europe/London"))
    assert len(slots) == 24
    assert slots[0] == start.astimezone(datetime.UTC)
    assert slots[-1] + datetime.timedelta(hours=1) == end.astimezone(datetime.UTC)


def test_incumbent_curve_uses_live_forecast_group_file_and_restores_module_config(entries):
    day = datetime.date(2026, 11, 8)
    original = shadow.opt.FORECAST_GROUPS_JSON
    seen = []

    def fake_forecast(_env, day):
        seen.append(shadow.opt.FORECAST_GROUPS_JSON)
        return {h: 0.1 for h in range(24)}

    with patch.object(shadow.opt, "get_hourly_solar_forecast", side_effect=fake_forecast):
        curve = shadow.fetch_forecast_solar_curve({}, day, entries_fn=lambda _env: entries)
    assert seen == [shadow.forecast_groups_path()] * 2
    assert original == shadow.opt.FORECAST_GROUPS_JSON
    assert len(curve) == 24
    assert sum(curve.values()) == pytest.approx(2.4)


def test_incumbent_omitted_hours_match_planner_zero_default_without_fabricating_empty_day(entries):
    day = datetime.date(2026, 11, 8)

    def daylight_only(env, day):
        if day == datetime.date(2026, 11, 8):
            return {hour: 0.2 for hour in range(7, 17)}
        return {}

    with patch.object(shadow.opt, "get_hourly_solar_forecast", side_effect=daylight_only):
        curve = shadow.fetch_forecast_solar_curve({}, day, entries_fn=lambda _env: entries)
    assert len(curve) == 24
    assert sum(curve.values()) == pytest.approx(2.0)
    assert sum(value == 0.0 for value in curve.values()) == 14
    with patch.object(shadow.opt, "get_hourly_solar_forecast", return_value={}):
        assert shadow.fetch_forecast_solar_curve({}, day, entries_fn=lambda _env: entries) == {}


def test_one_forecast_snapshot_feeds_both_days_and_restores_fetcher(entries):
    day = datetime.date(2026, 11, 8)
    original = shadow.opt.fetch_forecast_entries
    calls = []

    def entries_fn(_env):
        calls.append(1)
        return entries

    curve = shadow.fetch_forecast_solar_curve({}, day, entries_fn=entries_fn)
    assert len(calls) == 1
    assert shadow.opt.fetch_forecast_entries is original
    assert len(curve) == 24
    assert sum(curve.values()) == pytest.approx(0.625)


def test_forecast_websocket_is_bounded_by_timeout():
    async def slow(_env):
        await asyncio.sleep(0.1)
        return []

    with patch.object(shadow.opt, "_forecast_entries", side_effect=slow), pytest.raises(TimeoutError):
        shadow.fetch_forecast_entries_timed({}, timeout=0.001)


def test_incomplete_plane_group_refuses_to_capture(entries):
    day = datetime.date(2026, 11, 8)
    with pytest.raises(RuntimeError):
        shadow.fetch_forecast_solar_curve({}, day, entries_fn=lambda _env: entries[:1])


def test_missing_live_group_refuses_fallback_instead_of_all_entries():
    with (
        patch.object(shadow.opt, "load_forecast_group", return_value=None),
        patch.object(shadow.opt, "get_hourly_solar_forecast") as forecast,
    ):
        with pytest.raises(RuntimeError):
            shadow.fetch_forecast_solar_curve({}, datetime.date(2026, 11, 8))
        forecast.assert_not_called()


def test_openmeteo_timestamp_is_end_of_preceding_hour():
    day = datetime.date(2026, 11, 8)
    slots = shadow.operating_slots(day)
    readings = [0.0] * len(slots)
    readings[5] = 730.0
    data = {
        "hourly": {
            "time": [(x + datetime.timedelta(hours=1)).isoformat() for x in slots],
            "shortwave_radiation": readings,
        }
    }
    curve = shadow.parse_openmeteo(data, day)
    assert curve[slots[5].isoformat()] == 0.73
    assert curve[slots[6].isoformat()] == 0.0


def test_dst_operating_window_keeps_elapsed_hour_count():
    # On 25 Oct 2026 the UK clock repeats 01:00; UTC slots preserve both hours.
    slots = shadow.operating_slots(datetime.date(2026, 10, 24))
    assert len(slots) == 25
    assert len(set(slots)) == 25


def test_openmeteo_ghi_parses_utc_energy_per_hour_and_rejects_missing():
    day = datetime.date(2026, 11, 8)
    slots = shadow.operating_slots(day)
    data = {
        "hourly": {
            "time": [(x + datetime.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M") for x in slots],
            "shortwave_radiation": [1000.0] * len(slots),
        }
    }
    ghi = shadow.parse_openmeteo(data, day)
    assert list(ghi) == [x.isoformat() for x in slots]
    assert sum(ghi.values()) == 24.0
    data["hourly"]["shortwave_radiation"].pop()
    with pytest.raises(ValueError):
        shadow.parse_openmeteo(data, day)


def test_operating_day_capture_keeps_fit_warmup_and_is_idempotent(tmp_path):
    day = datetime.date(2026, 11, 8)
    rows = []
    first = shadow.capture_day(
        day,
        {"HA_URL": "http://example.invalid", "HA_TOKEN": "dummy"},
        captures=rows,
        scores=[],
        openmeteo_fn=lambda _day: {x.isoformat(): 0.1 for x in shadow.operating_slots(_day)},
        solar_fn=lambda _env, _day: {x.isoformat(): 0.2 for x in shadow.operating_slots(_day)},
    )
    assert first["fit_days"] == 0
    assert first["openmeteo_pv_curve_json"] == "{}"
    assert "FIT_WARMUP" in first["notes"]
    assert (
        shadow.capture_day(day, {}, captures=[first], scores=[], openmeteo_fn=lambda _day: {}, solar_fn=lambda *_: {})
        is None
    )


def test_capture_freezes_actual_planner_calibration_and_raw_curve(tmp_path):
    day = datetime.date(2026, 11, 8)
    with patch.object(shadow.opt, "solar_calibration_factor", return_value=(1.2, 4, "trial_log")):
        row = shadow.capture_day(
            day,
            {},
            captures=[],
            scores=[],
            openmeteo_fn=lambda d: {x.isoformat(): 0.1 for x in shadow.operating_slots(d)},
            solar_fn=lambda _env, d: {x.isoformat(): 0.5 for x in shadow.operating_slots(d)},
        )
        assert row is not None
        raw = __import__("json").loads(row["forecast_solar_raw_curve_json"])
        calibrated = __import__("json").loads(row["forecast_solar_curve_json"])
        assert set(raw.values()) == {0.5}
        assert set(calibrated.values()) == {0.6}
        assert row["v3_calibration_factor"] == 1.2
        assert row["forecast_group_name"] == "EW"
        assert row["forecast_group_scale"] == 1.25


def test_coordinates_use_explicit_env_or_ha_core_without_guessing():
    with (
        patch.dict(os.environ, {}, clear=True),
        patch.object(shadow.lpc, "ha_get", return_value={"latitude": 51.0, "longitude": -1.0}) as ha,
    ):
        assert shadow.forecast_coordinates({"HA_URL": "http://ha"}) == (51.0, -1.0)
        ha.assert_called_once()
    with (
        patch.dict(os.environ, {"HOME_LAT": "52", "HOME_LON": "-2"}, clear=True),
        patch.object(shadow.lpc, "ha_get") as ha,
    ):
        assert shadow.forecast_coordinates({}) == (52.0, -2.0)
        ha.assert_not_called()
    with patch.dict(os.environ, {"HOME_LAT": "52"}, clear=True), pytest.raises(ValueError):
        shadow.forecast_coordinates({})


def test_live_api_request_is_utc_and_covers_the_operating_window():
    day = datetime.date(2026, 11, 8)
    seen = []
    slots = shadow.operating_slots(day)

    def fetch(url):
        seen.append(url)
        return {
            "hourly": {
                "time": [(x + datetime.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M") for x in slots],
                "shortwave_radiation": [200.0] * len(slots),
            }
        }

    curve = shadow.fetch_openmeteo_curve(day, lat=51.0, lon=-1.0, fetch=fetch)
    assert "timezone=UTC" in seen[0]
    assert len(curve) == 24
    assert sum(curve.values()) == pytest.approx(4.8)


def test_actual_hour_integrator_requires_full_hour_coverage():
    day = datetime.date(2026, 11, 8)
    slots = shadow.operating_slots(day)
    samples = [(slots[0] - datetime.timedelta(minutes=2), 1000.0)]
    samples.extend((slot + datetime.timedelta(minutes=m), 1000.0) for slot in slots for m in range(0, 60, 5))
    hourly, coverage, gap = shadow.integrate_actual_hourly(samples, day)
    assert coverage == 24
    assert sum(hourly.values()) == pytest.approx(24.0, abs=1e-3)
    assert gap <= 300
    broken: list[tuple[datetime.datetime, float | None]] = [
        (ts, value)
        for ts, value in samples
        if not slots[10] + datetime.timedelta(minutes=10) <= ts < slots[10] + datetime.timedelta(minutes=40)
    ]
    broken.append((slots[10] + datetime.timedelta(minutes=10), None))
    _, coverage, _ = shadow.integrate_actual_hourly(broken, day)
    assert coverage < 24


def test_history_reader_preserves_unavailable_event():
    start = datetime.datetime(2026, 11, 8, 2, tzinfo=datetime.UTC)
    raw = [
        [
            {"last_changed": start.isoformat(), "state": "0"},
            {"last_changed": (start + datetime.timedelta(hours=1)).isoformat(), "state": "unavailable"},
            {"last_changed": (start + datetime.timedelta(hours=2)).isoformat(), "state": "50"},
        ]
    ]
    with patch.object(shadow.lpc, "ha_get", return_value=raw):
        events = shadow.fetch_solar_history_events({}, "sensor.test", start, start + datetime.timedelta(hours=3))
    assert [value for _, value in events] == [0.0, None, 50.0]


def test_change_only_recorder_values_are_held_across_long_night():
    day = datetime.date(2026, 11, 8)
    start, _ = shadow.operating_bounds(day)
    events = [
        (start - datetime.timedelta(minutes=5), 0.0),
        (start + datetime.timedelta(hours=7), 1000.0),
        (start + datetime.timedelta(hours=8), 0.0),
    ]
    hourly, coverage, max_gap = shadow.integrate_actual_hourly(events, day)
    assert coverage == 24
    assert sum(hourly.values()) == pytest.approx(1.0)
    assert max_gap or 0 > 15 * 60


def test_unknown_state_breaks_the_hold_until_a_valid_recovery():
    day = datetime.date(2026, 11, 8)
    start, _ = shadow.operating_bounds(day)
    events = [
        (start - datetime.timedelta(minutes=5), 0.0),
        (start + datetime.timedelta(hours=7), 1000.0),
        (start + datetime.timedelta(hours=7, minutes=30), None),
        (start + datetime.timedelta(hours=8), 0.0),
    ]
    _, coverage, _ = shadow.integrate_actual_hourly(events, day)
    assert coverage == 23


def test_malformed_capture_row_does_not_block_future_capture(tmp_path):
    now = datetime.datetime(2026, 11, 10, 9, tzinfo=datetime.UTC)
    # TASK-54: seed the store directly. The row still needs its key columns
    # (captured_at, operating_day) plus one non-key column to land; the malformed
    # part is the operating day.
    shadow._append(
        shadow.CAPTURE_CSV,
        {"captured_at": "2026-11-09T00:00:00+00:00", "operating_day": "invalid-date", "notes": "MALFORMED_ROW"},
    )
    output = shadow.run(
        now=now,
        env={"HA_URL": "http://ha", "HA_TOKEN": "dummy"},
        openmeteo_fn=lambda d: {x.isoformat(): 0.1 for x in shadow.operating_slots(d)},
        solar_fn=lambda _e, d: {x.isoformat(): 0.2 for x in shadow.operating_slots(d)},
    )
    assert "invalid capture" in output.lower()
    assert "2026-11-11" in output
    assert len(shadow._read(shadow.CAPTURE_CSV)) == 2


def test_run_retries_transient_capture_error_and_writes_target_day():
    """#194: transient URLError/TimeoutError on capture_day recovers on retry with backoff."""
    import urllib.error

    now = datetime.datetime(2026, 11, 10, 9, tzinfo=datetime.UTC)
    attempts = []
    sleeps = []

    def flaky_openmeteo(d):
        attempts.append(d)
        if len(attempts) == 1:
            raise urllib.error.URLError(TimeoutError("The handshake operation timed out"))
        return {x.isoformat(): 0.1 for x in shadow.operating_slots(d)}

    output = shadow.run(
        now=now,
        env={"HA_URL": "http://ha", "HA_TOKEN": "dummy"},
        openmeteo_fn=flaky_openmeteo,
        solar_fn=lambda _e, d: {x.isoformat(): 0.2 for x in shadow.operating_slots(d)},
        capture_attempts=3,
        retry_backoff_s=(2.0, 5.0),
        sleep=sleeps.append,
    )
    assert len(attempts) == 2
    assert sleeps == [2.0]
    assert "2026-11-11" in output
    rows = shadow._read(shadow.CAPTURE_CSV)
    assert [r["operating_day"] for r in rows] == ["2026-11-11"]


def test_run_fails_fast_on_non_transient_capture_error():
    """#194: non-transient ValueError/RuntimeError/HTTP 403 must not retry."""
    import urllib.error

    now = datetime.datetime(2026, 11, 10, 9, tzinfo=datetime.UTC)
    calls = []
    sleeps = []

    def bad_http(_d):
        calls.append(1)
        raise urllib.error.HTTPError("https://api.open-meteo.com", 403, "Forbidden", {}, None)

    with pytest.raises(urllib.error.HTTPError):
        shadow.run(
            now=now,
            env={"HA_URL": "http://ha", "HA_TOKEN": "dummy"},
            openmeteo_fn=bad_http,
            solar_fn=lambda _e, d: {x.isoformat(): 0.2 for x in shadow.operating_slots(d)},
            capture_attempts=3,
            retry_backoff_s=(2.0, 5.0),
            sleep=sleeps.append,
        )
    assert len(calls) == 1
    assert sleeps == []


def test_run_raises_after_exhausting_transient_retries():
    """#194: exhausted transient retries raise so shadow_forecast exits non-zero."""
    now = datetime.datetime(2026, 11, 10, 9, tzinfo=datetime.UTC)
    calls = []
    sleeps = []

    def always_timeout(_d):
        calls.append(1)
        raise TimeoutError("handshake timed out")

    with pytest.raises(TimeoutError):
        shadow.run(
            now=now,
            env={"HA_URL": "http://ha", "HA_TOKEN": "dummy"},
            openmeteo_fn=always_timeout,
            solar_fn=lambda _e, d: {x.isoformat(): 0.2 for x in shadow.operating_slots(d)},
            capture_attempts=3,
            retry_backoff_s=(2.0, 5.0),
            sleep=sleeps.append,
        )
    assert len(calls) == 3
    assert sleeps == [2.0, 5.0]
