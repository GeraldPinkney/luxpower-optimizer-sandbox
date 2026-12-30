#!/usr/bin/env python3
"""Tests for the P-64 SQLite store writes.

TASK-54/55: the store is the only store. There is no mirror switch and no flat-file
fallback, so the properties pinned here are the ones that replaced "invisible when
disabled, fail-soft when broken": a write either lands exactly, or it raises and
leaves the store untouched. A missing or unmigrated database is a deployment state,
not a licence to build a half-schema.

Converted from the script-style runner (TASK-42). The assertions are unchanged where
the behaviour is unchanged; what changed is ownership of state. The old runner built
one temp dir and one DB, then walked through 23 checks in order, leaving `LUXPOWER_DB`
and `LUXPOWER_DB_MIRROR` set for whatever ran afterwards. Each case now builds its own
DB and pins its own environment, so a case can run alone and cannot inherit the
previous case's rows or switches.
"""

import sqlite3

import pytest

from luxpower import common as lpc
from luxpower import db as ldb
from luxpower import optimizer as opt  # noqa: F401  (the flat-write contract case drives it)

pytestmark = pytest.mark.usefixtures("isolated_state")

RECORD = {
    "timestamp": "2026-11-11T10:05:00+00:00",
    "execution_pass": "PASS_1_MORNING",
    "physical_soc": "62.0",
    "virtual_soc": "61.5",
    "solar_forecast_today_kwh": "4.2",
    "target_cutoff_soc": "37.0",
    "ac_charge_action": "ENABLED",
    "exportable_surplus_kwh": "1.1",
    "export_target_watts": "400",
    "arbitrage_viable": "True",
    "estimated_savings_gbp": "0.42",
    "status": "DRY_RUN_SUCCESS",
    "soc_drift_percent": "",
    "calibration_event": "False",
    "forecast_parser_version": "3",
    "anchor_soc": "62.0",
    "anchor_source": "physical",
    "solar_calibration_factor": "1.0",
    "calibration_days": "0",
    "feasible": "True",
}


@pytest.fixture
def mirror(tmp_path, monkeypatch):
    """A migrated DB with the environment pinned to it."""
    path = tmp_path / "luxpower.db"
    con = ldb.connect(str(path))
    ldb.ensure_schema(con)
    monkeypatch.setenv("LUXPOWER_DB", str(path))
    monkeypatch.delenv("LUXPOWER_BANK_EPOCH", raising=False)
    yield con
    con.close()


# --- 1. a write never builds a store out of nothing ------------------------------


def test_a_write_to_a_missing_store_raises_and_builds_nothing(tmp_path, monkeypatch):
    # TASK-54: there is no switch to turn the store off, so the old "disabled by
    # default" case becomes the property that replaced it - a write to a store that
    # does not exist fails loudly and leaves no half-schema behind.
    path = tmp_path / "should_not_appear.db"
    monkeypatch.setenv("LUXPOWER_DB", str(path))
    with pytest.raises(RuntimeError) as exc:
        lpc.db_mirror_history(RECORD)
    assert "sqlite write failed" in str(exc.value), "a missing store fails the write instead of being skipped"
    con = sqlite3.connect(str(path))
    try:
        assert con.execute("select count(*) from sqlite_master").fetchone()[0] == 0, "a failed write creates no schema"
    finally:
        con.close()


# --- 2. a write lands the row ----------------------------------------------------


def test_an_enabled_mirror_writes_the_row(mirror):
    assert lpc.db_mirror_history(RECORD) is True, "enabled mirror reports success"
    row = mirror.execute(
        "select operating_day, physical_soc, arbitrage_viable, target_cutoff_soc from optimizer_history"
    ).fetchone()
    assert row[0] == "2026-11-11", f"row landed with a derived operating_day {row}"
    assert row[2] == 1, f"CSV booleans become 0/1 {row}"
    assert row[1] == 62.0 and row[3] == 37.0, f"numbers are stored as numbers {row}"


def test_replaying_the_same_run_does_not_duplicate(mirror):
    lpc.db_mirror_history(RECORD)
    lpc.db_mirror_history(RECORD)
    assert mirror.execute("select count(*) from optimizer_history").fetchone()[0] == 1, (
        "replaying the same run does not duplicate"
    )


def test_a_second_run_of_the_same_pass_is_kept(mirror):
    lpc.db_mirror_history(RECORD)
    lpc.db_mirror_history(dict(RECORD, timestamp="2026-11-11T14:30:00+00:00"))
    assert mirror.execute("select count(*) from optimizer_history").fetchone()[0] == 2, (
        "a second run of the same pass is kept"
    )
    assert mirror.execute("select count(*) from v_optimizer_latest").fetchone()[0] == 1, (
        "v_optimizer_latest returns one row per pass"
    )


