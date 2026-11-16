#!/usr/bin/env python3
"""The kitchen-display solar page: a fixed 1280x800 kiosk view + atomic publish.

The page is served by the Pi's own static server on :8788 (see the kitchen-display
repo, `kiosk/kitchen-display-http.service`), which serves
`~/.local/share/kitchen-display/solar.html`. That splits the job in two seams, and
both are tested here without a network:

  * render -> one self-contained HTML document, sized for the 10.1" panel at
    scale 1.5 (1280x800 logical), static: no JavaScript to block on and a meta
    refresh so a page left on the wall picks up the next publish;
  * publish -> exactly one ssh command that writes a temp file and renames it,
    so the panel never renders a half-written page.

The HA reads are the same series `charts.fetch_data()` already assembles, plus a
handful of live states; a single unavailable entity must not blank the page.
"""
import json
import re
import subprocess

import pytest

from luxpower import charts as gsc
from luxpower import common as lpc
from luxpower import solar_page as sp

SOLAR = "sensor.luxpower_solar_power"


def _data(**overrides):
    """A complete `fetch_data` payload: every series present, 24 hours each."""
    data = {
        "solar_forecast": {h: 0.5 for h in range(24)},
        "actual_solar": {h: 0.25 for h in range(24)},
        "load_forecast": {h: 0.4 for h in range(24)},
        "actual_usage": {h: 0.2 for h in range(24)},
        "actual_soc": {h: 50.0 + h for h in range(24)},
        "virtual_soc": {},
        "current_hour": 10,
    }
    data.update(overrides)
    return data


def _live(**overrides):
    live = {"solar_now_w": 3456.0, "load_now_w": 812.0,
            "grid_import_w": 0.0, "grid_export_w": 120.0, "soc_now": 61.0}
    live.update(overrides)
    return live


def _render(tmp_path, monkeypatch, **kwargs):
    out = tmp_path / "solar_kiosk.html"
    monkeypatch.setattr(sp, "SOLAR_PAGE_FILE", str(out))
    html = sp.render_solar_page(**kwargs)
    return html, out


# --- the viewport (the panel is 1280x800 logical, nothing may scroll) --------

def test_the_page_is_a_fixed_1280x800_viewport(tmp_path, monkeypatch):
    html, out = _render(tmp_path, monkeypatch, data=_data(), live=_live())

    assert re.search(r"width:\s*1280px", html), "the page is sized for the panel, not the window"
    assert re.search(r"height:\s*800px", html)
    assert re.search(r"overflow:\s*hidden", html), "nothing may scroll on a wall display"
    assert out.read_text(encoding="utf-8") == html, "render writes the file it returns"


def test_the_page_is_static_and_refreshes_itself(tmp_path, monkeypatch):
    html, _ = _render(tmp_path, monkeypatch, data=_data(), live=_live())

    assert "<script" not in html.lower(), "no JS: nothing on the page can fail to load"
    assert re.search(r'http-equiv="refresh"', html), "a page left on the wall must repaint"
    assert re.search(r'content="300"', html), "every 5 minutes, ahead of the 15-minute publish"


def test_the_render_leaves_no_temp_file_behind(tmp_path, monkeypatch):
    _render(tmp_path, monkeypatch, data=_data(), live=_live())

    assert [p.name for p in tmp_path.iterdir() if ".tmp" in p.name] == []


# --- the tiles --------------------------------------------------------------

def test_today_totals_are_reported_to_one_decimal(tmp_path, monkeypatch):
    html, _ = _render(tmp_path, monkeypatch, data=_data(), live=_live())

    assert "12.0" in html, "forecast solar today (24 x 0.5 kWh)"
    assert "6.0" in html, "actual solar today (24 x 0.25 kWh)"
    assert "50%" in html, "actual achieved half the forecast"


