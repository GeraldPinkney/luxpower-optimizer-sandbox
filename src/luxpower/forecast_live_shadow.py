#!/usr/bin/env python3
"""Read-only day-ahead comparison of the planner and live Open-Meteo forecasts.

Captures both hourly curves for the next 02:00–02:00 Europe/London operating day,
then scores them against the same HA PV history after that day closes. Open-Meteo's
PV curve uses a rolling median of the previous ten valid actual/GHI ratios; no
candidate is emitted until five prior valid days exist. This never changes the
optimizer plan or writes to the inverter.
"""

import argparse
import asyncio
import csv
import datetime as dt
import json
import math
import os
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from typing import Any
from zoneinfo import ZoneInfo

from luxpower import common as lpc
from luxpower import config as _cfg
from luxpower import optimizer as opt

LOGS = lpc.data_dir()  # env-overridable via LUXPOWER_DATA_DIR; was a private root derivation
CAPTURE_CSV = os.path.join(LOGS, "forecast_live_shadow_capture.csv")
SCORE_CSV = os.path.join(LOGS, "forecast_live_shadow_score.csv")
LOCAL_TZ = ZoneInfo("Europe/London")
MODEL_VERSION = "openmeteo-live-v2"
LIVE_FORECAST_GROUPS_JSON = _cfg.DEFAULT_FORECAST_GROUPS_FILE


def forecast_groups_path():
    """Per-plane forecast groups JSON path, resolved at call time."""
    return _cfg.forecast_groups_path(module_value=LIVE_FORECAST_GROUPS_JSON)


FIT_WINDOW = 10
FIT_MIN_DAYS = 5
MAX_SAMPLE_GAP_S = 900

CAPTURE_FIELDS = [
    "captured_at",
    "operating_day",
    "model_version",
    "forecast_parser_version",
    "code_version",
    "forecast_group_name",
    "forecast_group_scale",
    "forecast_group_cap_w",
    "forecast_group_entries_json",
    "v3_calibration_factor",
    "v3_calibration_days",
    "v3_calibration_source",
    "ghi_kwh_m2",
    "k_used",
    "fit_days",
    "ghi_curve_json",
    "openmeteo_pv_curve_json",
    "forecast_solar_raw_curve_json",
    "forecast_solar_curve_json",
    "notes",
]
SCORE_FIELDS = [
    "scored_at",
    "operating_day",
    "data_quality",
    "model_version",
    "forecast_parser_version",
    "code_version",
    "actual_kwh",
    "actual_coverage_hours",
    "max_sample_gap_seconds",
    "ghi_kwh_m2",
    "openmeteo_valid",
    "k_used",
    "fit_days",
    "forecast_group_name",
    "v3_calibration_factor",
    "v3_calibration_days",
    "v3_calibration_source",
    "forecast_solar_raw_kwh",
    "forecast_solar_raw_error_pct",
    "forecast_solar_kwh",
    "forecast_solar_error_pct",
    "forecast_solar_hourly_mae_w",
    "openmeteo_kwh",
    "openmeteo_error_pct",
    "openmeteo_hourly_mae_w",
    "notes",
]


def operating_bounds(day):
    start = dt.datetime.combine(day, dt.time(2), tzinfo=LOCAL_TZ)
    end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(2), tzinfo=LOCAL_TZ)
    return start.astimezone(dt.UTC), end.astimezone(dt.UTC)


def operating_slots(day):
    start, end = operating_bounds(day)
    slots = []
    cur = start
    while cur < end:
        slots.append(cur)
        cur += dt.timedelta(hours=1)
    return slots


def _get_json(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "LuxPower-Forecast-Shadow/1.0"})  # noqa: S310  # http/https URL from config or fixed endpoint
    with urllib.request.urlopen(req, timeout=timeout) as response:  # noqa: S310  # http/https URL from config or fixed endpoint
        return json.loads(response.read())


