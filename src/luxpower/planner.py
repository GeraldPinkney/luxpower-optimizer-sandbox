#!/usr/bin/env python3
"""Pure, deterministic battery/tariff/forecast planning engine (Issue #13).

Contains zero network, subprocess, environment, or filesystem I/O imports so the
core financial and safety math can be audited, type-checked, and unit-tested
without mocks or external state. I/O orchestration lives in ``luxpower.optimizer``.
"""
from __future__ import annotations

import datetime
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypedDict
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------------------
# Domain constants & policy thresholds (single source of truth for pure math)
# ---------------------------------------------------------------------------

# Only this group's entries contribute to the planner's solar forecast.
FORECAST_GROUP_NAME: str = "EW"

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


SOLAR_FACTOR_CLAMP: tuple[float, float] = (0.6, 1.8)
SOLAR_FACTOR_MIN_DAYS: int = 3
SOLAR_FACTOR_MAX_DAYS: int = 14
MAX_PLAUSIBLE_LOAD_W: float = 15000.0  # higher = sensor glitch, dropped not clamped

# Hardware & System Constants
BATTERY_CAPACITY_KWH: float = 10.0  # Usable battery capacity (kWh)
MIN_BUFFER_PERCENT: float = 20.0  # Minimum safety reserve floor (%) - agreed for 17-23 Oct trial

# Commanded forced-discharge floor: the trial's 20% safety floor plus a 5-point
# forecast-error margin, agreed 17 Oct. REVIEW when the evening SoC error rate
# falls under the Stage 1 gate threshold - until then the executor must refuse
# to command any limit below this, whatever the arithmetic says.
FORCED_DISCHARGE_MIN_SOC_PERCENT: float = 25.0
DEVICE_FORCED_DISCHARGE_SOC_LIMIT: float = 70.0  # HOLD_FORCED_DISCHG_SOC_LIMIT value pre-Stage-2
ETA_CHARGE: float = 0.94  # Battery charge efficiency
ETA_DISCHARGE: float = 0.92  # Battery discharge efficiency
ETA_RTL: float = ETA_CHARGE * ETA_DISCHARGE  # Round-trip efficiency (~86.5%)
INVERTER_MAX_POWER_W: float = 3000.0  # Max inverter charge/discharge power (W)

# Policy thresholds and simulation windows. These were inline literals; naming
# them keeps the trial's safety margins reviewable in one place. DRIFT_THRESHOLD_PCT
# is the same threshold the Stage 1 exit gate uses - one number, one name.
DRIFT_THRESHOLD_PCT: float = 5.0  # SoC drift (%) that triggers the calibration loop
CHARGE_SEARCH_STEP_KWH: float = 0.1  # grid-charge search granularity
DEFAULT_HOUR_FALLBACK_LOAD_KWH: float = 0.5  # scalar fallback when a partial load profile omits hour h
SIM_DAY_START_HOUR: int = 2  # trajectory simulation window start (02:00)
SIM_DAY_END_HOUR: int = 26  # exclusive: 02:00 next day (hours h % 24 cover 02:00->02:00, #101)
SIM_MORNING_END_HOUR: int = 16  # exclusive: morning plan -> 15:30 checkpoint
EXPORT_SPREAD_HOURS: float = 3.0  # hours an exportable surplus is assumed to spread over
MIN_EXPORTABLE_KWH: float = 0.5  # below this, exporting is not worth attempting

# Where the morning plan starts from. Recorded in the plan artifact because Stage 2
# and the trial scoring read it to know whether an expectation was anchored on the
# observed physical SoC or on the simulated twin state.
ANCHOR_SOURCE_PHYSICAL: str = "physical"
ANCHOR_SOURCE_ESTIMATED_BMS_DOWN: str = "estimated_bms_down"

# Operating windows and local timezone
OFFPEAK_WINDOW: tuple[int, int] = (2, 5)
AC_CHARGE_START_OFFSET_MINUTES: int = 5  # Inverter AC charge starts at 02:05 so Pass 1 writes at 02:00 (#64)
PEAK_WINDOW: tuple[int, int] = (16, 19)
LONDON_TZ: ZoneInfo = ZoneInfo("Europe/London")

# Octopus Flux Price Schedule (p/kWh, inc. VAT, GSP _H Southern England — verified via
# Octopus Energy public API products FLUX-IMPORT-23-02-14 & FLUX-EXPORT-23-02-14)
TARIFF_TRANSITION_DATE: datetime.date = datetime.date(2026, 10, 19)
OCTOPUS_FLUX_SCHEDULE: dict[str, dict[str, float]] = {
    "PRE_OCT_19_2026": {
        "import_offpeak_p": 14.608,
        "import_day_p": 24.337,
        "import_peak_p": 34.076,
        "export_offpeak_p": 4.744,
        "export_day_p": 10.078,
        "export_peak_p": 29.005,
    },
    "POST_OCT_19_2026": {
        "import_offpeak_p": 16.088,
        "import_day_p": 26.645,
        "import_peak_p": 37.203,
        "export_offpeak_p": 4.696,
        "export_day_p": 11.060,
        "export_peak_p": 30.164,
    },
}

# Default Fallback Tariffs (p/kWh)
IMPORT_TARIFF_OFFPEAK_P: float = 16.09  # Off-peak import rate (p/kWh)
EXPORT_TARIFF_PEAK_P: float = 30.16  # Peak export rate (p/kWh)

# Fallback Baseload (kWh per hour)
DEFAULT_HOURLY_LOAD_KWH: dict[int, float] = {
    0: 0.35, 1: 0.35, 2: 0.35, 3: 0.35, 4: 0.35, 5: 0.40,
    6: 0.60, 7: 0.80, 8: 0.70, 9: 0.50, 10: 0.45, 11: 0.45,
    12: 0.50, 13: 0.50, 14: 0.50, 15: 0.60, 16: 0.80, 17: 1.20,
    18: 1.50, 19: 1.20, 20: 0.90, 21: 0.70, 22: 0.50, 23: 0.40,
}


# ---------------------------------------------------------------------------
# Typed structures
# ---------------------------------------------------------------------------

class TariffSchedule(TypedDict):
    """Resolved Octopus Flux tariff rates and active tier name."""

    import_offpeak_p: float
    import_day_p: float
    import_peak_p: float
    export_offpeak_p: float
    export_day_p: float
    export_peak_p: float
    schedule_tier: str


@dataclass(frozen=True)
class PassOutcome:
    """Pure result of planning Pass 1 or Pass 2, with any operator warnings."""

    plan: dict[str, Any]
    record: dict[str, Any]
    next_virtual_state: dict[str, Any]
    warnings: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Pure internal helpers
# ---------------------------------------------------------------------------

def _local_hour(ts_iso: str) -> int:
    """Hour-of-day in the timestamp's own offset (Forecast.Solar stamps local)."""
    return datetime.datetime.fromisoformat(ts_iso).hour


