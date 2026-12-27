#!/usr/bin/env python3
"""Post-pass analysis and performance reporting (TASK-5).

Computes expected vs. actual deltas and realization ratio for an operating day,
stores the result in the SQLite `post_analysis` table, publishes
sensor.luxpower_optimizer_performance to Home Assistant, and renders/publishes
the kitchen-display performance page.

Silent on success (exit 0); prints one diagnostic line and exits 1 on failure.
"""

import datetime
import html as _html
import os
import sys

from luxpower import common as lpc
from luxpower import config as _cfg
from luxpower import db as ldb
from luxpower import fault_window as fw
from luxpower import optimizer as opt
from luxpower import solar_page as sp
from luxpower import trial_log as tl

PERFORMANCE_ENTITY_ID = "sensor.luxpower_optimizer_performance"
DEFAULT_KIOSK_PERF_REMOTE_PATH = ".local/share/kitchen-display/performance.html"


def _to_float(val):
    if val in (None, ""):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


_UNSET = object()


def compute_metrics(
    expected_solar_kwh,
    actual_solar_kwh,
    expected_load_kwh,
    actual_load_kwh,
    expected_soc_pct,
    actual_soc_pct,
    expected_gbp,
    realized_gbp,
    expected_gbp_effective=None,
    expected_bill_delta_gbp=_UNSET,
):
    """Compute delta metrics (actual - expected) and realization_ratio (None if denominator <= 0)."""
    exp_solar = _to_float(expected_solar_kwh)
    act_solar = _to_float(actual_solar_kwh)
    exp_load = _to_float(expected_load_kwh)
    act_load = _to_float(actual_load_kwh)
    exp_soc = _to_float(expected_soc_pct)
    act_soc = _to_float(actual_soc_pct)
    exp_gbp = _to_float(expected_gbp)
    exp_gbp_eff = _to_float(expected_gbp_effective)
    real_gbp = _to_float(realized_gbp)
    exp_bill_delta = None if expected_bill_delta_gbp is _UNSET else _to_float(expected_bill_delta_gbp)

    delta_solar = (
        round(act_solar - exp_solar, 3)
        if (exp_solar is not None and act_solar is not None)
        else None
    )
    delta_load = (
        round(act_load - exp_load, 3)
        if (exp_load is not None and act_load is not None)
        else None
    )
    delta_soc = (
        round(act_soc - exp_soc, 1)
        if (exp_soc is not None and act_soc is not None)
        else None
    )
    if expected_bill_delta_gbp is not _UNSET:
        denom = exp_bill_delta
    else:
        denom = exp_gbp_eff if (exp_gbp_eff is not None and exp_gbp_eff > 0) else exp_gbp
    realization_ratio = (
        None if denom is None or denom <= 0 or real_gbp is None else round(real_gbp / denom, 4)
    )

    return {
        "delta_solar_kwh": delta_solar,
        "delta_load_kwh": delta_load,
        "delta_soc_pct": delta_soc,
        "expected_gbp": exp_gbp,
        "expected_gbp_effective": exp_gbp_eff,
        "expected_bill_delta_gbp": exp_bill_delta,
        "realization_ratio": realization_ratio,
    }


def upsert_row(row, db_path=None):
    """Upsert `row` into SQLite `post_analysis`, withholding derived SoC/ratio metrics when FAULTED."""
    payload = dict(row or {})
    quality = (payload.get("data_quality") or "MEASURED").strip().upper()
    payload["data_quality"] = quality
    if quality == "FAULTED":
        payload["realization_ratio"] = None
        payload["delta_soc_pct"] = None
    ldb.upsert_post_analysis(payload, db_path=db_path)
    return payload


def publish_performance_sensor(env, row):
    """Publish sensor.luxpower_optimizer_performance to Home Assistant."""
    payload = dict(row or {})
    quality = (payload.get("data_quality") or "MEASURED").strip().upper()
    if quality == "FAULTED":
        payload["realization_ratio"] = None
        payload["delta_soc_pct"] = None
    return lpc.update_ha_sensor(
        env,
        PERFORMANCE_ENTITY_ID,
        payload.get("realization_ratio"),
        payload,
    )


def _resolve_day(day):
    if day is None:
        return lpc.default_operating_day()
    if isinstance(day, datetime.date):
        return day
    return datetime.date.fromisoformat(str(day).strip())


