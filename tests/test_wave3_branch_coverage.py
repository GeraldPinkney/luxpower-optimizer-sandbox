"""Targeted branch-coverage tests for #175 low-coverage modules.

Covers missed error, validation, and CLI dispatch branches in:
- luxpower.clients.portal
- luxpower.store.legacy_import
- luxpower.solar_history
- luxpower.forecast_plane_probe
- luxpower.forecast_live_shadow
"""

from __future__ import annotations

import datetime as dt
import io
import json
import sqlite3

import pytest

from luxpower import forecast_live_shadow as fls
from luxpower import forecast_plane_probe as fpp
from luxpower import solar_history as sh
from luxpower.clients import portal
from luxpower.store import connection, legacy_import, migrations

# --- clients/portal.py ---------------------------------------------------------


def test_portal_client_opener_before_login_and_env_credential_load(tmp_path, monkeypatch):
    client = portal.PortalClient()
    with pytest.raises(RuntimeError, match="not logged in"):
        _ = client.opener

    env_file = tmp_path / "lux.env"
    env_file.write_text("LUX_USER=alice\nLUX_PASS=s3cr3t\n", encoding="utf-8")

    captured: dict[str, str] = {}

    def _fake_login(opener, user, password, **_kw):
        captured["user"] = user
        captured["password"] = password

    monkeypatch.setattr(portal, "login_web", _fake_login)
    env_client = portal.PortalClient(env_file=str(env_file), opener_factory=lambda: object())
    env_client.login()
    assert captured == {"user": "alice", "password": "s3cr3t"}
    assert env_client.opener is not None
    env_client.close()


# --- store/legacy_import.py ----------------------------------------------------


def test_legacy_import_records_problems_on_missing_and_malformed_inputs(tmp_path):
    db_file = str(tmp_path / "imp.db")
    con = connection.connect(db_file)
    try:
        migrations.ensure_schema(con)
        problems: list[str] = []

        # history & trial: invalid timestamp / operating_day
        bad_hist = tmp_path / "hist.csv"
        bad_hist.write_text("timestamp,execution_pass\nnot-a-ts,PASS_1\n", encoding="utf-8")
        assert legacy_import.import_history(con, str(bad_hist), "unassigned", problems) == (1, [])

        bad_trial = tmp_path / "trial.csv"
        bad_trial.write_text("operating_day\nbad-day\n", encoding="utf-8")
        assert legacy_import.import_trial(con, str(bad_trial), "unassigned", problems) == (1, [])

        # virtual_state: missing, bad JSON, invalid payload
        assert legacy_import.import_virtual_state(con, str(tmp_path / "nope.json"), "unassigned", problems) == (0, [])
        bad_vs = tmp_path / "bad_vs.json"
        bad_vs.write_text("{broken", encoding="utf-8")
        assert legacy_import.import_virtual_state(con, str(bad_vs), "unassigned", problems) == (0, [])
        no_ts_vs = tmp_path / "nots_vs.json"
        no_ts_vs.write_text(json.dumps({"virtual_soc": 50}), encoding="utf-8")
        assert legacy_import.import_virtual_state(con, str(no_ts_vs), "unassigned", problems) == (0, [])

        # audit: missing, blank line, corrupt JSON, bad `at`
        assert legacy_import.import_audit(con, str(tmp_path / "nope.jsonl"), problems) == (0, [])
        audit = tmp_path / "audit.jsonl"
        audit.write_text('\n{oops\n{"action":"x","at":"not-a-ts"}\n', encoding="utf-8")
        assert legacy_import.import_audit(con, str(audit), problems) == (2, [])

        # sync_state: missing & corrupt JSON
        assert legacy_import.import_sync_state(con, str(tmp_path / "nope_sync.json"), problems) == (0, [])
        bad_sync = tmp_path / "bad_sync.json"
        bad_sync.write_text("[", encoding="utf-8")
        assert legacy_import.import_sync_state(con, str(bad_sync), problems) == (0, [])

        # heartbeat & mute: corrupt JSONs and valid mute list
        bad_hb = tmp_path / "bad_hb.json"
        bad_hb.write_text("{bad", encoding="utf-8")
        bad_mute = tmp_path / "bad_mute.json"
        bad_mute.write_text("{bad", encoding="utf-8")
        assert legacy_import.import_heartbeat(con, str(bad_hb), str(bad_mute), problems) == (0, [])

        good_mute = tmp_path / "good_mute.json"
        good_mute.write_text(
            json.dumps({"muted": [{"key": "W000", "until": "2099-01-01T00:00:00+00:00"}]}), encoding="utf-8"
        )
        assert legacy_import.import_heartbeat(con, str(tmp_path / "no_hb.json"), str(good_mute), problems) == (
            1,
            ["W000"],
        )

        assert len(problems) >= 7, problems
    finally:
        con.close()


def test_legacy_import_missing_csv_raises_file_not_found(tmp_path):
    con = sqlite3.connect(":memory:")
    try:
        with pytest.raises(FileNotFoundError):
            legacy_import.import_history(con, str(tmp_path / "missing.csv"), "unassigned", [])
    finally:
        con.close()


# --- solar_history.py ----------------------------------------------------------