def _local_date(ts_iso: str) -> datetime.date:
    return datetime.datetime.fromisoformat(ts_iso).date()


def _operating_day_from_iso(ts_iso: Any) -> datetime.date | None:
    """Pure operating-day derivation for a timestamp string (02:00 Europe/London boundary, #56)."""
    if not isinstance(ts_iso, str) or not ts_iso.strip():
        return None
    try:
        parsed = datetime.datetime.fromisoformat(ts_iso.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=LONDON_TZ)
    local = parsed.astimezone(LONDON_TZ)
    if local.hour < SIM_DAY_START_HOUR:
        return (local - datetime.timedelta(days=1)).date()
    return local.date()


def watts_interval_hours(stamps: Sequence[str]) -> dict[str, float]:
    """Derive per-stamp interval widths (hours) for sorted ``watts`` timestamps (#119).

    Uses consecutive timestamp deltas converted to UTC (PEP 495 DST-safe), capped at
    ``1.0 h`` so multi-hour gaps do not inflate power readings. Single-stamp inputs
    default to ``1.0 h``, and the final stamp reuses the preceding interval width.
    """
    if not stamps:
        return {}
    parsed: list[tuple[str, datetime.datetime]] = []
    for ts in stamps:
        dt = datetime.datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        if dt.tzinfo is not None and dt.utcoffset() is not None:
            dt = dt.astimezone(datetime.UTC)
        parsed.append((ts, dt))
    parsed.sort(key=lambda item: item[1])
    if len(parsed) == 1:
        return {parsed[0][0]: 1.0}

    widths: dict[str, float] = {}
    last_dt = 1.0
    for idx in range(len(parsed) - 1):
        delta_h = (parsed[idx + 1][1] - parsed[idx][1]).total_seconds() / 3600.0
        dt_h = min(delta_h, 1.0) if delta_h > 0.0 else 1.0
        widths[parsed[idx][0]] = dt_h
        last_dt = dt_h
    widths[parsed[-1][0]] = last_dt
    return widths


def _median(values: Sequence[float | None]) -> float | None:
    """Median without pulling in statistics."""
    vals = sorted(v for v in values if v is not None and not math.isnan(v))
    if not vals:
        return None
    mid = len(vals) // 2
    if len(vals) % 2:
        return vals[mid]
    return (vals[mid - 1] + vals[mid]) / 2.0


def _is_current_forecast_parser(value: Any, current_version: int) -> bool:
    """True when *value* matches *current_version* (e.g. '3' or '3.0')."""
    text = str(value if value is not None else "").strip()
    return text in (str(current_version), f"{current_version}.0")


# ---------------------------------------------------------------------------
# Pure financial, reserve, tariff, and trajectory calculations
# ---------------------------------------------------------------------------

def arbitrage_savings_gbp(
    energy_kwh: float,
    export_peak_p: float,
    import_offpeak_p: float,
) -> float:
    """Cash value of moving `energy_kwh` from off-peak import to peak export.

    Only ETA_RTL of a charged kWh reaches the grid, so the export leg is worth
    export_peak_p * ETA_RTL; the import leg was paid at the full meter price. May be
    negative - a real loss, reported not clamped.
    """
    return round((energy_kwh * (export_peak_p * ETA_RTL - import_offpeak_p)) / 100.0, 2)


def is_arbitrage_profitable(
    export_peak_p: float,
    import_offpeak_p: float,
    eta_rtl: float = ETA_RTL,
) -> bool:
    """True when peak export net of round-trip losses beats off-peak import."""
    return (export_peak_p * eta_rtl) > import_offpeak_p


def effective_export_kwh(
    exportable_kwh: float | None,
    eval_soc: float | None,
    floor_percent: float | None,
    capacity_kwh: float | None = BATTERY_CAPACITY_KWH,
    eta_discharge: float | None = ETA_DISCHARGE,
) -> float | None:
    """Export achievable from `eval_soc` while respecting `floor_percent`.

    None if any input is None (unknown is not zero), else
    max(0, min(exportable_kwh, capacity_kwh * (eval_soc - floor_percent) / 100 * eta_discharge)),
    rounded to 3 dp. Discharge efficiency, not round trip.
    """
    if (
        exportable_kwh is None
        or eval_soc is None
        or floor_percent is None
        or capacity_kwh is None
        or eta_discharge is None
    ):
        return None
    floor_cap = max(0.0, capacity_kwh * (eval_soc - floor_percent) / 100.0 * eta_discharge)
    return round(max(0.0, min(float(exportable_kwh), floor_cap)), 3)


def forced_discharge_reserve_soc(
    load_profile: Mapping[int, float],
    solar_forecast: Mapping[int, float],
    solar_factor: float,
    floor_percent: float | None = None,
    start_hour: int = 19,
    end_hour: int = 2,
) -> float:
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
        net = (
            load_profile.get(h, DEFAULT_HOUR_FALLBACK_LOAD_KWH)
            - solar_forecast.get(h, 0.0) * solar_factor
        )
        if net > 0:
            demand_kwh += net / ETA_DISCHARGE
    reserve_kwh = demand_kwh + (BATTERY_CAPACITY_KWH * floor_percent / 100.0)
    return min(
        100.0,
        max(floor_percent, round(reserve_kwh / BATTERY_CAPACITY_KWH * 100.0, 1)),
    )


def resolve_tariffs(
    today: datetime.date,
    *,
    import_offpeak_override: float | None = None,
    import_day_override: float | None = None,
    import_peak_override: float | None = None,
    export_offpeak_override: float | None = None,
    export_day_override: float | None = None,
    export_peak_override: float | None = None,
) -> TariffSchedule:
    """Resolve Octopus Flux tariffs for *today* with optional explicit overrides."""
    tier = "POST_OCT_19_2026" if today >= TARIFF_TRANSITION_DATE else "PRE_OCT_19_2026"
    schedule = OCTOPUS_FLUX_SCHEDULE[tier]
    return {
        "import_offpeak_p": (
            import_offpeak_override
            if import_offpeak_override is not None
            else schedule["import_offpeak_p"]
        ),
        "import_day_p": (
            import_day_override
            if import_day_override is not None
            else schedule["import_day_p"]
        ),
        "import_peak_p": (
            import_peak_override
            if import_peak_override is not None
            else schedule["import_peak_p"]
        ),
        "export_offpeak_p": (
            export_offpeak_override
            if export_offpeak_override is not None
            else schedule["export_offpeak_p"]
        ),
        "export_day_p": (
            export_day_override
            if export_day_override is not None
            else schedule["export_day_p"]
        ),
        "export_peak_p": (
            export_peak_override
            if export_peak_override is not None
            else schedule["export_peak_p"]
        ),
        "schedule_tier": tier,
    }


