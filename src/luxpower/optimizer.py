#!/usr/bin/env python3
"""LuxPower Inverter & Home Assistant Battery Optimization Engine (v2.1).

I/O orchestration wrapper around the pure deterministic planning engine in
``luxpower.planner``:
1. Hourly solar yield forecasts from Forecast.Solar (HA WebSocket).
2. Self-learning historical household load profiling from Home Assistant history.
3. Inverter round-trip losses (eta_RTL) and economic arbitrage profit gates.
4. Real-time physical battery SoC drift calibration loop (DRIFT_THRESHOLD_PCT).
5. Automated timestamped backup generation and safety rollback guards.
6. Store execution history persistence and live Home Assistant sensor updates.

All public constants and deterministic functions remain re-exported here from
``luxpower.planner`` for backward compatibility.
"""

import asyncio
import datetime
import json
import os
import sqlite3
import sys
import urllib.request
from typing import Any

import websockets

from luxpower import common as lpc
from luxpower import config as _cfg
from luxpower import db as ldb
from luxpower import planner as _planner
from luxpower.planner import (
    ANCHOR_SOURCE_PHYSICAL,
    BATTERY_CAPACITY_KWH,
    CHARGE_SEARCH_STEP_KWH,
    DEFAULT_HOUR_FALLBACK_LOAD_KWH,
    DEFAULT_HOURLY_LOAD_KWH,
    DEVICE_FORCED_DISCHARGE_SOC_LIMIT,
    DRIFT_THRESHOLD_PCT,
    ETA_CHARGE,
    ETA_DISCHARGE,
    ETA_RTL,
    EXPORT_SPREAD_HOURS,
    EXPORT_TARIFF_PEAK_P,
    FORCED_DISCHARGE_MIN_SOC_PERCENT,
    IMPORT_TARIFF_OFFPEAK_P,
    INVERTER_MAX_POWER_W,
    MAX_PLAUSIBLE_LOAD_W,
    MIN_BUFFER_PERCENT,
    MIN_EXPORTABLE_KWH,
    OCTOPUS_FLUX_SCHEDULE,
    SIM_DAY_END_HOUR,
    SIM_DAY_START_HOUR,
    SIM_MORNING_END_HOUR,
    SOLAR_FACTOR_CLAMP,
    SOLAR_FACTOR_MAX_DAYS,
    SOLAR_FACTOR_MIN_DAYS,
    ForecastGroupConfigError,
    arbitrage_savings_gbp,
    effective_export_kwh,
    forced_discharge_reserve_soc,
    is_arbitrage_profitable,
    required_grid_charge_for,
)

HA_ENV_FILE = _cfg.DEFAULT_HA_ENV_FILE
PLAN_FILE = _cfg.DEFAULT_PLAN_FILE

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
FORECAST_GROUP_NAME = _planner.FORECAST_GROUP_NAME
# Tuned, gitignored per-plane config.
FORECAST_GROUPS_JSON = _cfg.DEFAULT_FORECAST_GROUPS_FILE
# Module-level alias so tests can monkeypatch opt.FORECAST_FALLBACK_GROUP.
FORECAST_FALLBACK_GROUP: tuple[str, dict[str, Any]] = _planner.FORECAST_FALLBACK_GROUP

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
WRITE_ALLOWLIST = [
    "ac_charge_enable",
    "ac_charge_window",
    "ac_charge_soc_limit",
    "forced_discharge_enable",
    "forced_discharge_soc_limit",
    "forced_discharge_window",
]

VIRTUAL_STATE_FILE = _cfg.DEFAULT_VIRTUAL_STATE_FILE

# Backward-compatible private alias kept for callers/tests referencing it directly.
_simulate_morning_to_1530 = _planner.simulate_morning_to_1530

