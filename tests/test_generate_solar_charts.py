#!/usr/bin/env python3
"""Coverage for generate_solar_charts.py (TASK-45).

The module is a human-run CLI tool: it fetches from HA, prints ASCII charts,
writes the dashboard HTML and then PUTs it to Nextcloud. None of that is
exercised over the network here. The seams are replaced instead:

  * `load_ha_env` and the two forecast functions, so `fetch_data` assembles its
    series from fixture payloads;
  * `urllib.request.urlopen`, so the three HA history calls return fixture rows;
  * `urllib.request.build_opener`, which raises if the WebDAV upload is ever
    reached - that is the no-network proof, not an assumption.

The twin block reads the store (TASK-54/55 removed the csv read mode), so its
check is against a temp DB built by the real schema, not a csv/sqlite A/B.
"""
import datetime
import json
import urllib.error

import pytest

from luxpower import charts as gsc
from luxpower import db as ldb

SOLAR = "sensor.luxpower_solar_power"
USAGE = "sensor.luxpower_home_consumption"
SOC = "sensor.luxpower_battery_soc"


class _Response:
    """The slice of an HTTP response `fetch_data` actually uses."""

    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _history(points):
    """An HA /api/history/period body: one entity, (state, last_updated) pairs."""
    return [[{"state": state, "last_updated": ts} for state, ts in points]]


def _install_ha(monkeypatch, payloads, solar_forecast=None, load_forecast=None):
    """Point fetch_data at fixture payloads keyed by entity id."""
    monkeypatch.setattr(gsc, "load_ha_env",
                        lambda: {"HA_URL": "http://ha.test", "HA_TOKEN": "token"})

    def fake_urlopen(req, timeout=None):
        for entity, payload in payloads.items():
            if entity in req.full_url:
                return _Response(payload)
        raise AssertionError(f"unexpected HA url: {req.full_url}")

    monkeypatch.setattr(gsc.urllib.request, "urlopen", fake_urlopen)

    def fake_solar_forecast(env):
        return solar_forecast if solar_forecast is not None else {}

    monkeypatch.setattr(gsc, "get_hourly_solar_forecast", fake_solar_forecast)
    monkeypatch.setattr(gsc, "get_historical_load_profile",
                        lambda env, days=7: load_forecast if load_forecast is not None else {})


def _data(**overrides):
    """A complete `fetch_data` payload with every series present and non-empty."""
    data = {
        "solar_forecast": {h: 0.5 for h in range(24)},
        "actual_solar": {h: 0.25 for h in range(24)},
        "load_forecast": {h: 0.4 for h in range(24)},
        "actual_usage": {h: 0.2 for h in range(24)},
        "actual_soc": {h: 50.0 + h for h in range(24)},
        "virtual_soc": {h: 40.0 for h in range(24)},
        "current_hour": 10,
    }
    data.update(overrides)
    return data


def _no_upload(monkeypatch):
    """Record any WebDAV attempt; the caller asserts the list stayed empty.

    Raising from the opener is not enough: the upload sits inside a broad
    `except Exception`, so an exception would be swallowed and the test would
    pass while the PUT was attempted. Recording happens before the raise.
    """
    attempts = []

    class _Opener:
        def open(self, req, timeout=None):
            attempts.append(req.full_url)
            raise AssertionError("the dashboard test must not reach Nextcloud")

    monkeypatch.setattr(gsc.urllib.request, "build_opener", lambda *a, **k: _Opener())
    return attempts


# --- fetch_data: series assembly -------------------------------------------

def test_history_rows_are_averaged_into_hourly_kwh(monkeypatch):
    _install_ha(monkeypatch, {
        SOLAR: _history([("2000", "2026-11-12T10:05:00+00:00"),
                         ("4000", "2026-11-12T10:35:00+00:00")]),
        USAGE: _history([("500", "2026-11-12T00:10:00+00:00")]),
        SOC: _history([("60", "2026-11-12T10:05:00+00:00"),
                       ("62", "2026-11-12T10:35:00+00:00")]),
    })

    data = gsc.fetch_data()

    assert data["actual_solar"][10] == 3.0, "mean of 2000/4000 W is 3.0 kWh"
    assert data["actual_usage"][0] == 0.5, "500 W is 0.5 kWh"
    assert data["actual_soc"][10] == 61.0, "SoC is averaged to 1 dp"
    assert sorted(data["actual_solar"]) == list(range(24)), "every hour is present"
    assert data["actual_solar"][11] == 0.0, "an hour with no rows is 0.0 kWh"
    assert data["actual_soc"][11] is None, "an hour with no SoC rows is None, not 0"
    assert 0 <= data["current_hour"] <= 23


