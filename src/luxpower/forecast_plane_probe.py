#!/usr/bin/env python3
"""Per-plane Forecast.Solar accuracy probe (P-43).

The planner merges *every* Forecast.Solar config entry into a single curve, so a
total-kWh error cannot say which plane setting is wrong. This tool keeps each
entry separate: it snapshots every entry's hourly curve for a day, then scores
each one against the measured PV for that day.

Plane settings are read from the integration's diagnostics endpoint, because the
forecast values alone cannot tell you what a plane was configured with.

Usage:
    python3 tools/forecast_plane_probe.py capture [--day YYYY-MM-DD]
    python3 tools/forecast_plane_probe.py score   [--day YYYY-MM-DD]
    python3 tools/forecast_plane_probe.py run      # score yesterday, capture today
    python3 tools/forecast_plane_probe.py report

Read-only against Home Assistant: no service calls that change state.
"""

import argparse
import datetime
import json
import os
import urllib.request
from typing import Any

from luxpower import common as lpc  # noqa: E402
from luxpower import config as _cfg  # noqa: E402
from luxpower.ha import load_env  # noqa: E402

LOGS = lpc.data_dir()  # env-overridable via LUXPOWER_DATA_DIR; was a private root derivation
CAPTURE_CSV = os.path.join(LOGS, "forecast_planes_capture.csv")
SCORE_CSV = os.path.join(LOGS, "forecast_planes_scores.csv")
GROUPS_JSON = _cfg.DEFAULT_FORECAST_GROUPS_FILE
SOLAR_POWER_ENTITY = "sensor.luxpower_solar_power"

CAPTURE_FIELDS = [
    "captured_at",
    "operating_day",
    "entry_id",
    "label",
    "azimuth",
    "declination",
    "modules_power",
    "damping_morning",
    "damping_evening",
    "inverter_size",
    "forecast_kwh",
    "hours",
    "hourly_wh_json",
]
SCORE_FIELDS = [
    "scored_at",
    "operating_day",
    "entry_id",
    "label",
    "forecast_kwh",
    "actual_kwh",
    "error_pct",
    "bias_ratio",
    "morning_forecast_kwh",
    "morning_actual_kwh",
    "evening_forecast_kwh",
    "evening_actual_kwh",
    "mae_w",
    "hours_scored",
]
# Morning is where damping acts; evening is where the forced-discharge reserve
# takes over. Splitting the error by these windows is the whole point of P-43.
MORNING_HOURS = range(7, 12)
EVENING_HOURS = range(16, 22)


def entry_planes(env):
    """Plane settings per forecast_solar entry, from the diagnostics endpoint."""
    base = env["HA_URL"].rstrip("/")
    out = {}
    for entry_id, _resp in _entries(env):
        url = f"{base}/api/diagnostics/config_entry/{entry_id}"
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + env["HA_TOKEN"]})  # noqa: S310  # http/https URL from config or fixed endpoint
        try:
            with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310  # http/https URL from config or fixed endpoint
                diag = json.loads(r.read())
            entry = diag.get("data", {}).get("entry", {})
            planes = [s.get("data", {}) for s in entry.get("subentries", [])] or [entry.get("data", {})]
            plane = planes[0] if planes else {}
            opts = entry.get("options", {}) or {}
            out[entry_id] = {
                "azimuth": plane.get("azimuth"),
                "declination": plane.get("declination"),
                "modules_power": plane.get("modules_power"),
                "damping_morning": opts.get("damping_morning", 0.0),
                "damping_evening": opts.get("damping_evening", 0.0),
                "inverter_size": opts.get("inverter_size"),
            }
        except Exception as e:  # diagnostics unavailable  # noqa: BLE001  # boundary fallback/logging
            out[entry_id] = {"error": str(e)[:80]}
    return out


def _entries(env, fetch_fn=None):
    """(entry_id, forecast_response) pairs, one per config entry."""
    if fetch_fn is None:
        from luxpower import optimizer as opt  # local: keeps the module import graph one-way

        fetch_fn = opt.fetch_forecast_entries
    return list(fetch_fn(env))


def label_for(entry_id, plane):
    """Human-readable plane label; entry id kept as the tie-breaker."""
    if "error" in plane or "azimuth" not in plane:
        return f"{entry_id[:12]}(unknown plane)"
    return (
        f"az{plane['azimuth']}/dec{plane['declination']}/{plane['modules_power']}W"
        f"/dm{plane.get('damping_morning')}/de{plane.get('damping_evening')}"
        f"/inv{plane.get('inverter_size') or '-'}#{entry_id[:8]}"
    )


