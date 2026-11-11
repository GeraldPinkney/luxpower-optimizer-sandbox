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
import csv
import datetime
import json
import os
import sys
import urllib.request

SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS_DIR)

import luxpower_optimizer as opt                      # noqa: E402
import luxpower_common as lpc                          # noqa: E402
from ha import load_env                                # noqa: E402

LOGS = os.path.join(SCRIPTS_DIR, "logs")
CAPTURE_CSV = os.path.join(LOGS, "forecast_planes_capture.csv")
SCORE_CSV = os.path.join(LOGS, "forecast_planes_scores.csv")
GROUPS_JSON = os.path.join(LOGS, "forecast_plane_groups.json")
SOLAR_POWER_ENTITY = "sensor.luxpower_solar_power"

CAPTURE_FIELDS = [
    "captured_at", "operating_day", "entry_id", "label", "azimuth", "declination",
    "modules_power", "damping_morning", "damping_evening", "inverter_size",
    "forecast_kwh", "hours", "hourly_wh_json",
]
SCORE_FIELDS = [
    "scored_at", "operating_day", "entry_id", "label", "forecast_kwh", "actual_kwh",
    "error_pct", "bias_ratio", "morning_forecast_kwh", "morning_actual_kwh",
    "evening_forecast_kwh", "evening_actual_kwh", "mae_w", "hours_scored",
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
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + env["HA_TOKEN"]})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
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
        except Exception as e:                        # diagnostics unavailable
            out[entry_id] = {"error": str(e)[:80]}
    return out


def _entries(env, fetch_fn=None):
    """(entry_id, forecast_response) pairs, one per config entry."""
    fetch_fn = fetch_fn or opt.fetch_forecast_entries
    return list(fetch_fn(env))


def label_for(entry_id, plane):
    """Human-readable plane label; entry id kept as the tie-breaker."""
    if "error" in plane or "azimuth" not in plane:
        return f"{entry_id[:12]}(unknown plane)"
    return (f"az{plane['azimuth']}/dec{plane['declination']}/{plane['modules_power']}W"
            f"/dm{plane.get('damping_morning')}/de{plane.get('damping_evening')}"
            f"/inv{plane.get('inverter_size') or '-'}#{entry_id[:8]}")


def curve_for_day(resp, day):
    """{hour: Wh} for `day`, from one entry's response (wh_period preferred)."""
    wh = resp.get("wh_period", {}) or {}
    watts = resp.get("watts", {}) or {}
    out = {}
    for ts in sorted(set(list(wh) + list(watts))):
        if lpc.local_date(ts) != day:
            continue
        value = float(wh[ts]) if ts in wh else float(watts.get(ts, 0.0))
        h = lpc.local_hour(ts)
        out[h] = out.get(h, 0.0) + value
    return out


_TABLES = {
    os.path.abspath(CAPTURE_CSV): "forecast_planes_capture",
    os.path.abspath(SCORE_CSV): "forecast_planes_scores",
}


def _table(path):
    """The SQLite table backing this CSV, or None for an ad-hoc path (tests)."""
    import luxpower_db as ldb
    return _TABLES.get(os.path.abspath(path))


def _read(path):
    table = _table(path)
    if table:
        import luxpower_db as ldb
        if ldb.read_mode() == "sqlite":
            rows = ldb.phase2_rows_safe(table)
            if rows is not None:
                return rows
    if not os.path.exists(path):
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def _append(path, fields, row):
    table = _table(path)
    if table:
        import luxpower_db as ldb
        if not ldb.flat_write():
            ldb.write(table, row)
            return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    new = not os.path.exists(path) or os.path.getsize(path) == 0
    lpc.guard_csv_header(path, fields, label=os.path.basename(path))
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(row)
    if table:
        import luxpower_db as ldb
        ldb.write(table, row)


def capture(day=None, env=None, fetch_fn=None, capture_csv=CAPTURE_CSV, planes_fn=None):
    """Snapshot each entry's curve for `day`. Skips entries already captured."""
    env = env or load_env()
    day = day or datetime.datetime.now().astimezone().date()
    planes = (planes_fn or entry_planes)(env)
    existing = {(r["operating_day"], r["entry_id"]) for r in _read(capture_csv)}
    rows = []
    for entry_id, resp in _entries(env, fetch_fn):
        if (day.isoformat(), entry_id) in existing:
            continue
        curve = curve_for_day(resp, day)
        if not curve:
            continue
        plane = planes.get(entry_id, {})
        row = {
            "captured_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "operating_day": day.isoformat(),
            "entry_id": entry_id,
            "label": label_for(entry_id, plane),
            "azimuth": plane.get("azimuth"), "declination": plane.get("declination"),
            "modules_power": plane.get("modules_power"),
            "damping_morning": plane.get("damping_morning"),
            "damping_evening": plane.get("damping_evening"),
            "inverter_size": plane.get("inverter_size") or "",
            "forecast_kwh": round(sum(curve.values()) / 1000.0, 3),
            "hours": len(curve),
            "hourly_wh_json": json.dumps({str(k): round(v, 1) for k, v in sorted(curve.items())}),
        }
        _append(capture_csv, CAPTURE_FIELDS, row)
        rows.append(row)
    return rows


def load_groups(path=GROUPS_JSON):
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
    if not os.path.exists(path):
        return {}
    try:
        with open(path) as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return {}
    out = {}
    for name, spec in raw.items():
        if isinstance(spec, list):
            out[name] = {"entries": list(spec), "scales": [1.0], "cap_w": None}
        elif isinstance(spec, dict):
            out[name] = {"entries": list(spec.get("entries", [])),
                         "scales": list(spec.get("scales") or [1.0]),
                         "cap_w": spec.get("cap_w")}
    return out


