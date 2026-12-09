#!/usr/bin/env python3
"""LuxPower & Home Assistant Graphical Forecast vs. Actual Visualizer.

Generates:
1. Terminal ASCII Bar Charts for quick CLI inspection.
2. Standalone Dark-Themed HTML Dashboard (/opt/data/scripts/logs/luxpower_dashboard.html)
   with clean SVG bar/line charts comparing:
   - Forecast Solar vs. Actual Solar Generation
   - Forecast Household Usage vs. Actual Usage
"""

import datetime
import json
import os
import sys
import urllib.request
from zoneinfo import ZoneInfo

from luxpower import config as _cfg

HA_ENV_FILE = _cfg.DEFAULT_HA_ENV_FILE
HTML_OUTPUT_FILE = _cfg.DEFAULT_DASHBOARD_HTML
DAV_ENV_FILE = _cfg.DEFAULT_DAV_ENV_FILE
REMOTE_DASHBOARD_PATH = "Documents/hermes_dir/luxpower_dashboard.html"
DASHBOARD_TEMPLATE_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "templates", "dashboard.html"
)


def dashboard_html_path(output_file=None):
    """Target HTML output path: explicit parameter, LUXPOWER_DASHBOARD_HTML, LUXPOWER_DATA_DIR, or HTML_OUTPUT_FILE."""
    return _cfg.dashboard_html_path(output_file, module_value=HTML_OUTPUT_FILE)


def load_ha_env(ha_env_file=None):
    """HA_URL/HA_TOKEN from the env file, defaulting the URL as before."""
    env = lpc.load_ha_env(_cfg.ha_env_file(ha_env_file, module_value=HA_ENV_FILE))
    return {"HA_URL": env.get("HA_URL") or "http://192.168.178.84",
            "HA_TOKEN": env.get("HA_TOKEN", "")}


from luxpower import common as lpc  # noqa: E402
from luxpower.optimizer import get_historical_load_profile, get_hourly_solar_forecast  # noqa: E402