def flux_rates_for_hour(hour: int, tariffs: Mapping[str, float]) -> tuple[float, float]:
    """Return `(import_rate_p, export_rate_p)` for local hour `0..23` under Octopus Flux."""
    h = hour % 24
    if OFFPEAK_WINDOW[0] <= h < OFFPEAK_WINDOW[1]:
        return float(tariffs["import_offpeak_p"]), float(tariffs["export_offpeak_p"])
    if PEAK_WINDOW[0] <= h < PEAK_WINDOW[1]:
        return float(tariffs["import_peak_p"]), float(tariffs["export_peak_p"])
    return float(tariffs["import_day_p"]), float(tariffs["export_day_p"])


def _step_self_consumption(
    e_bat: float,
    net_ac: float,
    min_buffer_kwh: float,
    imp_rate_p: float,
    exp_rate_p: float,
) -> tuple[float, float]:
    """Advance battery energy `e_bat` by one hour of net AC (`solar - load`).

    Returns `(next_e_bat, hour_bill_pence)`. Excess solar charges up to
    `BATTERY_CAPACITY_KWH` and spills to grid export; deficits discharge down to
    `min_buffer_kwh` and import unmet load from the grid.
    """
    if net_ac >= 0.0:
        room_dc = max(0.0, BATTERY_CAPACITY_KWH - e_bat)
        absorbed_ac = min(net_ac, room_dc / ETA_CHARGE)
        next_e_bat = min(BATTERY_CAPACITY_KWH, e_bat + absorbed_ac * ETA_CHARGE)
        spilled_ac = max(0.0, net_ac - absorbed_ac)
        return next_e_bat, -(spilled_ac * exp_rate_p)
    needed_ac = -net_ac
    available_dc = max(0.0, e_bat - min_buffer_kwh)
    delivered_ac = min(needed_ac, available_dc * ETA_DISCHARGE)
    floor_dc = min(e_bat, min_buffer_kwh)
    next_e_bat = max(floor_dc, e_bat - delivered_ac / ETA_DISCHARGE)
    grid_imp_ac = max(0.0, needed_ac - delivered_ac)
    return next_e_bat, grid_imp_ac * imp_rate_p


def estimate_operating_day_bill(
    *,
    start_soc: float,
    required_grid_charge: float,
    ac_action: str,
    solar_forecast: Mapping[int, float],
    load_profile: Mapping[int, float],
    solar_factor: float,
    min_buffer_kwh: float,
    forced_discharge_reserve: float,
    dry_run: bool,
    tariffs: Mapping[str, float],
    offpeak_window: tuple[int, int] = OFFPEAK_WINDOW,
    peak_window: tuple[int, int] = PEAK_WINDOW,
) -> tuple[float, float, float]:
    """Estimate Option A `(planned_bill_gbp, baseline_bill_gbp, bill_delta_gbp)` (#123).

    Simulates the 24h operating day `02:00 -> 02:00` (`raw_h in 2..25`) against a
    "no-battery / solar-only" counterfactual using all 6 Octopus Flux tariff bands,
    providing an apples-to-apples day-ahead expectation for `actual_bill_gbp`,
    `baseline_bill_gbp`, and `bill_delta_gbp`.
    """
    baseline_p = 0.0
    for raw_h in range(SIM_DAY_START_HOUR, SIM_DAY_END_HOUR):
        h = raw_h % 24
        sol_kwh = solar_forecast.get(h, 0.0) * solar_factor
        load_kwh = load_profile.get(h, DEFAULT_HOUR_FALLBACK_LOAD_KWH)
        imp_p, exp_p = flux_rates_for_hour(h, tariffs)
        baseline_p += max(0.0, load_kwh - sol_kwh) * imp_p - max(0.0, sol_kwh - load_kwh) * exp_p

    e_bat = (start_soc / 100.0) * BATTERY_CAPACITY_KWH
    planned_p = 0.0
    ac_charging = ac_action == "ENABLED" and required_grid_charge > 0.0

    if ac_charging:
        room_dc = max(0.0, BATTERY_CAPACITY_KWH - e_bat)
        charge_ac = min(required_grid_charge, room_dc / ETA_CHARGE)
        e_bat = min(BATTERY_CAPACITY_KWH, e_bat + charge_ac * ETA_CHARGE)
        planned_p += charge_ac * float(tariffs["import_offpeak_p"])
        for h in range(offpeak_window[0], offpeak_window[1]):
            sol_kwh = solar_forecast.get(h, 0.0) * solar_factor
            load_kwh = load_profile.get(h, DEFAULT_HOUR_FALLBACK_LOAD_KWH)
            imp_p, exp_p = flux_rates_for_hour(h, tariffs)
            net_ac = sol_kwh - load_kwh
            planned_p += max(0.0, -net_ac) * imp_p - max(0.0, net_ac) * exp_p
        sim_start = offpeak_window[1]
    else:
        sim_start = SIM_DAY_START_HOUR

    for raw_h in range(sim_start, SIM_DAY_END_HOUR):
        h = raw_h % 24
        if raw_h == peak_window[0]:
            net_demand_16_to_02 = sum(
                max(
                    0.0,
                    load_profile.get(eh, DEFAULT_HOUR_FALLBACK_LOAD_KWH)
                    - (solar_forecast.get(eh, 0.0) * solar_factor),
                )
                for eh in list(range(peak_window[0], 24)) + [0, 1]
            )
            evening_dc_demand = net_demand_16_to_02 / ETA_DISCHARGE
            exportable_dc = max(0.0, e_bat - evening_dc_demand - min_buffer_kwh)
            profitable = is_arbitrage_profitable(
                float(tariffs["export_peak_p"]), float(tariffs["import_offpeak_p"])
            )
            export_floor_pct = (
                max(float(forced_discharge_reserve), DEVICE_FORCED_DISCHARGE_SOC_LIMIT)
                if dry_run
                else max(float(forced_discharge_reserve), FORCED_DISCHARGE_MIN_SOC_PERCENT)
            )
            floor_cap_dc = max(0.0, e_bat - (export_floor_pct / 100.0) * BATTERY_CAPACITY_KWH)
            max_export_dc = (INVERTER_MAX_POWER_W / 1000.0) * EXPORT_SPREAD_HOURS / ETA_DISCHARGE
            if exportable_dc > MIN_EXPORTABLE_KWH and profitable:
                planned_export_dc = min(exportable_dc, floor_cap_dc, max_export_dc)
                e_bat = max(0.0, e_bat - planned_export_dc)
                planned_p -= (planned_export_dc * ETA_DISCHARGE) * float(tariffs["export_peak_p"])

        sol_kwh = solar_forecast.get(h, 0.0) * solar_factor
        load_kwh = load_profile.get(h, DEFAULT_HOUR_FALLBACK_LOAD_KWH)
        imp_p, exp_p = flux_rates_for_hour(h, tariffs)
        e_bat, hour_p = _step_self_consumption(e_bat, sol_kwh - load_kwh, min_buffer_kwh, imp_p, exp_p)
        planned_p += hour_p

    return (
        round(planned_p / 100.0, 2),
        round(baseline_p / 100.0, 2),
        round((baseline_p - planned_p) / 100.0, 2),
    )


