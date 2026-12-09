#!/usr/bin/env python3
"""The kitchen-display solar page: a fluid kiosk view + atomic publish.

The page is served by the Pi's own static server on :8788 (see the kitchen-display
repo, `kiosk/kitchen-display-http.service`), which serves
`~/.local/share/kitchen-display/solar.html`. That splits the job in two seams, and
both are tested here without a network:

  * render -> one self-contained HTML document that fills the 10.1" panel at
    scale 1.5 (1280x800 logical) and also fits the smaller HA dashboard iframe,
    static: no JavaScript to block on and a meta
    refresh so a page left on the wall picks up the next publish;
  * publish -> exactly one ssh command that writes a temp file and renames it,
    so the panel never renders a half-written page.

The HA reads are the same series `charts.fetch_data()` already assembles, plus a
handful of live states; a single unavailable entity must not blank the page.
"""
import json
import os
import pathlib
import re
import subprocess
import sys

import pytest

from luxpower import charts as gsc
from luxpower import common as lpc
from luxpower import solar_page as sp

SOLAR = "sensor.luxpower_solar_power"
REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _isolate_solar_page(tmp_path, monkeypatch):
    """Keep every solar_page test isolated from live state, kiosk env, and HA env."""
    monkeypatch.setenv("LUXPOWER_SOLAR_PUBLISH_STATE", str(tmp_path / "solar_publish_state.json"))
    monkeypatch.setattr(sp, "KIOSK_ENV_FILE", str(tmp_path / "absent_kiosk.env"))
    monkeypatch.setattr(gsc, "HA_ENV_FILE", str(tmp_path / "absent_ha.env"))
    monkeypatch.setattr(sp, "SOLAR_PAGE_FILE", str(tmp_path / "solar_kiosk.html"))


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


# --- the viewport (fills the panel, and any smaller HA iframe card) ----------

def test_the_page_fills_the_frame_it_is_given(tmp_path, monkeypatch):
    """One document must serve the 1280x800 panel and a smaller HA iframe card."""
    html, out = _render(tmp_path, monkeypatch, data=_data(), live=_live())

    assert re.search(r"width:\s*100%", html), "the page follows its frame, not a fixed canvas"
    assert re.search(r"height:\s*100dvh", html), "full viewport height, ignoring mobile chrome"
    assert not re.search(r"width:\s*1280px", html), "a fixed width crops the dashboard iframe"
    assert not re.search(r"height:\s*800px", html, re.I), "a fixed height crops the chart"
    assert re.search(r"overflow:\s*hidden", html), "nothing may scroll on a wall display"
    assert out.read_text(encoding="utf-8") == html, "render writes the file it returns"


def test_narrow_and_short_frames_reflow_instead_of_cropping(tmp_path, monkeypatch):
    html, _ = _render(tmp_path, monkeypatch, data=_data(), live=_live())

    assert re.search(r"@media \(max-width: 900px\)", html), "hero tiles go 2-up in a narrow card"
    assert re.search(r"@media \(max-width: 520px\)", html), "and 1-up when very narrow"
    assert re.search(r"@media \(max-height: 560px\)", html), "a short card scrolls its body"
    assert re.search(r"grid-template-columns:\s*repeat\(4, minmax\(0, 1fr\)\)", html)


def test_scaled_sizes_are_capped_at_the_panel_design(tmp_path, monkeypatch):
    """At 1280 wide every clamp() tops out at the px size the panel was designed with."""
    html, _ = _render(tmp_path, monkeypatch, data=_data(), live=_live())

    assert re.search(r"\.tile-value \{[^}]*clamp\([^)]*,\s*56px\)", html, re.S)
    assert re.search(r"\.tile-secondary \.tile-value \{[^}]*clamp\([^)]*,\s*36px\)", html, re.S)
    assert re.search(r"\.tile-label \{[^}]*clamp\([^)]*,\s*15px\)", html, re.S)