def fetch_data(ha_env_file=None):
    """Collect forecast, actual, load and SoC series from HA for the dashboard.
    """
    env = load_ha_env() if ha_env_file is None else load_ha_env(ha_env_file)
    base_url = env["HA_URL"].rstrip("/")
    token = env["HA_TOKEN"]

    now = datetime.datetime.now(datetime.UTC)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    iso_start = today_start.strftime("%Y-%m-%dT%H:%M:%S+00:00")

    # 1. Forecasts
    solar_forecast = get_hourly_solar_forecast(env)
    load_forecast = get_historical_load_profile(env, days=7)

    # 2. Actual Solar History
    url_solar = f"{base_url}/api/history/period/{iso_start}?filter_entity_id=sensor.luxpower_solar_power"
    req_solar = urllib.request.Request(url_solar, headers={"Authorization": "Bearer " + token})
    actual_solar_hourly: dict[int, list[float]] = {h: [] for h in range(24)}
    try:
        with urllib.request.urlopen(req_solar, timeout=15) as res:
            data = json.loads(res.read().decode())
            if data and isinstance(data, list) and len(data) > 0:
                for p in data[0]:
                    if p.get("state"):
                        try:
                            w = float(p["state"])
                            ts = datetime.datetime.fromisoformat(p["last_updated"].replace("Z", "+00:00"))
                            actual_solar_hourly[ts.hour].append(w)
                        except (ValueError, TypeError):
                            pass
    except Exception as e:
        print(f"Warning: Failed to fetch actual solar history ({e})", file=sys.stderr)
        lpc.log_event("WARNING", "chart_history_unavailable", series="actual_solar", error=str(e))

    actual_solar = {h: round(sum(actual_solar_hourly[h])/len(actual_solar_hourly[h])/1000.0, 3) if actual_solar_hourly[h] else 0.0 for h in range(24)}

    # 3. Actual Usage History
    url_usage = f"{base_url}/api/history/period/{iso_start}?filter_entity_id=sensor.luxpower_home_consumption"
    req_usage = urllib.request.Request(url_usage, headers={"Authorization": "Bearer " + token})
    actual_usage_hourly: dict[int, list[float]] = {h: [] for h in range(24)}
    try:
        with urllib.request.urlopen(req_usage, timeout=15) as res:
            data = json.loads(res.read().decode())
            if data and isinstance(data, list) and len(data) > 0:
                for p in data[0]:
                    if p.get("state"):
                        try:
                            w = float(p["state"])
                            ts = datetime.datetime.fromisoformat(p["last_updated"].replace("Z", "+00:00"))
                            actual_usage_hourly[ts.hour].append(w)
                        except (ValueError, TypeError):
                            pass
    except Exception as e:
        print(f"Warning: Failed to fetch actual usage history ({e})", file=sys.stderr)
        lpc.log_event("WARNING", "chart_history_unavailable", series="actual_usage", error=str(e))

    actual_usage = {h: round(sum(actual_usage_hourly[h])/len(actual_usage_hourly[h])/1000.0, 3) if actual_usage_hourly[h] else 0.0 for h in range(24)}

    # 4. Actual Battery SoC History
    url_soc = f"{base_url}/api/history/period/{iso_start}?filter_entity_id=sensor.luxpower_battery_soc"
    req_soc = urllib.request.Request(url_soc, headers={"Authorization": "Bearer " + token})
    actual_soc_hourly: dict[int, list[float]] = {h: [] for h in range(24)}
    try:
        with urllib.request.urlopen(req_soc, timeout=15) as res:
            data = json.loads(res.read().decode())
            if data and isinstance(data, list) and len(data) > 0:
                for p in data[0]:
                    if p.get("state"):
                        try:
                            s = float(p["state"])
                            ts = datetime.datetime.fromisoformat(p["last_updated"].replace("Z", "+00:00"))
                            actual_soc_hourly[ts.hour].append(s)
                        except (ValueError, TypeError):
                            pass
    except Exception as e:
        print(f"Warning: Failed to fetch battery SoC history ({e})", file=sys.stderr)
        lpc.log_event("WARNING", "chart_history_unavailable", series="battery_soc", error=str(e))

    actual_soc = {h: round(sum(actual_soc_hourly[h])/len(actual_soc_hourly[h]), 1) if actual_soc_hourly[h] else None for h in range(24)}

    # Virtual SoC Digital Twin State: the store's latest row mapped onto the day.
    # A missing, empty or unreadable store leaves the twin line off the chart
    # rather than failing the dashboard, and never leaves a half-built series.
    virtual_soc = {}
    try:
        from luxpower import db as _ldb
        v_data = _ldb.virtual_state() or {}
        if v_data:
            v_target = v_data.get("target_cutoff_soc", 50.0)
            v_1530 = v_data.get("virtual_soc_1530", 50.0)
            v_end = v_data.get("virtual_soc_end_of_day", 15.0)
            virtual_soc = {h: (v_target if h < 5 else v_1530 if h < 16 else v_end)
                           for h in range(24)}
    except Exception:
        virtual_soc = {}

    return {
        "solar_forecast": solar_forecast,
        "actual_solar": actual_solar,
        "load_forecast": load_forecast,
        "actual_usage": actual_usage,
        "actual_soc": actual_soc,
        "virtual_soc": virtual_soc,
        "current_hour": now.hour
    }