# --- 3. the other mirrors --------------------------------------------------------


def test_the_twin_and_trial_mirrors_link_to_the_run(mirror):
    lpc.db_mirror_history(RECORD)
    assert (
        lpc.db_mirror_virtual_state(
            {
                "last_update": RECORD["timestamp"],
                "pass": "PASS_1_MORNING",
                "target_cutoff_soc": 37.0,
                "virtual_soc_1530": 62.4,
            }
        )
        is True
    ), "virtual state mirrored"
    assert mirror.execute("select run_id from virtual_battery_state").fetchone()[0] is not None, (
        "virtual state links to the run"
    )
    trial = {
        "operating_day": "2026-11-11",
        "logged_at": "2026-11-12T08:00:00+00:00",
        "expected_solar_kwh": "4.2",
        "actual_solar_kwh": "3.9",
        "floor_breach": "False",
        "forecast_ok": "True",
    }
    assert lpc.db_mirror_trial(trial) is True, "trial row mirrored"
    assert mirror.execute("select floor_breach, forecast_ok from trial_log").fetchone() == (0, 1), (
        "trial booleans become 0/1"
    )


def test_the_sync_state_mirror_is_one_row_per_source(mirror):
    assert (
        lpc.db_mirror_sync_state(
            {
                "consecutive_rejections": 0,
                "last_good_at": "2026-11-11T15:44:13+00:00",
                "last_good_soc": 9,
                "alert_sent": False,
            }
        )
        is True
    ), "sync state mirrored"
    assert mirror.execute("select count(*) from sync_state where source='luxpower_portal'").fetchone()[0] == 1, (
        "sync state is a single row keyed by source"
    )


def test_the_heartbeat_and_mute_mirrors(mirror):
    assert (
        lpc.db_mirror_heartbeat(
            {
                "known_fault": {
                    "code": "W000",
                    "open": True,
                    "start": "2026-11-01 13:18:23",
                    "observed_at": "2026-11-11T14:54:11",
                }
            }
        )
        == 1
    ), "heartbeat fault mirrored"
    assert (
        lpc.db_mirror_mute(
            [{"key": "W000|Communication failure with battery", "muted_at": "2026-11-11T12:46:00+00:00"}]
        )
        is True
    ), "mute list form mirrored"


def test_the_audit_mirror_keeps_the_shape_of_each_line(mirror):
    assert (
        lpc.db_mirror_audit(
            {
                "action": "test_forced_discharge_write_collateral",
                "at": "2026-10-21T13:51:21+01:00",
                "inverter_sn": "2232005016",
                "changed": {"HOLD_TIME": ["a", "b"]},
            }
        )
        is True
    ), "audit shape without parameter is stored"
    assert mirror.execute("select extra_json from write_audit").fetchone()[0].find("changed") >= 0, (
        "audit keeps shape-specific keys"
    )


# --- 4/5. a broken store fails the write -----------------------------------------


def test_a_wrong_schema_version_is_refused_not_written(tmp_path, monkeypatch):
    # TASK-54: the store is the only copy, so an unmigrated database can no longer be
    # skipped - the write raises, and the old table is left exactly as it was.
    v1 = tmp_path / "v1.db"
    other = sqlite3.connect(str(v1))
    other.execute("create table optimizer_history (x integer)")
    other.commit()
    other.close()
    monkeypatch.setenv("LUXPOWER_DB", str(v1))
    with pytest.raises(RuntimeError):
        lpc.db_mirror_history(RECORD)
    con = sqlite3.connect(str(v1))
    try:
        assert con.execute("select count(*) from optimizer_history").fetchone()[0] == 0, (
            "a wrong schema version is refused, not written into"
        )
    finally:
        con.close()


def test_an_unopenable_database_raises_instead_of_being_skipped(tmp_path, monkeypatch):
    monkeypatch.setenv("LUXPOWER_DB", str(tmp_path / "no" / "such" / "dir" / "x.db"))
    with pytest.raises(RuntimeError):
        lpc.db_mirror_history(RECORD)


# --- the store is the only copy ---------------------------------------------------


