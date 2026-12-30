#!/usr/bin/env python3
"""LuxPower Optimizer Trial Harness - Stage 0 (READ-ONLY).

Logs the optimizer's published expectation for an operating day against what the
inverter and household actually did, using only Home Assistant history.

It NEVER writes to the inverter or to the optimizer's state. The only writes are:
  - logs/luxpower_optimizer_trial.csv   (one row per operating day)
  - stdout                              (daily report)

Operating day D runs 02:00 D -> 02:00 D+1 (morning charge pass -> evening peak).

Expected values are taken from the optimizer's own execution history CSV.
Actual values are independently reconstructed from HA history; nothing is taken
on trust from the optimizer's own drift/calibration fields.

Exit codes: 0 = day logged (or already logged), 1 = failure (used by cron alerting).
"""

import datetime
import sys
from typing import Any

from luxpower import common as lpc  # noqa: E402
from luxpower import config as _cfg  # noqa: E402
from luxpower import db as ldb  # noqa: E402
from luxpower import optimizer as lpo  # noqa: E402
from luxpower.fault_window import faulted_day  # noqa: E402

HA_ENV_FILE = _cfg.DEFAULT_HA_ENV_FILE

# Trial parameters. GATE_DAYS is the block of days the Stage 1 exit gate is
# judged over (Gerald: the 18-21 Oct window), applied to the most recent
# complete operating days.
TRIAL_FLOOR_PERCENT = lpc.DEFAULT_SAFETY_FLOOR_PERCENT
PEAK_WINDOW = lpc.PEAK_WINDOW
DAY_START_HOUR = lpc.DAY_START_HOUR
GATE_DAYS = 4
GATE_MAX_SOC_ERR_PTS = 5.0

ENTITY_SOC = "sensor.luxpower_battery_soc"
ENTITY_SOLAR = "sensor.luxpower_solar_power"
ENTITY_CONSUMPTION = "sensor.luxpower_home_consumption"
ENTITY_EXPORT = "sensor.luxpower_grid_export"
ENTITY_IMPORT = "sensor.luxpower_grid_import"

FIELDS = [
    "operating_day",
    "logged_at",
    "expected_solar_kwh",
    "actual_solar_kwh",
    "solar_err_pct",
    "expected_soc_1530",
    "actual_soc_1530",
    "soc_err_pts",
    "expected_export_kwh",
    "expected_export_effective_kwh",
    "actual_export_kwh_peak",
    "export_err_pct",
    "export_err_effective_pct",
    "actual_export_total_kwh",
    "export_outside_peak_kwh",
    "expected_savings_gbp",
    "actual_cash_gbp",
    "cash_err_gbp",
    "peak_import_kwh",
    "min_soc_evening",
    "floor_breach",
    "ac_charge_action_expected",
    "forecast_ok",
    "forecast_parser_version",
    "stage1_gate",
    "notes",
    # P-39: quarantine evidence. A day can only count towards the gate if these
    # say the SoC series was actually alive; a frozen reading is not a measurement.
    "data_quality",
    "soc_liveness",
]

UNSCORED_FIELDS = (
    "solar_err_pct",
    "soc_err_pts",
    "export_err_pct",
    "expected_export_effective_kwh",
    "export_err_effective_pct",
    "cash_err_gbp",
    "forecast_ok",
    "stage1_gate",
)


def export_floor_percent(plan_reserve=None, device_limit=lpo.DEVICE_FORCED_DISCHARGE_SOC_LIMIT):
    """Highest floor in force: the plan's reserve, the device limit, else the 25 % command floor."""
    if plan_reserve is None and device_limit is None:
        return lpo.FORCED_DISCHARGE_MIN_SOC_PERCENT
    return max(plan_reserve or 0, device_limit or lpo.FORCED_DISCHARGE_MIN_SOC_PERCENT)


def expected_arbitrage_cash_gbp(
    p1: dict[str, Any] | None,
    p2: dict[str, Any] | None,
    eff_export_kwh: float | None,
    tariffs: dict[str, float],
) -> tuple[float | None, float | None]:
    """Return `(expected_raw_gbp, expected_effective_gbp)` without P1+P2 double-counting (#67).

    - `expected_raw_gbp`: PASS_2's `estimated_savings_gbp` when present (PASS_2
      refines the same day's arbitrage cycle once 15:30 SoC is known), falling back
      to PASS_1's `estimated_savings_gbp` only when PASS_2 is absent.
    - `expected_effective_gbp`: when floor-capped AC export `eff_export_kwh` is
      known, prices delivered AC peak export minus the off-peak AC import required
      to supply it (`eff_export_kwh / ETA_RTL`), avoiding the double application of
      `ETA_DISCHARGE` caused by passing `eff_export_kwh` back into `arbitrage_savings_gbp()`.
    """
    p2_gbp = fnum(p2, "estimated_savings_gbp")
    p1_gbp = fnum(p1, "estimated_savings_gbp")
    if p2_gbp is not None:
        expected_raw: float | None = round(p2_gbp, 2)
    elif p1_gbp is not None:
        expected_raw = round(p1_gbp, 2)
    else:
        expected_raw = None

    if eff_export_kwh is None:
        expected_eff: float | None = None
    else:
        eff_val = float(eff_export_kwh)
        expected_eff = round(
            (eff_val * tariffs["export_peak_p"] - (eff_val / lpo.ETA_RTL) * tariffs["import_offpeak_p"]) / 100.0,
            2,
        )
    return expected_raw, expected_eff


