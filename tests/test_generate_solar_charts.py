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

import builtins
import datetime
import json
import os
import pathlib
import urllib.error
from zoneinfo import ZoneInfo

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
    monkeypatch.setattr(gsc, "load_ha_env", lambda ha_env_file=None: {"HA_URL": "http://ha.test", "HA_TOKEN": "token"})

    def fake_urlopen(req, timeout=None):
        for entity, payload in payloads.items():
            if entity in req.full_url:
                return _Response(payload)
        raise AssertionError(f"unexpected HA url: {req.full_url}")

    monkeypatch.setattr(gsc.urllib.request, "urlopen", fake_urlopen)

    def fake_solar_forecast(env):
        return solar_forecast if solar_forecast is not None else {}

    monkeypatch.setattr(gsc, "get_hourly_solar_forecast", fake_solar_forecast)
    monkeypatch.setattr(
        gsc, "get_historical_load_profile", lambda env, days=7: load_forecast if load_forecast is not None else {}
    )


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
    _install_ha(
        monkeypatch,
        {
            SOLAR: _history([("2000", "2026-11-12T10:05:00+00:00"), ("4000", "2026-11-12T10:35:00+00:00")]),
            USAGE: _history([("500", "2026-11-12T00:10:00+00:00")]),
            SOC: _history([("60", "2026-11-12T10:05:00+00:00"), ("62", "2026-11-12T10:35:00+00:00")]),
        },
    )

    data = gsc.fetch_data(now=datetime.datetime(2026, 11, 12, 12, 0, tzinfo=datetime.UTC))

    # ZOH integration (#171): 2000W for 30m + 4000W for 25m = 2.667 kWh
    assert data["actual_solar"][10] == pytest.approx(2.667, abs=0.002)
    # 500W from 00:10 to 01:00 = 0.417 kWh
    assert data["actual_usage"][0] == pytest.approx(0.417, abs=0.002)
    # Latest-in-hour SoC (#171)
    assert data["actual_soc"][10] == 62.0
    assert sorted(data["actual_solar"]) == list(range(24)), "every hour is present"
    # Hour 11 carries forward 4000W steady reading until now=12:00 UTC
    assert data["actual_solar"][11] == pytest.approx(4.0, abs=0.002)
    assert data["actual_soc"][11] is None, "an hour with no SoC rows is None, not 0"
    assert data["current_hour"] == 12


def test_unparseable_points_are_skipped_not_fatal(monkeypatch):
    _install_ha(
        monkeypatch,
        {
            SOLAR: _history(
                [
                    ("unavailable", "2026-11-12T10:05:00+00:00"),
                    ("1000", "2026-11-12T10:35:00+00:00"),
                    ("1000", "not-a-timestamp"),
                ]
            ),
            USAGE: _history([]),
            SOC: _history([("unknown", "2026-11-12T10:05:00+00:00")]),
        },
    )

    data = gsc.fetch_data(now=datetime.datetime(2026, 11, 12, 12, 0, tzinfo=datetime.UTC))

    # 1000W from 10:35 to 11:00 = 25/60 = 0.417 kWh
    assert data["actual_solar"][10] == pytest.approx(0.417, abs=0.002)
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
    _install_ha(
        monkeypatch,
        {SOLAR: _history([]), USAGE: _history([]), SOC: _history([])},
        solar_forecast={h: 1.5 for h in range(24)},
        load_forecast={h: 0.75 for h in range(24)},
    )

    data = gsc.fetch_data()

    assert data["solar_forecast"] == {h: 1.5 for h in range(24)}
    assert data["load_forecast"] == {h: 0.75 for h in range(24)}


# --- the twin block --------------------------------------------------------


