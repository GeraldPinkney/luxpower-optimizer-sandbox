"""Isolated legacy CSV/flat-file import and parity helpers (TASK-54/55 migration).

Retained while `tests/fixtures/store_sample/` and `verify_daily_catchup.py`
exercise flat-file import and parity checks against the SQLite store.
"""

from __future__ import annotations

import csv
import json
import os
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from luxpower.store import migrations as _mig
from luxpower.store import writers as _writers


def _csv_rows(path: str) -> list[dict[str, Any]]:
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


def import_history(
    con: sqlite3.Connection,
    path: str,
    epoch: str,
    problems: list[str],
) -> tuple[int, list[tuple[str | None, str]]]:
    keys: list[tuple[str | None, str]] = []
    read = 0
    for row in _csv_rows(path):
        read += 1
        ts = _writers._text(row.get("timestamp"))
        if _writers.operating_day(ts) is None:
            problems.append(f"history: unusable timestamp {ts!r}")
            continue
        _writers.upsert_history(con, row, epoch)
        keys.append((ts, _writers._text(row.get("execution_pass")) or "UNKNOWN"))
    return read, keys


def import_trial(
    con: sqlite3.Connection,
    path: str,
    epoch: str,
    problems: list[str],
) -> tuple[int, list[str]]:
    keys: list[str] = []
    read = 0
    for row in _csv_rows(path):
        read += 1
        day = _writers._text(row.get("operating_day"))
        if day is None or _writers.operating_day(day) is None:
            problems.append(f"trial: unusable operating_day {day!r}")
            continue
        _writers.upsert_trial(con, row, epoch)
        keys.append(day)
    return read, keys


def import_virtual_state(
    con: sqlite3.Connection,
    path: str,
    epoch: str,
    problems: list[str],
) -> tuple[int, list[tuple[str | None, str]]]:
    if not os.path.exists(path):
        return 0, []
    try:
        state = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        problems.append(f"virtual state: {exc}")
        return 0, []
    try:
        _writers.upsert_virtual_state(con, state, epoch)
    except ValueError as exc:
        problems.append(str(exc))
        return 0, []
    return 1, [
        (
            _writers._text(state.get("last_update")) or _writers._text(state.get("computed_at")),
            _writers._text(state.get("pass")) or "UNKNOWN",
        )
    ]


def import_audit(
    con: sqlite3.Connection,
    path: str,
    problems: list[str],
) -> tuple[int, list[str]]:
    keys: list[str] = []
    read = 0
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
            if _writers.parse_ts(rec.get("at")) is None:
                problems.append(f"audit: unusable at {rec.get('at')!r}")
                continue
            _writers.insert_audit(con, rec, raw=text, dedupe_raw=True)
            keys.append(text)
    return read, keys


def import_sync_state(
    con: sqlite3.Connection,
    path: str,
    problems: list[str],
) -> tuple[int, list[str]]:
    if not os.path.exists(path):
        return 0, []
    try:
        state = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        problems.append(f"sync state: {exc}")
        return 0, []
    _writers.upsert_sync_state(con, state)
    return 1, ["luxpower_portal"]


