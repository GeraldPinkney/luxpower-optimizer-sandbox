#!/usr/bin/env python3
"""LuxPower Inverter & Home Assistant Battery Optimization Engine (v2.1).

Automates morning off-peak battery grid charging and evening peak grid export based on:
1. Hourly solar yield forecasts from Forecast.Solar.
2. Self-learning historical household load profiling from Home Assistant history.
3. Inverter round-trip losses (eta_RTL) and economic arbitrage profit gates.
4. Real-time physical battery SoC drift calibration loop (DRIFT_THRESHOLD_PCT).
5. Automated timestamped backup generation and safety rollback guards.
6. CSV execution history persistence and live Home Assistant sensor updates.
"""

import asyncio
import datetime
import http.cookiejar
import json
import os
import sqlite3
import sys
import urllib.parse
import urllib.request
from typing import Any

import websockets

from luxpower import common as lpc

HA_ENV_FILE = "/opt/data/.homeassistant.env"
TRIAL_CSV = "/opt/data/scripts/logs/luxpower_optimizer_trial.csv"
CSV_LOG_FILE = "/opt/data/scripts/logs/luxpower_optimizer_history.csv"
PLAN_FILE = "/opt/data/scripts/logs/luxpower_optimizer_plan.json"

# Parser version stamped on every history row. Calibration only trusts rows
# whose forecast came from the current parser: version 1 collapsed today's,
# tomorrow's and a stalled entry's stamps together and repeatedly used a
# four-day-old curve, so its forecast column is not calibration data.
# P-46: parser version 3 - the forecast now uses only the EW plane-group entries
# (filtered + scaled + AC-capped per forecast_plane_groups.json) instead of
# summing every forecast_solar config entry, which double-counted the roof via
# the legacy south single-plane model. solar_calibration_factor() only trusts
# rows stamped with this version.
# P-57: the value lives in luxpower_common so the Stage 1 exit gate reads the same
# stamp the planner writes; this alias keeps the planner's public name stable.
FORECAST_PARSER_VERSION = lpc.FORECAST_PARSER_VERSION

# Only this group's entries contribute to the planner's solar forecast.
FORECAST_GROUP_NAME = "EW"
# Tuned, gitignored per-plane config.
FORECAST_GROUPS_JSON = lpc.forecast_groups_path()

# P-65: the forecast group must never fail open. If the config is missing,
# corrupt or lacks the EW group, the planner narrows to this EW entry list held
# in code - at scale 1.0, deliberately *not* the fitted 1.25, because a fallback
# should under-forecast rather than carry a second copy of a fitted parameter
# that can silently diverge from the config. cap_w is the physical AC ceiling,
# not a fitted value, so it is mirrored. If this list is ever emptied,
# load_forecast_group() raises: no forecast beats the P-46 all-entries doubling.
FORECAST_FALLBACK_GROUP: tuple[str, dict[str, Any]] = ("EW", {
    "entries": ["01M5F9K2EB0JZNVT7YCVQAZV0M", "01M5F9K4DDRXFCVGXQK06D3G5B"],
    "forecast_scale": 1.0,
    "cap_w": 3600.0,
})


class ForecastGroupConfigError(RuntimeError):
    """The forecast group is unusable and no in-code EW fallback is defined."""

SOLAR_FACTOR_CLAMP = (0.6, 1.8)
SOLAR_FACTOR_MIN_DAYS = 3
SOLAR_FACTOR_MAX_DAYS = 14
MAX_PLAUSIBLE_LOAD_W = 15000.0    # higher = sensor glitch, dropped not clamped

# Hardware & System Constants
BATTERY_CAPACITY_KWH = 10.0      # Usable battery capacity (kWh)
MIN_BUFFER_PERCENT = 20.0         # Minimum safety reserve floor (%) - agreed for 17-23 Oct trial

# The only settings a Stage 2 executor may ever write, in the order they were
# approved. Nothing else may be added without explicit approval, and the write
# client must refuse any key not in this list rather than trusting its caller.
#   ac_charge_enable     -> FUNC_AC_CHARGE                     (approved 17 Oct)
#   ac_charge_window     -> HOLD_AC_CHARGE_{START,END}_{HOUR,MINUTE} (approved 17 Oct)
#   ac_charge_soc_limit  -> HOLD_AC_CHARGE_SOC_LIMIT           (approved 17 Oct)
# ac_charge_soc_limit was added because the inverter's AC charge window is
# ALREADY 02:00-05:00, so enable+window alone would change nothing - the SOC
# limit is the only allowlisted lever that actually modulates the charge.
#
#   forced_discharge_enable    -> FUNC_FORCED_DISCHG_EN               (approved 17 Oct)
#   forced_discharge_soc_limit -> HOLD_FORCED_DISCHG_SOC_LIMIT        (approved 17 Oct)
#   forced_discharge_window    -> HOLD_FORCED_DISCHARGE_{START,END}_{HOUR,MINUTE}
#                                                        (approved 17 Oct, RESERVED:
#   the 16:00-19:00 window is not moved for now - one lever at a time)
#
# forced discharge is the DISCHARGE-side lever: the inverter sells the battery
# down to its SOC limit during 16:00-19:00. It has been fixed at 70% since
# before the trial, capping peak export at ~3.0 kWh while the plan predicted
# 5.53 - the export shortfall is the cap, not the model. The optimiser may
# lower that limit, but NEVER below FORCED_DISCHARGE_MIN_SOC_PERCENT.
WRITE_ALLOWLIST = ["ac_charge_enable", "ac_charge_window", "ac_charge_soc_limit",
                   "forced_discharge_enable", "forced_discharge_soc_limit",
                   "forced_discharge_window"]

# Commanded forced-discharge floor: the trial's 20% safety floor plus a 5-point
# forecast-error margin, agreed 17 Oct. REVIEW when the evening SoC error rate
# falls under the Stage 1 gate threshold - until then the executor must refuse
# to command any limit below this, whatever the arithmetic says.
FORCED_DISCHARGE_MIN_SOC_PERCENT = 25.0
DEVICE_FORCED_DISCHARGE_SOC_LIMIT = 70.0   # HOLD_FORCED_DISCHG_SOC_LIMIT value pre-Stage-2
ETA_CHARGE = 0.94                # Battery charge efficiency
ETA_DISCHARGE = 0.92             # Battery discharge efficiency
ETA_RTL = ETA_CHARGE * ETA_DISCHARGE # Round-trip efficiency (~86.5%)