def _seed_virtual_state(con, target=50.0, at_1530=80.0, end_of_day=15.0):
    con.execute(
        "insert into virtual_battery_state (operating_day, execution_pass, computed_at,"
        " bank_epoch, target_cutoff_soc, virtual_soc_1530, virtual_soc_end_of_day)"
        " values (?, ?, ?, ?, ?, ?, ?)",
        ("2026-11-12", "MORNING", "2026-11-12T06:00:00Z", "unassigned", target, at_1530, end_of_day),
    )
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
    attempts = _no_upload(monkeypatch)

    gsc.generate_html_dashboard(_data(), output_file=str(out))
    assert attempts == [], "the dashboard must not PUT to Nextcloud"

    html = out.read_text(encoding="utf-8")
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
    attempts = _no_upload(monkeypatch)

    gsc.generate_html_dashboard(_data(actual_soc={h: None for h in range(24)}), output_file=str(out))
    assert attempts == [], "the dashboard must not PUT to Nextcloud"

    html = out.read_text(encoding="utf-8")
    assert ">N/A</div>" in html, "no SoC data must not be rendered as a number"
    assert "50.0%" not in html, "the old 50.0 fallback is gone"
    assert 'class="line-soc"' not in html, "no line without points"


def test_dashboard_shows_the_latest_measured_soc(monkeypatch, tmp_path):
    out = tmp_path / "dashboard.html"
    attempts = _no_upload(monkeypatch)

    gsc.generate_html_dashboard(_data(actual_soc={10: 61.0, 11: None, 12: 55.5}), output_file=str(out))
    assert attempts == [], "the dashboard must not PUT to Nextcloud"

    html = out.read_text(encoding="utf-8")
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
    values = {
        "NEXTCLOUD_USER": "gerald",
        "NEXTCLOUD_APP_PASSWORD": "app-password",
        "NEXTCLOUD_WEBDAV_URL": "https://cloud.test/nextcloud/remote.php/dav/files/gerald",
    }
    values.update(overrides)
    path = tmp_path / "dav.env"
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    return str(path)


def test_publish_is_a_no_op_without_a_dav_env(monkeypatch, tmp_path):
    attempts = _no_upload(monkeypatch)

    assert gsc.publish_dashboard("<html></html>", dav_env_file=str(tmp_path / "absent.env")) is False
    assert attempts == []


def test_publish_puts_the_dashboard_to_the_hermes_dir(monkeypatch, tmp_path):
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

    assert gsc.publish_dashboard("<html>dash</html>", dav_env_file=_dav_env(tmp_path)) is True
    assert seen["url"] == (
        "https://cloud.test/nextcloud/remote.php/dav/files/gerald/Documents/hermes_dir/luxpower_dashboard.html"
    )
    assert seen["method"] == "PUT"
    assert seen["body"] == b"<html>dash</html>"
    assert seen["timeout"] == 15


def test_publish_reports_a_failed_upload_without_raising(monkeypatch, tmp_path, capsys):
    class _Opener:
        def open(self, req, timeout=None):
            raise urllib.error.URLError("502 bad gateway")

    monkeypatch.setattr(gsc.urllib.request, "build_opener", lambda *a, **k: _Opener())

    assert gsc.publish_dashboard("<html></html>", dav_env_file=_dav_env(tmp_path)) is False
    assert "WebDAV auto-upload failed" in capsys.readouterr().err


def test_publish_skips_an_incomplete_dav_env(monkeypatch, tmp_path):
    attempts = _no_upload(monkeypatch)

    assert (
        gsc.publish_dashboard(
            "<html></html>",
            dav_env_file=_dav_env(tmp_path, NEXTCLOUD_APP_PASSWORD=""),
        )
        is False
    )
    assert attempts == []


# --- the generated-at stamp -------------------------------------------------


def test_the_stamp_uses_the_real_zone_abbreviation():
    from zoneinfo import ZoneInfo

    london = ZoneInfo("Europe/London")
    summer = datetime.datetime(2026, 7, 1, 12, 0, tzinfo=london)
    winter = datetime.datetime(2026, 1, 15, 12, 0, tzinfo=london)

    assert gsc.generated_at_label(summer) == "2026-07-01 12:00:00 BST"
    assert gsc.generated_at_label(winter) == "2026-01-15 12:00:00 GMT", (
        "the label follows the date, it is not a literal"
    )