def import_heartbeat(
    con: sqlite3.Connection,
    state_path: str,
    mute_path: str,
    problems: list[str],
) -> tuple[int, list[str]]:
    """The known-fault row and the muted keys live in one table, two files."""
    read = 0
    keys: list[Any] = []
    if os.path.exists(state_path):
        try:
            payload = json.loads(Path(state_path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"heartbeat state: {exc}")
            payload = {}
        if payload:
            read += 1
            _writers.upsert_heartbeat(con, payload)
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
            _writers.upsert_mute(con, items)
            keys.extend(_writers._text(m.get("key")) for m in items if isinstance(m, dict) and m.get("key"))
    return read, [k for k in keys if k]


def import_phase2(
    con: sqlite3.Connection,
    logs_dir: str,
    problems: list[str],
) -> dict[str, tuple[int, list[tuple[str, ...]]]]:
    """Import every phase-2 CSV. Returns {table: (read, keys)}."""
    out: dict[str, tuple[int, list[tuple[str, ...]]]] = {}
    for table, spec in _writers.PHASE2.items():
        path = os.path.join(logs_dir, spec["file"])
        read = 0
        keys: list[tuple[str, ...]] = []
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
                problems.append(f"{table}: source header has column(s) the table does not: {unknown}")
                out[table] = (0, keys)
                continue
            for row in reader:
                if not any((v or "").strip() for v in row.values()):
                    continue
                read += 1
                keys.append(tuple((row.get(c) or "").strip() for c in spec["key"]))
                _writers.upsert_phase2_row(con, table, row)
        out[table] = (read, keys)
    return out


SOURCES: tuple[tuple[str, str, Any, str], ...] = (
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
        (
            "timestamp",
            "execution_pass",
            "operating_day",
            "inverter_sn",
            "bank_epoch",
            "physical_soc",
            "virtual_soc",
            "solar_forecast_today_kwh",
            "target_cutoff_soc",
            "ac_charge_action",
            "exportable_surplus_kwh",
            "export_target_watts",
            "arbitrage_viable",
            "estimated_savings_gbp",
            "status",
            "soc_drift_percent",
            "calibration_event",
            "forecast_parser_version",
            "anchor_soc",
            "anchor_source",
            "solar_calibration_factor",
            "calibration_days",
            "feasible",
            "code_version",
        ),
    ),
    "trial_log": (
        ("operating_day",),
        (
            "operating_day",
            "logged_at",
            "inverter_sn",
            "bank_epoch",
            "expected_solar_kwh",
            "actual_solar_kwh",
            "solar_err_pct",
            "expected_soc_1530",
            "actual_soc_1530",
            "soc_err_pts",
            "expected_export_kwh",
            "actual_export_kwh_peak",
            "export_err_pct",
            "actual_export_total_kwh",
            "export_outside_peak_kwh",
            "expected_savings_gbp",
            "actual_cash_gbp",
            "cash_err_gbp",
            "peak_import_kwh",
            "min_soc_evening",
            "floor_breach",
            "ac_charge_action_expected",
            "forecast_ok",
            "forecast_parser_version",
            "stage1_gate",
            "notes",
            "data_quality",
            "soc_liveness",
        ),
    ),
    "virtual_battery_state": (
        ("computed_at", "execution_pass"),
        (
            "operating_day",
            "execution_pass",
            "computed_at",
            "inverter_sn",
            "bank_epoch",
            "target_cutoff_soc",
            "virtual_soc_1530",
            "virtual_soc_end_of_day",
            "last_calibration_drift_pct",
            "last_calibration_event",
        ),
    ),
    "write_audit": (
        ("raw_json",),
        (
            "timestamp",
            "inverter_sn",
            "action",
            "parameter",
            "value_written",
            "value_before",
            "value_after",
            "read_back",
            "http_status",
            "response_json",
            "success_flag",
            "raw_json",
        ),
    ),
    "sync_state": (
        ("source",),
        (
            "source",
            "consecutive_rejections",
            "last_good_at",
            "last_good_soc",
            "last_rejected_at",
            "alert_sent",
            "last_attempts",
            "last_reason",
        ),
    ),
    "heartbeat_alert_state": (
        ("condition_key",),
        ("condition_key", "alerted_at", "resolved_at", "meta_json"),
    ),
}

for _table, _spec in _writers.PHASE2.items():
    PARITY[_table] = (_spec["key"], None)


def _canon(value: Any) -> Any:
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


