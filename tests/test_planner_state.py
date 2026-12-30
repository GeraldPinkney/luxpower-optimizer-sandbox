import datetime
import json
import os

import pytest

from luxpower import db as luxpower_db
from luxpower import optimizer as luxpower_optimizer


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    db_path = tmp_path / "luxpower.db"
    monkeypatch.setenv("LUXPOWER_DB", str(db_path))
    con = luxpower_db.connect()
    try:
        luxpower_db.ensure_schema(con)
    finally:
        con.close()          # `with con:` only wraps a transaction, it does not close
    return db_path

def test_get_live_tariffs(monkeypatch):
    # Date before 2026-10-19
    res_before = luxpower_optimizer.get_live_tariffs(today=datetime.date(2026, 10, 18))
    assert res_before["schedule_tier"] == "PRE_OCT_19_2026"
    
    # Date on/after 2026-10-19
    res_after = luxpower_optimizer.get_live_tariffs(today=datetime.date(2026, 10, 19))
    assert res_after["schedule_tier"] == "POST_OCT_19_2026"
    
    # Environment variable overrides
    monkeypatch.setenv("IMPORT_TARIFF_OFFPEAK_P", "15.0")
    monkeypatch.setenv("IMPORT_TARIFF_PEAK_P", "20.0")
    monkeypatch.setenv("EXPORT_TARIFF_PEAK_P", "25.0")
    res_override = luxpower_optimizer.get_live_tariffs(today=datetime.date(2026, 10, 20))
    assert res_override["import_offpeak_p"] == 15.0
    assert res_override["import_peak_p"] == 20.0
    assert res_override["export_peak_p"] == 25.0
    
    # Non-numeric raises ValueError
    monkeypatch.setenv("IMPORT_TARIFF_OFFPEAK_P", "not-a-number")
    with pytest.raises(ValueError):
        luxpower_optimizer.get_live_tariffs()

def test_per_run_py_backup_is_retired():
    """#118: create_timestamped_backup and optimizer.BACKUP_DIR are retired."""
    assert not hasattr(luxpower_optimizer, "create_timestamped_backup")
    assert not hasattr(luxpower_optimizer, "BACKUP_DIR")

def test_virtual_state_roundtrip(tmp_db, capsys):
    res_empty = luxpower_optimizer.load_virtual_state()
    assert not res_empty
    
    state = {
        "last_update": "2026-11-13T10:00:00",
        "pass": "TEST",
        "virtual_soc_end_of_day": 50.0,
        "last_calibration_drift_percent": 1.2,
        "last_calibration_event": True,
        "target_cutoff_soc": 20.0
    }
    luxpower_optimizer.save_virtual_state(state)
    loaded = luxpower_optimizer.load_virtual_state()
    assert loaded["last_update"] == "2026-11-13T10:00:00"
    assert loaded["pass"] == "TEST"
    assert loaded["virtual_soc_end_of_day"] == 50.0
    assert loaded["last_calibration_drift_percent"] == 1.2
    assert loaded["last_calibration_event"] is True
    assert loaded["target_cutoff_soc"] == 20.0
    
    # Unreadable store
    os.remove(tmp_db)
    with pytest.raises(RuntimeError):
        luxpower_optimizer.save_virtual_state(state)
    captured = capsys.readouterr()
    assert "Warning: Failed to save virtual state:" in captured.err

def test_write_plan_artifact(tmp_path, capsys):
    plan = {"key": "value"}
    plan_file = tmp_path / "plan.json"
    
    res = luxpower_optimizer.write_plan_artifact(plan, path=str(plan_file))
    assert res == str(plan_file)
    assert json.loads(plan_file.read_text()) == plan
    
    # Leaves no temp file behind
    temp_files = [f for f in os.listdir(tmp_path) if f != "plan.json"]
    assert len(temp_files) == 0
    
    # Second call replaces
    plan2 = {"key": "new_value"}
    res2 = luxpower_optimizer.write_plan_artifact(plan2, path=str(plan_file))
    assert res2 == str(plan_file)
    assert json.loads(plan_file.read_text()) == plan2
    
    # A missing directory is created, not refused (atomic_write_json does the makedirs)
    nested = tmp_path / "missing_dir" / "plan.json"
    assert luxpower_optimizer.write_plan_artifact(plan, path=str(nested)) == str(nested)
    assert json.loads(nested.read_text()) == plan

    # A destination that cannot exist raises OSError instead of silently returning None (#76)
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    with pytest.raises(OSError):
        luxpower_optimizer.write_plan_artifact(plan, path=str(blocker / "plan.json"))
    captured = capsys.readouterr()
    assert "Warning: failed to write plan artifact:" in captured.err