def test_the_dashboard_stamps_the_local_zone(monkeypatch, tmp_path):
    out = tmp_path / "dashboard.html"
    _no_upload(monkeypatch)

    gsc.generate_html_dashboard(_data(), output_file=str(out))

    html = out.read_text(encoding="utf-8")
    assert f"Generated: {gsc.generated_at_label()}</p>" in html
    assert "BST</p>" not in html or gsc.generated_at_label().endswith("BST"), (
        "a BST label is only correct while the local zone is BST"
    )


def test_twin_series_is_empty_when_the_store_returns_a_non_mapping(monkeypatch, sample_db):
    _install_ha(monkeypatch, {SOLAR: _history([]), USAGE: _history([]), SOC: _history([])})
    monkeypatch.setattr(ldb, "virtual_state", lambda path=None: ["not", "a", "mapping"])

    assert gsc.fetch_data()["virtual_soc"] == {}, (
        "a malformed payload must not crash the dashboard or half-fill the series"
    )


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
    today = datetime.datetime.now(ZoneInfo("Europe/London")).date()
    local_tz = ZoneInfo("Europe/London")

    def _stamp(hour):
        return datetime.datetime.combine(today, datetime.time(hour), tzinfo=local_tz).isoformat()

    mock_response = {"wh_period": {_stamp(10): 1500, _stamp(11): 2000}}

    monkeypatch.setattr(lpo, "fetch_forecast_entries", lambda env: [("entry_1", mock_response)])

    data = gsc.fetch_data()
    assert data["solar_forecast"][10] == 1.5
    assert data["solar_forecast"][11] == 2.0


def test_dashboard_renders_byte_identical_to_golden_fixture(monkeypatch, tmp_path):
    fixtures = pathlib.Path(__file__).resolve().parent / "fixtures"
    raw = json.loads((fixtures / "charts_golden_data.json").read_text(encoding="utf-8"))
    data = {
        key: ({int(h): val for h, val in value.items()} if isinstance(value, dict) else value)
        for key, value in raw.items()
    }
    golden_html = (fixtures / "charts_dashboard_golden.html").read_text(encoding="utf-8")

    fixed = datetime.datetime(2026, 11, 17, 12, 0, 0, tzinfo=ZoneInfo("Europe/London"))
    orig_label = gsc.generated_at_label
    monkeypatch.setattr(gsc, "generated_at_label", lambda now=None: orig_label(fixed))
    _no_upload(monkeypatch)

    out = tmp_path / "dashboard.html"
    data["comparison"] = {"days": []}
    rendered = gsc.generate_html_dashboard(data, output_file=str(out))
    assert rendered.encode("utf-8") == golden_html.encode("utf-8")
    assert out.read_bytes() == golden_html.encode("utf-8")


def test_dashboard_opens_output_with_lf_newline(monkeypatch, tmp_path):
    """Windows defaults open(..., 'w') to CRLF unless newline='\\n' is explicit."""
    out = tmp_path / "dashboard.html"
    _no_upload(monkeypatch)
    real_open = builtins.open
    seen_newlines = []

    def tracking_open(file, *args, **kwargs):
        if os.path.abspath(str(file)) == os.path.abspath(str(out)):
            seen_newlines.append(kwargs.get("newline"))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", tracking_open)
    gsc.generate_html_dashboard(_data(), output_file=str(out))
    assert seen_newlines == ["\n"]
    assert b"\r\n" not in out.read_bytes()