def arbitrage_savings_gbp(energy_kwh, export_peak_p, import_offpeak_p):
    """Cash value of moving `energy_kwh` from off-peak import to peak export.

    Only ETA_RTL of a charged kWh reaches the grid, so the export leg is worth
    export_peak_p * ETA_RTL; the import leg was paid at the full meter price. May be
    negative - a real loss, reported not clamped.
    """
    return round((energy_kwh * (export_peak_p * ETA_RTL - import_offpeak_p)) / 100.0, 2)


def effective_export_kwh(exportable_kwh, eval_soc, floor_percent,
                         capacity_kwh=BATTERY_CAPACITY_KWH,
                         eta_discharge=ETA_DISCHARGE):
    """Export achievable from `eval_soc` while respecting `floor_percent`.

    None if any input is None (unknown is not zero), else
    max(0, min(exportable_kwh, capacity_kwh * (eval_soc - floor_percent) / 100 * eta_discharge)),
    rounded to 3 dp. Discharge efficiency, not round trip.
    """
    if (exportable_kwh is None or eval_soc is None or floor_percent is None
            or capacity_kwh is None or eta_discharge is None):
        return None
    floor_cap = max(0.0, capacity_kwh * (eval_soc - floor_percent) / 100.0 * eta_discharge)
    return round(max(0.0, min(float(exportable_kwh), floor_cap)), 3)


def forced_discharge_reserve_soc(load_profile, solar_forecast, solar_factor,
                                 floor_percent=None, start_hour=19, end_hour=2):
    """Lowest SoC the inverter may be driven to while selling the evening peak.

    The forced-discharge window (16:00-19:00) sells the battery down to this
    limit; after 19:00 the house runs on the battery until 02:00. So the limit
    must leave enough energy to serve 19:00->02:00 demand - at discharge
    efficiency, since each kWh delivered draws 1/ETA_DISCHARGE from the battery -
    plus the safety reserve floor. Returns a percentage clamped to
    [floor_percent, 100].

    This is the value the executor writes to HOLD_FORCED_DISCHG_SOC_LIMIT, and
    the reason a fixed 70% limit both under-sells the peak and over-states what
    is safe on a heavy evening: the true reserve moves with the forecast.
    """
    if floor_percent is None:
        floor_percent = FORCED_DISCHARGE_MIN_SOC_PERCENT
    hours = list(range(start_hour, 24)) + list(range(0, end_hour))
    demand_kwh = 0.0
    for h in hours:
        net = (load_profile.get(h, DEFAULT_HOUR_FALLBACK_LOAD_KWH)
               - solar_forecast.get(h, 0.0) * solar_factor)
        if net > 0:
            demand_kwh += net / ETA_DISCHARGE
    reserve_kwh = demand_kwh + (BATTERY_CAPACITY_KWH * floor_percent / 100.0)
    return min(100.0, max(floor_percent,
                          round(reserve_kwh / BATTERY_CAPACITY_KWH * 100.0, 1)))

INVERTER_MAX_POWER_W = 3000.0    # Max inverter charge/discharge power (W)

# Policy thresholds and simulation windows. These were inline literals; naming
# them keeps the trial's safety margins reviewable in one place. DRIFT_THRESHOLD_PCT
# is the same threshold the Stage 1 exit gate uses - one number, one name.
DRIFT_THRESHOLD_PCT = 5.0        # SoC drift (%) that triggers the calibration loop
CHARGE_SEARCH_STEP_KWH = 0.1     # grid-charge search granularity
DEFAULT_HOUR_FALLBACK_LOAD_KWH = 0.5  # scalar fallback when a partial load profile omits hour h
SIM_DAY_START_HOUR = 2           # trajectory simulation window start (02:00)
SIM_DAY_END_HOUR = 22            # exclusive
SIM_MORNING_END_HOUR = 16        # exclusive: morning plan -> 15:30 checkpoint
EXPORT_SPREAD_HOURS = 3.0        # hours an exportable surplus is assumed to spread over
MIN_EXPORTABLE_KWH = 0.5         # below this, exporting is not worth attempting

# Where the morning plan starts from. Recorded in the plan artifact because Stage 2
# and the trial scoring read it to know whether an expectation was anchored on the
# observed physical SoC or on the simulated twin state.
ANCHOR_SOURCE_PHYSICAL = "physical"

# Octopus Flux Price Schedule (p/kWh from price-change-summary.pdf)
OCTOPUS_FLUX_SCHEDULE = {
    "PRE_OCT_19_2026": {
        "import_offpeak_p": 14.608,
        "export_peak_p": 29.005,
        "import_peak_p": 34.076,
    },
    "POST_OCT_19_2026": {
        "import_offpeak_p": 16.088,
        "export_peak_p": 30.164,
        "import_peak_p": 37.203,
    }
}

# Default Fallback Tariffs (p/kWh)
IMPORT_TARIFF_OFFPEAK_P = 16.09  # Off-peak import rate (p/kWh)
EXPORT_TARIFF_PEAK_P = 30.16     # Peak export rate (p/kWh)


def get_live_tariffs(today=None):
    """Returns active Octopus Flux tariffs based on current date or env overrides."""
    env_import = os.getenv("IMPORT_TARIFF_OFFPEAK_P")
    env_export = os.getenv("EXPORT_TARIFF_PEAK_P")
    env_peak_import = os.getenv("IMPORT_TARIFF_PEAK_P")

    if today is None:
        today = datetime.date.today()
    transition_date = datetime.date(2026, 10, 19)

    if today >= transition_date:
        schedule = OCTOPUS_FLUX_SCHEDULE["POST_OCT_19_2026"]
    else:
        schedule = OCTOPUS_FLUX_SCHEDULE["PRE_OCT_19_2026"]

    import_offpeak = float(env_import) if env_import is not None else schedule["import_offpeak_p"]
    export_peak = float(env_export) if env_export is not None else schedule["export_peak_p"]
    import_peak = (float(env_peak_import) if env_peak_import is not None
                   else schedule["import_peak_p"])

    return {
        "import_offpeak_p": import_offpeak,
        "export_peak_p": export_peak,
        "import_peak_p": import_peak,
        "schedule_tier": "POST_OCT_19_2026" if today >= transition_date else "PRE_OCT_19_2026"
    }