__all__ = [
    "ANCHOR_SOURCE_PHYSICAL",
    "BATTERY_CAPACITY_KWH",
    "CHARGE_SEARCH_STEP_KWH",
    "DEFAULT_HOURLY_LOAD_KWH",
    "DEFAULT_HOUR_FALLBACK_LOAD_KWH",
    "DEVICE_FORCED_DISCHARGE_SOC_LIMIT",
    "DRIFT_THRESHOLD_PCT",
    "ETA_CHARGE",
    "ETA_DISCHARGE",
    "ETA_RTL",
    "EXPORT_SPREAD_HOURS",
    "EXPORT_TARIFF_PEAK_P",
    "FORCED_DISCHARGE_MIN_SOC_PERCENT",
    "FORECAST_FALLBACK_GROUP",
    "FORECAST_GROUPS_JSON",
    "FORECAST_GROUP_NAME",
    "FORECAST_PARSER_VERSION",
    "ForecastGroupConfigError",
    "HA_ENV_FILE",
    "IMPORT_TARIFF_OFFPEAK_P",
    "INVERTER_MAX_POWER_W",
    "MAX_PLAUSIBLE_LOAD_W",
    "MIN_BUFFER_PERCENT",
    "MIN_EXPORTABLE_KWH",
    "OCTOPUS_FLUX_SCHEDULE",
    "PLAN_FILE",
    "SIM_DAY_END_HOUR",
    "SIM_DAY_START_HOUR",
    "SIM_MORNING_END_HOUR",
    "SOLAR_FACTOR_CLAMP",
    "SOLAR_FACTOR_MAX_DAYS",
    "SOLAR_FACTOR_MIN_DAYS",
    "VIRTUAL_STATE_FILE",
    "WRITE_ALLOWLIST",
    "arbitrage_savings_gbp",
    "effective_export_kwh",
    "fetch_forecast_entries",
    "fetch_physical_soc",
    "forced_discharge_reserve_soc",
    "get_historical_load_profile",
    "get_hourly_solar_forecast",
    "get_live_tariffs",
    "is_arbitrage_profitable",
    "load_forecast_group",
    "load_ha_env",
    "load_virtual_state",
    "log_execution_csv",
    "publish_mqtt_sensor",
    "required_grid_charge_for",
    "run_optimization",
    "save_virtual_state",
    "solar_calibration_factor",
    "update_ha_sensor",
    "write_plan_artifact",
]


def get_live_tariffs(today=None):
    """Returns active Octopus Flux tariffs based on current date or env overrides."""
    env_import_offpeak = os.getenv("IMPORT_TARIFF_OFFPEAK_P")
    env_import_day = os.getenv("IMPORT_TARIFF_DAY_P")
    env_import_peak = os.getenv("IMPORT_TARIFF_PEAK_P")
    env_export_offpeak = os.getenv("EXPORT_TARIFF_OFFPEAK_P")
    env_export_day = os.getenv("EXPORT_TARIFF_DAY_P")
    env_export_peak = os.getenv("EXPORT_TARIFF_PEAK_P")

    if today is None:
        today = datetime.datetime.now(lpc.LONDON_TZ).date()

    return _planner.resolve_tariffs(
        today,
        import_offpeak_override=(float(env_import_offpeak) if env_import_offpeak is not None else None),
        import_day_override=float(env_import_day) if env_import_day is not None else None,
        import_peak_override=float(env_import_peak) if env_import_peak is not None else None,
        export_offpeak_override=(float(env_export_offpeak) if env_export_offpeak is not None else None),
        export_day_override=float(env_export_day) if env_export_day is not None else None,
        export_peak_override=float(env_export_peak) if env_export_peak is not None else None,
    )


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
    return lpc.load_ha_env(_cfg.ha_env_file(ha_env_file, module_value=HA_ENV_FILE))


# One implementation, in luxpower_common: these were near-verbatim copies in
# three modules. Call shape is unchanged.
publish_mqtt_sensor = lpc.publish_mqtt_sensor
update_ha_sensor = lpc.update_ha_sensor