def _tariffs_from_ctx(ctx: Mapping[str, Any]) -> dict[str, float]:
    """Extract all 6 Flux tariff rates from `ctx`, falling back to `resolve_tariffs`."""
    op_day = ctx["operating_day"]
    day = (
        op_day
        if isinstance(op_day, datetime.date)
        else datetime.date.fromisoformat(str(op_day))
    )
    defaults = resolve_tariffs(day)
    return {
        "import_offpeak_p": float(ctx.get("import_offpeak_p", defaults["import_offpeak_p"])),
        "import_day_p": float(ctx.get("import_day_p", defaults["import_day_p"])),
        "import_peak_p": float(ctx.get("import_peak_p", defaults["import_peak_p"])),
        "export_offpeak_p": float(ctx.get("export_offpeak_p", defaults["export_offpeak_p"])),
        "export_day_p": float(ctx.get("export_day_p", defaults["export_day_p"])),
        "export_peak_p": float(ctx.get("export_peak_p", defaults["export_peak_p"])),
    }


def resolve_forecast_fallback_group(
    reason: str,
    fallback_group: tuple[str, Mapping[str, Any]] | None = FORECAST_FALLBACK_GROUP,
    default_group_name: str = FORECAST_GROUP_NAME,
) -> tuple[str, dict[str, Any]]:
    """The EW group held in code, used when the config cannot be trusted.

    P-65: returns (name, spec) with ``fallback: True`` so callers can tell a
    narrowed-in-code forecast from a configured one. Raises rather than let the
    caller fall back to summing every Forecast.Solar entry (the P-46 defect
    that over-forecast by 40-80% by adding the south baseline to both EW planes).
    """
    spec: dict[str, Any] = (
        dict(fallback_group[1])
        if fallback_group and len(fallback_group) > 1 and fallback_group[1]
        else {}
    )
    entries = [e for e in (spec.get("entries") or []) if e]
    if not entries:
        raise ForecastGroupConfigError(
            f"forecast group config unusable ({reason}) and no EW entries are "
            "held in code; refusing to forecast instead of summing every "
            "Forecast.Solar entry (P-46)"
        )
    cap_w = spec.get("cap_w")
    group_name = (fallback_group[0] if fallback_group else "") or default_group_name
    return (
        group_name,
        {
            "entries": entries,
            "forecast_scale": float(spec.get("forecast_scale") or 1.0),
            "cap_w": float(cap_w) if cap_w else None,
            "fallback": True,
            "fallback_reason": reason,
        },
    )


def parse_forecast_entries(
    entries: Sequence[tuple[str, Mapping[str, Any]]],
    day: datetime.date,
    group_name: str,
    group_spec: Mapping[str, Any],
) -> tuple[dict[int, float], dict[str, Any]]:
    """Filter, accumulate, scale, and AC-cap raw Forecast.Solar entries for *day*.

    Same accounting order as the plane probe (P-46 / P-65): filter stamps to
    *day*, prefer ``wh_period`` over ``watts``, accumulate across group entries,
    multiply by ``forecast_scale``, cap each hour at ``cap_w / 1000``, and round
    to 3 dp.
    """
    hourly: dict[int, float] = {}
    detail: dict[str, Any] = {"day": str(day), "group": group_name, "entries": {}}
    if group_spec.get("fallback"):
        detail["group_source"] = "code_fallback"
        detail["fallback_reason"] = group_spec.get("fallback_reason", "")

    allowed_entries = group_spec["entries"]
    for entry_id, resp in entries:
        if entry_id not in allowed_entries:
            detail["entries"][entry_id[:12]] = {
                "used": False,
                "reason": f"not in '{group_name}' group",
            }
            continue
        wh = resp.get("wh_period", {}) or {}
        watts = resp.get("watts", {}) or {}
        stamps = sorted(set(list(wh.keys()) + list(watts.keys())))
        dates = sorted({_local_date(ts).isoformat() for ts in stamps})
        day_watts_stamps = [ts for ts in watts if _local_date(ts) == day]
        watts_dt = watts_interval_hours(day_watts_stamps)
        used = 0
        total_kwh = 0.0
        for ts in stamps:
            if _local_date(ts) != day:
                continue
            # wh_period is integrated Wh for the bucket; when falling back to watts
            # (instantaneous/average W), multiply by derived interval width (#119).
            raw_wh = (
                float(wh[ts])
                if ts in wh
                else float(watts.get(ts, 0.0)) * watts_dt.get(ts, 1.0)
            )
            kwh = raw_wh / 1000.0
            h = _local_hour(ts)
            hourly[h] = hourly.get(h, 0.0) + kwh
            used += 1
            total_kwh += kwh
        detail["entries"][entry_id[:12]] = {
            "used": True,
            "stamps": len(stamps),
            "dates_seen": dates,
            "stamps_used_for_day": used,
            "total_kwh_this_day": round(total_kwh, 3),
            "stale": bool(dates) and day.isoformat() not in dates,
        }

    scale = float(group_spec["forecast_scale"])
    cap_w = group_spec["cap_w"]
    cap_kwh = float(cap_w) / 1000.0 if cap_w else None
    hourly = {h: kwh * scale for h, kwh in hourly.items()}
    if cap_kwh:
        hourly = {h: min(kwh, cap_kwh) for h, kwh in hourly.items()}
    detail["scale"] = scale
    detail["cap_w"] = cap_w

    hourly = {h: round(v, 3) for h, v in hourly.items()}
    return hourly, detail


def compute_solar_calibration_factor(
    rows: Sequence[Mapping[str, Any]],
    *,
    current_parser_version: int,
    min_days: int = SOLAR_FACTOR_MIN_DAYS,
    max_days: int = SOLAR_FACTOR_MAX_DAYS,
    clamp: tuple[float, float] = SOLAR_FACTOR_CLAMP,
) -> tuple[float, int, str]:
    """Compute bounded median observed/forecast solar scale factor from trial rows."""
    if not rows:
        return 1.0, 0, "no_trial_log"

    ratios: list[float] = []
    for row in rows:
        # Strict: only rows explicitly stamped with the current parser version
        # count. Legacy rows have no column at all (None), and treating them as
        # usable re-admits the stale-forecast data this filter exists to exclude.
        version = str(row.get("forecast_parser_version") or "").strip()
        if not _is_current_forecast_parser(version, current_parser_version):
            continue
        if "NO_PASS1_ROW" in str(row.get("notes") or ""):
            continue
        if str(row.get("data_quality") or "MEASURED").strip().upper() == "FAULTED":
            continue
        try:
            raw_val = row.get("expected_solar_raw_kwh")
            if raw_val not in (None, ""):
                expected = float(raw_val)
            else:
                # Pre-v7 trial rows only stored calibrated expected_solar_kwh; undo the
                # PASS_1 solar_calibration_factor when supplied so feedback regresses
                # on raw forecast (converging to true bias r instead of sqrt(r), #55).
                expected = float(row["expected_solar_kwh"])
                prior_factor_val = row.get("solar_calibration_factor")
                if prior_factor_val not in (None, ""):
                    prior_factor = float(prior_factor_val)
                    if prior_factor > 0:
                        expected = expected / prior_factor
            actual = float(row["actual_solar_kwh"])
        except (KeyError, TypeError, ValueError):
            continue
        if expected <= 0.5 or actual <= 0.05:  # near-zero forecasts/actuals make the ratio meaningless
            continue
        ratios.append(actual / expected)

    ratios = ratios[-max_days:]
    if len(ratios) < min_days:
        return 1.0, len(ratios), "insufficient_days"
    med = _median(ratios)
    if med is None:
        return 1.0, 0, "insufficient_days"
    factor = max(clamp[0], min(clamp[1], med))
    return round(factor, 3), len(ratios), "trial_log"


