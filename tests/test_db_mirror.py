#!/usr/bin/env python3
"""Tests for the P-64 stage 1 SQLite mirror (dual-write).

The mirror must be invisible when disabled, fail-soft when broken, and exact when
enabled. Those three properties are what make it safe to ship ahead of the reader
switch.

Converted from the script-style runner (TASK-42). The assertions are unchanged; what
changed is ownership of state. The old runner built one temp dir and one DB, then walked
through 23 checks in order, leaving `LUXPOWER_DB` and `LUXPOWER_DB_MIRROR` set for
whatever ran afterwards. Each case now builds its own DB and pins its own environment, so
a case can run alone and cannot inherit the previous case's rows or switches.
"""
import os
import sqlite3

import pytest

import luxpower_common as lpc
import luxpower_db as ldb
import luxpower_optimizer as opt  # noqa: F401  (the flat-write contract case drives it)

pytestmark = pytest.mark.usefixtures("isolated_state")

RECORD = {
    "timestamp": "2026-11-11T10:05:00+00:00", "execution_pass": "PASS_1_MORNING",
    "physical_soc": "62.0", "virtual_soc": "61.5", "solar_forecast_today_kwh": "4.2",
    "target_cutoff_soc": "37.0", "ac_charge_action": "ENABLED", "exportable_surplus_kwh": "1.1",
    "export_target_watts": "400", "arbitrage_viable": "True", "estimated_savings_gbp": "0.42",
    "status": "DRY_RUN_SUCCESS", "soc_drift_percent": "", "calibration_event": "False",
    "forecast_parser_version": "3", "anchor_soc": "62.0", "anchor_source": "physical",
    "solar_calibration_factor": "1.0", "calibration_days": "0", "feasible": "True",
}


@pytest.fixture
def mirror(tmp_path, monkeypatch):
    """A migrated DB with the mirror enabled and the environment pinned to it."""
    path = tmp_path / "luxpower.db"
    con = ldb.connect(str(path))
    ldb.ensure_schema(con)
    monkeypatch.setenv("LUXPOWER_DB", str(path))
    monkeypatch.setenv("LUXPOWER_DB_MIRROR", "1")
    monkeypatch.delenv("LUXPOWER_BANK_EPOCH", raising=False)
    yield con
    con.close()


# --- 1. disabled is a true no-op -------------------------------------------------

def test_the_mirror_is_disabled_by_default(tmp_path, monkeypatch):
    path = tmp_path / "should_not_appear.db"
    monkeypatch.setenv("LUXPOWER_DB", str(path))
    monkeypatch.delenv("LUXPOWER_DB_MIRROR", raising=False)
    assert lpc.db_mirror_enabled() is False, "disabled by default"
    assert lpc.db_mirror_history(RECORD) is False, "disabled mirror writes nothing"
    assert not os.path.exists(path), "disabled mirror creates no database file"


# --- 2. enabled writes the row ---------------------------------------------------

def test_an_enabled_mirror_writes_the_row(mirror):
    assert lpc.db_mirror_history(RECORD) is True, "enabled mirror reports success"
    row = mirror.execute("select operating_day, physical_soc, arbitrage_viable, target_cutoff_soc"
                         " from optimizer_history").fetchone()
    assert row[0] == "2026-11-11", f"row landed with a derived operating_day {row}"
    assert row[2] == 1, f"CSV booleans become 0/1 {row}"
    assert row[1] == 62.0 and row[3] == 37.0, f"numbers are stored as numbers {row}"


def test_replaying_the_same_run_does_not_duplicate(mirror):
    lpc.db_mirror_history(RECORD)
    lpc.db_mirror_history(RECORD)
    assert mirror.execute("select count(*) from optimizer_history").fetchone()[0] == 1, \
        "replaying the same run does not duplicate"


def test_a_second_run_of_the_same_pass_is_kept(mirror):
    lpc.db_mirror_history(RECORD)
    lpc.db_mirror_history(dict(RECORD, timestamp="2026-11-11T14:30:00+00:00"))
    assert mirror.execute("select count(*) from optimizer_history").fetchone()[0] == 2, \
        "a second run of the same pass is kept"
    assert mirror.execute("select count(*) from v_optimizer_latest").fetchone()[0] == 1, \
        "v_optimizer_latest returns one row per pass"