def get_historical_load_profile(
    ha_env,
    days=28,
    recent_days=7,
    recent_weight=0.60,
    now=None,
    tz=None,
    return_detail=False,
):
    """Rolling per-hour household energy (kWh) from measured consumption power.

    Time-weighted integration, not the median of instantaneous watts: a 3 kW
    kettle running for two minutes contributes 0.05 kWh to its hour, not 3.0.
    Each hour of each of the last `days` is integrated separately and a
    recency-weighted blend of the `recent_days` median and full `days` baseline
    median is taken, so one unusual day cannot skew it while recent heating/EV
    demand shifts are tracked.

    Samples above MAX_PLAUSIBLE_LOAD_W are treated as sensor glitches and dropped;
    nothing else is discarded, because dropping real load biases the profile low.

    When ``return_detail=True`` (#75), returns ``(profile, load_profile_source)``
    where ``load_profile_source`` is one of ``"ha_history"``,
    ``"ha_partial_default"``, or ``"static_default"``.
    """
    if now is None:
        now = datetime.datetime.now(datetime.UTC)
    local_tz = tz or lpc.LONDON_TZ
    start = now - datetime.timedelta(days=days)
    try:
        samples = lpc.fetch_history(ha_env, "sensor.luxpower_home_consumption", start, now)
    except Exception as e:  # noqa: BLE001  # boundary fallback/logging
        print(f"Warning: HA History API query failed ({e}). Falling back to default profile.", file=sys.stderr)
        lpc.log_event("WARNING", "load_profile_fallback", source="static_default", reason="ha_error", error=str(e))
        fallback = dict(DEFAULT_HOURLY_LOAD_KWH)
        return (fallback, "static_default") if return_detail else fallback

    samples = [(ts, v) for ts, v in samples if v <= MAX_PLAUSIBLE_LOAD_W]
    if not samples:
        print("Warning: no consumption history available; using default profile.", file=sys.stderr)
        lpc.log_event("WARNING", "load_profile_fallback", source="static_default", reason="no_samples")
        fallback = dict(DEFAULT_HOURLY_LOAD_KWH)
        return (fallback, "static_default") if return_detail else fallback

    samples = sorted(samples, key=lambda pair: lpc._to_utc(pair[0]))
    sample_ts_utc = [lpc._to_utc(ts) for ts, _ in samples]
    today = now.astimezone(local_tz).date()
    per_hour: dict[int, list[tuple[int, float]]] = {h: [] for h in range(24)}
    for day_offset in range(1, days + 1):
        d = today - datetime.timedelta(days=day_offset)
        for h in range(24):
            w_start, w_end = lpc.window_bounds(d, h, h + 1, tz=local_tz)
            w_start_utc = w_start.astimezone(datetime.UTC)
            w_end_utc = w_end.astimezone(datetime.UTC)
            in_count = sum(1 for ts_u in sample_ts_utc if w_start_utc <= ts_u < w_end_utc)
            if in_count < 2:
                continue
            kwh, _ = lpc.integrate_kwh(samples, w_start_utc, w_end_utc)
            per_hour[h].append((day_offset, kwh))

    profile = {}
    fallback_hours: list[int] = []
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
            fallback_hours.append(h)

    if len(fallback_hours) == 24:
        source = "static_default"
    elif fallback_hours:
        source = "ha_partial_default"
    else:
        source = "ha_history"

    if source != "ha_history":
        lpc.log_event(
            "WARNING",
            "load_profile_fallback",
            source=source,
            missing_hours=len(fallback_hours),
        )
    return (profile, source) if return_detail else profile


