"""Read-only SQLite query helpers used by monitors, trial log, post-analysis, and preflight."""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
from collections.abc import Callable
from typing import Any
from zoneinfo import ZoneInfo

from luxpower.store import connection as _conn
from luxpower.store import migrations as _mig
from luxpower.store import writers as _writers


def _query(
    fn: Callable[[sqlite3.Connection], Any],
    path: str | None = None,
    *,
    min_schema_version: int | None = None,
) -> Any:
    min_ver = _mig.MIN_SCHEMA_VERSION if min_schema_version is None else min_schema_version
    con = _conn.connect_readonly(path, row_factory=None)
    try:
        if _mig.schema_version(con) < min_ver:
            raise RuntimeError(
                f"database {_conn.db_path(path)} is schema v{_mig.schema_version(con)}, "
                f"expected at least v{min_ver}; run `python3 -m luxpower.db migrate`"
            )
        return fn(con)
    finally:
        con.close()


def phase2_rows(
    table: str,
    path: str | None = None,
    *,
    min_schema_version: int | None = None,
) -> list[dict[str, Any]]:
    """The CSV-shaped rows for one phase-2 artifact, from its view."""
    if table not in _writers.PHASE2:
        raise KeyError(table)

    def run(con: sqlite3.Connection) -> list[dict[str, Any]]:
        return _conn._rows(con, f"select * from v_{table}_csv")  # noqa: S608  # allowlisted SQL identifiers with bound params

    return _query(run, path, min_schema_version=min_schema_version)


def phase2_available(
    table: str,
    path: str | None = None,
    *,
    min_schema_version: int | None = None,
) -> bool:
    """True when the store holds this artifact's table and view (i.e. v3 applied)."""

    def run(con: sqlite3.Connection) -> bool:
        return (
            con.execute(
                "select 1 from sqlite_master where type='view' and name=?",
                (f"v_{table}_csv",),
            ).fetchone()
            is not None
        )

    return bool(_query(run, path, min_schema_version=min_schema_version))


def phase2_rows_safe(
    table: str,
    path: str | None = None,
    *,
    min_schema_version: int | None = None,
    schema_version_expected: int | None = None,
) -> list[dict[str, Any]] | None:
    """phase2_rows with a CSV fallback: None means "read the file instead"."""
    expected_ver = _mig.SCHEMA_VERSION if schema_version_expected is None else schema_version_expected
    if not phase2_available(table, path, min_schema_version=min_schema_version):
        _conn.warn_once(
            f"db read: {table} not in the store yet (schema v{expected_ver} "
            "pending); using the CSV"
        )
        return None
    return phase2_rows(table, path, min_schema_version=min_schema_version)


def history_rows(path: str | None = None, *, min_schema_version: int | None = None) -> list[dict[str, Any]]:
    """History as the CSV would render it (v_optimizer_history_csv, 21 columns)."""
    return _query(
        lambda con: _conn._rows(con, "select * from v_optimizer_history_csv"),
        path,
        min_schema_version=min_schema_version,
    )


def history_table_rows(
    path: str | None = None,
    *,
    min_schema_version: int | None = None,
) -> list[dict[str, Any]]:
    """Full `optimizer_history` table rows ordered chronologically (includes v7 columns beyond v_optimizer_history_csv)."""
    return _query(
        lambda con: _conn._rows(con, "select * from optimizer_history order by timestamp asc, run_id asc"),
        path,
        min_schema_version=min_schema_version,
    )


def reserve_by_day(path: str | None = None, *, min_schema_version: int | None = None) -> dict[str, Any]:
    """operating_day -> forced_discharge_reserve_soc for the latest PASS_2 row per day.

    Days whose latest PASS_2_EVENING row has NULL reserve are omitted so an earlier
    non-NULL value on the same day is never resurrected (#80).
    """

    def run(con: sqlite3.Connection) -> dict[str, Any]:
        have = {row[1] for row in con.execute("pragma table_info(optimizer_history)")}
        if "forced_discharge_reserve_soc" not in have:
            return {}
        rows = con.execute(
            "select operating_day, forced_discharge_reserve_soc from optimizer_history"
            " where execution_pass = 'PASS_2_EVENING'"
            " order by timestamp asc, run_id asc"
        ).fetchall()
        latest = {day: val for day, val in rows}
        return {day: val for day, val in latest.items() if val is not None}

    return _query(run, path, min_schema_version=min_schema_version)


def trial_rows(path: str | None = None, *, min_schema_version: int | None = None) -> list[dict[str, Any]]:
    """Trial log as the CSV would render it (v_trial_csv, 26 columns)."""
    return _query(
        lambda con: _conn._rows(con, "select * from v_trial_csv"),
        path,
        min_schema_version=min_schema_version,
    )


def trial_grading_rows(
    path: str | None = None,
    *,
    min_schema_version: int | None = None,
) -> list[dict[str, Any]]:
    """Trial grading rows (v_trial_grading): raw+effective companion to the 26-column published view."""
    return _query(
        lambda con: _conn._rows(con, "select * from v_trial_grading"),
        path,
        min_schema_version=min_schema_version,
    )