def max_offpeak_ac_charge_kwh(
    offpeak_window: tuple[int, int] = OFFPEAK_WINDOW,
) -> float:
    """Maximum AC energy (kWh) the inverter can draw across `offpeak_window` (#70)."""
    hours = (offpeak_window[1] - offpeak_window[0]) % 24
    return hours * (INVERTER_MAX_POWER_W / 1000.0)


def _charge_candidates(max_ac_kwh: float) -> list[float]:
    steps = int(round(max_ac_kwh / CHARGE_SEARCH_STEP_KWH)) + 1
    return [round(x * CHARGE_SEARCH_STEP_KWH, 6) for x in range(0, steps)]


def _evaluate_pass1_trajectory(
    start_soc: float,
    target_charge: float,
    solar_forecast: Mapping[int, float],
    load_profile: Mapping[int, float],
    solar_factor: float,
    min_buffer_kwh: float,
    offpeak_window: tuple[int, int] = OFFPEAK_WINDOW,
) -> tuple[float, float]:
    """Return `(total_deficit_kwh, min_e_bat_kwh)` over the 02:00->02:00 operating day.

    #54: When `target_charge > 0.0`, AC charging is active across `offpeak_window`
    so grid pass-through supplies house load (hours 2-4 are not debited from the
    battery). When `target_charge == 0.0` (AC charge DISABLED), the battery serves
    house load from `SIM_DAY_START_HOUR` (02:00).
    #101: Horizon runs through `SIM_DAY_END_HOUR` (26 -> 02:00 next day, `h % 24`).
    """
    e_bat = (start_soc / 100.0) * BATTERY_CAPACITY_KWH + (target_charge * ETA_CHARGE)
    e_bat = min(BATTERY_CAPACITY_KWH, e_bat)

    min_e = e_bat
    total_deficit = max(0.0, min_buffer_kwh - e_bat)
    start_h = offpeak_window[1] if target_charge > 0.0 else SIM_DAY_START_HOUR
    for raw_h in range(start_h, SIM_DAY_END_HOUR):
        h = raw_h % 24
        solar_kwh = solar_forecast.get(h, 0.0) * solar_factor
        load_kwh = load_profile.get(h, DEFAULT_HOUR_FALLBACK_LOAD_KWH)
        net = solar_kwh - load_kwh
        e_bat = (
            min(BATTERY_CAPACITY_KWH, e_bat + (net * ETA_CHARGE))
            if net >= 0
            else e_bat + (net / ETA_DISCHARGE)
        )
        if e_bat < min_e:
            min_e = e_bat
        if e_bat < min_buffer_kwh:
            total_deficit += min_buffer_kwh - e_bat
    return total_deficit, min_e


def required_grid_charge_for(
    start_soc: float,
    solar_forecast: Mapping[int, float],
    load_profile: Mapping[int, float],
    solar_factor: float,
    min_buffer_kwh: float,
    *,
    offpeak_window: tuple[int, int] = OFFPEAK_WINDOW,
) -> float | None:
    """Smallest off-peak AC grid charge (kWh) that keeps the reserve intact all day.

    Scans charge targets in `CHARGE_SEARCH_STEP_KWH` steps up to the inverter's
    AC charge limit (`max_offpeak_ac_charge_kwh`, #70) across the `02:00->02:00`
    operating day (#101). Skips debiting off-peak house load when AC charging is
    active (`target_charge > 0.0`) and debits it when `target_charge == 0.0` (#54).
    Returns None when no achievable target preserves `min_buffer_kwh`.
    """
    max_ac_kwh = max_offpeak_ac_charge_kwh(offpeak_window)
    for target_charge in _charge_candidates(max_ac_kwh):
        deficit, min_e = _evaluate_pass1_trajectory(
            start_soc,
            target_charge,
            solar_forecast,
            load_profile,
            solar_factor,
            min_buffer_kwh,
            offpeak_window=offpeak_window,
        )
        if deficit == 0.0 and min_e >= min_buffer_kwh:
            return target_charge
    return None


def best_infeasible_grid_charge_for(
    start_soc: float,
    solar_forecast: Mapping[int, float],
    load_profile: Mapping[int, float],
    solar_factor: float,
    min_buffer_kwh: float,
    *,
    offpeak_window: tuple[int, int] = OFFPEAK_WINDOW,
) -> tuple[float, bool]:
    """Smallest achievable AC charge minimizing reserve shortfall on an infeasible day (#101, #70).

    Returns `(charge_kwh, hit_full_or_power_cap)`. When midday solar saturates the
    battery to 100% before an unavoidable evening/overnight shortfall, returns the
    smallest off-peak charge that eliminates avoidable morning deficits without
    wasting overnight grid import (`hit_full_or_power_cap = False`). When every
    additional kWh helps up to full charge or the 3 kW AC cap, returns
    `min(charge_to_100, max_ac_kwh)` with `hit_full_or_power_cap = True`.
    """
    charge_to_100 = max(
        0.0,
        (BATTERY_CAPACITY_KWH - (start_soc / 100.0) * BATTERY_CAPACITY_KWH) / ETA_CHARGE,
    )
    max_ac_kwh = max_offpeak_ac_charge_kwh(offpeak_window)
    max_achievable_ac = min(charge_to_100, max_ac_kwh)

    candidates = [c for c in _charge_candidates(max_ac_kwh) if c < max_achievable_ac - 1e-9]
    candidates.append(max_achievable_ac)

    best_charge = candidates[0]
    best_score: tuple[float, float] | None = None
    for target_charge in candidates:
        deficit, min_e = _evaluate_pass1_trajectory(
            start_soc,
            target_charge,
            solar_forecast,
            load_profile,
            solar_factor,
            min_buffer_kwh,
            offpeak_window=offpeak_window,
        )
        score = (round(deficit, 9), -round(min_e, 9))
        if best_score is None or score < best_score:
            best_score = score
            best_charge = target_charge

    hit_cap = abs(best_charge - max_achievable_ac) <= 1e-9
    return best_charge, hit_cap


