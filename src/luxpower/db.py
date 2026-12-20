#!/usr/bin/env python3
"""Backward-compatible facade and migration CLI for the SQLite store (P-64 / #12).

Implementation lives in ``luxpower.store`` (connection, migrations v2-v8, writers,
queries, legacy_import). All public symbols and the ``version|migrate`` CLI remain
re-exported here for backward compatibility.
"""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

from luxpower.store import connection as _conn
from luxpower.store import legacy_import as _legacy
from luxpower.store import migrations as _mig
from luxpower.store import queries as _queries
from luxpower.store import writers as _writers
from luxpower.store.connection import backup_db, connect, connect_readonly
from luxpower.store.migrations import schema_version
from luxpower.store.queries import recent_job_runs
from luxpower.store.writers import (
    AUDIT_KNOWN,
    PHASE2,
    coerce_flag,
    coerce_float,
    coerce_int,
    insert_audit,
    insert_job_run,
    operating_day,
    parse_ts,
    prune_job_runs,
    record_job_run,
    replace_heartbeat,
    replace_mutes,
    upsert_heartbeat,
    upsert_history,
    upsert_mute,
    upsert_phase2_row,
    upsert_post_analysis,
    upsert_soc_history_rows,
    upsert_solar_forecast_rows,
    upsert_solar_yield_rows,
    upsert_sync_state,
    upsert_trial,
    upsert_virtual_state,
)

# Legacy importer re-exports (module aliases keep facade compact & ruff I001 clean)
PARITY, SOURCES, parity = _legacy.PARITY, _legacy.SOURCES, _legacy.parity
import_all, import_audit, import_heartbeat = _legacy.import_all, _legacy.import_audit, _legacy.import_heartbeat
import_history, import_phase2, import_sync_state = _legacy.import_history, _legacy.import_phase2, _legacy.import_sync_state
import_trial, import_virtual_state = _legacy.import_trial, _legacy.import_virtual_state

# Schema & connection constants (module-level so existing tests can monkeypatch ldb.*)
HERE, SCHEMA_PATH, PHASE2_SCHEMA_PATH = _mig.HERE, _mig.SCHEMA_PATH, _mig.PHASE2_SCHEMA_PATH
SCHEMA_V4_PATH, SCHEMA_V5_PATH = _mig.SCHEMA_V4_PATH, _mig.SCHEMA_V5_PATH
SCHEMA_V6_PATH, SCHEMA_V7_PATH, SCHEMA_V8_PATH = _mig.SCHEMA_V6_PATH, _mig.SCHEMA_V7_PATH, _mig.SCHEMA_V8_PATH
SCHEMA_VERSION, MIN_SCHEMA_VERSION = _mig.SCHEMA_VERSION, _mig.MIN_SCHEMA_VERSION
DEFAULT_DB, DAY_GLOB = _conn.DEFAULT_DB, _conn.DAY_GLOB
_warned: set[str] = _conn._warned

# Private compatibility aliases kept for existing internal callers/tests
_rows = _conn._rows
_MIRRORS, _ensure_post_analysis_table = _writers._MIRRORS, _writers._ensure_post_analysis_table
_text, _epoch, _upsert = _writers._text, _writers._epoch, _writers._upsert
_phase2_value, _phase2_writer = _writers._phase2_value, _writers._phase2_writer
_csv_rows, _canon, _dump, _call_source = _legacy._csv_rows, _legacy._canon, _legacy._dump, _legacy._call_source


# Thin wrappers honoring monkeypatches on luxpower.db module globals
def db_path(path: str | None = None) -> str:
    return _conn.db_path(path, module_value=DEFAULT_DB)


def warn_once(message: str) -> None:
    _conn.warn_once(message, warned=_warned)


def migrate_v4(con: sqlite3.Connection) -> int:
    return _mig.migrate_v4(con, schema_version_max=SCHEMA_VERSION, schema_v4_path=SCHEMA_V4_PATH)


def migrate_v5(con: sqlite3.Connection) -> int:
    return _mig.migrate_v5(con, schema_version_max=SCHEMA_VERSION)