def test_a_zero_forecast_does_not_produce_a_percentage(tmp_path, monkeypatch):
    html, _ = _render(tmp_path, monkeypatch,
                      data=_data(solar_forecast={h: 0.0 for h in range(24)}),
                      live=_live())

    assert "inf" not in html.lower()
    assert "nan" not in html.lower()
    assert "100%" not in html, "6 kWh against a 0 kWh forecast is not 100% of it"
    assert "—" in html, "no forecast to measure against is a dash, not 100%"


def test_now_tiles_come_from_the_live_states(tmp_path, monkeypatch):
    html, _ = _render(tmp_path, monkeypatch, data=_data(), live=_live())

    assert "3456 W" in html, "solar now is a live power reading, not an hourly mean"
    assert "812 W" in html
    assert "120 W out" in html, "exporting is labelled as such"


def test_grid_import_is_labelled_in(tmp_path, monkeypatch):
    html, _ = _render(tmp_path, monkeypatch, data=_data(),
                      live=_live(grid_import_w=1234.0, grid_export_w=0.0))

    assert "1234 W in" in html
    assert "W out" not in html


def test_a_missing_live_reading_is_a_dash_not_a_zero(tmp_path, monkeypatch):
    html, _ = _render(tmp_path, monkeypatch, data=_data(),
                      live=_live(solar_now_w=None, load_now_w=None,
                                 grid_import_w=None, grid_export_w=None))

    assert "—" in html, "an unreachable sensor must not read as 0 W"
    assert ">0 W<" not in html
    assert "0 W out" not in html and "0 W in" not in html


def test_soc_prefers_the_live_reading(tmp_path, monkeypatch):
    html, _ = _render(tmp_path, monkeypatch, data=_data(), live=_live(soc_now=61.0))

    assert "61%" in html
    assert "73%" not in html, "the last measured hour is the fallback, not the headline"


def test_soc_falls_back_to_the_last_measured_hour(tmp_path, monkeypatch):
    # _data() runs 50.0 .. 73.0, so the last measured hour is 73.0
    html, _ = _render(tmp_path, monkeypatch, data=_data(), live=_live(soc_now=None))

    assert "73%" in html


def test_soc_with_no_data_at_all_is_a_dash(tmp_path, monkeypatch):
    # forecast total 24.0 against 6.0 actual -> 25% of forecast, so a stray "50%"
    # below can only be a fabricated battery midpoint
    html, _ = _render(tmp_path, monkeypatch,
                      data=_data(solar_forecast={h: 1.0 for h in range(24)},
                                 actual_soc={h: None for h in range(24)}),
                      live=_live(soc_now=None))

    assert "—" in html
    assert "25%" in html, "the page still reports the forecast shortfall"
    assert "50%" not in html, "the old fabricated midpoint is gone"


# --- the chart --------------------------------------------------------------

def test_the_chart_covers_the_generating_day(tmp_path, monkeypatch):
    html, _ = _render(tmp_path, monkeypatch, data=_data(), live=_live())

    assert html.count('class="bar-f"') == 15, "forecast solar bars 06:00-20:00"
    assert html.count('class="bar-a"') == 15, "actual solar bars 06:00-20:00"
    assert 'class="soc-line"' in html, "the SoC line is drawn when there is SoC data"


def test_the_chart_marks_the_current_hour_once(tmp_path, monkeypatch):
    html, _ = _render(tmp_path, monkeypatch, data=_data(current_hour=14), live=_live())

    assert html.count('class="hour now"') == 1
    assert 'data-hour="14" class="hour now"' in html


def test_the_chart_draws_no_soc_line_without_soc_data(tmp_path, monkeypatch):
    html, _ = _render(tmp_path, monkeypatch,
                      data=_data(actual_soc={h: None for h in range(24)}),
                      live=_live(soc_now=None))

    assert 'class="soc-line"' not in html


# --- the stamp --------------------------------------------------------------

def test_the_stamp_comes_from_the_shared_label(tmp_path, monkeypatch):
    monkeypatch.setattr(gsc, "generated_at_label", lambda *a, **k: "STAMP-UNDER-TEST")
    html, _ = _render(tmp_path, monkeypatch, data=_data(), live=_live())

    assert "STAMP-UNDER-TEST" in html, "one stamp implementation, not a second copy"