# Fallback Baseload (kWh per hour)
DEFAULT_HOURLY_LOAD_KWH = {
    0: 0.35, 1: 0.35, 2: 0.35, 3: 0.35, 4: 0.35, 5: 0.40,
    6: 0.60, 7: 0.80, 8: 0.70, 9: 0.50, 10: 0.45, 11: 0.45,
    12: 0.50, 13: 0.50, 14: 0.50, 15: 0.60, 16: 0.80, 17: 1.20,
    18: 1.50, 19: 1.20, 20: 0.90, 21: 0.70, 22: 0.50, 23: 0.40
}

VIRTUAL_STATE_FILE = "/opt/data/scripts/.virtual_battery_state.json"
BACKUP_DIR = "/opt/data/scripts/backups"

def create_timestamped_backup(dest_dir=None, source=None):
    """Verified timestamped backup copy of this module (src/luxpower/optimizer.py) in BACKUP_DIR."""
    if dest_dir is None:
        dest_dir = BACKUP_DIR
    if source is None:
        source = os.path.abspath(__file__)
    try:
        os.makedirs(dest_dir, exist_ok=True)
        timestamp = datetime.datetime.now().strftime("%Y%m%dT%H%M%S")
        backup_filename = f"{os.path.basename(source)}.bak.{timestamp}"
        backup_path = os.path.join(dest_dir, backup_filename)

        with open(source, "rb") as src, open(backup_path, "wb") as dst:
            content = src.read()
            dst.write(content)

        if (os.path.exists(backup_path)
                and os.path.getsize(backup_path) == os.path.getsize(source)):
            return backup_path
        else:
            raise IOError("Backup file size mismatch or missing after copy")
    except Exception as e:
        print(f"Warning: Failed to create timestamped backup: {e}", file=sys.stderr)
        return None


def load_virtual_state():
    """The digital twin's persisted state, or {} on a first run.

    Reads SQLite once P-64's reader switch is on, so the JSON file can stop being
    written without the next pass planning from a stale twin.
    """
    return lpc.db_virtual_state()

def save_virtual_state(state):
    """Persist the digital twin's state for the next pass to read.

    TASK-54: the store is the only writer, so there is no JSON copy and no atomic
    rename to do. A failed write raises: a silent loss would make the next pass plan
    from an anchor that never happened.
    """
    try:
        lpc.db_mirror_virtual_state(state)
    except Exception as e:
        print(f"Warning: Failed to save virtual state: {e}", file=sys.stderr)
        raise

def load_ha_env(ha_env_file=None):
    return lpc.load_ha_env(ha_env_file or os.environ.get("HA_ENV_FILE") or HA_ENV_FILE)

# One implementation, in luxpower_common: these were near-verbatim copies in
# three modules. Call shape is unchanged.
publish_mqtt_sensor = lpc.publish_mqtt_sensor
update_ha_sensor = lpc.update_ha_sensor


def get_historical_load_profile(ha_env, days=28, recent_days=7, recent_weight=0.60, now=None, tz=None):
    """Rolling per-hour household energy (kWh) from measured consumption power.

    Time-weighted integration, not the median of instantaneous watts: a 3 kW
    kettle running for two minutes contributes 0.05 kWh to its hour, not 3.0.
    Each hour of each of the last `days` is integrated separately and a
    recency-weighted blend of the `recent_days` median and full `days` baseline
    median is taken, so one unusual day cannot skew it while recent heating/EV
    demand shifts are tracked.

    Samples above MAX_PLAUSIBLE_LOAD_W are treated as sensor glitches and dropped;
    nothing else is discarded, because dropping real load biases the profile low.
    """
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    local_tz = tz or datetime.datetime.now().astimezone().tzinfo
    start = now - datetime.timedelta(days=days)
    try:
        samples = lpc.fetch_history(ha_env, "sensor.luxpower_home_consumption", start, now)
    except Exception as e:
        print(f"Warning: HA History API query failed ({e}). Falling back to default profile.", file=sys.stderr)
        return dict(DEFAULT_HOURLY_LOAD_KWH)

    samples = [(ts, v) for ts, v in samples if v <= MAX_PLAUSIBLE_LOAD_W]
    if not samples:
        print("Warning: no consumption history available; using default profile.", file=sys.stderr)
        return dict(DEFAULT_HOURLY_LOAD_KWH)

    today = now.astimezone(local_tz).date()
    per_hour = {h: [] for h in range(24)}
    for day_offset in range(1, days + 1):
        d = today - datetime.timedelta(days=day_offset)
        for h in range(24):
            w_start, w_end = lpc.window_bounds(d, h, h + 1, tz=local_tz)
            in_window = [(ts, v) for ts, v in samples if w_start <= ts.astimezone(local_tz) < w_end]
            if len(in_window) < 2:
                continue
            kwh, _ = lpc.integrate_kwh(in_window, w_start, w_end)
            per_hour[h].append((day_offset, kwh))

    profile = {}
    for h in range(24):
        vals = per_hour[h]
        recent_vals = [kwh for offset, kwh in vals if offset <= recent_days]
        baseline_vals = [kwh for _, kwh in vals]
        recent_med = lpc.median(recent_vals)
        baseline_med = lpc.median(baseline_vals)
        if recent_med is not None and baseline_med is not None:
            profile[h] = round(recent_weight * recent_med + (1.0 - recent_weight) * baseline_med, 3)
        elif recent_med is not None:
            profile[h] = round(recent_med, 3)
        elif baseline_med is not None:
            profile[h] = round(baseline_med, 3)
        else:
            profile[h] = DEFAULT_HOURLY_LOAD_KWH[h]
    return profile

