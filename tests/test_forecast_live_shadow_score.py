#!/usr/bin/env python3
"""Live-shadow scoring: pairing both forecasts to one measured curve, the comparison
summary, and the idempotent run over closed days.

Split out of tests/test_forecast_live_shadow.py (TASK-43). The assertions are unchanged."""
import datetime
import os
import pathlib
import sys
from unittest.mock import patch

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import forecast_live_shadow as shadow  # noqa: E402


@pytest.fixture(autouse=True)
def group(monkeypatch):
    """The EW group the capture path reads: two planes, 1.25 scale, 3600 W cap."""
    monkeypatch.setattr(shadow.opt, "load_forecast_group", lambda *a, **k: (
        "EW", {"cap_w": 3600.0, "forecast_scale": 1.25, "entries": ["east", "west"]}))


@pytest.fixture(autouse=True)
def factor(monkeypatch):
    """No calibration correction unless a case asks for one."""
    monkeypatch.setattr(shadow.opt, "solar_calibration_factor",
                        lambda *a, **k: (1.0, 0, "insufficient_days"))


@pytest.fixture
def entries():
    """One forecast snapshot for both planes, as the HA service returns it."""
    stamp = "2026-11-08T07:00:00+00:00"
    return [("east", {"wh_period": {stamp: 200}}), ("west", {"wh_period": {stamp: 300}})]


def test_score_day_pairs_both_forecasts_with_same_measured_hourly_curve(tmp_path):
    day = datetime.date(2026, 11, 8)
    slots = shadow.operating_slots(day)
    stamps = [x.isoformat() for x in slots]
    capture = {'operating_day': day.isoformat(), 'model_version': shadow.MODEL_VERSION,
               'forecast_solar_curve_json': __import__('json').dumps(dict.fromkeys(stamps, 0.5)),
               'ghi_curve_json': __import__('json').dumps(dict.fromkeys(stamps, 0.1)),
               'openmeteo_pv_curve_json': __import__('json').dumps(dict.fromkeys(stamps, 0.8)),
               'ghi_kwh_m2': 2.4, 'k_used': 8.0, 'fit_days': 5}
    samples = [(slots[0] - datetime.timedelta(minutes=2), 1000.0)]
    samples.extend((slot + datetime.timedelta(minutes=m), 1000.0)
                   for slot in slots for m in range(0, 60, 5))
    tmp = str(tmp_path)
    path = pathlib.Path(tmp) / 'score.csv'
    result = shadow.score_day(day, {'HA_URL': 'http://example.invalid', 'HA_TOKEN': 'dummy'},
                              captures=[capture], scores=[], history_fn=lambda *_args: samples,
                              score_path=str(path))
    assert result['actual_kwh'] == 24.0
    assert result['forecast_solar_kwh'] == 12.0
    assert result['openmeteo_kwh'] == 19.2
    assert result['forecast_solar_error_pct'] == -50.0
    assert result['openmeteo_error_pct'] == -20.0
    assert result['openmeteo_valid'] == 'true'


def test_score_day_marks_missing_actual_coverage_invalid_for_fit(tmp_path):
    day = datetime.date(2026, 11, 8)
    slots = shadow.operating_slots(day)
    stamps = [x.isoformat() for x in slots]
    capture = {'operating_day': day.isoformat(), 'model_version': shadow.MODEL_VERSION,
               'forecast_solar_curve_json': '{}',
               'ghi_curve_json': __import__('json').dumps(dict.fromkeys(stamps, 0.1)),
               'openmeteo_pv_curve_json': '{}', 'ghi_kwh_m2': 2.4,
               'k_used': '', 'fit_days': 0}
    tmp = str(tmp_path)
    result = shadow.score_day(day, {'HA_URL': 'http://example.invalid', 'HA_TOKEN': 'dummy'},
                              captures=[capture], scores=[], history_fn=lambda *_args: [],
                              score_path=str(pathlib.Path(tmp) / 'score.csv'))
    assert result['openmeteo_valid'] == 'false'
    assert result['data_quality'] == 'MISSING_ACTUAL'


def test_comparison_summary_uses_only_paired_days_and_same_window():
    rows = [{'operating_day': f'2026-11-0{i}', 'model_version': shadow.MODEL_VERSION, 'openmeteo_valid': 'true',
             'forecast_solar_error_pct': str(i),
             'openmeteo_error_pct': str(-i), 'forecast_solar_hourly_mae_w': str(i * 100),
             'openmeteo_hourly_mae_w': str(i * 50)} for i in range(1, 9)]
    rows.append({'operating_day': '2026-11-09', 'forecast_solar_error_pct': '1',
                 'openmeteo_error_pct': '', 'forecast_solar_hourly_mae_w': '100',
                 'openmeteo_hourly_mae_w': ''})
    result = shadow.comparison_summary(rows, window=7)
    assert result['n'] == 7
    assert result['v3_mae_pct'] == 5.0
    assert result['openmeteo_mae_pct'] == 5.0
    assert result['v3_hourly_mae_w'] == 500.0
    assert result['openmeteo_hourly_mae_w'] == 250.0