def test_dashboard_html_env_override_writes_target_and_leaves_canonical_untouched(monkeypatch, tmp_path):
    out = tmp_path / "override" / "luxpower_dashboard.html"
    monkeypatch.setenv("LUXPOWER_DASHBOARD_HTML", str(out))
    _no_upload(monkeypatch)

    opened_writes = []
    made_dirs = []
    real_open = builtins.open
    real_makedirs = os.makedirs

    def spy_open(file, mode="r", *args, **kwargs):
        if any(m in mode for m in ("w", "a", "x", "+")):
            opened_writes.append(os.path.abspath(str(file)))
        return real_open(file, mode, *args, **kwargs)

    def spy_makedirs(name, mode=0o777, exist_ok=False):
        made_dirs.append(os.path.abspath(str(name)))
        return real_makedirs(name, mode=mode, exist_ok=exist_ok)

    monkeypatch.setattr(builtins, "open", spy_open)
    monkeypatch.setattr(os, "makedirs", spy_makedirs)

    html = gsc.generate_html_dashboard(_data())
    assert out.exists()
    assert out.read_text(encoding="utf-8") == html
    assert opened_writes == [os.path.abspath(str(out))]
    assert made_dirs == [os.path.abspath(str(out.parent))]
    assert os.path.abspath(gsc.HTML_OUTPUT_FILE) not in opened_writes


def test_charts_explicit_template_ha_env_and_remote_path_overrides(monkeypatch, tmp_path):
    ha_env = tmp_path / "ha.env"
    ha_env.write_text("HA_URL=http://ha.override:8123\nHA_TOKEN=override-token\n", encoding="utf-8")
    loaded = gsc.load_ha_env(ha_env_file=str(ha_env))
    assert loaded == {"HA_URL": "http://ha.override:8123", "HA_TOKEN": "override-token"}

    tmpl = tmp_path / "custom.html"
    tmpl.write_text("<html>{{tot_f_solar}}|{{latest_soc_text}}</html>", encoding="utf-8")
    out = tmp_path / "rendered.html"
    rendered = gsc.generate_html_dashboard(_data(), output_file=str(out), template_file=str(tmpl))
    assert rendered == "<html>12.00|73.0%</html>"
    assert out.read_text(encoding="utf-8") == "<html>12.00|73.0%</html>"

    seen = {}

    class _Opener:
        def open(self, req, timeout=None):
            seen["url"] = req.full_url

            class _Res:
                status = 204

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

            return _Res()

    monkeypatch.setattr(gsc.urllib.request, "build_opener", lambda *a, **k: _Opener())
    assert (
        gsc.publish_dashboard(
            rendered,
            remote_path="Custom/dir/dash.html",
            dav_env_file=_dav_env(tmp_path),
        )
        is True
    )
    assert seen["url"] == "https://cloud.test/nextcloud/remote.php/dav/files/gerald/Custom/dir/dash.html"


def test_charts_main_resolves_dashboard_html_and_passes_down(monkeypatch, tmp_path, capsys):
    out = tmp_path / "main_out" / "dash.html"
    monkeypatch.setenv("LUXPOWER_DASHBOARD_HTML", str(out))
    _install_ha(monkeypatch, {SOLAR: _history([]), USAGE: _history([]), SOC: _history([])})
    attempts = _no_upload(monkeypatch)

    rc = gsc.main(
        ha_env_file=str(tmp_path / "absent_ha.env"),
        dav_env_file=str(tmp_path / "absent_dav.env"),
    )
    capsys.readouterr()
    assert rc == 0
    assert out.exists()
    assert attempts == []


