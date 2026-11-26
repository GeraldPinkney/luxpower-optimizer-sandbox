#!/usr/bin/env python3
"""1280x800 kitchen-display solar page renderer and atomic SSH publisher."""

import contextlib
import datetime
import io
import json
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
STATE_FILENAME = "solar_publish_state.json"
STATE_PATH_ENV = "LUXPOWER_SOLAR_PUBLISH_STATE"
ALERT_AFTER_ENV = "LUXPOWER_SOLAR_PUBLISH_ALERT_AFTER"
DEFAULT_ALERT_AFTER = 3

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


def render_solar_page(data, live=None, now=None, output_file=None, template_file=None) -> str:
    """Render the 1280x800 kiosk HTML page, write output_file atomically, and return it."""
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

    tmpl_path = template_file or SOLAR_TEMPLATE_FILE
    with open(tmpl_path, encoding="utf-8") as handle:
        html = handle.read()
    for placeholder, value in replacements.items():
        html = html.replace(placeholder, value)

    target_path = output_file or os.environ.get("LUXPOWER_SOLAR_PAGE") or SOLAR_PAGE_FILE
    _atomic_write_text(target_path, html)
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


def load_kiosk_env(kiosk_env_file=None):
    """Load kiosk SSH settings: defaults -> KIOSK_ENV_FILE -> os.environ."""
    values = {
        "KIOSK_SSH_HOST": DEFAULT_KIOSK_SSH_HOST,
        "KIOSK_SSH_KEY": DEFAULT_KIOSK_SSH_KEY,
        "KIOSK_REMOTE_PATH": DEFAULT_KIOSK_REMOTE_PATH,
    }
    env_path = kiosk_env_file or os.environ.get("KIOSK_ENV_FILE") or KIOSK_ENV_FILE
    if env_path and os.path.exists(env_path):
        try:
            with open(env_path, encoding="utf-8") as handle:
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


def state_path():
    """Resolved alert-state file path (LUXPOWER_SOLAR_PUBLISH_STATE, else <data dir>/solar_publish_state.json)."""
    explicit = os.environ.get(STATE_PATH_ENV)
    if explicit:
        return explicit
    return os.path.join(lpc.data_dir(), STATE_FILENAME)


def _alert_after():
    """Consecutive-failure threshold before printing an outage alert (default 3)."""
    raw = os.environ.get(ALERT_AFTER_ENV)
    if not raw:
        return DEFAULT_ALERT_AFTER
    try:
        return max(1, int(raw))
    except ValueError as exc:
        print(
            f"Warning: invalid {ALERT_AFTER_ENV}={raw!r} ({exc}); using {DEFAULT_ALERT_AFTER}",
            file=sys.stderr,
        )
        lpc.log_event("WARNING", "solar_publish_invalid_threshold", value=raw, error=str(exc))
        return DEFAULT_ALERT_AFTER