def migrate_v6(con: sqlite3.Connection) -> int:
    return _mig.migrate_v6(con, schema_version_max=SCHEMA_VERSION, schema_v6_path=SCHEMA_V6_PATH)


def migrate_v7(con: sqlite3.Connection) -> int:
    return _mig.migrate_v7(con, schema_version_max=SCHEMA_VERSION, schema_v7_path=SCHEMA_V7_PATH)


def migrate_v8(con: sqlite3.Connection) -> int:
    return _mig.migrate_v8(con, schema_version_max=SCHEMA_VERSION, schema_v8_path=SCHEMA_V8_PATH)


def ensure_schema(con: sqlite3.Connection) -> None:
    _mig.ensure_schema(
        con, schema_version_max=SCHEMA_VERSION, schema_path=SCHEMA_PATH,
        phase2_schema_path=PHASE2_SCHEMA_PATH, schema_v4_path=SCHEMA_V4_PATH,
        schema_v5_path=SCHEMA_V5_PATH, schema_v6_path=SCHEMA_V6_PATH,
        schema_v7_path=SCHEMA_V7_PATH, schema_v8_path=SCHEMA_V8_PATH,
    )


def mirror(kind: str, payload: Any, raw: str | None = None, path: str | None = None) -> bool:
    return _writers.mirror(kind, payload, raw=raw, path=path, schema_version_expected=SCHEMA_VERSION)


def write(kind: str, payload: Any, raw: str | None = None, path: str | None = None) -> bool:
    return _writers.write(kind, payload, raw=raw, path=path, schema_version_expected=SCHEMA_VERSION)


def _query(fn: Any, path: str | None = None) -> Any:
    return _queries._query(fn, path, min_schema_version=MIN_SCHEMA_VERSION)


def phase2_rows(table: str, path: str | None = None) -> list[dict[str, Any]]:
    return _queries.phase2_rows(table, path, min_schema_version=MIN_SCHEMA_VERSION)


def phase2_available(table: str, path: str | None = None) -> bool:
    return _queries.phase2_available(table, path, min_schema_version=MIN_SCHEMA_VERSION)


def phase2_rows_safe(table: str, path: str | None = None) -> list[dict[str, Any]] | None:
    return _queries.phase2_rows_safe(
        table, path, min_schema_version=MIN_SCHEMA_VERSION, schema_version_expected=SCHEMA_VERSION
    )


def history_rows(path: str | None = None) -> list[dict[str, Any]]:
    return _queries.history_rows(path, min_schema_version=MIN_SCHEMA_VERSION)


def history_table_rows(path: str | None = None) -> list[dict[str, Any]]:
    return _queries.history_table_rows(path, min_schema_version=MIN_SCHEMA_VERSION)


def reserve_by_day(path: str | None = None) -> dict[str, Any]:
    return _queries.reserve_by_day(path, min_schema_version=MIN_SCHEMA_VERSION)


def trial_rows(path: str | None = None) -> list[dict[str, Any]]:
    return _queries.trial_rows(path, min_schema_version=MIN_SCHEMA_VERSION)


def trial_grading_rows(path: str | None = None) -> list[dict[str, Any]]:
    return _queries.trial_grading_rows(path, min_schema_version=MIN_SCHEMA_VERSION)


def trial_table_rows(path: str | None = None) -> list[dict[str, Any]]:
    return _queries.trial_table_rows(path, min_schema_version=MIN_SCHEMA_VERSION)


def pass1_calibration_by_day(path: str | None = None) -> dict[str, float]:
    return _queries.pass1_calibration_by_day(path, min_schema_version=MIN_SCHEMA_VERSION)


def virtual_state(path: str | None = None) -> dict[str, Any]:
    return _queries.virtual_state(path, min_schema_version=MIN_SCHEMA_VERSION)


def sync_state(path: str | None = None, source: str = "luxpower_portal") -> dict[str, Any]:
    return _queries.sync_state(path, source=source, min_schema_version=MIN_SCHEMA_VERSION)


def heartbeat_state(path: str | None = None) -> dict[str, Any]:
    return _queries.heartbeat_state(path, min_schema_version=MIN_SCHEMA_VERSION)