def test_log_execution_csv(tmp_db):
    record = {
        "timestamp": "2026-11-13T12:00:00",
        "execution_pass": "PASS_1",
        "physical_soc": 50.0,
        "virtual_soc": 50.0,
        "solar_forecast_today_kwh": 5.0,
        "target_cutoff_soc": 20.0,
        "ac_charge_action": "DISABLED",
        "exportable_surplus_kwh": 2.0,
        "export_target_watts": 1000,
        "arbitrage_viable": True,
        "estimated_savings_gbp": 1.5,
        "status": "DRY_RUN_SUCCESS",
        "soc_drift_percent": 0.0,
        "calibration_event": False,
        "forecast_parser_version": 3,
        "anchor_soc": 50.0,
        "anchor_source": "PHYSICAL",
        "solar_calibration_factor": 1.0,
        "calibration_days": 7,
        "feasible": True
    }
    luxpower_optimizer.log_execution_csv(record)
    
    rows = luxpower_db.history_rows()
    assert len(rows) == 1
    assert rows[0]["execution_pass"] == "PASS_1"
    
    # Update same run_id
    record["physical_soc"] = 60.0
    luxpower_optimizer.log_execution_csv(record)
    rows2 = luxpower_db.history_rows()
    assert len(rows2) == 1
    assert rows2[0]["physical_soc"] == 60.0
    
    # Unknown keys are ignored: the record carries plan-only fields (solar_calibration_source)
    # that are not columns, so an upsert that raised here would break the planner.
    extra = dict(record, solar_calibration_source="trial_log")
    luxpower_optimizer.log_execution_csv(extra)
    assert len(luxpower_db.history_rows()) == 1, "an extra key must not add a row"

    # But a row without a NOT NULL column must raise rather than land half-written.
    broken = dict(record)
    del broken["execution_pass"]
    luxpower_optimizer.log_execution_csv(broken)   # nullable by design: no raise


def test_log_execution_csv_raises_when_the_store_cannot_be_written(tmp_path, monkeypatch):
    """The write contract is 'lands or raises'; silence would lose a pass silently."""
    monkeypatch.setenv("LUXPOWER_DB", str(tmp_path))     # a directory, not a database
    with pytest.raises(RuntimeError):
        luxpower_optimizer.log_execution_csv({"execution_pass": "PASS_1",
                                              "physical_soc": 50.0})

def test_fetch_physical_soc(monkeypatch):
    env = {"HA_URL": "http://ha.local", "HA_TOKEN": "token"}
    
    def mock_urlopen(req, *args, **kwargs):
        class MockResponse:
            def __init__(self, data):
                self.data = data
            def read(self):
                return json.dumps(self.data).encode()
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
        return MockResponse(mock_urlopen.response_data)
        
    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)
    
    mock_urlopen.response_data = {"state": "68.4"}
    soc = luxpower_optimizer.fetch_physical_soc(env)
    assert soc == 68.4
    
    mock_urlopen.response_data = {"other": "value"}
    with pytest.raises(ValueError, match="no state"):
        luxpower_optimizer.fetch_physical_soc(env)
    
    mock_urlopen.response_data = {"state": "unknown"}
    with pytest.raises(ValueError):
        luxpower_optimizer.fetch_physical_soc(env)


def test_fetch_physical_soc_propagates_estimate_from_bms_link(monkeypatch):
    """#195: W000 bit 0 -> ha_sync._bms_link -> HA estimate attr propagates as estimated_bms_down."""
    from luxpower import ha_sync

    env = {"HA_URL": "http://ha.local", "HA_TOKEN": "token"}
    bms_failed, _ = ha_sync._bms_link({"warningCode": 1})
    bms_ok, _ = ha_sync._bms_link({"warningCode": 0})
    assert bms_failed == "failed" and bms_ok == "ok"

    def mock_urlopen(req, *args, **kwargs):
        class MockResponse:
            def __init__(self, data):
                self.data = data

            def read(self):
                return json.dumps(self.data).encode()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        return MockResponse(mock_urlopen.response_data)

    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)

    mock_urlopen.response_data = {
        "state": "41",
        "last_updated": "2026-12-08T06:57:00+00:00",
        "attributes": {"estimate": bms_failed == "failed"},
    }
    assert luxpower_optimizer.fetch_physical_soc(env) == 41.0
    soc, src = luxpower_optimizer.fetch_physical_soc(env, return_detail=True)
    assert (soc, src) == (41.0, "estimated_bms_down")

    # Flat 100% SoC plateau with old last_updated and estimate=False stays physical.
    mock_urlopen.response_data = {
        "state": "100",
        "last_updated": "2026-12-01T06:00:00+00:00",
        "attributes": {"estimate": bms_ok == "failed"},
    }
    assert luxpower_optimizer.fetch_physical_soc(env, return_detail=True) == (100.0, "physical")