def null_unscored_fields(row):
    """Clear derived score columns on a FAULTED day; raw provenance stays populated."""
    for col in UNSCORED_FIELDS:
        row[col] = None
    return row


MAX_SAMPLE_GAP_S = lpc.MAX_SAMPLE_GAP_S


def load_ha_env(ha_env_file=None):
    """Re-exported from luxpower_common (single source of truth)."""
    return lpc.load_ha_env(_cfg.ha_env_file(ha_env_file, module_value=HA_ENV_FILE))


# Home Assistant access, energy integration, lookups and tariffs all live in
# luxpower_common now; these re-exports keep this module's public API stable.
ha_get = lpc.ha_get
fetch_history = lpc.fetch_history
integrate_kwh = lpc.integrate_kwh
value_at = lpc.value_at
min_value_between = lpc.min_value_between
tariff_for = lpc.tariff_for
default_operating_day = lpc.default_operating_day


def _rows_from_store():
    """Rows for the trial log, from the store (TASK-55: there is no CSV)."""
    return lpc.db_trial_table_rows()


def _history_rows():
    """History rows, from the store (TASK-55: there is no CSV; #75 reads full table for load_profile_source)."""
    return lpc.db_history_table_rows()


SCHEDULED_PASS_TARGETS = {
    "PASS_1_MORNING": datetime.time(DAY_START_HOUR, 0),
    "PASS_2_EVENING": datetime.time(15, 30),
}
SCHEDULED_TOLERANCE_S = 3 * 3600


def _parse_row_timestamp_utc(row):
    """Parse an optimizer_history row timestamp into a UTC-aware datetime, or None."""
    try:
        raw = row["timestamp"]
        ts = datetime.datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=datetime.UTC)
    return ts.astimezone(datetime.UTC)


TIMEOUT_FALLBACK_STATUS = "API_TIMEOUT_FALLBACK"


def _is_timeout_fallback(row: dict[str, Any] | None) -> bool:
    """True only for API_TIMEOUT_FALLBACK rows (never INFEASIBLE_FORECAST*)."""
    if not row:
        return False
    return str(row.get("status") or "").strip().upper() == TIMEOUT_FALLBACK_STATUS


def _select_pass_row(candidates, day, pass_name):
    """Pick the scheduled run nearest the pass target (±3h, earliest tie-break).

    Falls back to the nearest replay only when no scheduled candidate exists,
    and warns on stderr so replay grading is never silent. `API_TIMEOUT_FALLBACK`
    rows are excluded (while `INFEASIBLE_FORECAST*` rows remain eligible).
    """
    candidates = [(ts_utc, row) for ts_utc, row in candidates if not _is_timeout_fallback(row)]
    if not candidates:
        return None
    target_time = SCHEDULED_PASS_TARGETS[pass_name]
    target_utc = datetime.datetime.combine(day, target_time, tzinfo=lpc.LONDON_TZ).astimezone(datetime.UTC)

    scored = [
        (abs((ts_utc - target_utc).total_seconds()), ts_utc, idx, row) for idx, (ts_utc, row) in enumerate(candidates)
    ]
    scheduled = [item for item in scored if item[0] <= SCHEDULED_TOLERANCE_S]
    if scheduled:
        _, _, _, chosen = min(scheduled, key=lambda item: (item[0], item[1], item[2]))
        return chosen

    _, chosen_ts_utc, _, chosen = min(scored, key=lambda item: (item[0], item[1], item[2]))
    chosen_local = chosen_ts_utc.astimezone(lpc.LONDON_TZ)
    print(
        f"WARNING: {pass_name} for {day.isoformat()} has no scheduled run within "
        f"+/-3h of {target_time:%H:%M} London; falling back to replay at "
        f"{chosen_local.isoformat()}",
        file=sys.stderr,
    )
    lpc.log_event(
        "WARNING",
        "trial_expectation_replay_fallback",
        operating_day=day.isoformat(),
        execution_pass=pass_name,
        target=target_time.strftime("%H:%M"),
        chosen_timestamp=chosen.get("timestamp"),
    )
    return chosen


