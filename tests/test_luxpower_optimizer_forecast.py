#!/usr/bin/env python3
"""Verification suite for the Stage 1 forecast and load-model fixes.

Covers the defects that produced the 60-point afternoon SoC error:
1. Forecast stamps filtered to the requested day (today AND tomorrow are
   returned by the service; a stalled entry returns days from the past).
2. Per-hour values accumulated across entries, never overwritten, so the last
   entry processed cannot discard the live one.
3. wh_period (integrated Wh) used in preference to watts.
4. Calibration factor: parser-version gating, median, clamping, minimum days.
5. Load profile is time-weighted energy, not median instantaneous power.

Converted to pytest (TASK-43). The assertions are unchanged. Two things were wrong in
the harness and are fixed here:

  * `sys.path.insert(0, "/opt/data/scripts")` imported the *deployment* module, so in a
    worktree this suite verified the live code rather than the checkout under test. It
    now imports from this file's own root.
  * the group config was pointed at a temp path in `__main__` only, so the module-level
    state depended on how the file was started. It is an autouse fixture now.
"""

import datetime

import pytest

from luxpower import common as lpc  # noqa: E402
from luxpower import db as ldb  # noqa: E402
from luxpower import optimizer as lpo  # noqa: E402

pytestmark = pytest.mark.usefixtures("isolated_state")

TODAY = datetime.datetime.now().astimezone().date()
TOMORROW = TODAY + datetime.timedelta(days=1)
STALE_DAY = TODAY - datetime.timedelta(days=4)


def stamp(day, hour, offset="+01:00"):
    return f"{day.isoformat()}T{hour:02d}:00:00{offset}"


def fake_entries(entries):
    """Replace the HA fetch with canned per-entry responses."""
    return lambda ha_env: entries


@pytest.fixture(autouse=True)
def legacy_all_entries(tmp_path, monkeypatch):
    """P-46/P-65: these cases verify per-entry mechanics with synthetic entry ids.

    The group filter is a separate concern (tests/test_forecast_group_filter.py). Before
    P-65 this was done by pointing the group config at nothing, which made the planner
    sum every entry; that path no longer exists, so the group itself is stubbed to a
    permissive one (any entry id is in it, scale 1.0, no AC cap).
    """

    class _AnyEntries(list):
        def __contains__(self, entry_id):
            return True

    monkeypatch.setattr(lpo, "FORECAST_GROUPS_JSON", str(tmp_path / "no-such-groups.json"))
    monkeypatch.setattr(
        lpo,
        "load_forecast_group",
        lambda *a, **k: ("EW", {"entries": _AnyEntries(["*"]), "forecast_scale": 1.0, "cap_w": None}),
    )


@pytest.fixture
def entries(monkeypatch):
    def install(pairs):
        monkeypatch.setattr(lpo, "fetch_forecast_entries", fake_entries(pairs))

    return install


@pytest.fixture
def trial_store():
    """Seed the trial log in the store for the calibration cases.

    TASK-54: the calibration reader reads the store, so a case seeds rows there
    instead of writing a CSV the reader no longer opens. `ldb.write` raises if the
    row does not land, so a case cannot silently calibrate against nothing.
    """

    def write(rows):
        for row in rows:
            ldb.write("trial", row)

    return write


# --- 1. day filtering -------------------------------------------------------------


def test_forecast_stamps_are_filtered_to_the_requested_day(entries):
    live = {
        "wh_period": {stamp(TODAY, h): 1000.0 for h in range(8, 19)},
        "watts": {stamp(TODAY, h): 1000.0 for h in range(8, 19)},
    }
    # The service returns tomorrow too - these must not leak into today's plan.
    for h in range(8, 19):
        ts = stamp(TOMORROW, h)
        live["wh_period"][ts] = 2000.0
        live["watts"][ts] = 2000.0
    entries([("liveentry01", live)])
    fc = lpo.get_hourly_solar_forecast({"HA_URL": "x", "HA_TOKEN": "y"}, day=TODAY)
    assert abs(sum(fc.values()) - 11.0) < 1e-6, (
        f"today-only total = 11 kWh (not 11 + tomorrow's 22) got {sum(fc.values())}"
    )
    assert all(v == 1.0 for v in fc.values()), "tomorrow's 2 kWh hours were excluded"


