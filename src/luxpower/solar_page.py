#!/usr/bin/env python3
"""1280x800 kitchen-display solar page renderer and atomic SSH publisher."""

import math
import os
import posixpath
import shlex
import subprocess
import sys
import tempfile

from luxpower import charts as gsc
from luxpower import common as lpc
from luxpower.charts import fetch_data

SOLAR_PAGE_FILE = "/opt/data/scripts/logs/solar_kiosk.html"
KIOSK_ENV_FILE = "/opt/data/.kitchen_display.env"
SOLAR_TEMPLATE_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "templates", "solar_kiosk.html"
)
DEFAULT_KIOSK_SSH_HOST = "hermes@192.168.178.56"
DEFAULT_KIOSK_SSH_KEY = "/opt/data/home/.ssh/id_ed25519"
DEFAULT_KIOSK_REMOTE_PATH = ".local/share/kitchen-display/solar.html"

LIVE_ENTITIES = (
    ("solar_now_w", "sensor.luxpower_solar_power"),
    ("load_now_w", "sensor.luxpower_home_consumption"),
    ("grid_import_w", "sensor.luxpower_grid_import"),
    ("grid_export_w", "sensor.luxpower_grid_export"),
    ("soc_now", "sensor.luxpower_battery_soc"),
)

_DASH = "\u2014"


def _sum_24h(series):
    """Sum numeric hourly values across hours 0..23."""
    if not series:
        return 0.0
    total = 0.0
    for h in range(24):
        val = series.get(h)
        if val is not None:
            total += float(val)
    return total


def _format_watts(value):
    """Format a live power reading in W, or em dash when unavailable."""
    if value is None:
        return _DASH
    return f"{float(value):.0f} W"


def _format_grid(import_w, export_w):
    """Format grid power flow with direction, or em dash when unavailable."""
    if export_w is not None and export_w > 0:
        return f"{float(export_w):.0f} W out"
    if import_w is not None and import_w > 0:
        return f"{float(import_w):.0f} W in"
    if import_w is not None and export_w is not None:
        return "0 W"
    return _DASH


def _resolve_soc(live, data):
    """Prefer live SoC, fall back to the last measured hour, else em dash."""
    soc_val = live.get("soc_now")
    if soc_val is None:
        actual_soc = (data or {}).get("actual_soc") or {}
        for h in range(24):
            val = actual_soc.get(h)
            if val is not None:
                soc_val = val
    return f"{float(soc_val):.0f}%" if soc_val is not None else _DASH