def _score_curve(curve_kwh, actual_by_hour, day, entry_id, label, score_csv, done):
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
        "scored_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "operating_day": day.isoformat(), "entry_id": entry_id, "label": label,
        "forecast_kwh": total_f, "actual_kwh": total_a,
        "error_pct": round((total_f - total_a) / total_a * 100.0, 1) if total_a > 0.05 else "",
        "bias_ratio": round(total_f / total_a, 3) if total_a > 0.05 else "",
        "morning_forecast_kwh": round(morning_f, 3), "morning_actual_kwh": round(morning_a, 3),
        "evening_forecast_kwh": round(evening_f, 3), "evening_actual_kwh": round(evening_a, 3),
        "mae_w": round(mae_w, 1) if mae_w is not None else "",
        "hours_scored": len(pairs),
    }
    _append(score_csv, SCORE_FIELDS, row)
    return row


def score_day(day, env=None, capture_csv=CAPTURE_CSV, score_csv=SCORE_CSV, history_fn=None,
              groups=None, tz=None):
    """Score every captured plane curve, plus every configured group, for `day`."""
    env = env or load_env()
    history_fn = history_fn or lpc.fetch_history
    groups = load_groups() if groups is None else groups
    start, end = lpc.window_bounds(day, lpc.DAY_START_HOUR, lpc.DAY_START_HOUR + 24)
    samples = history_fn(env, SOLAR_POWER_ENTITY, start, end)
    actual_by_hour = hourly_kwh(samples, start, end, tz=tz)
    done = {(r["operating_day"], r["entry_id"]) for r in _read(score_csv)}
    captured = [r for r in _read(capture_csv) if r["operating_day"] == day.isoformat()]
    rows = []
    per_entry = {}
    for r in captured:
        curve = {int(k): float(v) / 1000.0 for k, v in json.loads(r["hourly_wh_json"]).items()}
        per_entry[r["entry_id"]] = curve
        row = _score_curve(curve, actual_by_hour, day, r["entry_id"], r.get("label", ""),
                           score_csv, done)
        if row:
            rows.append(row)
    for name, spec in groups.items():
        base = {}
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
            row = _score_curve(merged, actual_by_hour, day, f"group:{name}{tag}{cap}",
                               f"group:{name}({len(spec['entries'])} planes){tag}{cap}",
                               score_csv, done)
            if row:
                rows.append(row)
    return rows


def hourly_kwh(samples, start, end, tz=None):
    """{hour: kWh} from (datetime, watts) samples, zero-order hold per hour bucket.

    `fetch_history` returns UTC timestamps while Forecast.Solar stamps are local,
    so samples must be converted to local time before bucketing or every hour is
    attributed one hour early during BST.
    """
    total = {}
    tz = tz or datetime.datetime.now().astimezone().tzinfo
    start, end = start.astimezone(tz), end.astimezone(tz)
    # Never integrate past the present: a partial day would otherwise hold the
    # last reading for hours that have not happened yet and inflate the actual.
    now = datetime.datetime.now().astimezone(tz)
    end = min(end, now)
    pts = sorted((ts.astimezone(tz), float(v)) for ts, v in samples if v is not None)

    def add(lo, hi, watts):
        cur = lo
        while cur < hi:
            hour_end = cur.replace(minute=0, second=0, microsecond=0) + datetime.timedelta(hours=1)
            seg_end = min(hi, hour_end)
            if seg_end > cur:
                total[cur.hour] = total.get(cur.hour, 0.0) + watts / 1000.0 * (
                    (seg_end - cur).total_seconds() / 3600.0)
            cur = seg_end

    for i in range(len(pts) - 1):
        lo, hi = max(pts[i][0], start), min(pts[i + 1][0], end)
        if hi > lo:
            add(lo, hi, pts[i][1])
    if pts:
        lo, hi = max(pts[-1][0], start), end
        if hi > lo:
            add(lo, hi, pts[-1][1])
    return total


def report(score_csv=SCORE_CSV):
    rows = _read(score_csv)
    if not rows:
        return "no scored days yet"
    by_label = {}
    for r in rows:
        by_label.setdefault(r["label"], []).append(r)
    lines = []
    for label, rs in sorted(by_label.items()):
        ratios = [float(r["bias_ratio"]) for r in rs if r["bias_ratio"] not in ("", None)]
        mae = [float(r["mae_w"]) for r in rs if r["mae_w"] not in ("", None)]
        if not ratios:
            continue
        lines.append(f"{label}: days={len(ratios)} mean_bias_ratio={sum(ratios)/len(ratios):.2f} "
                     f"mean_mae_w={(sum(mae)/len(mae) if mae else 0):.0f}")
    return "\n".join(lines)


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("action", choices=["capture", "score", "run", "report"])
    ap.add_argument("--day")
    a = ap.parse_args(argv)
    today = datetime.datetime.now().astimezone().date()
    day = datetime.date.fromisoformat(a.day) if a.day else today
    if a.action == "capture":
        for r in capture(day):
            print(f"captured {r['operating_day']} {r['label']} {r['forecast_kwh']} kWh")
    elif a.action == "score":
        for r in score_day(day):
            print(f"scored {r['operating_day']} {r['label']} "
                  f"forecast={r['forecast_kwh']} actual={r['actual_kwh']} err={r['error_pct']}%")
    elif a.action == "run":
        for r in score_day(today - datetime.timedelta(days=1)):
            print(f"scored {r['operating_day']} {r['label']} err={r['error_pct']}%")
        for r in capture(today):
            print(f"captured {r['operating_day']} {r['label']} {r['forecast_kwh']} kWh")
    else:
        print(report())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