def test_the_chart_svg_carries_a_viewbox_so_it_scales(tmp_path, monkeypatch):
    html, _ = _render(tmp_path, monkeypatch, data=_data(), live=_live())

    assert re.search(r'<svg[^>]*viewBox="0 0 1160 320"', html), "without a viewBox the chart cannot scale"
    assert re.search(r"svg \{[^}]*width:\s*100%", html, re.S)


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
    assert "100% of forecast" not in html, "6 kWh against a 0 kWh forecast is not 100% of it"
    assert "— of forecast" in html, "no forecast to measure against is a dash, not 100%"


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


# --- edge-triggered alerting & state machine (P-69) -------------------------

def _setup_main_ssh(tmp_path, monkeypatch, *, returncode=0, stderr=""):
    """Configure main() offline with real publish_solar_page() and a stubbed ssh call."""
    out = tmp_path / "solar_kiosk.html"
    env_path, _ = _kiosk_env(tmp_path)
    state_file = tmp_path / "publish_state.json"
    monkeypatch.setenv("LUXPOWER_SOLAR_PUBLISH_STATE", str(state_file))
    monkeypatch.setattr(sp, "SOLAR_PAGE_FILE", str(out))
    monkeypatch.setattr(sp, "KIOSK_ENV_FILE", str(env_path))
    for name in ("KIOSK_SSH_HOST", "KIOSK_SSH_KEY", "KIOSK_REMOTE_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sp, "fetch_data", lambda: _data())
    monkeypatch.setattr(sp, "fetch_live_states", lambda env: _live())
    _capture_ssh(monkeypatch, returncode=returncode, stderr=stderr)
    return state_file


def _read_json(path):
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


def _read_log_events():
    path = pathlib.Path(lpc.log_path())
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_healthy_run_with_no_prior_alert_is_byte_silent_on_both_streams(tmp_path, monkeypatch, capsys):
    state_file = _setup_main_ssh(tmp_path, monkeypatch, returncode=0)

    rc = sp.main(["--now", "2026-11-16T20:05:00Z"])
    captured = capsys.readouterr()

    assert rc == 0
    assert captured.out == ""
    assert captured.err == ""
    state = _read_json(state_file)
    assert state == {
        "consecutive_failures": 0,
        "alerted": False,
        "first_failure_at": None,
        "last_detail": None,
        "last_success_at": "2026-11-16T20:05:00Z",
    }


def test_outage_alerts_once_at_threshold_stays_quiet_and_announces_recovery_once(tmp_path, monkeypatch, capsys):
    ssh_err = "ssh: connect to host 192.168.178.56 port 22: Connection refused"
    state_file = _setup_main_ssh(tmp_path, monkeypatch, returncode=255, stderr=ssh_err)

    # 1 & 2: silent, exit 0, growing streak in state file
    assert sp.main(["--now", "2026-11-16T20:20:00Z"]) == 0
    assert capsys.readouterr().out == ""
    st1 = _read_json(state_file)
    assert st1["consecutive_failures"] == 1
    assert st1["alerted"] is False
    assert st1["first_failure_at"] == "2026-11-16T20:20:00Z"
    assert ssh_err in st1["last_detail"]

    assert sp.main(["--now", "2026-11-16T20:35:00Z"]) == 0
    assert capsys.readouterr().out == ""
    st2 = _read_json(state_file)
    assert st2["consecutive_failures"] == 2
    assert st2["alerted"] is False
    assert st2["first_failure_at"] == "2026-11-16T20:20:00Z"

    # 3: prints exactly one alert line with host, streak and first failure time, exits 0
    assert sp.main(["--now", "2026-11-16T20:50:00Z"]) == 0
    out3 = capsys.readouterr().out
    lines3 = out3.splitlines()
    assert len(lines3) == 1
    assert "hermes@192.168.178.56" in lines3[0]
    assert "3x" in lines3[0]
    assert "2026-11-16T20:20:00Z" in lines3[0]
    assert ssh_err in lines3[0]
    st3 = _read_json(state_file)
    assert st3["consecutive_failures"] == 3
    assert st3["alerted"] is True

    # 4..8: same outage prints nothing on stdout, persists growing streak
    for step in range(4, 9):
        total_min = 20 + (step - 1) * 15
        hour, minute = 20 + total_min // 60, total_min % 60
        ts = f"2026-11-16T{hour:02d}:{minute:02d}:00Z"
        assert sp.main(["--now", ts]) == 0
        assert capsys.readouterr().out == ""
        st = _read_json(state_file)
        assert st["consecutive_failures"] == step
        assert st["alerted"] is True
        assert st["first_failure_at"] == "2026-11-16T20:20:00Z"

    # Recovery after alerted outage: prints exactly one recovery line, clears state
    _capture_ssh(monkeypatch, returncode=0, stderr="")
    capsys.readouterr()
    assert sp.main(["--now", "2026-11-17T09:32:00Z"]) == 0
    rec = capsys.readouterr()
    rec_lines = rec.out.splitlines()
    assert len(rec_lines) == 1
    assert "recovered" in rec_lines[0].lower()
    assert "8 failed runs" in rec_lines[0]
    assert "13.2h" in rec_lines[0]
    assert "hermes@192.168.178.56" in rec_lines[0]
    assert rec.err == ""

    cleared = _read_json(state_file)
    assert cleared == {
        "consecutive_failures": 0,
        "alerted": False,
        "first_failure_at": None,
        "last_detail": None,
        "last_success_at": "2026-11-17T09:32:00Z",
    }

    # Immediate subsequent success is byte-silent on both streams (no second recovery line)
    assert sp.main(["--now", "2026-11-17T09:47:00Z"]) == 0
    after = capsys.readouterr()
    assert after.out == ""
    assert after.err == ""


def test_subthreshold_transient_recovery_stays_silent(tmp_path, monkeypatch, capsys):
    state_file = _setup_main_ssh(tmp_path, monkeypatch, returncode=255, stderr="timed out")

    assert sp.main(["--now", "2026-11-16T20:20:00Z"]) == 0
    assert sp.main(["--now", "2026-11-16T20:35:00Z"]) == 0
    capsys.readouterr()

    _capture_ssh(monkeypatch, returncode=0, stderr="")
    assert sp.main(["--now", "2026-11-16T20:50:00Z"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert _read_json(state_file)["consecutive_failures"] == 0


def test_failed_run_logs_solar_page_publish_failed_exactly_once(tmp_path, monkeypatch):
    _setup_main_ssh(tmp_path, monkeypatch, returncode=255, stderr="no route to host")

    assert sp.main(["--now", "2026-11-16T20:20:00Z"]) == 0

    failed_events = [r for r in _read_log_events() if r["event"] == "solar_page_publish_failed"]
    assert len(failed_events) == 1, failed_events


def test_corrupt_state_file_warns_and_starts_fresh_at_one(tmp_path, monkeypatch, capsys):
    state_file = _setup_main_ssh(tmp_path, monkeypatch, returncode=255, stderr="Connection refused")
    state_file.write_text("{corrupt json", encoding="utf-8")

    assert sp.main(["--now", "2026-11-16T20:20:00Z"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""

    state = _read_json(state_file)
    assert state["consecutive_failures"] == 1
    assert state["alerted"] is False
    assert state["first_failure_at"] == "2026-11-16T20:20:00Z"

    warnings = [
        r for r in _read_log_events()
        if r["level"] == "WARNING" and r["event"] == "solar_publish_state_unreadable"
    ]
    assert len(warnings) == 1
    assert warnings[0]["error"]


def test_alert_after_env_override_alerts_at_five_not_three(tmp_path, monkeypatch, capsys):
    state_file = _setup_main_ssh(tmp_path, monkeypatch, returncode=255, stderr="Connection refused")
    monkeypatch.setenv("LUXPOWER_SOLAR_PUBLISH_ALERT_AFTER", "5")

    for step in range(1, 5):
        assert sp.main(["--now", f"2026-11-16T20:{step * 10:02d}:00Z"]) == 0
        assert capsys.readouterr().out == "", f"run {step} must stay silent when threshold is 5"
        assert _read_json(state_file)["alerted"] is False

    assert sp.main(["--now", "2026-11-16T20:50:00Z"]) == 0
    out5 = capsys.readouterr().out
    assert "5x" in out5
    assert _read_json(state_file)["alerted"] is True


def test_no_state_alerts_on_single_failure_and_writes_no_state_file(tmp_path, monkeypatch, capsys):
    state_file = _setup_main_ssh(tmp_path, monkeypatch, returncode=255, stderr="Connection refused")

    assert sp.main(["--no-state", "--now", "2026-11-16T20:20:00Z"]) == 0
    out = capsys.readouterr().out.splitlines()

    assert len(out) == 1
    assert "FAILED 1x" in out[0]
    assert "hermes@192.168.178.56" in out[0]
    assert not state_file.exists(), "--no-state must not create or write the state file"


def test_unknown_flag_exits_2(capsys):
    assert sp.main(["--bogus"]) == 2
    assert "unknown" in capsys.readouterr().err.lower()


def test_state_path_uses_data_dir_independently_of_luxpower_log(tmp_path, monkeypatch):
    monkeypatch.delenv("LUXPOWER_SOLAR_PUBLISH_STATE", raising=False)
    monkeypatch.setenv("LUXPOWER_LOG", str(tmp_path / "elsewhere" / "luxpower.log"))
    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(tmp_path / "data_root"))
    assert sp.state_path() == str(tmp_path / "data_root" / "solar_publish_state.json")

    monkeypatch.delenv("LUXPOWER_DATA_DIR", raising=False)
    assert sp.state_path() == os.path.join("/opt/data/scripts/logs", "solar_publish_state.json")


def test_subprocess_exit_codes_for_publish_failure_vs_unable_to_run(tmp_path):
    src_dir = str(REPO_ROOT / "src")
    state_file = tmp_path / "state.json"
    page_file = tmp_path / "solar_kiosk.html"
    log_file = tmp_path / "luxpower.log"
    key_file = tmp_path / "id_ed25519"
    key_file.write_text("KEY\n", encoding="utf-8")

    env = dict(
        os.environ,
        PYTHONPATH=src_dir,
        LUXPOWER_LOG=str(log_file),
        LUXPOWER_SOLAR_PUBLISH_STATE=str(state_file),
        KIOSK_SSH_HOST="hermes@192.168.178.56",
        KIOSK_SSH_KEY=str(key_file),
        KIOSK_REMOTE_PATH=".local/share/kitchen-display/solar.html",
    )

    fail_publish_code = f"""
import sys, types
from luxpower import charts as gsc, solar_page as sp
sp.SOLAR_PAGE_FILE = {str(page_file)!r}
sp.KIOSK_ENV_FILE = {str(tmp_path / 'absent_kiosk.env')!r}
gsc.HA_ENV_FILE = {str(tmp_path / 'absent_ha.env')!r}
sp.fetch_data = lambda: {{
    "solar_forecast": {{h: 0.5 for h in range(24)}},
    "actual_solar": {{h: 0.25 for h in range(24)}},
    "actual_soc": {{h: 60.0 for h in range(24)}},
    "current_hour": 10,
}}
sp.fetch_live_states = lambda env: {{
    "solar_now_w": 100.0, "load_now_w": 50.0,
    "grid_import_w": 0.0, "grid_export_w": 50.0, "soc_now": 60.0,
}}
sp.subprocess.run = lambda *a, **k: types.SimpleNamespace(
    returncode=255, stdout=b"", stderr=b"ssh: connect to host 192.168.178.56 port 22: Connection refused"
)
sys.exit(sp.main())
"""
    res_fail = subprocess.run(
        [sys.executable, "-c", fail_publish_code],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res_fail.returncode == 0, res_fail.stderr

    fetch_boom_code = """
import sys
from luxpower import solar_page as sp
def boom():
    raise RuntimeError("HA down")
sp.fetch_data = boom
sys.exit(sp.main())
"""
    res_boom = subprocess.run(
        [sys.executable, "-c", fetch_boom_code],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res_boom.returncode != 0
    assert _read_json(state_file)["consecutive_failures"] == 1, \
        "a check failure (fetch_data raising) must not fold into publish failure state"

    res_cli_bad = subprocess.run(
        [sys.executable, str(REPO_ROOT / "bin" / "solar_page.py"), "--bogus"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res_cli_bad.returncode == 2


def test_kitchen_solar_publish_wrapper_delegation_contract():
    from luxpower import job_runner as jr

    jobs = {j["id"]: j for j in jr.load_schedule()["jobs"]}
    entry = jobs["kitchen_solar_publish"]
    assert entry["cron"] == "*/15 * * * *"
    assert entry["script"] == "bin/solar_page.py"
    assert entry["args"] == []
    assert not (REPO_ROOT / "kitchen_solar_publish.sh").exists()


# --- Issue #17: Tier 4 atomic cleanup, credential & state error-path tests ------

def test_atomic_write_cleanup_on_oserror_and_base_exception(tmp_path, monkeypatch):
    # 1. solar_page._atomic_write_text cleans up temp file on OSError and KeyboardInterrupt
    target_html = tmp_path / "page.html"
    monkeypatch.setattr(sp.os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        sp._atomic_write_text(str(target_html), "<!DOCTYPE html>")
    assert not target_html.exists()
    assert list(tmp_path.iterdir()) == []

    monkeypatch.setattr(sp.os, "replace", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt("abort")))
    with pytest.raises(KeyboardInterrupt):
        sp._atomic_write_text(str(target_html), "<!DOCTYPE html>")
    assert list(tmp_path.iterdir()) == []
    monkeypatch.undo()

    # 2. common.atomic_write_json cleans up .tmp.<pid> on OSError and KeyboardInterrupt
    target_json = tmp_path / "state.json"
    monkeypatch.setattr(lpc.os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        lpc.atomic_write_json(str(target_json), {"ok": True})
    assert list(tmp_path.iterdir()) == []

    monkeypatch.setattr(lpc.os, "replace", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt("abort")))
    with pytest.raises(KeyboardInterrupt):
        lpc.atomic_write_json(str(target_json), {"ok": True})
    assert list(tmp_path.iterdir()) == []


def test_load_portal_env_unreadable_file_and_solar_page_state_edge_cases(tmp_path, monkeypatch, capsys):
    # load_portal_env unreadable file raises CredentialError without leaking anything
    cred_file = tmp_path / ".luxpower.env"
    cred_file.write_text("LUX_USER=u\nLUX_PASS=p\n", encoding="utf-8")
    monkeypatch.delenv("LUX_USER", raising=False)
    monkeypatch.delenv("LUX_PASS", raising=False)
    monkeypatch.setattr(lpc, "_read_env_file", lambda p: (_ for _ in ()).throw(PermissionError("denied")))
    with pytest.raises(lpc.CredentialError, match="cannot read"):
        lpc.load_portal_env(str(cred_file), required=True)
    monkeypatch.undo()

    # solar_page._alert_after invalid value falls back to DEFAULT_ALERT_AFTER with stderr warning
    monkeypatch.setenv(sp.ALERT_AFTER_ENV, "not-an-int")
    assert sp._alert_after() == sp.DEFAULT_ALERT_AFTER
    assert "invalid" in capsys.readouterr().err

    # solar_page._load_state non-dict JSON and non-int consecutive_failures fall back to fresh state
    bad_list = tmp_path / "list_state.json"
    bad_list.write_text("[1, 2, 3]", encoding="utf-8")
    assert sp._load_state(str(bad_list))["consecutive_failures"] == 0

    bad_int = tmp_path / "bad_int_state.json"
    bad_int.write_text('{"consecutive_failures": "oops"}', encoding="utf-8")
    assert sp._load_state(str(bad_int))["consecutive_failures"] == 0