async def _forecast_entries(ha_env):
    """Raw per-entry forecast responses from Home Assistant (read-only)."""
    ws_url = ha_env["HA_URL"].replace("http://", "ws://").replace("https://", "wss://").rstrip("/") + "/api/websocket"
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

        entries = [
            e
            for e in (await call({"type": "config_entries/get"})).get("result", [])
            if e.get("domain") == "forecast_solar"
        ]
        for entry in entries:
            res = await call(
                {
                    "type": "call_service",
                    "domain": "forecast_solar",
                    "service": "get_forecast",
                    "service_data": {"config_entry": entry["entry_id"], "resolution": "hourly"},
                    "return_response": True,
                }
            )
            results.append((entry["entry_id"], res.get("result", {}).get("response", {})))
        return results


def fetch_forecast_entries(ha_env):
    """Sync seam over the async HA fetch (tests patch this, not asyncio.run)."""
    return asyncio.run(_forecast_entries(ha_env))


def _forecast_fallback_group(reason):
    """Delegate to pure fallback resolver while honoring module monkeypatches."""
    return _planner.resolve_forecast_fallback_group(
        reason,
        fallback_group=FORECAST_FALLBACK_GROUP,
        default_group_name=FORECAST_GROUP_NAME,
    )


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
    path = _cfg.forecast_groups_path(path, module_value=FORECAST_GROUPS_JSON)
    name = name or FORECAST_GROUP_NAME
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        spec = raw.get(name)
        if not spec or not spec.get("entries"):
            raise ValueError(f"no '{name}' group with entries in {path}")
        scale = float(spec.get("forecast_scale") or 1.0)
        cap_w = spec.get("cap_w")
        return name, {
            "entries": list(spec["entries"]),
            "forecast_scale": scale,
            "cap_w": float(cap_w) if cap_w else None,
        }
    except (OSError, ValueError, TypeError, AttributeError) as e:
        group = _forecast_fallback_group(str(e))
        print(
            f"Warning: forecast group config unusable ({e}); using the "
            f"'{group[0]}' entries held in code at scale "
            f"{group[1]['forecast_scale']}, not the config's fitted scale.",
            file=sys.stderr,
        )
        return group


def get_hourly_solar_forecast(ha_env, day=None, return_detail=False, raise_on_error=False):
    """Hourly solar energy forecast (kWh) for `day` (default today, local).

    Fetches raw per-entry forecasts from Home Assistant WebSocket and delegates
    deterministic P-46/P-65 filtering, scaling, and AC capping to
    ``luxpower.planner.parse_forecast_entries``.

    When ``raise_on_error=True`` (#74), exceptions from the forecast fetch/parse
    propagate instead of silently returning ``{}``. Default ``False`` preserves
    read-only diagnostic callers (``shadow_forecast.py``, ``charts.py``).
    """
    day = day or datetime.datetime.now(lpc.LONDON_TZ).date()
    group_name, group_spec = load_forecast_group()
    base_detail = {"day": str(day), "group": group_name, "entries": {}}
    if group_spec.get("fallback"):
        base_detail["group_source"] = "code_fallback"
        base_detail["fallback_reason"] = group_spec.get("fallback_reason", "")
    try:
        raw_entries = fetch_forecast_entries(ha_env)
        hourly, detail = _planner.parse_forecast_entries(raw_entries, day, group_name, group_spec)
    except Exception as e:
        print(f"Warning: Forecast.Solar WebSocket query failed ({e}).", file=sys.stderr)
        if raise_on_error:
            raise
        return ({}, base_detail) if return_detail else {}
    return (hourly, detail) if return_detail else hourly