async def _forecast_entries(ha_env):
    """Raw per-entry forecast responses from Home Assistant (read-only)."""
    ws_url = (ha_env["HA_URL"].replace("http://", "ws://").replace("https://", "wss://")
              .rstrip("/") + "/api/websocket")
    async with websockets.connect(ws_url) as ws:
        await ws.recv()
        await ws.send(json.dumps({"type": "auth", "access_token": ha_env["HA_TOKEN"]}))
        auth_res = json.loads(await ws.recv())
        if auth_res.get("type") != "auth_ok":
            raise RuntimeError("WebSocket Auth Failed")

        msg_id = 0
        results = []

        async def call(msg):
            nonlocal msg_id
            msg_id += 1
            msg["id"] = msg_id
            await ws.send(json.dumps(msg))
            while True:
                res = json.loads(await ws.recv())
                if res.get("id") == msg_id:
                    return res

        entries = [e for e in (await call({"type": "config_entries/get"})).get("result", [])
                   if e.get("domain") == "forecast_solar"]
        for entry in entries:
            res = await call({
                "type": "call_service",
                "domain": "forecast_solar",
                "service": "get_forecast",
                "service_data": {"config_entry": entry["entry_id"], "resolution": "hourly"},
                "return_response": True,
            })
            results.append((entry["entry_id"], res.get("result", {}).get("response", {})))
        return results


def fetch_forecast_entries(ha_env):
    """Sync seam over the async HA fetch (tests patch this, not asyncio.run)."""
    return asyncio.run(_forecast_entries(ha_env))


def _forecast_fallback_group(reason):
    """The EW group held in code, used when the config cannot be trusted.

    P-65: returns (name, spec) with ``fallback: True`` so callers can tell a
    narrowed-in-code forecast from a configured one. Raises rather than let the
    caller fall back to summing every Forecast.Solar entry (the P-46 defect
    that over-forecast by 40-80% by adding the south baseline to both EW planes).
    """
    group = FORECAST_FALLBACK_GROUP
    spec = dict(group[1]) if group and len(group) > 1 and group[1] else {}
    entries = [e for e in (spec.get("entries") or []) if e]
    if not entries:
        raise ForecastGroupConfigError(
            f"forecast group config unusable ({reason}) and no EW entries are "
            "held in code; refusing to forecast instead of summing every "
            "Forecast.Solar entry (P-46)")
    cap_w = spec.get("cap_w")
    return (group[0] or FORECAST_GROUP_NAME,
            {"entries": entries,
             "forecast_scale": float(spec.get("forecast_scale") or 1.0),
             "cap_w": float(cap_w) if cap_w else None,
             "fallback": True,
             "fallback_reason": reason})


def load_forecast_group(path=None, name=None):
    """The plane group the planner's solar forecast is built from.

    Returns (name, {"entries": [...], "forecast_scale": s, "cap_w": w}) - always
    a usable group. P-65: a missing/corrupt config or an absent/empty group now
    narrows to the EW entries held in FORECAST_FALLBACK_GROUP at scale 1.0 and
    warns on stderr, instead of returning None so the caller summed every
    forecast_solar entry (south baseline plus both EW planes: the P-46
    over-forecast, >2x on the measured day). If even the in-code EW list is
    unavailable it raises ForecastGroupConfigError - no forecast at all is the
    correct answer, not a doubled one.
    """
    path = path or FORECAST_GROUPS_JSON
    name = name or FORECAST_GROUP_NAME
    try:
        with open(path) as f:
            raw = json.load(f)
        spec = raw.get(name)
        if not spec or not spec.get("entries"):
            raise ValueError(f"no '{name}' group with entries in {path}")
        scale = float(spec.get("forecast_scale") or 1.0)
        cap_w = spec.get("cap_w")
        return name, {"entries": list(spec["entries"]), "forecast_scale": scale,
                      "cap_w": float(cap_w) if cap_w else None}
    except (OSError, ValueError, TypeError, AttributeError) as e:
        group = _forecast_fallback_group(str(e))
        print(f"Warning: forecast group config unusable ({e}); using the "
              f"'{group[0]}' entries held in code at scale "
              f"{group[1]['forecast_scale']}, not the config's fitted scale.",
              file=sys.stderr)
        return group


def get_hourly_solar_forecast(ha_env, day=None, return_detail=False):
    """Hourly solar energy forecast (kWh) for `day` (default today, local).

    The Forecast.Solar service returns today *and* tomorrow, and a stalled
    config entry can return days from the past. The previous implementation
    accumulated every stamp into a by-hour dict and then *overwrote* each hour
    while collapsing, so the last entry processed silently discarded the live
    one - in practice the planner ran for days on a four-day-old 8.66 kWh curve
    that was never today's forecast at all. This version:

    1. filters stamps to `day` before anything else,
    2. accumulates (never overwrites) per hour across entries,
    3. prefers wh_period (integrated Wh) over watts (average power),
    4. reports which entries contributed and which were filtered out.
    5. P-46 (parser v3): only the EW plane-group entries from
       logs/forecast_plane_groups.json contribute, summed then multiplied by
       the group's `forecast_scale` (the x1.25 capacity fit) and capped per
       hour at the group's `cap_w` AC ceiling - the same accounting the plane
       probe validates. The legacy south single-plane entry models the same
       roof; summing it with the EW planes over-forecast by 40-80%.
    6. P-65: the group always resolves. A missing/corrupt config narrows to the
       EW entries held in code at scale 1.0 and the detail dict carries
       `group_source: code_fallback`; summing every entry is no longer a path.
    """
    day = day or datetime.datetime.now().astimezone().date()
    hourly = {}
    group_name, group_spec = load_forecast_group()
    detail = {"day": str(day), "group": group_name, "entries": {}}
    # P-65: only reachable when the config was unusable and the group came from
    # the code fallback - the forecast is then narrowed to the EW planes but is
    # not the configured one, and the stamp says so.
    if group_spec.get("fallback"):
        detail["group_source"] = "code_fallback"
        detail["fallback_reason"] = group_spec.get("fallback_reason", "")
    try:
        for entry_id, resp in fetch_forecast_entries(ha_env):
            if entry_id not in group_spec["entries"]:
                detail["entries"][entry_id[:12]] = {
                    "used": False, "reason": f"not in '{group_name}' group"}
                continue
            wh = resp.get("wh_period", {}) or {}
            watts = resp.get("watts", {}) or {}
            stamps = sorted(set(list(wh.keys()) + list(watts.keys())))
            dates = sorted({lpc.local_date(ts).isoformat() for ts in stamps})
            used = 0
            total_kwh = 0.0
            for ts in stamps:
                if lpc.local_date(ts) != day:
                    continue
                # wh_period is integrated Wh for the hour; watts is average power (W),
                # which over a one-hour bucket is numerically the same energy figure.
                raw_wh = float(wh[ts]) if ts in wh else float(watts.get(ts, 0.0))
                kwh = raw_wh / 1000.0
                h = lpc.local_hour(ts)
                hourly[h] = hourly.get(h, 0.0) + kwh
                used += 1
                total_kwh += kwh
            detail["entries"][entry_id[:12]] = {
                "used": True,
                "stamps": len(stamps), "dates_seen": dates, "stamps_used_for_day": used,
                "total_kwh_this_day": round(total_kwh, 3),
                "stale": bool(dates) and day.isoformat() not in dates,
            }
    except Exception as e:
        print(f"Warning: Forecast.Solar WebSocket query failed ({e}).", file=sys.stderr)
        return ({}, detail) if return_detail else {}

    # Same order as the plane probe: sum, then scale, then AC cap. P-65: applied
    # unconditionally - the group is always a real one (config or code fallback).
    scale = group_spec["forecast_scale"]
    cap_kwh = group_spec["cap_w"] / 1000.0 if group_spec["cap_w"] else None
    hourly = {h: kwh * scale for h, kwh in hourly.items()}
    if cap_kwh:
        hourly = {h: min(kwh, cap_kwh) for h, kwh in hourly.items()}
    detail["scale"] = scale
    detail["cap_w"] = group_spec["cap_w"]

    hourly = {h: round(v, 3) for h, v in hourly.items()}
    return (hourly, detail) if return_detail else hourly