def print_cli_ascii_charts(data):
    """Print the compact terminal charts.
    """
    sf, sa = data["solar_forecast"], data["actual_solar"]
    lf, la = data["load_forecast"], data["actual_usage"]
    soc, vsoc = data["actual_soc"], data["virtual_soc"]
    curr_h = data["current_hour"]

    print("\n" + "="*80)
    print(" ☀️  SOLAR YIELD: FORECAST vs. ACTUAL GENERATION (kWh)")
    print("="*80)
    print("Hour  | Forecast Solar           | Actual Solar")
    print("------|--------------------------|--------------------------")
    for h in range(6, 20):
        f_kwh, a_kwh = sf.get(h, 0.0), sa.get(h, 0.0)
        f_bar, a_bar = "▒" * int(f_kwh * 8), "█" * int(a_kwh * 8)
        mark = " ◄ CURRENT" if h == curr_h else ""
        print(f"{h:02d}:00 | {f_kwh:5.2f} kWh {f_bar:<16} | {a_kwh:5.2f} kWh {a_bar:<16}{mark}")

    print("\n" + "="*80)
    print(" 🏠  HOUSEHOLD CONSUMPTION: FORECAST (7D Rolling) vs. ACTUAL (kWh)")
    print("="*80)
    print("Hour  | Forecast Usage (Rolling) | Actual Usage")
    print("------|--------------------------|--------------------------")
    for h in range(0, 24):
        f_kwh, a_kwh = lf.get(h, 0.0), la.get(h, 0.0)
        f_bar, a_bar = "░" * int(f_kwh * 12), "█" * int(a_kwh * 12)
        mark = " ◄ CURRENT" if h == curr_h else ""
        print(f"{h:02d}:00 | {f_kwh:5.2f} kWh {f_bar:<16} | {a_kwh:5.2f} kWh {a_bar:<16}{mark}")

    print("\n" + "="*80)
    print(" 🔋  BATTERY STATE OF CHARGE (SoC %): PHYSICAL vs. VIRTUAL DIGITAL TWIN")
    print("="*80)
    print("Hour  | Physical Inverter SoC (%)| Virtual Digital Twin SoC (%)")
    print("------|--------------------------|--------------------------")
    for h in range(0, 24):
        p_val = soc.get(h)
        p_str = f"{p_val:5.1f}%" if p_val is not None else " N/A  "
        p_bar = "█" * int((p_val or 0) / 5.0)
        v_val = vsoc.get(h)
        v_str = f"{v_val:5.1f}%" if v_val is not None else " N/A  "
        v_bar = "▒" * int((v_val or 0) / 5.0)
        mark = " ◄ CURRENT" if h == curr_h else ""
        print(f"{h:02d}:00 | {p_str} {p_bar:<20} | {v_str} {v_bar:<20}{mark}")

def generated_at_label(now=None):
    """Local timestamp with the zone's real abbreviation (BST/GMT), never a literal.

    The dashboard used to stamp a hardcoded "BST" onto local time, which is wrong
    for roughly five months of the year.
    """
    now = now or datetime.datetime.now().astimezone()
    return now.strftime("%Y-%m-%d %H:%M:%S %Z")


def _render_svg_series(hours, forecast, actual, soc, *, x_for_hour, bar_width,
                       bar2_offset, text_x_offset, label_fmt, soc_x_offset,
                       circle_r, forecast_class, actual_class):
    """Render SVG bar pairs and an overlaid SoC polyline for one chart."""
    max_val = max(max(forecast.values() or [1]), max(actual.values() or [1]), 1.0)
    lines = []
    soc_points = []
    for h in hours:
        x = x_for_hour(h)
        f_h = (forecast.get(h, 0.0) / max_val) * 160
        a_h = (actual.get(h, 0.0) / max_val) * 160
        label = label_fmt(h)
        lines.append(
            f'            <rect x="{x}" y="{180 - f_h}" width="{bar_width}" height="{f_h}" '
            f'class="{forecast_class}"><title>Hour {h:02d}:00 Forecast: {forecast.get(h, 0.0):.2f} kWh</title></rect>\n'
        )
        lines.append(
            f'            <rect x="{x + bar2_offset}" y="{180 - a_h}" width="{bar_width}" height="{a_h}" '
            f'class="{actual_class}"><title>Hour {h:02d}:00 Actual: {actual.get(h, 0.0):.2f} kWh</title></rect>\n'
        )
        lines.append(
            f'            <text x="{x + text_x_offset}" y="200" text-anchor="middle">{label}</text>\n'
        )

        s_val = soc.get(h)
        if s_val is not None:
            s_y = 180 - (s_val / 100.0) * 160
            soc_points.append(f"{x + soc_x_offset},{s_y:.1f}")

    if soc_points:
        polyline_pts = " ".join(soc_points)
        lines.append(f'            <polyline points="{polyline_pts}" class="line-soc" />\n')
        for pt in soc_points:
            px, py = pt.split(",")
            lines.append(f'            <circle cx="{px}" cy="{py}" r="{circle_r}" fill="#10b981" />\n')

    return "".join(lines)


