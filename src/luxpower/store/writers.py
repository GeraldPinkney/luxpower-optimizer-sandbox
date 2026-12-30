"""SQLite row coercion helpers, table upserts, mirror/write dispatchers, and job_runs writers."""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
from collections.abc import Callable
from typing import Any

from luxpower import config as _cfg
from luxpower.store import connection as _conn
from luxpower.store import migrations as _mig


def parse_ts(raw: Any) -> dt.datetime | None:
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


def operating_day(raw: Any) -> str | None:
    """The 02:00-02:00 Europe/London day, or None. Never a 1970 sentinel."""
    stamp = parse_ts(raw)
    if stamp is None:
        return None
    # Late import: common.py imports luxpower.db at its top, so a module-level
    # import back would cycle.
    from luxpower import common as _lpc

    return _lpc.operating_day_for(stamp).isoformat()


def coerce_float(value: Any) -> float | None:
    s = "" if value is None else str(value).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def coerce_int(value: Any) -> int | None:
    f = coerce_float(value)
    return None if f is None else int(f)


def coerce_flag(value: Any) -> int | None:
    """CSV booleans are 'True'/'False' strings; anything else is unknown (NULL)."""
    s = "" if value is None else str(value).strip().lower()
    if s in ("true", "1", "t", "yes", "y"):
        return 1
    if s in ("false", "0", "f", "no", "n"):
        return 0
    return None


def _text(value: Any) -> str | None:
    s = "" if value is None else str(value).strip()
    return s or None


def _epoch(record: Any) -> str:
    if isinstance(record, dict):
        for key in ("bank_epoch", "BankEpoch"):
            if record.get(key):
                return str(record[key])
    return os.environ.get("LUXPOWER_BANK_EPOCH") or "unassigned"


def _upsert(
    con: sqlite3.Connection,
    table: str,
    cols: list[str],
    key: tuple[str, ...],
    values: tuple[Any, ...],
) -> None:
    updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c not in key)
    sql = (
        f"insert into {table} ({','.join(cols)}) values ({','.join('?' * len(cols))})"  # noqa: S608  # allowlisted SQL identifiers with bound params
        + (
            f" on conflict({','.join(key)}) do update set {updates}"
            if updates
            else f" on conflict({','.join(key)}) do nothing"
        )
    )
    con.execute(sql, values)


def upsert_history(con: sqlite3.Connection, record: dict[str, Any], epoch: str | None = None) -> None:
    """One row per run. Key (timestamp, execution_pass) keeps re-runs."""
    ts = _text(record.get("timestamp"))
    day = operating_day(ts)
    if ts is None or day is None:
        raise ValueError(f"history row without a usable timestamp: {ts!r}")
    cols = [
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
        "expected_bill_delta_gbp",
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
        "expected_soc_1530",
        "forced_discharge_reserve_soc",
        "load_profile_source",
    ]
    _upsert(
        con,
        "optimizer_history",
        cols,
        ("timestamp", "execution_pass"),
        (
            ts,
            _text(record.get("execution_pass")) or "UNKNOWN",
            day,
            _text(record.get("inverter_sn")) or _cfg.DEFAULT_INVERTER_SERIAL,
            epoch or _epoch(record),
            coerce_float(record.get("physical_soc")),
            coerce_float(record.get("virtual_soc")),
            coerce_float(record.get("solar_forecast_today_kwh")),
            coerce_float(record.get("target_cutoff_soc")),
            _text(record.get("ac_charge_action")),
            coerce_float(record.get("exportable_surplus_kwh")),
            coerce_int(record.get("export_target_watts")),
            coerce_flag(record.get("arbitrage_viable")),
            coerce_float(record.get("estimated_savings_gbp")),
            coerce_float(record.get("expected_bill_delta_gbp")),
            _text(record.get("status")),
            coerce_float(record.get("soc_drift_percent")),
            coerce_flag(record.get("calibration_event")),
            _text(record.get("forecast_parser_version")),
            coerce_float(record.get("anchor_soc")),
            _text(record.get("anchor_source")),
            coerce_float(record.get("solar_calibration_factor")),
            coerce_int(record.get("calibration_days")),
            coerce_flag(record.get("feasible")),
            _text(record.get("code_version")),
            coerce_float(record.get("expected_soc_1530")),
            coerce_float(record.get("forced_discharge_reserve_soc")),
            _text(record.get("load_profile_source")),
        ),
    )


