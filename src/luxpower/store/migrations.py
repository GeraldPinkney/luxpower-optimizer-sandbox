"""SQLite schema version inspection and idempotent v2 -> v8 migrations."""

from __future__ import annotations

import contextlib
import datetime as dt
import os
import sqlite3
from pathlib import Path

from luxpower import config as _cfg

HERE = _cfg.REPO_ROOT
SCHEMA_PATH = os.path.join(HERE, "docs", "db", "schema_v2.sql")
PHASE2_SCHEMA_PATH = os.path.join(HERE, "docs", "db", "schema_phase2.sql")
SCHEMA_V4_PATH = os.path.join(HERE, "docs", "db", "schema_v4.sql")
SCHEMA_V5_PATH = os.path.join(HERE, "docs", "db", "schema_v5.sql")
SCHEMA_V6_PATH = os.path.join(HERE, "docs", "db", "schema_v6.sql")
SCHEMA_V7_PATH = os.path.join(HERE, "docs", "db", "schema_v7.sql")
SCHEMA_V8_PATH = os.path.join(HERE, "docs", "db", "schema_v8.sql")
SCHEMA_VERSION = 8
MIN_SCHEMA_VERSION = 2


def schema_version(con: sqlite3.Connection) -> int:
    return int(con.execute("pragma user_version").fetchone()[0])


def migrate_v4(
    con: sqlite3.Connection,
    *,
    schema_version_max: int | None = None,
    schema_v4_path: str | None = None,
) -> int:
    """Bring the store to v4: the twin's 15:30 prediction gets its own column.

    Idempotent on purpose. `ensure_schema` re-runs the base files every time, and
    schema_phase2.sql stamps `user_version = 3`, so a v4 store is walked back to
    "3" on each pass and the migration has to restore it. The column is added only
    when it is absent, because SQLite has no ADD COLUMN IF NOT EXISTS and a second
    ALTER is a fatal error.
    """
    max_ver = SCHEMA_VERSION if schema_version_max is None else schema_version_max
    v4_path = SCHEMA_V4_PATH if schema_v4_path is None else schema_v4_path
    if schema_version(con) > max_ver:
        raise RuntimeError(f"database is schema v{schema_version(con)}, code is at v{max_ver}")
    have = {row[1] for row in con.execute("pragma table_info(optimizer_history)")}
    changed = 0
    if "expected_soc_1530" not in have:
        con.execute("alter table optimizer_history add column expected_soc_1530 REAL")
        changed = 1
    if not os.path.exists(v4_path):
        raise RuntimeError(f"missing schema file: {v4_path}")
    con.executescript(Path(v4_path).read_text(encoding="utf-8"))
    if schema_version(con) < 4:
        con.execute("pragma user_version = 4")
        with contextlib.suppress(sqlite3.Error):  # pre-v2 store with no migration table: version is enough
            con.execute(
                "insert or ignore into schema_migration (version, applied_at, description)"
                " values (4, ?, 'optimizer_history.expected_soc_1530: the twin 15:30 prediction')",
                (dt.datetime.now(dt.UTC).isoformat(),),
            )
        changed = 1
    con.commit()
    return changed


def migrate_v5(
    con: sqlite3.Connection,
    *,
    schema_version_max: int | None = None,
) -> int:
    """Bring the store to v5: floor-aware effective export and reserve columns.

    Idempotent on purpose: each column is added only when absent, because SQLite
    has no ADD COLUMN IF NOT EXISTS. Safe to run repeatedly on a v5 store.
    """
    max_ver = SCHEMA_VERSION if schema_version_max is None else schema_version_max
    if schema_version(con) > max_ver:
        raise RuntimeError(f"database is schema v{schema_version(con)}, code is at v{max_ver}")
    migrations = (
        ("trial_log", "expected_export_effective_kwh", "REAL"),
        ("trial_log", "export_err_effective_pct", "REAL"),
        ("post_analysis", "expected_gbp_effective", "REAL"),
        ("optimizer_history", "forced_discharge_reserve_soc", "REAL"),
    )
    changed = 0
    cols_by_table: dict[str, set[str]] = {}
    for table, col, col_type in migrations:
        if table not in cols_by_table:
            cols_by_table[table] = {row[1] for row in con.execute(f"pragma table_info({table})")}
        if col not in cols_by_table[table]:
            con.execute(f"alter table {table} add column {col} {col_type}")
            cols_by_table[table].add(col)
            changed = 1
    if schema_version(con) < 5:
        con.execute("pragma user_version = 5")
        with contextlib.suppress(sqlite3.Error):  # pre-v2 store with no migration table: version is enough
            con.execute(
                "insert or ignore into schema_migration (version, applied_at, description)"
                " values (5, ?, 'floor-aware effective export and forced_discharge_reserve_soc')",
                (dt.datetime.now(dt.UTC).isoformat(),),
            )
        changed = 1
    con.commit()
    return changed