_LONDON_TZ = ZoneInfo("Europe/London")


def _local_hour_for_ts(ts_iso: str) -> int | None:
    try:
        dt = datetime.datetime.fromisoformat(ts_iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.UTC)
        return dt.astimezone(_LONDON_TZ).hour
    except (ValueError, TypeError):
        return None


def load_comparison_history(db_path=None, days=30, today=None, live_data=None) -> dict:
    """Assemble Day (hourly) and Week (daily) solar forecast vs actual series from SQLite.

    Reads `solar_forecast_history` (EW calibrated/raw + Open-Meteo) and
    `solar_yield_history` (precedence: ha_history > ha_lts), with optional live
    HA fallback for `today`.
    """
    from luxpower import db as ldb

    target_db = ldb.db_path(db_path)
    day_map: dict[str, dict] = {}

    def _ensure_day(d_str: str) -> dict:
        if d_str not in day_map:
            day_map[d_str] = {
                "day": d_str,
                "actual": [0.0] * 24,
                "ew": [0.0] * 24,
                "ew_raw": [0.0] * 24,
                "om": [0.0] * 24,
                "has_actual": False,
                "has_ew": False,
                "has_ew_raw": False,
                "has_om": False,
                "data_quality": "MEASURED",
            }
        return day_map[d_str]

    if os.path.exists(target_db):
        con = ldb.connect(target_db)
        try:
            # 1. Forecasts: latest generated_at per (operating_day, plane_group, model_source, curve_kind, target_ts)
            f_rows = con.execute(
                """
                SELECT operating_day, target_ts, model_source, curve_kind, forecast_kwh, generated_at
                FROM solar_forecast_history
                WHERE plane_group = 'EW'
                  AND (
                    (model_source = 'forecast.solar' AND curve_kind IN ('calibrated', 'raw'))
                    OR (model_source = 'open-meteo' AND curve_kind = 'raw')
                  )
                ORDER BY generated_at ASC, forecast_id ASC
                """
            ).fetchall()
            latest_f: dict[tuple[str, str, str, str], float] = {}
            for op_day, target_ts, m_src, c_kind, val, _gen in f_rows:
                latest_f[(op_day, m_src, c_kind, target_ts)] = float(val or 0.0)

            for (op_day, m_src, c_kind, target_ts), val in latest_f.items():
                hr = _local_hour_for_ts(target_ts)
                if hr is None or not (0 <= hr < 24):
                    continue
                entry = _ensure_day(op_day)
                if m_src == "forecast.solar" and c_kind == "calibrated":
                    entry["ew"][hr] += val
                    entry["has_ew"] = True
                elif m_src == "forecast.solar" and c_kind == "raw":
                    entry["ew_raw"][hr] += val
                    entry["has_ew_raw"] = True
                elif m_src == "open-meteo":
                    entry["om"][hr] += val
                    entry["has_om"] = True

            # 2. Actual yield: precedence ha_history > ha_lts per (operating_day, timestamp)
            y_rows = con.execute(
                """
                SELECT operating_day, timestamp, sample_source, yield_kwh, data_quality
                FROM solar_yield_history
                """
            ).fetchall()
            best_y: dict[tuple[str, str], tuple[int, float, str]] = {}
            for op_day, ts, src, val, qual in y_rows:
                prio = 2 if src == "ha_history" else 1
                key = (op_day, ts)
                if key not in best_y or prio > best_y[key][0]:
                    best_y[key] = (prio, float(val or 0.0), qual or "MEASURED")

            for (op_day, ts), (_prio, val, qual) in best_y.items():
                hr = _local_hour_for_ts(ts)
                if hr is None or not (0 <= hr < 24):
                    continue
                entry = _ensure_day(op_day)
                entry["actual"][hr] += val
                entry["has_actual"] = True
                if qual == "FAULTED":
                    entry["data_quality"] = "FAULTED"
                elif qual == "HELD" and entry["data_quality"] != "FAULTED":
                    entry["data_quality"] = "HELD"
        finally:
            con.close()

    # 3. Live HA fallback for today if not yet scored in solar_yield_history
    today_str = (today or lpc.operating_day_for()).isoformat()
    if live_data:
        entry = _ensure_day(today_str)
        if not entry["has_actual"] and live_data.get("actual_solar"):
            for h in range(24):
                entry["actual"][h] = float(live_data["actual_solar"].get(h, 0.0) or 0.0)
            entry["has_actual"] = True
        if not entry["has_ew"] and live_data.get("solar_forecast"):
            for h in range(24):
                entry["ew"][h] = float(live_data["solar_forecast"].get(h, 0.0) or 0.0)
            entry["has_ew"] = True

    sorted_days = sorted(day_map.keys())[-days:]
    result_days = []
    for d_str in sorted_days:
        e = day_map[d_str]
        act_tot = round(sum(e["actual"]), 3) if e["has_actual"] else None
        ew_tot = round(sum(e["ew"]), 3) if e["has_ew"] else None
        om_tot = round(sum(e["om"]), 3) if e["has_om"] else None

        ew_err = (
            round(((ew_tot - act_tot) / act_tot) * 100.0, 1)
            if (act_tot and act_tot >= 0.05 and ew_tot is not None)
            else None
        )
        om_err = (
            round(((om_tot - act_tot) / act_tot) * 100.0, 1)
            if (act_tot and act_tot >= 0.05 and om_tot is not None)
            else None
        )
        ew_mae_w = (
            round(sum(abs(e["ew"][h] - e["actual"][h]) * 1000.0 for h in range(6, 21)) / 15.0, 1)
            if (e["has_actual"] and e["has_ew"])
            else None
        )
        om_mae_w = (
            round(sum(abs(e["om"][h] - e["actual"][h]) * 1000.0 for h in range(6, 21)) / 15.0, 1)
            if (e["has_actual"] and e["has_om"])
            else None
        )
        qual = e["data_quality"]
        if not e["has_om"] and qual == "MEASURED":
            qual = "FIT_WARMUP"

        result_days.append({
            "day": d_str,
            "actual": [round(x, 3) for x in e["actual"]],
            "ew": [round(x, 3) for x in e["ew"]] if e["has_ew"] else None,
            "ew_raw": [round(x, 3) for x in e["ew_raw"]] if e["has_ew_raw"] else None,
            "om": [round(x, 3) for x in e["om"]] if e["has_om"] else None,
            "actual_kwh": act_tot,
            "ew_kwh": ew_tot,
            "om_kwh": om_tot,
            "ew_err_pct": ew_err,
            "om_err_pct": om_err,
            "ew_mae_w": ew_mae_w,
            "om_mae_w": om_mae_w,
            "data_quality": qual,
        })

    return {"days": result_days}