def solar_calibration_factor(min_days=SOLAR_FACTOR_MIN_DAYS, max_days=SOLAR_FACTOR_MAX_DAYS,
                             clamp=SOLAR_FACTOR_CLAMP):
    """Scale factor from observed yield vs forecast, learned from the trial log.

    Returns (factor, n_days_used, source). Only rows written by the current
    parser version are trusted: version 1 rows recorded a stale curve, so their
    ratio is meaningless as calibration data. Defaults to 1.0 until min_days
    usable days exist, and clamps to `clamp` so one anomalous day cannot drive
    the planner to something unsafe.
    """
    ratios = []
    try:
        rows = lpc.db_trial_rows()
        if not rows:
            return 1.0, 0, "no_trial_log"
        for row in rows:
            # Strict: only rows explicitly stamped with the current parser
            # version count. Legacy rows have no column at all (None), and
            # treating them as usable re-admits the stale-forecast data this
            # filter exists to exclude.
            version = (row.get("forecast_parser_version") or "").strip()
            if not lpc.is_current_forecast_parser(version):
                continue
            if "NO_PASS1_ROW" in (row.get("notes") or ""):
                continue
            if (row.get("data_quality") or "MEASURED").strip().upper() == "FAULTED":
                continue
            try:
                expected = float(row["expected_solar_kwh"])
                actual = float(row["actual_solar_kwh"])
            except (KeyError, TypeError, ValueError):
                continue
            if expected <= 0.5 or actual <= 0.05:      # near-zero forecasts/actuals make the ratio meaningless
                continue
            ratios.append(actual / expected)
    except (OSError, RuntimeError, sqlite3.Error) as err:
        if not getattr(solar_calibration_factor, "_warned", False):
            print(f"WARNING: store read failed for calibration: {err}", file=sys.stderr)
            solar_calibration_factor._warned = True
        return 1.0, 0, "store_error"

    ratios = ratios[-max_days:]
    if len(ratios) < min_days:
        return 1.0, len(ratios), "insufficient_days"
    factor = lpc.median(ratios)
    factor = max(clamp[0], min(clamp[1], factor))
    return round(factor, 3), len(ratios), "trial_log"


def write_plan_artifact(plan, path=None):
    """Persist the machine-readable plan Stage 2 executes and Stage 0 scores."""
    try:
        return lpc.atomic_write_json(path or PLAN_FILE, plan)
    except OSError as e:
        print(f"Warning: failed to write plan artifact: {e}", file=sys.stderr)
        return None


def log_execution_csv(record):
    """Store one execution row.

    TASK-54: the history CSV is no longer written. The header guard that used to
    live here existed because the file was created under the 12-column v1 schema
    while the code wrote 20, so every row for months went in misaligned - a property
    of the file, not of the store, which has typed columns. `db_mirror_history`
    raises if the write does not land.
    """
    lpc.db_mirror_history(record)


def fetch_physical_soc(ha_env):
    """Observed battery SoC from Home Assistant (single read point, testable)."""
    soc_req = urllib.request.Request(
        f"{ha_env['HA_URL'].rstrip('/')}/api/states/sensor.luxpower_battery_soc",
        headers={"Authorization": "Bearer " + ha_env["HA_TOKEN"]}
    )
    with urllib.request.urlopen(soc_req, timeout=10) as res:
        payload = json.loads(res.read().decode())
    if "state" not in payload:
        raise ValueError("HA SoC response has no state")
    return float(payload["state"])


def required_grid_charge_for(start_soc, solar_forecast, load_profile, solar_factor, min_buffer_kwh):
    """Smallest off-peak grid charge (kWh) that keeps the reserve intact all day.

    Scans charge targets in CHARGE_SEARCH_STEP_KWH steps over the 02:00-22:00
    window and returns the first that never lets the battery fall below
    min_buffer_kwh. Returns None when no target survives - the battery cannot be
    carried through the day from this start SoC with this forecast, which the
    caller must treat as a fail-safe rather than as "charge nothing".

    The scan is linear on purpose: the trajectory is monotonic in the charge
    target, so the first feasible value is the answer and a bisection would be
    faster but less obviously correct.
    """
    for target_charge in [x * CHARGE_SEARCH_STEP_KWH
                          for x in range(0, int(BATTERY_CAPACITY_KWH / CHARGE_SEARCH_STEP_KWH) + 1)]:
        e_bat = (start_soc / 100.0) * BATTERY_CAPACITY_KWH + (target_charge * ETA_CHARGE)
        e_bat = min(BATTERY_CAPACITY_KWH, e_bat)

        valid = True
        for h in range(SIM_DAY_START_HOUR, SIM_DAY_END_HOUR):
            solar_kwh = solar_forecast.get(h, 0.0) * solar_factor
            load_kwh = load_profile.get(h, DEFAULT_HOUR_FALLBACK_LOAD_KWH)
            net = solar_kwh - load_kwh
            if net >= 0:
                e_bat = min(BATTERY_CAPACITY_KWH, e_bat + (net * ETA_CHARGE))
            else:
                e_bat = e_bat + (net / ETA_DISCHARGE)
            if e_bat < min_buffer_kwh:
                valid = False
                break
        if valid:
            return target_charge
    return None