def simulate_morning_to_1530_with_deficit(
    target_cutoff_soc: float,
    solar_forecast: Mapping[int, float],
    load_profile: Mapping[int, float],
    solar_factor: float,
    min_buffer_kwh: float,
    *,
    start_hour: int = 5,
) -> tuple[float, float]:
    """Simulate virtual battery trajectory from `start_hour` to 15:30 (#98, #71).

    Integrates full hours ``start_hour..14`` and half-weight hour ``15`` (15:00->15:30).
    Clamps battery energy at the physical ``0.0 kWh`` floor rather than ``min_buffer_kwh``
    so infeasible days do not artificially pin at 20.0%, and returns ``(soc_1530, deficit_kwh)``
    where ``deficit_kwh`` is accumulated DC shortfall below ``0.0 kWh`` (3 dp).
    """
    _ = min_buffer_kwh  # retained in signature for backward compatibility
    v_bat = (target_cutoff_soc / 100.0) * BATTERY_CAPACITY_KWH
    deficit_kwh = 0.0
    for h in range(start_hour, SIM_MORNING_END_HOUR):
        weight = 0.5 if h == SIM_MORNING_END_HOUR - 1 else 1.0
        solar_kwh = solar_forecast.get(h, 0.0) * solar_factor * weight
        load_kwh = load_profile.get(h, DEFAULT_HOUR_FALLBACK_LOAD_KWH) * weight
        net = solar_kwh - load_kwh
        if net >= 0:
            v_bat = min(BATTERY_CAPACITY_KWH, v_bat + (net * ETA_CHARGE))
        else:
            next_bat = v_bat + (net / ETA_DISCHARGE)
            if next_bat < 0.0:
                deficit_kwh += -next_bat
                v_bat = 0.0
            else:
                v_bat = next_bat
    return round((v_bat / BATTERY_CAPACITY_KWH) * 100.0, 1), round(deficit_kwh, 3)


def simulate_morning_to_1530(
    target_cutoff_soc: float,
    solar_forecast: Mapping[int, float],
    load_profile: Mapping[int, float],
    solar_factor: float,
    min_buffer_kwh: float,
    *,
    start_hour: int = 5,
) -> float:
    """Simulate the virtual battery trajectory from `start_hour` to the 15:30 checkpoint."""
    soc_1530, _ = simulate_morning_to_1530_with_deficit(
        target_cutoff_soc,
        solar_forecast,
        load_profile,
        solar_factor,
        min_buffer_kwh,
        start_hour=start_hour,
    )
    return soc_1530