def test_a_dead_store_raises_instead_of_losing_the_state(tmp_path, monkeypatch):
    # Losing the twin silently is the one thing the executor must never do: with no
    # flat file to fall back on, a dead DB has to be an exception.
    monkeypatch.setenv("LUXPOWER_DB", str(tmp_path / "missing-dir" / "luxpower.db"))
    raised = False
    try:
        opt.save_virtual_state({"last_update": "2026-11-11T12:00:00+00:00", "pass": "PASS_1_MORNING"})
    except Exception:
        raised = True
    assert raised, "a dead store raises instead of losing the twin"


# --- whole-set writes: a state row and a mute row share one table ------------------


def test_a_recovered_condition_is_dropped_from_the_state(mirror):
    """check() does `del state[key]` on recovery, so save_state must persist the absence.

    While the store only had an upsert, the recovered key survived and every later run
    announced the same recovery again - the watchdog could not re-alert after recovery.
    """
    lpc.db_mirror_heartbeat({"pass_missing": "2026-11-12T18:05:13+00:00", "jobs_paused": "2026-11-12T12:00:00+00:00"})
    assert sorted(ldb.heartbeat_state()) == ["jobs_paused", "pass_missing"], "both conditions are stored"
    lpc.db_mirror_heartbeat({"jobs_paused": "2026-11-12T12:00:00+00:00"})
    assert sorted(ldb.heartbeat_state()) == ["jobs_paused"], "a recovered condition is dropped, not left behind"


def test_a_state_replace_leaves_the_mutes_alone(mirror):
    ldb.write("mute", [{"key": "W004|Mains failure", "muted_at": "2026-11-10T12:00:00+00:00"}])
    lpc.db_mirror_heartbeat({"pass_missing": "2026-11-12T18:05:13+00:00"})
    assert ldb.mutes() == [{"key": "W004|Mains failure", "muted_at": "2026-11-10T12:00:00+00:00"}], (
        "replacing the heartbeat state does not drop a mute"
    )
    assert sorted(ldb.heartbeat_state()) == ["pass_missing"], "the state is not polluted by the mute"


def test_a_mute_replace_leaves_the_state_alone(mirror):
    lpc.db_mirror_heartbeat({"pass_missing": "2026-11-12T18:05:13+00:00"})
    ldb.write("mute", [])
    assert ldb.mutes() == [], "the empty mute list drops the mute"
    assert sorted(ldb.heartbeat_state()) == ["pass_missing"], "dropping a mute does not drop the state"


def test_mutes_reads_past_a_scalar_state_row(mirror):
    """A heartbeat-state row stores a scalar timestamp, not an object."""
    lpc.db_mirror_heartbeat({"soc_stale": "2026-11-11T19:59:11"})
    try:
        got = ldb.mutes()
    except AttributeError as exc:  # the defect this case pins
        pytest.fail(f"mutes() raised on a scalar state row: {exc}")
    assert got == [], "a scalar state row is not a mute"


def test_a_record_with_only_its_key_columns_is_accepted(mirror):
    """No non-key column means no column to update; the statement must still parse."""
    try:
        ldb.upsert_phase2_row(
            mirror, "luxpower_shadow_score", {"computed_at": "2026-11-01T00:00:00+00:00", "operating_day": "2026-11-01"}
        )
    except Exception as exc:  # the defect this case pins
        pytest.fail(f"a key-only record failed to write: {exc}")
    mirror.commit()  # the readers open their own connection
    rows = ldb.phase2_rows("luxpower_shadow_score")
    assert [r["operating_day"] for r in rows] == ["2026-11-01"], "a key-only record still lands its key"


def test_soc_history_upsert_updates_in_place(mirror):
    first = {
        "timestamp": "2026-11-19T12:00:00+00:00",
        "sample_source": "ha_sync",
        "operating_day": "2026-11-19",
        "inverter_sn": "2232005016",
        "physical_soc": 20.0,
        "is_held": 1,
        "fresh_seconds": None,
        "data_quality": "BMS_DOWN",
    }
    second = {
        "timestamp": "2026-11-19T12:00:00+00:00",
        "sample_source": "ha_sync",
        "operating_day": "2026-11-19",
        "inverter_sn": "2232005016",
        "physical_soc": 24.5,
        "is_held": 0,
        "fresh_seconds": 120,
        "data_quality": "OK",
    }
    assert ldb.write("soc_history", [first]) is True
    assert ldb.write("soc_history", [second]) is True
    rows = mirror.execute(
        "select timestamp, sample_source, operating_day, inverter_sn, bank_epoch, "
        "physical_soc, is_held, fresh_seconds, data_quality from soc_history"
    ).fetchall()
    assert rows == [
        (
            "2026-11-19T12:00:00+00:00",
            "ha_sync",
            "2026-11-19",
            "2232005016",
            "unassigned",
            24.5,
            0,
            120,
            "OK",
        )
    ]