def trial_table_rows(
    path: str | None = None,
    *,
    min_schema_version: int | None = None,
) -> list[dict[str, Any]]:
    """Full `trial_log` table rows ordered by operating_day (includes v5/v7 columns beyond v_trial_csv)."""
    return _query(
        lambda con: _conn._rows(con, "select * from trial_log order by operating_day asc"),
        path,
        min_schema_version=min_schema_version,
    )


def pass1_calibration_by_day(
    path: str | None = None,
    *,
    min_schema_version: int | None = None,
) -> dict[str, float]:
    """operating_day -> solar_calibration_factor for non-fallback PASS_1 rows (for pre-v7 raw reconstruction)."""
    london = ZoneInfo("Europe/London")

    def _in_scheduled_window(day_str: str, ts_str: str | None) -> bool:
        if not ts_str:
            return False
        try:
            op_day = dt.date.fromisoformat(day_str)
            parsed = dt.datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return False
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.UTC)
        local_ts = parsed.astimezone(london)
        target = dt.datetime(op_day.year, op_day.month, op_day.day, 2, 0, tzinfo=london)
        diff_s = abs((local_ts.astimezone(dt.UTC) - target.astimezone(dt.UTC)).total_seconds())
        return diff_s <= 3 * 3600

    def run(con: sqlite3.Connection) -> dict[str, float]:
        rows = con.execute(
            "select operating_day, timestamp, solar_calibration_factor from optimizer_history"
            " where execution_pass = 'PASS_1_MORNING'"
            " and coalesce(upper(status), '') != 'API_TIMEOUT_FALLBACK'"
            " and solar_calibration_factor is not null"
            " order by timestamp asc"
        ).fetchall()
        scheduled: dict[str, float] = {}
        fallback: dict[str, float] = {}
        for day, ts, val in rows:
            try:
                fval = float(val)
            except (TypeError, ValueError):
                continue
            if fval <= 0:
                continue
            day_str = str(day)
            fallback.setdefault(day_str, fval)
            if _in_scheduled_window(day_str, ts):
                scheduled.setdefault(day_str, fval)
        out = dict(fallback)
        out.update(scheduled)
        return out

    return _query(run, path, min_schema_version=min_schema_version)


def virtual_state(path: str | None = None, *, min_schema_version: int | None = None) -> dict[str, Any]:
    """The .virtual_battery_state.json payload; absent keys stay absent, not None."""

    def run(con: sqlite3.Connection) -> dict[str, Any]:
        row = con.execute(
            "select computed_at, execution_pass, target_cutoff_soc, virtual_soc_1530,"
            " virtual_soc_end_of_day, last_calibration_drift_pct, last_calibration_event"
            " from v_virtual_state_latest"
        ).fetchone()
        if row is None:
            return {}
        state: dict[str, Any] = {"last_update": row[0], "pass": row[1]}
        for key, value in (
            ("target_cutoff_soc", row[2]),
            ("virtual_soc_1530", row[3]),
            ("virtual_soc_end_of_day", row[4]),
            ("last_calibration_drift_percent", row[5]),
        ):
            if value is not None:
                state[key] = value
        if row[6] is not None:
            state["last_calibration_event"] = bool(row[6])
        return state

    return _query(run, path, min_schema_version=min_schema_version)


def sync_state(
    path: str | None = None,
    source: str = "luxpower_portal",
    *,
    min_schema_version: int | None = None,
) -> dict[str, Any]:
    """The .luxpower_sync_state.json payload."""

    def run(con: sqlite3.Connection) -> dict[str, Any]:
        row = con.execute(
            "select consecutive_rejections, last_good_at, last_good_soc, last_rejected_at,"
            " alert_sent, last_attempts, last_reason from sync_state where source = ?",
            (source,),
        ).fetchone()
        if row is None:
            return {}
        return {
            "consecutive_rejections": row[0] or 0,
            "last_good_at": row[1],
            "last_good_soc": row[2],
            "last_rejected_at": row[3],
            "alert_sent": bool(row[4]),
            "last_attempts": row[5],
            "last_reason": row[6] or "",
        }

    return _query(run, path, min_schema_version=min_schema_version)


def heartbeat_state(path: str | None = None, *, min_schema_version: int | None = None) -> dict[str, Any]:
    """The .luxpower_heartbeat_state.json payload, rebuilt from its key/value rows."""

    def run(con: sqlite3.Connection) -> dict[str, Any]:
        state: dict[str, Any] = {}
        for row in _conn._rows(con, "select condition_key, alerted_at, meta_json from heartbeat_alert_state"):
            meta = json.loads(row["meta_json"] or "null")
            if isinstance(meta, dict) and meta.get("muted"):
                continue
            if row["condition_key"] == "known_fault" and isinstance(meta, dict):
                meta = dict(meta, observed_at=row["alerted_at"])
            state[row["condition_key"]] = meta
        return state

    return _query(run, path, min_schema_version=min_schema_version)


