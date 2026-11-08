#!/usr/bin/env python3
"""Offline tests for read-only live-forecast shadow comparison."""
import asyncio
import datetime
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import forecast_live_shadow as shadow


class ForecastWindow(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(shadow.opt, 'load_forecast_group', return_value=(
            'EW', {'cap_w': 3600.0, 'forecast_scale': 1.25, 'entries': ['east', 'west']}))
        patcher.start()
        self.addCleanup(patcher.stop)
        stamp = '2026-11-08T07:00:00+00:00'
        self.entries = [('east', {'wh_period': {stamp: 200}}),
                        ('west', {'wh_period': {stamp: 300}})]

    def test_operating_hours_are_local_02_to_next_day_02_as_utc_slots(self):
        day = datetime.date(2026, 11, 8)
        slots = shadow.operating_slots(day)
        start = datetime.datetime(2026, 11, 8, 2, tzinfo=ZoneInfo('Europe/London'))
        end = datetime.datetime(2026, 11, 9, 2, tzinfo=ZoneInfo('Europe/London'))
        self.assertEqual(len(slots), 24)
        self.assertEqual(slots[0], start.astimezone(datetime.timezone.utc))
        self.assertEqual(slots[-1] + datetime.timedelta(hours=1), end.astimezone(datetime.timezone.utc))

    def test_incumbent_curve_uses_live_forecast_group_file_and_restores_module_config(self):
        day = datetime.date(2026, 11, 8)
        original = shadow.opt.FORECAST_GROUPS_JSON
        seen = []
        def fake_forecast(_env, day):
            seen.append(shadow.opt.FORECAST_GROUPS_JSON)
            return {h: 0.1 for h in range(24)}
        with patch.object(shadow.opt, 'get_hourly_solar_forecast', side_effect=fake_forecast):
            curve = shadow.fetch_forecast_solar_curve({}, day, entries_fn=lambda _env: self.entries)
        self.assertEqual(seen, [shadow.LIVE_FORECAST_GROUPS_JSON] * 2)
        self.assertEqual(shadow.opt.FORECAST_GROUPS_JSON, original)
        self.assertEqual(len(curve), 24)
        self.assertAlmostEqual(sum(curve.values()), 2.4)

    def test_incumbent_omitted_hours_match_planner_zero_default_without_fabricating_empty_day(self):
        day = datetime.date(2026, 11, 8)
        def daylight_only(env, day):
            if day == datetime.date(2026, 11, 8):
                return {hour: 0.2 for hour in range(7, 17)}
            return {}
        with patch.object(shadow.opt, 'get_hourly_solar_forecast', side_effect=daylight_only):
            curve = shadow.fetch_forecast_solar_curve({}, day, entries_fn=lambda _env: self.entries)
        self.assertEqual(len(curve), 24)
        self.assertAlmostEqual(sum(curve.values()), 2.0)
        self.assertEqual(sum(value == 0.0 for value in curve.values()), 14)
        with patch.object(shadow.opt, 'get_hourly_solar_forecast', return_value={}):
            self.assertEqual(shadow.fetch_forecast_solar_curve({}, day, entries_fn=lambda _env: self.entries), {})

    def test_one_forecast_snapshot_feeds_both_days_and_restores_fetcher(self):
        day = datetime.date(2026, 11, 8)
        original = shadow.opt.fetch_forecast_entries
        calls = []
        def entries(_env):
            calls.append(1)
            return self.entries
        curve = shadow.fetch_forecast_solar_curve({}, day, entries_fn=entries)
        self.assertEqual(len(calls), 1)
        self.assertIs(shadow.opt.fetch_forecast_entries, original)
        self.assertEqual(len(curve), 24)
        self.assertAlmostEqual(sum(curve.values()), 0.625)

    def test_forecast_websocket_is_bounded_by_timeout(self):
        async def slow(_env):
            await asyncio.sleep(0.1)
            return []
        with patch.object(shadow.opt, '_forecast_entries', side_effect=slow):
            with self.assertRaises(TimeoutError):
                shadow.fetch_forecast_entries_timed({}, timeout=0.001)

    def test_incomplete_plane_group_refuses_to_capture(self):
        day = datetime.date(2026, 11, 8)
        with self.assertRaises(RuntimeError):
            shadow.fetch_forecast_solar_curve({}, day, entries_fn=lambda _env: self.entries[:1])

    def test_missing_live_group_refuses_fallback_instead_of_all_entries(self):
        with patch.object(shadow.opt, 'load_forecast_group', return_value=None), \
             patch.object(shadow.opt, 'get_hourly_solar_forecast') as forecast:
            with self.assertRaises(RuntimeError):
                shadow.fetch_forecast_solar_curve({}, datetime.date(2026, 11, 8))
            forecast.assert_not_called()

    def test_openmeteo_timestamp_is_end_of_preceding_hour(self):
        day = datetime.date(2026, 11, 8)
        slots = shadow.operating_slots(day)
        readings = [0.0] * len(slots)
        readings[5] = 730.0
        data = {'hourly': {'time': [(x + datetime.timedelta(hours=1)).isoformat() for x in slots],
                           'shortwave_radiation': readings}}
        curve = shadow.parse_openmeteo(data, day)
        self.assertEqual(curve[slots[5].isoformat()], 0.73)
        self.assertEqual(curve[slots[6].isoformat()], 0.0)

    def test_dst_operating_window_keeps_elapsed_hour_count(self):
        # On 25 Oct 2026 the UK clock repeats 01:00; UTC slots preserve both hours.
        slots = shadow.operating_slots(datetime.date(2026, 10, 24))
        self.assertEqual(len(slots), 25)
        self.assertEqual(len(set(slots)), 25)

    def test_openmeteo_ghi_parses_utc_energy_per_hour_and_rejects_missing(self):
        day = datetime.date(2026, 11, 8)
        slots = shadow.operating_slots(day)
        data = {'hourly': {'time': [(x + datetime.timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M') for x in slots],
                           'shortwave_radiation': [1000.0] * len(slots)}}
        ghi = shadow.parse_openmeteo(data, day)
        self.assertEqual(list(ghi), [x.isoformat() for x in slots])
        self.assertEqual(sum(ghi.values()), 24.0)
        data['hourly']['shortwave_radiation'].pop()
        with self.assertRaises(ValueError):
            shadow.parse_openmeteo(data, day)


class CandidateModel(unittest.TestCase):
    def setUp(self):
        group = patch.object(shadow.opt, 'load_forecast_group', return_value=(
            'EW', {'cap_w': 3600.0, 'forecast_scale': 1.25, 'entries': ['east', 'west']}))
        factor = patch.object(shadow.opt, 'solar_calibration_factor',
                              return_value=(1.0, 0, 'insufficient_days'))
        group.start()
        factor.start()
        self.addCleanup(group.stop)
        self.addCleanup(factor.stop)

    def test_fit_uses_only_prior_valid_days_last_ten_and_minimum_five(self):
        rows = [{'operating_day': f'2026-10-{d:02d}', 'model_version': shadow.MODEL_VERSION,
                 'openmeteo_valid': '1',
                 'ghi_kwh_m2': str(d), 'actual_kwh': str(2*d)} for d in range(1, 13)]
        for r in rows:
            r['openmeteo_valid'] = 'true'
        k, n = shadow.fit_productivity(rows, datetime.date(2026, 10, 13))
        self.assertEqual(n, 10)
        self.assertEqual(k, 2.0)
        k, n = shadow.fit_productivity(rows[:4], datetime.date(2026, 10, 13))
        self.assertIsNone(k)
        self.assertEqual(n, 4)

    def test_operating_day_capture_keeps_fit_warmup_and_is_idempotent(self):
        day = datetime.date(2026, 11, 8)
        rows = []
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'capture.csv'
            first = shadow.capture_day(day, {'HA_URL': 'http://example.invalid', 'HA_TOKEN': 'dummy'},
                                       captures=rows, scores=[],
                                       openmeteo_fn=lambda _day: {x.isoformat(): 0.1 for x in shadow.operating_slots(_day)},
                                       solar_fn=lambda _env, _day: {x.isoformat(): 0.2 for x in shadow.operating_slots(_day)},
                                       capture_path=str(path))
            self.assertEqual(first['fit_days'], 0)
            self.assertEqual(first['openmeteo_pv_curve_json'], '{}')
            self.assertIn('FIT_WARMUP', first['notes'])
            self.assertIsNone(shadow.capture_day(day, {}, captures=[first], scores=[],
                                                 openmeteo_fn=lambda _day: {},
                                                 solar_fn=lambda *_: {}, capture_path=str(path)))

    def test_capture_freezes_actual_planner_calibration_and_raw_curve(self):
        day = datetime.date(2026, 11, 8)
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(shadow.opt, 'solar_calibration_factor', return_value=(1.2, 4, 'trial_log')):
            row = shadow.capture_day(day, {}, captures=[], scores=[],
                                     openmeteo_fn=lambda d: {x.isoformat(): 0.1 for x in shadow.operating_slots(d)},
                                     solar_fn=lambda _env, d: {x.isoformat(): 0.5 for x in shadow.operating_slots(d)},
                                     capture_path=str(pathlib.Path(tmp) / 'cap.csv'))
        assert row is not None
        raw = __import__('json').loads(row['forecast_solar_raw_curve_json'])
        calibrated = __import__('json').loads(row['forecast_solar_curve_json'])
        self.assertEqual(set(raw.values()), {0.5})
        self.assertEqual(set(calibrated.values()), {0.6})
        self.assertEqual(row['v3_calibration_factor'], 1.2)
        self.assertEqual(row['forecast_group_name'], 'EW')
        self.assertEqual(row['forecast_group_scale'], 1.25)

    def test_coordinates_use_explicit_env_or_ha_core_without_guessing(self):
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(shadow.lpc, 'ha_get', return_value={'latitude': 51.0, 'longitude': -1.0}) as ha:
            self.assertEqual(shadow.forecast_coordinates({'HA_URL': 'http://ha'}), (51.0, -1.0))
            ha.assert_called_once()
        with patch.dict(os.environ, {'HOME_LAT': '52', 'HOME_LON': '-2'}, clear=True), \
             patch.object(shadow.lpc, 'ha_get') as ha:
            self.assertEqual(shadow.forecast_coordinates({}), (52.0, -2.0))
            ha.assert_not_called()
        with patch.dict(os.environ, {'HOME_LAT': '52'}, clear=True):
            with self.assertRaises(ValueError):
                shadow.forecast_coordinates({})

    def test_live_api_request_is_utc_and_covers_the_operating_window(self):
        day = datetime.date(2026, 11, 8)
        seen = []
        slots = shadow.operating_slots(day)
        def fetch(url):
            seen.append(url)
            return {'hourly': {'time': [(x + datetime.timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M') for x in slots],
                               'shortwave_radiation': [200.0] * len(slots)}}
        curve = shadow.fetch_openmeteo_curve(day, lat=51.0, lon=-1.0, fetch=fetch)
        self.assertIn('timezone=UTC', seen[0])
        self.assertEqual(len(curve), 24)
        self.assertAlmostEqual(sum(curve.values()), 4.8)

    def test_actual_hour_integrator_requires_full_hour_coverage(self):
        day = datetime.date(2026, 11, 8)
        slots = shadow.operating_slots(day)
        samples = [(slots[0] - datetime.timedelta(minutes=2), 1000.0)]
        samples.extend((slot + datetime.timedelta(minutes=m), 1000.0)
                       for slot in slots for m in range(0, 60, 5))
        hourly, coverage, gap = shadow.integrate_actual_hourly(samples, day)
        self.assertEqual(coverage, 24)
        self.assertAlmostEqual(sum(hourly.values()), 24.0, places=3)
        self.assertLessEqual(gap, 300)
        broken: list[tuple[datetime.datetime, float | None]] = [(ts, value) for ts, value in samples
                  if not slots[10] + datetime.timedelta(minutes=10) <= ts < slots[10] + datetime.timedelta(minutes=40)]
        broken.append((slots[10] + datetime.timedelta(minutes=10), None))
        _, coverage, _ = shadow.integrate_actual_hourly(broken, day)
        self.assertLess(coverage, 24)

    def test_history_reader_preserves_unavailable_event(self):
        start = datetime.datetime(2026, 11, 8, 2, tzinfo=datetime.timezone.utc)
        raw = [[{'last_changed': start.isoformat(), 'state': '0'},
                {'last_changed': (start + datetime.timedelta(hours=1)).isoformat(), 'state': 'unavailable'},
                {'last_changed': (start + datetime.timedelta(hours=2)).isoformat(), 'state': '50'}]]
        with patch.object(shadow.lpc, 'ha_get', return_value=raw):
            events = shadow.fetch_solar_history_events({}, 'sensor.test', start,
                                                      start + datetime.timedelta(hours=3))
        self.assertEqual([value for _, value in events], [0.0, None, 50.0])

    def test_change_only_recorder_values_are_held_across_long_night(self):
        day = datetime.date(2026, 11, 8)
        start, _ = shadow.operating_bounds(day)
        events = [(start - datetime.timedelta(minutes=5), 0.0),
                  (start + datetime.timedelta(hours=7), 1000.0),
                  (start + datetime.timedelta(hours=8), 0.0)]
        hourly, coverage, max_gap = shadow.integrate_actual_hourly(events, day)
        self.assertEqual(coverage, 24)
        self.assertAlmostEqual(sum(hourly.values()), 1.0)
        self.assertGreater(max_gap or 0, 15 * 60)

    def test_unknown_state_breaks_the_hold_until_a_valid_recovery(self):
        day = datetime.date(2026, 11, 8)
        start, _ = shadow.operating_bounds(day)
        events = [(start - datetime.timedelta(minutes=5), 0.0),
                  (start + datetime.timedelta(hours=7), 1000.0),
                  (start + datetime.timedelta(hours=7, minutes=30), None),
                  (start + datetime.timedelta(hours=8), 0.0)]
        _, coverage, _ = shadow.integrate_actual_hourly(events, day)
        self.assertEqual(coverage, 23)

    def test_prior_fit_uses_rolling_last_ten_valid_operating_days(self):
        rows = [{'operating_day': f'2026-10-{d:02d}', 'model_version': shadow.MODEL_VERSION,
                 'openmeteo_valid': 'true',
                 'ghi_kwh_m2': str(d), 'actual_kwh': str(d * k)}
                for d, k in zip(range(1, 13), range(1, 13))]
        k, n = shadow.fit_productivity(rows, datetime.date(2026, 10, 13))
        self.assertEqual(n, 10)
        self.assertEqual(k, 7.5)

    def test_score_day_pairs_both_forecasts_with_same_measured_hourly_curve(self):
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
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'score.csv'
            result = shadow.score_day(day, {'HA_URL': 'http://example.invalid', 'HA_TOKEN': 'dummy'},
                                      captures=[capture], scores=[], history_fn=lambda *_args: samples,
                                      score_path=str(path))
        self.assertEqual(result['actual_kwh'], 24.0)
        self.assertEqual(result['forecast_solar_kwh'], 12.0)
        self.assertEqual(result['openmeteo_kwh'], 19.2)
        self.assertEqual(result['forecast_solar_error_pct'], -50.0)
        self.assertEqual(result['openmeteo_error_pct'], -20.0)
        self.assertEqual(result['openmeteo_valid'], 'true')

    def test_partial_ghi_curve_cannot_train_the_candidate(self):
        day = datetime.date(2026, 11, 8)
        slots = shadow.operating_slots(day)
        stamps = [x.isoformat() for x in slots]
        capture = {'operating_day': day.isoformat(), 'model_version': shadow.MODEL_VERSION,
                   'forecast_solar_curve_json': __import__('json').dumps(dict.fromkeys(stamps, 0.2)),
                   'ghi_curve_json': __import__('json').dumps(dict.fromkeys(stamps[:-1], 0.1)),
                   'openmeteo_pv_curve_json': '{}', 'ghi_kwh_m2': 2.3,
                   'k_used': '', 'fit_days': 0}
        start, _ = shadow.operating_bounds(day)
        events = [(start - datetime.timedelta(minutes=2), 0.0),
                  (start + datetime.timedelta(hours=7), 1000.0),
                  (start + datetime.timedelta(hours=8), 0.0)]
        with tempfile.TemporaryDirectory() as tmp:
            result = shadow.score_day(day, {}, captures=[capture], scores=[], history_fn=lambda *_: events,
                                      score_path=str(pathlib.Path(tmp) / 'score.csv'))
        assert result is not None
        self.assertEqual(result['openmeteo_valid'], 'false')
        self.assertIn('GHI_HOURLY_GAP', result['notes'])

    def test_score_day_marks_missing_actual_coverage_invalid_for_fit(self):
        day = datetime.date(2026, 11, 8)
        slots = shadow.operating_slots(day)
        stamps = [x.isoformat() for x in slots]
        capture = {'operating_day': day.isoformat(), 'model_version': shadow.MODEL_VERSION,
                   'forecast_solar_curve_json': '{}',
                   'ghi_curve_json': __import__('json').dumps(dict.fromkeys(stamps, 0.1)),
                   'openmeteo_pv_curve_json': '{}', 'ghi_kwh_m2': 2.4,
                   'k_used': '', 'fit_days': 0}
        with tempfile.TemporaryDirectory() as tmp:
            result = shadow.score_day(day, {'HA_URL': 'http://example.invalid', 'HA_TOKEN': 'dummy'},
                                      captures=[capture], scores=[], history_fn=lambda *_args: [],
                                      score_path=str(pathlib.Path(tmp) / 'score.csv'))
        self.assertEqual(result['openmeteo_valid'], 'false')
        self.assertEqual(result['data_quality'], 'MISSING_ACTUAL')

    def test_comparison_summary_uses_only_paired_days_and_same_window(self):
        rows = [{'operating_day': f'2026-11-0{i}', 'model_version': shadow.MODEL_VERSION, 'openmeteo_valid': 'true',
                 'forecast_solar_error_pct': str(i),
                 'openmeteo_error_pct': str(-i), 'forecast_solar_hourly_mae_w': str(i * 100),
                 'openmeteo_hourly_mae_w': str(i * 50)} for i in range(1, 9)]
        rows.append({'operating_day': '2026-11-09', 'forecast_solar_error_pct': '1',
                     'openmeteo_error_pct': '', 'forecast_solar_hourly_mae_w': '100',
                     'openmeteo_hourly_mae_w': ''})
        result = shadow.comparison_summary(rows, window=7)
        self.assertEqual(result['n'], 7)
        self.assertEqual(result['v3_mae_pct'], 5.0)
        self.assertEqual(result['openmeteo_mae_pct'], 5.0)
        self.assertEqual(result['v3_hourly_mae_w'], 500.0)
        self.assertEqual(result['openmeteo_hourly_mae_w'], 250.0)

    def test_summary_omits_duplicate_days(self):
        row = {'operating_day': '2026-11-01', 'model_version': shadow.MODEL_VERSION,
               'openmeteo_valid': 'true', 'forecast_solar_error_pct': '10',
               'openmeteo_error_pct': '20', 'forecast_solar_hourly_mae_w': '100',
               'openmeteo_hourly_mae_w': '200'}
        self.assertIsNone(shadow.comparison_summary([row, dict(row)]))

    def test_candidate_uses_verified_live_ac_cap_from_forecast_group(self):
        day = datetime.date(2026, 11, 8)
        scores = [{'operating_day': f'2026-11-0{i}', 'model_version': shadow.MODEL_VERSION, 'openmeteo_valid': 'true',
                   'ghi_kwh_m2': '1', 'actual_kwh': '2'} for i in range(1, 6)]
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(shadow.opt, 'load_forecast_group',
                          return_value=('EW', {'cap_w': 1500.0, 'forecast_scale': 1.25,
                                               'entries': ['east', 'west']})):
            row = shadow.capture_day(day, {'HA_URL': 'http://ha', 'HA_TOKEN': 'token'},
                                     captures=[], scores=scores,
                                     openmeteo_fn=lambda d: {x.isoformat(): 1.0 for x in shadow.operating_slots(d)},
                                     solar_fn=lambda _e, d: {x.isoformat(): 0.5 for x in shadow.operating_slots(d)},
                                     capture_path=str(pathlib.Path(tmp) / 'cap.csv'))
        candidate = __import__('json').loads(row['openmeteo_pv_curve_json'])
        self.assertEqual(row['fit_days'], 5)
        self.assertEqual(set(candidate.values()), {1.5})

    def test_duplicate_day_does_not_count_as_multiple_valid_training_days(self):
        rows = [{'operating_day': f'2026-11-0{i}', 'model_version': shadow.MODEL_VERSION,
                 'openmeteo_valid': 'true', 'ghi_kwh_m2': '1', 'actual_kwh': '2'}
                for i in range(1, 5)]
        rows.append(dict(rows[-1]))
        k, n = shadow.fit_productivity(rows, datetime.date(2026, 11, 8))
        self.assertIsNone(k)
        self.assertLess(n, 5)

    def test_fit_excludes_rows_from_other_model_versions(self):
        rows = [{'operating_day': f'2026-11-0{i}', 'model_version': shadow.MODEL_VERSION,
                 'openmeteo_valid': 'true', 'ghi_kwh_m2': '1', 'actual_kwh': '2'}
                for i in range(1, 6)]
        rows.append({'operating_day': '2026-11-06', 'model_version': 'old',
                     'openmeteo_valid': 'true', 'ghi_kwh_m2': '1', 'actual_kwh': '100'})
        self.assertEqual(shadow.fit_productivity(rows, datetime.date(2026, 11, 8)), (2.0, 5))

    def test_run_scores_only_closed_window_and_is_idempotent(self):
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
        with tempfile.TemporaryDirectory() as tmp:
            cap = str(pathlib.Path(tmp) / 'capture.csv')
            score = str(pathlib.Path(tmp) / 'score.csv')
            shadow.capture_day(captured_day, {}, captures=[], scores=[], openmeteo_fn=ghi,
                               solar_fn=solar, capture_path=cap)
            output = shadow.run(now=now, env={'HA_URL': 'http://ha', 'HA_TOKEN': 'dummy'},
                                capture_path=cap, score_path=score, openmeteo_fn=ghi,
                                solar_fn=solar, history_fn=history)
            self.assertIn('2026-11-09', output)
            self.assertIn('2026-11-11', output)
            self.assertEqual(len(shadow._read(cap)), 2)
            self.assertEqual(len(shadow._read(score)), 1)
            self.assertEqual(shadow._read(score)[0]['actual_coverage_hours'], '24')
            shadow.run(now=now, env={'HA_URL': 'http://ha', 'HA_TOKEN': 'dummy'},
                       capture_path=cap, score_path=score, openmeteo_fn=ghi,
                       solar_fn=solar, history_fn=history)
            self.assertEqual(len(shadow._read(cap)), 2)
            self.assertEqual(len(shadow._read(score)), 1)

    def test_duplicate_captures_are_not_scored_as_one_chosen_forecast(self):
        captured_day = datetime.date(2026, 11, 9)
        now = datetime.datetime(2026, 11, 10, 9, tzinfo=datetime.timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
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
            self.assertIn('duplicate capture', output.lower())
            self.assertEqual(shadow._read(score), [])

    def test_malformed_capture_row_does_not_block_future_capture(self):
        now = datetime.datetime(2026, 11, 10, 9, tzinfo=datetime.timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            cap = str(pathlib.Path(tmp) / 'cap.csv')
            score = str(pathlib.Path(tmp) / 'score.csv')
            shadow._append(cap, shadow.CAPTURE_FIELDS, {'operating_day': 'invalid-date'})
            output = shadow.run(now=now, env={'HA_URL': 'http://ha', 'HA_TOKEN': 'dummy'},
                                capture_path=cap, score_path=score,
                                openmeteo_fn=lambda d: {x.isoformat(): 0.1 for x in shadow.operating_slots(d)},
                                solar_fn=lambda _e, d: {x.isoformat(): 0.2 for x in shadow.operating_slots(d)})
            self.assertIn('invalid capture', output.lower())
            self.assertIn('2026-11-11', output)
            self.assertEqual(len(shadow._read(cap)), 2)

    def test_run_converts_aware_time_to_london_before_selecting_completed_day(self):
        now = datetime.datetime(2026, 6, 1, 1, 30, tzinfo=datetime.timezone.utc)
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(shadow.lpc, 'default_operating_day', wraps=shadow.lpc.default_operating_day) as choose:
            shadow.run(now=now, env={'HA_URL': 'http://ha', 'HA_TOKEN': 'dummy'},
                       capture_path=str(pathlib.Path(tmp) / 'cap.csv'),
                       score_path=str(pathlib.Path(tmp) / 'score.csv'),
                       openmeteo_fn=lambda d: {x.isoformat(): 0.1 for x in shadow.operating_slots(d)},
                       solar_fn=lambda _e, d: {x.isoformat(): 0.2 for x in shadow.operating_slots(d)})
        self.assertEqual(choose.call_args.args[0].hour, 2)
        self.assertEqual(choose.call_args.args[0].tzinfo, shadow.LOCAL_TZ)

    def test_target_day_never_trains_its_own_factor(self):
        rows = [{'operating_day': '2026-10-12', 'model_version': shadow.MODEL_VERSION, 'openmeteo_valid': 'true',
                 'ghi_kwh_m2': '1', 'actual_kwh': '2'},
                {'operating_day': '2026-10-13', 'model_version': shadow.MODEL_VERSION, 'openmeteo_valid': 'true',
                 'ghi_kwh_m2': '100', 'actual_kwh': '900'}]
        k, n = shadow.fit_productivity(rows, datetime.date(2026, 10, 13))
        self.assertEqual((k, n), (None, 1))

    def test_candidate_curve_applies_factor_and_hourly_inverter_cap(self):
        curve = {'a': 0.5, 'b': 2.0}
        self.assertEqual(shadow.candidate_pv_curve(curve, 4.0, cap_kwh=3.6),
                         {'a': 2.0, 'b': 3.6})

    def test_same_actual_curve_scores_daily_and_hourly_error(self):
        scored = shadow.compare_curves({'a': 1.0, 'b': 3.0}, {'a': 2.0, 'b': 2.0})
        self.assertEqual(scored['forecast_kwh'], 4.0)
        self.assertEqual(scored['actual_kwh'], 4.0)
        self.assertEqual(scored['error_pct'], 0.0)
        self.assertEqual(scored['hourly_mae_w'], 1000.0)


if __name__ == '__main__':
    unittest.main()