def _record_soc_fallback(ha_env, mode, timestamp, exc):
    """Persist and publish the emergency fallback record when physical SoC cannot be read."""
    print(f"API TIMEOUT / FALLBACK TRIGGERED: Failed to fetch physical SoC ({exc})", file=sys.stderr)
    fallback_record = {
        "timestamp": timestamp, "execution_pass": mode, "physical_soc": 10.0,
        "virtual_soc": 10.0, "solar_forecast_today_kwh": 0.0,
        "target_cutoff_soc": 50.0, "ac_charge_action": "FALLBACK_ENABLED",
        "exportable_surplus_kwh": 0.0, "export_target_watts": 0,
        "arbitrage_viable": False, "estimated_savings_gbp": 0.0,
        "status": "API_TIMEOUT_FALLBACK",
    }
    log_execution_csv(fallback_record)
    update_ha_sensor(ha_env, "sensor.luxpower_optimizer_status", "API_TIMEOUT_FALLBACK", {
        "friendly_name": "LuxPower Optimizer Status", "fallback_target_soc": 50.0,
    })
    return fallback_record


def _simulate_morning_to_1530(target_cutoff_soc, solar_forecast, load_profile,
                              solar_factor, min_buffer_kwh):
    """Simulate the virtual battery trajectory from 05:00 to the 15:30 checkpoint."""
    v_bat = (target_cutoff_soc / 100.0) * BATTERY_CAPACITY_KWH
    for h in range(5, SIM_MORNING_END_HOUR):
        solar_kwh = solar_forecast.get(h, 0.0) * solar_factor
        load_kwh = load_profile.get(h, DEFAULT_HOUR_FALLBACK_LOAD_KWH)
        net = solar_kwh - load_kwh
        if net >= 0:
            v_bat = min(BATTERY_CAPACITY_KWH, v_bat + (net * ETA_CHARGE))
        else:
            v_bat = max(min_buffer_kwh, v_bat + (net / ETA_DISCHARGE))
    return round((v_bat / BATTERY_CAPACITY_KWH) * 100.0, 1)


def _build_plan_artifact(ctx, *, anchor_soc, target_cutoff_soc, charge_window,
                         expected_soc_1530, exportable_surplus_kwh, export_window,
                         feasible, status, extra=None):
    """Construct the machine-readable plan artifact shared across Pass 1 and Pass 2."""
    op_day = ctx["operating_day"]
    plan = {
        "operating_day": op_day.isoformat() if isinstance(op_day, datetime.date) else str(op_day),
        "generated_at": ctx["timestamp"],
        "mode": ctx["mode"],
        "dry_run": ctx["dry_run"],
        "anchor_soc": anchor_soc,
        "anchor_source": ANCHOR_SOURCE_PHYSICAL,
        "solar_forecast_kwh_raw": ctx["raw_forecast_kwh"],
        "solar_calibration_factor": ctx["solar_factor"],
        "solar_calibration_days": ctx["calibration_days"],
        "solar_calibration_source": ctx["calibration_source"],
        "solar_forecast_kwh_calibrated": ctx["total_solar_today"],
        "forecast_entries": ctx["forecast_detail"]["entries"],
        "target_cutoff_soc": target_cutoff_soc,
        "charge_window": charge_window,
        "expected_soc_1530": expected_soc_1530,
        "exportable_surplus_kwh": exportable_surplus_kwh,
        "export_window": export_window,
        "safety_floor_percent": MIN_BUFFER_PERCENT,
        "feasible": feasible,
        "forced_discharge_reserve_soc": ctx["forced_discharge_reserve"],
        "allowlist": WRITE_ALLOWLIST,
        "status": status,
        "code_version": ctx["code_version"],
    }
    if extra:
        plan.update(extra)
    return plan