def forecast_coordinates(env):
    """Use configured coordinates or HA core location, never a guessed default."""
    raw_lat: Any = os.environ.get("HOME_LAT")
    raw_lon: Any = os.environ.get("HOME_LON")
    if (raw_lat is None) != (raw_lon is None):
        raise ValueError("HOME_LAT and HOME_LON must both be configured")
    if raw_lat is None:
        config = lpc.ha_get(env, "/api/config")
        raw_lat, raw_lon = config.get("latitude"), config.get("longitude")
    if raw_lat is None or raw_lon is None:
        raise ValueError("forecast location is unavailable")
    try:
        lat, lon = float(raw_lat), float(raw_lon)
    except (TypeError, ValueError) as exc:
        raise ValueError("forecast location is unavailable") from exc
    if not math.isfinite(lat) or not math.isfinite(lon) or not -90 <= lat <= 90 or not -180 <= lon <= 180:
        raise ValueError("forecast location is invalid")
    return lat, lon


def fetch_openmeteo_curve(day, lat, lon, fetch=None):
    """Fetch live GHI for every UTC hour in the target operating window."""
    fetch = fetch or _get_json
    params = urllib.parse.urlencode(
        {
            "latitude": lat,
            "longitude": lon,
            "hourly": "shortwave_radiation",
            "forecast_days": 7,
            "timezone": "UTC",
            "timeformat": "iso8601",
        }
    )
    data = fetch("https://api.open-meteo.com/v1/forecast?" + params)
    return parse_openmeteo(data, day)


def parse_openmeteo(data, day):
    hourly = data.get("hourly") or {}
    times = hourly.get("time") or []
    radiation = hourly.get("shortwave_radiation") or []
    if len(times) != len(radiation):
        raise ValueError("Open-Meteo time/radiation lengths differ")
    start, end = operating_bounds(day)
    wanted: dict[str, float | None] = {slot.isoformat(): None for slot in operating_slots(day)}
    for stamp, watts in zip(times, radiation, strict=True):
        try:
            timestamp = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=dt.UTC)
            timestamp = timestamp.astimezone(dt.UTC)
            # Open-Meteo labels each mean by the END of its preceding hour.
            slot = timestamp - dt.timedelta(hours=1)
            if slot < start or slot >= end or timestamp.minute or timestamp.second:
                continue
            value = float(watts)
            if not math.isfinite(value) or value < 0:
                raise ValueError("invalid Open-Meteo shortwave_radiation value")
            wanted[slot.isoformat()] = value / 1000.0
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid Open-Meteo hourly row: {exc}") from exc
    missing = [stamp for stamp, value in wanted.items() if value is None]
    if missing:
        raise ValueError(f"Open-Meteo forecast missing {len(missing)} operating-hour value(s)")
    return {stamp: value for stamp, value in wanted.items() if value is not None}


def fetch_forecast_entries_timed(env, timeout=30):
    """Bound the existing HA WebSocket reader without changing the planner."""

    async def fetch():
        return await asyncio.wait_for(opt._forecast_entries(env), timeout=timeout)

    return asyncio.run(fetch())


def fetch_forecast_solar_curve(env, day, entries_fn=None):
    expected_group = live_forecast_group()
    slots = operating_slots(day)
    # Forecast.Solar's current hourly parser keys by local hour, so the repeated
    # autumn DST hour cannot be represented without a source-format change.
    if len(slots) != 24:
        return {}
    entries = (entries_fn or fetch_forecast_entries_timed)(env)
    by_id = dict(entries)
    if len(by_id) != len(entries):
        raise RuntimeError("duplicate Forecast.Solar entry responses")
    for entry_id in expected_group[1]["entries"]:
        response = by_id.get(entry_id) or {}
        stamps = set((response.get("wh_period") or {}).keys()) | set((response.get("watts") or {}).keys())
        dates = set()
        for stamp in stamps:
            try:
                dates.add(lpc.local_date(stamp))
            except (TypeError, ValueError):
                continue
        if day not in dates:
            raise RuntimeError("configured Forecast.Solar plane missing target-day forecast")
    curves = {}
    old_groups_path = opt.FORECAST_GROUPS_JSON
    old_fetch = opt.fetch_forecast_entries
    opt.FORECAST_GROUPS_JSON = forecast_groups_path()
    opt.fetch_forecast_entries = lambda _env: entries
    try:
        for local_day in (day, day + dt.timedelta(days=1)):
            hourly = opt.get_hourly_solar_forecast(env, day=local_day) or {}
            for hour, kwh in hourly.items():
                local = dt.datetime.combine(local_day, dt.time(int(hour)), tzinfo=LOCAL_TZ)
                stamp = local.astimezone(dt.UTC).isoformat()
                if local_day == day and hour < 2:
                    continue
                if local_day != day and hour >= 2:
                    continue
                value = float(kwh)
                if not math.isfinite(value) or value < 0:
                    raise ValueError("invalid Forecast.Solar hourly value")
                curves[stamp] = value
    finally:
        opt.FORECAST_GROUPS_JSON = old_groups_path
        opt.fetch_forecast_entries = old_fetch
    if live_forecast_group() != expected_group:
        raise RuntimeError("live forecast group changed during capture")
    if not curves:
        return {}
    # Match the deployed planner: missing hourly values default to zero. The
    # upstream source commonly omits night hours, but an entirely empty
    # forecast stays unavailable rather than becoming a fabricated zero day.
    return {slot.isoformat(): curves.get(slot.isoformat(), 0.0) for slot in slots}


