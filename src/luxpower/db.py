#!/usr/bin/env python3
"""The optimizer's SQLite store (P-64).

One implementation of the store contract, shared by:

  * `common.db_mirror_*` — the hooks every writer calls.

The one-off import and parity tools that performed and checked the migration
(`tools/migrate_csv_to_sqlite.py`, `tools/verify_db_parity.py`) were retired once it
was done; see `docs/archive/retired-tools.md`.

Design rules:
  * The store is the only store (TASK-54/55). There is no mirror switch and no
    flat-file fallback: a write that does not land raises, because losing a row
    silently is the one outcome this migration cannot accept.
  * Nothing is invented. `operating_day` comes from a real timestamp and the
    02:00 Europe/London boundary; `bank_epoch` comes from the caller or the
    `LUXPOWER_BANK_EPOCH` env, defaulting to the seeded 'unassigned' row.
  * The mirror never creates the database. A missing or unmigrated DB is a
    deployment state, not a licence to write a half-schema.
"""
from __future__ import annotations

import contextlib
import csv
import datetime as dt
import json
import os
import re
import sqlite3
import sys
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from luxpower import config as _cfg

HERE = _cfg.REPO_ROOT
SCHEMA_PATH = os.path.join(HERE, "docs", "db", "schema_v2.sql")
PHASE2_SCHEMA_PATH = os.path.join(HERE, "docs", "db", "schema_phase2.sql")
SCHEMA_V4_PATH = os.path.join(HERE, "docs", "db", "schema_v4.sql")
SCHEMA_V5_PATH = os.path.join(HERE, "docs", "db", "schema_v5.sql")
SCHEMA_V6_PATH = os.path.join(HERE, "docs", "db", "schema_v6.sql")
SCHEMA_VERSION = 6
MIN_SCHEMA_VERSION = 2
DEFAULT_DB = _cfg.DEFAULT_DB_FILE
DAY_GLOB = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]"

_warned: set[str] = set()


def db_path(path: str | None = None) -> str:
    return _cfg.db_path(path, module_value=DEFAULT_DB)


# TASK-55: the csv/sqlite switch is gone. The store is the only store, so there is no
# config file to read and no mode to resolve - `LUXPOWER_DB` is the only knob left.


def warn_once(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        print(f"WARNING: {message}", file=sys.stderr)
        # TASK-32: mirror into the run log. Late import: luxpower_common imports this
        # module at its top, so a module-level import back would be a cycle.
        try:
            from luxpower import common as _lpc
            _lpc.log_event("WARNING", "store_warning", message=message)
        except Exception:  # noqa: BLE001 - a diagnostic must never break the store
            pass


def connect(path: str | None = None) -> sqlite3.Connection:
    """Per-connection pragmas belong here: only journal_mode is stored in the file.

    A file that is not a database raises on the first pragma; the handle is closed
    before re-raising so a caller seeing the error is not also left holding a
    connection (TASK-56 counts the leak).
    """
    con = sqlite3.connect(db_path(path), timeout=10)
    try:
        con.execute("pragma busy_timeout = 5000")
        con.execute("pragma foreign_keys = ON")
        con.execute("pragma synchronous = NORMAL")
    except sqlite3.Error:
        con.close()
        raise
    return con


def schema_version(con: sqlite3.Connection) -> int:
    return int(con.execute("pragma user_version").fetchone()[0])


def migrate_v4(con: sqlite3.Connection) -> int:
    """Bring the store to v4: the twin's 15:30 prediction gets its own column.

    Idempotent on purpose. `ensure_schema` re-runs the base files every time, and
    schema_phase2.sql stamps `user_version = 3`, so a v4 store is walked back to
    "3" on each pass and the migration has to restore it. The column is added only
    when it is absent, because SQLite has no ADD COLUMN IF NOT EXISTS and a second
    ALTER is a fatal error.
    """
    if schema_version(con) > SCHEMA_VERSION:
        raise RuntimeError(f"database is schema v{schema_version(con)}, code is at v{SCHEMA_VERSION}")
    have = {row[1] for row in con.execute("pragma table_info(optimizer_history)")}
    changed = 0
    if "expected_soc_1530" not in have:
        con.execute("alter table optimizer_history add column expected_soc_1530 REAL")
        changed = 1
    if not os.path.exists(SCHEMA_V4_PATH):
        raise RuntimeError(f"missing schema file: {SCHEMA_V4_PATH}")
    con.executescript(Path(SCHEMA_V4_PATH).read_text(encoding="utf-8"))
    if schema_version(con) < 4:
        con.execute("pragma user_version = 4")
        with contextlib.suppress(sqlite3.Error):  # pre-v2 store with no migration table: version is enough
            con.execute(
                "insert or ignore into schema_migration (version, applied_at, description)"
                " values (4, ?, 'optimizer_history.expected_soc_1530: the twin 15:30 prediction')",
                (dt.datetime.now(dt.UTC).isoformat(),))
        changed = 1
    con.commit()
    return changed


def migrate_v5(con: sqlite3.Connection) -> int:
    """Bring the store to v5: floor-aware effective export and reserve columns.

    Idempotent on purpose: each column is added only when absent, because SQLite
    has no ADD COLUMN IF NOT EXISTS. Safe to run repeatedly on a v5 store.
    """
    if schema_version(con) > SCHEMA_VERSION:
        raise RuntimeError(f"database is schema v{schema_version(con)}, code is at v{SCHEMA_VERSION}")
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
                (dt.datetime.now(dt.UTC).isoformat(),))
        changed = 1
    con.commit()
    return changed


def migrate_v6(con: sqlite3.Connection) -> int:
    """Bring the store to v6: standalone job_runs execution ledger (#6).

    Idempotent on purpose: CREATE TABLE/INDEX IF NOT EXISTS and version bump
    only when below 6. Refuses to touch a store newer than SCHEMA_VERSION.
    """
    if schema_version(con) > SCHEMA_VERSION:
        raise RuntimeError(f"database is schema v{schema_version(con)}, code is at v{SCHEMA_VERSION}")
    if not os.path.exists(SCHEMA_V6_PATH):
        raise RuntimeError(f"missing schema file: {SCHEMA_V6_PATH}")
    had_table = bool(
        con.execute(
            "select 1 from sqlite_master where type='table' and name='job_runs'"
        ).fetchone()
    )
    con.executescript(Path(SCHEMA_V6_PATH).read_text(encoding="utf-8"))
    changed = 0 if had_table else 1
    if schema_version(con) < 6:
        con.execute("pragma user_version = 6")
        with contextlib.suppress(sqlite3.Error):  # pre-v2 store with no migration table: version is enough
            con.execute(
                "insert or ignore into schema_migration (version, applied_at, description)"
                " values (6, ?, 'standalone job_runs execution history')",
                (dt.datetime.now(dt.UTC).isoformat(),))
        changed = 1
    con.commit()
    return changed


def ensure_schema(con: sqlite3.Connection) -> None:
    """Apply the schema files, base first, then the v4, v5, and v6 migrations.

    All schema scripts are idempotent (IF NOT EXISTS), so re-running upgrades an
    older store to the current version without touching existing rows.
    """
    con.executescript(Path(SCHEMA_PATH).read_text(encoding="utf-8"))
    if os.path.exists(PHASE2_SCHEMA_PATH):
        con.executescript(Path(PHASE2_SCHEMA_PATH).read_text(encoding="utf-8"))
    migrate_v4(con)
    migrate_v5(con)
    if os.path.exists(SCHEMA_V5_PATH):
        con.executescript(Path(SCHEMA_V5_PATH).read_text(encoding="utf-8"))
    migrate_v6(con)