def curve_for_day(resp, day):
    """{hour: Wh} for `day`, from one entry's response (wh_period preferred)."""
    from luxpower.planner import watts_interval_hours

    wh = resp.get("wh_period", {}) or {}
    watts = resp.get("watts", {}) or {}
    day_watts_stamps = [ts for ts in watts if lpc.local_date(ts) == day]
    watts_dt = watts_interval_hours(day_watts_stamps)
    out: dict[int, float] = {}
    for ts in sorted(set(list(wh) + list(watts))):
        if lpc.local_date(ts) != day:
            continue
        value = float(wh[ts]) if ts in wh else float(watts.get(ts, 0.0)) * watts_dt.get(ts, 1.0)
        h = lpc.local_hour(ts)
        out[h] = out.get(h, 0.0) + value
    return out


_TABLES = {
    os.path.abspath(CAPTURE_CSV): "forecast_planes_capture",
    os.path.abspath(SCORE_CSV): "forecast_planes_scores",
}


def _table(path):
    """The SQLite table backing this CSV, or None for an ad-hoc path (tests)."""
    return _TABLES.get(os.path.abspath(path))


def _read(path):
    """Rows for a capture/score path, from the store (TASK-55: there is no CSV)."""
    table = _table(path)
    if table is None:
        raise ValueError(f"no store table for {path!r}; the CSV fallback is gone (TASK-55)")
    from luxpower import db as ldb

    return ldb.phase2_rows_safe(table) or []


def _append(path, row):
    """Store one capture/score row (TASK-54: the CSV is no longer written)."""
    table = _table(path)
    if table is None:
        raise ValueError(f"no store table for {path!r}; the CSV fallback is gone (TASK-54)")
    from luxpower import db as ldb

    ldb.write(table, row)


def capture(day=None, env=None, fetch_fn=None, planes_fn=None, dry_run=False):
    """Snapshot each entry's curve for `day`. Skips entries already captured."""
    env = env if env is not None else load_env()
    day = day or datetime.datetime.now(lpc.LONDON_TZ).date()
    planes = (planes_fn or entry_planes)(env)
    existing = {(r["operating_day"], r["entry_id"]) for r in _read(CAPTURE_CSV)}
    rows = []
    for entry_id, resp in _entries(env, fetch_fn):
        if (day.isoformat(), entry_id) in existing:
            continue
        curve = curve_for_day(resp, day)
        if not curve:
            continue
        plane = planes.get(entry_id, {})
        row = {
            "captured_at": datetime.datetime.now(lpc.LONDON_TZ).isoformat(timespec="seconds"),
            "operating_day": day.isoformat(),
            "entry_id": entry_id,
            "label": label_for(entry_id, plane),
            "azimuth": plane.get("azimuth"),
            "declination": plane.get("declination"),
            "modules_power": plane.get("modules_power"),
            "damping_morning": plane.get("damping_morning"),
            "damping_evening": plane.get("damping_evening"),
            "inverter_size": plane.get("inverter_size") or "",
            "forecast_kwh": round(sum(curve.values()) / 1000.0, 3),
            "hours": len(curve),
            "hourly_wh_json": json.dumps({str(k): round(v, 1) for k, v in sorted(curve.items())}),
        }
        if not dry_run:
            _append(CAPTURE_CSV, row)
        rows.append(row)
    if rows and not dry_run:
        from luxpower import solar_history as sh

        ew_entries = (load_groups().get("EW") or {}).get("entries", [])
        sh.persist_plane_capture(rows, group_name="EW", entries=ew_entries)
    return rows


def load_groups(path=None):
    """Group definitions: planes scored as one forecast, at one or more scales.

    An east-west array is physically two planes and the planner consumes their
    *sum*, so a group is scored as a sum. A group may also list `scales`
    (multipliers on the summed curve, i.e. candidate installed kWp) and a
    `cap_w` (inverter AC ceiling, because a bigger array clips); those two are
    fitted from measured output instead of assumed from a nameplate.

    Accepted shapes:
        {"EW": ["id1", "id2"]}
        {"EW": {"entries": ["id1", "id2"], "scales": [1.0, 2.0], "cap_w": 3600}}
    """
    path = _cfg.forecast_groups_path(path, module_value=GROUPS_JSON)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return {}
    out = {}
    for name, spec in raw.items():
        if isinstance(spec, list):
            out[name] = {"entries": list(spec), "scales": [1.0], "cap_w": None}
        elif isinstance(spec, dict):
            out[name] = {
                "entries": list(spec.get("entries", [])),
                "scales": list(spec.get("scales") or [1.0]),
                "cap_w": spec.get("cap_w"),
            }
    return out


