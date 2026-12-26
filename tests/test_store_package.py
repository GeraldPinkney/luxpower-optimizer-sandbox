"""Unit tests for the modular luxpower.store package and db.py facade (Issue #12)."""

from __future__ import annotations

import pathlib
import sqlite3

import pytest

from luxpower import db as ldb
from luxpower.store import (
    connection,
    legacy_import,
    migrations,
    queries,
    writers,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_store_submodules_expose_expected_public_apis():
    assert hasattr(connection, "db_path")
    assert hasattr(connection, "connect")
    assert hasattr(connection, "connect_readonly")
    assert hasattr(connection, "backup_db")
    assert hasattr(migrations, "schema_version")
    assert hasattr(migrations, "ensure_schema")
    assert hasattr(migrations, "migrate_v4")
    assert hasattr(migrations, "migrate_v5")
    assert hasattr(migrations, "migrate_v6")
    assert hasattr(migrations, "migrate_v7")
    assert hasattr(migrations, "migrate_v8")
    assert hasattr(writers, "upsert_history")
    assert hasattr(writers, "mirror")
    assert hasattr(writers, "write")
    assert hasattr(writers, "record_job_run")
    assert hasattr(queries, "history_rows")
    assert hasattr(queries, "recent_job_runs")
    assert hasattr(legacy_import, "import_all")
    assert hasattr(legacy_import, "parity")


def test_connect_readonly_enforces_ro_handles_spaces_and_does_not_autocreate(tmp_path):
    missing = tmp_path / "dir with spaces" / "absent.db"
    with pytest.raises(sqlite3.OperationalError):
        connection.connect_readonly(str(missing))
    assert not missing.exists()

    spaced_dir = tmp_path / "dir with spaces"
    spaced_dir.mkdir()
    db_file = spaced_dir / "luxpower.db"
    con = connection.connect(str(db_file))
    try:
        migrations.ensure_schema(con)
    finally:
        con.close()

    ro = connection.connect_readonly(str(db_file))
    try:
        assert migrations.schema_version(ro) == migrations.SCHEMA_VERSION
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("create table should_fail (x int)")
    finally:
        ro.close()


def test_connect_closes_handle_cleanly_on_non_database_file(tmp_path):
    not_a_db = tmp_path / "corrupt.db"
    not_a_db.write_bytes(b"definitely not a sqlite database header")

    with pytest.raises(sqlite3.DatabaseError):
        connection.connect(str(not_a_db))


def test_db_py_is_a_clean_facade_preserving_public_symbols():
    db_lines = (REPO_ROOT / "src" / "luxpower" / "db.py").read_text(encoding="utf-8").splitlines()
    assert len(db_lines) < 250, f"expected thin facade in db.py, got {len(db_lines)} lines"

    expected_exports = (
        "SCHEMA_VERSION",
        "MIN_SCHEMA_VERSION",
        "SCHEMA_PATH",
        "PHASE2_SCHEMA_PATH",
        "SCHEMA_V4_PATH",
        "SCHEMA_V5_PATH",
        "SCHEMA_V6_PATH",
        "SCHEMA_V7_PATH",
        "SCHEMA_V8_PATH",
        "DEFAULT_DB",
        "db_path",
        "warn_once",
        "connect",
        "connect_readonly",
        "schema_version",
        "migrate_v4",
        "migrate_v5",
        "migrate_v6",
        "migrate_v7",
        "migrate_v8",
        "ensure_schema",
        "upsert_history",
        "upsert_virtual_state",
        "upsert_trial",
        "upsert_sync_state",
        "upsert_heartbeat",
        "replace_heartbeat",
        "upsert_mute",
        "replace_mutes",
        "insert_audit",
        "upsert_post_analysis",
        "insert_job_run",
        "record_job_run",
        "prune_job_runs",
        "mirror",
        "write",
        "history_rows",
        "reserve_by_day",
        "trial_rows",
        "trial_grading_rows",
        "virtual_state",
        "sync_state",
        "heartbeat_state",
        "mutes",
        "forecast_curve",
        "yield_day",
        "post_analysis_rows",
        "recent_job_runs",
        "import_all",
        "parity",
        "backup_db",
    )
    missing = [name for name in expected_exports if not hasattr(ldb, name)]
    assert missing == [], f"db.py facade missing exports: {missing}"


def test_roundtrip_via_store_package_and_db_facade(tmp_path):
    db_file = str(tmp_path / "store.db")
    con = connection.connect(db_file)
    try:
        migrations.ensure_schema(con)
    finally:
        con.close()

    assert writers.write(
        "sync_state",
        {"consecutive_rejections": 0, "last_good_soc": 72.5, "alert_sent": False},
        path=db_file,
    )
    assert queries.sync_state(db_file)["last_good_soc"] == 72.5
    assert ldb.sync_state(db_file)["last_good_soc"] == 72.5


# --- Issue #17: store/migrations.py guard & pre-v2 fallback coverage ------------

def test_migrations_reject_future_schema_and_missing_sql_files(tmp_path):
    db_file = str(tmp_path / "future.db")
    con = connection.connect(db_file)
    try:
        migrations.ensure_schema(con)
        con.execute(f"pragma user_version = {migrations.SCHEMA_VERSION + 1}")
        con.commit()

        with pytest.raises(RuntimeError, match="database is schema v"):
            migrations.migrate_v4(con)
        with pytest.raises(RuntimeError, match="database is schema v"):
            migrations.migrate_v5(con)
        with pytest.raises(RuntimeError, match="database is schema v"):
            migrations.migrate_v6(con)
        with pytest.raises(RuntimeError, match="database is schema v"):
            migrations.migrate_v7(con)
        with pytest.raises(RuntimeError, match="database is schema v"):
            migrations.migrate_v8(con)

        # Reset to current version and verify missing schema SQL files fail loudly
        con.execute(f"pragma user_version = {migrations.SCHEMA_VERSION}")
        con.commit()
        with pytest.raises(RuntimeError, match="missing schema file"):
            migrations.migrate_v4(con, schema_v4_path=str(tmp_path / "absent_v4.sql"))
        with pytest.raises(RuntimeError, match="missing schema file"):
            migrations.migrate_v6(con, schema_v6_path=str(tmp_path / "absent_v6.sql"))
        with pytest.raises(RuntimeError, match="missing schema file"):
            migrations.migrate_v7(con, schema_v7_path=str(tmp_path / "absent_v7.sql"))
        with pytest.raises(RuntimeError, match="missing schema file"):
            migrations.migrate_v8(con, schema_v8_path=str(tmp_path / "absent_v8.sql"))
    finally:
        con.close()


def test_migrations_tolerate_pre_v2_db_without_schema_migration_table(tmp_path):
    db_file = str(tmp_path / "prev2.db")
    con = sqlite3.connect(db_file)
    try:
        # Minimal base tables without schema_migration table and user_version=1
        con.executescript(
            """
            pragma user_version = 1;
            create table optimizer_history (id integer primary key, operating_day text);
            create table trial_log (operating_day text primary key);
            create table post_analysis (day text primary key);
            """
        )
        # Empty v4 SQL avoids view dependencies while testing the pragma + missing schema_migration path
        empty_v4 = tmp_path / "empty_v4.sql"
        empty_v4.write_text("-- noop\n", encoding="utf-8")

        assert migrations.migrate_v4(con, schema_v4_path=str(empty_v4)) == 1
        assert migrations.schema_version(con) == 4

        assert migrations.migrate_v5(con) == 1
        assert migrations.schema_version(con) == 5

        assert migrations.migrate_v6(con) == 1
        assert migrations.schema_version(con) == 6
    finally:
        con.close()


# --- Wave 3A: Store Hygiene (#78, #79, #80, #115, #116, #117) -------------------

def test_query_on_missing_db_raises_without_creating_file(tmp_path):
    """#78: read queries must open read-only and never leave a 0-byte file on disk."""
    missing = tmp_path / "never_created.db"
    for fn in (ldb.history_rows, ldb.post_analysis_rows, ldb.reserve_by_day):
        with pytest.raises((FileNotFoundError, sqlite3.OperationalError)):
            fn(str(missing))
        assert not missing.exists(), f"{fn.__name__} created {missing}"


def test_post_analysis_rows_is_readonly_and_handles_missing_table(tmp_path):
    """#78: post_analysis_rows works read-only and tolerates pre-v4 DB without DDL."""
    # Pre-v4 DB (v2): no post_analysis table; must return [] without creating the table.
    v2_path = tmp_path / "v2_only.db"
    con = sqlite3.connect(str(v2_path))
    try:
        con.executescript(pathlib.Path(ldb.SCHEMA_PATH).read_text(encoding="utf-8"))
        con.execute("pragma user_version = 2")
        con.commit()
    finally:
        con.close()

    assert ldb.post_analysis_rows(str(v2_path)) == []
    ro = connection.connect_readonly(str(v2_path))
    try:
        has_tbl = ro.execute(
            "select 1 from sqlite_master where type='table' and name='post_analysis'"
        ).fetchone()
        assert has_tbl is None, "post_analysis_rows must not create post_analysis on read"
    finally:
        ro.close()

    # Current migrated DB: insert a row, then verify read succeeds on a read-only file.
    v_cur = tmp_path / "current.db"
    con = connection.connect(str(v_cur))
    try:
        migrations.ensure_schema(con)
    finally:
        con.close()
    ldb.upsert_post_analysis({"day": "2026-11-20", "data_quality": "MEASURED"}, db_path=str(v_cur))
    v_cur.chmod(0o444)
    try:
        rows = ldb.post_analysis_rows(str(v_cur))
        assert len(rows) == 1 and rows[0]["day"] == "2026-11-20"
    finally:
        v_cur.chmod(0o644)


def test_upsert_post_analysis_guards_missing_and_underversioned_store(tmp_path):
    """#78: upsert_post_analysis must not create a 1-table user_version=0 DB."""
    missing = tmp_path / "absent_pa.db"
    with pytest.raises(FileNotFoundError):
        ldb.upsert_post_analysis({"day": "2026-11-20"}, db_path=str(missing))
    assert not missing.exists()

    # Existing empty v0 store: must raise RuntimeError with migrate hint and create no table.
    v0 = tmp_path / "empty_v0.db"
    sqlite3.connect(str(v0)).close()
    with pytest.raises(RuntimeError, match=r"python3 -m luxpower\.db migrate"):
        ldb.upsert_post_analysis({"day": "2026-11-20"}, db_path=str(v0))
    check = sqlite3.connect(str(v0))
    try:
        assert check.execute("select count(*) from sqlite_master").fetchone()[0] == 0
    finally:
        check.close()

    # v4 store (lacks v5 expected_gbp_effective): must refuse without mutating schema.
    v4 = tmp_path / "v4_store.db"
    con = sqlite3.connect(str(v4))
    try:
        con.executescript(pathlib.Path(ldb.SCHEMA_PATH).read_text(encoding="utf-8"))
        con.executescript(pathlib.Path(ldb.PHASE2_SCHEMA_PATH).read_text(encoding="utf-8"))
        migrations.migrate_v4(con)
        assert migrations.schema_version(con) == 4
    finally:
        con.close()
    with pytest.raises(RuntimeError, match=r"python3 -m luxpower\.db migrate"):
        ldb.upsert_post_analysis({"day": "2026-11-20"}, db_path=str(v4))


def test_mirror_and_write_on_missing_store_leave_zero_files(tmp_path):
    """#78: mirror() and write() check os.path.exists before connecting."""
    missing = tmp_path / "missing_mirror.db"
    ok = writers.mirror(
        "sync_state",
        {"consecutive_rejections": 0, "last_good_soc": 50.0, "alert_sent": False},
        path=str(missing),
    )
    assert ok is False
    assert not missing.exists()

    with pytest.raises(RuntimeError, match="sqlite write failed"):
        writers.write(
            "sync_state",
            {"consecutive_rejections": 0, "last_good_soc": 50.0, "alert_sent": False},
            path=str(missing),
        )
    assert not missing.exists()


def test_live_audit_append_never_deduplicates_while_legacy_import_does(tmp_path):
    """#79: live write('audit') keeps identical appends; legacy_import stays idempotent."""
    db_file = str(tmp_path / "audit.db")
    con = connection.connect(db_file)
    try:
        migrations.ensure_schema(con)
    finally:
        con.close()

    rec = {
        "action": "set_hold_soc",
        "at": "2026-11-20T16:30:00+00:00",
        "inverter_sn": "2232005016",
        "parameter": "HOLD_FORCED_DISCHARGE_SOC",
        "value_written": "70",
        "success_flag": True,
    }
    assert writers.write("audit", rec, path=db_file) is True
    assert writers.write("audit", rec, path=db_file) is True

    con = connection.connect_readonly(db_file)
    try:
        count = con.execute("select count(*) from write_audit").fetchone()[0]
        assert count == 2, f"live identical audit appends must both persist, got {count}"
    finally:
        con.close()

    # Legacy JSONL import deduplicates idempotently on re-run.
    import_db = str(tmp_path / "import_audit.db")
    audit_jsonl = tmp_path / "audit.jsonl"
    audit_jsonl.write_text(
        '{"action":"probe","at":"2026-11-20T12:00:00+00:00","inverter_sn":"2232005016"}\n',
        encoding="utf-8",
    )
    con2 = connection.connect(import_db)
    try:
        migrations.ensure_schema(con2)
        problems: list[str] = []
        legacy_import.import_audit(con2, str(audit_jsonl), problems)
        legacy_import.import_audit(con2, str(audit_jsonl), problems)
        con2.commit()
        assert problems == []
        assert con2.execute("select count(*) from write_audit").fetchone()[0] == 1
    finally:
        con2.close()


def test_mirror_audit_zero_inserted_returns_false_without_breaking_empty_mutes(tmp_path, monkeypatch):
    """#79: mirror() treats 0 inserted as failure only for kind == 'audit'."""
    db_file = str(tmp_path / "audit_zero.db")
    con = connection.connect(db_file)
    try:
        migrations.ensure_schema(con)
    finally:
        con.close()

    # Empty mute replacement returns (0, 0) and must still succeed.
    assert writers.mirror("mute", [], path=db_file) is True

    # If insert_audit reports 0 rows inserted, mirror('audit', ...) must report False.
    monkeypatch.setattr(writers, "insert_audit", lambda *_a, **_kw: 0)
    assert writers.mirror(
        "audit",
        {"action": "noop", "at": "2026-11-20T12:00:00+00:00"},
        path=db_file,
    ) is False


def test_reserve_by_day_uses_latest_pass2_and_omits_latest_null(tmp_path):
    """#80: an earlier >70% reserve must not survive a later NULL PASS_2 row."""
    from luxpower import trial_log as tl

    db_file = str(tmp_path / "reserve.db")
    con = connection.connect(db_file)
    try:
        migrations.ensure_schema(con)
        rows = [
            # Day 1: 80.0 then NULL -> day omitted, downstream floor falls back to 70.0%
            ("2026-11-20T16:30:00+00:00", "PASS_2_EVENING", "2026-11-20", "unassigned", 80.0),
            ("2026-11-20T16:45:00+00:00", "PASS_2_EVENING", "2026-11-20", "unassigned", None),
            # Day 2: NULL then 85.0 -> 85.0
            ("2026-11-21T16:30:00+00:00", "PASS_2_EVENING", "2026-11-21", "unassigned", None),
            ("2026-11-21T16:45:00+00:00", "PASS_2_EVENING", "2026-11-21", "unassigned", 85.0),
            # Day 3: 80.0 then 60.0 -> 60.0
            ("2026-11-22T16:30:00+00:00", "PASS_2_EVENING", "2026-11-22", "unassigned", 80.0),
            ("2026-11-22T16:45:00+00:00", "PASS_2_EVENING", "2026-11-22", "unassigned", 60.0),
            # Day 4: PASS_1_MORNING non-null must be ignored
            ("2026-11-23T03:00:00+00:00", "PASS_1_MORNING", "2026-11-23", "unassigned", 90.0),
        ]
        con.executemany(
            "insert into optimizer_history "
            "(timestamp, execution_pass, operating_day, bank_epoch, forced_discharge_reserve_soc) "
            "values (?, ?, ?, ?, ?)",
            rows,
        )
        con.commit()
    finally:
        con.close()

    reserves = ldb.reserve_by_day(db_file)
    assert "2026-11-20" not in reserves
    assert tl.export_floor_percent(reserves.get("2026-11-20")) == 70.0
    assert reserves["2026-11-21"] == 85.0
    assert tl.export_floor_percent(reserves.get("2026-11-21")) == 85.0
    assert reserves["2026-11-22"] == 60.0
    assert "2026-11-23" not in reserves


def test_query_underversioned_error_mentions_module_cli(tmp_path):
    """#115: _query error message must cite `python3 -m luxpower.db migrate`."""
    v1 = tmp_path / "v1_hint.db"
    con = sqlite3.connect(str(v1))
    try:
        con.execute("pragma user_version = 1")
        con.commit()
    finally:
        con.close()

    with pytest.raises(RuntimeError) as exc_info:
        ldb.history_rows(str(v1))
    msg = str(exc_info.value)
    assert "python3 -m luxpower.db migrate" in msg
    assert "luxpower_db.py" not in msg


def test_connect_and_readonly_apply_busy_timeout_from_timeout_arg(tmp_path):
    """#116: PRAGMA busy_timeout must track the caller's timeout argument."""
    db_file = str(tmp_path / "busy.db")
    for timeout_s, expected_ms in ((0.25, 250), (10.0, 10000), (30.0, 30000)):
        con = connection.connect(db_file, timeout=timeout_s)
        try:
            got = con.execute("pragma busy_timeout").fetchone()[0]
            assert got == expected_ms, f"connect(timeout={timeout_s}) set busy_timeout={got}"
        finally:
            con.close()

    ro = connection.connect_readonly(db_file, timeout=12.5)
    try:
        got_ro = ro.execute("pragma busy_timeout").fetchone()[0]
        assert got_ro == 12500
    finally:
        ro.close()


def test_ensure_schema_refuses_future_store_without_recreating_dropped_objects(tmp_path):
    """#117: ensure_schema must check schema_version > max_ver before any DDL."""
    db_file = str(tmp_path / "future_nomutate.db")
    con = connection.connect(db_file)
    try:
        migrations.ensure_schema(con)
        future = migrations.SCHEMA_VERSION + 1
        # Simulate a future schema that intentionally dropped a legacy view and a seed row.
        con.execute("drop view v_optimizer_latest")
        con.execute("delete from bank_epoch where epoch = 'unassigned'")
        con.execute(f"pragma user_version = {future}")
        con.commit()

        before_master = con.execute(
            "select type, name, sql from sqlite_master order by type, name"
        ).fetchall()
        before_epochs = con.execute("select count(*) from bank_epoch").fetchone()[0]
        assert before_epochs == 0

        with pytest.raises(RuntimeError, match=f"database is schema v{future}"):
            migrations.ensure_schema(con)

        after_master = con.execute(
            "select type, name, sql from sqlite_master order by type, name"
        ).fetchall()
        after_epochs = con.execute("select count(*) from bank_epoch").fetchone()[0]
        assert migrations.schema_version(con) == future
        assert after_master == before_master, "refused ensure_schema mutated sqlite_master"
        assert after_epochs == before_epochs, "refused ensure_schema re-inserted seed rows"
    finally:
        con.close()