def test_solar_history_validation_and_parsing_edge_cases():
    assert sh._parse_utc(True) is None
    assert sh._parse_utc(float("nan")) is None
    assert sh._parse_utc("   ") is None
    assert sh._parse_utc("1700000000") == dt.datetime.fromtimestamp(1700000000, tz=dt.UTC)
    assert sh._parse_utc("1700000000000") == dt.datetime.fromtimestamp(1700000000, tz=dt.UTC)

    with pytest.raises(ValueError, match="invalid target_ts"):
        sh._require_utc("not-a-ts", "target_ts")

    assert sh.local_hour_to_utc("2026-06-15", 12).hour == 11
    with pytest.raises(ValueError, match="hour out of range"):
        sh.local_hour_to_utc(dt.date(2026, 6, 15), 24)

    with pytest.raises(ValueError, match="JSON object"):
        sh.rows_from_plane_capture(
            {
                "captured_at": "2026-06-15T00:00:00Z",
                "operating_day": "2026-06-15",
                "entry_id": "e",
                "hourly_wh_json": "[]",
            }
        )
    with pytest.raises(ValueError, match="non-finite"):
        sh.rows_from_plane_capture(
            {
                "captured_at": "2026-06-15T00:00:00Z",
                "operating_day": "2026-06-15",
                "entry_id": "e",
                "hourly_wh_json": {"10": "inf"},
            }
        )

    # rows_from_live_shadow skips empty/null curves and rejects non-dict/non-finite
    base = {"captured_at": "2026-06-15T00:00:00Z", "forecast_group_name": "ew"}
    assert sh.rows_from_live_shadow({**base, "forecast_solar_raw_curve_json": "{}"}) == []
    with pytest.raises(ValueError, match="JSON object"):
        sh.rows_from_live_shadow({**base, "forecast_solar_raw_curve_json": "[]"})
    with pytest.raises(ValueError, match="non-finite"):
        sh.rows_from_live_shadow({**base, "forecast_solar_raw_curve_json": {"2026-06-15T10:00:00+00:00": "nan"}})
    assert (
        sh.rows_from_live_shadow({**base, "forecast_solar_raw_curve_json": {"2026-06-15T10:00:00+00:00": None}}) == []
    )


# --- forecast_plane_probe.py ---------------------------------------------------


def test_forecast_plane_probe_report_and_main_dispatch(monkeypatch, capsys):
    monkeypatch.setattr(fpp, "_read", lambda _p: [])
    assert fpp.report() == "no scored days yet"

    monkeypatch.setattr(
        fpp,
        "_read",
        lambda _p: [
            {"label": "east", "bias_ratio": "", "mae_w": ""},
            {"label": "west", "bias_ratio": "1.1", "mae_w": "200"},
        ],
    )
    rep = fpp.report()
    assert "west: days=1 mean_bias_ratio=1.10 mean_mae_w=200" in rep
    assert "east:" not in rep

    monkeypatch.setattr(
        fpp,
        "capture",
        lambda day: [{"operating_day": day.isoformat(), "label": "ew", "forecast_kwh": 4.2}],
    )
    monkeypatch.setattr(
        fpp,
        "score_day",
        lambda day: [
            {"operating_day": day.isoformat(), "label": "ew", "forecast_kwh": 4.2, "actual_kwh": 4.0, "error_pct": 5.0}
        ],
    )

    assert fpp.main(["capture", "--day", "2026-06-15"]) == 0
    assert "captured 2026-06-15 ew 4.2 kWh" in capsys.readouterr().out
    assert fpp.main(["score", "--day", "2026-06-15"]) == 0
    assert "scored 2026-06-15 ew forecast=4.2 actual=4.0 err=5.0%" in capsys.readouterr().out
    assert fpp.main(["run"]) == 0
    out_run = capsys.readouterr().out
    assert "scored " in out_run and "captured " in out_run
    assert fpp.main(["report"]) == 0
    assert "west:" in capsys.readouterr().out


# --- forecast_live_shadow.py ---------------------------------------------------


def test_forecast_live_shadow_validation_and_dst_guard(monkeypatch):
    monkeypatch.delenv("HOME_LAT", raising=False)
    monkeypatch.delenv("HOME_LON", raising=False)
    monkeypatch.setattr(fls.lpc, "ha_get", lambda _env, _ep: {})
    with pytest.raises(ValueError, match="unavailable"):
        fls.forecast_coordinates({})

    monkeypatch.setenv("HOME_LAT", "bad")
    monkeypatch.setenv("HOME_LON", "0.0")
    with pytest.raises(ValueError, match="unavailable"):
        fls.forecast_coordinates({})

    monkeypatch.setenv("HOME_LAT", "999")
    monkeypatch.setenv("HOME_LON", "0.0")
    with pytest.raises(ValueError, match="invalid"):
        fls.forecast_coordinates({})

    with pytest.raises(ValueError, match="missing"):
        fls.parse_openmeteo({"hourly": {"time": [], "shortwave_radiation": []}}, dt.date(2026, 6, 15))

    with pytest.raises(ValueError, match="invalid Open-Meteo"):
        fls.parse_openmeteo(
            {"hourly": {"time": ["2026-06-15T03:00:00Z"], "shortwave_radiation": [-5.0]}},
            dt.date(2026, 6, 15),
        )

    # _get_json reads JSON cleanly from urlopen context manager
    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            self.close()

    monkeypatch.setattr(fls.urllib.request, "urlopen", lambda *_a, **_kw: _FakeResp(b'{"ok": true}'))
    assert fls._get_json("https://example.invalid") == {"ok": True}

    # Operating day 2026-10-24 spans the 2026-10-25 02:00 BST -> 01:00 GMT fallback (25 slots)
    monkeypatch.setattr(fls, "live_forecast_group", lambda: ("ew", {"entries": ["e1"]}))
    assert fls.fetch_forecast_solar_curve({}, dt.date(2026, 10, 24)) == {}