def live_forecast_group():
    """Require the deployed group and cap, rejecting any fallback.

    P-65: the planner now narrows to a code-held EW list when its config is
    unusable, but the shadow's whole point is to score the *configured* group -
    a fallback curve is a different (deliberately under-scaled) series, so it
    must stop the capture rather than be scored as if it were the deployment.
    """
    group = opt.load_forecast_group(path=forecast_groups_path(), name=opt.FORECAST_GROUP_NAME)
    if group is None:
        raise RuntimeError("live Forecast.Solar group is missing")
    name, spec = group
    if spec.get("fallback"):
        raise RuntimeError("live Forecast.Solar group is at the code fallback, not the configured group")
    try:
        cap = float(spec["cap_w"])
        scale = float(spec["forecast_scale"])
        entries = list(spec["entries"])
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("live Forecast.Solar group is incomplete") from exc
    if not entries or not math.isfinite(cap) or cap <= 0 or not math.isfinite(scale) or scale <= 0:
        raise RuntimeError("live Forecast.Solar group has invalid entries, scale or AC cap")
    return name, {"entries": entries, "forecast_scale": scale, "cap_w": cap}


def fit_productivity(score_rows, target_day, window=FIT_WINDOW, min_days=FIT_MIN_DAYS):
    """Prior-only rolling median of actual/GHI ratios; returns (k or None, n)."""
    by_day = {}
    duplicates = set()
    for row in score_rows:
        try:
            day = dt.date.fromisoformat(row.get("operating_day", ""))
            ghi, actual = float(row.get("ghi_kwh_m2", "")), float(row.get("actual_kwh", ""))
        except (ValueError, TypeError):
            continue
        if (
            row.get("model_version") != MODEL_VERSION
            or day >= target_day
            or row.get("openmeteo_valid", "").strip().lower() != "true"
        ):
            continue
        if not (math.isfinite(ghi) and math.isfinite(actual) and ghi > 0.05 and actual > 0.05):
            continue
        if day in by_day:
            duplicates.add(day)
        else:
            by_day[day] = actual / ghi
    valid = sorted((day, ratio) for day, ratio in by_day.items() if day not in duplicates)
    ratios = [ratio for _, ratio in valid[-window:]]
    if len(ratios) < min_days:
        return None, len(ratios)
    return statistics.median(ratios), len(ratios)


def candidate_pv_curve(ghi_curve, k, cap_kwh):
    return {stamp: min(max(0.0, ghi * k), cap_kwh) for stamp, ghi in ghi_curve.items()}