def parse_ts(raw):
    if raw is None:
        return None
    if isinstance(raw, dt.datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=dt.UTC)
    text = str(raw).strip()
    if not text:
        return None
    try:
        stamp = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=dt.UTC)


def operating_day(raw) -> str | None:
    """The 02:00-02:00 Europe/London day, or None. Never a 1970 sentinel."""
    stamp = parse_ts(raw)
    if stamp is None:
        return None
    # Late import: common.py imports luxpower.db at its top, so a module-level
    # import back would cycle.
    from luxpower import common as _lpc
    return _lpc.operating_day_for(stamp).isoformat()


def coerce_float(value):
    s = "" if value is None else str(value).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def coerce_int(value):
    f = coerce_float(value)
    return None if f is None else int(f)


def coerce_flag(value):
    """CSV booleans are 'True'/'False' strings; anything else is unknown (NULL)."""
    s = "" if value is None else str(value).strip().lower()
    if s in ("true", "1", "t", "yes", "y"):
        return 1
    if s in ("false", "0", "f", "no", "n"):
        return 0
    return None


def _text(value):
    s = "" if value is None else str(value).strip()
    return s or None


def _epoch(record) -> str:
    if isinstance(record, dict):
        for key in ("bank_epoch", "BankEpoch"):
            if record.get(key):
                return str(record[key])
    return os.environ.get("LUXPOWER_BANK_EPOCH") or "unassigned"


def _upsert(con, table, cols, key, values):
    updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c not in key)
    sql = (f"insert into {table} ({','.join(cols)}) values ({','.join('?' * len(cols))})"
           + (f" on conflict({','.join(key)}) do update set {updates}" if updates else
              f" on conflict({','.join(key)}) do nothing"))
    con.execute(sql, values)


def upsert_history(con, record, epoch=None):
    """One row per run. Key (timestamp, execution_pass) keeps re-runs."""
    ts = _text(record.get("timestamp"))
    day = operating_day(ts)
    if ts is None or day is None:
        raise ValueError(f"history row without a usable timestamp: {ts!r}")
    cols = ["timestamp", "execution_pass", "operating_day", "inverter_sn", "bank_epoch",
            "physical_soc", "virtual_soc", "solar_forecast_today_kwh", "target_cutoff_soc",
            "ac_charge_action", "exportable_surplus_kwh", "export_target_watts",
            "arbitrage_viable", "estimated_savings_gbp", "status", "soc_drift_percent",
            "calibration_event", "forecast_parser_version", "anchor_soc", "anchor_source",
            "solar_calibration_factor", "calibration_days", "feasible", "code_version",
            "expected_soc_1530", "forced_discharge_reserve_soc"]
    _upsert(con, "optimizer_history", cols, ("timestamp", "execution_pass"), (
        ts, _text(record.get("execution_pass")) or "UNKNOWN", day,
        _text(record.get("inverter_sn")) or "2232005016",
        epoch or _epoch(record),
        coerce_float(record.get("physical_soc")), coerce_float(record.get("virtual_soc")),
        coerce_float(record.get("solar_forecast_today_kwh")), coerce_float(record.get("target_cutoff_soc")),
        _text(record.get("ac_charge_action")), coerce_float(record.get("exportable_surplus_kwh")),
        coerce_int(record.get("export_target_watts")), coerce_flag(record.get("arbitrage_viable")),
        coerce_float(record.get("estimated_savings_gbp")), _text(record.get("status")),
        coerce_float(record.get("soc_drift_percent")), coerce_flag(record.get("calibration_event")),
        _text(record.get("forecast_parser_version")), coerce_float(record.get("anchor_soc")),
        _text(record.get("anchor_source")), coerce_float(record.get("solar_calibration_factor")),
        coerce_int(record.get("calibration_days")), coerce_flag(record.get("feasible")),
        _text(record.get("code_version")), coerce_float(record.get("expected_soc_1530")),
        coerce_float(record.get("forced_discharge_reserve_soc"))))


def upsert_virtual_state(con, state, epoch=None):
    computed = _text(state.get("last_update")) or _text(state.get("computed_at"))
    day = operating_day(computed)
    if computed is None or day is None:
        raise ValueError(f"virtual state without a usable last_update: {computed!r}")
    execution_pass = _text(state.get("pass")) or "UNKNOWN"
    run = con.execute("select run_id from optimizer_history where timestamp=? and execution_pass=?",
                      (computed, execution_pass)).fetchone()
    _upsert(con, "virtual_battery_state",
            ["run_id", "operating_day", "execution_pass", "computed_at", "inverter_sn",
             "bank_epoch", "target_cutoff_soc", "virtual_soc_1530", "virtual_soc_end_of_day",
             "last_calibration_drift_pct", "last_calibration_event"],
            ("computed_at", "execution_pass"),
            (run[0] if run else None, day, execution_pass, computed,
             _text(state.get("inverter_sn")) or "2232005016", epoch or _epoch(state),
             coerce_float(state.get("target_cutoff_soc")),
             coerce_float(state.get("virtual_soc_1530")),
             coerce_float(state.get("virtual_soc_end_of_day")),
             coerce_float(state.get("last_calibration_drift_percent")),
             coerce_flag(state.get("last_calibration_event"))))


def upsert_trial(con, row, epoch=None):
    day = _text(row.get("operating_day"))
    if day is None:
        raise ValueError("trial row without an operating_day")
    cols = ["operating_day", "logged_at", "inverter_sn", "bank_epoch", "expected_solar_kwh",
            "actual_solar_kwh", "solar_err_pct", "expected_soc_1530", "actual_soc_1530",
            "soc_err_pts", "expected_export_kwh", "expected_export_effective_kwh",
            "actual_export_kwh_peak", "export_err_pct", "export_err_effective_pct",
            "actual_export_total_kwh", "export_outside_peak_kwh", "expected_savings_gbp",
            "actual_cash_gbp", "cash_err_gbp", "peak_import_kwh", "min_soc_evening",
            "floor_breach", "ac_charge_action_expected", "forecast_ok",
            "forecast_parser_version", "stage1_gate", "notes", "data_quality", "soc_liveness"]
    _upsert(con, "trial_log", cols, ("operating_day",), (
        day, _text(row.get("logged_at")), _text(row.get("inverter_sn")) or "2232005016",
        epoch or _epoch(row),
        coerce_float(row.get("expected_solar_kwh")), coerce_float(row.get("actual_solar_kwh")),
        coerce_float(row.get("solar_err_pct")), coerce_float(row.get("expected_soc_1530")),
        coerce_float(row.get("actual_soc_1530")), coerce_float(row.get("soc_err_pts")),
        coerce_float(row.get("expected_export_kwh")),
        coerce_float(row.get("expected_export_effective_kwh")),
        coerce_float(row.get("actual_export_kwh_peak")),
        coerce_float(row.get("export_err_pct")),
        coerce_float(row.get("export_err_effective_pct")),
        coerce_float(row.get("actual_export_total_kwh")),
        coerce_float(row.get("export_outside_peak_kwh")), coerce_float(row.get("expected_savings_gbp")),
        coerce_float(row.get("actual_cash_gbp")), coerce_float(row.get("cash_err_gbp")),
        coerce_float(row.get("peak_import_kwh")), coerce_float(row.get("min_soc_evening")),
        coerce_flag(row.get("floor_breach")), _text(row.get("ac_charge_action_expected")),
        coerce_flag(row.get("forecast_ok")), _text(row.get("forecast_parser_version")),
        _text(row.get("stage1_gate")), _text(row.get("notes")), _text(row.get("data_quality")),
        _text(row.get("soc_liveness"))))