def upsert_virtual_state(con: sqlite3.Connection, state: dict[str, Any], epoch: str | None = None) -> None:
    computed = _text(state.get("last_update")) or _text(state.get("computed_at"))
    day = operating_day(computed)
    if computed is None or day is None:
        raise ValueError(f"virtual state without a usable last_update: {computed!r}")
    execution_pass = _text(state.get("pass")) or "UNKNOWN"
    run = con.execute(
        "select run_id from optimizer_history where timestamp=? and execution_pass=?",
        (computed, execution_pass),
    ).fetchone()
    _upsert(
        con,
        "virtual_battery_state",
        [
            "run_id",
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
        ],
        ("computed_at", "execution_pass"),
        (
            run[0] if run else None,
            day,
            execution_pass,
            computed,
            _text(state.get("inverter_sn")) or _cfg.DEFAULT_INVERTER_SERIAL,
            epoch or _epoch(state),
            coerce_float(state.get("target_cutoff_soc")),
            coerce_float(state.get("virtual_soc_1530")),
            coerce_float(state.get("virtual_soc_end_of_day")),
            coerce_float(state.get("last_calibration_drift_percent")),
            coerce_flag(state.get("last_calibration_event")),
        ),
    )


def upsert_trial(con: sqlite3.Connection, row: dict[str, Any], epoch: str | None = None) -> None:
    day = _text(row.get("operating_day"))
    if day is None:
        raise ValueError("trial row without an operating_day")
    cols = [
        "operating_day",
        "logged_at",
        "inverter_sn",
        "bank_epoch",
        "expected_solar_kwh",
        "expected_solar_raw_kwh",
        "actual_solar_kwh",
        "solar_err_pct",
        "expected_soc_1530",
        "actual_soc_1530",
        "soc_err_pts",
        "expected_export_kwh",
        "expected_export_effective_kwh",
        "actual_export_kwh_peak",
        "export_err_pct",
        "export_err_effective_pct",
        "actual_export_total_kwh",
        "export_outside_peak_kwh",
        "expected_savings_gbp",
        "expected_bill_delta_gbp",
        "actual_bill_gbp",
        "baseline_bill_gbp",
        "bill_delta_gbp",
        "actual_cash_gbp",
        "cash_err_gbp",
        "peak_import_kwh",
        "min_soc_evening",
        "floor_breach",
        "ac_charge_action_expected",
        "forecast_ok",
        "forecast_parser_version",
        "grading_version",
        "stage1_gate",
        "notes",
        "data_quality",
        "soc_liveness",
    ]
    _upsert(
        con,
        "trial_log",
        cols,
        ("operating_day",),
        (
            day,
            _text(row.get("logged_at")),
            _text(row.get("inverter_sn")) or _cfg.DEFAULT_INVERTER_SERIAL,
            epoch or _epoch(row),
            coerce_float(row.get("expected_solar_kwh")),
            coerce_float(row.get("expected_solar_raw_kwh")),
            coerce_float(row.get("actual_solar_kwh")),
            coerce_float(row.get("solar_err_pct")),
            coerce_float(row.get("expected_soc_1530")),
            coerce_float(row.get("actual_soc_1530")),
            coerce_float(row.get("soc_err_pts")),
            coerce_float(row.get("expected_export_kwh")),
            coerce_float(row.get("expected_export_effective_kwh")),
            coerce_float(row.get("actual_export_kwh_peak")),
            coerce_float(row.get("export_err_pct")),
            coerce_float(row.get("export_err_effective_pct")),
            coerce_float(row.get("actual_export_total_kwh")),
            coerce_float(row.get("export_outside_peak_kwh")),
            coerce_float(row.get("expected_savings_gbp")),
            coerce_float(row.get("expected_bill_delta_gbp")),
            coerce_float(row.get("actual_bill_gbp")),
            coerce_float(row.get("baseline_bill_gbp")),
            coerce_float(row.get("bill_delta_gbp")),
            coerce_float(row.get("actual_cash_gbp")),
            coerce_float(row.get("cash_err_gbp")),
            coerce_float(row.get("peak_import_kwh")),
            coerce_float(row.get("min_soc_evening")),
            coerce_flag(row.get("floor_breach")),
            _text(row.get("ac_charge_action_expected")),
            coerce_flag(row.get("forecast_ok")),
            _text(row.get("forecast_parser_version")),
            coerce_int(row.get("grading_version")),
            _text(row.get("stage1_gate")),
            _text(row.get("notes")),
            _text(row.get("data_quality")),
            _text(row.get("soc_liveness")),
        ),
    )