def solar_calibration_factor(min_days=SOLAR_FACTOR_MIN_DAYS, max_days=SOLAR_FACTOR_MAX_DAYS, clamp=SOLAR_FACTOR_CLAMP):
    """Scale factor from observed yield vs raw forecast, learned from the trial log.

    Returns (factor, n_days_used, source). Only rows written by the current
    parser version are trusted: version 1 rows recorded a stale curve, so their
    ratio is meaningless as calibration data. Prefers `expected_solar_raw_kwh`
    (schema v7, #55); for pre-v7 rows where it is NULL, reconstructs raw solar
    from PASS_1 `solar_calibration_factor` in `optimizer_history`. Defaults to
    1.0 until min_days usable days exist, and clamps to `clamp` so one anomalous
    day cannot drive the planner to something unsafe.
    """
    try:
        rows = lpc.db_trial_grading_rows()
    except (OSError, RuntimeError, sqlite3.Error) as err:
        if not getattr(solar_calibration_factor, "_warned", False):
            print(f"WARNING: store read failed for calibration: {err}", file=sys.stderr)
            solar_calibration_factor._warned = True  # type: ignore[attr-defined]
        return 1.0, 0, "store_error"

    if any(r.get("expected_solar_raw_kwh") in (None, "") for r in rows):
        try:
            cal_by_day = ldb.pass1_calibration_by_day()
        except (OSError, RuntimeError, sqlite3.Error):
            cal_by_day = {}
        if cal_by_day:
            enriched: list[dict[str, Any]] = []
            for r in rows:
                if r.get("expected_solar_raw_kwh") in (None, "") and r.get("solar_calibration_factor") in (None, ""):
                    day_key = r.get("operating_day")
                    prior = cal_by_day.get(day_key) if isinstance(day_key, str) else None
                    if prior is not None:
                        item = dict(r)
                        item["solar_calibration_factor"] = prior
                        enriched.append(item)
                        continue
                enriched.append(r)
            rows = enriched

    return _planner.compute_solar_calibration_factor(
        rows,
        current_parser_version=lpc.FORECAST_PARSER_VERSION,
        min_days=min_days,
        max_days=max_days,
        clamp=clamp,
    )


def write_plan_artifact(plan, path=None):
    """Persist the machine-readable plan Stage 2 executes and Stage 0 scores."""
    try:
        return lpc.atomic_write_json(_cfg.plan_file(path, module_value=PLAN_FILE), plan)
    except OSError as e:
        print(f"Warning: failed to write plan artifact: {e}", file=sys.stderr)
        raise


def log_execution_csv(record):
    """Store one execution row.

    TASK-54: the history CSV is no longer written. The header guard that used to
    live here existed because the file was created under the 12-column v1 schema
    while the code wrote 20, so every row for months went in misaligned - a property
    of the file, not of the store, which has typed columns. `db_mirror_history`
    raises if the write does not land.
    """
    lpc.db_mirror_history(record)


def fetch_physical_soc(ha_env, *, return_detail=False):
    """Observed battery SoC from Home Assistant (single read point, testable).

    When `return_detail=True`, returns `(soc, anchor_source)` using HA's
    `attributes.estimate` flag (published by `ha_sync` from `warningCode` bit 0).
    Never infers staleness from `last_updated` alone due to HA change-only
    recorder semantics on flat plateaus (#195).
    """
    soc_req = urllib.request.Request(  # noqa: S310  # http/https URL from config or fixed endpoint
        f"{ha_env['HA_URL'].rstrip('/')}/api/states/sensor.luxpower_battery_soc",
        headers={"Authorization": "Bearer " + ha_env["HA_TOKEN"]},
    )
    with urllib.request.urlopen(soc_req, timeout=10) as res:  # noqa: S310  # http/https URL from config or fixed endpoint
        payload = json.loads(res.read().decode())
    if "state" not in payload:
        raise ValueError("HA SoC response has no state")
    soc = float(payload["state"])
    if not return_detail:
        return soc
    attrs = payload.get("attributes")
    is_estimated = isinstance(attrs, dict) and bool(attrs.get("estimate"))
    anchor_source = _planner.ANCHOR_SOURCE_ESTIMATED_BMS_DOWN if is_estimated else _planner.ANCHOR_SOURCE_PHYSICAL
    return soc, anchor_source