def upsert_sync_state(con, state, source="luxpower_portal"):
    _upsert(con, "sync_state",
            ["source", "updated_at", "consecutive_rejections", "last_good_at", "last_good_soc",
             "last_rejected_at", "alert_sent", "last_attempts", "last_reason"],
            ("source",),
            (source, _text(state.get("updated_at")) or _text(state.get("last_good_at"))
             or dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat(),
             coerce_int(state.get("consecutive_rejections")), _text(state.get("last_good_at")),
             coerce_float(state.get("last_good_soc")), _text(state.get("last_rejected_at")),
             coerce_flag(state.get("alert_sent")), coerce_int(state.get("last_attempts")),
             _text(state.get("last_reason"))))


def upsert_heartbeat(con, state):
    """The heartbeat state is a key/value map, not one fault: it also carries the
    per-condition alert stamps and the pass-missing bookkeeping. Storing only
    known_fault would re-alert on a condition that had already been reported."""
    rows = 0
    for key, value in (state or {}).items():
        at = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat()
        if key == "known_fault" and isinstance(value, dict) and value.get("observed_at"):
            at = value["observed_at"]
        _upsert(con, "heartbeat_alert_state",
                ["condition_key", "alerted_at", "resolved_at", "meta_json"],
                ("condition_key",), (key, at, None, json.dumps(value, sort_keys=True)))
        rows += 1
    return rows


def replace_heartbeat(con, state):
    """Make the heartbeat state exactly `state`, dropping the keys that recovered.

    TASK-55: the JSON file was rewritten whole, so a key `check()` deleted (`del state[key]`
    on recovery) disappeared. `upsert_heartbeat` can only add, so the recovered key survived
    and the next run announced the same recovery again, for ever - the watchdog stopped being
    able to re-alert after a recovery. Mute rows share this table but are not state: they are
    left alone here, exactly as `replace_mutes` leaves state alone.
    """
    keep = set(state or {})
    dropped = 0
    for row in _rows(con, "select condition_key, meta_json from heartbeat_alert_state"):
        meta = json.loads(row["meta_json"] or "null")
        if isinstance(meta, dict) and meta.get("muted"):
            continue
        if row["condition_key"] not in keep:
            con.execute("delete from heartbeat_alert_state where condition_key = ?",
                        (row["condition_key"],))
            dropped += 1
    con.commit()
    return upsert_heartbeat(con, state), dropped


def upsert_mute(con, mute):
    """Accepts the file's [{"key":..,"muted_at":..}] list and a plain {key: ts} dict."""
    rows = 0
    if isinstance(mute, dict):
        mute = [{"key": k, "muted_at": v} for k, v in mute.items()]
    for entry in mute or []:
        key = _text(entry.get("key"))
        at = _text(entry.get("muted_at"))
        if key is None:
            continue
        _upsert(con, "heartbeat_alert_state",
                ["condition_key", "alerted_at", "resolved_at", "meta_json"],
                ("condition_key",),
                (key, at if isinstance(at, str) and parse_ts(at) else
                 dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat(),
                 None, json.dumps({"muted": True})))
        rows += 1
    return rows


def replace_mutes(con, mutes):
    """Make the mute set in the store exactly `mutes`, dropping the ones that cleared.

    TASK-54/55: `upsert_mute` can only add, but `save_mutes(list)` is a whole-set
    operation - the file it replaced was rewritten from scratch, so a mute that cleared
    disappeared. Without this the store accumulates mutes forever and a cleared event
    stays silent. Rows that are not mutes are left alone.
    """
    keep = set()
    if isinstance(mutes, dict):
        mutes = [{"key": k, "muted_at": v} for k, v in mutes.items()]
    for entry in mutes or []:
        key = _text(entry.get("key"))
        if key is not None:
            keep.add(key)
    dropped = 0
    rows = _rows(con, "select condition_key, meta_json from heartbeat_alert_state")
    for row in rows:
        meta = json.loads(row["meta_json"] or "null")
        if isinstance(meta, dict) and meta.get("muted") and row["condition_key"] not in keep:
            con.execute("delete from heartbeat_alert_state where condition_key = ?",
                        (row["condition_key"],))
            dropped += 1
    con.commit()
    return upsert_mute(con, mutes), dropped


AUDIT_KNOWN = {"action", "at", "inverter_sn", "parameter", "value_written", "before", "after",
               "read_back", "http", "response", "success_flag"}


def insert_audit(con, rec, raw=None):
    """Audit rows are never upserted or deduplicated by key: an append is a record."""
    text = raw if raw is not None else json.dumps(rec)
    exists = con.execute("select 1 from write_audit where raw_json = ?", (text,)).fetchone()
    if exists:
        return 0
    con.execute(
        "insert into write_audit (timestamp, inverter_sn, action, parameter, value_written,"
        " value_before, value_after, read_back, http_status, response_json, success_flag,"
        " raw_json, extra_json) values (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (_text(rec.get("at")) or dt.datetime.now(dt.UTC).isoformat(),
         _text(rec.get("inverter_sn")), _text(rec.get("action")) or "unknown",
         _text(rec.get("parameter")),
         None if rec.get("value_written") is None else str(rec["value_written"]),
         None if rec.get("before") is None else str(rec["before"]),
         None if rec.get("after") is None else json.dumps(rec["after"]),
         None if rec.get("read_back") is None else str(rec["read_back"]),
         coerce_int(rec.get("http")),
         None if rec.get("response") is None else json.dumps(rec["response"]),
         coerce_flag(rec.get("success_flag")), text,
         json.dumps({k: v for k, v in rec.items() if k not in AUDIT_KNOWN})))
    return 1


# --- Phase 2: forecast and shadow artifacts ---------------------------------
# Each entry mirrors one CSV one-for-one: the same columns, the same natural key.
# Columns are read from the file header at import time, so a header change fails
# loudly instead of writing into the wrong field; only the numeric column sets are
# declared here, because they decide the storage type.
PHASE2 = {
    "forecast_planes_capture": {
        "file": "forecast_planes_capture.csv",
        "key": ("captured_at", "entry_id"),
        "int": ("azimuth", "declination", "modules_power", "inverter_size", "hours"),
        "real": ("damping_morning", "damping_evening", "forecast_kwh"),
    },
    "forecast_planes_scores": {
        "file": "forecast_planes_scores.csv",
        "key": ("scored_at", "entry_id"),
        "int": ("hours_scored",),
        "real": ("forecast_kwh", "actual_kwh", "error_pct", "bias_ratio",
                 "morning_forecast_kwh", "morning_actual_kwh",
                 "evening_forecast_kwh", "evening_actual_kwh", "mae_w"),
    },
    "forecast_alt_scores": {
        "file": "forecast_alt_scores.csv",
        "key": ("scored_at", "operating_day"),
        "int": ("days_in_fit",),
        "real": ("ghi_kwh_m2", "k_used", "forecast_kwh", "actual_kwh", "error_pct"),
    },
    "forecast_live_shadow_capture": {
        "file": "forecast_live_shadow_capture.csv",
        "key": ("captured_at", "operating_day"),
        "int": ("forecast_parser_version", "v3_calibration_days", "fit_days"),
        "real": ("forecast_group_scale", "forecast_group_cap_w", "v3_calibration_factor",
                 "ghi_kwh_m2"),
    },
    "forecast_live_shadow_score": {
        "file": "forecast_live_shadow_score.csv",
        "key": ("scored_at", "operating_day"),
        "int": ("forecast_parser_version", "actual_coverage_hours", "fit_days",
                "v3_calibration_days"),
        "real": ("actual_kwh", "max_sample_gap_seconds", "ghi_kwh_m2", "v3_calibration_factor",
                 "forecast_solar_raw_kwh", "forecast_solar_raw_error_pct", "forecast_solar_kwh",
                 "forecast_solar_error_pct", "forecast_solar_hourly_mae_w"),
    },
    "luxpower_shadow_capture": {
        "file": "luxpower_shadow_capture.csv",
        "key": ("captured_at", "operating_day"),
        "int": ("forecast_parser_version", "forecast_hours"),
        "real": ("solar_forecast_kwh",),
    },
    "luxpower_shadow_score": {
        "file": "luxpower_shadow_score.csv",
        "key": ("computed_at", "operating_day"),
        "int": ("forecast_parser_version",),
        "real": ("solar_forecast_kwh", "solar_actual_kwh", "solar_error_pct",
                 "held_sample_seconds"),
    },
}