def migrate_v6(
    con: sqlite3.Connection,
    *,
    schema_version_max: int | None = None,
    schema_v6_path: str | None = None,
) -> int:
    """Bring the store to v6: standalone job_runs execution ledger (#6).

    Idempotent on purpose: CREATE TABLE/INDEX IF NOT EXISTS and version bump
    only when below 6. Refuses to touch a store newer than SCHEMA_VERSION.
    """
    max_ver = SCHEMA_VERSION if schema_version_max is None else schema_version_max
    v6_path = SCHEMA_V6_PATH if schema_v6_path is None else schema_v6_path
    if schema_version(con) > max_ver:
        raise RuntimeError(f"database is schema v{schema_version(con)}, code is at v{max_ver}")
    if not os.path.exists(v6_path):
        raise RuntimeError(f"missing schema file: {v6_path}")
    had_table = bool(
        con.execute(
            "select 1 from sqlite_master where type='table' and name='job_runs'"
        ).fetchone()
    )
    con.executescript(Path(v6_path).read_text(encoding="utf-8"))
    changed = 0 if had_table else 1
    if schema_version(con) < 6:
        con.execute("pragma user_version = 6")
        with contextlib.suppress(sqlite3.Error):  # pre-v2 store with no migration table: version is enough
            con.execute(
                "insert or ignore into schema_migration (version, applied_at, description)"
                " values (6, ?, 'standalone job_runs execution history')",
                (dt.datetime.now(dt.UTC).isoformat(),),
            )
        changed = 1
    con.commit()
    return changed


def migrate_v7(
    con: sqlite3.Connection,
    *,
    schema_version_max: int | None = None,
    schema_v7_path: str | None = None,
) -> int:
    """Bring the store to v7: raw solar forecast, grading_version, load_profile_source (#55, #121, #75).

    Idempotent on purpose: each column is added only when absent, pre-v7 trial
    rows are backfilled to `grading_version = 1` on upgrade, and `schema_v7.sql`
    refreshes `v_trial_grading` without altering the frozen 26-column `v_trial_csv`.
    """
    max_ver = SCHEMA_VERSION if schema_version_max is None else schema_version_max
    v7_path = SCHEMA_V7_PATH if schema_v7_path is None else schema_v7_path
    cur_ver = schema_version(con)
    if cur_ver > max_ver:
        raise RuntimeError(f"database is schema v{cur_ver}, code is at v{max_ver}")
    if not os.path.exists(v7_path):
        raise RuntimeError(f"missing schema file: {v7_path}")

    migrations = (
        ("trial_log", "expected_solar_raw_kwh", "REAL"),
        ("trial_log", "grading_version", "INTEGER"),
        ("optimizer_history", "load_profile_source", "TEXT"),
    )
    changed = 0
    added_grading_version = False
    cols_by_table: dict[str, set[str]] = {}
    for table, col, col_type in migrations:
        if table not in cols_by_table:
            cols_by_table[table] = {row[1] for row in con.execute(f"pragma table_info({table})")}
        if col not in cols_by_table[table]:
            con.execute(f"alter table {table} add column {col} {col_type}")
            cols_by_table[table].add(col)
            changed = 1
            if table == "trial_log" and col == "grading_version":
                added_grading_version = True

    if cur_ver < 7 or added_grading_version:
        con.execute("update trial_log set grading_version = 1 where grading_version is null")

    con.executescript(Path(v7_path).read_text(encoding="utf-8"))

    if cur_ver < 7:
        con.execute("pragma user_version = 7")
        with contextlib.suppress(sqlite3.Error):
            con.execute(
                "insert or ignore into schema_migration (version, applied_at, description)"
                " values (7, ?, 'trial_log.expected_solar_raw_kwh, grading_version, optimizer_history.load_profile_source')",
                (dt.datetime.now(dt.UTC).isoformat(),),
            )
        changed = 1
    con.commit()
    return changed