# --- 3. the other mirrors --------------------------------------------------------

def test_the_twin_and_trial_mirrors_link_to_the_run(mirror):
    lpc.db_mirror_history(RECORD)
    assert lpc.db_mirror_virtual_state(
        {"last_update": RECORD["timestamp"], "pass": "PASS_1_MORNING",
         "target_cutoff_soc": 37.0, "virtual_soc_1530": 62.4}) is True, \
        "virtual state mirrored"
    assert mirror.execute("select run_id from virtual_battery_state").fetchone()[0] is not None, \
        "virtual state links to the run"
    trial = {"operating_day": "2026-11-11", "logged_at": "2026-11-12T08:00:00+00:00",
             "expected_solar_kwh": "4.2", "actual_solar_kwh": "3.9", "floor_breach": "False",
             "forecast_ok": "True"}
    assert lpc.db_mirror_trial(trial) is True, "trial row mirrored"
    assert mirror.execute("select floor_breach, forecast_ok from trial_log").fetchone() == (0, 1), \
        "trial booleans become 0/1"


def test_the_sync_state_mirror_is_one_row_per_source(mirror):
    assert lpc.db_mirror_sync_state(
        {"consecutive_rejections": 0, "last_good_at": "2026-11-11T15:44:13+00:00",
         "last_good_soc": 9, "alert_sent": False}) is True, "sync state mirrored"
    assert mirror.execute("select count(*) from sync_state where source='luxpower_portal'"
                          ).fetchone()[0] == 1, "sync state is a single row keyed by source"


def test_the_heartbeat_and_mute_mirrors(mirror):
    assert lpc.db_mirror_heartbeat(
        {"known_fault": {"code": "W000", "open": True, "start": "2026-11-01 13:18:23",
                         "observed_at": "2026-11-11T14:54:11"}}) == 1, "heartbeat fault mirrored"
    assert lpc.db_mirror_mute(
        [{"key": "W000|Communication failure with battery",
          "muted_at": "2026-11-11T12:46:00+00:00"}]) is True, "mute list form mirrored"


def test_the_audit_mirror_keeps_the_shape_of_each_line(mirror):
    assert lpc.db_mirror_audit(
        {"action": "test_forced_discharge_write_collateral", "at": "2026-10-21T13:51:21+01:00",
         "inverter_sn": "2232005016", "changed": {"HOLD_TIME": ["a", "b"]}}) is True, \
        "audit shape without parameter is stored"
    assert mirror.execute("select extra_json from write_audit").fetchone()[0].find("changed") >= 0, \
        "audit keeps shape-specific keys"


# --- 4/5. fail-soft --------------------------------------------------------------

def test_a_wrong_schema_version_is_skipped_not_raised(tmp_path, monkeypatch):
    v1 = tmp_path / "v1.db"
    other = sqlite3.connect(str(v1))
    other.execute("create table optimizer_history (x integer)")
    other.commit()
    other.close()
    monkeypatch.setenv("LUXPOWER_DB", str(v1))
    monkeypatch.setenv("LUXPOWER_DB_MIRROR", "1")
    assert lpc.db_mirror_history(RECORD) is False, "wrong schema version is skipped, not raised"


def test_an_unopenable_database_is_skipped_not_raised(tmp_path, monkeypatch):
    monkeypatch.setenv("LUXPOWER_DB", str(tmp_path / "no" / "such" / "dir" / "x.db"))
    monkeypatch.setenv("LUXPOWER_DB_MIRROR", "1")
    assert lpc.db_mirror_history(RECORD) is False, "unopenable database is skipped, not raised"


# --- stage 4 contract: once the flat writes are off the DB is the only copy -------

def test_a_broken_db_with_flat_writes_off_raises(tmp_path, monkeypatch):
    # Losing the twin silently is the one thing the executor must never do: with no
    # flat file to fall back on, a dead DB has to be an exception.
    monkeypatch.setenv("LUXPOWER_DB", str(tmp_path / "missing-dir" / "luxpower.db"))
    monkeypatch.setenv("LUXPOWER_FLAT_WRITE", "0")
    raised = False
    try:
        opt.save_virtual_state({"last_update": "2026-11-11T12:00:00+00:00",
                                "pass": "PASS_1_MORNING"})
    except Exception:
        raised = True
    assert raised, "a broken DB with flat writes off raises instead of losing the twin"