def generate_html_dashboard(data, output_file=None, template_file=None):
    """Render the standalone HTML dashboard from templates/dashboard.html."""
    target = dashboard_html_path(output_file)
    template = template_file or DASHBOARD_TEMPLATE_FILE
    out_dir = os.path.dirname(target)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    sf, sa = data["solar_forecast"], data["actual_solar"]
    lf, la = data["load_forecast"], data["actual_usage"]
    soc = data["actual_soc"]

    tot_f_solar = sum(sf.get(h, 0.0) for h in range(24))
    tot_a_solar = sum(sa.get(h, 0.0) for h in range(24))
    tot_f_usage = sum(lf.get(h, 0.0) for h in range(24))
    tot_a_usage = sum(la.get(h, 0.0) for h in range(24))
    curr_soc = [v for v in soc.values() if v is not None]
    # No SoC data is not 50%: a fabricated midpoint is indistinguishable from a
    # measurement on the published dashboard (same class as P-63), so say N/A.
    latest_soc = curr_soc[-1] if curr_soc else None
    latest_soc_text = f"{latest_soc:.1f}%" if latest_soc is not None else "N/A"

    solar_svg = _render_svg_series(
        range(6, 21), sf, sa, soc,
        x_for_hour=lambda h: (h - 6) * 50 + 40,
        bar_width=18,
        bar2_offset=20,
        text_x_offset=10,
        label_fmt=lambda h: f"{h:02d}:00",
        soc_x_offset=19,
        circle_r="4",
        forecast_class="bar-forecast",
        actual_class="bar-actual",
    )
    usage_svg = _render_svg_series(
        range(0, 24), lf, la, soc,
        x_for_hour=lambda h: h * 40 + 20,
        bar_width=14,
        bar2_offset=16,
        text_x_offset=12,
        label_fmt=lambda h: f"{h:02d}",
        soc_x_offset=15,
        circle_r="3.5",
        forecast_class="bar-usage-forecast",
        actual_class="bar-usage-actual",
    )

    with open(template, encoding="utf-8") as f:
        html_content = f.read()

    comparison = data.get("comparison")
    if comparison is None:
        comparison = load_comparison_history(live_data=data)

    replacements = {
        "{{generated_at}}": generated_at_label(),
        "{{tot_f_solar}}": f"{tot_f_solar:.2f}",
        "{{tot_a_solar}}": f"{tot_a_solar:.2f}",
        "{{tot_f_usage}}": f"{tot_f_usage:.2f}",
        "{{tot_a_usage}}": f"{tot_a_usage:.2f}",
        "{{latest_soc_text}}": latest_soc_text,
        "{{solar_svg_content}}": solar_svg,
        "{{usage_svg_content}}": usage_svg,
        "{{comparison_json}}": json.dumps(comparison, separators=(",", ":")),
    }
    for placeholder, value in replacements.items():
        html_content = html_content.replace(placeholder, value)

    with open(target, "w", encoding="utf-8", newline="\n") as f:
        f.write(html_content)
    print(f"\n✅ Standalone Dark-Themed HTML Dashboard generated: {target}")
    return html_content