def evaluate_day(env, day, db_path=None, events=None):
    """Build the post-analysis row for operating `day` from store expectations and HA history."""
    day = _resolve_day(day)
    local_tz = lpc.LONDON_TZ
    day_start, day_end = lpc.window_bounds(day, lpc.DAY_START_HOUR, lpc.DAY_START_HOUR + 24, tz=local_tz)
    solar_start, solar_end = lpc.window_bounds(day, 0, 24, tz=local_tz)
    p15_30 = datetime.datetime.combine(day, datetime.time(15, 30), tzinfo=local_tz)

    history = ldb.history_table_rows(db_path) if db_path else lpc.db_history_table_rows()
    p1, p2, fallback_only_passes = tl._select_day_expectations(history or [], day)

    tariffs = lpc.tariff_for(day)
    expected_solar = tl.fnum(p1, "solar_forecast_today_kwh", None)
    expected_soc = tl.fnum(p1, "expected_soc_1530", None)
    expected_bill_delta = tl.fnum(p1, "expected_bill_delta_gbp", None)
    eff_export = None
    if p2 is not None:
        p2_exportable = tl.fnum(p2, "exportable_surplus_kwh")
        p2_soc = tl.fnum(p2, "virtual_soc")
        if p2_soc is None:
            p2_soc = tl.fnum(p2, "expected_soc_1530")
        floor = tl.export_floor_percent(ldb.reserve_by_day(db_path).get(day.isoformat()))
        eff_export = opt.effective_export_kwh(p2_exportable, p2_soc, floor)
    expected_gbp, expected_gbp_effective = tl.expected_arbitrage_cash_gbp(
        p1, p2, eff_export, tariffs
    )

    load_profile, load_profile_source = opt._fetch_load_profile_for_run(
        env, now=day_start
    )
    expected_load = round(sum(load_profile.values()), 3)

    solar_hist = lpc.fetch_history(env, tl.ENTITY_SOLAR, solar_start, day_end)
    cons_hist = lpc.fetch_history(env, tl.ENTITY_CONSUMPTION, solar_start, day_end)
    soc_hist = lpc.fetch_history(env, tl.ENTITY_SOC, solar_start, day_end)
    exp_hist = lpc.fetch_history(env, tl.ENTITY_EXPORT, solar_start, day_end)
    imp_hist = lpc.fetch_history(env, tl.ENTITY_IMPORT, solar_start, day_end)

    actual_solar, _ = lpc.integrate_kwh(solar_hist, solar_start, solar_end)
    actual_load, held_load = lpc.integrate_kwh(cons_hist, solar_start, solar_end)
    actual_soc = lpc.value_at(soc_hist, p15_30)

    liveness_status, _ = tl.soc_liveness(soc_hist, solar_start, day_end)
    liveness_quality = tl.data_quality_for(liveness_status)

    portal_error = None
    if events is None:
        try:
            events = tl.fetch_portal_events()
        except Exception as exc:  # noqa: BLE001 - fail closed as FAULTED
            portal_error = exc
            events = []
    if portal_error is not None:
        portal_faulted = True
        fault_note = f"PORTAL_UNREADABLE: {portal_error}"
    else:
        portal_faulted, fault_note = fw.faulted_day(events, day_start, day_end)
    timeout_fallback_faulted = bool(fallback_only_passes)
    energy_faulted, energy_notes = tl._energy_series_faults(
        [
            ("SOLAR", solar_hist),
            ("CONSUMPTION", cons_hist),
            ("EXPORT", exp_hist),
            ("IMPORT", imp_hist),
        ],
        cons_hist=cons_hist,
        held_cons_s=held_load,
        cons_start=solar_start,
        cons_end=solar_end,
    )
    checkpoint_faulted, checkpoint_note = tl._check_soc_checkpoint_freshness(
        day, p15_30, db_path=db_path
    )
    data_quality = (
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

    notes = []
    if load_profile_source != "ha_history":
        notes.append(f"LOAD_PROFILE_{load_profile_source.upper()}")
    if liveness_status != "MEASURED":
        notes.append(f"SOC_{liveness_status}")
    if fault_note:
        notes.append(fault_note)
    if timeout_fallback_faulted:
        notes.append(tl.TIMEOUT_FALLBACK_STATUS)
    if checkpoint_note:
        notes.append(checkpoint_note)
    notes.extend(energy_notes)

    actual_bill_gbp, baseline_bill_gbp, bill_delta_gbp = lpc.compute_operating_day_bill_delta(
        day,
        tariffs,
        solar_hist=solar_hist,
        cons_hist=cons_hist,
        imp_hist=imp_hist,
        exp_hist=exp_hist,
        tz=local_tz,
    )
    realized_gbp = bill_delta_gbp

    metrics = compute_metrics(
        expected_solar_kwh=expected_solar,
        actual_solar_kwh=actual_solar,
        expected_load_kwh=expected_load,
        actual_load_kwh=actual_load,
        expected_soc_pct=expected_soc,
        actual_soc_pct=actual_soc,
        expected_gbp=expected_gbp,
        realized_gbp=realized_gbp,
        expected_gbp_effective=expected_gbp_effective,
        expected_bill_delta_gbp=expected_bill_delta,
    )
    delta_soc_pct = None if data_quality == "FAULTED" else metrics["delta_soc_pct"]
    realization_ratio = None if data_quality == "FAULTED" else metrics["realization_ratio"]
    return {
        "day": day.isoformat(),
        "expected_solar_kwh": expected_solar,
        "actual_solar_kwh": actual_solar,
        "delta_solar_kwh": metrics["delta_solar_kwh"],
        "expected_load_kwh": expected_load,
        "actual_load_kwh": actual_load,
        "delta_load_kwh": metrics["delta_load_kwh"],
        "expected_soc_pct": expected_soc,
        "actual_soc_pct": actual_soc,
        "delta_soc_pct": delta_soc_pct,
        "expected_gbp": expected_gbp,
        "expected_gbp_effective": expected_gbp_effective,
        "expected_bill_delta_gbp": (
            round(expected_bill_delta, 2) if expected_bill_delta is not None else None
        ),
        "actual_bill_gbp": actual_bill_gbp,
        "baseline_bill_gbp": baseline_bill_gbp,
        "bill_delta_gbp": bill_delta_gbp,
        "realized_gbp": realized_gbp,
        "realization_ratio": realization_ratio,
        "data_quality": data_quality,
        "notes": "; ".join(notes),
    }


def _fmt_pct(ratio):
    if ratio is None:
        return "\u2014"
    return f"{float(ratio) * 100.0:.0f}%"


def _fmt_gbp(val):
    if val is None:
        return "\u2014"
    v = float(val)
    sign = "-" if v < 0 else ""
    return f"{sign}\u00a3{abs(v):.2f}"


def _fmt_signed(val, dp=2, unit=""):
    if val is None:
        return "\u2014"
    v = float(val)
    sign = "+" if v > 0 else ""
    return f"{sign}{v:.{dp}f}{unit}"


def _row_expected_cash(row):
    """Prefer Option A `expected_bill_delta_gbp` when present, falling back to legacy `expected_gbp`."""
    bill_delta = _to_float(row.get("expected_bill_delta_gbp"))
    if bill_delta is not None:
        return bill_delta
    return _to_float(row.get("expected_gbp"))


def _render_gbp_svg(rows):
    recent = list(rows or [])[-14:]
    width, height = 560, 240
    left, right, top, bottom = 48, 536, 20, 195
    plot_w = right - left
    plot_h = bottom - top
    mid_y = top + plot_h * 0.5

    vals = []
    for r in recent:
        for v in (_row_expected_cash(r), _to_float(r.get("realized_gbp"))):
            if v is not None:
                vals.append(abs(v))
    max_val = max(vals + [1.0])
    scale = (plot_h * 0.44) / max_val

    parts = [
        f'<svg viewBox="0 0 {width} {height}" preserveAspectRatio="xMidYMid meet">',
        f'<line x1="{left}" y1="{mid_y:.1f}" x2="{right}" y2="{mid_y:.1f}" stroke="#475569" stroke-width="1" />',
        f'<text x="{left - 6}" y="{top + 10}" text-anchor="end" class="axis-label">\u00a3{max_val:.1f}</text>',
        f'<text x="{left - 6}" y="{mid_y + 4:.1f}" text-anchor="end" class="axis-label">\u00a30</text>',
        f'<text x="{left - 6}" y="{bottom}" text-anchor="end" class="axis-label">-\u00a3{max_val:.1f}</text>',
    ]
    n = max(1, len(recent))
    slot_w = plot_w / n
    bar_w = max(6.0, min(18.0, slot_w * 0.32))

    for i, r in enumerate(recent):
        x0 = left + i * slot_w
        cx = x0 + slot_w / 2.0
        exp_v = _row_expected_cash(r) or 0.0
        real_v = _to_float(r.get("realized_gbp")) or 0.0
        quality = (r.get("data_quality") or "MEASURED").upper()
        ratio = _to_float(r.get("realization_ratio")) if quality != "FAULTED" else None

        eh = abs(exp_v) * scale
        ey = mid_y - eh if exp_v >= 0 else mid_y
        rh = abs(real_v) * scale
        ry = mid_y - rh if real_v >= 0 else mid_y
        real_fill = "#64748b" if quality == "FAULTED" else ("#10b981" if real_v >= 0 else "#ef4444")

        parts.append(
            f'<rect x="{cx - bar_w - 2:.1f}" y="{ey:.1f}" width="{bar_w:.1f}" height="{max(1.0, eh):.1f}" rx="2" fill="#f59e0b" opacity="0.7" />'
        )
        parts.append(
            f'<rect x="{cx + 2:.1f}" y="{ry:.1f}" width="{bar_w:.1f}" height="{max(1.0, rh):.1f}" rx="2" fill="{real_fill}" />'
        )
        day_lbl = _html.escape(str(r.get("day") or "")[-5:])
        parts.append(
            f'<text x="{cx:.1f}" y="{bottom + 18}" text-anchor="middle" class="axis-label">{day_lbl}</text>'
        )
        if quality == "FAULTED":
            parts.append(
                f'<text x="{cx:.1f}" y="{bottom + 34}" text-anchor="middle" class="fault-tag">FAULTED</text>'
            )
        elif ratio is not None:
            parts.append(
                f'<text x="{cx:.1f}" y="{bottom + 34}" text-anchor="middle" class="ratio-tag">{ratio * 100.0:.0f}%</text>'
            )

    parts.append("</svg>")
    return "\n".join(parts)


def _render_delta_svg(rows):
    recent = list(rows or [])[-14:]
    width, height = 560, 240
    left, right, top, bottom = 48, 536, 20, 195
    plot_w = right - left
    plot_h = bottom - top
    mid_y = top + plot_h * 0.5

    vals = []
    for r in recent:
        for k in ("delta_solar_kwh", "delta_load_kwh"):
            v = _to_float(r.get(k))
            if v is not None:
                vals.append(abs(v))
    max_val = max(vals + [1.0])
    scale = (plot_h * 0.44) / max_val

    parts = [
        f'<svg viewBox="0 0 {width} {height}" preserveAspectRatio="xMidYMid meet">',
        f'<line x1="{left}" y1="{mid_y:.1f}" x2="{right}" y2="{mid_y:.1f}" stroke="#475569" stroke-width="1" />',
        f'<text x="{left - 6}" y="{top + 10}" text-anchor="end" class="axis-label">+{max_val:.1f}</text>',
        f'<text x="{left - 6}" y="{mid_y + 4:.1f}" text-anchor="end" class="axis-label">0</text>',
        f'<text x="{left - 6}" y="{bottom}" text-anchor="end" class="axis-label">-{max_val:.1f}</text>',
    ]
    n = max(1, len(recent))
    slot_w = plot_w / n
    bar_w = max(6.0, min(18.0, slot_w * 0.32))

    for i, r in enumerate(recent):
        x0 = left + i * slot_w
        cx = x0 + slot_w / 2.0
        ds = _to_float(r.get("delta_solar_kwh")) or 0.0
        dl = _to_float(r.get("delta_load_kwh")) or 0.0

        sh = abs(ds) * scale
        sy = mid_y - sh if ds >= 0 else mid_y
        lh = abs(dl) * scale
        ly = mid_y - lh if dl >= 0 else mid_y

        parts.append(
            f'<rect x="{cx - bar_w - 2:.1f}" y="{sy:.1f}" width="{bar_w:.1f}" height="{max(1.0, sh):.1f}" rx="2" fill="#fbbf24" />'
        )
        parts.append(
            f'<rect x="{cx + 2:.1f}" y="{ly:.1f}" width="{bar_w:.1f}" height="{max(1.0, lh):.1f}" rx="2" fill="#38bdf8" />'
        )
        day_lbl = _html.escape(str(r.get("day") or "")[-5:])
        parts.append(
            f'<text x="{cx:.1f}" y="{bottom + 18}" text-anchor="middle" class="axis-label">{day_lbl}</text>'
        )

    parts.append("</svg>")
    return "\n".join(parts)


def compute_rolling_24h_usage(ha_env, load_profile=None, now=None, tz=None) -> list[dict]:
    """Fetch last 24h of sensor.luxpower_home_consumption and pair hourly integrated kWh with expected load."""
    local_tz = tz or lpc.LONDON_TZ
    if now is None:
        now_dt = datetime.datetime.now(local_tz)
    elif isinstance(now, datetime.datetime):
        now_dt = now.astimezone(local_tz) if now.tzinfo else now.replace(tzinfo=local_tz)
    else:
        now_dt = datetime.datetime.now(local_tz)

    start_dt = now_dt - datetime.timedelta(hours=24)
    try:
        samples = lpc.fetch_history(ha_env, "sensor.luxpower_home_consumption", start_dt, now_dt)
    except Exception:  # noqa: BLE001  # boundary fallback/logging
        samples = []
    samples = sorted(
        ((ts, v) for ts, v in (samples or []) if v <= opt.MAX_PLAUSIBLE_LOAD_W),
        key=lambda item: lpc._to_utc(item[0]),
    )

    profile = load_profile or {}
    buckets = []
    for i in range(24):
        w_start = start_dt + datetime.timedelta(hours=i)
        w_end = w_start + datetime.timedelta(hours=1)
        hour_int = w_start.astimezone(local_tz).hour
        actual_kwh, _ = lpc.integrate_kwh(
            samples,
            w_start.astimezone(datetime.UTC),
            w_end.astimezone(datetime.UTC),
        )
        expected_kwh = round(float(profile.get(hour_int, 0.0) or 0.0), 3)
        buckets.append(
            {
                "hour": f"{hour_int:02d}",
                "expected_kwh": expected_kwh,
                "actual_kwh": round(float(actual_kwh or 0.0), 3),
            }
        )
    return buckets


def _render_rolling_24h_svg(rolling_24h):
    pts = list(rolling_24h or [])[:24]
    if not pts:
        return '<div class="tile-sub">No rolling 24h usage data available.</div>'
    width, height = 560, 240
    left, right, top, bottom = 48, 536, 20, 195
    plot_w = right - left
    plot_h = bottom - top

    vals = []
    for p in pts:
        for k in ("expected_kwh", "actual_kwh"):
            v = _to_float(p.get(k))
            if v is not None and v >= 0:
                vals.append(v)
    max_val = max(vals + [1.0])
    scale = (plot_h * 0.88) / max_val

    parts = [
        f'<svg viewBox="0 0 {width} {height}" preserveAspectRatio="xMidYMid meet">',
        f'<line x1="{left}" y1="{bottom:.1f}" x2="{right}" y2="{bottom:.1f}" stroke="#475569" stroke-width="1" />',
        f'<text x="{left - 6}" y="{top + 10}" text-anchor="end" class="axis-label">{max_val:.1f}</text>',
        f'<text x="{left - 6}" y="{bottom:.1f}" text-anchor="end" class="axis-label">0</text>',
    ]
    n = max(1, len(pts))
    slot_w = plot_w / n
    bar_w = max(3.0, min(10.0, slot_w * 0.36))

    for i, p in enumerate(pts):
        x0 = left + i * slot_w
        cx = x0 + slot_w / 2.0
        exp_v = max(0.0, _to_float(p.get("expected_kwh")) or 0.0)
        act_v = max(0.0, _to_float(p.get("actual_kwh")) or 0.0)

        eh = exp_v * scale
        ey = bottom - eh
        ah = act_v * scale
        ay = bottom - ah

        parts.append(
            f'<rect x="{cx - bar_w - 1:.1f}" y="{ey:.1f}" width="{bar_w:.1f}" height="{max(1.0, eh):.1f}" rx="1.5" fill="#94a3b8" opacity="0.7" />'
        )
        parts.append(
            f'<rect x="{cx + 1:.1f}" y="{ay:.1f}" width="{bar_w:.1f}" height="{max(1.0, ah):.1f}" rx="1.5" fill="#38bdf8" />'
        )
        if i % 3 == 0 or i == n - 1:
            hr_lbl = _html.escape(str(p.get("hour") or f"{i:02d}"))
            parts.append(
                f'<text x="{cx:.1f}" y="{bottom + 18}" text-anchor="middle" class="axis-label">{hr_lbl}</text>'
            )

    parts.append("</svg>")
    return "\n".join(parts)


_PERFORMANCE_PAGE_STYLE = """        * { box-sizing: border-box; }
        html, body {
            width: 100%;
            height: 100%;
            height: 100dvh;
            overflow: hidden;
            margin: 0;
            padding: 0;
            background-color: #0f172a;
            color: #f8fafc;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
        }
        body {
            padding: 20px 28px;
            display: flex;
            flex-direction: column;
            gap: 16px;
        }
        .header {
            display: flex;
            align-items: center;
            justify-content: space-between;
            border-bottom: 1px solid #334155;
            padding-bottom: 10px;
        }
        .header-title {
            font-size: 22px;
            font-weight: 700;
            color: #e2e8f0;
            display: flex;
            align-items: center;
            gap: 12px;
        }
        .header-stamp {
            font-size: 14px;
            color: #94a3b8;
            font-variant-numeric: tabular-nums;
        }
        .badge {
            font-size: 12px;
            font-weight: 700;
            padding: 4px 10px;
            border-radius: 999px;
            letter-spacing: 0.06em;
        }
        .badge-faulted {
            background-color: rgba(239, 68, 68, 0.2);
            color: #fca5a5;
            border: 1px solid #ef4444;
        }
        .badge-measured {
            background-color: rgba(16, 185, 129, 0.2);
            color: #6ee7b7;
            border: 1px solid #10b981;
        }
        .kpi-grid {
            display: grid;
            grid-template-columns: repeat(4, minmax(0, 1fr));
            gap: 16px;
        }
        .tile {
            background-color: #1e293b;
            border: 1px solid #334155;
            border-radius: 14px;
            padding: 16px 20px;
            display: flex;
            flex-direction: column;
            justify-content: space-between;
        }
        .tile-label {
            font-size: 13px;
            font-weight: 600;
            text-transform: uppercase;
            letter-spacing: 0.08em;
            color: #94a3b8;
        }
        .tile-value {
            font-size: 40px;
            font-weight: 800;
            line-height: 1.1;
            margin-top: 8px;
            font-variant-numeric: tabular-nums;
        }
        .tile-sub {
            font-size: 14px;
            font-weight: 600;
            color: #94a3b8;
            margin-top: 8px;
            font-variant-numeric: tabular-nums;
        }
        .charts-grid {
            flex: 1;
            min-height: 0;
            display: grid;
            grid-template-columns: repeat(3, minmax(0, 1fr));
            gap: 16px;
        }
        .chart-card {
            background-color: #1e293b;
            border: 1px solid #334155;
            border-radius: 14px;
            padding: 14px 18px;
            display: flex;
            flex-direction: column;
            gap: 8px;
            min-height: 0;
        }
        .chart-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 8px;
            flex-wrap: wrap;
        }
        .chart-title {
            font-size: 16px;
            font-weight: 600;
            color: #e2e8f0;
        }
        .chart-legend {
            display: flex;
            gap: 10px;
            align-items: center;
            font-size: 12px;
            color: #cbd5e1;
        }
        .legend-item {
            display: inline-flex;
            align-items: center;
            gap: 5px;
        }
        .legend-swatch {
            width: 10px;
            height: 10px;
            border-radius: 2px;
            display: inline-block;
        }
        svg {
            width: 100%;
            flex: 1;
            min-height: 0;
        }
        .axis-label {
            fill: #94a3b8;
            font-size: 12px;
            font-variant-numeric: tabular-nums;
        }
        .ratio-tag {
            fill: #34d399;
            font-size: 11px;
            font-weight: 700;
        }
        .fault-tag {
            fill: #f87171;
            font-size: 10px;
            font-weight: 700;
        }"""


def _summarize_performance_rows(rows: list[dict]) -> dict:
    """Compute header/KPI summary values from sorted post_analysis rows."""
    latest = rows[-1] if rows else {}
    latest_day = _html.escape(str(latest.get("day") or "\u2014"))
    latest_quality = (latest.get("data_quality") or "MEASURED").upper() if latest else "MEASURED"
    latest_ratio = None if latest_quality == "FAULTED" else _to_float(latest.get("realization_ratio"))

    measured_recent = [
        _to_float(r.get("realization_ratio"))
        for r in rows[-7:]
        if (r.get("data_quality") or "MEASURED").upper() == "MEASURED"
        and _to_float(r.get("realization_ratio")) is not None
    ]
    avg_7d_ratio = (sum(measured_recent) / len(measured_recent)) if measured_recent else None

    option_a_rows = [r for r in rows if _to_float(r.get("expected_bill_delta_gbp")) is not None]
    gbp_rows = option_a_rows if option_a_rows else rows
    legacy_excluded = len(rows) - len(option_a_rows) if option_a_rows else 0
    measured_gbp_rows = [
        r for r in gbp_rows if (r.get("data_quality") or "MEASURED").upper() == "MEASURED"
    ]
    faulted_days = [
        str(r.get("day") or "")
        for r in rows
        if (r.get("data_quality") or "MEASURED").upper() == "FAULTED"
    ]
    latest_soc_delta_val = None if latest_quality == "FAULTED" else _to_float(latest.get("delta_soc_pct"))
    return {
        "latest_day": latest_day,
        "latest_quality": latest_quality,
        "latest_ratio": latest_ratio,
        "measured_recent_count": len(measured_recent),
        "avg_7d_ratio": avg_7d_ratio,
        "gbp_rows": gbp_rows,
        "legacy_note": f" ({legacy_excluded} pre-v8 excl.)" if legacy_excluded else "",
        "cum_expected_gbp": sum(_row_expected_cash(r) or 0.0 for r in measured_gbp_rows),
        "cum_realized_gbp": sum(_to_float(r.get("realized_gbp")) or 0.0 for r in measured_gbp_rows),
        "faulted_days": faulted_days,
        "latest_solar_delta": _fmt_signed(_to_float(latest.get("delta_solar_kwh")), dp=2, unit=" kWh"),
        "latest_load_delta": _fmt_signed(_to_float(latest.get("delta_load_kwh")), dp=2, unit=" kWh"),
        "latest_soc_delta": _fmt_signed(latest_soc_delta_val, dp=1, unit=" pts"),
    }


def render_performance_page(rows, rolling_24h=None, now=None) -> str:
    """Render standalone dark-themed 1280x800 HTML page for Optimizer Performance."""
    rows = sorted(list(rows or []), key=lambda r: str(r.get("day") or ""))
    if now is None:
        now_dt = datetime.datetime.now(lpc.LONDON_TZ)
    elif isinstance(now, datetime.datetime):
        now_dt = now if now.tzinfo else now.replace(tzinfo=lpc.LONDON_TZ)
    else:
        now_dt = datetime.datetime.now(lpc.LONDON_TZ)
    stamp = now_dt.strftime("%d %b %Y %H:%M %Z")

    s = _summarize_performance_rows(rows)
    badge_html = (
        f'<span class="badge badge-faulted">FAULTED ({len(s["faulted_days"])}d quarantined)</span>'
        if s["faulted_days"]
        else '<span class="badge badge-measured">MEASURED</span>'
    )
    gbp_svg = _render_gbp_svg(s["gbp_rows"])
    delta_svg = _render_delta_svg(rows)
    rolling_svg = _render_rolling_24h_svg(rolling_24h)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta http-equiv="refresh" content="300">
    <title>Optimizer Performance</title>
    <style>
{_PERFORMANCE_PAGE_STYLE}
    </style>
</head>
<body>
    <div class="header">
        <div class="header-title">
            <span>Optimizer Performance</span>
            {badge_html}
        </div>
        <div class="header-stamp">Latest day {s["latest_day"]} \u00b7 Updated {stamp}</div>
    </div>
    <div class="kpi-grid">
        <div class="tile">
            <div class="tile-label">Latest Realization ({s["latest_day"]})</div>
            <div class="tile-value" style="color: #34d399;">{_fmt_pct(s["latest_ratio"])}</div>
            <div class="tile-sub">Quality: {_html.escape(s["latest_quality"])}</div>
        </div>
        <div class="tile">
            <div class="tile-label">7-Day Measured Avg</div>
            <div class="tile-value" style="color: #fbbf24;">{_fmt_pct(s["avg_7d_ratio"])}</div>
            <div class="tile-sub">{s["measured_recent_count"]} measured day(s)</div>
        </div>
        <div class="tile">
            <div class="tile-label">Cumulative GBP (Measured)</div>
            <div class="tile-value" style="color: #10b981;">{_fmt_gbp(s["cum_realized_gbp"])}</div>
            <div class="tile-sub">Expected {_fmt_gbp(s["cum_expected_gbp"])}{s["legacy_note"]}</div>
        </div>
        <div class="tile">
            <div class="tile-label">Latest Deltas</div>
            <div class="tile-value" style="font-size: 26px; color: #38bdf8;">Solar {s["latest_solar_delta"]}</div>
            <div class="tile-sub">Load {s["latest_load_delta"]} \u00b7 SoC {s["latest_soc_delta"]}</div>
        </div>
    </div>
    <div class="charts-grid">
        <div class="chart-card">
            <div class="chart-header">
                <div class="chart-title">Expected vs Realized GBP &amp; Realization Ratio</div>
                <div class="chart-legend">
                    <span class="legend-item"><span class="legend-swatch" style="background:#f59e0b;"></span>Expected £</span>
                    <span class="legend-item"><span class="legend-swatch" style="background:#10b981;"></span>Realized £</span>
                    <span class="legend-item"><span class="legend-swatch" style="background:#ef4444;"></span>Loss</span>
                    <span class="legend-item"><span class="legend-swatch" style="background:#64748b;"></span>Faulted</span>
                </div>
            </div>
            {gbp_svg}
        </div>
        <div class="chart-card">
            <div class="chart-header">
                <div class="chart-title">Solar vs Load Delta (kWh, actual - expected)</div>
                <div class="chart-legend">
                    <span class="legend-item"><span class="legend-swatch" style="background:#fbbf24;"></span>Solar Δ</span>
                    <span class="legend-item"><span class="legend-swatch" style="background:#38bdf8;"></span>Load Δ</span>
                </div>
            </div>
            {delta_svg}
        </div>
        <div class="chart-card">
            <div class="chart-header">
                <div class="chart-title">Rolling 24h Usage (Expected vs Actual kWh/h)</div>
                <div class="chart-legend">
                    <span class="legend-item"><span class="legend-swatch" style="background:#94a3b8;"></span>Expected kWh/h</span>
                    <span class="legend-item"><span class="legend-swatch" style="background:#38bdf8;"></span>Actual kWh/h</span>
                </div>
            </div>
            {rolling_svg}
        </div>
    </div>
</body>
</html>"""


def publish_performance_page(html, env=None) -> bool:
    """Atomically stream rendered performance HTML to the kitchen display over SSH."""
    from luxpower.clients import kiosk_ssh as _kiosk

    if not isinstance(html, str) or not html.startswith("<!DOCTYPE html"):
        return False

    base_cfg = _kiosk.load_kiosk_env(
        env_module_value=sp.KIOSK_ENV_FILE,
        key_module_value=sp.DEFAULT_KIOSK_SSH_KEY,
    )
    if env is None:
        host = base_cfg["KIOSK_SSH_HOST"]
        key = base_cfg["KIOSK_SSH_KEY"]
        remote_path = (
            os.environ.get("KIOSK_PERF_REMOTE_PATH")
            or base_cfg["KIOSK_PERF_REMOTE_PATH"]
            or DEFAULT_KIOSK_PERF_REMOTE_PATH
        )
        known_hosts = base_cfg["KIOSK_KNOWN_HOSTS"]
    else:
        host = env.get("KIOSK_SSH_HOST") or base_cfg["KIOSK_SSH_HOST"]
        key = env.get("KIOSK_SSH_KEY") or base_cfg["KIOSK_SSH_KEY"]
        remote_path = (
            env.get("KIOSK_PERF_REMOTE_PATH")
            or os.environ.get("KIOSK_PERF_REMOTE_PATH")
            or DEFAULT_KIOSK_PERF_REMOTE_PATH
        )
        known_hosts = (
            _cfg.kiosk_known_hosts(env["KIOSK_KNOWN_HOSTS"])
            if "KIOSK_KNOWN_HOSTS" in env
            else base_cfg["KIOSK_KNOWN_HOSTS"]
        )

    return _kiosk.publish_html(
        html,
        host=host,
        key=key,
        remote_path=remote_path,
        known_hosts=known_hosts,
        success_event="performance_page_published",
        failure_event="performance_page_publish_failed",
        failure_level="WARNING",
        warn_stderr_prefix=None,
    )


def main(day=None, ha_env_file=None, db_path=None):
    """Run post-pass analysis for `day`: silent on success (0), 1-line print and exit 1 on failure."""
    env_path = _cfg.ha_env_file(ha_env_file, module_value=lpc.HA_ENV_FILE)
    env = lpc.load_ha_env(env_path)
    if not env.get("HA_URL") or not env.get("HA_TOKEN"):
        print(f"FAIL: missing Home Assistant credentials in {env_path}")
        lpc.log_event("ERROR", "post_analysis_credentials_missing", path=env_path)
        return 1
    try:
        target_day = _resolve_day(day)
        row = evaluate_day(env, target_day, db_path=db_path)
        row = upsert_row(row, db_path=db_path)
        publish_performance_sensor(env, row)
        try:
            all_rows = ldb.post_analysis_rows(db_path)
            try:
                load_profile = opt.get_historical_load_profile(env)
                rolling_24h = compute_rolling_24h_usage(env, load_profile=load_profile)
            except Exception:  # noqa: BLE001  # boundary fallback/logging
                rolling_24h = None
            html = render_performance_page(all_rows, rolling_24h=rolling_24h)
            publish_performance_page(html)
        except Exception as pub_exc:  # noqa: BLE001  # boundary fallback/logging
            lpc.log_event("WARNING", "post_analysis_page_hook_failed", error=str(pub_exc))
        lpc.log_event(
            "INFO",
            "post_analysis_complete",
            day=row.get("day"),
            realization_ratio=row.get("realization_ratio"),
            data_quality=row.get("data_quality"),
            notes=row.get("notes") or None,
        )
        return 0
    except Exception as exc:  # noqa: BLE001  # boundary fallback/logging
        print(f"FAIL: post_analysis error ({type(exc).__name__}: {exc})")
        lpc.log_event("ERROR", "post_analysis_failed", error=str(exc))
        return 1


if __name__ == "__main__":
    arg_day = sys.argv[1] if len(sys.argv) > 1 else None
    sys.exit(main(day=arg_day))