def _run_pass1(ctx):
    """Run PASS_1_MORNING charge planning, 15:30 simulation, and state persistence."""
    physical_soc = ctx["physical_soc"]
    solar_forecast = ctx["solar_forecast"]
    load_profile = ctx["load_profile"]
    solar_factor = ctx["solar_factor"]
    min_buffer_kwh = ctx["min_buffer_kwh"]
    dry_run = ctx["dry_run"]
    mode = ctx["mode"]
    timestamp = ctx["timestamp"]

    # Anchor on the observed physical SoC in both modes. Dry-run previously
    # re-anchored each morning to the previous evening's *simulation*, so the
    # drift metric measured compounded state error instead of forecast skill.
    start_soc = physical_soc
    required_grid_charge = required_grid_charge_for(
        start_soc, solar_forecast, load_profile, solar_factor, min_buffer_kwh)
    feasible = required_grid_charge is not None

    if feasible:
        target_cutoff_soc = min(100.0, round(
            start_soc + (required_grid_charge * ETA_CHARGE / BATTERY_CAPACITY_KWH) * 100.0, 1))
        ac_action = "ENABLED" if target_cutoff_soc > start_soc else "DISABLED"
        pass_status = "DRY_RUN_SUCCESS" if dry_run else "EXECUTED_SUCCESS"
    else:
        # No charge level kept the reserve intact through the day, so the forecast
        # cannot support any plan. Required_grid_charge must not stay 0.0 here:
        # that silently planned to do nothing, which in live mode means no
        # off-peak charge and peak-rate evening import.
        required_grid_charge = max(
            0.0, (BATTERY_CAPACITY_KWH - (start_soc / 100.0) * BATTERY_CAPACITY_KWH) / ETA_CHARGE)
        target_cutoff_soc = 100.0
        ac_action = "ENABLED"
        pass_status = "INFEASIBLE_FORECAST_DRY_RUN" if dry_run else "INFEASIBLE_FORECAST"
        print(f"INFEASIBLE FORECAST: no charge target kept {min_buffer_kwh} kWh reserve. "
              f"Requesting full charge to {target_cutoff_soc}%.", file=sys.stderr)

    virtual_soc_1530 = _simulate_morning_to_1530(
        target_cutoff_soc, solar_forecast, load_profile, solar_factor, min_buffer_kwh)

    next_virtual_state = {
        "last_update": timestamp,
        "pass": mode,
        "target_cutoff_soc": target_cutoff_soc,
        "virtual_soc_1530": virtual_soc_1530,
    }

    est_savings = arbitrage_savings_gbp(
        required_grid_charge, ctx["export_peak_p"], ctx["import_offpeak_p"])

    record = {
        "timestamp": timestamp, "execution_pass": mode, "physical_soc": physical_soc,
        "virtual_soc": target_cutoff_soc if dry_run else physical_soc,
        "solar_forecast_today_kwh": ctx["total_solar_today"],
        "target_cutoff_soc": target_cutoff_soc, "ac_charge_action": ac_action,
        "exportable_surplus_kwh": 0.0, "export_target_watts": 0,
        "arbitrage_viable": True, "estimated_savings_gbp": est_savings,
        "status": pass_status,
        "forecast_parser_version": FORECAST_PARSER_VERSION,
        "anchor_soc": start_soc, "anchor_source": ANCHOR_SOURCE_PHYSICAL,
        "solar_calibration_factor": solar_factor, "calibration_days": ctx["calibration_days"],
        "feasible": feasible,
        "expected_soc_1530": virtual_soc_1530,
        "forced_discharge_reserve_soc": ctx["forced_discharge_reserve"],
        "code_version": ctx["code_version"],
    }
    plan = _build_plan_artifact(
        ctx,
        anchor_soc=start_soc,
        target_cutoff_soc=target_cutoff_soc,
        charge_window={"start": f"{lpc.OFFPEAK_WINDOW[0]:02d}:00",
                       "end": f"{lpc.OFFPEAK_WINDOW[1]:02d}:00"},
        expected_soc_1530=virtual_soc_1530,
        exportable_surplus_kwh=None,
        export_window=None,
        feasible=feasible,
        status=pass_status,
        extra={"previous_virtual_end_of_day": ctx["previous_virtual_end_of_day"]},
    )
    return plan, record, next_virtual_state


def _run_pass2(ctx):
    """Run PASS_2_EVENING drift calibration, export sizing, and state persistence."""
    physical_soc = ctx["physical_soc"]
    solar_forecast = ctx["solar_forecast"]
    load_profile = ctx["load_profile"]
    solar_factor = ctx["solar_factor"]
    min_buffer_kwh = ctx["min_buffer_kwh"]
    dry_run = ctx["dry_run"]
    mode = ctx["mode"]
    timestamp = ctx["timestamp"]

    virtual_soc_1530 = ctx["virtual_state"].get("virtual_soc_1530", physical_soc)
    drift_percent = round(abs(physical_soc - virtual_soc_1530), 1)
    calibration_event = False

    if drift_percent > DRIFT_THRESHOLD_PCT:
        calibration_event = True
        print(f"CALIBRATION LOOP TRIGGERED: Virtual SoC ({virtual_soc_1530}%) vs Physical SoC "
              f"({physical_soc}%) drift is {drift_percent}% (> {DRIFT_THRESHOLD_PCT}%). "
              f"Recalibrating to Physical SoC.", file=sys.stderr)
        eval_soc = physical_soc
    else:
        eval_soc = virtual_soc_1530 if dry_run else physical_soc

    is_profitable = (ctx["export_peak_p"] * ETA_RTL) > ctx["import_offpeak_p"]

    net_demand_16_to_02 = sum(
        max(0.0, load_profile.get(h, DEFAULT_HOUR_FALLBACK_LOAD_KWH)
            - (solar_forecast.get(h, 0.0) * solar_factor))
        for h in list(range(16, 24)) + [0, 1])
    virtual_bat_kwh = (eval_soc / 100.0) * BATTERY_CAPACITY_KWH

    exportable_kwh = max(0.0, virtual_bat_kwh
                         - (net_demand_16_to_02 / ETA_DISCHARGE) - min_buffer_kwh)
    worth_exporting = exportable_kwh > MIN_EXPORTABLE_KWH and is_profitable
    export_watts = (min(int(INVERTER_MAX_POWER_W),
                        int((exportable_kwh / EXPORT_SPREAD_HOURS) * 1000.0))
                    if worth_exporting else 0)

    remaining_kwh = max(min_buffer_kwh, virtual_bat_kwh - exportable_kwh
                        - (net_demand_16_to_02 / ETA_DISCHARGE))
    next_virtual_state = {
        "last_update": timestamp,
        "pass": mode,
        "virtual_soc_end_of_day": round((remaining_kwh / BATTERY_CAPACITY_KWH) * 100.0, 1),
        "last_calibration_drift_percent": drift_percent,
        "last_calibration_event": calibration_event,
    }

    status = ("CALIBRATED_DRY_RUN_SUCCESS" if (dry_run and calibration_event)
              else ("DRY_RUN_SUCCESS" if dry_run else "EXECUTED_SUCCESS"))

    record = {
        "timestamp": timestamp, "execution_pass": mode, "physical_soc": physical_soc,
        "virtual_soc": round(eval_soc, 1),
        "solar_forecast_today_kwh": round(ctx["total_solar_today"], 2),
        "target_cutoff_soc": eval_soc, "ac_charge_action": "DISABLED",
        "exportable_surplus_kwh": round(exportable_kwh, 2),
        "export_target_watts": export_watts, "arbitrage_viable": is_profitable,
        "estimated_savings_gbp": arbitrage_savings_gbp(
            exportable_kwh, ctx["export_peak_p"], ctx["import_offpeak_p"]),
        "status": status,
        "soc_drift_percent": drift_percent,
        "calibration_event": calibration_event,
        "forecast_parser_version": FORECAST_PARSER_VERSION,
        "anchor_soc": physical_soc, "anchor_source": ANCHOR_SOURCE_PHYSICAL,
        "solar_calibration_factor": solar_factor, "calibration_days": ctx["calibration_days"],
        "feasible": True,
        "forced_discharge_reserve_soc": ctx["forced_discharge_reserve"],
        "code_version": ctx["code_version"],
    }
    plan = _build_plan_artifact(
        ctx,
        anchor_soc=physical_soc,
        target_cutoff_soc=eval_soc,
        charge_window=None,
        expected_soc_1530=virtual_soc_1530,
        exportable_surplus_kwh=round(exportable_kwh, 2),
        export_window={"start": f"{lpc.PEAK_WINDOW[0]:02d}:00",
                       "end": f"{lpc.PEAK_WINDOW[1]:02d}:00"},
        feasible=True,
        status=record["status"],
        extra={"observed_soc_1530": physical_soc},
    )
    return plan, record, next_virtual_state