def _score_curve(curve_kwh, actual_by_hour, day, entry_id, label, done, dry_run=False):
    """Score one forecast curve against the measured hourly PV."""
    if (day.isoformat(), entry_id) in done:
        return None
    morning_f = sum(v for h, v in curve_kwh.items() if h in MORNING_HOURS)
    morning_a = sum(v for h, v in actual_by_hour.items() if h in MORNING_HOURS)
    evening_f = sum(v for h, v in curve_kwh.items() if h in EVENING_HOURS)
    evening_a = sum(v for h, v in actual_by_hour.items() if h in EVENING_HOURS)
    pairs = [(curve_kwh[h], actual_by_hour[h]) for h in sorted(curve_kwh) if h in actual_by_hour]
    mae_w = (sum(abs(f - a) for f, a in pairs) / len(pairs) * 1000.0) if pairs else None
    total_f = round(sum(curve_kwh.values()), 3)
    total_a = round(sum(actual_by_hour.values()), 3)
    row = {
        "scored_at": datetime.datetime.now(lpc.LONDON_TZ).isoformat(timespec="seconds"),
        "operating_day": day.isoformat(),
        "entry_id": entry_id,
        "label": label,
        "forecast_kwh": total_f,
        "actual_kwh": total_a,
        "error_pct": round((total_f - total_a) / total_a * 100.0, 1) if total_a > 0.05 else "",
        "bias_ratio": round(total_f / total_a, 3) if total_a > 0.05 else "",
        "morning_forecast_kwh": round(morning_f, 3),
        "morning_actual_kwh": round(morning_a, 3),
        "evening_forecast_kwh": round(evening_f, 3),
        "evening_actual_kwh": round(evening_a, 3),
        "mae_w": round(mae_w, 1) if mae_w is not None else "",
        "hours_scored": len(pairs),
    }
    if not dry_run:
        _append(SCORE_CSV, row)
    return row


def score_day(day, env=None, history_fn=None, groups=None, tz=None, dry_run=False):
    """Score every captured plane curve, plus every configured group, for `day`."""
    env = env if env is not None else load_env()
    history_fn = history_fn or lpc.fetch_history
    groups = load_groups() if groups is None else groups
    start, end = lpc.window_bounds(day, lpc.DAY_START_HOUR, lpc.DAY_START_HOUR + 24)
    samples = history_fn(env, SOLAR_POWER_ENTITY, start, end)
    actual_by_hour = hourly_kwh(samples, start, end, tz=tz)
    done = {(r["operating_day"], r["entry_id"]) for r in _read(SCORE_CSV)}
    captured = [r for r in _read(CAPTURE_CSV) if r["operating_day"] == day.isoformat()]
    rows = []
    per_entry = {}
    for r in captured:
        curve = {int(k): float(v) / 1000.0 for k, v in json.loads(r["hourly_wh_json"]).items()}
        per_entry[r["entry_id"]] = curve
        row = _score_curve(curve, actual_by_hour, day, r["entry_id"], r.get("label", ""), done, dry_run=dry_run)
        if row:
            rows.append(row)
    for name, spec in groups.items():
        base: dict[int, float] = {}
        for member in spec["entries"]:
            for h, kwh in per_entry.get(member, {}).items():
                base[h] = base.get(h, 0.0) + kwh
        if not base:
            continue
        for scale in spec["scales"]:
            merged = {h: kwh * scale for h, kwh in base.items()}
            if spec["cap_w"]:
                # Hourly average power above the AC ceiling cannot be delivered.
                merged = {h: min(kwh, spec["cap_w"] / 1000.0) for h, kwh in merged.items()}
            tag = f"x{scale:g}" if scale != 1.0 else ""
            cap = f"/cap{int(spec['cap_w'])}" if spec["cap_w"] else ""
            row = _score_curve(
                merged,
                actual_by_hour,
                day,
                f"group:{name}{tag}{cap}",
                f"group:{name}({len(spec['entries'])} planes){tag}{cap}",
                done,
                dry_run=dry_run,
            )
            if row:
                rows.append(row)
    if not dry_run:
        from luxpower import solar_history as sh

        has_ha = bool(env.get("HA_URL") and env.get("HA_TOKEN"))
        sh.persist_yield_for_day(
            day,
            source="auto" if has_ha else "ha_history",
            samples=samples,
            env=env,
        )
    return rows