def comparison_summary(rows, window=7):
    by_day = {}
    duplicates = set()
    for row in rows:
        if row.get("model_version") != MODEL_VERSION or row.get("openmeteo_valid", "").strip().lower() != "true":
            continue
        try:
            day = dt.date.fromisoformat(row.get("operating_day", ""))
            v3 = float(row.get("forecast_solar_error_pct", ""))
            om = float(row.get("openmeteo_error_pct", ""))
            v3_hour = float(row.get("forecast_solar_hourly_mae_w", ""))
            om_hour = float(row.get("openmeteo_hourly_mae_w", ""))
        except (TypeError, ValueError):
            continue
        if all(math.isfinite(x) for x in (v3, om, v3_hour, om_hour)):
            if day in by_day:
                duplicates.add(day)
            else:
                by_day[day] = (v3, om, v3_hour, om_hour)
    paired = [by_day[day] for day in sorted(by_day) if day not in duplicates][-window:]
    if not paired:
        return None
    return {
        "n": len(paired),
        "v3_mae_pct": statistics.fmean(abs(x[0]) for x in paired),
        "openmeteo_mae_pct": statistics.fmean(abs(x[1]) for x in paired),
        "v3_bias_pct": statistics.fmean(x[0] for x in paired),
        "openmeteo_bias_pct": statistics.fmean(x[1] for x in paired),
        "v3_hourly_mae_w": statistics.fmean(x[2] for x in paired),
        "openmeteo_hourly_mae_w": statistics.fmean(x[3] for x in paired),
        "v3_worst_pct": max(abs(x[0]) for x in paired),
        "openmeteo_worst_pct": max(abs(x[1]) for x in paired),
    }


def curve_is_complete(curve, expected_slots):
    return (
        isinstance(curve, dict)
        and set(curve) == expected_slots
        and all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0
            for v in curve.values()
        )
    )


def compare_curves(forecast, actual):
    pairs = [(float(forecast[key]), float(actual[key])) for key in forecast if key in actual]
    f_total = sum(f for f, _ in pairs)
    a_total = sum(a for _, a in pairs)
    return {
        "forecast_kwh": round(f_total, 3),
        "actual_kwh": round(a_total, 3),
        "error_pct": round((f_total - a_total) / a_total * 100.0, 1) if a_total > 0.05 else "",
        "hourly_mae_w": round(statistics.fmean(abs(f - a) for f, a in pairs) * 1000.0, 1) if pairs else "",
        "hours": len(pairs),
    }


def fetch_solar_history_events(env, entity, start, end):
    """Read HA state changes, retaining unavailable/invalid events as gaps."""
    query = urllib.parse.urlencode(
        {
            "filter_entity_id": entity,
            "end_time": end.astimezone(dt.UTC).isoformat(),
            "minimal_response": "",
        }
    )
    start_iso = start.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    data = lpc.ha_get(env, f"/api/history/period/{start_iso}?{query}")
    if not isinstance(data, list):
        raise ValueError("invalid HA solar history response")
    events = []
    for series in data:
        for entry in series:
            stamp = entry.get("last_updated") or entry.get("last_changed")
            if not stamp:
                continue
            try:
                timestamp = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                if timestamp.tzinfo is None:
                    continue
            except (ValueError, TypeError):
                continue
            value: float | None
            try:
                parsed = float(entry.get("state"))
                value = parsed if (math.isfinite(parsed) and parsed >= 0) else None
            except (TypeError, ValueError):
                value = None
            events.append((timestamp.astimezone(dt.UTC), value))
    return sorted(events, key=lambda item: item[0])