def _fetch_physical_soc_for_run(ha_env):
    """Fetch `(soc, anchor_source)` while tolerating bare-float test stubs (#195)."""
    try:
        res = fetch_physical_soc(ha_env, return_detail=True)
    except TypeError as exc:
        if "return_detail" not in str(exc):
            raise
        return float(fetch_physical_soc(ha_env)), _planner.ANCHOR_SOURCE_PHYSICAL
    if isinstance(res, tuple) and len(res) == 2:
        return float(res[0]), str(res[1])
    return float(res), _planner.ANCHOR_SOURCE_PHYSICAL


VALID_PASS_MODES: frozenset[str] = frozenset({"PASS_1_MORNING", "PASS_2_EVENING"})


def _publish_ha_sensors_checked(ha_env, updates):
    """Publish HA sensor updates and raise if any explicitly return False (#77).

    Checks ``result is False`` (not ``not result``) so test stubs returning ``None``
    (e.g. ``list.append`` in ``tests/test_planner_golden.py``) remain compatible.
    """
    failed: list[str] = []
    for entity_id, state_val, attrs in updates:
        result = update_ha_sensor(ha_env, entity_id, state_val, attrs)
        if result is False:
            failed.append(entity_id)
    if failed:
        print(
            f"ERROR: Failed to publish HA sensor(s): {', '.join(failed)}",
            file=sys.stderr,
        )
        lpc.log_event("ERROR", "ha_sensor_publish_failed", entities=failed)
        raise RuntimeError(f"Failed to publish HA sensor(s): {', '.join(failed)}")


def _record_soc_fallback(ha_env, mode, timestamp, exc):
    """Persist and publish the emergency fallback record when physical SoC cannot be read."""
    print(f"API TIMEOUT / FALLBACK TRIGGERED: Failed to fetch physical SoC ({exc})", file=sys.stderr)
    fallback_record = {
        "timestamp": timestamp,
        "execution_pass": mode,
        "physical_soc": None,
        "virtual_soc": None,
        "solar_forecast_today_kwh": None,
        "target_cutoff_soc": None,
        "ac_charge_action": None,
        "exportable_surplus_kwh": None,
        "export_target_watts": None,
        "arbitrage_viable": None,
        "estimated_savings_gbp": None,
        "status": "API_TIMEOUT_FALLBACK",
    }
    log_execution_csv(fallback_record)
    _publish_ha_sensors_checked(
        ha_env,
        [
            (
                "sensor.luxpower_optimizer_status",
                "API_TIMEOUT_FALLBACK",
                {"friendly_name": "LuxPower Optimizer Status"},
            )
        ],
    )
    return fallback_record


def _build_plan_artifact(
    ctx,
    *,
    anchor_soc,
    target_cutoff_soc,
    charge_window,
    expected_soc_1530,
    exportable_surplus_kwh,
    export_window,
    feasible,
    status,
    extra=None,
):
    """Construct the machine-readable plan artifact shared across Pass 1 and Pass 2."""
    return _planner.build_plan_artifact(
        ctx,
        anchor_soc=anchor_soc,
        target_cutoff_soc=target_cutoff_soc,
        charge_window=charge_window,
        expected_soc_1530=expected_soc_1530,
        exportable_surplus_kwh=exportable_surplus_kwh,
        export_window=export_window,
        feasible=feasible,
        status=status,
        allowlist=WRITE_ALLOWLIST,
        extra=extra,
    )


def _run_pass1(ctx):
    """Run PASS_1_MORNING charge planning, 15:30 simulation, and warning emission."""
    outcome = _planner.plan_pass1(
        ctx,
        forecast_parser_version=FORECAST_PARSER_VERSION,
        allowlist=WRITE_ALLOWLIST,
        offpeak_window=lpc.OFFPEAK_WINDOW,
    )
    for warning in outcome.warnings:
        print(warning, file=sys.stderr)
    return outcome.plan, outcome.record, outcome.next_virtual_state


