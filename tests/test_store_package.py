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
        "DEFAULT_DB",
        "db_path",
        "warn_once",
        "connect",
        "connect_readonly",
        "schema_version",
        "migrate_v4",
        "migrate_v5",
        "migrate_v6",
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

        # Reset to current version and verify missing schema SQL files fail loudly
        con.execute(f"pragma user_version = {migrations.SCHEMA_VERSION}")
        con.commit()
        with pytest.raises(RuntimeError, match="missing schema file"):
            migrations.migrate_v4(con, schema_v4_path=str(tmp_path / "absent_v4.sql"))
        with pytest.raises(RuntimeError, match="missing schema file"):
            migrations.migrate_v6(con, schema_v6_path=str(tmp_path / "absent_v6.sql"))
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