# --- live states ------------------------------------------------------------

def test_live_states_tolerate_one_failing_entity(monkeypatch):
    import urllib.error

    def fake_ha_get(env, path, timeout=25):
        if "battery_soc" in path:
            raise urllib.error.URLError("connection refused")
        if path.endswith(SOLAR):
            return {"state": "3456"}
        return {"state": "unavailable"}

    monkeypatch.setattr(lpc, "ha_get", fake_ha_get)

    live = sp.fetch_live_states({"HA_URL": "http://ha.test", "HA_TOKEN": "t"})

    assert live["solar_now_w"] == 3456.0
    assert live["soc_now"] is None, "an unavailable state is None, never 0"
    assert live["load_now_w"] is None


def test_live_states_never_raise_when_every_entity_fails(monkeypatch):
    import urllib.error

    def boom(env, path, timeout=25):
        raise urllib.error.URLError("host down")

    monkeypatch.setattr(lpc, "ha_get", boom)

    live = sp.fetch_live_states({"HA_URL": "http://ha.test", "HA_TOKEN": "t"})

    assert live["solar_now_w"] is None and live["soc_now"] is None


# --- the publish ------------------------------------------------------------

PAGE = "<!DOCTYPE html>\n<html><body>kiosk</body></html>\n"


def _kiosk_env(tmp_path, **overrides):
    key = tmp_path / "id_ed25519"
    key.write_text("PRIVATE KEY\n")
    values = {"KIOSK_SSH_HOST": "hermes@192.168.178.56",
              "KIOSK_SSH_KEY": str(key),
              "KIOSK_REMOTE_PATH": ".local/share/kitchen-display/solar.html"}
    values.update(overrides)
    path = tmp_path / "kiosk.env"
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    return path, key


def _capture_ssh(monkeypatch, returncode=0, stderr=""):
    """Record the ssh invocation; return the list the caller asserts on."""
    import types

    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return types.SimpleNamespace(returncode=returncode, stdout="", stderr=stderr)

    monkeypatch.setattr(sp.subprocess, "run", fake_run)
    return calls


def test_publish_is_a_no_op_without_a_usable_key(tmp_path, monkeypatch):
    path, _ = _kiosk_env(tmp_path, KIOSK_SSH_KEY=str(tmp_path / "absent_key"))
    monkeypatch.setattr(sp, "KIOSK_ENV_FILE", str(path))
    for name in ("KIOSK_SSH_HOST", "KIOSK_SSH_KEY", "KIOSK_REMOTE_PATH"):
        monkeypatch.delenv(name, raising=False)
    calls = _capture_ssh(monkeypatch)

    assert sp.publish_solar_page(PAGE) is False
    assert calls == [], "no key means no ssh attempt at all"


def test_publish_streams_the_page_and_renames_it_atomically(tmp_path, monkeypatch):
    path, key = _kiosk_env(tmp_path)
    monkeypatch.setattr(sp, "KIOSK_ENV_FILE", str(path))
    for name in ("KIOSK_SSH_HOST", "KIOSK_SSH_KEY", "KIOSK_REMOTE_PATH"):
        monkeypatch.delenv(name, raising=False)
    calls = _capture_ssh(monkeypatch)

    assert sp.publish_solar_page(PAGE) is True

    assert len(calls) == 1, "one ssh call: nothing half-written, no second round trip"
    argv, kwargs = calls[0]
    assert argv[0] == "ssh"
    assert "-i" in argv and str(key) in argv
    assert "BatchMode=yes" in argv, "a cron run must never wait on a prompt"
    assert "StrictHostKeyChecking=accept-new" in argv
    assert argv[-2] == "hermes@192.168.178.56"
    remote = argv[-1]
    assert "mkdir -p" in remote
    assert "cat > " in remote and "solar.html.tmp" in remote
    assert "mv " in remote, "a rename, so the panel never reads a partial page"
    assert kwargs["input"] == PAGE.encode("utf-8")
    assert kwargs["timeout"] == 30