def _phase2_value(value, column, spec):
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    text = str(value).strip()
    if text == "":
        return None
    if column in spec["int"]:
        try:
            return int(float(text))
        except ValueError:
            return None
    if column in spec["real"]:
        try:
            return float(text)
        except ValueError:
            return None
    return value


def upsert_phase2_row(con, table, record):
    spec = PHASE2[table]
    cols = list(record.keys())
    key = [c for c in spec["key"] if c in cols]
    if not key:
        raise ValueError(f"{table}: record has no key column among {spec['key']}")
    placeholders = ",".join("?" * len(cols))
    update = ",".join(f"{c}=excluded.{c}" for c in cols if c not in key)
    sql = f"insert into {table} ({','.join(cols)}) values ({placeholders}) on conflict({','.join(key)})"
    # A record that carries nothing but its key has no column to update; without a clause
    # the statement is "on conflict(...)" and SQLite rejects it as incomplete input.
    sql += f" do update set {update}" if update else " do nothing"
    con.execute(sql, [_phase2_value(record[c], c, spec) for c in cols])
    return 1


def import_phase2(con, logs_dir, problems):
    """Import every phase-2 CSV. Returns {table: (read, keys)}."""
    out = {}
    for table, spec in PHASE2.items():
        path = os.path.join(logs_dir, spec["file"])
        read, keys = 0, []
        if not os.path.exists(path):
            problems.append(f"{table}: source missing ({spec['file']})")
            out[table] = (0, keys)
            continue
        with open(path, newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            header = list(reader.fieldnames or [])
            missing = [c for c in spec["key"] if c not in header]
            if missing:
                problems.append(f"{table}: source header lacks key column(s) {missing}")
                out[table] = (0, keys)
                continue
            table_cols = {r[1] for r in con.execute(f"pragma table_info({table})")}
            unknown = [c for c in header if c not in table_cols]
            if unknown:
                # A header the table does not know is schema drift: refuse the file
                # rather than write half a row into a mapping that no longer holds.
                problems.append(f"{table}: source header has column(s) the table does not: "
                                f"{unknown}")
                out[table] = (0, keys)
                continue
            for row in reader:
                if not any((v or "").strip() for v in row.values()):
                    continue
                read += 1
                keys.append(tuple((row.get(c) or "").strip() for c in spec["key"]))
                upsert_phase2_row(con, table, row)
        out[table] = (read, keys)
    return out


def phase2_rows(table, path=None):
    """The CSV-shaped rows for one phase-2 artifact, from its view."""
    if table not in PHASE2:
        raise KeyError(table)

    def run(con):
        return _rows(con, f"select * from v_{table}_csv")
    return _query(run, path)


def phase2_rows_safe(table, path=None):
    """phase2_rows with a CSV fallback: None means "read the file instead"."""
    if not phase2_available(table, path):
        warn_once(f"db read: {table} not in the store yet (schema v{SCHEMA_VERSION} "
                  "pending); using the CSV")
        return None
    return phase2_rows(table, path)


def phase2_available(table, path=None):
    """True when the store holds this artifact's table and view (i.e. v3 applied)."""
    def run(con):
        return con.execute("select 1 from sqlite_master where type='view' and name=?",
                           (f"v_{table}_csv",)).fetchone() is not None
    return bool(_query(run, path))


def upsert_solar_forecast_rows(con, rows):
    """Upsert a batch of solar_forecast_history rows in one transaction."""
    rows = list(rows or ())
    if not rows:
        return 0
    sql = (
        "insert into solar_forecast_history "
        "(generated_at, operating_day, target_ts, plane_group, model_source, "
        "model_version, parser_version, curve_kind, forecast_kwh) "
        "values (?,?,?,?,?,?,?,?,?) "
        "on conflict(generated_at, operating_day, target_ts, plane_group, model_source, curve_kind) "
        "do update set forecast_kwh=excluded.forecast_kwh, "
        "model_version=excluded.model_version, parser_version=excluded.parser_version"
    )
    con.executemany(
        sql,
        [
            (
                r["generated_at"],
                r["operating_day"],
                r["target_ts"],
                r["plane_group"],
                r["model_source"],
                r.get("model_version"),
                None if r.get("parser_version") in (None, "") else str(r["parser_version"]),
                r.get("curve_kind", "calibrated"),
                float(r["forecast_kwh"]),
            )
            for r in rows
        ],
    )
    return len(rows)


def upsert_solar_yield_rows(con, rows):
    """Upsert a batch of solar_yield_history rows in one transaction."""
    rows = list(rows or ())
    if not rows:
        return 0
    sql = (
        "insert into solar_yield_history "
        "(timestamp, sample_source, operating_day, inverter_sn, yield_kwh, "
        "held_sample_seconds, is_held, data_quality) "
        "values (?,?,?,?,?,?,?,?) "
        "on conflict(timestamp, sample_source) "
        "do update set yield_kwh=excluded.yield_kwh, "
        "held_sample_seconds=excluded.held_sample_seconds, "
        "data_quality=excluded.data_quality, "
        "is_held=excluded.is_held, "
        "operating_day=excluded.operating_day, "
        "inverter_sn=excluded.inverter_sn"
    )
    con.executemany(
        sql,
        [
            (
                r["timestamp"],
                r.get("sample_source", "ha_history"),
                r["operating_day"],
                r.get("inverter_sn") or "2232005016",
                float(r["yield_kwh"]),
                r.get("held_sample_seconds", 0),
                r.get("is_held"),
                r.get("data_quality"),
            )
            for r in rows
        ],
    )
    return len(rows)


def upsert_soc_history_rows(con, rows):
    """Upsert a batch of soc_history rows in one transaction."""
    rows = list(rows or ())
    if not rows:
        return 0
    sql = (
        "insert into soc_history "
        "(timestamp, sample_source, operating_day, execution_pass, run_id, "
        "inverter_sn, bank_epoch, physical_soc, virtual_soc, drift_pct, "
        "calibration_triggered, is_held, fresh_seconds, data_quality) "
        "values (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "on conflict(timestamp, sample_source) "
        "do update set physical_soc=excluded.physical_soc, "
        "is_held=excluded.is_held, "
        "fresh_seconds=excluded.fresh_seconds, "
        "data_quality=excluded.data_quality, "
        "operating_day=excluded.operating_day, "
        "inverter_sn=excluded.inverter_sn"
    )
    con.executemany(
        sql,
        [
            (
                _text(r.get("timestamp")),
                _text(r.get("sample_source")) or "ha_sync",
                _text(r.get("operating_day")),
                r.get("execution_pass"),
                r.get("run_id"),
                _text(r.get("inverter_sn")) or "2232005016",
                _epoch(r),
                coerce_float(r.get("physical_soc")),
                coerce_float(r.get("virtual_soc")),
                coerce_float(r.get("drift_pct")),
                r.get("calibration_triggered"),
                r.get("is_held"),
                r.get("fresh_seconds"),
                r.get("data_quality"),
            )
            for r in rows
        ],
    )
    return len(rows)


def _phase2_writer(table: str) -> Callable[[sqlite3.Connection, Any], Any]:
    def _write(con: sqlite3.Connection, payload: Any) -> Any:
        return upsert_phase2_row(con, table, payload)
    return _write


_MIRRORS: dict[str, Callable[[sqlite3.Connection, Any], Any]] = {
    **{_t: _phase2_writer(_t) for _t in PHASE2},
    "history": upsert_history,
    "virtual_state": upsert_virtual_state,
    "trial": upsert_trial,
    "sync_state": upsert_sync_state,
    "heartbeat": replace_heartbeat,
    "mute": replace_mutes,
    "audit": insert_audit,
    "solar_forecast": upsert_solar_forecast_rows,
    "solar_yield": upsert_solar_yield_rows,
    "soc_history": upsert_soc_history_rows,
}


def mirror(kind, payload, raw=None, path=None) -> bool:
    """Write one payload to the store. Returns True when it landed.

    TASK-54: this used to be a fail-soft mirror gated on `enabled()`, with the flat
    file as the authoritative copy. The store is the only writer now, so the gate is
    gone and `write()` below turns a False into a raise.
    """
    fn = _MIRRORS.get(kind)
    if fn is None:
        warn_once(f"db mirror: unknown kind {kind!r}")
        return False
    try:
        con = connect(path)
    except sqlite3.Error as exc:
        warn_once(f"db mirror: cannot open {db_path(path)}: {exc}")
        return False
    try:
        version = schema_version(con)
        if version < 2:
            warn_once(f"db mirror: {db_path(path)} is schema v{version}, expected v{SCHEMA_VERSION}; "
                      "mirroring skipped until it is migrated")
            return False
        if version < SCHEMA_VERSION and kind in PHASE2:
            # Additive upgrade window: the v2 database predates the phase-2 tables.
            has = con.execute("select 1 from sqlite_master where type='table' and name=?",
                              (kind,)).fetchone()
            if not has:
                warn_once(f"db mirror: {kind} needs schema v{SCHEMA_VERSION}; run the migration")
                return False
        if kind == "audit":
            insert_audit(con, payload, raw)
        else:
            fn(con, payload)
        con.commit()
        return True
    except (sqlite3.Error, ValueError) as exc:
        con.rollback()
        warn_once(f"db mirror ({kind}): {exc}")
        return False
    finally:
        con.close()


# --- Source import + parity -------------------------------------------------
# One implementation of "read the flat files into the DB", used by the historical
# migration and by the parity checker. A checker that re-implements the mapping
# only proves the checker agrees with itself.

def _csv_rows(path):
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


def import_history(con, path, epoch, problems):
    keys, read = [], 0
    for row in _csv_rows(path):
        read += 1
        ts = _text(row.get("timestamp"))
        if operating_day(ts) is None:
            problems.append(f"history: unusable timestamp {ts!r}")
            continue
        upsert_history(con, row, epoch)
        keys.append((ts, _text(row.get("execution_pass")) or "UNKNOWN"))
    return read, keys


def import_trial(con, path, epoch, problems):
    keys, read = [], 0
    for row in _csv_rows(path):
        read += 1
        day = _text(row.get("operating_day"))
        if operating_day(day) is None:
            problems.append(f"trial: unusable operating_day {day!r}")
            continue
        upsert_trial(con, row, epoch)
        keys.append(day)
    return read, keys


def import_virtual_state(con, path, epoch, problems):
    if not os.path.exists(path):
        return 0, []
    try:
        state = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        problems.append(f"virtual state: {exc}")
        return 0, []
    try:
        upsert_virtual_state(con, state, epoch)
    except ValueError as exc:
        problems.append(str(exc))
        return 0, []
    return 1, [(_text(state.get("last_update")) or _text(state.get("computed_at")),
                _text(state.get("pass")) or "UNKNOWN")]


def import_audit(con, path, problems):
    keys, read = [], 0
    if not os.path.exists(path):
        return 0, []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            text = line.strip()
            if not text:
                continue
            read += 1
            try:
                rec = json.loads(text)
            except ValueError:
                problems.append(f"audit: unparseable line {text[:60]!r}")
                continue
            if parse_ts(rec.get("at")) is None:
                problems.append(f"audit: unusable at {rec.get('at')!r}")
                continue
            insert_audit(con, rec, raw=text)
            keys.append(text)
    return read, keys


def import_sync_state(con, path, problems):
    if not os.path.exists(path):
        return 0, []
    try:
        state = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        problems.append(f"sync state: {exc}")
        return 0, []
    upsert_sync_state(con, state)
    return 1, ["luxpower_portal"]


def import_heartbeat(con, state_path, mute_path, problems):
    """The known-fault row and the muted keys live in one table, two files."""
    read, keys = 0, []
    if os.path.exists(state_path):
        try:
            payload = json.loads(Path(state_path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"heartbeat state: {exc}")
            payload = {}
        if payload:
            read += 1
            upsert_heartbeat(con, payload)
            # The state is a key/value map (known_fault, per-condition stamps,
            # pass-missing bookkeeping), so the stored rows are keyed by its keys.
            keys.extend(list(payload.keys()))
    if os.path.exists(mute_path):
        try:
            payload = json.loads(Path(mute_path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"alert mute: {exc}")
            payload = {}
        items = payload.get("muted") if isinstance(payload, dict) else payload
        items = items or []
        if items:
            read += 1
            upsert_mute(con, items)
            keys.extend(_text(m.get("key")) for m in items if isinstance(m, dict) and m.get("key"))
    return read, [k for k in keys if k]


SOURCES = (
    ("optimizer_history", "luxpower_optimizer_history.csv", import_history, "logs"),
    ("trial_log", "luxpower_optimizer_trial.csv", import_trial, "logs"),
    ("virtual_battery_state", ".virtual_battery_state.json", import_virtual_state, "live"),
    ("write_audit", "luxpower_write_audit.log", import_audit, "logs"),
    ("sync_state", ".luxpower_sync_state.json", import_sync_state, "live"),
    ("heartbeat_alert_state", ".luxpower_heartbeat_state.json", import_heartbeat, "live"),
)

# Columns compared by the parity check, and the key that identifies a row.
# Synthetic columns are excluded: sync_state.updated_at is stamped at write time.
PARITY: dict[str, tuple[Sequence[str], tuple[str, ...] | None]] = {
    "optimizer_history": (
        ("timestamp", "execution_pass"),
        ("timestamp", "execution_pass", "operating_day", "inverter_sn", "bank_epoch",
         "physical_soc", "virtual_soc", "solar_forecast_today_kwh", "target_cutoff_soc",
         "ac_charge_action", "exportable_surplus_kwh", "export_target_watts", "arbitrage_viable",
         "estimated_savings_gbp", "status", "soc_drift_percent", "calibration_event",
         "forecast_parser_version", "anchor_soc", "anchor_source", "solar_calibration_factor",
         "calibration_days", "feasible", "code_version")),
    "trial_log": (
        ("operating_day",),
        ("operating_day", "logged_at", "inverter_sn", "bank_epoch", "expected_solar_kwh",
         "actual_solar_kwh", "solar_err_pct", "expected_soc_1530", "actual_soc_1530",
         "soc_err_pts", "expected_export_kwh", "actual_export_kwh_peak", "export_err_pct",
         "actual_export_total_kwh", "export_outside_peak_kwh", "expected_savings_gbp",
         "actual_cash_gbp", "cash_err_gbp", "peak_import_kwh", "min_soc_evening",
         "floor_breach", "ac_charge_action_expected", "forecast_ok",
         "forecast_parser_version", "stage1_gate", "notes", "data_quality", "soc_liveness")),
    "virtual_battery_state": (
        ("computed_at", "execution_pass"),
        ("operating_day", "execution_pass", "computed_at", "inverter_sn", "bank_epoch",
         "target_cutoff_soc", "virtual_soc_1530", "virtual_soc_end_of_day",
         "last_calibration_drift_pct", "last_calibration_event")),
    "write_audit": (
        ("raw_json",),
        ("timestamp", "inverter_sn", "action", "parameter", "value_written", "value_before",
         "value_after", "read_back", "http_status", "response_json", "success_flag", "raw_json")),
    "sync_state": (
        ("source",),
        ("source", "consecutive_rejections", "last_good_at", "last_good_soc",
         "last_rejected_at", "alert_sent", "last_attempts", "last_reason")),
    "heartbeat_alert_state": (
        ("condition_key",),
        ("condition_key", "alerted_at", "resolved_at", "meta_json")),
}


for _table, _spec in PHASE2.items():
    PARITY[_table] = (_spec["key"], None)


def _canon(value):
    if value is None:
        return None
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    text = str(value).strip()
    if text == "":
        return None
    try:
        return round(float(text), 6)
    except ValueError:
        return text


def _dump(con, table, cols, key):
    if cols is None:
        cols = tuple(r[1] for r in con.execute(f"pragma table_info({table})"))
    rows = {}
    for row in con.execute(f"select {','.join(cols)} from {table}"):
        record = {c: _canon(v) for c, v in zip(cols, row, strict=True)}
        rows[tuple(record[k] for k in key)] = record
    return rows


def _call_source(con, table, fn, path, live_dir, epoch, problems):
    """Dispatch on the source, not on argcount guessing."""
    if fn is import_heartbeat:
        return import_heartbeat(con, path, os.path.join(live_dir, ".luxpower_alert_mute.json"), problems)
    if fn in (import_audit, import_sync_state):
        return fn(con, path, problems)
    return fn(con, path, epoch, problems)


def import_all(con, live_dir, logs_dir, epoch="unassigned"):
    """Read every phase-1 source into `con`.

    Returns (report, problems) where report rows are
    (table, source, read, stored, missing, status) and `missing` is the count of
    source keys absent from the table after the import - the reconciliation the
    migration refuses to lose silently.
    """
    dirs = {"logs": logs_dir, "live": live_dir}
    report, problems = [], []
    for table, name, fn, where in SOURCES:
        path = os.path.join(dirs[where], name)
        if not os.path.exists(path):
            report.append((table, name, 0, 0, 0, "skipped"))
            continue
        read, keys = _call_source(con, table, fn, path, live_dir, epoch, problems)
        key, _ = PARITY[table]
        stored_rows = _dump(con, table, key, key)
        def as_key(k):
            return k if isinstance(k, tuple) else (k,)
        missing = [k for k in set(keys) if as_key(k) not in stored_rows]
        report.append((table, name, read, len(set(keys)), len(missing), "ok" if read else "skipped"))

    imported = import_phase2(con, logs_dir, problems)
    for table, (read, keys) in imported.items():
        key = PHASE2[table]["key"]
        stored_rows = _dump(con, table, None, key)
        missing = [k for k in set(keys) if k not in stored_rows]
        report.append((table, PHASE2[table]["file"], read, len(set(keys)), len(missing),
                       "ok" if read else "skipped"))
    return report, problems


def parity(con, live_dir, logs_dir, epoch="unassigned"):
    """Compare the real DB with a fresh in-memory import of the flat files.

    Returns (result, problems) where result maps table ->
    (source_rows, missing_in_db, field_diffs, db_only_rows, samples).
    """
    mem = sqlite3.connect(":memory:")
    try:
        mem.execute("pragma foreign_keys = ON")
        ensure_schema(mem)
        _, problems = import_all(mem, live_dir, logs_dir, epoch)
        result = {}
        for table, (key, cols) in PARITY.items():
            want = _dump(mem, table, cols, key)
            have = _dump(con, table, cols, key)
            missing = [k for k in want if k not in have]
            diffs = [k for k in want if k in have and want[k] != have[k]]
            extra = [k for k in have if k not in want]
            samples = [(k, {c: (want[k][c], have[k].get(c)) for c in cols
                            if want[k][c] != have[k].get(c)}) for k in diffs[:3]]
            result[table] = (len(want), len(missing), len(diffs), len(extra), samples)
    finally:
        mem.close()
    return result, problems


# --- Read paths (stage 3) --------------------------------------------------
# Each reader returns exactly what the flat file returned, so a consumer switch
# is one line and an A/B test can compare like with like. The CSV views already
# render booleans as 'True'/'False' and are ordered by the CSV's own columns.

def _rows(con, sql, params=()):
    cur = con.execute(sql, params)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row, strict=True)) for row in cur]