def integrate_actual_hourly(samples, day):
    """Hold recorded changes by hour, stopping at unavailable/invalid states."""
    slots = operating_slots(day)
    start, end = operating_bounds(day)
    points = []
    for ts, value in samples:
        if ts.tzinfo is None:
            continue
        numeric: float | None
        try:
            parsed = float(value)
            numeric = parsed if (math.isfinite(parsed) and parsed >= 0) else None
        except (TypeError, ValueError):
            numeric = None
        timestamp = ts.astimezone(dt.UTC)
        if timestamp <= end:
            points.append((timestamp, numeric))
    points.sort(key=lambda item: item[0])
    if not points or not any(ts <= start for ts, _ in points):
        return {}, 0, None
    hourly = {slot.isoformat(): 0.0 for slot in slots}
    coverage = {slot.isoformat(): 0.0 for slot in slots}
    max_seen_gap = 0.0
    for i, (ts, watts) in enumerate(points):
        next_ts = points[i + 1][0] if i + 1 < len(points) else end
        max_seen_gap = max(max_seen_gap, (next_ts - ts).total_seconds())
        lo, hi = max(ts, start), min(next_ts, end)
        if hi <= lo or watts is None:
            continue
        cur = lo
        while cur < hi:
            slot = cur.replace(minute=0, second=0, microsecond=0)
            seg_end = min(hi, slot + dt.timedelta(hours=1))
            key = slot.isoformat()
            if key in hourly:
                seconds = (seg_end - cur).total_seconds()
                hourly[key] += watts / 1000.0 * seconds / 3600.0
                coverage[key] += seconds
            cur = seg_end
    covered = sum(1 for seconds in coverage.values() if seconds >= 3599)
    return ({k: round(v, 6) for k, v in hourly.items()}, covered, max_seen_gap)


_TABLES = {
    os.path.abspath(CAPTURE_CSV): "forecast_live_shadow_capture",
    os.path.abspath(SCORE_CSV): "forecast_live_shadow_score",
}


def _table(path):
    return _TABLES.get(os.path.abspath(path))


def _read(path):
    table = _table(path)
    if table:
        from luxpower import db as ldb

        rows = ldb.phase2_rows_safe(table)
        if rows is not None:
            return rows
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8", newline="") as source:
        return list(csv.DictReader(source))


def _append(path, row, dry_run=False):
    """Store one capture/score row.

    TASK-54: the CSV is no longer written, so `fields` is gone with it and `path` is
    only used to resolve the table. A path that maps to no table is a programming
    error now - it used to fall through to a CSV write that nothing reads.
    """
    if dry_run:
        return
    table = _table(path)
    if table is None:
        raise ValueError(f"no store table for {path!r}; the CSV fallback is gone (TASK-54)")
    from luxpower import db as ldb

    ldb.write(table, row)


def capture_day(day, env, captures=None, scores=None, openmeteo_fn=None, solar_fn=None, dry_run=False):
    captures = _read(CAPTURE_CSV) if captures is None else captures
    if any(row.get("operating_day") == day.isoformat() for row in captures):
        return None
    scores = _read(SCORE_CSV) if scores is None else scores
    group_name, group = live_forecast_group()
    if openmeteo_fn is None:
        lat, lon = forecast_coordinates(env)
        ghi = fetch_openmeteo_curve(day, lat, lon)
    else:
        ghi = openmeteo_fn(day)
    solar_raw = (solar_fn or fetch_forecast_solar_curve)(env, day)
    expected_slots = {slot.isoformat() for slot in operating_slots(day)}
    if not curve_is_complete(ghi, expected_slots):
        raise ValueError("Open-Meteo GHI curve is incomplete or invalid")
    if solar_raw and not curve_is_complete(solar_raw, expected_slots):
        raise ValueError("Forecast.Solar curve is incomplete or invalid")
    if live_forecast_group() != (group_name, group):
        raise RuntimeError("live forecast group changed during capture")
    if not solar_raw and len(operating_slots(day)) == 24:
        raise RuntimeError("Forecast.Solar curve unavailable; no capture was written")
    factor, factor_days, factor_source = opt.solar_calibration_factor()
    if not math.isfinite(factor) or factor <= 0:
        raise RuntimeError("planner solar calibration factor is invalid")
    solar = {stamp: round(kwh * factor, 6) for stamp, kwh in solar_raw.items()}
    k, fit_days = fit_productivity(scores, day)
    om_pv = candidate_pv_curve(ghi, k, cap_kwh=group["cap_w"] / 1000.0) if k is not None else {}
    notes = [] if k is not None else ["FIT_WARMUP"]
    if solar:
        notes.append("V3_MISSING_HOURS_DEFAULT_ZERO")
    else:
        notes.append("NO_FORECAST_SOLAR_CURVE")
        if len(operating_slots(day)) != 24:
            notes.append("V3_DST_HOURLY_TIMEBASE_UNSUPPORTED")
    row = {
        "captured_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "operating_day": day.isoformat(),
        "model_version": MODEL_VERSION,
        "forecast_parser_version": opt.FORECAST_PARSER_VERSION,
        "code_version": lpc.code_version(),
        "forecast_group_name": group_name,
        "forecast_group_scale": group["forecast_scale"],
        "forecast_group_cap_w": group["cap_w"],
        "forecast_group_entries_json": json.dumps(group["entries"]),
        "v3_calibration_factor": factor,
        "v3_calibration_days": factor_days,
        "v3_calibration_source": factor_source,
        "ghi_kwh_m2": round(sum(ghi.values()), 4),
        "k_used": "" if k is None else round(k, 5),
        "fit_days": fit_days,
        "ghi_curve_json": json.dumps(ghi, sort_keys=True),
        "openmeteo_pv_curve_json": json.dumps(om_pv, sort_keys=True),
        "forecast_solar_raw_curve_json": json.dumps(solar_raw, sort_keys=True),
        "forecast_solar_curve_json": json.dumps(solar, sort_keys=True),
        "notes": ";".join(notes),
    }
    _append(CAPTURE_CSV, row, dry_run)
    if not dry_run:
        from luxpower import solar_history as sh

        sh.persist_live_shadow_capture(row)
    return row