def hourly_kwh(samples, start, end, tz=None):
    """{hour: kWh} from (datetime, watts) samples, zero-order hold per hour bucket.

    `fetch_history` returns UTC timestamps while Forecast.Solar stamps are local,
    so samples must be converted to local time before bucketing or every hour is
    attributed one hour early during BST.
    """
    total: dict[int, float] = {}
    tz = tz or lpc.LONDON_TZ
    start_utc = start.astimezone(datetime.UTC)
    end_utc = end.astimezone(datetime.UTC)
    # Never integrate past the present: a partial day would otherwise hold the
    # last reading for hours that have not happened yet and inflate the actual.
    now_utc = datetime.datetime.now(datetime.UTC)
    end_utc = min(end_utc, now_utc)
    pts = sorted((ts.astimezone(datetime.UTC), float(v)) for ts, v in samples if v is not None)

    def add(lo_utc, hi_utc, watts):
        cur = lo_utc.astimezone(tz)
        hi_local = hi_utc.astimezone(tz)
        while cur.astimezone(datetime.UTC) < hi_utc:
            next_hour_local = cur.replace(minute=0, second=0, microsecond=0) + datetime.timedelta(hours=1)
            next_hour_utc = next_hour_local.astimezone(datetime.UTC)
            seg_end_utc = min(hi_utc, next_hour_utc)
            if seg_end_utc <= cur.astimezone(datetime.UTC):
                # Fallback across unusual zone transitions: advance by 1 hour in UTC
                seg_end_utc = min(hi_utc, cur.astimezone(datetime.UTC) + datetime.timedelta(hours=1))
            if seg_end_utc > cur.astimezone(datetime.UTC):
                total[cur.hour] = total.get(cur.hour, 0.0) + watts / 1000.0 * (
                    (seg_end_utc - cur.astimezone(datetime.UTC)).total_seconds() / 3600.0
                )
            cur = seg_end_utc.astimezone(tz)
            if cur.astimezone(datetime.UTC) >= hi_utc and hi_local is not None:
                break

    for i in range(len(pts) - 1):
        lo, hi = max(pts[i][0], start_utc), min(pts[i + 1][0], end_utc)
        if hi > lo:
            add(lo, hi, pts[i][1])
    if pts:
        lo, hi = max(pts[-1][0], start_utc), end_utc
        if hi > lo:
            add(lo, hi, pts[-1][1])
    return total


def report():
    rows = _read(SCORE_CSV)
    if not rows:
        return "no scored days yet"
    by_label: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_label.setdefault(r["label"], []).append(r)
    lines = []
    for label, rs in sorted(by_label.items()):
        ratios = [float(r["bias_ratio"]) for r in rs if r["bias_ratio"] not in ("", None)]
        mae = [float(r["mae_w"]) for r in rs if r["mae_w"] not in ("", None)]
        if not ratios:
            continue
        lines.append(
            f"{label}: days={len(ratios)} mean_bias_ratio={sum(ratios) / len(ratios):.2f} "
            f"mean_mae_w={(sum(mae) / len(mae) if mae else 0):.0f}"
        )
    return "\n".join(lines)


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("action", choices=["capture", "score", "run", "report"])
    ap.add_argument("--day")
    a = ap.parse_args(argv)
    today = datetime.datetime.now(lpc.LONDON_TZ).date()
    day = datetime.date.fromisoformat(a.day) if a.day else today
    if a.action == "capture":
        for r in capture(day):
            print(f"captured {r['operating_day']} {r['label']} {r['forecast_kwh']} kWh")
    elif a.action == "score":
        for r in score_day(day):
            print(
                f"scored {r['operating_day']} {r['label']} "
                f"forecast={r['forecast_kwh']} actual={r['actual_kwh']} err={r['error_pct']}%"
            )
    elif a.action == "run":
        for r in score_day(today - datetime.timedelta(days=1)):
            print(f"scored {r['operating_day']} {r['label']} err={r['error_pct']}%")
        for r in capture(today):
            print(f"captured {r['operating_day']} {r['label']} {r['forecast_kwh']} kWh")
    else:
        print(report())
    return 0