# --- 2. accumulation --------------------------------------------------------------


def test_entries_accumulate_per_hour(entries):
    a = {"wh_period": {stamp(TODAY, h): 500.0 for h in range(8, 11)}}
    b = {"wh_period": {stamp(TODAY, h): 250.0 for h in range(8, 11)}}
    entries([("entryA", a), ("entryB", b)])
    fc = lpo.get_hourly_solar_forecast({"HA_URL": "x", "HA_TOKEN": "y"}, day=TODAY)
    assert all(abs(v - 0.75) < 1e-6 for v in fc.values()), (
        f"two entries sum per hour (0.75 kWh), not last-wins (0.25) got {fc}"
    )
    assert len(fc) == 3, f"three hours present got {len(fc)}"


# --- 3. staleness -----------------------------------------------------------------


def test_a_stalled_entry_is_ignored_and_reported_stale(entries):
    stale = {"wh_period": {stamp(STALE_DAY, h): 5000.0 for h in range(8, 19)}}
    live = {"wh_period": {stamp(TODAY, h): 800.0 for h in range(8, 19)}}
    entries([("liveentry01", live), ("staleentry1", stale)])
    fc, detail = lpo.get_hourly_solar_forecast({"HA_URL": "x", "HA_TOKEN": "y"}, day=TODAY, return_detail=True)
    assert abs(sum(fc.values()) - 8.8) < 1e-6, f"stale entry contributes nothing got {sum(fc.values())}"
    assert detail["entries"]["staleentry1"]["stale"] is True, "stale entry flagged"
    assert detail["entries"]["liveentry01"]["stale"] is False, "live entry flagged fresh"
    assert detail["entries"]["staleentry1"]["stamps_used_for_day"] == 0, (
        "stale entry did not consume stamps for the day"
    )


# --- 4. wh_period over watts ------------------------------------------------------


def test_wh_period_is_preferred_over_watts(entries):
    mixed = {
        "wh_period": {stamp(TODAY, 12): 900.0},
        "watts": {stamp(TODAY, 12): 4000.0},  # would read as 4 kWh if used
    }
    entries([("entryX", mixed)])
    fc = lpo.get_hourly_solar_forecast({"HA_URL": "x", "HA_TOKEN": "y"}, day=TODAY)
    assert abs(fc[12] - 0.9) < 1e-6, f"hour 12 = 0.9 kWh from wh_period, not 4.0 from watts got {fc[12]}"


# --- 5. the recorded defect -------------------------------------------------------


def test_the_recorded_defect_plays_back_as_the_live_curve(entries):
    live = {
        "wh_period": {
            stamp(TODAY, h): wh
            for h, wh in zip(range(7, 19), [0, 38, 240, 522, 1037, 1513, 1770, 1813, 1559, 1148, 683, 281], strict=True)
        }
    }
    stale = {
        "wh_period": {
            stamp(STALE_DAY, h): wh
            for h, wh in zip(range(7, 19), [0, 160, 341, 489, 607, 975, 1553, 1481, 1402, 1022, 513, 115], strict=True)
        }
    }
    entries([("liveentry01", live), ("staleentry1", stale)])
    fc = lpo.get_hourly_solar_forecast({"HA_URL": "x", "HA_TOKEN": "y"}, day=TODAY)
    assert abs(sum(fc.values()) - 10.604) < 0.01, (
        f"planner now sees 10.60 kWh (the live curve), not 8.66 kWh (the stale one) got {round(sum(fc.values()), 3)}"
    )