def mutes(path: str | None = None, *, min_schema_version: int | None = None) -> list[dict[str, Any]]:
    """The .luxpower_alert_mute.json list payload."""

    def run(con: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = _conn._rows(con, "select condition_key, alerted_at, meta_json from heartbeat_alert_state")
        out: list[dict[str, Any]] = []
        for row in rows:
            meta = json.loads(row["meta_json"] or "null")
            # A heartbeat-state row stores a scalar (an alert timestamp), not an object.
            # Calling .get on it raised AttributeError and broke every mutes() read as
            # soon as the heartbeat had written any state.
            if isinstance(meta, dict) and meta.get("muted"):
                out.append({"key": row["condition_key"], "muted_at": row["alerted_at"]})
        return out

    return _query(run, path, min_schema_version=min_schema_version)


def forecast_curve(
    operating_day: Any,
    plane_group: str = "EW",
    model_source: str = "forecast.solar",
    curve_kind: str = "calibrated",
    path: str | None = None,
    *,
    min_schema_version: int | None = None,
) -> list[dict[str, Any]]:
    """Latest generated_at forecast curve for (operating_day, plane_group, model_source, curve_kind)."""
    day_str = operating_day.isoformat() if hasattr(operating_day, "isoformat") else str(operating_day)

    def run(con: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = _conn._rows(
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
            key=lambda g: (_writers.parse_ts(g) or dt.datetime.min.replace(tzinfo=dt.UTC), g),
        )
        return [r for r in rows if r["generated_at"] == latest]

    return _query(run, path, min_schema_version=min_schema_version)


def yield_day(
    operating_day: Any,
    path: str | None = None,
    *,
    min_schema_version: int | None = None,
) -> list[dict[str, Any]]:
    """Hourly solar yield rows for `operating_day`, preferring ha_history over ha_lts per timestamp."""
    day_str = operating_day.isoformat() if hasattr(operating_day, "isoformat") else str(operating_day)

    def run(con: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = _conn._rows(
            con,
            "select timestamp, sample_source, operating_day, inverter_sn, yield_kwh,"
            " held_sample_seconds, is_held, data_quality"
            " from solar_yield_history"
            " where operating_day = ?"
            " order by timestamp",
            (day_str,),
        )
        rank = {"ha_history": 0, "ha_lts": 1}
        best: dict[str, dict[str, Any]] = {}
        for row in rows:
            ts = row["timestamp"]
            if ts not in best or rank.get(row["sample_source"], 2) < rank.get(best[ts]["sample_source"], 2):
                best[ts] = row
        return [best[ts] for ts in sorted(best)]

    return _query(run, path, min_schema_version=min_schema_version)


def post_analysis_rows(
    db_path: str | None = None,
    *,
    min_schema_version: int | None = None,
) -> list[dict[str, Any]]:
    """Return all post_analysis rows ordered by day ASC."""

    def run(con: sqlite3.Connection) -> list[dict[str, Any]]:
        has_table = con.execute(
            "select 1 from sqlite_master where type='table' and name='post_analysis'"
        ).fetchone()
        if not has_table:
            return []
        return _conn._rows(con, "select * from post_analysis order by day asc")

    return _query(run, db_path, min_schema_version=min_schema_version)


def soc_history_rows(
    operating_day: Any = None,
    path: str | None = None,
    *,
    min_schema_version: int | None = None,
) -> list[dict[str, Any]]:
    """Return `soc_history` rows (optionally filtered to one operating day), ordered by timestamp."""
    target = _conn.db_path(path)
    if not os.path.isfile(target):
        return []
    day_text = (
        operating_day.isoformat()
        if isinstance(operating_day, dt.date)
        else (str(operating_day).strip() if operating_day is not None else None)
    )

    def run(con: sqlite3.Connection) -> list[dict[str, Any]]:
        has_table = con.execute(
            "select 1 from sqlite_master where type='table' and name='soc_history'"
        ).fetchone()
        if not has_table:
            return []
        if day_text is not None:
            return _conn._rows(
                con,
                "select * from soc_history where operating_day = ? order by timestamp asc",
                (day_text,),
            )
        return _conn._rows(con, "select * from soc_history order by timestamp asc")

    return _query(run, path, min_schema_version=min_schema_version)


def recent_job_runs(
    path: str | None = None,
    *,
    job_id: str | None = None,
    since_utc: str | None = None,
    limit: int = 100,
    min_schema_version: int | None = None,
) -> list[dict[str, Any]]:
    """Read recent job_runs rows in read-only mode (newest first)."""
    target = _conn.db_path(path)
    if not os.path.isfile(target):
        return []

    def run(con: sqlite3.Connection) -> list[dict[str, Any]]:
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
        sql = f"select * from job_runs{where} order by started_at desc, id desc limit ?"  # noqa: S608  # allowlisted SQL identifiers with bound params
        params.append(int(limit))
        return _conn._rows(con, sql, tuple(params))

    return _query(run, path, min_schema_version=min_schema_version)