def _render_chart_svg(data):
    """Render the 06:00-20:00 forecast/actual bar chart and SoC polyline."""
    sf = (data or {}).get("solar_forecast") or {}
    sa = (data or {}).get("actual_solar") or {}
    soc = (data or {}).get("actual_soc") or {}
    current_hour = (data or {}).get("current_hour")

    hours = range(6, 21)
    max_kwh = max(
        [max(0.0, float(sf.get(h) or 0.0)) for h in hours]
        + [max(0.0, float(sa.get(h) or 0.0)) for h in hours]
        + [1.0]
    )

    plot_left = 62
    plot_right = 1105
    plot_top = 18
    plot_bottom = 278
    plot_height = plot_bottom - plot_top
    slot_w = (plot_right - plot_left) // 15  # 70px per hour

    parts = []
    # Horizontal gridlines and left (kWh) / right (SoC) axis ticks.
    for frac, kwh_label, soc_label in (
        (1.0, f"{max_kwh:.1f}", "100"),
        (0.5, f"{max_kwh / 2.0:.1f}", "50"),
        (0.0, "0", "0"),
    ):
        y = plot_bottom - frac * plot_height
        parts.append(
            f'            <line x1="{plot_left}" y1="{y:.1f}" '
            f'x2="{plot_right}" y2="{y:.1f}" class="grid-line" />\n'
        )
        parts.append(
            f'            <text x="{plot_left - 8}" y="{y + 5:.1f}" '
            f'text-anchor="end" class="axis-label">{kwh_label}</text>\n'
        )
        parts.append(
            f'            <text x="{plot_right + 10}" y="{y + 5:.1f}" '
            f'text-anchor="start" class="axis-label">{soc_label}</text>\n'
        )

    soc_points = []
    for h in hours:
        slot_x = plot_left + (h - 6) * slot_w
        f_kwh = max(0.0, float(sf.get(h) or 0.0))
        a_kwh = max(0.0, float(sa.get(h) or 0.0))
        f_h = (f_kwh / max_kwh) * plot_height
        a_h = (a_kwh / max_kwh) * plot_height

        group_cls = "hour now" if h == current_hour else "hour"
        parts.append(f'            <g data-hour="{h}" class="{group_cls}">\n')
        parts.append(
            f'                <rect x="{slot_x + 3}" y="{plot_top}" '
            f'width="{slot_w - 6}" height="{plot_height}" rx="6" class="hour-bg" />\n'
        )
        parts.append(
            f'                <rect x="{slot_x + 11}" y="{plot_bottom - f_h:.1f}" '
            f'width="22" height="{f_h:.1f}" rx="3" class="bar-f" />\n'
        )
        parts.append(
            f'                <rect x="{slot_x + 37}" y="{plot_bottom - a_h:.1f}" '
            f'width="22" height="{a_h:.1f}" rx="3" class="bar-a" />\n'
        )
        parts.append(
            f'                <text x="{slot_x + slot_w / 2:.1f}" y="306" '
            f'text-anchor="middle" class="hour-label">{h:02d}</text>\n'
        )
        parts.append("            </g>\n")

        s_val = soc.get(h)
        if s_val is not None:
            clamped_soc = max(0.0, min(100.0, float(s_val)))
            s_y = plot_bottom - (clamped_soc / 100.0) * plot_height
            soc_points.append((slot_x + slot_w / 2.0, s_y))

    if len(soc_points) >= 2:
        pts_str = " ".join(f"{x:.1f},{y:.1f}" for x, y in soc_points)
        parts.append(f'            <polyline points="{pts_str}" class="soc-line" />\n')
        for px, py in soc_points:
            parts.append(
                f'            <circle cx="{px:.1f}" cy="{py:.1f}" r="4.5" class="soc-dot" />\n'
            )

    return "".join(parts)


def _atomic_write_text(path, content):
    """Atomically write UTF-8 text via a same-directory temp file and os.replace."""
    target = os.path.abspath(path)
    directory = os.path.dirname(target) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=os.path.basename(target) + ".",
        suffix=".tmp",
        dir=directory,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def render_solar_page(data, live=None, now=None) -> str:
    """Render the 1280x800 kiosk HTML page, write SOLAR_PAGE_FILE atomically, and return it."""
    live = live or {}
    tot_f_solar = _sum_24h((data or {}).get("solar_forecast"))
    tot_a_solar = _sum_24h((data or {}).get("actual_solar"))
    if tot_f_solar > 0:
        solar_pct_text = f"{(tot_a_solar / tot_f_solar) * 100.0:.0f}%"
    else:
        solar_pct_text = _DASH

    replacements = {
        "{{generated_at}}": gsc.generated_at_label(now),
        "{{solar_now_text}}": _format_watts(live.get("solar_now_w")),
        "{{tot_f_solar}}": f"{tot_f_solar:.1f}",
        "{{tot_a_solar}}": f"{tot_a_solar:.1f}",
        "{{solar_pct_text}}": solar_pct_text,
        "{{soc_text}}": _resolve_soc(live, data),
        "{{load_now_text}}": _format_watts(live.get("load_now_w")),
        "{{grid_text}}": _format_grid(live.get("grid_import_w"), live.get("grid_export_w")),
        "{{chart_svg_content}}": _render_chart_svg(data),
    }

    with open(SOLAR_TEMPLATE_FILE, encoding="utf-8") as handle:
        html = handle.read()
    for placeholder, value in replacements.items():
        html = html.replace(placeholder, value)

    _atomic_write_text(SOLAR_PAGE_FILE, html)
    return html