def _select_day_expectations(rows, day):
    """Return `(p1, p2, fallback_only_passes)` for operating day `day`.

    `fallback_only_passes` names passes that recorded only `API_TIMEOUT_FALLBACK`
    row(s) with no non-fallback run on `day`.
    """
    if rows is None:
        return None, None, ()
    by_pass: dict[str, list[tuple[datetime.datetime, dict[str, Any]]]] = {
        "PASS_1_MORNING": [],
        "PASS_2_EVENING": [],
    }
    for row in rows:
        ts_utc = _parse_row_timestamp_utc(row)
        if ts_utc is None or lpc.operating_day_for(ts_utc) != day:
            continue
        execution_pass = row.get("execution_pass")
        if execution_pass in by_pass:
            by_pass[execution_pass].append((ts_utc, row))

    selected: dict[str, dict[str, Any] | None] = {}
    fallback_only: list[str] = []
    for pass_name in ("PASS_1_MORNING", "PASS_2_EVENING"):
        cands = by_pass[pass_name]
        valid = [(ts_utc, row) for ts_utc, row in cands if not _is_timeout_fallback(row)]
        selected[pass_name] = _select_pass_row(valid, day, pass_name)
        if not valid and any(_is_timeout_fallback(row) for _, row in cands):
            fallback_only.append(pass_name)
    return selected["PASS_1_MORNING"], selected["PASS_2_EVENING"], tuple(fallback_only)


def read_expectations(day):
    """Optimizer expectation rows for operating day `day`: (pass1_row, pass2_row)."""
    p1, p2, _ = _select_day_expectations(_history_rows(), day)
    return p1, p2