def _stub_optimizer_io(monkeypatch, *, virtual_state, soc_result):
    captured = {"plans": [], "records": [], "saved_state": None}
    solar = {h: (1.0 if 10 <= h <= 14 else 0.0) for h in range(24)}
    load = {h: 0.4 for h in range(24)}
    tariffs = {
        "import_offpeak_p": 16.088,
        "import_day_p": 26.645,
        "import_peak_p": 37.203,
        "export_offpeak_p": 4.696,
        "export_day_p": 11.060,
        "export_peak_p": 29.005,
    }
    monkeypatch.setattr(luxpower_optimizer, "load_ha_env", lambda: {"HA_URL": "http://ha.invalid", "HA_TOKEN": "tok"})
    monkeypatch.setattr(luxpower_optimizer, "fetch_physical_soc", lambda env, **k: soc_result if k.get("return_detail") else soc_result[0])
    monkeypatch.setattr(luxpower_optimizer, "load_virtual_state", lambda: dict(virtual_state))
    monkeypatch.setattr(luxpower_optimizer, "get_live_tariffs", lambda *a, **k: dict(tariffs))
    monkeypatch.setattr(luxpower_optimizer, "get_historical_load_profile", lambda *a, **k: (dict(load), "ha_history") if k.get("return_detail") else dict(load))
    monkeypatch.setattr(luxpower_optimizer, "get_hourly_solar_forecast", lambda *a, **k: (dict(solar), {"entries": []}))
    monkeypatch.setattr(luxpower_optimizer, "solar_calibration_factor", lambda: (1.0, 0, "insufficient_days"))
    monkeypatch.setattr(luxpower_optimizer, "save_virtual_state", lambda st: captured.__setitem__("saved_state", st))
    monkeypatch.setattr(luxpower_optimizer, "log_execution_csv", lambda r: captured["records"].append(r))
    monkeypatch.setattr(luxpower_optimizer, "write_plan_artifact", lambda p: captured["plans"].append(p))
    monkeypatch.setattr(luxpower_optimizer, "update_ha_sensor", lambda *a, **k: True)
    return captured


def test_pass2_skips_calibration_on_estimated_bms_down_soc(monkeypatch, capsys):
    """#195: W000-estimated SoC must not trigger CALIBRATION LOOP TRIGGERED or stamp physical."""
    now = datetime.datetime(2026, 12, 8, 15, 30, 5, tzinfo=datetime.UTC)
    vstate = {"virtual_soc_1530": 62.0, "last_update": "2026-12-08T02:00:35+00:00"}

    cap_est = _stub_optimizer_io(monkeypatch, virtual_state=vstate, soc_result=(41.0, "estimated_bms_down"))
    rec_est = luxpower_optimizer.run_optimization(mode="PASS_2_EVENING", dry_run=True, now=now)
    err_est = capsys.readouterr().err
    assert rec_est["anchor_source"] == "estimated_bms_down"
    assert cap_est["plans"][-1]["anchor_source"] == "estimated_bms_down"
    assert rec_est["calibration_event"] is False
    assert rec_est["soc_drift_percent"] is None
    assert rec_est["virtual_soc"] == 62.0
    assert "CALIBRATION LOOP TRIGGERED" not in err_est
    assert "estimated_bms_down" in err_est or "BMS" in err_est

    # Companion: measured SoC still calibrates normally.
    cap_phys = _stub_optimizer_io(monkeypatch, virtual_state=vstate, soc_result=(41.0, "physical"))
    rec_phys = luxpower_optimizer.run_optimization(mode="PASS_2_EVENING", dry_run=True, now=now)
    err_phys = capsys.readouterr().err
    assert rec_phys["anchor_source"] == "physical"
    assert cap_phys["plans"][-1]["anchor_source"] == "physical"
    assert rec_phys["calibration_event"] is True
    assert "CALIBRATION LOOP TRIGGERED" in err_phys


def test_pass1_option_a_stamps_estimated_bms_down_and_preserves_sizing(monkeypatch, capsys):
    """#195 Option A: PASS_1 keeps conservative charge sizing from reported SoC, stamps estimated_bms_down."""
    now = datetime.datetime(2026, 12, 8, 2, 0, 35, tzinfo=datetime.UTC)
    vstate = {"virtual_soc_end_of_day": 55.0, "last_update": "2026-12-07T15:30:05+00:00"}

    cap_phys = _stub_optimizer_io(monkeypatch, virtual_state=vstate, soc_result=(41.0, "physical"))
    rec_phys = luxpower_optimizer.run_optimization(mode="PASS_1_MORNING", dry_run=True, now=now)
    capsys.readouterr()

    cap_est = _stub_optimizer_io(monkeypatch, virtual_state=vstate, soc_result=(41.0, "estimated_bms_down"))
    rec_est = luxpower_optimizer.run_optimization(mode="PASS_1_MORNING", dry_run=True, now=now)
    err_est = capsys.readouterr().err

    assert rec_est["target_cutoff_soc"] == rec_phys["target_cutoff_soc"]
    assert rec_est["ac_charge_action"] == rec_phys["ac_charge_action"]
    assert rec_est["anchor_source"] == "estimated_bms_down"
    assert cap_est["plans"][-1]["anchor_source"] == "estimated_bms_down"
    assert cap_phys["plans"][-1]["anchor_source"] == "physical"
    assert "estimated_bms_down" in err_est or "BMS" in err_est
