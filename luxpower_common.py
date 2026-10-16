#!/usr/bin/env python3
"""Shared primitives for the LuxPower optimizer suite.

Single source of truth for the pieces the planner
(`luxpower_optimizer.py`) and the trial harness
(`luxpower_optimizer_trial_log.py`) must agree on: Home Assistant access,
time-weighted energy integration, tariff tiers and the operating-day window.
Duplicated copies of these drifted apart once already.
"""

import datetime
import json
import math
import urllib.parse
import urllib.request

HA_ENV_FILE = "/opt/data/.homeassistant.env"

# Octopus Flux tariffs (p/kWh) from price-change-summary.pdf.
FLUX_SCHEDULE = {
    "PRE_OCT_19_2026": {
        "import_offpeak_p": 14.608,
        "export_peak_p": 29.005,
        "import_peak_p": 34.076,
    },
    "POST_OCT_19_2026": {
        "import_offpeak_p": 16.088,
        "export_peak_p": 30.164,
        "import_peak_p": 37.203,
    },
}
TARIFF_CHANGE_DATE = datetime.date(2026, 10, 19)

DAY_START_HOUR = 2          # operating day D runs 02:00 D -> 02:00 D+1
PEAK_WINDOW = (16, 19)      # evening export window
OFFPEAK_WINDOW = (2, 5)     # morning grid-charge window
DEFAULT_SAFETY_FLOOR_PERCENT = 20.0

MAX_SAMPLE_GAP_S = 900      # longer constant stretches are flagged as held-by-assumption


def load_ha_env(path=HA_ENV_FILE):
    """Read HA_URL / HA_TOKEN from the env file (never logged)."""
    env = {"HA_URL": "", "HA_TOKEN": ""}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip()
    except OSError:
        pass
    return env


def ha_get(env, path, timeout=25):
    req = urllib.request.Request(
        f"{env['HA_URL'].rstrip('/')}{path}",
        headers={"Authorization": "Bearer " + env["HA_TOKEN"]},
    )
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return json.loads(res.read().decode())


def fetch_history(env, entity, start, end):
    """[(datetime_utc, float)] for entity in [start, end)."""
    q = urllib.parse.urlencode({
        "filter_entity_id": entity,
        "end_time": end.astimezone(datetime.timezone.utc).isoformat(),
        "minimal_response": "",
    })
    start_iso = start.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    data = ha_get(env, f"/api/history/period/{start_iso}?{q}")
    out = []
    if isinstance(data, list):
        for series in data:
            for entry in series:
                raw = entry.get("state")
                ts_raw = entry.get("last_updated") or entry.get("last_changed")
                if raw in (None, "", "unknown", "unavailable") or not ts_raw:
                    continue
                try:
                    ts = datetime.datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                    out.append((ts.astimezone(datetime.timezone.utc), float(raw)))
                except (ValueError, TypeError):
                    continue
    out.sort(key=lambda x: x[0])
    return out


def integrate_kwh(samples, start, end):
    """Zero-order-hold integrate a W sensor over [start, end) -> (kWh, held_seconds).

    The HA recorder only stores a row when a state *changes*, so a long gap means
    the value held constant, not that data is missing. The last known value is
    therefore carried forward and the held duration is reported for audit.
    """
    total_wh = 0.0
    held_s = 0.0
    if not samples:
        return 0.0, (end - start).total_seconds()
    prev = None
    for ts, val in samples:
        if prev is not None:
            dt = (ts - prev[0]).total_seconds()
            if dt > MAX_SAMPLE_GAP_S:
                held_s += dt
            total_wh += prev[1] * dt / 3600.0
        prev = (ts, val)
    if prev is not None:
        tail = (end - prev[0]).total_seconds()
        if tail > 0:
            if tail > MAX_SAMPLE_GAP_S:
                held_s += tail
            total_wh += prev[1] * tail / 3600.0
    return round(total_wh / 1000.0, 3), round(held_s, 1)


def value_at(samples, when):
    """Last value at or before `when` (None if nothing precedes it)."""
    hit = None
    for ts, val in samples:
        if ts <= when:
            hit = val
        else:
            break
    return hit


def min_value_between(samples, start, end):
    vals = [v for ts, v in samples if start <= ts <= end]
    return min(vals) if vals else None


def local_hour(ts_iso):
    """Hour-of-day in the timestamp's own offset (Forecast.Solar stamps local)."""
    return datetime.datetime.fromisoformat(ts_iso).hour


def local_date(ts_iso):
    return datetime.datetime.fromisoformat(ts_iso).date()


def tariff_for(day):
    key = "POST_OCT_19_2026" if day >= TARIFF_CHANGE_DATE else "PRE_OCT_19_2026"
    return FLUX_SCHEDULE[key]


def default_operating_day(now=None):
    """Most recently *completed* operating day (02:00 -> 02:00)."""
    now = now or datetime.datetime.now().astimezone()
    if now.hour < DAY_START_HOUR:
        return (now - datetime.timedelta(days=2)).date()
    return (now - datetime.timedelta(days=1)).date()


def window_bounds(day, start_hour, end_hour, tz=None):
    """(start, end) datetimes for an hour window.

    Handles both wrap cases: end_hour 24 means midnight the next day, and an end
    at or before the start means the window crosses midnight.
    """
    tz = tz or datetime.datetime.now().astimezone().tzinfo
    start = datetime.datetime.combine(day, datetime.time(start_hour, 0), tzinfo=tz)
    end_day = day
    if end_hour >= 24:
        end_hour -= 24
        end_day = day + datetime.timedelta(days=1)
    elif end_hour <= start_hour:
        end_day = day + datetime.timedelta(days=1)
    end = datetime.datetime.combine(end_day, datetime.time(end_hour, 0), tzinfo=tz)
    return start, end


def median(values):
    """Median without pulling in statistics for callers that avoid the import."""
    vals = sorted(v for v in values if v is not None and not math.isnan(v))
    if not vals:
        return None
    mid = len(vals) // 2
    if len(vals) % 2:
        return vals[mid]
    return (vals[mid - 1] + vals[mid]) / 2.0
