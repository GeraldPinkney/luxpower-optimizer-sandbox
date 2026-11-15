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

HA_ENV_FILE = "/opt/data/.homeassistant.env"
HTML_OUTPUT_FILE = "/opt/data/scripts/logs/luxpower_dashboard.html"
DAV_ENV_FILE = "/opt/data/.nextcloud_dav.env"

def load_ha_env():
    """HA_URL/HA_TOKEN from the env file, defaulting the URL as before."""
    env = lpc.load_ha_env(HA_ENV_FILE)
    return {"HA_URL": env.get("HA_URL") or "http://192.168.178.84",
            "HA_TOKEN": env.get("HA_TOKEN", "")}


# Import from THIS checkout, not /opt/data/scripts: run from a git worktree, the
# hardcoded path silently pulled the live tree's functions instead of the branch's.
REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
import luxpower_common as lpc  # noqa: E402
from luxpower_optimizer import get_hourly_solar_forecast, get_historical_load_profile  # noqa: E402

def fetch_data():
    """Collect forecast, actual, load and SoC series from HA for the dashboard.
    """
    env = load_ha_env()
    base_url = env["HA_URL"].rstrip("/")
    token = env["HA_TOKEN"]

    now = datetime.datetime.now(datetime.timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    iso_start = today_start.strftime("%Y-%m-%dT%H:%M:%S+00:00")

    # 1. Forecasts
    solar_forecast = get_hourly_solar_forecast(env)
    load_forecast = get_historical_load_profile(env, days=7)

    # 2. Actual Solar History
    url_solar = f"{base_url}/api/history/period/{iso_start}?filter_entity_id=sensor.luxpower_solar_power"
    req_solar = urllib.request.Request(url_solar, headers={"Authorization": "Bearer " + token})
    actual_solar_hourly = {h: [] for h in range(24)}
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
                        except (ValueError, TypeError): pass
    except Exception as e:
        print(f"Warning: Failed to fetch actual solar history ({e})", file=sys.stderr)
        lpc.log_event("WARNING", "chart_history_unavailable", series="actual_solar", error=str(e))

    actual_solar = {h: round(sum(actual_solar_hourly[h])/len(actual_solar_hourly[h])/1000.0, 3) if actual_solar_hourly[h] else 0.0 for h in range(24)}

    # 3. Actual Usage History
    url_usage = f"{base_url}/api/history/period/{iso_start}?filter_entity_id=sensor.luxpower_home_consumption"
    req_usage = urllib.request.Request(url_usage, headers={"Authorization": "Bearer " + token})
    actual_usage_hourly = {h: [] for h in range(24)}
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
                        except (ValueError, TypeError): pass
    except Exception as e:
        print(f"Warning: Failed to fetch actual usage history ({e})", file=sys.stderr)
        lpc.log_event("WARNING", "chart_history_unavailable", series="actual_usage", error=str(e))

    actual_usage = {h: round(sum(actual_usage_hourly[h])/len(actual_usage_hourly[h])/1000.0, 3) if actual_usage_hourly[h] else 0.0 for h in range(24)}

    # 4. Actual Battery SoC History
    url_soc = f"{base_url}/api/history/period/{iso_start}?filter_entity_id=sensor.luxpower_battery_soc"
    req_soc = urllib.request.Request(url_soc, headers={"Authorization": "Bearer " + token})
    actual_soc_hourly = {h: [] for h in range(24)}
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
                        except (ValueError, TypeError): pass
    except Exception as e:
        print(f"Warning: Failed to fetch battery SoC history ({e})", file=sys.stderr)
        lpc.log_event("WARNING", "chart_history_unavailable", series="battery_soc", error=str(e))

    actual_soc = {h: round(sum(actual_soc_hourly[h])/len(actual_soc_hourly[h]), 1) if actual_soc_hourly[h] else None for h in range(24)}

    # Virtual SoC Digital Twin State: the store's latest row mapped onto the day.
    # A missing, empty or unreadable store leaves the twin line off the chart
    # rather than failing the dashboard, and never leaves a half-built series.
    virtual_soc = {}
    try:
        import luxpower_db as _ldb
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


def generate_html_dashboard(data):
    """Render the standalone HTML dashboard (template with embedded CSS/JS).
    """
    os.makedirs(os.path.dirname(HTML_OUTPUT_FILE), exist_ok=True)
    sf, sa = data["solar_forecast"], data["actual_solar"]
    lf, la = data["load_forecast"], data["actual_usage"]
    soc, vsoc = data["actual_soc"], data["virtual_soc"]

    tot_f_solar = sum(sf.get(h, 0.0) for h in range(24))
    tot_a_solar = sum(sa.get(h, 0.0) for h in range(24))
    tot_f_usage = sum(lf.get(h, 0.0) for h in range(24))
    tot_a_usage = sum(la.get(h, 0.0) for h in range(24))
    curr_soc = [v for v in soc.values() if v is not None]
    # No SoC data is not 50%: a fabricated midpoint is indistinguishable from a
    # measurement on the published dashboard (same class as P-63), so say N/A.
    latest_soc = curr_soc[-1] if curr_soc else None
    latest_soc_text = f"{latest_soc:.1f}%" if latest_soc is not None else "N/A"

    html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>LuxPower & Home Assistant Forecast vs. Actual Dashboard</title>
    <style>
        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            background-color: #0f172a;
            color: #f8fafc;
            margin: 0;
            padding: 2rem;
        }}
        .header {{
            margin-bottom: 2rem;
            border-bottom: 1px solid #334155;
            padding-bottom: 1rem;
        }}
        .grid {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
            gap: 1.5rem;
            margin-bottom: 2rem;
        }}
        .card {{
            background-color: #1e293b;
            border-radius: 0.75rem;
            padding: 1.5rem;
            border: 1px solid #334155;
        }}
        .card-title {{
            font-size: 0.875rem;
            color: #94a3b8;
            text-transform: uppercase;
            letter-spacing: 0.05em;
        }}
        .card-value {{
            font-size: 1.875rem;
            font-weight: 700;
            margin-top: 0.5rem;
        }}
        .chart-container {{
            background-color: #1e293b;
            border-radius: 0.75rem;
            padding: 1.5rem;
            border: 1px solid #334155;
            margin-bottom: 2rem;
        }}
        .chart-title {{
            font-size: 1.25rem;
            font-weight: 600;
            margin-bottom: 1.5rem;
            display: flex;
            align-items: center;
            justify-content: space-between;
        }}
        .legend {{
            display: flex;
            gap: 1.5rem;
            font-size: 0.875rem;
        }}
        .legend-item {{
            display: flex;
            align-items: center;
            gap: 0.5rem;
        }}
        .legend-color {{
            width: 12px;
            height: 12px;
            border-radius: 3px;
        }}
        svg {{
            width: 100%;
            height: 280px;
            overflow: visible;
        }}
        .bar-forecast {{ fill: #38bdf8; opacity: 0.5; }}
        .bar-actual {{ fill: #f59e0b; }}
        .bar-usage-forecast {{ fill: #818cf8; opacity: 0.5; }}
        .bar-usage-actual {{ fill: #ec4899; }}
        .line-soc {{ fill: none; stroke: #10b981; stroke-width: 3; stroke-dasharray: 0; }}
        .line-vsoc {{ fill: none; stroke: #34d399; stroke-width: 2; stroke-dasharray: 4 4; }}
        text {{ fill: #94a3b8; font-size: 10px; }}
    </style>
</head>
<body>
    <div class="header">
        <h1>LuxPower & Solar Energy Optimization Dashboard</h1>
        <p style="color: #94a3b8;">Forecast vs. Actual Performance Comparison | Generated: {generated_at_label()}</p>
    </div>

    <div class="grid">
        <div class="card">
            <div class="card-title">Forecast Solar Today</div>
            <div class="card-value" style="color: #38bdf8;">{tot_f_solar:.2f} kWh</div>
        </div>
        <div class="card">
            <div class="card-title">Actual Solar Today</div>
            <div class="card-value" style="color: #f59e0b;">{tot_a_solar:.2f} kWh</div>
        </div>
        <div class="card">
            <div class="card-title">Forecast Usage (7D Rolling)</div>
            <div class="card-value" style="color: #818cf8;">{tot_f_usage:.2f} kWh</div>
        </div>
        <div class="card">
            <div class="card-title">Actual Usage Today</div>
            <div class="card-value" style="color: #ec4899;">{tot_a_usage:.2f} kWh</div>
        </div>
        <div class="card">
            <div class="card-title">Battery SoC Current</div>
            <div class="card-value" style="color: #10b981;">{latest_soc_text}</div>
        </div>
    </div>

    <div class="chart-container">
        <div class="chart-title">
            <span>☀️ Solar Generation vs. Battery SoC Overlay</span>
            <div class="legend">
                <div class="legend-item"><div class="legend-color" style="background: #38bdf8; opacity: 0.6;"></div> Forecast Solar</div>
                <div class="legend-item"><div class="legend-color" style="background: #f59e0b;"></div> Actual Solar</div>
                <div class="legend-item"><div class="legend-color" style="background: #10b981;"></div> Battery SoC %</div>
            </div>
        </div>
        <svg viewBox="0 0 800 220">
"""
    # SVG Bars for Solar + Overlaid SoC Line
    max_solar = max(max(sf.values() or [1]), max(sa.values() or [1]), 1.0)
    soc_points = []
    for h in range(6, 21):
        x = (h - 6) * 50 + 40
        f_h = (sf.get(h, 0.0) / max_solar) * 160
        a_h = (sa.get(h, 0.0) / max_solar) * 160
        html_content += f'            <rect x="{x}" y="{180 - f_h}" width="18" height="{f_h}" class="bar-forecast"><title>Hour {h:02d}:00 Forecast: {sf.get(h, 0.0):.2f} kWh</title></rect>\n'
        html_content += f'            <rect x="{x+20}" y="{180 - a_h}" width="18" height="{a_h}" class="bar-actual"><title>Hour {h:02d}:00 Actual: {sa.get(h, 0.0):.2f} kWh</title></rect>\n'
        html_content += f'            <text x="{x+10}" y="200" text-anchor="middle">{h:02d}:00</text>\n'

        s_val = soc.get(h)
        if s_val is not None:
            s_y = 180 - (s_val / 100.0) * 160
            soc_points.append(f"{x+19},{s_y:.1f}")

    if soc_points:
        polyline_pts = " ".join(soc_points)
        html_content += f'            <polyline points="{polyline_pts}" class="line-soc" />\n'
        for pt in soc_points:
            px, py = pt.split(",")
            html_content += f'            <circle cx="{px}" cy="{py}" r="4" fill="#10b981" />\n'

    html_content += """        </svg>
    </div>

    <div class="chart-container">
        <div class="chart-title">
            <span>🏠 Household Consumption vs. Battery SoC Overlay</span>
            <div class="legend">
                <div class="legend-item"><div class="legend-color" style="background: #818cf8; opacity: 0.6;"></div> Forecast Usage</div>
                <div class="legend-item"><div class="legend-color" style="background: #ec4899;"></div> Actual Usage</div>
                <div class="legend-item"><div class="legend-color" style="background: #10b981;"></div> Battery SoC %</div>
            </div>
        </div>
        <svg viewBox="0 0 1000 220">
"""
    # SVG Bars for Usage + Overlaid SoC Line
    max_usage = max(max(lf.values() or [1]), max(la.values() or [1]), 1.0)
    usage_soc_points = []
    for h in range(0, 24):
        x = h * 40 + 20
        f_h = (lf.get(h, 0.0) / max_usage) * 160
        a_h = (la.get(h, 0.0) / max_usage) * 160
        html_content += f'            <rect x="{x}" y="{180 - f_h}" width="14" height="{f_h}" class="bar-usage-forecast"><title>Hour {h:02d}:00 Forecast: {lf.get(h, 0.0):.2f} kWh</title></rect>\n'
        html_content += f'            <rect x="{x+16}" y="{180 - a_h}" width="14" height="{a_h}" class="bar-usage-actual"><title>Hour {h:02d}:00 Actual: {la.get(h, 0.0):.2f} kWh</title></rect>\n'
        html_content += f'            <text x="{x+12}" y="200" text-anchor="middle">{h:02d}</text>\n'

        s_val = soc.get(h)
        if s_val is not None:
            s_y = 180 - (s_val / 100.0) * 160
            usage_soc_points.append(f"{x+15},{s_y:.1f}")

    if usage_soc_points:
        polyline_pts = " ".join(usage_soc_points)
        html_content += f'            <polyline points="{polyline_pts}" class="line-soc" />\n'
        for pt in usage_soc_points:
            px, py = pt.split(",")
            html_content += f'            <circle cx="{px}" cy="{py}" r="3.5" fill="#10b981" />\n'

    html_content += """        </svg>
    </div>
</body>
</html>
"""
    with open(HTML_OUTPUT_FILE, "w") as f:
        f.write(html_content)
    print(f"\n✅ Standalone Dark-Themed HTML Dashboard generated: {HTML_OUTPUT_FILE}")
    return html_content


def publish_dashboard(html_content):
    """PUT the rendered dashboard to Nextcloud Documents/hermes_dir/.

    Split out of generate_html_dashboard so the render can be tested without a
    network: the upload used to run unconditionally whenever the DAV env file
    existed, which made "write to a temp dir" impossible to test honestly.
    Returns True when the PUT succeeded.
    """
    dav_env = {}
    if os.path.exists(DAV_ENV_FILE):
        with open(DAV_ENV_FILE) as f:
            for line in f:
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    dav_env[k.strip()] = v.strip().strip("\"'\t ")

    user, pw, base = dav_env.get("NEXTCLOUD_USER"), dav_env.get("NEXTCLOUD_APP_PASSWORD"), dav_env.get("NEXTCLOUD_WEBDAV_URL")
    if not (user and pw and base):
        return False
    remote_url = base.rstrip("/") + "/Documents/hermes_dir/luxpower_dashboard.html"
    try:
        password_mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        password_mgr.add_password(None, remote_url, user, pw)
        handler = urllib.request.HTTPBasicAuthHandler(password_mgr)
        opener = urllib.request.build_opener(handler)
        req = urllib.request.Request(remote_url, data=html_content.encode("utf-8"), headers={"Content-Type": "text/html; charset=utf-8"}, method="PUT")
        with opener.open(req, timeout=15) as res:
            if res.status in (200, 201, 204):
                print(f"✅ Nextcloud WebDAV Sync Successful: Documents/hermes_dir/luxpower_dashboard.html")
                lpc.log_event("INFO", "dashboard_published", target="Documents/hermes_dir/luxpower_dashboard.html", bytes=len(html_content))
                return True
    except Exception as e:
        print(f"Warning: Nextcloud WebDAV auto-upload failed ({e})", file=sys.stderr)
        lpc.log_event("ERROR", "dashboard_publish_failed", error=str(e))
    return False

if __name__ == "__main__":
    print("Fetching live Home Assistant forecast & historical actuals...")
    lpc.log_event("INFO", "dashboard_run_start")
    data = fetch_data()
    print_cli_ascii_charts(data)
    publish_dashboard(generate_html_dashboard(data))