def test_load_comparison_history_precedence_and_kpis(tmp_path):
    from luxpower import db as ldb

    db_file = str(tmp_path / "test.db")
    con = ldb.connect(db_file)
    ldb.ensure_schema(con)
    try:
        # Forecast rows: EW calibrated + Open-Meteo raw
        con.executemany(
            """
            INSERT INTO solar_forecast_history
                (generated_at, operating_day, target_ts, plane_group, model_source, curve_kind, forecast_kwh)
            VALUES (?, ?, ?, 'EW', ?, ?, ?)
            """,
            [
                (
                    "2026-11-16T06:00:00+00:00",
                    "2026-11-16",
                    "2026-11-16T12:00:00+00:00",
                    "forecast.solar",
                    "calibrated",
                    1.2,
                ),
                ("2026-11-16T06:00:00+00:00", "2026-11-16", "2026-11-16T12:00:00+00:00", "open-meteo", "raw", 1.0),
            ],
        )
        # Yield rows: ha_history should beat ha_lts for the same (operating_day, timestamp)
        con.executemany(
            """
            INSERT INTO solar_yield_history
                (timestamp, sample_source, operating_day, inverter_sn, yield_kwh, data_quality)
            VALUES (?, ?, '2026-11-16', '2232005016', ?, ?)
            """,
            [
                ("2026-11-16T12:00:00+00:00", "ha_lts", 0.5, "ha_lts"),
                ("2026-11-16T12:00:00+00:00", "ha_history", 1.0, "ha_history"),
            ],
        )
        con.commit()
    finally:
        con.close()

    res = gsc.load_comparison_history(db_path=db_file, today=datetime.date(2026, 11, 17))
    assert len(res["days"]) == 1
    d = res["days"][0]
    assert d["day"] == "2026-11-16"
    assert d["actual_kwh"] == 1.0
    assert d["ew_kwh"] == 1.2
    assert d["om_kwh"] == 1.0
    assert d["ew_err_pct"] == 20.0
    assert d["om_err_pct"] == 0.0
    assert d["data_quality"] == "MEASURED"


def test_load_comparison_history_fit_warmup_and_live_fallback(tmp_path):
    live = {
        "actual_solar": {12: 0.8},
        "solar_forecast": {12: 1.0},
    }
    res = gsc.load_comparison_history(
        db_path=str(tmp_path / "missing.db"),
        today=datetime.date(2026, 11, 18),
        live_data=live,
    )
    assert len(res["days"]) == 1
    d = res["days"][0]
    assert d["day"] == "2026-11-18"
    assert d["actual_kwh"] == 0.8
    assert d["ew_kwh"] == 1.0
    assert d["om_kwh"] is None
    assert d["data_quality"] == "FIT_WARMUP"


def test_load_comparison_history_live_data_defaults_to_current_operating_day(monkeypatch, tmp_path):
    from luxpower import common as lpc

    # Empty store: yesterday has no rows at all in solar_yield_history or solar_forecast_history.
    db_file = str(tmp_path / "empty.db")
    con = ldb.connect(db_file)
    ldb.ensure_schema(con)
    con.close()

    # Patch operating_day_for so default_operating_day() would yield 2026-11-18 (yesterday).
    monkeypatch.setattr(lpc, "operating_day_for", lambda now=None: datetime.date(2026, 11, 19))

    live = {
        "actual_solar": {12: 0.75},
        "solar_forecast": {12: 1.1},
    }
    res = gsc.load_comparison_history(db_path=db_file, live_data=live)
    assert [d["day"] for d in res["days"]] == ["2026-11-19"]
    assert res["days"][0]["actual_kwh"] == 0.75
    assert res["days"][0]["ew_kwh"] == 1.1


def test_load_comparison_history_explicit_today_still_overrides(monkeypatch, tmp_path):
    from luxpower import common as lpc

    monkeypatch.setattr(lpc, "operating_day_for", lambda now=None: datetime.date(2026, 11, 19))

    live = {
        "actual_solar": {12: 0.6},
        "solar_forecast": {12: 0.9},
    }
    res = gsc.load_comparison_history(
        db_path=str(tmp_path / "missing.db"),
        today=datetime.date(2026, 11, 15),
        live_data=live,
    )
    assert [d["day"] for d in res["days"]] == ["2026-11-15"]
    assert res["days"][0]["actual_kwh"] == 0.6