def test_get_hourly_solar_forecast_defaults_day_to_london_date_during_bst(entries, monkeypatch):
    """At 23:30 UTC on 2026-07-15, Europe/London is already 2026-07-16 00:30 BST."""
    import types

    real_dt = datetime.datetime
    fixed_utc = real_dt(2026, 7, 15, 23, 30, tzinfo=datetime.UTC)

    class _FakeDateTime(real_dt):
        @classmethod
        def now(cls, tz=None):
            return fixed_utc.astimezone(tz) if tz is not None else fixed_utc.replace(tzinfo=None)

    fake_dt_mod = types.SimpleNamespace(**{k: getattr(datetime, k) for k in dir(datetime)})
    fake_dt_mod.datetime = _FakeDateTime
    monkeypatch.setattr(lpo, "datetime", fake_dt_mod)

    london_day = datetime.date(2026, 7, 16)
    entries([("liveentry01", {"wh_period": {f"{london_day.isoformat()}T12:00:00+01:00": 1500.0}})])
    fc, detail = lpo.get_hourly_solar_forecast({"HA_URL": "x", "HA_TOKEN": "y"}, return_detail=True)
    assert detail["day"] == "2026-07-16"
    assert fc[12] == pytest.approx(1.5, abs=1e-6)


# --- 6-9. calibration factor ------------------------------------------------------


def test_the_calibration_factor_is_the_median_of_usable_days(trial_store):
    write = trial_store
    write(
        [
            {
                "operating_day": "2026-10-17",
                "expected_solar_kwh": 10.0,
                "actual_solar_kwh": 13.0,
                "notes": "",
                "forecast_parser_version": 3,
            },
            {
                "operating_day": "2026-10-18",
                "expected_solar_kwh": 10.0,
                "actual_solar_kwh": 12.0,
                "notes": "",
                "forecast_parser_version": 3,
            },
            {
                "operating_day": "2026-10-19",
                "expected_solar_kwh": 10.0,
                "actual_solar_kwh": 14.0,
                "notes": "",
                "forecast_parser_version": 3,
            },
        ]
    )
    factor, days, src = lpo.solar_calibration_factor()
    assert abs(factor - 1.3) < 1e-9, f"median of 1.2/1.3/1.4 = 1.3 got {factor}"
    assert days == 3, f"3 usable days reported got {days}"


def test_parser_v1_rows_are_not_calibration_data(trial_store):
    write = trial_store
    write(
        [
            {
                "operating_day": "2026-10-13",
                "expected_solar_kwh": 4.82,
                "actual_solar_kwh": 14.105,
                "notes": "",
                "forecast_parser_version": 1,
            },
            {
                "operating_day": "2026-10-14",
                "expected_solar_kwh": 8.66,
                "actual_solar_kwh": 11.984,
                "notes": "",
                "forecast_parser_version": 1,
            },
            {
                "operating_day": "2026-10-15",
                "expected_solar_kwh": 8.66,
                "actual_solar_kwh": 10.707,
                "notes": "",
                "forecast_parser_version": 1,
            },
        ]
    )
    factor, days, src = lpo.solar_calibration_factor()
    assert factor == 1.0, f"stale-forecast rows ignored -> no correction (1.0) got {factor}"
    assert src == "insufficient_days", f"source says insufficient_days got {src}"


def test_legacy_rows_without_a_parser_column_are_ignored(trial_store):
    # The store always has the column; a legacy row is one where it is NULL, which is
    # what a row written without the key produces (the CSV had no column at all).
    write = trial_store
    write(
        [
            {"operating_day": f"2026-10-{d}", "expected_solar_kwh": 8.66, "actual_solar_kwh": 11.0, "notes": ""}
            for d in (13, 14, 15)
        ]
    )
    factor, days, src = lpo.solar_calibration_factor()
    assert factor == 1.0 and days == 0, f"missing column (legacy v1 row) -> no correction got {factor}/{days}"