def _parse_iso_utc(raw):
    """Parse an ISO8601 timestamp string into an aware UTC datetime."""
    text = str(raw).strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(text)
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _format_utc_iso(dt):
    """Format an aware UTC datetime as ISO8601 UTC with Z suffix."""
    return dt.astimezone(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _fresh_state():
    return {
        "consecutive_failures": 0,
        "alerted": False,
        "first_failure_at": None,
        "last_detail": None,
        "last_success_at": None,
    }


def _warn_unreadable_state(path, err):
    print(f"Warning: solar publish state unreadable ({err})", file=sys.stderr)
    lpc.log_event("WARNING", "solar_publish_state_unreadable", path=path, error=str(err))
    return _fresh_state()


def _load_state(path):
    """Load persisted publish state; start fresh on missing or unreadable/corrupt file."""
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except FileNotFoundError:
        return _fresh_state()
    except (OSError, ValueError, TypeError) as exc:
        return _warn_unreadable_state(path, exc)

    if not isinstance(raw, dict):
        return _warn_unreadable_state(path, f"expected JSON object, got {type(raw).__name__}")

    try:
        consecutive = int(raw.get("consecutive_failures") or 0)
    except (TypeError, ValueError) as exc:
        return _warn_unreadable_state(path, exc)

    return {
        "consecutive_failures": max(0, consecutive),
        "alerted": bool(raw.get("alerted", False)),
        "first_failure_at": raw.get("first_failure_at") if isinstance(raw.get("first_failure_at"), str) else None,
        "last_detail": raw.get("last_detail") if isinstance(raw.get("last_detail"), str) else None,
        "last_success_at": raw.get("last_success_at") if isinstance(raw.get("last_success_at"), str) else None,
    }


def _extract_publish_detail(stderr_text):
    """Extract the failure detail from publish_solar_page's stderr warning."""
    text = (stderr_text or "").strip()
    prefix = "Warning: solar page publish failed ("
    if text.startswith(prefix) and text.endswith(")"):
        text = text[len(prefix):-1]
    single_line = " ".join(text.splitlines()).strip()
    return single_line or "publish failed"


def _format_alert_line(streak, first_failure_at, host, remote_path, detail):
    target = f"{host}:{remote_path}"
    head = f"solar page publish FAILED {streak}x since {first_failure_at} ({target})"
    return f"{head}: {detail}" if detail else head


def _format_recovery_line(failed_runs, first_failure_at, now_dt, host):
    run_word = "failed run" if failed_runs == 1 else "failed runs"
    duration_part = ""
    if first_failure_at:
        try:
            elapsed_s = (now_dt - _parse_iso_utc(first_failure_at)).total_seconds()
            if elapsed_s >= 0:
                duration_part = f" over {elapsed_s / 3600.0:.1f}h"
        except (ValueError, TypeError):
            pass
    return f"solar page publish recovered after {failed_runs} {run_word}{duration_part} (host {host})"


def _advance_state(state, ok, now_dt, detail, host, remote_path, alert_after):
    """Advance the edge-triggered alert state -> (new_state, stdout_line_or_None, edge_event)."""
    now_iso = _format_utc_iso(now_dt)
    prev_streak = int(state.get("consecutive_failures") or 0)
    prev_alerted = bool(state.get("alerted", False))
    prev_first = state.get("first_failure_at")

    if ok:
        new_state = {
            "consecutive_failures": 0,
            "alerted": False,
            "first_failure_at": None,
            "last_detail": None,
            "last_success_at": now_iso,
        }
        if prev_alerted:
            return new_state, _format_recovery_line(prev_streak, prev_first, now_dt, host), "recovered"
        return new_state, None, None

    streak = prev_streak + 1
    first_at = prev_first if (prev_streak > 0 and prev_first) else now_iso
    should_alert = (not prev_alerted) and (streak >= alert_after)
    new_state = {
        "consecutive_failures": streak,
        "alerted": prev_alerted or should_alert,
        "first_failure_at": first_at,
        "last_detail": detail,
        "last_success_at": state.get("last_success_at"),
    }
    if should_alert:
        return new_state, _format_alert_line(streak, first_at, host, remote_path, detail), "alert"
    return new_state, None, None


def _parse_args(argv):
    """Parse [--no-state] [--now ISO8601]; return (no_state, parsed_now_or_None)."""
    args = [] if argv is None else list(argv)
    no_state = False
    parsed_now = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--no-state":
            no_state = True
            i += 1
        elif arg == "--now":
            if i + 1 >= len(args):
                raise ValueError("--now requires an ISO8601 timestamp")
            parsed_now = _parse_iso_utc(args[i + 1])
            i += 2
        elif arg.startswith("--now="):
            parsed_now = _parse_iso_utc(arg.split("=", 1)[1])
            i += 1
        else:
            raise ValueError(f"unknown argument: {arg}")
    return no_state, parsed_now


def main(argv=None) -> int:
    """Fetch data and live states, render the kiosk page, and attempt SSH publish."""
    try:
        no_state, parsed_now = _parse_args(argv)
    except ValueError as exc:
        print(f"Usage error: {exc}", file=sys.stderr)
        return 2

    now_dt = parsed_now if parsed_now is not None else datetime.datetime.now(datetime.timezone.utc)
    render_now = parsed_now.astimezone(lpc.LONDON_TZ) if parsed_now is not None else None

    lpc.log_event("INFO", "solar_page_run_start")
    try:
        data = fetch_data()
        env = gsc.load_ha_env()
        live = fetch_live_states(env)
        html = render_solar_page(data, live=live, now=render_now)
    except Exception as exc:
        print(f"Error: solar page check failed ({exc})", file=sys.stderr)
        lpc.log_event("ERROR", "solar_page_run_failed", error=str(exc))
        return 1

    with io.StringIO() as stderr_buf:
        with contextlib.redirect_stderr(stderr_buf):
            ok = bool(publish_solar_page(html))
        captured_err = stderr_buf.getvalue()
    if captured_err:
        sys.stderr.write(captured_err)
    detail = None if ok else _extract_publish_detail(captured_err)

    cfg = load_kiosk_env()
    host = cfg["KIOSK_SSH_HOST"]
    remote_path = cfg["KIOSK_REMOTE_PATH"]

    if no_state:
        state = _fresh_state()
        threshold = 1
        path = None
    else:
        path = state_path()
        state = _load_state(path)
        threshold = _alert_after()

    new_state, message, edge_event = _advance_state(
        state, ok, now_dt, detail, host, remote_path, threshold
    )

    if not no_state and path is not None:
        try:
            lpc.atomic_write_json(os.path.abspath(path), new_state)
        except OSError as exc:
            print(f"Error: solar publish state unwritable ({exc})", file=sys.stderr)
            lpc.log_event("ERROR", "solar_publish_state_unwritable", path=path, error=str(exc))
            return 1

    if message:
        print(message)
        if edge_event == "alert":
            lpc.log_event(
                "WARNING",
                "solar_publish_alert",
                consecutive_failures=new_state["consecutive_failures"],
                first_failure_at=new_state["first_failure_at"],
                host=host,
                path=remote_path,
                detail=detail,
            )
        elif edge_event == "recovered":
            lpc.log_event(
                "INFO",
                "solar_publish_recovered",
                failed_runs=state.get("consecutive_failures"),
                first_failure_at=state.get("first_failure_at"),
                host=host,
                path=remote_path,
            )

    return 0
