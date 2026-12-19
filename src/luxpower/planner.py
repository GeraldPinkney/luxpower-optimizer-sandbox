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
SIM_DAY_END_HOUR: int = 22  # exclusive
SIM_MORNING_END_HOUR: int = 16  # exclusive: morning plan -> 15:30 checkpoint
EXPORT_SPREAD_HOURS: float = 3.0  # hours an exportable surplus is assumed to spread over
MIN_EXPORTABLE_KWH: float = 0.5  # below this, exporting is not worth attempting

# Where the morning plan starts from. Recorded in the plan artifact because Stage 2
# and the trial scoring read it to know whether an expectation was anchored on the
# observed physical SoC or on the simulated twin state.
ANCHOR_SOURCE_PHYSICAL: str = "physical"

# Operating windows and local timezone
OFFPEAK_WINDOW: tuple[int, int] = (2, 5)
PEAK_WINDOW: tuple[int, int] = (16, 19)
LONDON_TZ: ZoneInfo = ZoneInfo("Europe/London")

# Octopus Flux Price Schedule (p/kWh from price-change-summary.pdf)
TARIFF_TRANSITION_DATE: datetime.date = datetime.date(2026, 10, 19)
OCTOPUS_FLUX_SCHEDULE: dict[str, dict[str, float]] = {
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
    export_peak_p: float
    import_peak_p: float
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
    export_peak_override: float | None = None,
    import_peak_override: float | None = None,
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
        "export_peak_p": (
            export_peak_override
            if export_peak_override is not None
            else schedule["export_peak_p"]
        ),
        "import_peak_p": (
            import_peak_override
            if import_peak_override is not None
            else schedule["import_peak_p"]
        ),
        "schedule_tier": tier,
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
        used = 0
        total_kwh = 0.0
        for ts in stamps:
            if _local_date(ts) != day:
                continue
            # wh_period is integrated Wh for the hour; watts is average power (W),
            # which over a one-hour bucket is numerically the same energy figure.
            raw_wh = float(wh[ts]) if ts in wh else float(watts.get(ts, 0.0))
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


def required_grid_charge_for(
    start_soc: float,
    solar_forecast: Mapping[int, float],
    load_profile: Mapping[int, float],
    solar_factor: float,
    min_buffer_kwh: float,
) -> float | None:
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
    steps = int(BATTERY_CAPACITY_KWH / CHARGE_SEARCH_STEP_KWH) + 1
    for target_charge in [x * CHARGE_SEARCH_STEP_KWH for x in range(0, steps)]:
        e_bat = (start_soc / 100.0) * BATTERY_CAPACITY_KWH + (target_charge * ETA_CHARGE)
        e_bat = min(BATTERY_CAPACITY_KWH, e_bat)

        valid = True
        for h in range(SIM_DAY_START_HOUR, SIM_DAY_END_HOUR):
            solar_kwh = solar_forecast.get(h, 0.0) * solar_factor
            load_kwh = load_profile.get(h, DEFAULT_HOUR_FALLBACK_LOAD_KWH)
            net = solar_kwh - load_kwh
            e_bat = (
                min(BATTERY_CAPACITY_KWH, e_bat + (net * ETA_CHARGE))
                if net >= 0
                else e_bat + (net / ETA_DISCHARGE)
            )
            if e_bat < min_buffer_kwh:
                valid = False
                break
        if valid:
            return target_charge
    return None


def simulate_morning_to_1530(
    target_cutoff_soc: float,
    solar_forecast: Mapping[int, float],
    load_profile: Mapping[int, float],
    solar_factor: float,
    min_buffer_kwh: float,
) -> float:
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


def build_plan_artifact(
    ctx: Mapping[str, Any],
    *,
    anchor_soc: float,
    target_cutoff_soc: float,
    charge_window: dict[str, str] | None,
    expected_soc_1530: float,
    exportable_surplus_kwh: float | None,
    export_window: dict[str, str] | None,
    feasible: bool,
    status: str,
    allowlist: Sequence[str],
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct the machine-readable plan artifact shared across Pass 1 and Pass 2."""
    op_day = ctx["operating_day"]
    plan: dict[str, Any] = {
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
        start_soc, solar_forecast, load_profile, solar_factor, min_buffer_kwh
    )
    feasible = required_grid_charge is not None
    warnings: list[str] = []

    if required_grid_charge is not None:
        target_cutoff_soc = min(
            100.0,
            round(
                start_soc + (required_grid_charge * ETA_CHARGE / BATTERY_CAPACITY_KWH) * 100.0,
                1,
            ),
        )
        ac_action = "ENABLED" if target_cutoff_soc > start_soc else "DISABLED"
        pass_status = "DRY_RUN_SUCCESS" if dry_run else "EXECUTED_SUCCESS"
    else:
        # No charge level kept the reserve intact through the day, so the forecast
        # cannot support any plan. Required_grid_charge must not stay 0.0 here:
        # that silently planned to do nothing, which in live mode means no
        # off-peak charge and peak-rate evening import.
        required_grid_charge = max(
            0.0,
            (BATTERY_CAPACITY_KWH - (start_soc / 100.0) * BATTERY_CAPACITY_KWH) / ETA_CHARGE,
        )
        target_cutoff_soc = 100.0
        ac_action = "ENABLED"
        pass_status = "INFEASIBLE_FORECAST_DRY_RUN" if dry_run else "INFEASIBLE_FORECAST"
        warnings.append(
            f"INFEASIBLE FORECAST: no charge target kept {min_buffer_kwh} kWh reserve. "
            f"Requesting full charge to {target_cutoff_soc}%."
        )

    virtual_soc_1530 = simulate_morning_to_1530(
        target_cutoff_soc, solar_forecast, load_profile, solar_factor, min_buffer_kwh
    )

    next_virtual_state: dict[str, Any] = {
        "last_update": timestamp,
        "pass": mode,
        "target_cutoff_soc": target_cutoff_soc,
        "virtual_soc_1530": virtual_soc_1530,
    }

    est_savings = arbitrage_savings_gbp(
        required_grid_charge, ctx["export_peak_p"], ctx["import_offpeak_p"]
    )

    record: dict[str, Any] = {
        "timestamp": timestamp,
        "execution_pass": mode,
        "physical_soc": physical_soc,
        "virtual_soc": target_cutoff_soc if dry_run else physical_soc,
        "solar_forecast_today_kwh": ctx["total_solar_today"],
        "target_cutoff_soc": target_cutoff_soc,
        "ac_charge_action": ac_action,
        "exportable_surplus_kwh": 0.0,
        "export_target_watts": 0,
        "arbitrage_viable": True,
        "estimated_savings_gbp": est_savings,
        "status": pass_status,
        "forecast_parser_version": forecast_parser_version,
        "anchor_soc": start_soc,
        "anchor_source": ANCHOR_SOURCE_PHYSICAL,
        "solar_calibration_factor": solar_factor,
        "calibration_days": ctx["calibration_days"],
        "feasible": feasible,
        "expected_soc_1530": virtual_soc_1530,
        "forced_discharge_reserve_soc": ctx["forced_discharge_reserve"],
        "code_version": ctx["code_version"],
    }
    plan = build_plan_artifact(
        ctx,
        anchor_soc=start_soc,
        target_cutoff_soc=target_cutoff_soc,
        charge_window={
            "start": f"{offpeak_window[0]:02d}:00",
            "end": f"{offpeak_window[1]:02d}:00",
        },
        expected_soc_1530=virtual_soc_1530,
        exportable_surplus_kwh=None,
        export_window=None,
        feasible=feasible,
        status=pass_status,
        allowlist=allowlist,
        extra={"previous_virtual_end_of_day": ctx["previous_virtual_end_of_day"]},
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

    virtual_soc_1530: float = ctx["virtual_state"].get("virtual_soc_1530", physical_soc)
    drift_percent = round(abs(physical_soc - virtual_soc_1530), 1)
    calibration_event = False
    warnings: list[str] = []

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

    exportable_kwh = max(
        0.0,
        virtual_bat_kwh - (net_demand_16_to_02 / ETA_DISCHARGE) - min_buffer_kwh,
    )
    worth_exporting = exportable_kwh > MIN_EXPORTABLE_KWH and is_profitable
    export_watts = (
        min(int(INVERTER_MAX_POWER_W), int((exportable_kwh / EXPORT_SPREAD_HOURS) * 1000.0))
        if worth_exporting
        else 0
    )

    remaining_kwh = max(
        min_buffer_kwh,
        virtual_bat_kwh - exportable_kwh - (net_demand_16_to_02 / ETA_DISCHARGE),
    )
    next_virtual_state: dict[str, Any] = {
        "last_update": timestamp,
        "pass": mode,
        "virtual_soc_end_of_day": round((remaining_kwh / BATTERY_CAPACITY_KWH) * 100.0, 1),
        "last_calibration_drift_percent": drift_percent,
        "last_calibration_event": calibration_event,
    }

    status = (
        "CALIBRATED_DRY_RUN_SUCCESS"
        if (dry_run and calibration_event)
        else ("DRY_RUN_SUCCESS" if dry_run else "EXECUTED_SUCCESS")
    )

    record: dict[str, Any] = {
        "timestamp": timestamp,
        "execution_pass": mode,
        "physical_soc": physical_soc,
        "virtual_soc": round(eval_soc, 1),
        "solar_forecast_today_kwh": round(ctx["total_solar_today"], 2),
        "target_cutoff_soc": eval_soc,
        "ac_charge_action": "DISABLED",
        "exportable_surplus_kwh": round(exportable_kwh, 2),
        "export_target_watts": export_watts,
        "arbitrage_viable": is_profitable,
        "estimated_savings_gbp": arbitrage_savings_gbp(
            exportable_kwh, ctx["export_peak_p"], ctx["import_offpeak_p"]
        ),
        "status": status,
        "soc_drift_percent": drift_percent,
        "calibration_event": calibration_event,
        "forecast_parser_version": forecast_parser_version,
        "anchor_soc": physical_soc,
        "anchor_source": ANCHOR_SOURCE_PHYSICAL,
        "solar_calibration_factor": solar_factor,
        "calibration_days": ctx["calibration_days"],
        "feasible": True,
        "forced_discharge_reserve_soc": ctx["forced_discharge_reserve"],
        "code_version": ctx["code_version"],
    }
    plan = build_plan_artifact(
        ctx,
        anchor_soc=physical_soc,
        target_cutoff_soc=eval_soc,
        charge_window=None,
        expected_soc_1530=virtual_soc_1530,
        exportable_surplus_kwh=round(exportable_kwh, 2),
        export_window={
            "start": f"{peak_window[0]:02d}:00",
            "end": f"{peak_window[1]:02d}:00",
        },
        feasible=True,
        status=record["status"],
        allowlist=allowlist,
        extra={"observed_soc_1530": physical_soc},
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