def _query(fn, path=None):
    con = connect(path)
    try:
        if schema_version(con) < MIN_SCHEMA_VERSION:
            raise RuntimeError(f"database {db_path(path)} is schema v{schema_version(con)}, "
                               f"expected at least v{MIN_SCHEMA_VERSION}; run `python3 luxpower_db.py migrate`")
        return fn(con)
    finally:
        con.close()


def history_rows(path=None):
    """History as the CSV would render it (v_optimizer_history_csv, 21 columns)."""
    return _query(lambda con: _rows(con, "select * from v_optimizer_history_csv"), path)


def reserve_by_day(path=None):
    """operating_day -> forced_discharge_reserve_soc for the PASS_2 row, straight from the table."""
    def run(con):
        have = {row[1] for row in con.execute("pragma table_info(optimizer_history)")}
        if "forced_discharge_reserve_soc" not in have:
            return {}
        rows = con.execute(
            "select operating_day, forced_discharge_reserve_soc from optimizer_history"
            " where execution_pass = 'PASS_2_EVENING'"
            " order by timestamp asc"
        ).fetchall()
        return {day: val for day, val in rows if val is not None}
    return _query(run, path)


def trial_rows(path=None):
    """Trial log as the CSV would render it (v_trial_csv, 26 columns)."""
    return _query(lambda con: _rows(con, "select * from v_trial_csv"), path)


