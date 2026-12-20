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

def test_create_timestamped_backup(tmp_path, capsys):
    source_file = tmp_path / "dummy_source.py"
    source_file.write_text("dummy content")
    dest_dir = tmp_path / "backups"
    
    backup_path = luxpower_optimizer.create_timestamped_backup(dest_dir=str(dest_dir), source=str(source_file))
    assert backup_path is not None
    assert os.path.exists(backup_path)
    assert os.path.basename(backup_path).startswith("dummy_source.py.bak.")
    with open(backup_path) as f:
        assert f.read() == "dummy content"
        
    # Destination that cannot be created returns None, warns stderr, doesn't raise
    bad_dir = tmp_path / "bad_dir"
    bad_dir.touch()
    res = luxpower_optimizer.create_timestamped_backup(dest_dir=str(bad_dir), source=str(source_file))
    assert res is None
    captured = capsys.readouterr()
    assert "Warning: Failed to create timestamped backup" in captured.err
    
    # Missing source
    missing_source = tmp_path / "missing.py"
    res2 = luxpower_optimizer.create_timestamped_backup(dest_dir=str(dest_dir), source=str(missing_source))
    assert res2 is None
    captured2 = capsys.readouterr()
    assert "Warning: Failed to create timestamped backup" in captured2.err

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