def upsert_sync_state(con: sqlite3.Connection, state: dict[str, Any], source: str = "luxpower_portal") -> None:
    _upsert(
        con,
        "sync_state",
        [
            "source",
            "updated_at",
            "consecutive_rejections",
            "last_good_at",
            "last_good_soc",
            "last_rejected_at",
            "alert_sent",
            "last_attempts",
            "last_reason",
        ],
        ("source",),
        (
            source,
            _text(state.get("updated_at"))
            or _text(state.get("last_good_at"))
            or dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat(),
            coerce_int(state.get("consecutive_rejections")),
            _text(state.get("last_good_at")),
            coerce_float(state.get("last_good_soc")),
            _text(state.get("last_rejected_at")),
            coerce_flag(state.get("alert_sent")),
            coerce_int(state.get("last_attempts")),
            _text(state.get("last_reason")),
        ),
    )


def upsert_heartbeat(con: sqlite3.Connection, state: dict[str, Any] | None) -> int:
    """The heartbeat state is a key/value map, not one fault: it also carries the
    per-condition alert stamps and the pass-missing bookkeeping. Storing only
    known_fault would re-alert on a condition that had already been reported."""
    rows = 0
    for key, value in (state or {}).items():
        at = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat()
        if key == "known_fault" and isinstance(value, dict) and value.get("observed_at"):
            at = value["observed_at"]
        _upsert(
            con,
            "heartbeat_alert_state",
            ["condition_key", "alerted_at", "resolved_at", "meta_json"],
            ("condition_key",),
            (key, at, None, json.dumps(value, sort_keys=True)),
        )
        rows += 1
    return rows


def replace_heartbeat(con: sqlite3.Connection, state: dict[str, Any] | None) -> tuple[int, int]:
    """Make the heartbeat state exactly `state`, dropping the keys that recovered.

    TASK-55: the JSON file was rewritten whole, so a key `check()` deleted (`del state[key]`
    on recovery) disappeared. `upsert_heartbeat` can only add, so the recovered key survived
    and the next run announced the same recovery again, for ever - the watchdog stopped being
    able to re-alert after a recovery. Mute rows share this table but are not state: they are
    left alone here, exactly as `replace_mutes` leaves state alone.
    """
    keep = set(state or {})
    dropped = 0
    for row in _conn._rows(con, "select condition_key, meta_json from heartbeat_alert_state"):
        meta = json.loads(row["meta_json"] or "null")
        if isinstance(meta, dict) and meta.get("muted"):
            continue
        if row["condition_key"] not in keep:
            con.execute(
                "delete from heartbeat_alert_state where condition_key = ?",
                (row["condition_key"],),
            )
            dropped += 1
    return upsert_heartbeat(con, state), dropped


def upsert_mute(con: sqlite3.Connection, mute: Any) -> int:
    """Accepts the file's [{"key":..,"muted_at":..}] list and a plain {key: ts} dict."""
    rows = 0
    if isinstance(mute, dict):
        mute = [{"key": k, "muted_at": v} for k, v in mute.items()]
    for entry in mute or []:
        key = _text(entry.get("key"))
        at = _text(entry.get("muted_at"))
        if key is None:
            continue
        _upsert(
            con,
            "heartbeat_alert_state",
            ["condition_key", "alerted_at", "resolved_at", "meta_json"],
            ("condition_key",),
            (
                key,
                at
                if isinstance(at, str) and parse_ts(at)
                else dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat(),
                None,
                json.dumps({"muted": True}),
            ),
        )
        rows += 1
    return rows