@pytest.mark.parametrize(
    "qualities",
    [
        ("FAULTED", "HELD"),
        ("HELD", "FAULTED"),
    ],
)
def test_load_comparison_history_faulted_beats_held_in_both_orders(tmp_path, qualities):
    db_file = str(tmp_path / "qual.db")
    con = ldb.connect(db_file)
    ldb.ensure_schema(con)
    try:
        con.executemany(
            """
            INSERT INTO solar_yield_history
                (timestamp, sample_source, operating_day, inverter_sn, yield_kwh, data_quality)
            VALUES (?, 'ha_history', '2026-11-16', '2232005016', ?, ?)
            """,
            [
                ("2026-11-16T10:00:00+00:00", 0.4, qualities[0]),
                ("2026-11-16T11:00:00+00:00", 0.6, qualities[1]),
            ],
        )
        con.commit()
    finally:
        con.close()

    res = gsc.load_comparison_history(db_path=db_file, today=datetime.date(2026, 11, 17))
    assert len(res["days"]) == 1
    assert res["days"][0]["day"] == "2026-11-16"
    assert res["days"][0]["actual_kwh"] == 1.0
    assert res["days"][0]["data_quality"] == "FAULTED"


def test_fetch_data_integrates_kwh_in_london_bst_and_escapes_script_json(tmp_path, monkeypatch):
    """#171/#183: spike-heavy change-only series integrates by duration in Europe/London, and JSON escapes <."""
    import io

    # 2026-07-15 12:00 BST == 11:00 UTC. A 3000W spike for 1 min + 100W for 59 min = 0.148 kWh (not 1.55 kWh mean!).
    now_utc = datetime.datetime(2026, 7, 15, 13, 0, tzinfo=datetime.UTC)  # 14:00 BST
    series_usage = [
        [
            {"state": "100", "last_updated": "2026-07-15T11:00:00Z"},
            {"state": "3000", "last_updated": "2026-07-15T11:30:00Z"},
            {"state": "100", "last_updated": "2026-07-15T11:31:00Z"},
        ]
    ]
    series_soc = [
        [
            {"state": "45.0", "last_updated": "2026-07-15T11:05:00Z"},
            {"state": "62.5", "last_updated": "2026-07-15T11:55:00Z"},
        ]
    ]
    series_solar = [
        [
            {"state": "1200", "last_updated": "2026-07-15T11:00:00Z"},
        ]
    ]

    class _FakeResp:
        def __init__(self, body):
            self._buf = io.BytesIO(json.dumps(body).encode("utf-8"))

        def read(self):
            return self._buf.read()

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            self._buf.close()

    def fake_urlopen(req, timeout=15):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if "solar_power" in url:
            return _FakeResp(series_solar)
        if "home_consumption" in url:
            return _FakeResp(series_usage)
        if "battery_soc" in url:
            return _FakeResp(series_soc)
        return _FakeResp([])

    monkeypatch.setattr(gsc, "load_ha_env", lambda *_a, **_k: {"HA_URL": "http://ha.invalid", "HA_TOKEN": "t"})
    monkeypatch.setattr(gsc, "get_hourly_solar_forecast", lambda *_a, **_k: {h: 0.0 for h in range(24)})
    monkeypatch.setattr(gsc, "get_historical_load_profile", lambda *_a, **_k: {h: 0.0 for h in range(24)})
    monkeypatch.setattr(gsc.urllib.request, "urlopen", fake_urlopen)

    data = gsc.fetch_data(now=now_utc)
    # 11:00 UTC is hour 12 BST, NOT hour 11 UTC.
    assert data["actual_usage"][12] == pytest.approx(0.148, abs=0.005)
    assert data["actual_usage"][11] == 0.0
    assert data["actual_solar"][12] == pytest.approx(1.2, abs=0.005)
    assert data["actual_soc"][12] == 62.5
    assert data["current_hour"] == 14

    out_html = tmp_path / "dash.html"
    data["comparison"] = {"days": [{"note": "</script><img src=x onerror=alert(1)>"}]}
    rendered = gsc.generate_html_dashboard(data, output_file=str(out_html))
    assert "</script><img" not in rendered
    assert "\\u003c/script\\u003e" in rendered