def mutes(path: str | None = None) -> list[dict[str, Any]]:
    return _queries.mutes(path, min_schema_version=MIN_SCHEMA_VERSION)


def forecast_curve(
    operating_day: Any, plane_group: str = "EW", model_source: str = "forecast.solar",
    curve_kind: str = "calibrated", path: str | None = None,
) -> list[dict[str, Any]]:
    return _queries.forecast_curve(
        operating_day, plane_group=plane_group, model_source=model_source,
        curve_kind=curve_kind, path=path, min_schema_version=MIN_SCHEMA_VERSION,
    )


def yield_day(operating_day: Any, path: str | None = None) -> list[dict[str, Any]]:
    return _queries.yield_day(operating_day, path, min_schema_version=MIN_SCHEMA_VERSION)


def post_analysis_rows(db_path: str | None = None) -> list[dict[str, Any]]:
    return _queries.post_analysis_rows(db_path, min_schema_version=MIN_SCHEMA_VERSION)


def soc_history_rows(operating_day: Any = None, path: str | None = None) -> list[dict[str, Any]]:
    return _queries.soc_history_rows(operating_day, path=path, min_schema_version=MIN_SCHEMA_VERSION)


# Explicit exports (keeps Path available for tests/test_schema_relax.py)
__all__ = [
    "AUDIT_KNOWN", "DAY_GLOB", "DEFAULT_DB", "HERE", "MIN_SCHEMA_VERSION", "PARITY", "PHASE2",
    "PHASE2_SCHEMA_PATH", "SCHEMA_PATH", "SCHEMA_V4_PATH", "SCHEMA_V5_PATH", "SCHEMA_V6_PATH",
    "SCHEMA_V7_PATH", "SCHEMA_V8_PATH", "SCHEMA_VERSION", "SOURCES", "Path", "backup_db", "coerce_flag",
    "coerce_float", "coerce_int", "connect", "connect_readonly", "db_path", "ensure_schema",
    "forecast_curve", "heartbeat_state", "history_rows", "history_table_rows", "import_all", "import_audit",
    "import_heartbeat", "import_history", "import_phase2", "import_sync_state", "import_trial",
    "import_virtual_state", "insert_audit", "insert_job_run", "migrate_v4", "migrate_v5",
    "migrate_v6", "migrate_v7", "migrate_v8", "mirror", "mutes", "operating_day", "parity", "parse_ts",
    "pass1_calibration_by_day", "phase2_available", "phase2_rows", "phase2_rows_safe",
    "post_analysis_rows", "prune_job_runs", "recent_job_runs", "record_job_run",
    "replace_heartbeat", "replace_mutes", "reserve_by_day", "schema_version", "soc_history_rows",
    "sync_state", "trial_grading_rows", "trial_rows", "trial_table_rows", "upsert_heartbeat",
    "upsert_history", "upsert_mute", "upsert_phase2_row", "upsert_post_analysis",
    "upsert_soc_history_rows", "upsert_solar_forecast_rows", "upsert_solar_yield_rows",
    "upsert_sync_state", "upsert_trial", "upsert_virtual_state", "virtual_state", "warn_once",
    "write", "yield_day",
]


if __name__ == "__main__":
    # Migration entry point (only production path to ensure_schema; back up first).
    import argparse

    parser = argparse.ArgumentParser(description="LuxPower store schema migration")
    parser.add_argument("action", choices=["migrate", "version"])
    parser.add_argument("--db", default=None, help="store path (default: LUXPOWER_DB or logs/luxpower.db)")
    parser.add_argument("--create", action="store_true", help="create the store if it does not exist")
    args = parser.parse_args()
    target = db_path(args.db)
    if not os.path.exists(target) and not args.create:
        print(f"refusing: no store at {target} (pass --create to make one)", file=sys.stderr)
        raise SystemExit(2)
    _con = connect_readonly(target) if args.action == "version" else connect(target)
    try:
        print(f"{target}: schema v{schema_version(_con)}")
        if args.action == "migrate":
            ensure_schema(_con)
            print(f"{target}: schema v{schema_version(_con)} (expected v{SCHEMA_VERSION})")
    finally:
        _con.close()