def replace_mutes(con: sqlite3.Connection, mutes: Any) -> tuple[int, int]:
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
    rows = _conn._rows(con, "select condition_key, meta_json from heartbeat_alert_state")
    for row in rows:
        meta = json.loads(row["meta_json"] or "null")
        if isinstance(meta, dict) and meta.get("muted") and row["condition_key"] not in keep:
            con.execute(
                "delete from heartbeat_alert_state where condition_key = ?",
                (row["condition_key"],),
            )
            dropped += 1
    return upsert_mute(con, mutes), dropped


AUDIT_KNOWN = {
    "action",
    "at",
    "inverter_sn",
    "parameter",
    "value_written",
    "before",
    "after",
    "read_back",
    "http",
    "response",
    "success_flag",
}


def insert_audit(
    con: sqlite3.Connection,
    rec: dict[str, Any],
    raw: str | None = None,
    *,
    dedupe_raw: bool = False,
) -> int:
    """Append a write_audit row.

    Live appends never deduplicate (`dedupe_raw=False`); legacy flat-file ETL
    re-imports opt into `dedupe_raw=True` for idempotency (#79).
    """
    text = raw if raw is not None else json.dumps(rec)
    if dedupe_raw:
        exists = con.execute("select 1 from write_audit where raw_json = ?", (text,)).fetchone()
        if exists:
            return 0
    con.execute(
        "insert into write_audit (timestamp, inverter_sn, action, parameter, value_written,"
        " value_before, value_after, read_back, http_status, response_json, success_flag,"
        " raw_json, extra_json) values (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            _text(rec.get("at")) or dt.datetime.now(dt.UTC).isoformat(),
            _text(rec.get("inverter_sn")),
            _text(rec.get("action")) or "unknown",
            _text(rec.get("parameter")),
            None if rec.get("value_written") is None else str(rec["value_written"]),
            None if rec.get("before") is None else str(rec["before"]),
            None if rec.get("after") is None else json.dumps(rec["after"]),
            None if rec.get("read_back") is None else str(rec["read_back"]),
            coerce_int(rec.get("http")),
            None if rec.get("response") is None else json.dumps(rec["response"]),
            coerce_flag(rec.get("success_flag")),
            text,
            json.dumps({k: v for k, v in rec.items() if k not in AUDIT_KNOWN}),
        ),
    )
    return 1


# --- Phase 2: forecast and shadow artifacts ---------------------------------
PHASE2: dict[str, dict[str, Any]] = {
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
        "real": (
            "forecast_kwh",
            "actual_kwh",
            "error_pct",
            "bias_ratio",
            "morning_forecast_kwh",
            "morning_actual_kwh",
            "evening_forecast_kwh",
            "evening_actual_kwh",
            "mae_w",
        ),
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
        "real": (
            "forecast_group_scale",
            "forecast_group_cap_w",
            "v3_calibration_factor",
            "ghi_kwh_m2",
        ),
    },
    "forecast_live_shadow_score": {
        "file": "forecast_live_shadow_score.csv",
        "key": ("scored_at", "operating_day"),
        "int": (
            "forecast_parser_version",
            "actual_coverage_hours",
            "fit_days",
            "v3_calibration_days",
        ),
        "real": (
            "actual_kwh",
            "max_sample_gap_seconds",
            "ghi_kwh_m2",
            "v3_calibration_factor",
            "forecast_solar_raw_kwh",
            "forecast_solar_raw_error_pct",
            "forecast_solar_kwh",
            "forecast_solar_error_pct",
            "forecast_solar_hourly_mae_w",
        ),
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
        "real": (
            "solar_forecast_kwh",
            "solar_actual_kwh",
            "solar_error_pct",
            "held_sample_seconds",
        ),
    },
}