def publish_dashboard(html_content, remote_path=None, dav_env_file=None):
    """PUT the rendered dashboard to Nextcloud Documents/hermes_dir/.

    Split out of generate_html_dashboard so the render can be tested without a
    network: the upload used to run unconditionally whenever the DAV env file
    existed, which made "write to a temp dir" impossible to test honestly.
    Returns True when the PUT succeeded.
    """
    return lpc.publish_nextcloud_file(
        remote_path or REMOTE_DASHBOARD_PATH,
        html_content,
        dav_env_file=_cfg.dav_env_file(dav_env_file, module_value=DAV_ENV_FILE),
    )


def main(output_file=None, template_file=None, ha_env_file=None,
         dav_env_file=None, remote_path=None):
    output_file = dashboard_html_path(output_file)
    template_file = template_file or DASHBOARD_TEMPLATE_FILE
    ha_env_file = _cfg.ha_env_file(ha_env_file, module_value=HA_ENV_FILE)
    dav_env_file = _cfg.dav_env_file(dav_env_file, module_value=DAV_ENV_FILE)
    remote_path = remote_path or REMOTE_DASHBOARD_PATH
    print("Fetching live Home Assistant forecast & historical actuals...")
    lpc.log_event("INFO", "dashboard_run_start")
    data = fetch_data(ha_env_file=ha_env_file)
    print_cli_ascii_charts(data)
    html = generate_html_dashboard(
        data, output_file=output_file, template_file=template_file
    )
    publish_dashboard(html, remote_path=remote_path, dav_env_file=dav_env_file)
    return 0