def test_clamping_and_the_minimum_day_rule(trial_store):
    write = trial_store
    write(
        [
            {
                "operating_day": "2026-10-17",
                "expected_solar_kwh": 10.0,
                "actual_solar_kwh": 10.0,
                "notes": "",
                "forecast_parser_version": 3,
            }
        ]
    )
    factor, days, src = lpo.solar_calibration_factor()
    assert factor == 1.0 and days == 1, f"one day is below min_days -> 1.0 got {factor}/{days}"
    write(
        [
            {
                "operating_day": f"2026-10-{d}",
                "expected_solar_kwh": 10.0,
                "actual_solar_kwh": 100.0,
                "notes": "",
                "forecast_parser_version": 3,
            }
            for d in (17, 18, 19)
        ]
    )
    factor, _, _ = lpo.solar_calibration_factor()
    assert factor == 1.8, f"absurd ratio clamped to 1.8 got {factor}"
    write(
        [
            {
                "operating_day": f"2026-10-{d}",
                "expected_solar_kwh": 10.0,
                "actual_solar_kwh": 1.0,
                "notes": "",
                "forecast_parser_version": 3,
            }
            for d in (17, 18, 19)
        ]
    )
    factor, _, _ = lpo.solar_calibration_factor()
    assert factor == 0.6, f"absurd low ratio clamped to 0.6 got {factor}"


def test_near_zero_forecasts_are_not_calibration_data(trial_store):
    write = trial_store
    write(
        [
            {
                "operating_day": f"2026-10-{d}",
                "expected_solar_kwh": 0.2,
                "actual_solar_kwh": 9.0,
                "notes": "",
                "forecast_parser_version": 3,
            }
            for d in (17, 18, 19)
        ]
    )
    factor, days, _ = lpo.solar_calibration_factor()
    assert factor == 1.0 and days == 0, f"expected <= 0.5 kWh rows skipped got {factor}/{days}"


# --- 10-11. load profile ----------------------------------------------------------


@pytest.fixture
def load_samples():
    day = TODAY - datetime.timedelta(days=1)
    tz = datetime.datetime.now().astimezone().tzinfo
    samples = []
    # hour 12: 3000 W for 10 minutes, then 0 W for 50 minutes = 0.5 kWh
    start = datetime.datetime.combine(day, datetime.time(12, 0), tzinfo=tz)
    for minute, watts in [(0, 3000.0), (10, 0.0)]:
        samples.append(((start + datetime.timedelta(minutes=minute)).astimezone(datetime.UTC), watts))
    # hour 13: 500 W steady for the hour = 0.5 kWh
    start13 = datetime.datetime.combine(day, datetime.time(13, 0), tzinfo=tz)
    for minute in (0, 30):
        samples.append(((start13 + datetime.timedelta(minutes=minute)).astimezone(datetime.UTC), 500.0))
    samples.sort()
    return samples, start


def test_the_load_profile_is_time_weighted_energy(load_samples, monkeypatch):
    samples, _ = load_samples
    monkeypatch.setattr(lpc, "fetch_history", lambda env, entity, s, e: [(ts, v) for ts, v in samples if s <= ts <= e])
    profile = lpo.get_historical_load_profile({"HA_URL": "x", "HA_TOKEN": "y"}, days=1)
    assert abs(profile[12] - 0.5) < 1e-6, (
        f"hour 12 duty-cycled load = 0.5 kWh (median power would say 3.0 or 0.0) got {profile[12]}"
    )
    assert abs(profile[13] - 0.5) < 1e-6, f"hour 13 steady 500 W = 0.5 kWh got {profile[13]}"
    assert profile[3] == lpo.DEFAULT_HOURLY_LOAD_KWH[3], (
        f"hours with no data fall back to the default profile got {profile[3]}"
    )


def test_implausible_load_samples_are_dropped(load_samples, monkeypatch):
    _, start = load_samples
    glitch = [(start.astimezone(datetime.UTC), 40000.0)]  # 40 kW: sensor glitch
    monkeypatch.setattr(lpc, "fetch_history", lambda env, entity, s, e: glitch)
    profile = lpo.get_historical_load_profile({"HA_URL": "x", "HA_TOKEN": "y"}, days=1)
    assert profile[12] == lpo.DEFAULT_HOURLY_LOAD_KWH[12], (
        f"40 kW sample dropped, profile falls back to defaults got {profile[12]}"
    )