def _phase2_value(value: Any, column: str, spec: dict[str, Any]) -> Any:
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


def upsert_phase2_row(con: sqlite3.Connection, table: str, record: dict[str, Any]) -> int:
    spec = PHASE2[table]
    cols = list(record.keys())
    valid_cols = {row[1] for row in con.execute(f"pragma table_info({table})")}
    unknown_cols = [c for c in cols if c not in valid_cols]
    if unknown_cols:
        raise ValueError(f"{table}: unknown column(s): {', '.join(unknown_cols)}")
    key = [c for c in spec["key"] if c in cols]
    if not key:
        raise ValueError(f"{table}: record has no key column among {spec['key']}")
    placeholders = ",".join("?" * len(cols))
    update = ",".join(f"{c}=excluded.{c}" for c in cols if c not in key)
    sql = f"insert into {table} ({','.join(cols)}) values ({placeholders}) on conflict({','.join(key)})"  # noqa: S608  # allowlisted SQL identifiers with bound params
    # A record that carries nothing but its key has no column to update; without a clause
    # the statement is "on conflict(...)" and SQLite rejects it as incomplete input.
    sql += f" do update set {update}" if update else " do nothing"
    con.execute(sql, [_phase2_value(record[c], c, spec) for c in cols])
    return 1


def upsert_solar_forecast_rows(con: sqlite3.Connection, rows: Any) -> int:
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


def upsert_solar_yield_rows(con: sqlite3.Connection, rows: Any) -> int:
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
                r.get("inverter_sn") or _cfg.DEFAULT_INVERTER_SERIAL,
                float(r["yield_kwh"]),
                r.get("held_sample_seconds", 0),
                r.get("is_held"),
                r.get("data_quality"),
            )
            for r in rows
        ],
    )
    return len(rows)


def upsert_soc_history_rows(con: sqlite3.Connection, rows: Any) -> int:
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
                _text(r.get("inverter_sn")) or _cfg.DEFAULT_INVERTER_SERIAL,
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


def upsert_post_analysis(row: dict[str, Any], db_path: str | None = None) -> None:
    """Upsert a post_analysis row keyed by day."""
    day_val = row.get("day")
    if day_val is not None and hasattr(day_val, "isoformat"):
        day_val = day_val.isoformat()
    day = _text(day_val)
    if day is None:
        raise ValueError("post_analysis row without a day")
    updated_at = _text(row.get("updated_at")) or dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat()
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
        "expected_bill_delta_gbp",
        "actual_bill_gbp",
        "baseline_bill_gbp",
        "bill_delta_gbp",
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
        coerce_float(row.get("expected_bill_delta_gbp")),
        coerce_float(row.get("actual_bill_gbp")),
        coerce_float(row.get("baseline_bill_gbp")),
        coerce_float(row.get("bill_delta_gbp")),
        coerce_float(row.get("realized_gbp")),
        coerce_float(row.get("realization_ratio")),
        _text(row.get("data_quality")) or "MEASURED",
        updated_at,
    )
    target = _conn.db_path(db_path)
    if not os.path.exists(target):
        raise FileNotFoundError(f"database {target} does not exist; run `python3 -m luxpower.db migrate --create`")
    con = _conn.connect(target)
    try:
        version = _mig.schema_version(con)
        if version < 8:
            raise RuntimeError(
                f"database {target} is schema v{version}, expected at least v8 for post_analysis; "
                "run `python3 -m luxpower.db migrate`"
            )
        _upsert(con, "post_analysis", cols, ("day",), values)
        con.commit()
    finally:
        con.close()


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


def _schema_drift_hint(target: str, version: int, expected_ver: int) -> str:
    return f"database at {target} is schema v{version}, expected v{expected_ver}; run 'python3 -m luxpower.db migrate'"


def _is_schema_operational_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "no column named" in msg or "no such column" in msg or "no such table" in msg


