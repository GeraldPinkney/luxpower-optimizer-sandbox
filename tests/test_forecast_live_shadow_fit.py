#!/usr/bin/env python3
"""Live-shadow fit: which days may train the candidate model, and the curve it produces.

Split out of tests/test_forecast_live_shadow.py (TASK-43). The assertions are unchanged."""

import datetime
from unittest.mock import patch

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


def test_fit_uses_only_prior_valid_days_last_ten_and_minimum_five():
    rows = [
        {
            "operating_day": f"2026-10-{d:02d}",
            "model_version": shadow.MODEL_VERSION,
            "openmeteo_valid": "1",
            "ghi_kwh_m2": str(d),
            "actual_kwh": str(2 * d),
        }
        for d in range(1, 13)
    ]
    for r in rows:
        r["openmeteo_valid"] = "true"
    k, n = shadow.fit_productivity(rows, datetime.date(2026, 10, 13))
    assert n == 10
    assert k == 2.0
    k, n = shadow.fit_productivity(rows[:4], datetime.date(2026, 10, 13))
    assert k is None
    assert n == 4


def test_prior_fit_uses_rolling_last_ten_valid_operating_days():
    rows = [
        {
            "operating_day": f"2026-10-{d:02d}",
            "model_version": shadow.MODEL_VERSION,
            "openmeteo_valid": "true",
            "ghi_kwh_m2": str(d),
            "actual_kwh": str(d * k),
        }
        for d, k in zip(range(1, 13), range(1, 13), strict=True)
    ]
    k, n = shadow.fit_productivity(rows, datetime.date(2026, 10, 13))
    assert n == 10
    assert k == 7.5


def test_partial_ghi_curve_cannot_train_the_candidate(tmp_path):
    day = datetime.date(2026, 11, 8)
    slots = shadow.operating_slots(day)
    stamps = [x.isoformat() for x in slots]
    capture = {
        "operating_day": day.isoformat(),
        "model_version": shadow.MODEL_VERSION,
        "forecast_solar_curve_json": __import__("json").dumps(dict.fromkeys(stamps, 0.2)),
        "ghi_curve_json": __import__("json").dumps(dict.fromkeys(stamps[:-1], 0.1)),
        "openmeteo_pv_curve_json": "{}",
        "ghi_kwh_m2": 2.3,
        "k_used": "",
        "fit_days": 0,
    }
    start, _ = shadow.operating_bounds(day)
    events = [
        (start - datetime.timedelta(minutes=2), 0.0),
        (start + datetime.timedelta(hours=7), 1000.0),
        (start + datetime.timedelta(hours=8), 0.0),
    ]
    result = shadow.score_day(day, {}, captures=[capture], scores=[], history_fn=lambda *_: events)
    assert result is not None
    assert result["openmeteo_valid"] == "false"
    assert "GHI_HOURLY_GAP" in result["notes"]


def test_candidate_uses_verified_live_ac_cap_from_forecast_group(tmp_path):
    day = datetime.date(2026, 11, 8)
    scores = [
        {
            "operating_day": f"2026-11-0{i}",
            "model_version": shadow.MODEL_VERSION,
            "openmeteo_valid": "true",
            "ghi_kwh_m2": "1",
            "actual_kwh": "2",
        }
        for i in range(1, 6)
    ]
    with patch.object(
        shadow.opt,
        "load_forecast_group",
        return_value=("EW", {"cap_w": 1500.0, "forecast_scale": 1.25, "entries": ["east", "west"]}),
    ):
        row = shadow.capture_day(
            day,
            {"HA_URL": "http://ha", "HA_TOKEN": "token"},
            captures=[],
            scores=scores,
            openmeteo_fn=lambda d: {x.isoformat(): 1.0 for x in shadow.operating_slots(d)},
            solar_fn=lambda _e, d: {x.isoformat(): 0.5 for x in shadow.operating_slots(d)},
        )
        candidate = __import__("json").loads(row["openmeteo_pv_curve_json"])
        assert row["fit_days"] == 5
        assert set(candidate.values()) == {1.5}


def test_duplicate_day_does_not_count_as_multiple_valid_training_days():
    rows = [
        {
            "operating_day": f"2026-11-0{i}",
            "model_version": shadow.MODEL_VERSION,
            "openmeteo_valid": "true",
            "ghi_kwh_m2": "1",
            "actual_kwh": "2",
        }
        for i in range(1, 5)
    ]
    rows.append(dict(rows[-1]))
    k, n = shadow.fit_productivity(rows, datetime.date(2026, 11, 8))
    assert k is None
    assert n < 5


def test_fit_excludes_rows_from_other_model_versions():
    rows = [
        {
            "operating_day": f"2026-11-0{i}",
            "model_version": shadow.MODEL_VERSION,
            "openmeteo_valid": "true",
            "ghi_kwh_m2": "1",
            "actual_kwh": "2",
        }
        for i in range(1, 6)
    ]
    rows.append(
        {
            "operating_day": "2026-11-06",
            "model_version": "old",
            "openmeteo_valid": "true",
            "ghi_kwh_m2": "1",
            "actual_kwh": "100",
        }
    )
    assert shadow.fit_productivity(rows, datetime.date(2026, 11, 8)) == (2.0, 5)


def test_target_day_never_trains_its_own_factor():
    rows = [
        {
            "operating_day": "2026-10-12",
            "model_version": shadow.MODEL_VERSION,
            "openmeteo_valid": "true",
            "ghi_kwh_m2": "1",
            "actual_kwh": "2",
        },
        {
            "operating_day": "2026-10-13",
            "model_version": shadow.MODEL_VERSION,
            "openmeteo_valid": "true",
            "ghi_kwh_m2": "100",
            "actual_kwh": "900",
        },
    ]
    k, n = shadow.fit_productivity(rows, datetime.date(2026, 10, 13))
    assert (k, n) == (None, 1)


def test_candidate_curve_applies_factor_and_hourly_inverter_cap():
    curve = {"a": 0.5, "b": 2.0}
    assert shadow.candidate_pv_curve(curve, 4.0, cap_kwh=3.6) == {"a": 2.0, "b": 3.6}