def trial_grading_rows(path=None):
    """Trial grading rows (v_trial_grading): raw+effective companion to the 26-column published view."""
    return _query(lambda con: _rows(con, "select * from v_trial_grading"), path)


def virtual_state(path=None):
    """The .virtual_battery_state.json payload; absent keys stay absent, not None."""
    def run(con):
        row = con.execute(
            "select computed_at, execution_pass, target_cutoff_soc, virtual_soc_1530,"
            " virtual_soc_end_of_day, last_calibration_drift_pct, last_calibration_event"
            " from v_virtual_state_latest").fetchone()
        if row is None:
            return {}
        state = {"last_update": row[0], "pass": row[1]}
        for key, value in (("target_cutoff_soc", row[2]), ("virtual_soc_1530", row[3]),
                           ("virtual_soc_end_of_day", row[4]),
                           ("last_calibration_drift_percent", row[5])):
            if value is not None:
                state[key] = value
        if row[6] is not None:
            state["last_calibration_event"] = bool(row[6])
        return state
    return _query(run, path)


def sync_state(path=None, source="luxpower_portal"):
    """The .luxpower_sync_state.json payload."""
    def run(con):
        row = con.execute(
            "select consecutive_rejections, last_good_at, last_good_soc, last_rejected_at,"
            " alert_sent, last_attempts, last_reason from sync_state where source = ?",
            (source,)).fetchone()
        if row is None:
            return {}
        return {"consecutive_rejections": row[0] or 0, "last_good_at": row[1],
                "last_good_soc": row[2], "last_rejected_at": row[3],
                "alert_sent": bool(row[4]), "last_attempts": row[5], "last_reason": row[6] or ""}
    return _query(run, path)