def migrate_v8(
    con: sqlite3.Connection,
    *,
    schema_version_max: int | None = None,
    schema_v8_path: str | None = None,
) -> int:
    """Bring the store to v8: Option A full operating-day bill-delta columns (#123).

    Idempotent on purpose: each column is added only when absent, existing v1/v2
    `trial_log.grading_version` values are preserved (so the v3 Stage 1 gate
    isolates earlier cohorts), and `schema_v8.sql` refreshes `v_trial_grading`
    without altering frozen `v_trial_csv` or `v_optimizer_history_csv`.
    """
    max_ver = SCHEMA_VERSION if schema_version_max is None else schema_version_max
    v8_path = SCHEMA_V8_PATH if schema_v8_path is None else schema_v8_path
    cur_ver = schema_version(con)
    if cur_ver > max_ver:
        raise RuntimeError(f"database is schema v{cur_ver}, code is at v{max_ver}")
    if not os.path.exists(v8_path):
        raise RuntimeError(f"missing schema file: {v8_path}")

    migrations = (
        ("optimizer_history", "expected_bill_delta_gbp", "REAL"),
        ("trial_log", "expected_bill_delta_gbp", "REAL"),
        ("trial_log", "actual_bill_gbp", "REAL"),
        ("trial_log", "baseline_bill_gbp", "REAL"),
        ("trial_log", "bill_delta_gbp", "REAL"),
        ("post_analysis", "expected_bill_delta_gbp", "REAL"),
        ("post_analysis", "actual_bill_gbp", "REAL"),
        ("post_analysis", "baseline_bill_gbp", "REAL"),
        ("post_analysis", "bill_delta_gbp", "REAL"),
    )
    changed = 0
    cols_by_table: dict[str, set[str]] = {}
    for table, col, col_type in migrations:
        if table not in cols_by_table:
            cols_by_table[table] = {row[1] for row in con.execute(f"pragma table_info({table})")}
        if col not in cols_by_table[table]:
            con.execute(f"alter table {table} add column {col} {col_type}")
            cols_by_table[table].add(col)
            changed = 1

    con.executescript(Path(v8_path).read_text(encoding="utf-8"))

    if cur_ver < 8:
        con.execute("pragma user_version = 8")
        with contextlib.suppress(sqlite3.Error):
            con.execute(
                "insert or ignore into schema_migration (version, applied_at, description)"
                " values (8, ?, 'Option A full operating-day bill-delta columns (#123)')",
                (dt.datetime.now(dt.UTC).isoformat(),),
            )
        changed = 1
    con.commit()
    return changed


def ensure_schema(
    con: sqlite3.Connection,
    *,
    schema_version_max: int | None = None,
    schema_path: str | None = None,
    phase2_schema_path: str | None = None,
    schema_v4_path: str | None = None,
    schema_v5_path: str | None = None,
    schema_v6_path: str | None = None,
    schema_v7_path: str | None = None,
    schema_v8_path: str | None = None,
) -> None:
    """Apply the schema files, base first, then the v4, v5, v6, v7, and v8 migrations.

    All schema scripts are idempotent (IF NOT EXISTS), so re-running upgrades an
    older store to the current version without touching existing rows.
    """
    max_ver = SCHEMA_VERSION if schema_version_max is None else schema_version_max
    cur_ver = schema_version(con)
    if cur_ver > max_ver:
        raise RuntimeError(f"database is schema v{cur_ver}, code is at v{max_ver}")
    base_path = SCHEMA_PATH if schema_path is None else schema_path
    p2_path = PHASE2_SCHEMA_PATH if phase2_schema_path is None else phase2_schema_path
    v5_path = SCHEMA_V5_PATH if schema_v5_path is None else schema_v5_path
    if cur_ver == 0 or cur_ver < 4:
        con.executescript(Path(base_path).read_text(encoding="utf-8"))
        if os.path.exists(p2_path):
            con.executescript(Path(p2_path).read_text(encoding="utf-8"))
        migrate_v4(con, schema_version_max=schema_version_max, schema_v4_path=schema_v4_path)
    if cur_ver < 5:
        migrate_v5(con, schema_version_max=schema_version_max)
        if os.path.exists(v5_path):
            con.executescript(Path(v5_path).read_text(encoding="utf-8"))
    if cur_ver < 6:
        migrate_v6(con, schema_version_max=schema_version_max, schema_v6_path=schema_v6_path)
    if cur_ver < 7:
        migrate_v7(con, schema_version_max=schema_version_max, schema_v7_path=schema_v7_path)
    if cur_ver < 8:
        migrate_v8(con, schema_version_max=schema_version_max, schema_v8_path=schema_v8_path)
    else:
        v8_path = SCHEMA_V8_PATH if schema_v8_path is None else schema_v8_path
        has_view = con.execute(
            "select 1 from sqlite_master where type='view' and name='v_trial_grading'"
        ).fetchone()
        if not has_view and os.path.exists(v8_path):
            con.executescript(Path(v8_path).read_text(encoding="utf-8"))
            con.commit()