def fetch_live_states(env):
    """Fetch instantaneous HA sensor states; never raise on per-entity or network failure."""
    out = {}
    for key, entity in LIVE_ENTITIES:
        val = None
        try:
            payload = lpc.ha_get(env, f"/api/states/{entity}")
            raw = payload.get("state") if isinstance(payload, dict) else None
            if raw not in (None, "", "unknown", "unavailable"):
                try:
                    parsed = float(raw)
                    if math.isfinite(parsed):
                        val = parsed
                except (ValueError, TypeError):
                    val = None
        except Exception as exc:
            lpc.log_event(
                "WARNING",
                "solar_page_live_state_unavailable",
                entity=entity,
                error=str(exc),
            )
        out[key] = val
    return out


def load_kiosk_env():
    """Load kiosk SSH settings: defaults -> KIOSK_ENV_FILE -> os.environ."""
    values = {
        "KIOSK_SSH_HOST": DEFAULT_KIOSK_SSH_HOST,
        "KIOSK_SSH_KEY": DEFAULT_KIOSK_SSH_KEY,
        "KIOSK_REMOTE_PATH": DEFAULT_KIOSK_REMOTE_PATH,
    }
    if KIOSK_ENV_FILE and os.path.exists(KIOSK_ENV_FILE):
        try:
            with open(KIOSK_ENV_FILE, encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip("\"'")
                        if k in values and v:
                            values[k] = v
        except OSError:
            pass
    for key in ("KIOSK_SSH_HOST", "KIOSK_SSH_KEY", "KIOSK_REMOTE_PATH"):
        env_val = os.environ.get(key)
        if env_val:
            values[key] = env_val
    return values


def publish_solar_page(html, env=None) -> bool:
    """Atomically stream rendered HTML to the kitchen display over a single ssh call."""
    if not isinstance(html, str) or not html.startswith("<!DOCTYPE html"):
        return False

    cfg = load_kiosk_env() if env is None else {
        "KIOSK_SSH_HOST": env.get("KIOSK_SSH_HOST") or DEFAULT_KIOSK_SSH_HOST,
        "KIOSK_SSH_KEY": env.get("KIOSK_SSH_KEY") or DEFAULT_KIOSK_SSH_KEY,
        "KIOSK_REMOTE_PATH": env.get("KIOSK_REMOTE_PATH") or DEFAULT_KIOSK_REMOTE_PATH,
    }
    key = cfg["KIOSK_SSH_KEY"]
    if not key or not os.path.isfile(key):
        return False

    host = cfg["KIOSK_SSH_HOST"]
    remote_path = cfg["KIOSK_REMOTE_PATH"]
    remote_dir = posixpath.dirname(remote_path) or "."
    tmp_path = f"{remote_path}.tmp"
    remote_cmd = (
        f"mkdir -p {shlex.quote(remote_dir)} "
        f"&& cat > {shlex.quote(tmp_path)} "
        f"&& mv {shlex.quote(tmp_path)} {shlex.quote(remote_path)}"
    )
    argv = [
        "ssh",
        "-i", key,
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=10",
        host,
        remote_cmd,
    ]
    payload = html.encode("utf-8")
    try:
        res = subprocess.run(argv, input=payload, capture_output=True, timeout=30)
    except (subprocess.TimeoutExpired, OSError) as exc:
        print(f"Warning: solar page publish failed ({exc})", file=sys.stderr)
        lpc.log_event(
            "ERROR",
            "solar_page_publish_failed",
            host=host,
            path=remote_path,
            error=str(exc),
        )
        return False

    if res.returncode != 0:
        err = (
            res.stderr.decode("utf-8", errors="replace")
            if isinstance(res.stderr, bytes)
            else (res.stderr or "")
        )
        detail = err.strip() or f"exit {res.returncode}"
        print(f"Warning: solar page publish failed ({detail})", file=sys.stderr)
        lpc.log_event(
            "ERROR",
            "solar_page_publish_failed",
            host=host,
            path=remote_path,
            returncode=res.returncode,
            error=detail,
        )
        return False

    lpc.log_event(
        "INFO",
        "solar_page_published",
        host=host,
        path=remote_path,
        bytes=len(payload),
    )
    return True


def main() -> int:
    """Fetch data and live states, render the kiosk page, and attempt SSH publish."""
    lpc.log_event("INFO", "solar_page_run_start")
    data = fetch_data()
    env = gsc.load_ha_env()
    live = fetch_live_states(env)
    html = render_solar_page(data, live=live)
    publish_solar_page(html)
    return 0