def heartbeat_state(path=None):
    """The .luxpower_heartbeat_state.json payload, rebuilt from its key/value rows."""
    def run(con):
        state = {}
        for row in _rows(con, "select condition_key, alerted_at, meta_json from heartbeat_alert_state"):
            meta = json.loads(row["meta_json"] or "null")
            if isinstance(meta, dict) and meta.get("muted"):
                continue
            if row["condition_key"] == "known_fault" and isinstance(meta, dict):
                meta = dict(meta, observed_at=row["alerted_at"])
            state[row["condition_key"]] = meta
        return state
    return _query(run, path)


def mutes(path=None):
    """The .luxpower_alert_mute.json list payload."""
    def run(con):
        rows = _rows(con, "select condition_key, alerted_at, meta_json from heartbeat_alert_state")
        out = []
        for row in rows:
            meta = json.loads(row["meta_json"] or "null")
            # A heartbeat-state row stores a scalar (an alert timestamp), not an object.
            # Calling .get on it raised AttributeError and broke every mutes() read as
            # soon as the heartbeat had written any state.
            if isinstance(meta, dict) and meta.get("muted"):
                out.append({"key": row["condition_key"], "muted_at": row["alerted_at"]})
        return out
    return _query(run, path)


def forecast_curve(operating_day, plane_group="EW", model_source="forecast.solar",
                   curve_kind="calibrated", path=None):
    """Latest generated_at forecast curve for (operating_day, plane_group, model_source, curve_kind)."""
    day_str = operating_day.isoformat() if hasattr(operating_day, "isoformat") else str(operating_day)

    def run(con):
        rows = _rows(
            con,
            "select forecast_id, generated_at, operating_day, target_ts, plane_group,"
            " model_source, model_version, parser_version, curve_kind, forecast_kwh"
            " from solar_forecast_history"
            " where operating_day = ? and plane_group = ? and model_source = ? and curve_kind = ?"
            " order by target_ts",
            (day_str, plane_group, model_source, curve_kind),
        )
        if not rows:
            return []
        latest = max(
            {r["generated_at"] for r in rows},
            key=lambda g: (parse_ts(g) or dt.datetime.min.replace(tzinfo=dt.UTC), g),
        )
        return [r for r in rows if r["generated_at"] == latest]

    return _query(run, path)


def yield_day(operating_day, path=None):
    """Hourly solar yield rows for `operating_day`, preferring ha_history over ha_lts per timestamp."""
    day_str = operating_day.isoformat() if hasattr(operating_day, "isoformat") else str(operating_day)

    def run(con):
        rows = _rows(
            con,
            "select timestamp, sample_source, operating_day, inverter_sn, yield_kwh,"
            " held_sample_seconds, is_held, data_quality"
            " from solar_yield_history"
            " where operating_day = ?"
            " order by timestamp",
            (day_str,),
        )
        rank = {"ha_history": 0, "ha_lts": 1}
        best = {}
        for row in rows:
            ts = row["timestamp"]
            if ts not in best or rank.get(row["sample_source"], 2) < rank.get(best[ts]["sample_source"], 2):
                best[ts] = row
        return [best[ts] for ts in sorted(best)]

    return _query(run, path)


def _ensure_post_analysis_table(con: sqlite3.Connection) -> None:
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS post_analysis (
            day                TEXT PRIMARY KEY,
            expected_solar_kwh REAL,
            actual_solar_kwh   REAL,
            delta_solar_kwh    REAL,
            expected_load_kwh  REAL,
            actual_load_kwh    REAL,
            delta_load_kwh     REAL,
            expected_soc_pct   REAL,
            actual_soc_pct     REAL,
            delta_soc_pct      REAL,
            expected_gbp           REAL,
            expected_gbp_effective REAL,
            realized_gbp           REAL,
            realization_ratio      REAL,
            data_quality           TEXT,
            updated_at             TEXT
        )
        """
    )


def upsert_post_analysis(row: dict, db_path: str | None = None) -> None:
    """Upsert a post_analysis row keyed by day."""
    day_val = row.get("day")
    if day_val is not None and hasattr(day_val, "isoformat"):
        day_val = day_val.isoformat()
    day = _text(day_val)
    if day is None:
        raise ValueError("post_analysis row without a day")
    updated_at = (
        _text(row.get("updated_at"))
        or dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat()
    )
    cols = [
        "day",
        "expected_solar_kwh",
        "actual_solar_kwh",
        "delta_solar_kwh",
        "expected_load_kwh",
        "actual_load_kwh",
        "delta_load_kwh",
        "expected_soc_pct",
        "actual_soc_pct",
        "delta_soc_pct",
        "expected_gbp",
        "expected_gbp_effective",
        "realized_gbp",
        "realization_ratio",
        "data_quality",
        "updated_at",
    ]
    values = (
        day,
        coerce_float(row.get("expected_solar_kwh")),
        coerce_float(row.get("actual_solar_kwh")),
        coerce_float(row.get("delta_solar_kwh")),
        coerce_float(row.get("expected_load_kwh")),
        coerce_float(row.get("actual_load_kwh")),
        coerce_float(row.get("delta_load_kwh")),
        coerce_float(row.get("expected_soc_pct")),
        coerce_float(row.get("actual_soc_pct")),
        coerce_float(row.get("delta_soc_pct")),
        coerce_float(row.get("expected_gbp")),
        coerce_float(row.get("expected_gbp_effective")),
        coerce_float(row.get("realized_gbp")),
        coerce_float(row.get("realization_ratio")),
        _text(row.get("data_quality")) or "MEASURED",
        updated_at,
    )
    con = connect(db_path)
    try:
        _ensure_post_analysis_table(con)
        _upsert(con, "post_analysis", cols, ("day",), values)
        con.commit()
    finally:
        con.close()


def post_analysis_rows(db_path: str | None = None) -> list[dict]:
    """Return all post_analysis rows ordered by day ASC."""
    def run(con):
        _ensure_post_analysis_table(con)
        return _rows(con, "select * from post_analysis order by day asc")
    return _query(run, db_path)


# --- Write paths (stage 4) -------------------------------------------------

def write(kind, payload, raw=None, path=None):
    """Write one payload to the store, raising if it did not land.

    There is no second copy any more (TASK-54), so a failed write must fail the pass
    loudly: losing a history row silently is the one outcome this migration cannot
    accept.
    """
    ok = mirror(kind, payload, raw=raw, path=path)
    if not ok:
        raise RuntimeError(f"sqlite write failed for {kind!r}")
    return ok


# --- Standalone job_runs ledger (schema v6 / #6) ----------------------------

def insert_job_run(
    con: sqlite3.Connection,
    *,
    job_id: str,
    started_at: str,
    finished_at: str | None,
    duration_ms: int | None,
    status: str,
    exit_code: int | None,
    stdout_tail: str | None,
    stderr_tail: str | None,
    code_version: str | None,
) -> int:
    """Insert one job execution row into an open v6+ connection (caller commits)."""
    cur = con.execute(
        "insert into job_runs"
        " (job_id, started_at, finished_at, duration_ms, status, exit_code,"
        "  stdout_tail, stderr_tail, code_version)"
        " values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            job_id,
            started_at,
            finished_at,
            duration_ms,
            status,
            exit_code,
            stdout_tail,
            stderr_tail,
            code_version,
        ),
    )
    return int(cur.lastrowid or 0)


def record_job_run(
    path: str | None = None,
    *,
    job_id: str,
    started_at: str,
    finished_at: str | None,
    duration_ms: int | None,
    status: str,
    exit_code: int | None,
    stdout_tail: str | None,
    stderr_tail: str | None,
    code_version: str | None,
) -> int | None:
    """Persist one job run to luxpower.db without ever auto-creating or auto-migrating."""
    target = db_path(path)
    if not os.path.exists(target):
        warn_once(f"job_runs write skipped: no store at {target} (run `python3 -m luxpower.db migrate`)")
        return None
    con = connect(target)
    try:
        ver = schema_version(con)
        if ver < 6:
            warn_once(
                f"job_runs write skipped: {target} is schema v{ver}, needs v6 "
                "(run `python3 -m luxpower.db migrate`)"
            )
            return None
        row_id = insert_job_run(
            con,
            job_id=job_id,
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=duration_ms,
            status=status,
            exit_code=exit_code,
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
            code_version=code_version,
        )
        con.commit()
        return row_id
    finally:
        con.close()


def recent_job_runs(
    path: str | None = None,
    *,
    job_id: str | None = None,
    since_utc: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Read recent job_runs rows in read-only mode (newest first)."""
    target = db_path(path)
    if not os.path.isfile(target):
        return []
    uri = f"{Path(os.path.abspath(target)).as_uri()}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        con.row_factory = sqlite3.Row
        has_table = con.execute(
            "select 1 from sqlite_master where type='table' and name='job_runs'"
        ).fetchone()
        if not has_table:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if job_id is not None:
            clauses.append("job_id = ?")
            params.append(job_id)
        if since_utc is not None:
            clauses.append("started_at >= ?")
            params.append(since_utc)
        where = f" where {' and '.join(clauses)}" if clauses else ""
        sql = f"select * from job_runs{where} order by started_at desc, id desc limit ?"
        params.append(int(limit))
        return [dict(r) for r in con.execute(sql, params)]
    finally:
        con.close()