def _run_pass2(ctx):
    """Run PASS_2_EVENING drift calibration, export sizing, and warning emission."""
    outcome = _planner.plan_pass2(
        ctx,
        forecast_parser_version=FORECAST_PARSER_VERSION,
        allowlist=WRITE_ALLOWLIST,
        peak_window=lpc.PEAK_WINDOW,
    )
    for warning in outcome.warnings:
        print(warning, file=sys.stderr)
    if str(outcome.record.get("status", "")).endswith("DEGRADED_NO_TWIN"):
        lpc.log_event(
            "WARNING",
            "pass2_degraded_no_twin",
            operating_day=str(ctx["operating_day"]),
            status=outcome.record["status"],
            last_update=ctx["virtual_state"].get("last_update"),
        )
    return outcome.plan, outcome.record, outcome.next_virtual_state


def _persist_and_publish(ha_env, mode, dry_run, plan, record, virtual_state=None):
    """Persist durable DB rows first, then write plan artifact, then publish HA sensors (#76, #77)."""
    log_execution_csv(record)
    # Mirror virtual state after the history row lands so db.upsert_virtual_state
    # resolves virtual_battery_state.run_id against the committed run.
    if virtual_state is not None:
        save_virtual_state(virtual_state)
    write_plan_artifact(plan)

    updates: list[tuple[str, object, dict]] = []
    # #73: Publish target_soc only when target_cutoff_soc is set (PASS_1), so the
    # owner-facing "Target Cutoff SoC" sensor keeps one meaning all day.
    if record.get("target_cutoff_soc") is not None:
        updates.append(
            (
                "sensor.luxpower_optimizer_target_soc",
                record["target_cutoff_soc"],
                {
                    "friendly_name": "LuxPower Optimizer Target Cutoff SoC",
                    "unit_of_measurement": "%",
                    "device_class": "battery",
                    "virtual_soc": record["virtual_soc"],
                    "physical_soc": record["physical_soc"],
                },
            )
        )
    updates.append(
        (
            "sensor.luxpower_optimizer_status",
            record["status"],
            {
                "friendly_name": "LuxPower Optimizer Status",
                "mode": mode,
                "ac_action": record["ac_charge_action"],
                "export_watts": record["export_target_watts"],
                "is_dry_run": dry_run,
            },
        )
    )
    updates.append(
        (
            "sensor.luxpower_optimizer_estimated_savings",
            record["estimated_savings_gbp"],
            {
                "friendly_name": "LuxPower Optimizer Estimated Savings",
                "unit_of_measurement": "£",
                "device_class": "monetary",
            },
        )
    )
    _publish_ha_sensors_checked(ha_env, updates)


def _fetch_tariffs_for_run(operating_day):
    """Fetch tariffs for `operating_day` (#99), tolerating narrow test stubs."""
    try:
        return get_live_tariffs(today=operating_day)
    except TypeError as exc:
        if "today" not in str(exc):
            raise
        return get_live_tariffs()


def _fetch_load_profile_for_run(ha_env, *, now=None):
    """Fetch load profile + provenance for `now` (#75, #99), tolerating narrow test monkeypatches."""
    try:
        res = get_historical_load_profile(ha_env, now=now, return_detail=True)
    except TypeError as exc:
        msg = str(exc)
        if "return_detail" not in msg and "now" not in msg:
            raise
        try:
            res = get_historical_load_profile(ha_env, return_detail=True)
        except TypeError as exc2:
            if "return_detail" not in str(exc2):
                raise
            return get_historical_load_profile(ha_env), "ha_history"
    if isinstance(res, tuple) and len(res) == 2:
        return res[0], str(res[1])
    return res, "ha_history"


def _fetch_solar_forecast_for_run(ha_env, *, operating_day):
    """Fetch hourly solar forecast for `operating_day` (#99, #74), tolerating narrow test stubs."""
    try:
        return get_hourly_solar_forecast(
            ha_env,
            day=operating_day,
            return_detail=True,
            raise_on_error=True,
        )
    except TypeError as exc:
        msg = str(exc)
        if "raise_on_error" not in msg and "day" not in msg:
            raise
        return get_hourly_solar_forecast(ha_env, return_detail=True)