def score_day(day, env, captures=None, scores=None, history_fn=None, dry_run=False):
    captures = _read(CAPTURE_CSV) if captures is None else captures
    scores = _read(SCORE_CSV) if scores is None else scores
    if any(row.get("operating_day") == day.isoformat() for row in scores):
        return None
    cap = next((r for r in captures if r.get("operating_day") == day.isoformat()), None)
    if cap is None:
        return None
    start, end = operating_bounds(day)
    history_fn = history_fn or fetch_solar_history_events
    samples = history_fn(env, SOLAR_POWER_ENTITY, start - dt.timedelta(seconds=MAX_SAMPLE_GAP_S), end)
    actual, coverage, max_gap = integrate_actual_hourly(samples, day)
    v3 = json.loads(cap.get("forecast_solar_curve_json") or "{}")
    v3_raw = json.loads(cap.get("forecast_solar_raw_curve_json") or "{}")
    ghi = json.loads(cap.get("ghi_curve_json") or "{}")
    om_pv = json.loads(cap.get("openmeteo_pv_curve_json") or "{}")
    expected_slots = {slot.isoformat() for slot in operating_slots(day)}
    complete_actual = coverage == len(expected_slots) and curve_is_complete(actual, expected_slots)
    ghi_complete = curve_is_complete(ghi, expected_slots)
    try:
        stored_ghi = float(cap.get("ghi_kwh_m2", ""))
    except (TypeError, ValueError):
        stored_ghi = float("nan")
    ghi_matches_total = ghi_complete and math.isfinite(stored_ghi) and abs(stored_ghi - sum(ghi.values())) <= 0.0002
    valid = complete_actual and ghi_matches_total and stored_ghi > 0.05 and sum(actual.values()) > 0.05
    v3_complete = curve_is_complete(v3, expected_slots)
    om_complete = curve_is_complete(om_pv, expected_slots)
    v3_metrics = compare_curves(v3, actual) if v3_complete and complete_actual else None
    v3_raw_metrics = (
        compare_curves(v3_raw, actual) if curve_is_complete(v3_raw, expected_slots) and complete_actual else None
    )
    om_metrics = compare_curves(om_pv, actual) if om_complete and complete_actual else None
    notes = []
    if not ghi_complete:
        notes.append("GHI_HOURLY_GAP")
    elif not ghi_matches_total:
        notes.append("GHI_TOTAL_MISMATCH")
    if not valid:
        notes.append("INVALID_TRAINING_DAY")
    if not v3_complete:
        notes.append("FORECAST_SOLAR_HOURLY_GAP")
    if om_pv and not om_complete:
        notes.append("OPENMETEO_PV_HOURLY_GAP")
    row = {
        "scored_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "operating_day": day.isoformat(),
        "data_quality": "SHADOW" if coverage else "MISSING_ACTUAL",
        "model_version": cap.get("model_version", ""),
        "forecast_parser_version": cap.get("forecast_parser_version", ""),
        "code_version": lpc.code_version(),
        "actual_kwh": round(sum(actual.values()), 3),
        "actual_coverage_hours": coverage,
        "max_sample_gap_seconds": "" if max_gap is None else round(max_gap, 1),
        "ghi_kwh_m2": cap.get("ghi_kwh_m2", ""),
        "openmeteo_valid": str(valid).lower(),
        "k_used": cap.get("k_used", ""),
        "fit_days": cap.get("fit_days", 0),
        "forecast_group_name": cap.get("forecast_group_name", ""),
        "v3_calibration_factor": cap.get("v3_calibration_factor", ""),
        "v3_calibration_days": cap.get("v3_calibration_days", ""),
        "v3_calibration_source": cap.get("v3_calibration_source", ""),
        "forecast_solar_raw_kwh": v3_raw_metrics["forecast_kwh"] if v3_raw_metrics else "",
        "forecast_solar_raw_error_pct": v3_raw_metrics["error_pct"] if v3_raw_metrics else "",
        "forecast_solar_kwh": v3_metrics["forecast_kwh"] if v3_metrics else "",
        "forecast_solar_error_pct": v3_metrics["error_pct"] if v3_metrics else "",
        "forecast_solar_hourly_mae_w": v3_metrics["hourly_mae_w"] if v3_metrics else "",
        "openmeteo_kwh": om_metrics["forecast_kwh"] if om_metrics else "",
        "openmeteo_error_pct": om_metrics["error_pct"] if om_metrics else "",
        "openmeteo_hourly_mae_w": om_metrics["hourly_mae_w"] if om_metrics else "",
        "notes": ";".join(notes),
    }
    _append(SCORE_CSV, row, dry_run)
    return row