def prune_job_runs(
    con: sqlite3.Connection,
    retention_days_by_job: dict[str, int] | None = None,
    *,
    default_days: int = 180,
    now: dt.datetime | None = None,
) -> int:
    """Delete aged job_runs rows per job retention policy; returns rows deleted."""
    if now is None:
        now_utc = dt.datetime.now(dt.UTC)
    elif now.tzinfo is None:
        now_utc = now.replace(tzinfo=dt.UTC)
    else:
        now_utc = now.astimezone(dt.UTC)
    policy = retention_days_by_job or {}
    job_ids = [r[0] for r in con.execute("select distinct job_id from job_runs")]
    deleted = 0
    for jid in job_ids:
        days = int(policy.get(jid, default_days))
        cutoff = (now_utc - dt.timedelta(days=days)).isoformat()
        cur = con.execute(
            "delete from job_runs where job_id = ? and started_at < ?",
            (jid, cutoff),
        )
        deleted += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    if deleted:
        con.commit()
    return deleted


_BACKUP_LABEL_RE = re.compile(r"\A[A-Za-z0-9._-]+\Z")
_BACKUP_IGNORED_SUFFIXES = ("-shm", "-wal", "-journal", ".tmp")


def _cleanup_tmp_backup(tmp_path: Path | None) -> None:
    if tmp_path is None:
        return
    for sidecar in ("", "-wal", "-shm", "-journal"):
        with contextlib.suppress(OSError):
            Path(f"{tmp_path}{sidecar}").unlink()


def backup_db(
    src_path: str | None = None,
    dest_dir: str | None = None,
    *,
    output_path: str | None = None,
    label: str | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Take an atomic, PRAGMA quick_check-verified online SQLite backup of luxpower.db.

    Opens the source strictly read-only (`?mode=ro`) so it never auto-creates,
    mutates, or migrates the live store. Writes to a uniquely named temporary
    sibling file, verifies integrity, closes both SQLite connections before
    renaming, and atomically replaces into
    `<backups>/luxpower.db.bak.<YYYYMMDDTHHMMSSZ>[-<label>]`.
    """
    src = os.path.abspath(db_path(src_path))
    if os.path.isdir(src):
        raise IsADirectoryError(f"source database path is a directory: {src}")
    if not os.path.isfile(src):
        raise FileNotFoundError(f"source database not found: {src}")
    if os.path.getsize(src) == 0:
        raise sqlite3.DatabaseError(f"source database is empty (0 bytes): {src}")

    if label is not None and (
        not isinstance(label, str)
        or not label
        or label in {".", ".."}
        or not _BACKUP_LABEL_RE.match(label)
        or label.endswith(_BACKUP_IGNORED_SUFFIXES)
        or ".tmp." in label
    ):
        raise ValueError(f"invalid backup label {label!r}: use only [A-Za-z0-9._-]+")
    if output_path is not None and label is not None:
        raise ValueError("cannot specify both output_path and label")

    if now is None:
        now_utc = dt.datetime.now(dt.UTC)
    elif now.tzinfo is None:
        now_utc = now.replace(tzinfo=dt.UTC)
    else:
        now_utc = now.astimezone(dt.UTC)
    ts_str = now_utc.strftime("%Y%m%dT%H%M%SZ")

    if output_path is not None:
        dest = Path(os.path.abspath(output_path))
    else:
        src_p = Path(src)
        if dest_dir is not None:
            target_dir = Path(os.path.abspath(dest_dir))
        else:
            env_backup = (os.environ.get("LUXPOWER_BACKUP_DIR") or "").strip()
            env_data = (os.environ.get("LUXPOWER_DATA_DIR") or "").strip()
            if env_backup:
                target_dir = Path(os.path.abspath(env_backup))
            elif env_data:
                target_dir = Path(os.path.abspath(env_data)) / "backups"
            elif src_p.parent.name == "logs":
                target_dir = src_p.parent.parent / "backups"
            else:
                target_dir = src_p.parent / "backups"
        suffix = f"{ts_str}-{label}" if label is not None else ts_str
        dest = target_dir / f"{src_p.name}.bak.{suffix}"

    if dest.exists():
        raise FileExistsError(f"backup target already exists: {dest}")

    src_uri = f"{Path(src).as_uri()}?mode=ro"
    src_con = sqlite3.connect(src_uri, uri=True, timeout=30.0)
    tmp_path: Path | None = None
    dst_con: sqlite3.Connection | None = None
    succeeded = False
    try:
        try:
            # Validate readable SQLite header/schema before creating target dirs or temp files
            ver_row = src_con.execute("PRAGMA user_version").fetchone()
            user_ver = int(ver_row[0]) if ver_row else 0

            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = dest.parent / f"{dest.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
            dst_con = sqlite3.connect(str(tmp_path), timeout=30.0)
            src_con.backup(dst_con)
            check_row = dst_con.execute("PRAGMA quick_check").fetchone()
            if not check_row or str(check_row[0]).lower() != "ok":
                raise sqlite3.DatabaseError(f"backup PRAGMA quick_check failed: {check_row!r}")
        finally:
            if dst_con is not None:
                with contextlib.suppress(sqlite3.Error):
                    dst_con.close()
            with contextlib.suppress(sqlite3.Error):
                src_con.close()

        assert tmp_path is not None
        os.replace(str(tmp_path), str(dest))
        succeeded = True
    finally:
        if not succeeded:
            _cleanup_tmp_backup(tmp_path)

    return {
        "path": str(dest),
        "source": src,
        "bytes": dest.stat().st_size,
        "user_version": user_ver,
        "timestamp": now_utc.isoformat(),
    }


if __name__ == "__main__":
    # Migration entry point. There is no other production path to ensure_schema now
    # that the one-off ETL tools are retired, so a store that is behind must be
    # brought forward deliberately, with the caller taking the backup first.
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
    _con = connect(target)
    try:
        before = schema_version(_con)
        print(f"{target}: schema v{before}")
        if args.action == "migrate":
            ensure_schema(_con)
            print(f"{target}: schema v{schema_version(_con)} (expected v{SCHEMA_VERSION})")
    finally:
        _con.close()