def test_summary_omits_duplicate_days():
    row = {'operating_day': '2026-11-01', 'model_version': shadow.MODEL_VERSION,
           'openmeteo_valid': 'true', 'forecast_solar_error_pct': '10',
           'openmeteo_error_pct': '20', 'forecast_solar_hourly_mae_w': '100',
           'openmeteo_hourly_mae_w': '200'}
    assert shadow.comparison_summary([row, dict(row)]) is None


def test_run_scores_only_closed_window_and_is_idempotent(tmp_path):
    captured_day = datetime.date(2026, 11, 9)
    now = datetime.datetime(2026, 11, 10, 9, tzinfo=datetime.timezone.utc)
    def ghi(day):
        return {x.isoformat(): 0.1 for x in shadow.operating_slots(day)}
    def solar(_env, day):
        return {x.isoformat(): 0.2 for x in shadow.operating_slots(day)}
    def history(_env, _entity, _start, _end):
        start, _ = shadow.operating_bounds(captured_day)
        return [(start - datetime.timedelta(minutes=2), 0.0),
                (start + datetime.timedelta(hours=7), 1000.0),
                (start + datetime.timedelta(hours=8), 0.0)]
    tmp = str(tmp_path)
    cap = str(pathlib.Path(tmp) / 'capture.csv')
    score = str(pathlib.Path(tmp) / 'score.csv')
    shadow.capture_day(captured_day, {}, captures=[], scores=[], openmeteo_fn=ghi,
                       solar_fn=solar, capture_path=cap)
    output = shadow.run(now=now, env={'HA_URL': 'http://ha', 'HA_TOKEN': 'dummy'},
                        capture_path=cap, score_path=score, openmeteo_fn=ghi,
                        solar_fn=solar, history_fn=history)
    assert '2026-11-09' in output
    assert '2026-11-11' in output
    assert len(shadow._read(cap)) == 2
    assert len(shadow._read(score)) == 1
    assert shadow._read(score)[0]['actual_coverage_hours'] == '24'
    shadow.run(now=now, env={'HA_URL': 'http://ha', 'HA_TOKEN': 'dummy'},
               capture_path=cap, score_path=score, openmeteo_fn=ghi,
               solar_fn=solar, history_fn=history)
    assert len(shadow._read(cap)) == 2
    assert len(shadow._read(score)) == 1


def test_duplicate_captures_are_not_scored_as_one_chosen_forecast(tmp_path):
    captured_day = datetime.date(2026, 11, 9)
    now = datetime.datetime(2026, 11, 10, 9, tzinfo=datetime.timezone.utc)
    tmp = str(tmp_path)
    cap = str(pathlib.Path(tmp) / 'cap.csv')
    score = str(pathlib.Path(tmp) / 'score.csv')
    row = shadow.capture_day(captured_day, {}, captures=[], scores=[],
                             openmeteo_fn=lambda d: {x.isoformat(): 0.1 for x in shadow.operating_slots(d)},
                             solar_fn=lambda _e, d: {x.isoformat(): 0.2 for x in shadow.operating_slots(d)},
                             capture_path=cap)
    assert row is not None
    shadow._append(cap, shadow.CAPTURE_FIELDS, row)
    output = shadow.run(now=now, env={'HA_URL': 'http://ha', 'HA_TOKEN': 'dummy'},
                        capture_path=cap, score_path=score,
                        openmeteo_fn=lambda d: {x.isoformat(): 0.1 for x in shadow.operating_slots(d)},
                        solar_fn=lambda _e, d: {x.isoformat(): 0.2 for x in shadow.operating_slots(d)},
                        history_fn=lambda *_args: [])
    assert 'duplicate capture' in output.lower()
    assert shadow._read(score) == []


def test_run_converts_aware_time_to_london_before_selecting_completed_day(tmp_path):
    now = datetime.datetime(2026, 6, 1, 1, 30, tzinfo=datetime.timezone.utc)
    tmp = str(tmp_path)
    with patch.object(shadow.lpc, 'default_operating_day', wraps=shadow.lpc.default_operating_day) as choose:
        shadow.run(now=now, env={'HA_URL': 'http://ha', 'HA_TOKEN': 'dummy'},
                   capture_path=str(pathlib.Path(tmp) / 'cap.csv'),
                   score_path=str(pathlib.Path(tmp) / 'score.csv'),
                   openmeteo_fn=lambda d: {x.isoformat(): 0.1 for x in shadow.operating_slots(d)},
                   solar_fn=lambda _e, d: {x.isoformat(): 0.2 for x in shadow.operating_slots(d)})
        assert choose.call_args.args[0].hour == 2
        assert choose.call_args.args[0].tzinfo == shadow.LOCAL_TZ


def test_same_actual_curve_scores_daily_and_hourly_error():
    scored = shadow.compare_curves({'a': 1.0, 'b': 3.0}, {'a': 2.0, 'b': 2.0})
    assert scored['forecast_kwh'] == 4.0
    assert scored['actual_kwh'] == 4.0
    assert scored['error_pct'] == 0.0
    assert scored['hourly_mae_w'] == 1000.0