def qualifying_gate_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows eligible for the Stage 1 exit gate (shared by trial_log and preflight)."""
    return [
        r
        for r in rows
        if r.get("soc_err_pts") not in (None, "")
        and lpc.is_current_forecast_parser(r.get("forecast_parser_version"))
        and lpc.is_current_grading_version(r.get("grading_version"))
        and (r.get("data_quality") or "MEASURED").strip().upper() != "FAULTED"
    ]


def stage1_gate(rows=None, days=GATE_DAYS, max_err=GATE_MAX_SOC_ERR_PTS):
    """Stage 1 exit gate over the most recent complete operating days.

    A day counts only if its row came from the current forecast parser and
    current grading ruleset (#121), is not quarantined as FAULTED (P-39), and
    its SoC@15:30 error is within `max_err` points. Judged over a fixed block
    of `days` (the most recent qualifying operating days).
    """
    if rows is None:
        rows = _rows_from_store() or []
    quarantined = [r for r in rows if (r.get("data_quality") or "MEASURED").strip().upper() == "FAULTED"]
    legacy_grading = [
        r
        for r in rows
        if r.get("soc_err_pts") not in (None, "")
        and lpc.is_current_forecast_parser(r.get("forecast_parser_version"))
        and (r.get("data_quality") or "MEASURED").strip().upper() != "FAULTED"
        and not lpc.is_current_grading_version(r.get("grading_version"))
    ]
    usable = qualifying_gate_rows(rows)[-days:]
    ok = 0
    detail = []
    if not usable:
        detail.append(
            f"no qualifying days: {len(rows)} stored day(s) but none carry a SoC error "
            f"from forecast parser v{lpc.FORECAST_PARSER_VERSION} and "
            f"grading v{lpc.GRADING_VERSION} "
            f"(the gate needs rows stamped under the current ruleset)"
        )
        if quarantined:
            detail.append(f"{len(quarantined)} day(s) quarantined as FAULTED (frozen or missing SoC) and cannot count")
    for r in usable:
        try:
            err = abs(float(r["soc_err_pts"]))
        except (KeyError, TypeError, ValueError):
            continue
        passed = err <= max_err
        ok += 1 if passed else 0
        detail.append(f"{r.get('operating_day')}: {'ok' if passed else 'FAIL'} ({err:.1f} pts)")
    if len(usable) >= 2:
        first_day: datetime.date | None = None
        last_day: datetime.date | None = None
        try:
            first_day = datetime.date.fromisoformat(str(usable[0].get("operating_day") or ""))
            last_day = datetime.date.fromisoformat(str(usable[-1].get("operating_day") or ""))
        except (TypeError, ValueError):
            first_day = last_day = None
        if first_day is not None and last_day is not None:
            span_days = (last_day - first_day).days + 1
            detail.append(f"span: {first_day.isoformat()}..{last_day.isoformat()} ({span_days}d)")
    if legacy_grading:
        detail.append(f"{len(legacy_grading)} row(s) excluded (grading_version != v{lpc.GRADING_VERSION})")
    return ok, len(usable), detail


def fnum(row, key, default=None):
    if not row:
        return default
    try:
        return float(row[key])
    except (KeyError, ValueError, TypeError):
        return default


def already_logged(day):
    rows = _rows_from_store()
    if rows is None:
        return False
    return any(r.get("operating_day") == day.isoformat() for r in rows)


def append_row(row):
    """Store one operating day.

    TASK-54: the CSV is no longer written, so the schema-drift guard that used to
    live here is gone with it - a misaligned append was a property of the file, and
    the store has typed columns. `db_mirror_trial` raises if the write does not land,
    so a day is never silently dropped.
    """
    lpc.db_mirror_trial(row)


def read_logged_row(day):
    """Return the stored row for an operating day, or None.

    In the SQLite store, `trial_log.operating_day` is the PRIMARY KEY (`WITHOUT
    ROWID`), so `--force` re-measures a day and replaces the stored row in place
    via `ON CONFLICT(operating_day) DO UPDATE`. The multi-row fallback below is
    kept purely defensively (e.g. if a test or legacy source yields multiple
    matching rows), selecting the newest entry and warning on stderr.
    """
    rows = _rows_from_store()
    if rows is None:
        return None
    matches = [r for r in rows if r.get("operating_day") == day.isoformat()]
    if len(matches) > 1:
        print(
            f"WARNING: {len(matches)} rows for operating day {day}; using the newest "
            f"(logged_at {matches[-1].get('logged_at')!r})",
            file=sys.stderr,
        )
    return matches[-1] if matches else None


def report_logged_day(day, *, gate=None):
    """Re-report an operating day that is already in the CSV. True if it was there.

    The daily cron message is the operator's only view of the trial, and the row
    is written once but read many times - so a manual or earlier run having
    logged the day must not turn the scheduled report into a bare
    "nothing to do". The numbers are the stored ones; nothing is refetched.
    """
    row = read_logged_row(day)
    if not row:
        return False
    report(row, day, None, gate=gate)
    return True


def _fetch_portal_events():
    """Fetch raw portal events lazily so trial_log has no module-level edge to watch."""
    from luxpower.watch import fetch_events_via_portal

    return fetch_events_via_portal()


def fetch_portal_events():
    """Public reader for raw portal events; delegates to `_fetch_portal_events`."""
    return _fetch_portal_events()


def evaluate(env, day, force=False, events=None, *, return_gate=False):
    """Score one operating day: the planner's published expectation against what HA recorded."""
    if already_logged(day) and not force:
        gate = stage1_gate() if return_gate else None
        existing = read_logged_row(day)
        if existing:
            report(existing, day, None, gate=gate)
            return (existing, gate) if return_gate else None
        print(f"{day} already logged - nothing to do.")
        return (None, gate) if return_gate else None

    local = lpc.LONDON_TZ
    day_start, day_end = lpc.window_bounds(day, DAY_START_HOUR, DAY_START_HOUR + 24, tz=local)
    solar_start, solar_end = lpc.window_bounds(day, 0, 24, tz=local)
    p15_30 = datetime.datetime.combine(day, datetime.time(15, 30), tzinfo=local)
    peak_start, peak_end = lpc.window_bounds(day, PEAK_WINDOW[0], PEAK_WINDOW[1], tz=local)

    p1, p2, fallback_only_passes = _select_day_expectations(_history_rows(), day)
    tariffs = tariff_for(day)

    soc_hist, soc_fallback_notes = _load_soc_series(env, day, solar_start, day_end)
    solar_hist = fetch_history(env, ENTITY_SOLAR, solar_start, day_end)
    cons_hist = fetch_history(env, ENTITY_CONSUMPTION, solar_start, day_end)
    exp_hist = fetch_history(env, ENTITY_EXPORT, solar_start, day_end)
    imp_hist = fetch_history(env, ENTITY_IMPORT, solar_start, day_end)

    actual_solar, held_solar = integrate_kwh(solar_hist, solar_start, solar_end)
    actual_cons, held_cons = integrate_kwh(cons_hist, solar_start, solar_end)
    actual_export, held_export_peak = integrate_kwh(exp_hist, peak_start, peak_end)
    actual_export_day, _ = integrate_kwh(exp_hist, solar_start, solar_end)
    actual_import_peak, held_import_peak = integrate_kwh(imp_hist, peak_start, peak_end)

    actual_soc_1530 = value_at(soc_hist, p15_30)
    min_soc_evening = min_value_between(soc_hist, peak_start, day_end)

    # P-39: is the SoC series an observation or a stuck number?
    liveness_status, liveness_detail = soc_liveness(soc_hist, solar_start, day_end)
    liveness_quality = data_quality_for(liveness_status)

    portal_error = None
    if events is None:
        try:
            events = fetch_portal_events()
        except Exception as exc:  # noqa: BLE001 - fail closed as FAULTED
            portal_error = exc
            events = []
    if portal_error is not None:
        portal_faulted = True
        fault_note = f"PORTAL_UNREADABLE: {portal_error}"
    else:
        portal_faulted, fault_note = faulted_day(events, day_start, day_end)
    timeout_fallback_faulted = bool(fallback_only_passes)
    energy_faulted, energy_notes = _energy_series_faults(
        [
            ("SOLAR", solar_hist),
            ("CONSUMPTION", cons_hist),
            ("EXPORT", exp_hist),
            ("IMPORT", imp_hist),
        ],
        cons_hist=cons_hist,
        held_cons_s=held_cons,
        cons_start=solar_start,
        cons_end=solar_end,
    )
    checkpoint_faulted, checkpoint_note = _check_soc_checkpoint_freshness(day, p15_30)
    quality = (
        "FAULTED"
        if (
            liveness_quality != "MEASURED"
            or portal_faulted
            or timeout_fallback_faulted
            or energy_faulted
            or checkpoint_faulted
        )
        else "MEASURED"
    )

    expected_solar = fnum(p1, "solar_forecast_today_kwh")
    cal_factor = fnum(p1, "solar_calibration_factor")
    if expected_solar is None:
        expected_solar_raw = None
    elif cal_factor is not None and cal_factor > 0:
        expected_solar_raw = round(expected_solar / cal_factor, 3)
    else:
        expected_solar_raw = round(expected_solar, 3)
    expected_soc_1530 = fnum(p1, "expected_soc_1530")
    # A missing Pass 2 row means "no export was planned", not "zero export was
    # planned": defaulting to 0.0 scored every kWh actually exported as error
    # against a baseline that never existed, and made an aborted pass look like
    # a successful forecast.
    expected_export = fnum(p2, "exportable_surplus_kwh")
    eval_soc = fnum(p2, "virtual_soc")
    if eval_soc is None:
        eval_soc = fnum(p2, "expected_soc_1530")
    floor = export_floor_percent(ldb.reserve_by_day().get(day.isoformat()))
    expected_export_effective = lpo.effective_export_kwh(expected_export, eval_soc, floor)
    expected_savings, _ = expected_arbitrage_cash_gbp(p1, p2, expected_export_effective, tariffs)
    expected_bill_delta = fnum(p1, "expected_bill_delta_gbp")

    # Option A full operating-day bill-delta cash metric (#123): realized savings
    # relative to a "no-battery / solar-only" counterfactual across 02:00 D -> 02:00 D+1.
    charge_action = (p1 or {}).get("ac_charge_action", "")
    actual_bill_gbp, baseline_bill_gbp, bill_delta_gbp = lpc.compute_operating_day_bill_delta(
        day,
        tariffs,
        solar_hist=solar_hist,
        cons_hist=cons_hist,
        imp_hist=imp_hist,
        exp_hist=exp_hist,
        tz=local,
    )
    actual_cash = bill_delta_gbp

    notes = []
    if held_import_peak:
        notes.append(f"peak import held {int(held_import_peak)}s")
    if p1 is None:
        notes.append("NO_PASS1_ROW")
    if p2 is None:
        notes.append("NO_PASS2_ROW")
    if actual_soc_1530 is None:
        notes.append("NO_SOC_AT_1530")
    if min_soc_evening is None:
        notes.append("NO_EVENING_SOC")
    if liveness_status != "MEASURED":
        notes.append(f"SOC_{liveness_status}")
    if quality != "MEASURED" and expected_soc_1530 is not None and actual_soc_1530 is not None:
        notes.append("SOC_UNSCORED")
    if held_solar:
        notes.append(f"solar held {int(held_solar)}s")
    if held_export_peak:
        notes.append(f"export held {int(held_export_peak)}s")
    if fault_note:
        notes.append(fault_note)
    if timeout_fallback_faulted:
        notes.append(TIMEOUT_FALLBACK_STATUS)
    if checkpoint_note:
        notes.append(checkpoint_note)
    notes.extend(soc_fallback_notes)
    notes.extend(energy_notes)
    # #75: surface non-measured load-profile provenance in trial notes.
    seen_load_tags: list[str] = []
    for pass_row in (p1, p2):
        lp_src = (pass_row or {}).get("load_profile_source")
        if isinstance(lp_src, str) and lp_src.strip() and lp_src.strip() != "ha_history":
            tag = f"LOAD_PROFILE_{lp_src.strip().upper()}"
            if tag not in seen_load_tags:
                seen_load_tags.append(tag)
    notes.extend(seen_load_tags)

    forecast_ok = None
    soc_err = None
    if quality == "MEASURED" and expected_soc_1530 is not None and actual_soc_1530 is not None:
        soc_err = round(actual_soc_1530 - expected_soc_1530, 1)
        forecast_ok = abs(soc_err) <= 5.0

    row = {
        "operating_day": day.isoformat(),
        "logged_at": datetime.datetime.now(datetime.UTC).isoformat(),
        "expected_solar_kwh": expected_solar,
        "expected_solar_raw_kwh": expected_solar_raw,
        "actual_solar_kwh": actual_solar,
        "solar_err_pct": round((actual_solar - expected_solar) / expected_solar * 100.0, 1) if expected_solar else None,
        "expected_soc_1530": expected_soc_1530,
        "actual_soc_1530": actual_soc_1530,
        "soc_err_pts": soc_err,
        "expected_export_kwh": expected_export,
        "expected_export_effective_kwh": expected_export_effective,
        "actual_export_kwh_peak": actual_export,
        "actual_export_total_kwh": actual_export_day,
        "export_outside_peak_kwh": round(actual_export_day - actual_export, 3),
        "export_err_pct": (
            round((actual_export - expected_export) / expected_export * 100.0, 1) if expected_export else None
        ),
        "export_err_effective_pct": (
            round((actual_export - expected_export_effective) / expected_export_effective * 100.0, 1)
            if expected_export_effective
            else None
        ),
        "expected_savings_gbp": round(expected_savings, 2) if expected_savings is not None else None,
        "expected_bill_delta_gbp": (round(expected_bill_delta, 2) if expected_bill_delta is not None else None),
        "actual_bill_gbp": actual_bill_gbp,
        "baseline_bill_gbp": baseline_bill_gbp,
        "bill_delta_gbp": bill_delta_gbp,
        "actual_cash_gbp": actual_cash,
        "cash_err_gbp": (
            round(actual_cash - expected_bill_delta, 2)
            if (actual_cash is not None and expected_bill_delta is not None)
            else None
        ),
        "peak_import_kwh": actual_import_peak,
        "min_soc_evening": min_soc_evening,
        # Empty means UNKNOWN (no evening SoC samples), which is not the same
        # as "no breach": a frozen or absent SoC series used to print
        # "-> ok" and silently pass the safety check.
        "floor_breach": ("" if min_soc_evening is None else bool(min_soc_evening < TRIAL_FLOOR_PERCENT)),
        "ac_charge_action_expected": charge_action,
        "forecast_ok": forecast_ok,
        "forecast_parser_version": (p1 or {}).get("forecast_parser_version") or "",
        "grading_version": lpc.GRADING_VERSION,
        "data_quality": quality,
        "soc_liveness": f"{liveness_status}: {liveness_detail}",
        "notes": "; ".join(notes),
    }
    if quality == "FAULTED":
        null_unscored_fields(row)
    append_row(row)
    gate = stage1_gate()
    report(row, day, actual_cons, gate=gate)
    return (row, gate) if return_gate else row


def as_bool(v):
    """Coerce a CSV-read value to a real bool.

    Rows come back from csv as strings, so `if row["floor_breach"]` is True for
    the string "False" - which printed a false floor BREACH the first time a
    stored row was re-reported. Anything that reads a boolean out of a row must
    go through this.
    """
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("true", "1", "yes")


SOC_FROZEN_HOURS = 6.0
SOC_CHECKPOINT_MAX_AGE = datetime.timedelta(minutes=30)
HOME_CONSUMPTION_HOLD_FAULT_FRACTION = 0.50


def _load_soc_series(
    env: Any,
    day: datetime.date,
    solar_start: datetime.datetime,
    day_end: datetime.datetime,
    *,
    db_path: str | None = None,
) -> tuple[list[tuple[datetime.datetime, float]], list[str]]:
    """Load SoC samples from HA history, falling back to SQLite `soc_history` when empty (#196).

    Preserves BMS health provenance: only `data_quality == "OK"` and `is_held != 1`
    store rows can produce a `MEASURED` sample series. Degraded (`BMS_DOWN` / held /
    `UNKNOWN`) store-only rows stay non-`MEASURED` so they remain `FAULTED`.
    """
    soc_hist = fetch_history(env, ENTITY_SOC, solar_start, day_end)
    if soc_hist:
        return soc_hist, []

    start_utc = solar_start.astimezone(datetime.UTC) if solar_start.tzinfo else solar_start
    end_utc = day_end.astimezone(datetime.UTC) if day_end.tzinfo else day_end
    rows = ldb.soc_history_rows(day - datetime.timedelta(days=1), path=db_path) + ldb.soc_history_rows(
        day, path=db_path
    )
    if not rows:
        return [], []

    healthy: list[tuple[datetime.datetime, float]] = []
    saw_unhealthy = False
    for r in rows:
        ts_utc = _parse_row_timestamp_utc(r)
        if ts_utc is None or ts_utc < start_utc or ts_utc > end_utc:
            continue
        soc_val = fnum(r, "physical_soc")
        if soc_val is None:
            continue
        quality = str(r.get("data_quality") or "").strip().upper()
        is_held = r.get("is_held")
        if quality == "OK" and is_held != 1:
            healthy.append((ts_utc, soc_val))
        else:
            saw_unhealthy = True

    if healthy:
        healthy.sort(key=lambda item: item[0])
        return healthy, ["SOC_FROM_STORE_FALLBACK"]
    if saw_unhealthy:
        return [], ["SOC_FROM_STORE_FALLBACK", "SOC_STORE_UNHEALTHY"]
    return [], []


def _check_soc_checkpoint_freshness(
    day: datetime.date,
    checkpoint_dt: datetime.datetime,
    *,
    db_path: str | None = None,
    max_age: datetime.timedelta = SOC_CHECKPOINT_MAX_AGE,
) -> tuple[bool, str]:
    """Verify a fresh OK `soc_history` poll within `max_age` of `checkpoint_dt`.

    Home Assistant's recorder only logs state changes, so a sunny 100%-SoC plateau
    has no recent HA transition even when telemetry is completely healthy. SQLite's
    `soc_history` records every 2-minute poll with BMS health (`data_quality`,
    `is_held`), letting us distinguish a live plateau from dead telemetry.

    When `soc_history` has no rows for `day` (legacy days predating `soc_history`
    or unseeded offline tests), returns `(False, "")` to remain backward-compatible.
    """
    rows = ldb.soc_history_rows(day, path=db_path)
    if not rows:
        return False, ""

    ok_samples: list[tuple[datetime.datetime, float]] = []
    any_fresh_unhealthy = False
    checkpoint_utc = checkpoint_dt.astimezone(datetime.UTC)
    for r in rows:
        ts_utc = _parse_row_timestamp_utc(r)
        if ts_utc is None:
            continue
        quality = str(r.get("data_quality") or "").strip().upper()
        is_held = r.get("is_held")
        if quality == "OK" and is_held != 1:
            soc_val = fnum(r, "physical_soc")
            if soc_val is not None:
                ok_samples.append((ts_utc, soc_val))
        elif ts_utc <= checkpoint_utc and (checkpoint_utc - ts_utc) <= max_age:
            any_fresh_unhealthy = True

    ok_samples.sort(key=lambda item: item[0])
    if lpc.value_at(ok_samples, checkpoint_utc, max_age=max_age) is not None:
        return False, ""
    if any_fresh_unhealthy:
        return True, "SOC_1530_UNHEALTHY"
    return True, "SOC_1530_STALE"


def _energy_series_faults(
    required_series: list[tuple[str, list[Any]]],
    *,
    cons_hist: list[Any],
    held_cons_s: float,
    cons_start: datetime.datetime,
    cons_end: datetime.datetime,
) -> tuple[bool, list[str]]:
    """Return `(faulted, notes)` for missing required HA energy series or held home consumption.

    Only `home_consumption` is subject to held-duration faulting; healthy solar,
    export, and import sensors legitimately sit at 0 W for long stretches.
    """
    notes: list[str] = []
    for label, hist in required_series:
        if not hist:
            notes.append(f"EMPTY_{label}_SERIES")
    if cons_hist:
        start_utc = cons_start.astimezone(datetime.UTC) if cons_start.tzinfo else cons_start
        end_utc = cons_end.astimezone(datetime.UTC) if cons_end.tzinfo else cons_end
        window_s = (end_utc - start_utc).total_seconds()
        if window_s > 0 and (held_cons_s / window_s) >= HOME_CONSUMPTION_HOLD_FAULT_FRACTION:
            pct = int(round((held_cons_s / window_s) * 100.0))
            notes.append(f"CONSUMPTION_HELD_{pct}pct")
    return bool(notes), notes


def soc_liveness(samples, start, end):
    """Describe whether the SoC series moved during the window.

    The HA recorder only stores a row when a value *changes*, so a battery whose
    BMS link is dead produces a single sample that then sits there for days. A
    frozen series used to sail through the harness: the reading exists, so it was
    scored as an observation, and a frozen 71% that happened to land within five
    points of the prediction would have passed the Stage 1 gate - the one metric
    the whole trial exists to measure.

    Returns (status, detail) where status is:
      MEASURED - the value changed at least once, so it is a real observation
      FROZEN   - one distinct value held for >= SOC_FROZEN_HOURS: a dead sensor
      MISSING  - no samples in the window at all
    """
    if not samples:
        return "MISSING", "no SoC samples in the window"
    values = [v for _, v in samples]
    distinct = len(set(values))
    first_ts = samples[0][0]
    last_ts = samples[-1][0]
    if first_ts.tzinfo is not None and last_ts.tzinfo is not None and end.tzinfo is not None:
        first_utc = first_ts.astimezone(datetime.UTC)
        last_utc = last_ts.astimezone(datetime.UTC)
        end_utc = end.astimezone(datetime.UTC)
        span_h = (last_utc - first_utc).total_seconds() / 3600.0
        held_h = (max(last_utc, end_utc) - first_utc).total_seconds() / 3600.0
    else:
        span_h = (last_ts - first_ts).total_seconds() / 3600.0
        held_h = (max(last_ts, end) - first_ts).total_seconds() / 3600.0
    if distinct <= 1 and held_h >= SOC_FROZEN_HOURS:
        return "FROZEN", (f"single value {values[0]}% held for {held_h:.1f}h ({len(samples)} sample(s))")
    return "MEASURED", (f"{distinct} distinct value(s) over {span_h:.1f}h ({len(samples)} sample(s))")


def data_quality_for(liveness_status):
    """Trial-row quality: only MEASURED SoC can count towards the gate."""
    return "MEASURED" if liveness_status == "MEASURED" else "FAULTED"


def report(row, day, actual_cons=None, *, gate=None):
    """Print the day's human-readable report and the Stage 1 gate line.

    `actual_cons` is None when re-reporting a stored row, which cannot carry a
    consumption figure it never stored.
    """
    cons = f"{actual_cons} kWh" if actual_cons is not None else "not stored in this row"
    print(f"=== LuxPower Optimizer Trial - operating day {day} (READ-ONLY) ===")
    print(
        f"Solar forecast {row['expected_solar_kwh']} kWh vs actual {row['actual_solar_kwh']} kWh "
        f"({row['solar_err_pct']}% err); consumption {cons}"
    )
    quality_label = (row.get("data_quality") or "MEASURED").strip().upper()
    if row.get("soc_err_pts") in (None, "") and quality_label != "MEASURED":
        print(
            f"SoC @15:30 predicted {row['expected_soc_1530']}% vs actual {row['actual_soc_1530']}% "
            f"(NOT SCORED - SoC {quality_label})"
        )
    else:
        print(
            f"SoC @15:30 predicted {row['expected_soc_1530']}% vs actual {row['actual_soc_1530']}% "
            f"(err {row['soc_err_pts']} pts, within 5pts: {'yes' if as_bool(row['forecast_ok']) else 'no'})"
        )

    def _is_blank(val: Any) -> bool:
        return val is None or (isinstance(val, str) and val.strip() == "")

    if _is_blank(row.get("expected_export_kwh")):
        print(
            f"Peak-window export: NO PLANNED TARGET (no Pass 2 row for this day) - actual "
            f"{row['actual_export_kwh_peak']} kWh in-window, "
            f"{row['actual_export_total_kwh']} kWh day total, "
            f"{row['export_outside_peak_kwh']} kWh leaked outside the peak window"
        )
    else:
        print(
            f"Peak-window export predicted {row['expected_export_kwh']} kWh vs actual "
            f"{row['actual_export_kwh_peak']} kWh ({row['export_err_pct']}% err); "
            f"day total {row['actual_export_total_kwh']} kWh, "
            f"{row['export_outside_peak_kwh']} kWh leaked outside the peak window"
        )
    expected_cash_lbl = (
        row["expected_bill_delta_gbp"]
        if row.get("expected_bill_delta_gbp") is not None
        else row["expected_savings_gbp"]
    )
    bill_summary = ""
    if row.get("actual_bill_gbp") is not None and row.get("baseline_bill_gbp") is not None:
        bill_summary = f" [bill GBP{row['actual_bill_gbp']} vs no-bat GBP{row['baseline_bill_gbp']}]"
    print(
        f"Expected saving GBP{expected_cash_lbl} vs realised bill delta GBP{row['actual_cash_gbp']}"
        f"{bill_summary} (delta GBP{row['cash_err_gbp']}); peak-window import {row['peak_import_kwh']} kWh"
    )
    if _is_blank(row.get("min_soc_evening")):
        print(
            f"Evening SoC floor: UNKNOWN - no SoC samples in the evening window "
            f"(floor {TRIAL_FLOOR_PERCENT}%); this is a data gap, not a pass"
        )
    else:
        print(
            f"Evening SoC floor: min {row['min_soc_evening']}% vs floor {TRIAL_FLOOR_PERCENT}% "
            f"-> {'BREACH' if as_bool(row['floor_breach']) else 'ok'}"
        )
    quality = (row.get("data_quality") or "MEASURED").strip().upper()
    if quality == "FAULTED":
        print(f"Day quality: FAULTED - {row.get('soc_liveness') or 'no SoC liveness evidence'}")
        print("             this day is quarantined and cannot count towards the Stage 1 gate")
    else:
        print(f"Day quality: MEASURED ({row.get('soc_liveness') or 'liveness not recorded'})")
    if not row.get("forecast_parser_version"):
        print(
            "NOTE: this day's forecast came from the pre-fix parser (v1); its "
            "forecast numbers are not comparable with later days."
        )
    ok, considered, detail = gate if gate is not None else stage1_gate()
    verdict = (
        f"UNREADABLE - 0/0 days within {GATE_MAX_SOC_ERR_PTS:.0f} pts (gate needs {GATE_DAYS})"
        if considered == 0
        else f"{ok}/{considered} days within {GATE_MAX_SOC_ERR_PTS:.0f} pts (gate needs {GATE_DAYS})"
    )
    print(
        f"stage1_gate: {verdict} (considering {considered}: "
        f"{'; '.join(detail) if detail else 'no qualifying days yet'})"
    )
    if row["notes"]:
        print(f"Notes: {row['notes']}")


def main(day=None, force=False, ha_env_file=None):
    if day is None:
        day = default_operating_day()
    env = load_ha_env() if ha_env_file is None else load_ha_env(ha_env_file=ha_env_file)
    if not env.get("HA_URL") or not env.get("HA_TOKEN"):
        print("FAIL: Home Assistant credentials unavailable", file=sys.stderr)
        lpc.log_event("ERROR", "trial_log_credentials_missing")
        return 1
    try:
        row, gate = evaluate(env, day, force=force, return_gate=True)
        gate_payload = None
        if gate is not None:
            ok, considered, _detail = gate
            gate_payload = {
                "ok": ok,
                "considered": considered,
                "required": GATE_DAYS,
                "passed": considered >= GATE_DAYS and ok >= GATE_DAYS,
            }
        lpc.log_event(
            "INFO",
            "trial_log_run",
            day=str(day),
            force=force,
            quality=row.get("data_quality") if isinstance(row, dict) else None,
            stage1_gate=gate_payload,
        )
        return 0
    except Exception as e:  # noqa: BLE001  # boundary fallback/logging
        print(f"FAIL: trial harness error for {day}: {e}", file=sys.stderr)
        lpc.log_event("ERROR", "trial_log_failed", day=str(day), error=str(e))
        return 1