def test_soc_history_empty_and_invalid_rows(mirror):
    assert ldb.upsert_soc_history_rows(mirror, []) == 0
    assert mirror.execute("select count(*) from soc_history").fetchone()[0] == 0
    with pytest.raises(RuntimeError):
        ldb.write("soc_history", [{"timestamp": "2026-11-19T12:00:00+00:00", "operating_day": "bad"}])


# --- atomic heartbeat/mute replacement (#60) --------------------------------------


def _heartbeat_table_snapshot(con):
    return con.execute(
        "select condition_key, alerted_at, resolved_at, meta_json from heartbeat_alert_state order by condition_key"
    ).fetchall()


def test_failed_heartbeat_typeerror_leaves_table_unchanged(mirror):
    lpc.db_mirror_heartbeat({"pass_missing": "2026-11-12T18:05:13+00:00"})
    ldb.write("mute", [{"key": "W004|Mains failure", "muted_at": "2026-11-10T12:00:00+00:00"}])
    before = _heartbeat_table_snapshot(mirror)

    with pytest.raises(TypeError):
        ldb.write("heartbeat", {"new_key": {"unserializable"}})

    assert _heartbeat_table_snapshot(mirror) == before
    assert ldb.heartbeat_state() == {"pass_missing": "2026-11-12T18:05:13+00:00"}


def test_failed_heartbeat_sqlite_error_leaves_table_unchanged(mirror, monkeypatch):
    from luxpower.store import writers as _writers

    lpc.db_mirror_heartbeat({"pass_missing": "2026-11-12T18:05:13+00:00"})
    before = _heartbeat_table_snapshot(mirror)

    def _boom(_con, _state):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(_writers, "upsert_heartbeat", _boom)
    with pytest.raises(RuntimeError):
        ldb.write("heartbeat", {"new_key": "2026-11-12T19:00:00+00:00"})

    assert _heartbeat_table_snapshot(mirror) == before
    assert ldb.heartbeat_state() == {"pass_missing": "2026-11-12T18:05:13+00:00"}


def test_failed_mute_sqlite_error_leaves_table_unchanged(mirror, monkeypatch):
    from luxpower.store import writers as _writers

    lpc.db_mirror_heartbeat({"pass_missing": "2026-11-12T18:05:13+00:00"})
    ldb.write("mute", [{"key": "W004|Mains failure", "muted_at": "2026-11-10T12:00:00+00:00"}])
    before = _heartbeat_table_snapshot(mirror)

    def _boom(_con, _mutes):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(_writers, "upsert_mute", _boom)
    with pytest.raises(RuntimeError):
        ldb.write("mute", [{"key": "W005|Other", "muted_at": "2026-11-11T12:00:00+00:00"}])

    assert _heartbeat_table_snapshot(mirror) == before
    assert ldb.mutes() == [{"key": "W004|Mains failure", "muted_at": "2026-11-10T12:00:00+00:00"}]
    assert ldb.heartbeat_state() == {"pass_missing": "2026-11-12T18:05:13+00:00"}


def test_write_against_undermigrated_v7_store_surfaces_column_and_remediation(tmp_path, monkeypatch):
    """#197: write() must surface the SQLite cause and migrate hint on schema drift."""
    from pathlib import Path

    path = tmp_path / "v7.db"
    con = ldb.connect(str(path))
    try:
        con.executescript(Path(ldb.SCHEMA_PATH).read_text(encoding="utf-8"))
        con.executescript(Path(ldb.PHASE2_SCHEMA_PATH).read_text(encoding="utf-8"))
        ldb.migrate_v4(con)
        ldb.migrate_v5(con)
        ldb.migrate_v6(con)
        ldb.migrate_v7(con)
        con.execute("pragma user_version = 7")
        con.commit()
    finally:
        con.close()

    monkeypatch.setenv("LUXPOWER_DB", str(path))
    payload = {
        "operating_day": "2026-12-01",
        "logged_at": "2026-12-02T08:00:00+00:00",
        "expected_bill_delta_gbp": 1.23,
    }
    with pytest.raises(RuntimeError) as exc_info:
        ldb.write("trial", payload)
    msg = str(exc_info.value)
    assert "expected_bill_delta_gbp" in msg
    assert f"schema v7, expected v{ldb.SCHEMA_VERSION}" in msg
    assert "python3 -m luxpower.db migrate" in msg

    check = ldb.connect_readonly(str(path))
    try:
        assert check.execute("select count(*) from trial_log").fetchone()[0] == 0
    finally:
        check.close()