def _run_post_pass_charts_hook():
    """Refresh the solar charts dashboard after a pass; non-fatal on failure."""
    try:
        from luxpower import charts

        charts.main()
    except Exception as exc:  # noqa: BLE001  # boundary fallback/logging
        print(f"Warning: post-pass charts hook failed ({exc})", file=sys.stderr)
        lpc.log_event("WARNING", "post_pass_charts_hook_failed", error=str(exc))


def _resolve_run_now(now):
    """Normalise an injected or default clock reading into a UTC-aware datetime."""
    return _planner.resolve_run_now(
        now,
        default_now=datetime.datetime.now(datetime.UTC),
        local_tz=lpc.LONDON_TZ,
    )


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
    if mode not in VALID_PASS_MODES:
        raise ValueError(f"Unsupported optimization mode: {mode!r}; expected one of {sorted(VALID_PASS_MODES)}")
    ha_env = load_ha_env()
    now = _resolve_run_now(now)
    operating_day = lpc.operating_day_for(now)
    timestamp = now.isoformat()
    virtual_state = load_virtual_state()

    try:
        physical_soc, anchor_source = _fetch_physical_soc_for_run(ha_env)
    except Exception as e:  # noqa: BLE001  # boundary fallback/logging
        return _record_soc_fallback(ha_env, mode, timestamp, e)

    tariffs = _fetch_tariffs_for_run(operating_day)
    load_profile, load_profile_source = _fetch_load_profile_for_run(ha_env, now=now)
    solar_forecast, forecast_detail = _fetch_solar_forecast_for_run(
        ha_env,
        operating_day=operating_day,
    )
    if not solar_forecast:
        print(
            f"ERROR: Solar forecast unavailable or empty for {operating_day.isoformat()}; aborting {mode}.",
            file=sys.stderr,
        )
        lpc.log_event(
            "ERROR",
            "solar_forecast_unavailable",
            operating_day=operating_day.isoformat(),
            mode=mode,
        )
        raise RuntimeError(f"Solar forecast unavailable or empty for {operating_day.isoformat()}")

    raw_forecast_kwh = round(sum(solar_forecast.values()), 2)
    solar_factor, calibration_days, calibration_source = solar_calibration_factor()

    default_tariffs = _planner.resolve_tariffs(operating_day)
    ctx = {
        "mode": mode,
        "dry_run": dry_run,
        "now": now,
        "operating_day": operating_day,
        "timestamp": timestamp,
        "code_version": lpc.code_version(),
        "physical_soc": physical_soc,
        "anchor_source": anchor_source,
        "virtual_state": virtual_state,
        "previous_virtual_end_of_day": virtual_state.get("virtual_soc_end_of_day"),
        "import_offpeak_p": tariffs["import_offpeak_p"],
        "import_day_p": tariffs.get("import_day_p", default_tariffs["import_day_p"]),
        "import_peak_p": tariffs.get("import_peak_p", default_tariffs["import_peak_p"]),
        "export_offpeak_p": tariffs.get("export_offpeak_p", default_tariffs["export_offpeak_p"]),
        "export_day_p": tariffs.get("export_day_p", default_tariffs["export_day_p"]),
        "export_peak_p": tariffs["export_peak_p"],
        "load_profile": load_profile,
        "load_profile_source": load_profile_source,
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
        "forced_discharge_reserve": forced_discharge_reserve_soc(load_profile, solar_forecast, solar_factor),
    }

    plan, record, next_virtual_state = _run_pass1(ctx) if mode == "PASS_1_MORNING" else _run_pass2(ctx)
    _persist_and_publish(ha_env, mode, dry_run, plan, record, virtual_state=next_virtual_state)
    return record