def _dump(
    con: sqlite3.Connection,
    table: str,
    cols: Sequence[str] | None,
    key: Sequence[str],
) -> dict[tuple[Any, ...], dict[str, Any]]:
    if cols is None:
        cols = tuple(r[1] for r in con.execute(f"pragma table_info({table})"))
    rows: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in con.execute(f"select {','.join(cols)} from {table}"):  # noqa: S608  # allowlisted SQL identifiers with bound params
        record = {c: _canon(v) for c, v in zip(cols, row, strict=True)}
        rows[tuple(record[k] for k in key)] = record
    return rows


def _call_source(
    con: sqlite3.Connection,
    table: str,
    fn: Any,
    path: str,
    live_dir: str,
    epoch: str,
    problems: list[str],
) -> tuple[int, list[Any]]:
    """Dispatch on the source, not on argcount guessing."""
    if fn is import_heartbeat:
        return import_heartbeat(con, path, os.path.join(live_dir, ".luxpower_alert_mute.json"), problems)
    if fn in (import_audit, import_sync_state):
        return fn(con, path, problems)
    return fn(con, path, epoch, problems)


def import_all(
    con: sqlite3.Connection,
    live_dir: str,
    logs_dir: str,
    epoch: str = "unassigned",
) -> tuple[list[tuple[str, str, int, int, int, str]], list[str]]:
    """Read every phase-1 and phase-2 flat-file source into `con`."""
    dirs = {"logs": logs_dir, "live": live_dir}
    report: list[tuple[str, str, int, int, int, str]] = []
    problems: list[str] = []
    for table, name, fn, where in SOURCES:
        path = os.path.join(dirs[where], name)
        if not os.path.exists(path):
            report.append((table, name, 0, 0, 0, "skipped"))
            continue
        read, keys = _call_source(con, table, fn, path, live_dir, epoch, problems)
        key, _ = PARITY[table]
        stored_rows = _dump(con, table, key, key)

        def as_key(k: Any) -> tuple[Any, ...]:
            return k if isinstance(k, tuple) else (k,)

        missing = [k for k in set(keys) if as_key(k) not in stored_rows]
        report.append((table, name, read, len(set(keys)), len(missing), "ok" if read else "skipped"))

    imported = import_phase2(con, logs_dir, problems)
    for table, (read, keys) in imported.items():
        key = _writers.PHASE2[table]["key"]
        stored_rows = _dump(con, table, None, key)
        missing = [k for k in set(keys) if k not in stored_rows]
        report.append(
            (
                table,
                _writers.PHASE2[table]["file"],
                read,
                len(set(keys)),
                len(missing),
                "ok" if read else "skipped",
            )
        )
    return report, problems


def parity(
    con: sqlite3.Connection,
    live_dir: str,
    logs_dir: str,
    epoch: str = "unassigned",
) -> tuple[dict[str, tuple[int, int, int, int, list[Any]]], list[str]]:
    """Compare the real DB with a fresh in-memory import of the flat files.

    Returns (result, problems) where result maps table ->
    (source_rows, missing_in_db, field_diffs, db_only_rows, samples).
    """
    mem = sqlite3.connect(":memory:")
    try:
        mem.execute("pragma foreign_keys = ON")
        _mig.ensure_schema(mem)
        _, problems = import_all(mem, live_dir, logs_dir, epoch)
        result: dict[str, tuple[int, int, int, int, list[Any]]] = {}
        for table, (key, cols) in PARITY.items():
            want = _dump(mem, table, cols, key)
            have = _dump(con, table, cols, key)
            missing = [k for k in want if k not in have]
            diffs = [k for k in want if k in have and want[k] != have[k]]
            extra = [k for k in have if k not in want]
            col_names = cols or tuple(next(iter(want.values())).keys()) if want else ()
            samples = [
                (k, {c: (want[k][c], have[k].get(c)) for c in col_names if want[k][c] != have[k].get(c)})
                for k in diffs[:3]
            ]
            result[table] = (len(want), len(missing), len(diffs), len(extra), samples)
    finally:
        mem.close()
    return result, problems