def test_unparseable_points_are_skipped_not_fatal(monkeypatch):
    _install_ha(monkeypatch, {
        SOLAR: _history([("unavailable", "2026-11-12T10:05:00+00:00"),
                         ("1000", "2026-11-12T10:35:00+00:00"),
                         ("1000", "not-a-timestamp")]),
        USAGE: _history([]),
        SOC: _history([("unknown", "2026-11-12T10:05:00+00:00")]),
    })

    data = gsc.fetch_data()

    assert data["actual_solar"][10] == 1.0, "only the one valid point counts"
    assert data["actual_usage"] == {h: 0.0 for h in range(24)}
    assert data["actual_soc"] == {h: None for h in range(24)}


def test_a_failing_history_call_warns_and_zeroes_that_series(monkeypatch, capsys):
    _install_ha(monkeypatch, {})

    def boom(req, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(gsc.urllib.request, "urlopen", boom)

    data = gsc.fetch_data()

    assert data["actual_solar"] == {h: 0.0 for h in range(24)}
    assert data["actual_soc"] == {h: None for h in range(24)}
    err = capsys.readouterr().err
    assert "Failed to fetch actual solar history" in err
    assert "Failed to fetch battery SoC history" in err


def test_forecast_series_are_passed_through(monkeypatch):
    _install_ha(monkeypatch, {SOLAR: _history([]), USAGE: _history([]), SOC: _history([])},
                solar_forecast={h: 1.5 for h in range(24)},
                load_forecast={h: 0.75 for h in range(24)})

    data = gsc.fetch_data()

    assert data["solar_forecast"] == {h: 1.5 for h in range(24)}
    assert data["load_forecast"] == {h: 0.75 for h in range(24)}


# --- the twin block --------------------------------------------------------

def _seed_virtual_state(con, target=50.0, at_1530=80.0, end_of_day=15.0):
    con.execute(
        "insert into virtual_battery_state (operating_day, execution_pass, computed_at,"
        " bank_epoch, target_cutoff_soc, virtual_soc_1530, virtual_soc_end_of_day)"
        " values (?, ?, ?, ?, ?, ?, ?)",
        ("2026-11-12", "MORNING", "2026-11-12T06:00:00Z", "unassigned",
         target, at_1530, end_of_day))
    con.commit()


def test_twin_series_maps_the_store_payload_onto_the_day(monkeypatch, sample_db):
    _install_ha(monkeypatch, {SOLAR: _history([]), USAGE: _history([]), SOC: _history([])})
    _seed_virtual_state(sample_db, target=50.0, at_1530=80.0, end_of_day=15.0)

    virtual = gsc.fetch_data()["virtual_soc"]

    assert [virtual[h] for h in range(5)] == [50.0] * 5, "pre-dawn is the cutoff target"
    assert [virtual[h] for h in range(5, 16)] == [80.0] * 11, "05:00-15:00 is the 15:30 twin"
    assert [virtual[h] for h in range(16, 24)] == [15.0] * 8, "16:00 on is end-of-day"


def test_twin_series_is_empty_without_a_store_row(monkeypatch, sample_db):
    _install_ha(monkeypatch, {SOLAR: _history([]), USAGE: _history([]), SOC: _history([])})

    assert gsc.fetch_data()["virtual_soc"] == {}


def test_twin_series_is_empty_when_the_store_raises(monkeypatch, sample_db):
    _install_ha(monkeypatch, {SOLAR: _history([]), USAGE: _history([]), SOC: _history([])})

    def broken(path=None):
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(ldb, "virtual_state", broken)

    assert gsc.fetch_data()["virtual_soc"] == {}, "a broken store must not break the dashboard"


# --- the HTML dashboard ----------------------------------------------------

def test_dashboard_writes_the_file_and_never_uploads(monkeypatch, tmp_path):
    out = tmp_path / "dashboard.html"
    monkeypatch.setattr(gsc, "HTML_OUTPUT_FILE", str(out))
    attempts = _no_upload(monkeypatch)

    gsc.generate_html_dashboard(_data())
    assert attempts == [], "the dashboard must not PUT to Nextcloud"

    html = out.read_text()
    assert html.startswith("<!DOCTYPE html>")
    assert html.rstrip().endswith("</html>")
    assert "12.00 kWh" in html, "forecast solar total (24 x 0.5)"
    assert "6.00 kWh" in html, "actual solar total (24 x 0.25)"
    assert "9.60 kWh" in html, "forecast usage total (24 x 0.4)"
    assert "4.80 kWh" in html, "actual usage total (24 x 0.2)"
    assert html.count('class="bar-forecast"') == 15, "solar bars cover 06:00-20:00"
    assert html.count('class="bar-actual"') == 15
    assert html.count('class="bar-usage-forecast"') == 24
    assert html.count('class="bar-usage-actual"') == 24
    assert 'class="line-soc"' in html, "a SoC line is drawn when there is SoC data"


def test_dashboard_says_na_when_there_is_no_soc(monkeypatch, tmp_path):
    out = tmp_path / "dashboard.html"
    monkeypatch.setattr(gsc, "HTML_OUTPUT_FILE", str(out))
    attempts = _no_upload(monkeypatch)

    gsc.generate_html_dashboard(_data(actual_soc={h: None for h in range(24)}))
    assert attempts == [], "the dashboard must not PUT to Nextcloud"

    html = out.read_text()
    assert ">N/A</div>" in html, "no SoC data must not be rendered as a number"
    assert "50.0%" not in html, "the old 50.0 fallback is gone"
    assert 'class="line-soc"' not in html, "no line without points"


def test_dashboard_shows_the_latest_measured_soc(monkeypatch, tmp_path):
    out = tmp_path / "dashboard.html"
    monkeypatch.setattr(gsc, "HTML_OUTPUT_FILE", str(out))
    attempts = _no_upload(monkeypatch)

    gsc.generate_html_dashboard(_data(actual_soc={10: 61.0, 11: None, 12: 55.5}))
    assert attempts == [], "the dashboard must not PUT to Nextcloud"

    html = out.read_text()
    assert ">55.5%</div>" in html, "the last non-None hour wins"
    assert ">61.0%</div>" not in html


# --- the terminal charts ---------------------------------------------------

def test_cli_charts_render_hours_na_and_the_current_marker(capsys):
    gsc.print_cli_ascii_charts(_data(actual_soc={0: 50.0}, virtual_soc={}, current_hour=10))

    out = capsys.readouterr().out
    assert "SOLAR YIELD" in out and "HOUSEHOLD CONSUMPTION" in out
    assert "BATTERY STATE OF CHARGE" in out
    assert "50.0%" in out, "the one measured hour is printed"
    assert "N/A" in out, "hours without SoC are N/A, not 0"
    assert out.count("◄ CURRENT") == 3, "one marker per chart, on the current hour"
    assert "10:00 |" in out


# --- the Nextcloud publish (split out of the render) -----------------------

def _dav_env(tmp_path, **overrides):
    values = {"NEXTCLOUD_USER": "gerald",
              "NEXTCLOUD_APP_PASSWORD": "app-password",
              "NEXTCLOUD_WEBDAV_URL": "https://cloud.test/nextcloud/remote.php/dav/files/gerald"}
    values.update(overrides)
    path = tmp_path / "dav.env"
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    return str(path)


def test_publish_is_a_no_op_without_a_dav_env(monkeypatch, tmp_path):
    monkeypatch.setattr(gsc, "DAV_ENV_FILE", str(tmp_path / "absent.env"))
    attempts = _no_upload(monkeypatch)

    assert gsc.publish_dashboard("<html></html>") is False
    assert attempts == []


def test_publish_puts_the_dashboard_to_the_hermes_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(gsc, "DAV_ENV_FILE", _dav_env(tmp_path))
    seen = {}

    class _Opener:
        def open(self, req, timeout=None):
            seen["url"] = req.full_url
            seen["method"] = req.get_method()
            seen["body"] = req.data
            seen["timeout"] = timeout

            class _Res:
                status = 204

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

            return _Res()

    monkeypatch.setattr(gsc.urllib.request, "build_opener", lambda *a, **k: _Opener())

    assert gsc.publish_dashboard("<html>dash</html>") is True
    assert seen["url"] == ("https://cloud.test/nextcloud/remote.php/dav/files/gerald"
                           "/Documents/hermes_dir/luxpower_dashboard.html")
    assert seen["method"] == "PUT"
    assert seen["body"] == b"<html>dash</html>"
    assert seen["timeout"] == 15


def test_publish_reports_a_failed_upload_without_raising(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(gsc, "DAV_ENV_FILE", _dav_env(tmp_path))

    class _Opener:
        def open(self, req, timeout=None):
            raise urllib.error.URLError("502 bad gateway")

    monkeypatch.setattr(gsc.urllib.request, "build_opener", lambda *a, **k: _Opener())

    assert gsc.publish_dashboard("<html></html>") is False
    assert "WebDAV auto-upload failed" in capsys.readouterr().err


def test_publish_skips_an_incomplete_dav_env(monkeypatch, tmp_path):
    monkeypatch.setattr(gsc, "DAV_ENV_FILE", _dav_env(tmp_path, NEXTCLOUD_APP_PASSWORD=""))
    attempts = _no_upload(monkeypatch)

    assert gsc.publish_dashboard("<html></html>") is False
    assert attempts == []


# --- the generated-at stamp -------------------------------------------------

def test_the_stamp_uses_the_real_zone_abbreviation():
    from zoneinfo import ZoneInfo

    london = ZoneInfo("Europe/London")
    summer = datetime.datetime(2026, 7, 1, 12, 0, tzinfo=london)
    winter = datetime.datetime(2026, 1, 15, 12, 0, tzinfo=london)

    assert gsc.generated_at_label(summer) == "2026-07-01 12:00:00 BST"
    assert gsc.generated_at_label(winter) == "2026-01-15 12:00:00 GMT", \
        "the label follows the date, it is not a literal"


def test_the_dashboard_stamps_the_local_zone(monkeypatch, tmp_path):
    out = tmp_path / "dashboard.html"
    monkeypatch.setattr(gsc, "HTML_OUTPUT_FILE", str(out))
    _no_upload(monkeypatch)

    gsc.generate_html_dashboard(_data())

    html = out.read_text()
    assert f"Generated: {gsc.generated_at_label()}</p>" in html
    assert "BST</p>" not in html or gsc.generated_at_label().endswith("BST"), \
        "a BST label is only correct while the local zone is BST"


def test_twin_series_is_empty_when_the_store_returns_a_non_mapping(monkeypatch, sample_db):
    _install_ha(monkeypatch, {SOLAR: _history([]), USAGE: _history([]), SOC: _history([])})
    monkeypatch.setattr(ldb, "virtual_state", lambda path=None: ["not", "a", "mapping"])

    assert gsc.fetch_data()["virtual_soc"] == {}, \
        "a malformed payload must not crash the dashboard or half-fill the series"


def test_fetch_data_solar_forecast_integration(monkeypatch, tmp_path):
    """Ensure get_hourly_solar_forecast runs end-to-end without an asyncio.run wrapper."""
    from luxpower import optimizer as lpo
    
    # Keep the real imported function
    real_get_hourly_solar_forecast = gsc.get_hourly_solar_forecast
    
    _install_ha(monkeypatch, {SOLAR: _history([]), USAGE: _history([]), SOC: _history([])})
    
    # Restore the real get_hourly_solar_forecast overriding _install_ha's mock
    monkeypatch.setattr(gsc, "get_hourly_solar_forecast", real_get_hourly_solar_forecast)
    
    group_file = tmp_path / "groups.json"
    group_file.write_text(json.dumps({"test_group": {"entries": ["entry_1"], "forecast_scale": 1.0}}))
    monkeypatch.setattr(lpo, "FORECAST_GROUPS_JSON", str(group_file))
    monkeypatch.setattr(lpo, "FORECAST_GROUP_NAME", "test_group")
    
    # Stamps are LOCAL, not "+00:00": the forecast path buckets by
    # lpc.local_hour(), so a UTC literal puts the rows at 11 and 12 under BST
    # and this test would start failing every March.
    today = datetime.datetime.now().astimezone().date()
    local_tz = datetime.datetime.now().astimezone().tzinfo

    def _stamp(hour):
        return datetime.datetime.combine(today, datetime.time(hour),
                                         tzinfo=local_tz).isoformat()

    mock_response = {"wh_period": {_stamp(10): 1500, _stamp(11): 2000}}
    
    monkeypatch.setattr(lpo, "fetch_forecast_entries", lambda env: [("entry_1", mock_response)])
    
    data = gsc.fetch_data()
    assert data["solar_forecast"][10] == 1.5
    assert data["solar_forecast"][11] == 2.0