def test_publish_reports_a_failed_ssh_without_raising(tmp_path, monkeypatch, capsys):
    path, _ = _kiosk_env(tmp_path)
    monkeypatch.setattr(sp, "KIOSK_ENV_FILE", str(path))
    for name in ("KIOSK_SSH_HOST", "KIOSK_SSH_KEY", "KIOSK_REMOTE_PATH"):
        monkeypatch.delenv(name, raising=False)
    _capture_ssh(monkeypatch, returncode=255, stderr="Permission denied (publickey).")

    assert sp.publish_solar_page(PAGE) is False
    assert "solar page publish failed" in capsys.readouterr().err.lower()


def test_a_failed_publish_is_recorded_in_the_run_log(tmp_path, monkeypatch):
    path, _ = _kiosk_env(tmp_path)
    monkeypatch.setattr(sp, "KIOSK_ENV_FILE", str(path))
    for name in ("KIOSK_SSH_HOST", "KIOSK_SSH_KEY", "KIOSK_REMOTE_PATH"):
        monkeypatch.delenv(name, raising=False)
    _capture_ssh(monkeypatch, returncode=255, stderr="no route to host")

    sp.publish_solar_page(PAGE)

    with open(lpc.log_path(), encoding="utf-8") as handle:
        records = [json.loads(line) for line in handle.read().splitlines() if line.strip()]
    events = [r["event"] for r in records]
    assert "solar_page_publish_failed" in events


def test_publish_refuses_an_empty_or_non_html_payload(tmp_path, monkeypatch):
    path, _ = _kiosk_env(tmp_path)
    monkeypatch.setattr(sp, "KIOSK_ENV_FILE", str(path))
    calls = _capture_ssh(monkeypatch)

    assert sp.publish_solar_page("") is False
    assert sp.publish_solar_page("not a page") is False
    assert calls == []


def test_a_timeout_is_a_failed_publish_not_a_crash(tmp_path, monkeypatch, capsys):
    path, _ = _kiosk_env(tmp_path)
    monkeypatch.setattr(sp, "KIOSK_ENV_FILE", str(path))
    for name in ("KIOSK_SSH_HOST", "KIOSK_SSH_KEY", "KIOSK_REMOTE_PATH"):
        monkeypatch.delenv(name, raising=False)

    def timing_out(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 30)

    monkeypatch.setattr(sp.subprocess, "run", timing_out)

    assert sp.publish_solar_page(PAGE) is False
    assert "solar page publish failed" in capsys.readouterr().err.lower()


# --- main -------------------------------------------------------------------

def test_main_renders_and_publishes(tmp_path, monkeypatch):
    out = tmp_path / "solar_kiosk.html"
    monkeypatch.setattr(sp, "SOLAR_PAGE_FILE", str(out))
    monkeypatch.setattr(sp, "fetch_data", lambda: _data())
    monkeypatch.setattr(sp, "fetch_live_states", lambda env: _live())
    published = {}
    monkeypatch.setattr(sp, "publish_solar_page",
                        lambda html: published.setdefault("html", html) and True)

    assert sp.main() == 0

    assert "3456 W" in published["html"], "the page that was published is the rendered one"
    assert published["html"] == out.read_text(encoding="utf-8")


def test_main_survives_a_failed_publish(tmp_path, monkeypatch):
    out = tmp_path / "solar_kiosk.html"
    monkeypatch.setattr(sp, "SOLAR_PAGE_FILE", str(out))
    monkeypatch.setattr(sp, "fetch_data", lambda: _data())
    monkeypatch.setattr(sp, "fetch_live_states", lambda env: _live())
    monkeypatch.setattr(sp, "publish_solar_page", lambda html: False)

    assert sp.main() == 0, "the local render still happened; a cron run must not fail on it"
    assert out.exists()