# Kept local to avoid a dependency on the optional plane-probe executable.
SOLAR_POWER_ENTITY = "sensor.luxpower_solar_power"


TRANSIENT_HTTP_CODES = frozenset({408, 425, 429, 500, 502, 503, 504, 522, 524})
DEFAULT_CAPTURE_ATTEMPTS = 3
DEFAULT_RETRY_BACKOFF_S = (2.0, 5.0)


def _is_transient_capture_error(exc):
    """Return True for transient network/TLS/HTTP failures worth retrying in-run."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in TRANSIENT_HTTP_CODES
    if isinstance(exc, urllib.error.URLError):
        return True
    return isinstance(exc, (TimeoutError, ConnectionError))


def _capture_day_with_retry(
    target_day,
    env,
    captures,
    score_rows,
    openmeteo_fn,
    solar_fn,
    dry_run,
    *,
    attempts=DEFAULT_CAPTURE_ATTEMPTS,
    backoff_s=DEFAULT_RETRY_BACKOFF_S,
    sleep=time.sleep,
):
    """Call `capture_day` with bounded retry/backoff for transient transport failures."""
    max_attempts = max(1, int(attempts))
    delays = tuple(backoff_s)
    for attempt in range(1, max_attempts + 1):
        try:
            return capture_day(target_day, env, captures, score_rows, openmeteo_fn, solar_fn, dry_run)
        except Exception as exc:
            if not _is_transient_capture_error(exc) or attempt == max_attempts:
                raise
            delay = delays[min(attempt - 1, len(delays) - 1)] if delays else 0.0
            lpc.log_event(
                "WARNING",
                "live_shadow_capture_retry",
                operating_day=target_day.isoformat(),
                attempt=attempt,
                max_attempts=max_attempts,
                backoff_s=delay,
                error=f"{type(exc).__name__}: {exc}",
            )
            if delay > 0:
                sleep(delay)
    return None


def run(
    now=None,
    env=None,
    openmeteo_fn=None,
    solar_fn=None,
    history_fn=None,
    dry_run=False,
    *,
    capture_attempts=DEFAULT_CAPTURE_ATTEMPTS,
    retry_backoff_s=DEFAULT_RETRY_BACKOFF_S,
    sleep=time.sleep,
):
    now = now or dt.datetime.now(LOCAL_TZ)
    if now.tzinfo is None:
        raise ValueError("now must carry an explicit timezone")
    now = now.astimezone(LOCAL_TZ)
    env = env or lpc.load_ha_env()
    if not env.get("HA_URL") or not env.get("HA_TOKEN"):
        raise RuntimeError("HA_URL/HA_TOKEN not configured; refusing to score without measured PV")
    last_complete = lpc.default_operating_day(now)
    scored = []
    warnings = []
    captures = _read(CAPTURE_CSV)
    score_rows = _read(SCORE_CSV)
    capture_counts = Counter(row.get("operating_day") for row in captures)
    warned_duplicates = set()
    for row in captures:
        key = row.get("operating_day")
        if capture_counts[key] > 1:
            if key not in warned_duplicates:
                warnings.append(f"Duplicate capture for {key!r}; scoring skipped")
                warned_duplicates.add(key)
            continue
        try:
            day = dt.date.fromisoformat(row["operating_day"])
            for field in (
                "forecast_solar_curve_json",
                "forecast_solar_raw_curve_json",
                "ghi_curve_json",
                "openmeteo_pv_curve_json",
            ):
                if not isinstance(json.loads(row.get(field) or "{}"), dict):
                    raise ValueError("curve is not an object")
        except (KeyError, TypeError, ValueError):
            warnings.append(f"Invalid capture row {row.get('operating_day', '?')!r}; skipped")
            continue
        if day <= last_complete and not any(r.get("operating_day") == day.isoformat() for r in score_rows):
            try:
                result = score_day(day, env, captures, score_rows, history_fn, dry_run)
            except (KeyError, TypeError, ValueError) as exc:
                warnings.append(f"Invalid capture for {day}; score skipped ({type(exc).__name__})")
                continue
            if result:
                scored.append(result)
                score_rows.append(result)
    today = now.astimezone(LOCAL_TZ).date()
    target_day = today + dt.timedelta(days=1)
    captured = _capture_day_with_retry(
        target_day,
        env,
        captures,
        score_rows,
        openmeteo_fn,
        solar_fn,
        dry_run,
        attempts=capture_attempts,
        backoff_s=retry_backoff_s,
        sleep=sleep,
    )
    lines = warnings[:]
    if scored:
        for row in scored:
            lines.append(
                f"{row['operating_day']}: v3 MAE {row['forecast_solar_hourly_mae_w']} W; "
                f"Open-Meteo MAE {row['openmeteo_hourly_mae_w'] or 'not fit'} W; "
                f"training days {row['fit_days']}; actual coverage "
                f"{row['actual_coverage_hours']} h"
            )
    if captured:
        lines.append(
            f"Captured live forecasts for operating day {captured['operating_day']}; "
            f"Open-Meteo fit {captured['fit_days']}/{FIT_MIN_DAYS} minimum valid days"
            + (" (candidate active)" if captured["k_used"] else " (warm-up; no candidate)")
        )
    summary = comparison_summary(score_rows)
    if summary:
        lines.append(
            f"Live paired days {summary['n']}/7: mean |daily error| "
            f"v3 calibrated {summary['v3_mae_pct']:.1f}% vs Open-Meteo "
            f"{summary['openmeteo_mae_pct']:.1f}%; bias "
            f"{summary['v3_bias_pct']:+.1f}% vs {summary['openmeteo_bias_pct']:+.1f}%; "
            f"hourly MAE {summary['v3_hourly_mae_w']:.0f} W vs "
            f"{summary['openmeteo_hourly_mae_w']:.0f} W; worst daily miss "
            f"{summary['v3_worst_pct']:.1f}% vs {summary['openmeteo_worst_pct']:.1f}%"
        )
    if not lines:
        lines.append("Live forecast shadow: no new completed score or forecast capture.")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--now", help="ISO timestamp (test only)")
    parser.add_argument("--dry-run", action="store_true", help="fetch and report; append nothing")
    args = parser.parse_args([] if argv is None else argv)
    now = dt.datetime.fromisoformat(args.now) if args.now else None
    print(run(now=now, dry_run=args.dry_run))
    return 0