def _mirror_with_reason(
    kind: str,
    payload: Any,
    raw: str | None = None,
    path: str | None = None,
    *,
    schema_version_expected: int | None = None,
) -> tuple[bool, str]:
    """Write one payload to the store, returning `(ok, reason)`."""
    expected_ver = _mig.SCHEMA_VERSION if schema_version_expected is None else schema_version_expected
    fn = _MIRRORS.get(kind)
    if fn is None:
        reason = f"unknown kind {kind!r}"
        _conn.warn_once(f"db mirror: {reason}")
        return False, reason
    target = _conn.db_path(path)
    if not os.path.exists(target):
        reason = f"{target} does not exist; run `python3 -m luxpower.db migrate --create`"
        _conn.warn_once(f"db mirror: {reason}")
        return False, reason
    try:
        con = _conn.connect(target)
    except sqlite3.Error as exc:
        reason = f"cannot open {target}: {exc}"
        _conn.warn_once(f"db mirror: {reason}")
        return False, reason
    version: int | None = None
    try:
        version = _mig.schema_version(con)
        if version < 2:
            reason = _schema_drift_hint(target, version, expected_ver)
            _conn.warn_once(f"db mirror: {reason}; mirroring skipped until it is migrated")
            return False, reason
        if version < expected_ver and kind in PHASE2:
            # Additive upgrade window: the v2 database predates the phase-2 tables.
            has = con.execute(
                "select 1 from sqlite_master where type='table' and name=?",
                (kind,),
            ).fetchone()
            if not has:
                hint = _schema_drift_hint(target, version, expected_ver)
                reason = f"{kind} needs schema v{expected_ver}; {hint}"
                _conn.warn_once(f"db mirror: {reason}")
                return False, reason
        if kind == "audit":
            inserted = insert_audit(con, payload, raw)
            if not inserted:
                con.rollback()
                reason = "insert_audit inserted 0 rows"
                _conn.warn_once(f"db mirror (audit): {reason}")
                return False, reason
        else:
            fn(con, payload)
        con.commit()
        return True, ""
    except (sqlite3.Error, ValueError) as exc:
        con.rollback()
        if version is not None and version != expected_ver and _is_schema_operational_error(exc):
            reason = f"{exc} ({_schema_drift_hint(target, version, expected_ver)})"
        else:
            reason = str(exc)
        _conn.warn_once(f"db mirror ({kind}): {reason}")
        return False, reason
    finally:
        con.close()


def mirror(
    kind: str,
    payload: Any,
    raw: str | None = None,
    path: str | None = None,
    *,
    schema_version_expected: int | None = None,
) -> bool:
    """Write one payload to the store. Returns True when it landed.

    TASK-54: this used to be a fail-soft mirror gated on `enabled()`, with the flat
    file as the authoritative copy. The store is the only writer now, so the gate is
    gone and `write()` below turns a False into a raise.
    """
    ok, _reason = _mirror_with_reason(
        kind, payload, raw=raw, path=path, schema_version_expected=schema_version_expected
    )
    return ok


def write(
    kind: str,
    payload: Any,
    raw: str | None = None,
    path: str | None = None,
    *,
    schema_version_expected: int | None = None,
) -> bool:
    """Write one payload to the store, raising if it did not land.

    There is no second copy any more (TASK-54), so a failed write must fail the pass
    loudly: losing a history row silently is the one outcome this migration cannot
    accept.
    """
    ok, reason = _mirror_with_reason(kind, payload, raw=raw, path=path, schema_version_expected=schema_version_expected)
    if not ok:
        detail = f": {reason}" if reason else ""
        raise RuntimeError(f"sqlite write failed for {kind!r}{detail}")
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
    target = _conn.db_path(path)
    if not os.path.exists(target):
        _conn.warn_once(f"job_runs write skipped: no store at {target} (run `python3 -m luxpower.db migrate`)")
        return None
    con = _conn.connect(target)
    try:
        ver = _mig.schema_version(con)
        if ver < 6:
            _conn.warn_once(
                f"job_runs write skipped: {target} is schema v{ver}, needs v6 (run `python3 -m luxpower.db migrate`)"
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