def _persist_and_publish(ha_env, mode, dry_run, plan, record, virtual_state=None):
    """Write the plan artifact, store the execution row, and publish HA sensors."""
    write_plan_artifact(plan)
    log_execution_csv(record)
    # Mirror virtual state after the history row lands so db.upsert_virtual_state
    # resolves virtual_battery_state.run_id against the committed run.
    if virtual_state is not None:
        save_virtual_state(virtual_state)
    update_ha_sensor(ha_env, "sensor.luxpower_optimizer_target_soc", record["target_cutoff_soc"], {
        "friendly_name": "LuxPower Optimizer Target Cutoff SoC",
        "unit_of_measurement": "%",
        "device_class": "battery",
        "virtual_soc": record["virtual_soc"],
        "physical_soc": record["physical_soc"],
    })
    update_ha_sensor(ha_env, "sensor.luxpower_optimizer_status", record["status"], {
        "friendly_name": "LuxPower Optimizer Status",
        "mode": mode,
        "ac_action": record["ac_charge_action"],
        "export_watts": record["export_target_watts"],
        "is_dry_run": dry_run,
    })
    update_ha_sensor(ha_env, "sensor.luxpower_optimizer_estimated_savings",
                     record["estimated_savings_gbp"], {
        "friendly_name": "LuxPower Optimizer Estimated Savings",
        "unit_of_measurement": "£",
        "device_class": "monetary",
    })


def _run_post_pass_charts_hook():
    """Refresh the solar charts dashboard after a pass; non-fatal on failure."""
    try:
        from luxpower import charts
        charts.main()
    except Exception as exc:
        print(f"Warning: post-pass charts hook failed ({exc})", file=sys.stderr)
        lpc.log_event("WARNING", "post_pass_charts_hook_failed", error=str(exc))


def _resolve_run_now(now):
    """Normalise an injected or default clock reading into a UTC-aware datetime."""
    if now is None:
        return datetime.datetime.now(datetime.timezone.utc)
    if isinstance(now, str):
        parsed = datetime.datetime.fromisoformat(now.strip().replace("Z", "+00:00"))
    elif isinstance(now, datetime.datetime):
        parsed = now
    else:
        raise TypeError(f"now must be datetime, ISO str, or None, got {type(now).__name__}")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=lpc.LONDON_TZ)
    return parsed.astimezone(datetime.timezone.utc)


def run_optimization(mode="PASS_1_MORNING", dry_run=True, now=None):
    """Plan one pass and record what it decided.

    PASS_1_MORNING works out the smallest off-peak grid charge that carries the battery
    through to 22:00 above the safety floor, then simulates the twin forward to the 15:30
    checkpoint. PASS_2_EVENING compares that predicted 15:30 SoC against the observed one,
    triggers the calibration loop past DRIFT_THRESHOLD_PCT, and sizes the evening export.

    dry_run does not merely suppress a write: it changes which SoC is recorded, the status
    string, and whether a drift event re-anchors the twin. It is recorded in the artifact.

    Returns the execution record (the same row written to the history CSV).
    """
    create_timestamped_backup()
    ha_env = load_ha_env()
    now = _resolve_run_now(now)
    timestamp = now.isoformat()
    virtual_state = load_virtual_state()

    try:
        physical_soc = fetch_physical_soc(ha_env)
    except Exception as e:
        return _record_soc_fallback(ha_env, mode, timestamp, e)

    tariffs = get_live_tariffs()
    load_profile = get_historical_load_profile(ha_env)
    solar_forecast, forecast_detail = get_hourly_solar_forecast(ha_env, return_detail=True)
    raw_forecast_kwh = round(sum(solar_forecast.values()), 2)
    solar_factor, calibration_days, calibration_source = solar_calibration_factor()

    ctx = {
        "mode": mode,
        "dry_run": dry_run,
        "now": now,
        "operating_day": lpc.operating_day_for(now),
        "timestamp": timestamp,
        "code_version": lpc.code_version(),
        "physical_soc": physical_soc,
        "virtual_state": virtual_state,
        "previous_virtual_end_of_day": virtual_state.get("virtual_soc_end_of_day"),
        "import_offpeak_p": tariffs["import_offpeak_p"],
        "export_peak_p": tariffs["export_peak_p"],
        "load_profile": load_profile,
        "solar_forecast": solar_forecast,
        "forecast_detail": forecast_detail,
        "raw_forecast_kwh": raw_forecast_kwh,
        "solar_factor": solar_factor,
        "calibration_days": calibration_days,
        "calibration_source": calibration_source,
        "total_solar_today": round(raw_forecast_kwh * solar_factor, 2),
        "min_buffer_kwh": (MIN_BUFFER_PERCENT / 100.0) * BATTERY_CAPACITY_KWH,
        # TASK-30: the evening reserve floor, computed from this pass's own forecast.
        # Stored in the plan artifact; the executor writes it to the inverter later,
        # behind the interlocks, once the Stage 1 gate passes.
        "forced_discharge_reserve": forced_discharge_reserve_soc(
            load_profile, solar_forecast, solar_factor),
    }

    plan, record, next_virtual_state = (
        _run_pass1(ctx) if mode == "PASS_1_MORNING" else _run_pass2(ctx)
    )
    _persist_and_publish(ha_env, mode, dry_run, plan, record, virtual_state=next_virtual_state)
    return record

