#!/usr/bin/env python3
"""Read-only trial restart preflight for HANCHU bank replacement (#238).

Two layers so every rule is decidable without a live store:
  * collect(db_path=None, log_path=None, cron_path=None, env=None) -> dict (I/O only, ro)
  * evaluate(state, now) -> Report (pure)
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
import pathlib
import sqlite3
import time
from typing import Any

from luxpower import common as lpc
from luxpower import config as _cfg
from luxpower import db as ldb
from luxpower import job_runner as _jr
from luxpower.fault_window import FAULT_DAY_HOURS
from luxpower.trial_log import GATE_DAYS, SOC_FROZEN_HOURS, qualifying_gate_rows, stage1_gate

REPO_ROOT = _cfg.REPO_ROOT

SYNC_STALE_MIN = 45
SYNC_FUTURE_TOLERANCE_MIN = 2.0
BACKUP_MAX_AGE_H = 24.0
POWER_ACTIVE_W = 10.0

CHECK_ORDER = (
    "store",
    "epoch",
    "epoch_rows",
    "sync",
    "liveness",
    "fault",
    "estimator",
    "counting",
    "jobs",
)

# Required jobs for Stage 5 return-to-service:
# (canonical schedule.json id, acceptable legacy/script aliases, required arg if shared script)
REQUIRED_JOBS = (
    ("ha_sync", ("bin/ha_sync.py",), None),
    ("trial_heartbeat", ("bin/trial_heartbeat.py",), None),
    ("luxpower_sim_pass1", ("luxpower_sim_pass1.sh", "bin/optimizer.py"), "PASS_1_MORNING"),
    ("luxpower_sim_pass2", ("luxpower_sim_pass2.sh", "bin/optimizer.py"), "PASS_2_EVENING"),
    ("luxpower_trial_log", ("luxpower_trial_log.sh", "bin/trial_log.py"), None),
)
WATCH_JOB_ID = "watch"
WATCH_SCRIPT = "bin/watch.py"


@dataclasses.dataclass(frozen=True)
class Check:
    """Single preflight check outcome."""

    key: str
    status: str
    detail: str


@dataclasses.dataclass
class Report:
    """Ordered preflight verdict across all checks."""

    checks: list[Check]

    @property
    def ok(self) -> bool:
        return not any(c.status == "FAIL" for c in self.checks)

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "checks": [
                {"key": c.key, "status": c.status, "detail": c.detail}
                for c in self.checks
            ],
        }

    def render(self) -> str:
        total = len(self.checks)
        ok_count = sum(1 for c in self.checks if c.status == "OK")
        warn_count = sum(1 for c in self.checks if c.status == "WARN")
        fail_count = sum(1 for c in self.checks if c.status == "FAIL")
        if fail_count == 0 and warn_count == 0:
            return f"PREFLIGHT OK {total}/{total}"
        lines = [
            f"{c.status} {c.key}: {c.detail}"
            for c in self.checks
            if c.status != "OK"
        ]
        if fail_count:
            lines.append(
                f"PREFLIGHT FAIL {ok_count}/{total} OK "
                f"({fail_count} fail, {warn_count} warn)"
            )
        else:
            lines.append(
                f"PREFLIGHT OK {ok_count}/{total} ({warn_count} warn)"
            )
        return "\n".join(lines)


def _resolve_db_path(db_path: str | None) -> str:
    if db_path is not None:
        return db_path
    env_db = os.environ.get("LUXPOWER_DB")
    if env_db:
        return env_db
    env_dir = os.environ.get("LUXPOWER_DATA_DIR")
    if env_dir:
        return os.path.join(env_dir, "luxpower.db")
    repo_db = os.path.join(REPO_ROOT, "logs", "luxpower.db")
    if os.path.exists(repo_db):
        return repo_db
    live_db = os.path.join(_cfg.DEFAULT_DATA_DIR, "luxpower.db")
    if os.path.exists(live_db):
        return live_db
    return repo_db


def _resolve_log_path(log_path: str | None) -> str:
    if log_path is not None:
        return log_path
    env_log = os.environ.get("LUXPOWER_LOG")
    if env_log:
        return env_log
    env_dir = os.environ.get("LUXPOWER_DATA_DIR")
    if env_dir:
        return os.path.join(env_dir, lpc.LOG_FILENAME)
    repo_log = os.path.join(REPO_ROOT, "logs", lpc.LOG_FILENAME)
    if os.path.exists(repo_log):
        return repo_log
    live_log = _cfg.DEFAULT_LOG_FILE
    if os.path.exists(live_log):
        return live_log
    return repo_log


def _resolve_schedule_path(cron_path: str | None) -> str:
    if cron_path is not None:
        return cron_path
    return os.environ.get("LUXPOWER_SCHEDULE_FILE") or os.environ.get("LUXPOWER_CRON_JOBS") or _cfg.schedule_file()


def _backup_age_hours(resolved_db: str) -> float | None:
    if not resolved_db:
        return None
    db_file = pathlib.Path(os.path.abspath(resolved_db))
    candidates: list[pathlib.Path] = [db_file.parent]
    if db_file.parent.name != "logs":
        candidates.append(db_file.parent / "logs")
    candidates.append(db_file.parent / "backups")
    if db_file.parent.name == "logs":
        candidates.append(db_file.parent.parent / "backups")
    explicit_backup_dir = (os.environ.get("LUXPOWER_BACKUP_DIR") or "").strip()
    if explicit_backup_dir:
        candidates.append(pathlib.Path(os.path.abspath(explicit_backup_dir)))
    explicit_data_dir = (os.environ.get("LUXPOWER_DATA_DIR") or "").strip()
    if explicit_data_dir:
        candidates.append(pathlib.Path(os.path.abspath(explicit_data_dir)) / "backups")

    search_dirs: list[pathlib.Path] = []
    seen_dirs: set[str] = set()
    for directory in candidates:
        key = os.path.normcase(os.path.normpath(str(directory)))
        if key not in seen_dirs and directory.is_dir():
            seen_dirs.add(key)
            search_dirs.append(directory)

    prefixes = tuple({f"{db_file.name}.bak.", "luxpower.db.bak."})
    newest_mtime: float | None = None
    for directory in search_dirs:
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if not name.startswith(prefixes):
                continue
            if name.endswith(("-shm", "-wal", "-journal", ".tmp")) or ".tmp." in name:
                continue
            try:
                if not entry.is_file():
                    continue
                st = entry.stat()
                if st.st_size <= 0:
                    continue
                mtime = st.st_mtime
            except OSError:
                continue
            if newest_mtime is None or mtime > newest_mtime:
                newest_mtime = mtime
    if newest_mtime is None:
        return None
    return max(0.0, (time.time() - newest_mtime) / 3600.0)


def _read_db_state(resolved_db: str) -> dict[str, Any]:
    out: dict[str, Any] = {
        "db_present": False,
        "user_version": 0,
        "views": set(),
        "tables": set(),
        "epochs": [],
        "trial_rows": [],
        "history_rows": [],
        "sync": {},
    }
    if not resolved_db or not os.path.isfile(resolved_db):
        return out
    out["db_present"] = True
    uri = f"{pathlib.Path(os.path.abspath(resolved_db)).as_uri()}?mode=ro"
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(uri, uri=True, timeout=5.0)
        con.row_factory = sqlite3.Row
    except sqlite3.Error:
        if con is not None:
            con.close()
        return out

    try:
        try:
            row = con.execute("pragma user_version").fetchone()
            out["user_version"] = int(row[0]) if row else 0
        except sqlite3.Error:
            out["user_version"] = 0

        try:
            out["views"] = {
                r[0]
                for r in con.execute(
                    "select name from sqlite_master where type='view'"
                )
            }
        except sqlite3.Error:
            out["views"] = set()

        try:
            out["tables"] = {
                r[0]
                for r in con.execute(
                    "select name from sqlite_master where type='table'"
                )
            }
        except sqlite3.Error:
            out["tables"] = set()

        try:
            out["epochs"] = [
                {
                    "epoch": r["epoch"],
                    "starts_on": r["starts_on"],
                    "ends_on": r["ends_on"],
                }
                for r in con.execute("select epoch, starts_on, ends_on from bank_epoch")
            ]
        except sqlite3.Error:
            out["epochs"] = []

        if "v_trial_grading" in out["views"]:
            meta_by_day: dict[str, dict] = {}
            try:
                for r in con.execute(
                    "select operating_day, bank_epoch, forecast_parser_version from trial_log"
                ):
                    meta_by_day[r["operating_day"]] = dict(r)
            except sqlite3.Error:
                meta_by_day = {}
            try:
                rows = []
                for r in con.execute("select * from v_trial_grading order by operating_day"):
                    item = dict(r)
                    day_key = item.get("operating_day")
                    meta = meta_by_day.get(day_key, {}) if isinstance(day_key, str) else {}
                    item.setdefault("bank_epoch", meta.get("bank_epoch"))
                    item.setdefault(
                        "forecast_parser_version", meta.get("forecast_parser_version")
                    )
                    rows.append(item)
                out["trial_rows"] = rows
            except sqlite3.Error:
                out["trial_rows"] = []
        else:
            try:
                out["trial_rows"] = [
                    dict(r)
                    for r in con.execute("select * from trial_log order by operating_day")
                ]
            except sqlite3.Error:
                out["trial_rows"] = []

        try:
            out["history_rows"] = [
                dict(r)
                for r in con.execute(
                    "select * from optimizer_history "
                    "order by operating_day desc, timestamp desc limit 50"
                )
            ]
        except sqlite3.Error:
            out["history_rows"] = []

        try:
            sync_row = con.execute(
                "select * from sync_state order by updated_at desc limit 1"
            ).fetchone()
            out["sync"] = dict(sync_row) if sync_row is not None else {}
        except sqlite3.Error:
            out["sync"] = {}
    finally:
        con.close()
    return out


def _read_soc_series(resolved_log: str) -> list[dict]:
    if not resolved_log or not os.path.isfile(resolved_log):
        return []
    parsed: list[tuple[dt.datetime, str, float, float | None]] = []
    try:
        with open(resolved_log, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                text = line.strip()
                if not text:
                    continue
                try:
                    rec = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(rec, dict) or rec.get("event") != "sync_run":
                    continue
                ts_raw = rec.get("ts")
                stamp = ldb.parse_ts(ts_raw)
                if stamp is None:
                    continue
                soc_raw = rec.get("soc")
                if soc_raw is None or isinstance(soc_raw, bool):
                    continue
                try:
                    soc_val = float(soc_raw)
                except (TypeError, ValueError):
                    continue
                power_val: float | None = None
                for key in ("power_w", "ppv", "power"):
                    if key in rec and rec[key] not in (None, "") and not isinstance(rec[key], bool):
                        try:
                            power_val = float(rec[key])
                            break
                        except (TypeError, ValueError):
                            continue
                parsed.append((stamp, str(ts_raw), soc_val, power_val))
    except OSError:
        return []
    if not parsed:
        return []
    parsed.sort(key=lambda item: item[0])
    cutoff = parsed[-1][0] - dt.timedelta(hours=48)
    return [
        {"ts": ts_str, "soc": soc_val, "power_w": power_val}
        for stamp, ts_str, soc_val, power_val in parsed
        if stamp >= cutoff
    ]


def _read_jobs(
    resolved_schedule: str, override_path: str | None = None
) -> tuple[list[dict], str | None]:
    if not resolved_schedule or not os.path.isfile(resolved_schedule):
        return [], None
    try:
        with open(resolved_schedule, encoding="utf-8", errors="replace") as fh:
            payload = json.load(fh)
    except (OSError, ValueError) as exc:
        return [], f"schedule unreadable ({exc})"

    # Standalone schedule.json manifest: merge with host-mounted jobs_override.json
    if isinstance(payload, dict) and "timezone" in payload and isinstance(payload.get("jobs"), list):
        try:
            merged = _jr.effective_jobs(schedule_path=resolved_schedule, override_path=override_path)
        except (OSError, ValueError) as exc:
            return [], f"schedule/override unreadable ({exc})"
        return [
            {
                "id": item.get("id"),
                "script": item.get("script"),
                "args": item.get("args") or [],
                "state": item.get("state"),
                "name": item.get("name"),
            }
            for item in merged
        ], None

    raw_jobs = payload.get("jobs", []) if isinstance(payload, dict) else payload
    if not isinstance(raw_jobs, list):
        return [], None
    jobs = []
    for item in raw_jobs:
        if not isinstance(item, dict):
            continue
        state_val = item.get("state")
        if state_val is None and "enabled" in item:
            state_val = "scheduled" if item.get("enabled") else "paused"
        jobs.append(
            {
                "id": item.get("id") or item.get("job_id"),
                "script": item.get("script"),
                "args": item.get("args") or [],
                "state": state_val,
                "name": item.get("name"),
            }
        )
    return jobs, None


def _gate_summary(trial_rows: list[dict]) -> dict:
    ok, considered, detail = stage1_gate(rows=trial_rows)
    usable = qualifying_gate_rows(trial_rows)[-GATE_DAYS:]
    epochs_in_window = {
        str(r.get("bank_epoch") or "unassigned")
        for r in usable
    }
    return {
        "ok": ok,
        "considered": considered,
        "detail": detail,
        "epochs_in_window": epochs_in_window,
    }


def collect(
    db_path: str | None = None,
    log_path: str | None = None,
    cron_path: str | None = None,
    env: dict | None = None,
    override_path: str | None = None,
) -> dict:
    """Read-only I/O collector for all preflight inputs."""
    resolved_db = _resolve_db_path(db_path)
    resolved_log = _resolve_log_path(log_path)
    resolved_schedule = _resolve_schedule_path(cron_path)

    env_map = os.environ if env is None else env
    env_epoch = str(env_map.get("LUXPOWER_BANK_EPOCH") or "").strip()

    state = _read_db_state(resolved_db)
    state["env_epoch"] = env_epoch
    state["soc_series"] = _read_soc_series(resolved_log)
    jobs, jobs_error = _read_jobs(resolved_schedule, override_path=override_path)
    state["jobs"] = jobs
    state["jobs_error"] = jobs_error
    state["backup_age_h"] = _backup_age_hours(resolved_db)
    state["gate"] = _gate_summary(state["trial_rows"])
    return state


def _check_store(state: dict) -> Check:
    if not state.get("db_present"):
        return Check("store", "FAIL", "database file missing or unreadable")
    ver = state.get("user_version")
    views = set(state.get("views") or ())
    missing_view = "v_trial_grading" not in views
    tables = state.get("tables")
    missing_job_runs = isinstance(tables, (set, list, tuple)) and "job_runs" not in tables
    if ver != ldb.SCHEMA_VERSION:
        extra = "; v_trial_grading missing" if missing_view else ""
        return Check(
            "store",
            "FAIL",
            f"user_version={ver}, expected {ldb.SCHEMA_VERSION}{extra}",
        )
    if missing_view:
        return Check(
            "store",
            "FAIL",
            f"user_version={ver}, but view v_trial_grading is missing",
        )
    if missing_job_runs:
        return Check(
            "store",
            "FAIL",
            f"user_version={ver}, but table job_runs is missing",
        )
    return Check(
        "store",
        "OK",
        f"user_version={ver}, v_trial_grading present",
    )


def _find_epoch_entry(epochs: list[dict], env_epoch: str) -> dict | None:
    for entry in epochs:
        if isinstance(entry, dict) and entry.get("epoch") == env_epoch:
            return entry
    return None


def _check_epoch(state: dict) -> Check:
    env_epoch = str(state.get("env_epoch") or "").strip()
    if not env_epoch or env_epoch == "unassigned":
        label = env_epoch or "unset"
        return Check(
            "epoch",
            "FAIL",
            f"LUXPOWER_BANK_EPOCH is {label!r}; replacement bank epoch must be configured",
        )
    epochs = state.get("epochs") or []
    entry = _find_epoch_entry(epochs, env_epoch)
    if entry is None:
        return Check(
            "epoch",
            "FAIL",
            f"{env_epoch!r} is absent from bank_epoch; FK constraint would fail nightly writes",
        )
    starts_on = str(entry.get("starts_on") or "").strip()
    if not starts_on:
        return Check(
            "epoch",
            "FAIL",
            f"bank_epoch row {env_epoch!r} has empty starts_on",
        )
    return Check("epoch", "OK", f"epoch={env_epoch} (starts_on={starts_on})")


def _check_epoch_rows(state: dict, now_dt: dt.datetime | None) -> Check:
    env_epoch = str(state.get("env_epoch") or "").strip()
    if not env_epoch or env_epoch == "unassigned":
        return Check(
            "epoch_rows",
            "FAIL",
            f"cannot count epoch rows while LUXPOWER_BANK_EPOCH is {env_epoch or 'unset'!r}",
        )
    trial_rows = state.get("trial_rows") or []
    history_rows = state.get("history_rows") or []
    trial_count = sum(1 for r in trial_rows if r.get("bank_epoch") == env_epoch)
    hist_count = sum(1 for r in history_rows if r.get("bank_epoch") == env_epoch)
    total = trial_count + hist_count
    if total > 0:
        return Check(
            "epoch_rows",
            "OK",
            f"{total} row(s) stamped {env_epoch} ({trial_count} trial, {hist_count} history)",
        )
    entry = _find_epoch_entry(state.get("epochs") or [], env_epoch)
    starts_raw = str((entry or {}).get("starts_on") or "").strip()
    starts_date: dt.date | None = None
    if starts_raw:
        try:
            starts_date = dt.date.fromisoformat(starts_raw)
        except ValueError:
            starts_date = None
    if starts_date is not None and now_dt is not None:
        op_day = lpc.operating_day_for(now_dt)
        if op_day <= starts_date:
            return Check(
                "epoch_rows",
                "WARN",
                f"0 rows for {env_epoch}: no write yet, no operating day has closed since {starts_date}",
            )
    return Check(
        "epoch_rows",
        "FAIL",
        f"0 rows stamped {env_epoch} after operating day closed (starts_on={starts_raw or 'unset'})",
    )


def _check_sync(state: dict, now_dt: dt.datetime | None) -> Check:
    sync = state.get("sync") or {}
    last_good = ldb.parse_ts(sync.get("last_good_at"))
    try:
        rejections = int(sync.get("consecutive_rejections") or 0)
    except (TypeError, ValueError):
        rejections = 0
    reason = str(sync.get("last_reason") or "").strip()

    if last_good is None:
        return Check(
            "sync",
            "FAIL",
            f"sync_state missing last_good_at (limit {SYNC_STALE_MIN} min)",
        )
    if now_dt is None:
        return Check("sync", "FAIL", "evaluation timestamp invalid")
    age_min = (now_dt - last_good).total_seconds() / 60.0
    if age_min < -SYNC_FUTURE_TOLERANCE_MIN:
        return Check(
            "sync",
            "FAIL",
            f"last_good_at is in the future ({abs(age_min):.1f} min ahead, "
            f"tolerance {SYNC_FUTURE_TOLERANCE_MIN:.1f} min)",
        )
    if age_min > SYNC_STALE_MIN:
        suffix = f"; consecutive_rejections={rejections}" if rejections > 0 else ""
        if rejections > 0 and reason:
            suffix += f" ({reason})"
        return Check(
            "sync",
            "FAIL",
            f"last_good_at is {age_min:.0f} min old (> {SYNC_STALE_MIN} min){suffix}",
        )
    if rejections > 0:
        detail_reason = f" ({reason})" if reason else ""
        return Check(
            "sync",
            "FAIL",
            f"consecutive_rejections={rejections}{detail_reason}; last_good_at {age_min:.1f} min ago",
        )
    return Check(
        "sync",
        "OK",
        f"last_good_at {age_min:.1f} min ago, consecutive_rejections=0",
    )


def _check_liveness(state: dict) -> Check:
    series = state.get("soc_series") or []
    points: list[tuple[dt.datetime, float, float | None]] = []
    for item in series:
        if not isinstance(item, dict):
            continue
        stamp = ldb.parse_ts(item.get("ts"))
        soc_raw = item.get("soc")
        if stamp is None or soc_raw is None or isinstance(soc_raw, bool):
            continue
        try:
            soc_val = float(soc_raw)
        except (TypeError, ValueError):
            continue
        pw_raw = item.get("power_w")
        pw_abs: float | None
        if pw_raw is None or isinstance(pw_raw, bool):
            pw_abs = None
        else:
            try:
                pw_abs = abs(float(pw_raw))
            except (TypeError, ValueError):
                pw_abs = None
        points.append((stamp, soc_val, pw_abs))

    if not points:
        return Check("liveness", "WARN", "no sync_run SoC samples in last 48h")

    points.sort(key=lambda item: item[0])
    distinct = {round(soc, 1) for _, soc, _ in points}
    span_h = (points[-1][0] - points[0][0]).total_seconds() / 3600.0
    known_powers = [pw for _, _, pw in points if pw is not None]
    missing_power = len(points) - len(known_powers)
    max_abs_w = max(known_powers) if known_powers else 0.0

    if len(distinct) > 1:
        return Check(
            "liveness",
            "OK",
            f"{len(distinct)} distinct SoC values over {span_h:.1f}h ({len(points)} samples)",
        )

    only_soc = next(iter(distinct))
    if max_abs_w > POWER_ACTIVE_W and span_h >= SOC_FROZEN_HOURS:
        return Check(
            "liveness",
            "FAIL",
            f"SoC frozen at {only_soc:.1f}% for {span_h:.1f}h (>= {SOC_FROZEN_HOURS:.1f}h) "
            f"with max |power_w|={max_abs_w:.0f}W",
        )
    if missing_power > len(points) / 2:
        return Check(
            "liveness",
            "WARN",
            f"SoC steady at {only_soc:.1f}% over {span_h:.1f}h but power_w missing in "
            f"{missing_power}/{len(points)} samples",
        )
    if max_abs_w <= POWER_ACTIVE_W:
        return Check(
            "liveness",
            "OK",
            f"SoC steady at {only_soc:.1f}% over {span_h:.1f}h with bank at rest "
            f"(max |power_w|={max_abs_w:.0f}W)",
        )
    return Check(
        "liveness",
        "OK",
        f"SoC at {only_soc:.1f}% over {span_h:.1f}h (< {SOC_FROZEN_HOURS:.1f}h freeze threshold)",
    )


def _newest_trial_row(trial_rows: list[dict]) -> dict | None:
    if not trial_rows:
        return None
    return max(trial_rows, key=lambda r: str(r.get("operating_day") or ""))


def _check_fault(state: dict) -> Check:
    newest = _newest_trial_row(state.get("trial_rows") or [])
    if newest is None:
        return Check(
            "fault",
            "OK",
            f"no trial rows recorded (W000 threshold {FAULT_DAY_HOURS:.1f}h)",
        )
    day = str(newest.get("operating_day") or "unknown")
    quality = str(newest.get("data_quality") or "").strip().upper()
    notes = str(newest.get("notes") or "").strip()
    if quality == "FAULTED" or "W000" in notes:
        note_part = f": {notes}" if notes else ""
        return Check(
            "fault",
            "FAIL",
            f"newest trial row {day} is {quality or 'FAULTED'} "
            f"(threshold {FAULT_DAY_HOURS:.1f}h){note_part}",
        )
    return Check(
        "fault",
        "OK",
        f"newest trial row {day} is {quality or 'OK'} (no W000 >= {FAULT_DAY_HOURS:.1f}h)",
    )


def _check_estimator(state: dict) -> Check:
    history_rows = state.get("history_rows") or []
    if history_rows:
        newest_hist = history_rows[0]
        if newest_hist.get("forced_discharge_reserve_soc") is None:
            return Check(
                "estimator",
                "FAIL",
                "newest optimizer_history row lacks forced_discharge_reserve_soc",
            )

    trial_rows = state.get("trial_rows") or []
    if not trial_rows:
        return Check("estimator", "WARN", "no trial rows yet to verify effective export")

    env_epoch = str(state.get("env_epoch") or "").strip()
    measured = [
        r
        for r in trial_rows
        if str(r.get("data_quality") or "").strip().upper() == "MEASURED"
        and (not env_epoch or env_epoch == "unassigned" or r.get("bank_epoch") == env_epoch)
    ]
    if not measured:
        return Check(
            "estimator",
            "WARN",
            f"no MEASURED trial rows yet for epoch {env_epoch or 'unset'}",
        )
    for row in measured:
        eff_kwh = row.get("expected_export_effective_kwh")
        if eff_kwh is None:
            return Check(
                "estimator",
                "FAIL",
                f"MEASURED row {row.get('operating_day')} missing "
                "expected_export_effective_kwh or export_err_effective_pct",
            )
        if float(eff_kwh) > 0 and row.get("export_err_effective_pct") is None:
            return Check(
                "estimator",
                "FAIL",
                f"MEASURED row {row.get('operating_day')} missing "
                "export_err_effective_pct for positive expected_export_effective_kwh",
            )
    return Check(
        "estimator",
        "OK",
        f"reserve column present and {len(measured)} MEASURED row(s) carry effective export",
    )


def _check_counting(state: dict) -> Check:
    env_epoch = str(state.get("env_epoch") or "").strip()
    gate = state.get("gate") or {}
    epochs_in_window = set(gate.get("epochs_in_window") or ())
    foreign = sorted(str(e) for e in epochs_in_window if e != env_epoch)
    if foreign:
        return Check(
            "counting",
            "FAIL",
            f"stage1_gate has no epoch filter; window includes foreign epoch(s): "
            f"{', '.join(foreign)}",
        )

    trial_rows = state.get("trial_rows") or []
    measured_days = sorted(
        str(r.get("operating_day"))
        for r in trial_rows
        if r.get("bank_epoch") == env_epoch
        and str(r.get("data_quality") or "").strip().upper() == "MEASURED"
        and r.get("operating_day")
    )
    d1 = measured_days[0] if measured_days else "none"
    ok_count = int(gate.get("ok") or 0)
    considered = int(gate.get("considered") or 0)
    return Check(
        "counting",
        "OK",
        f"D1={d1}, stage1_gate {ok_count}/{GATE_DAYS} (considering {considered})",
    )


def _script_matches(job_script: object, target: str) -> bool:
    if not job_script:
        return False
    text = str(job_script).strip().replace("\\", "/")
    norm_target = target.replace("\\", "/")
    return text == norm_target or text.endswith("/" + norm_target)


def _job_matches(job: dict, job_id: str, scripts: tuple[str, ...], req_arg: str | None) -> bool:
    if str(job.get("id") or "").strip() == job_id:
        return True
    job_script = job.get("script")
    for target in scripts:
        if not _script_matches(job_script, target):
            continue
        if req_arg is not None and target.endswith(".py"):
            args = job.get("args") or []
            if req_arg not in args:
                continue
        return True
    return False


def _check_jobs(state: dict) -> Check:
    jobs_error = state.get("jobs_error")
    if jobs_error:
        return Check("jobs", "FAIL", str(jobs_error))
    jobs = [j for j in (state.get("jobs") or []) if isinstance(j, dict)]
    problems: list[str] = []

    for job_id, scripts, req_arg in REQUIRED_JOBS:
        matching = [j for j in jobs if _job_matches(j, job_id, scripts, req_arg)]
        if not any(j.get("state") == "scheduled" for j in matching):
            problems.append(f"{job_id} not scheduled")

    watch_jobs = [
        j for j in jobs if _job_matches(j, WATCH_JOB_ID, (WATCH_SCRIPT,), None)
    ]
    watch_scheduled = any(j.get("state") == "scheduled" for j in watch_jobs)
    if not watch_scheduled:
        has_resume = any(
            j.get("state") == "scheduled" and "RESUME" in str(j.get("name") or "")
            for j in jobs
        )
        if not has_resume:
            problems.append(
                f"{WATCH_SCRIPT} not scheduled and no scheduled RESUME job found"
            )

    # A snapshot only matters when a migration is about to touch the store. Once the store is
    # current, a stale local sibling is not a defect: the real backup is the off-box rsync on
    # dockerpi, and logs/ only ever holds ad-hoc snapshots. Failing there would be red forever,
    # which is how a gate stops being read.
    warnings: list[str] = []
    backup_age_h = state.get("backup_age_h")
    try:
        age_val = None if backup_age_h is None else float(backup_age_h)
    except (TypeError, ValueError):
        age_val = None
        problems.append("backup age unreadable")

    pending_from = state.get("user_version")
    migration_pending = isinstance(pending_from, int) and pending_from < ldb.SCHEMA_VERSION
    age_text = "none found" if age_val is None else f"{age_val:.1f}h old"

    if migration_pending:
        window = f"migration pending (v{pending_from} -> v{ldb.SCHEMA_VERSION})"
        if age_val is None:
            problems.append(f"{window}: no luxpower.db.bak.* snapshot found, take a snapshot first")
        elif age_val > BACKUP_MAX_AGE_H:
            problems.append(
                f"{window}: newest backup is {age_val:.1f}h old "
                f"(> {BACKUP_MAX_AGE_H:.0f}h), take a snapshot first"
            )
    elif age_val is None or age_val > BACKUP_MAX_AGE_H:
        warnings.append(
            f"no local backup in {BACKUP_MAX_AGE_H:.0f}h ({age_text}); "
            "backups are off-box (rsync on dockerpi)"
        )
    if problems:
        return Check("jobs", "FAIL", "; ".join(problems))
    if warnings:
        return Check("jobs", "WARN", "; ".join(warnings))
    return Check("jobs", "OK", f"required jobs scheduled; backup {age_text}")


def evaluate(state: dict, now) -> Report:
    """Pure preflight evaluator over collected state and timestamp `now`."""
    state = state or {}
    now_dt = ldb.parse_ts(now)
    checks = [
        _check_store(state),
        _check_epoch(state),
        _check_epoch_rows(state, now_dt),
        _check_sync(state, now_dt),
        _check_liveness(state),
        _check_fault(state),
        _check_estimator(state),
        _check_counting(state),
        _check_jobs(state),
    ]
    return Report(checks=checks)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only trial restart preflight")
    ap.add_argument("--db", default=None, help="path to luxpower.db")
    ap.add_argument("--log", default=None, help="path to luxpower.log")
    ap.add_argument("--schedule", "--cron", dest="cron", default=None,
                    help="path to schedule.json (or legacy jobs.json)")
    ap.add_argument("--override", default=None, help="path to jobs_override.json")
    ap.add_argument("--json", action="store_true", help="emit JSON report")
    args = ap.parse_args(argv)

    state = collect(
        db_path=args.db,
        log_path=args.log,
        cron_path=args.cron,
        override_path=args.override,
    )
    report = evaluate(state, dt.datetime.now(dt.UTC))
    if args.json:
        print(json.dumps(report.as_dict(), indent=2))
    else:
        print(report.render())
    return 0 if report.ok else 1