def build_plan_artifact(
    ctx: Mapping[str, Any],
    *,
    anchor_soc: float,
    target_cutoff_soc: float | None,
    charge_window: dict[str, str] | None,
    expected_soc_1530: float | None,
    exportable_surplus_kwh: float | None,
    export_window: dict[str, str] | None,
    feasible: bool,
    status: str,
    allowlist: Sequence[str],
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct the machine-readable plan artifact shared across Pass 1 and Pass 2."""
    op_day = ctx["operating_day"]
    load_profile_source = str(ctx.get("load_profile_source") or "ha_history")
    anchor_source = str(ctx.get("anchor_source") or ANCHOR_SOURCE_PHYSICAL)
    plan: dict[str, Any] = {
        "operating_day": op_day.isoformat() if isinstance(op_day, datetime.date) else str(op_day),
        "generated_at": ctx["timestamp"],
        "mode": ctx["mode"],
        "dry_run": ctx["dry_run"],
        "anchor_soc": anchor_soc,
        "anchor_source": anchor_source,
        "load_profile_source": load_profile_source,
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
        "allowlist": list(allowlist),
        "status": status,
        "code_version": ctx["code_version"],
    }
    if extra:
        plan.update(extra)
    return plan


def plan_pass1(
    ctx: Mapping[str, Any],
    *,
    forecast_parser_version: int,
    allowlist: Sequence[str],
    offpeak_window: tuple[int, int] = OFFPEAK_WINDOW,
) -> PassOutcome:
    """Pure PASS_1_MORNING charge planning, 15:30 simulation, and state computation."""
    physical_soc: float = ctx["physical_soc"]
    solar_forecast: Mapping[int, float] = ctx["solar_forecast"]
    load_profile: Mapping[int, float] = ctx["load_profile"]
    solar_factor: float = ctx["solar_factor"]
    min_buffer_kwh: float = ctx["min_buffer_kwh"]
    dry_run: bool = ctx["dry_run"]
    mode: str = ctx["mode"]
    timestamp: str = ctx["timestamp"]

    # Anchor on the observed physical SoC in both modes. Dry-run previously
    # re-anchored each morning to the previous evening's *simulation*, so the
    # drift metric measured compounded state error instead of forecast skill.
    start_soc = physical_soc
    required_grid_charge = required_grid_charge_for(
        start_soc,
        solar_forecast,
        load_profile,
        solar_factor,
        min_buffer_kwh,
        offpeak_window=offpeak_window,
    )
    feasible = required_grid_charge is not None
    anchor_source = str(ctx.get("anchor_source") or ANCHOR_SOURCE_PHYSICAL)
    warnings: list[str] = []
    if anchor_source != ANCHOR_SOURCE_PHYSICAL:
        warnings.append(
            f"DEGRADED SOC ANCHOR ({anchor_source}): BMS communication failure / estimated SoC "
            f"({physical_soc}%); keeping conservative charge sizing without marking anchor as physical."
        )

    if required_grid_charge is not None:
        sim_start_soc = min(
            100.0,
            round(
                start_soc + (required_grid_charge * ETA_CHARGE / BATTERY_CAPACITY_KWH) * 100.0,
                1,
            ),
        )
        target_cutoff_soc = sim_start_soc
        ac_action = "ENABLED" if target_cutoff_soc > start_soc else "DISABLED"
        pass_status = "DRY_RUN_SUCCESS" if dry_run else "EXECUTED_SUCCESS"
    else:
        # No achievable off-peak charge kept the reserve intact through 02:00.
        # Pick the smallest achievable charge minimizing shortfall (#101) under the
        # 3 kW AC charge ceiling (#70): post-saturation shortfalls avoid wasteful
        # 100% overnight grid import, while genuinely low-solar days keep the 100%
        # fail-safe inverter command while simulating from the achievable 05:00 SoC.
        required_grid_charge, hit_full_or_power_cap = best_infeasible_grid_charge_for(
            start_soc,
            solar_forecast,
            load_profile,
            solar_factor,
            min_buffer_kwh,
            offpeak_window=offpeak_window,
        )
        sim_start_soc = min(
            100.0,
            round(
                start_soc + (required_grid_charge * ETA_CHARGE / BATTERY_CAPACITY_KWH) * 100.0,
                1,
            ),
        )
        if hit_full_or_power_cap:
            target_cutoff_soc = 100.0
            ac_action = "ENABLED"
            warnings.append(
                f"INFEASIBLE FORECAST: no charge target kept {min_buffer_kwh} kWh reserve. "
                f"Requesting full charge to {target_cutoff_soc}%."
            )
        else:
            target_cutoff_soc = sim_start_soc
            ac_action = "ENABLED" if target_cutoff_soc > start_soc else "DISABLED"
            warnings.append(
                f"INFEASIBLE FORECAST: unavoidable post-saturation shortfall below "
                f"{min_buffer_kwh} kWh reserve; capping off-peak charge at {target_cutoff_soc}%."
            )
        pass_status = "INFEASIBLE_FORECAST_DRY_RUN" if dry_run else "INFEASIBLE_FORECAST"

    morning_start_hour = offpeak_window[1] if ac_action == "ENABLED" else offpeak_window[0]
    virtual_soc_1530, morning_deficit_kwh = simulate_morning_to_1530_with_deficit(
        sim_start_soc,
        solar_forecast,
        load_profile,
        solar_factor,
        min_buffer_kwh,
        start_hour=morning_start_hour,
    )

    next_virtual_state: dict[str, Any] = {
        "last_update": timestamp,
        "pass": mode,
        "target_cutoff_soc": target_cutoff_soc,
        "virtual_soc_1530": virtual_soc_1530,
    }

    is_profitable = is_arbitrage_profitable(ctx["export_peak_p"], ctx["import_offpeak_p"])
    est_savings = arbitrage_savings_gbp(
        required_grid_charge, ctx["export_peak_p"], ctx["import_offpeak_p"]
    )
    _, _, expected_bill_delta = estimate_operating_day_bill(
        start_soc=start_soc,
        required_grid_charge=required_grid_charge,
        ac_action=ac_action,
        solar_forecast=solar_forecast,
        load_profile=load_profile,
        solar_factor=solar_factor,
        min_buffer_kwh=min_buffer_kwh,
        forced_discharge_reserve=ctx["forced_discharge_reserve"],
        dry_run=dry_run,
        tariffs=_tariffs_from_ctx(ctx),
        offpeak_window=offpeak_window,
    )
    load_profile_source = str(ctx.get("load_profile_source") or "ha_history")

    record: dict[str, Any] = {
        "timestamp": timestamp,
        "execution_pass": mode,
        "physical_soc": physical_soc,
        "virtual_soc": sim_start_soc if dry_run else physical_soc,
        "solar_forecast_today_kwh": ctx["total_solar_today"],
        "target_cutoff_soc": target_cutoff_soc,
        "ac_charge_action": ac_action,
        "exportable_surplus_kwh": 0.0,
        "export_target_watts": 0,
        "arbitrage_viable": is_profitable,
        "estimated_savings_gbp": est_savings,
        "expected_bill_delta_gbp": expected_bill_delta,
        "status": pass_status,
        "forecast_parser_version": forecast_parser_version,
        "anchor_soc": start_soc,
        "anchor_source": anchor_source,
        "solar_calibration_factor": solar_factor,
        "calibration_days": ctx["calibration_days"],
        "feasible": feasible,
        "expected_soc_1530": virtual_soc_1530,
        "forced_discharge_reserve_soc": ctx["forced_discharge_reserve"],
        "load_profile_source": load_profile_source,
        "code_version": ctx["code_version"],
    }
    plan = build_plan_artifact(
        ctx,
        anchor_soc=start_soc,
        target_cutoff_soc=target_cutoff_soc,
        charge_window={
            "start": f"{offpeak_window[0]:02d}:{AC_CHARGE_START_OFFSET_MINUTES:02d}",
            "end": f"{offpeak_window[1]:02d}:00",
        },
        expected_soc_1530=virtual_soc_1530,
        exportable_surplus_kwh=None,
        export_window=None,
        feasible=feasible,
        status=pass_status,
        allowlist=allowlist,
        extra={
            "previous_virtual_end_of_day": ctx["previous_virtual_end_of_day"],
            "deficit_kwh": morning_deficit_kwh,
            "expected_bill_delta_gbp": expected_bill_delta,
        },
    )
    return PassOutcome(
        plan=plan,
        record=record,
        next_virtual_state=next_virtual_state,
        warnings=tuple(warnings),
    )


def plan_pass2(
    ctx: Mapping[str, Any],
    *,
    forecast_parser_version: int,
    allowlist: Sequence[str],
    peak_window: tuple[int, int] = PEAK_WINDOW,
) -> PassOutcome:
    """Pure PASS_2_EVENING drift calibration, export sizing, and state computation."""
    physical_soc: float = ctx["physical_soc"]
    solar_forecast: Mapping[int, float] = ctx["solar_forecast"]
    load_profile: Mapping[int, float] = ctx["load_profile"]
    solar_factor: float = ctx["solar_factor"]
    min_buffer_kwh: float = ctx["min_buffer_kwh"]
    dry_run: bool = ctx["dry_run"]
    mode: str = ctx["mode"]
    timestamp: str = ctx["timestamp"]

    op_day = ctx["operating_day"]
    expected_op_day = (
        op_day
        if isinstance(op_day, datetime.date)
        else datetime.date.fromisoformat(str(op_day))
    )
    raw_virtual_soc = ctx["virtual_state"].get("virtual_soc_1530")
    virtual_soc_1530: float | None = None
    if raw_virtual_soc is not None and not isinstance(raw_virtual_soc, bool):
        try:
            parsed_vsoc = float(raw_virtual_soc)
        except (TypeError, ValueError):
            parsed_vsoc = math.nan
        if not math.isnan(parsed_vsoc):
            virtual_soc_1530 = parsed_vsoc

    last_update_raw = ctx["virtual_state"].get("last_update")
    last_update_day = _operating_day_from_iso(last_update_raw)
    twin_valid = virtual_soc_1530 is not None and last_update_day == expected_op_day

    drift_percent: float | None
    calibration_event = False
    anchor_source = str(ctx.get("anchor_source") or ANCHOR_SOURCE_PHYSICAL)
    soc_is_estimated = anchor_source != ANCHOR_SOURCE_PHYSICAL
    warnings: list[str] = []

    if not twin_valid:
        eval_soc = physical_soc
        drift_percent = None
        expected_soc_1530: float | None = None
        reason = (
            "missing virtual_soc_1530"
            if virtual_soc_1530 is None
            else f"stale or missing last_update ({last_update_raw!r} vs operating day {expected_op_day.isoformat()})"
        )
        warnings.append(
            f"MISSING/STALE PASS_1 TWIN ({reason}): degrading to Physical SoC ({physical_soc}%), "
            "leaving drift_percent=None while preserving evening export reserve."
        )
        if soc_is_estimated:
            warnings.append(
                f"DEGRADED SOC ANCHOR ({anchor_source}): reported SoC ({physical_soc}%) is estimated/held."
            )
    elif soc_is_estimated:
        assert virtual_soc_1530 is not None
        expected_soc_1530 = virtual_soc_1530
        drift_percent = None
        calibration_event = False
        eval_soc = virtual_soc_1530
        warnings.append(
            f"DEGRADED SOC ANCHOR ({anchor_source}): reported SoC ({physical_soc}%) is estimated/held; "
            f"skipping calibration re-base and retaining Virtual SoC ({virtual_soc_1530}%)."
        )
    else:
        assert virtual_soc_1530 is not None
        expected_soc_1530 = virtual_soc_1530
        drift_percent = round(abs(physical_soc - virtual_soc_1530), 1)
        if drift_percent > DRIFT_THRESHOLD_PCT:
            calibration_event = True
            warnings.append(
                f"CALIBRATION LOOP TRIGGERED: Virtual SoC ({virtual_soc_1530}%) vs Physical SoC "
                f"({physical_soc}%) drift is {drift_percent}% (> {DRIFT_THRESHOLD_PCT}%). "
                "Recalibrating to Physical SoC."
            )
            eval_soc = physical_soc
        else:
            eval_soc = virtual_soc_1530 if dry_run else physical_soc

    is_profitable = is_arbitrage_profitable(ctx["export_peak_p"], ctx["import_offpeak_p"])

    net_demand_16_to_02 = sum(
        max(
            0.0,
            load_profile.get(h, DEFAULT_HOUR_FALLBACK_LOAD_KWH)
            - (solar_forecast.get(h, 0.0) * solar_factor),
        )
        for h in list(range(16, 24)) + [0, 1]
    )
    virtual_bat_kwh = (eval_soc / 100.0) * BATTERY_CAPACITY_KWH
    evening_dc_demand = net_demand_16_to_02 / ETA_DISCHARGE

    exportable_kwh = max(
        0.0,
        virtual_bat_kwh - evening_dc_demand - min_buffer_kwh,
    )
    worth_exporting = exportable_kwh > MIN_EXPORTABLE_KWH and is_profitable
    export_watts = (
        min(
            int(INVERTER_MAX_POWER_W),
            int((exportable_kwh * ETA_DISCHARGE / EXPORT_SPREAD_HOURS) * 1000.0),
        )
        if worth_exporting
        else 0
    )

    # #68: Stateful virtual end-of-day SoC — subtract export only when worth_exporting
    # and respect the active discharge floor, clamping at physical 0.0 kWh (not 20%).
    export_floor_pct = (
        max(float(ctx["forced_discharge_reserve"]), DEVICE_FORCED_DISCHARGE_SOC_LIMIT)
        if dry_run
        else max(float(ctx["forced_discharge_reserve"]), FORCED_DISCHARGE_MIN_SOC_PERCENT)
    )
    floor_cap_dc = max(0.0, virtual_bat_kwh - (export_floor_pct / 100.0) * BATTERY_CAPACITY_KWH)
    max_export_dc = (INVERTER_MAX_POWER_W / 1000.0) * EXPORT_SPREAD_HOURS / ETA_DISCHARGE
    exported_dc = min(exportable_kwh, floor_cap_dc, max_export_dc) if worth_exporting else 0.0
    remaining_kwh = max(0.0, virtual_bat_kwh - exported_dc - evening_dc_demand)

    next_virtual_state: dict[str, Any] = {
        "last_update": timestamp,
        "pass": mode,
        "virtual_soc_end_of_day": round((remaining_kwh / BATTERY_CAPACITY_KWH) * 100.0, 1),
        "last_calibration_drift_percent": drift_percent,
        "last_calibration_event": calibration_event,
    }

    if not twin_valid:
        status = "DRY_RUN_DEGRADED_NO_TWIN" if dry_run else "EXECUTED_DEGRADED_NO_TWIN"
    elif dry_run and calibration_event:
        status = "CALIBRATED_DRY_RUN_SUCCESS"
    elif dry_run:
        status = "DRY_RUN_SUCCESS"
    else:
        status = "EXECUTED_SUCCESS"

    # #73: PASS_2 feasible requires both valid twin state (#56) and 15:30 coverage of
    # 16:00-02:00 evening demand above the 20% safety buffer.
    feasible = twin_valid and ((virtual_bat_kwh - evening_dc_demand) >= min_buffer_kwh)
    load_profile_source = str(ctx.get("load_profile_source") or "ha_history")

    record: dict[str, Any] = {
        "timestamp": timestamp,
        "execution_pass": mode,
        "physical_soc": physical_soc,
        "virtual_soc": round(eval_soc, 1),
        "solar_forecast_today_kwh": round(ctx["total_solar_today"], 2),
        "target_cutoff_soc": None,
        "ac_charge_action": "DISABLED",
        "exportable_surplus_kwh": round(exportable_kwh, 2),
        "export_target_watts": export_watts,
        "arbitrage_viable": is_profitable,
        # #123: exportable_kwh is battery-side DC energy; divide by ETA_CHARGE to express
        # in grid-side AC off-peak charge kWh, aligning PASS_2 with PASS_1 and trial_log.
        "estimated_savings_gbp": arbitrage_savings_gbp(
            exportable_kwh / ETA_CHARGE, ctx["export_peak_p"], ctx["import_offpeak_p"]
        ),
        "expected_bill_delta_gbp": None,
        "status": status,
        "soc_drift_percent": drift_percent,
        "calibration_event": calibration_event,
        "forecast_parser_version": forecast_parser_version,
        "anchor_soc": physical_soc,
        "anchor_source": anchor_source,
        "solar_calibration_factor": solar_factor,
        "calibration_days": ctx["calibration_days"],
        "feasible": feasible,
        "forced_discharge_reserve_soc": ctx["forced_discharge_reserve"],
        "load_profile_source": load_profile_source,
        "code_version": ctx["code_version"],
    }
    plan = build_plan_artifact(
        ctx,
        anchor_soc=physical_soc,
        target_cutoff_soc=None,
        charge_window=None,
        expected_soc_1530=expected_soc_1530,
        exportable_surplus_kwh=round(exportable_kwh, 2),
        export_window={
            "start": f"{peak_window[0]:02d}:00",
            "end": f"{peak_window[1]:02d}:00",
        },
        feasible=feasible,
        status=record["status"],
        allowlist=allowlist,
        extra={
            "observed_soc_1530": physical_soc,
            "export_worthwhile": bool(worth_exporting),
        },
    )
    return PassOutcome(
        plan=plan,
        record=record,
        next_virtual_state=next_virtual_state,
        warnings=tuple(warnings),
    )


def resolve_run_now(
    now: datetime.datetime | str | None,
    *,
    default_now: datetime.datetime,
    local_tz: datetime.tzinfo = LONDON_TZ,
) -> datetime.datetime:
    """Normalise an injected or default clock reading into a UTC-aware datetime."""
    if now is None:
        return default_now.astimezone(datetime.UTC)
    if isinstance(now, str):
        parsed = datetime.datetime.fromisoformat(now.strip().replace("Z", "+00:00"))
    elif isinstance(now, datetime.datetime):
        parsed = now
    else:
        raise TypeError(f"now must be datetime, ISO str, or None, got {type(now).__name__}")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=local_tz)
    return parsed.astimezone(datetime.UTC)
