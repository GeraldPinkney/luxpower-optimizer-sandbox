#!/usr/bin/env python3
"""Standalone alert delivery (`alerts.jsonl`, HA notify, webhook) and atomic `status.json` (#7).

Design invariants:
  * Always append structured JSONL records to `<LUXPOWER_DATA_DIR>/alerts.jsonl`
    under a cross-platform file lock (`common._file_lock`) with size rotation.
  * Update `<LUXPOWER_DATA_DIR>/status.json` atomically (`tempfile` + `os.replace`)
    so read-only observers (Hermes) never read a torn file.
  * Dispatch optional Home Assistant notify (`LUXPOWER_HA_NOTIFY_SERVICE`) and
    generic JSON webhook (`LUXPOWER_ALERT_WEBHOOK_URL`) independently; transport
    errors log sanitized diagnostics (never tokens or full webhook URLs) without
    breaking or masking the underlying job.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import pathlib
import re
import sqlite3
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from typing import Any

from luxpower import common as lpc
from luxpower import config as _cfg
from luxpower import db as ldb

ALERTS_MAX_BYTES = 5 * 1024 * 1024  # roll at 5 MB, matching luxpower.log
ALERTS_BACKUPS = 3
MAX_ALERT_MESSAGE_CHARS = 4000
DISPATCH_TIMEOUT_S = 10.0
VALID_SEVERITIES = ("INFO", "WARNING", "ERROR")
DEFAULT_ALERT_COOLDOWN_S = _cfg.DEFAULT_ALERT_COOLDOWN_S
SKIPPED_LOCKED_ALERT_THRESHOLD = 3


def _utc_now(now: dt.datetime | None) -> dt.datetime:
    if now is None:
        return dt.datetime.now(dt.UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=dt.UTC)
    return now.astimezone(dt.UTC)


def _utc_z(stamp: dt.datetime) -> str:
    return stamp.astimezone(dt.UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _clamp_message(message: str, limit: int = MAX_ALERT_MESSAGE_CHARS) -> str:
    text = (message or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit]


def build_alert_record(
    *,
    job_id: str,
    severity: str,
    message: str,
    exit_code: int | None = None,
    status: str | None = None,
    code_version: str | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Build one canonical alert record suitable for JSONL, HA notify, and webhooks."""
    sev = (severity or "WARNING").strip().upper()
    if sev not in VALID_SEVERITIES:
        sev = "WARNING"
    ts = _utc_z(_utc_now(now))
    rec: dict[str, Any] = {
        "ts": ts,
        "severity": sev,
        "job_id": str(job_id),
        "title": f"LuxPower [{sev}] {job_id}",
        "message": _clamp_message(message),
        "exit_code": exit_code,
    }
    if status is not None:
        rec["status"] = str(status)
    if code_version is not None:
        rec["code_version"] = str(code_version)
    return rec


def append_alert(record: dict[str, Any], *, path: str | None = None) -> bool:
    """Append one alert record to `alerts.jsonl` under a cross-platform lock with rotation."""
    target = _cfg.alerts_path(path)
    try:
        payload = (json.dumps(record, default=str, ensure_ascii=False) + "\n").encode("utf-8")
    except (TypeError, ValueError):
        return False
    try:
        parent = os.path.dirname(os.path.abspath(target))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with lpc._file_lock(target + ".lock"):
            size = os.path.getsize(target) if os.path.exists(target) else 0
            if size and size + len(payload) > ALERTS_MAX_BYTES:
                lpc._rotate_log(target, ALERTS_BACKUPS)
            with open(target, "ab") as fh:
                fh.write(payload)
        return True
    except OSError as exc:
        lpc.log_event("ERROR", "alerts_write_error", error=type(exc).__name__)
        return False


TAIL_CHUNK_BYTES = 65536


def iter_lines_reverse(path: str, chunk_size: int = TAIL_CHUNK_BYTES) -> Iterator[str]:
    """Yield lines from *path* in reverse order using bounded backward reads (#89).

    Operates on raw bytes before decoding so multi-byte UTF-8 sequences split
    across chunk boundaries are never corrupted.
    """
    step = max(1, int(chunk_size))
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        pos = fh.tell()
        remainder = b""
        while pos > 0:
            read_size = min(step, pos)
            pos -= read_size
            fh.seek(pos)
            buf = fh.read(read_size) + remainder
            parts = buf.split(b"\n")
            remainder = parts[0]
            for line_bytes in reversed(parts[1:]):
                yield line_bytes.rstrip(b"\r").decode("utf-8", errors="replace")
        if remainder:
            yield remainder.rstrip(b"\r").decode("utf-8", errors="replace")


def read_alerts(
    *,
    path: str | None = None,
    limit: int = 50,
    since: str | dt.datetime | None = None,
) -> list[dict[str, Any]]:
    """Read alerts from `alerts.jsonl` (newest first), optionally filtered by UTC `since`."""
    since_dt: dt.datetime | None = None
    if since is not None:
        since_dt = ldb.parse_ts(since)
        if since_dt is None:
            raise ValueError(f"invalid since timestamp: {since!r}")

    cap = max(0, int(limit))
    if cap == 0:
        return []

    target = _cfg.alerts_path(path)
    if not os.path.isfile(target):
        return []
    out: list[dict[str, Any]] = []
    try:
        for line in iter_lines_reverse(target):
            text = line.strip()
            if not text:
                continue
            try:
                rec = json.loads(text)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            if since_dt is not None:
                ts = ldb.parse_ts(rec.get("ts"))
                if ts is None or ts < since_dt:
                    continue
            out.append(rec)
            if len(out) >= cap:
                break
    except OSError:
        return []
    return out


_NOTIFY_TARGET_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _normalize_ha_notify_target(service: str) -> str | None:
    cleaned = service.strip().strip("/")
    if not cleaned:
        return None
    if cleaned.startswith("notify."):
        cleaned = cleaned[len("notify.") :]
    elif cleaned.startswith("notify/"):
        cleaned = cleaned[len("notify/") :]
    cleaned = cleaned.strip().strip("/")
    if not _NOTIFY_TARGET_RE.fullmatch(cleaned):
        return None
    return cleaned


def _validate_http_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.hostname)


def _safe_host(url: str) -> str:
    try:
        parsed = urllib.parse.urlparse(url)
        return parsed.hostname or "unknown"
    except ValueError:
        return "unknown"


def dispatch_ha_notify(
    record: dict[str, Any],
    *,
    service: str | None = None,
    ha_env: dict[str, str] | None = None,
    opener: Callable[..., Any] | None = None,
    timeout: float = DISPATCH_TIMEOUT_S,
) -> dict[str, Any]:
    """Optionally push an alert to Home Assistant `POST /api/services/notify/<target>`."""
    raw_service = service if service is not None else _cfg.ha_notify_service()
    if not raw_service:
        return {"configured": False, "ok": True, "skipped": True}
    target = _normalize_ha_notify_target(raw_service)
    if not target:
        lpc.log_event("ERROR", "alert_dispatch_error", sink="ha_notify", reason="invalid_service")
        return {"configured": True, "ok": False, "error": "invalid notify service name"}

    if ha_env is not None:
        env = ha_env
    else:
        try:
            env = lpc.load_ha_env()
        except Exception as exc:  # noqa: BLE001 - corrupt env file must not abort webhook sink
            lpc.log_event(
                "ERROR",
                "alert_dispatch_error",
                sink="ha_notify",
                reason="ha_env_load_error",
                error_type=type(exc).__name__,
            )
            return {"configured": True, "ok": False, "error": type(exc).__name__}

    base = (env.get("HA_URL") or "").rstrip("/")
    token = (env.get("HA_TOKEN") or "").strip()
    if not base or not token:
        lpc.log_event("ERROR", "alert_dispatch_error", sink="ha_notify", reason="missing_ha_env")
        return {"configured": True, "ok": False, "error": "HA_URL or HA_TOKEN missing"}
    if not _validate_http_url(base):
        lpc.log_event("ERROR", "alert_dispatch_error", sink="ha_notify", reason="invalid_ha_url")
        return {"configured": True, "ok": False, "error": "invalid HA_URL"}

    url = f"{base}/api/services/notify/{target}"
    body = json.dumps(
        {
            "title": record.get("title") or f"LuxPower alert ({record.get('job_id', 'unknown')})",
            "message": record.get("message") or "",
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(  # noqa: S310  # http/https URL from config or fixed endpoint
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(req, timeout=timeout) as resp:
            code = getattr(resp, "status", 200)
            resp.read()
        return {"configured": True, "ok": 200 <= int(code) < 300, "status_code": int(code)}
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        with contextlib.suppress(Exception):
            exc.close()
        lpc.log_event(
            "ERROR",
            "alert_dispatch_error",
            sink="ha_notify",
            host=_safe_host(base),
            status_code=code,
        )
        return {"configured": True, "ok": False, "status_code": code, "error": f"HTTP {code}"}
    except Exception as exc:  # noqa: BLE001 - transport failure must never crash job
        lpc.log_event(
            "ERROR",
            "alert_dispatch_error",
            sink="ha_notify",
            host=_safe_host(base),
            error_type=type(exc).__name__,
        )
        return {"configured": True, "ok": False, "error": type(exc).__name__}


def dispatch_webhook(
    record: dict[str, Any],
    *,
    url: str | None = None,
    opener: Callable[..., Any] | None = None,
    timeout: float = DISPATCH_TIMEOUT_S,
) -> dict[str, Any]:
    """Optionally push a generic JSON alert payload to `LUXPOWER_ALERT_WEBHOOK_URL`."""
    target_url = url if url is not None else _cfg.alert_webhook_url()
    if not target_url:
        return {"configured": False, "ok": True, "skipped": True}
    if not _validate_http_url(target_url):
        lpc.log_event("ERROR", "alert_dispatch_error", sink="webhook", reason="invalid_url")
        return {"configured": True, "ok": False, "error": "invalid webhook URL"}

    body = json.dumps(record, default=str, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(  # noqa: S310  # http/https URL from config or fixed endpoint
        target_url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(req, timeout=timeout) as resp:
            code = getattr(resp, "status", 200)
            resp.read()
        return {"configured": True, "ok": 200 <= int(code) < 300, "status_code": int(code)}
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        with contextlib.suppress(Exception):
            exc.close()
        lpc.log_event(
            "ERROR",
            "alert_dispatch_error",
            sink="webhook",
            host=_safe_host(target_url),
            status_code=code,
        )
        return {"configured": True, "ok": False, "status_code": code, "error": f"HTTP {code}"}
    except Exception as exc:  # noqa: BLE001 - transport failure must never crash job
        lpc.log_event(
            "ERROR",
            "alert_dispatch_error",
            sink="webhook",
            host=_safe_host(target_url),
            error_type=type(exc).__name__,
        )
        return {"configured": True, "ok": False, "error": type(exc).__name__}


def emit_alert(
    *,
    job_id: str,
    severity: str,
    message: str,
    exit_code: int | None = None,
    status: str | None = None,
    code_version: str | None = None,
    now: dt.datetime | None = None,
    alerts_file: str | None = None,
    ha_service: str | None = None,
    ha_env: dict[str, str] | None = None,
    webhook_url: str | None = None,
    opener: Callable[..., Any] | None = None,
    dispatch_push: bool = True,
) -> dict[str, Any]:
    """Persist alert to `alerts.jsonl`, dispatch optional sinks, and log to `luxpower.log`."""
    record = build_alert_record(
        job_id=job_id,
        severity=severity,
        message=message,
        exit_code=exit_code,
        status=status,
        code_version=code_version,
        now=now,
    )
    if not dispatch_push:
        record["push_suppressed"] = True
    appended = append_alert(record, path=alerts_file)
    if dispatch_push:
        ha_res = dispatch_ha_notify(record, service=ha_service, ha_env=ha_env, opener=opener)
        wh_res = dispatch_webhook(record, url=webhook_url, opener=opener)
    else:
        ha_res = {"configured": False, "ok": True, "skipped": True, "suppressed": True}
        wh_res = {"configured": False, "ok": True, "skipped": True, "suppressed": True}
    lpc.log_event(
        record["severity"],
        "alert_emitted",
        job_id=job_id,
        exit_code=exit_code,
        appended=appended,
        push_suppressed=True if not dispatch_push else None,
        ha_notified=bool(ha_res.get("configured") and ha_res.get("ok")),
        webhook_notified=bool(wh_res.get("configured") and wh_res.get("ok")),
    )
    return {
        "record": record,
        "appended": appended,
        "push_suppressed": not dispatch_push,
        "ha_notify": ha_res,
        "webhook": wh_res,
    }


def _atomic_write_json_unlocked(target: str, payload_obj: dict[str, Any], *, prefix: str) -> None:
    """Write UTF-8 LF JSON atomically via tempfile + fsync + os.replace (caller holds lock)."""
    parent = os.path.dirname(os.path.abspath(target)) or "."
    payload = json.dumps(payload_obj, indent=2, default=str, ensure_ascii=False) + "\n"
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=parent,
            prefix=prefix,
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_name = tf.name
            tf.write(payload)
            tf.flush()
            os.fsync(tf.fileno())
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, target)
        tmp_name = None
    finally:
        if tmp_name and os.path.exists(tmp_name):
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)


def _load_alert_state_unlocked(target: str) -> dict[str, dict[str, dict[str, Any]]]:
    """Read `alert_state.json` under lock, degrading corrupt/missing files to empty state."""
    if not os.path.isfile(target):
        return {}
    try:
        raw = json.loads(pathlib.Path(target).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        lpc.log_event("WARNING", "alert_state_corrupt", error_type=type(exc).__name__)
        return {}
    if not isinstance(raw, dict):
        return {}
    jobs_raw = raw.get("jobs")
    if not isinstance(jobs_raw, dict):
        return {}
    cleaned: dict[str, dict[str, dict[str, Any]]] = {}
    for jid, classes in jobs_raw.items():
        if not isinstance(jid, str) or not isinstance(classes, dict):
            continue
        clean_classes: dict[str, dict[str, Any]] = {}
        for fclass, ep in classes.items():
            if isinstance(fclass, str) and isinstance(ep, dict):
                clean_classes[fclass] = dict(ep)
        if clean_classes:
            cleaned[jid] = clean_classes
    return cleaned


def _no_alert_decision() -> dict[str, Any]:
    return {
        "action": "none",
        "dispatch_push": False,
        "push_suppressed": False,
        "failure_class": None,
        "count": 0,
        "suppressed_since_last_push": 0,
        "recovered_classes": [],
        "recovered_count": 0,
    }


def _evaluate_cooldown_episode(
    ep: dict[str, Any],
    *,
    fclass: str,
    now_dt: dt.datetime,
    now_iso: str,
    effective_cooldown: float,
) -> dict[str, Any]:
    """Update an already-alerted episode and decide whether push dispatch is suppressed."""
    last_notified_dt = ldb.parse_ts(ep.get("last_notified_at"))
    elapsed = (
        (now_dt - last_notified_dt).total_seconds()
        if last_notified_dt is not None
        else effective_cooldown
    )
    if elapsed < effective_cooldown:
        ep["suppressed_count"] = int(ep.get("suppressed_count", 0)) + 1
        return {
            "action": "emit",
            "dispatch_push": False,
            "push_suppressed": True,
            "failure_class": fclass,
            "count": int(ep["count"]),
            "suppressed_since_last_push": int(ep["suppressed_count"]),
            "recovered_classes": [],
            "recovered_count": 0,
        }

    prior_suppressed = int(ep.get("suppressed_count", 0))
    ep["last_notified_at"] = now_iso
    ep["suppressed_count"] = 0
    return {
        "action": "emit",
        "dispatch_push": True,
        "push_suppressed": False,
        "failure_class": fclass,
        "count": int(ep["count"]),
        "suppressed_since_last_push": prior_suppressed,
        "recovered_classes": [],
        "recovered_count": 0,
    }


def evaluate_job_alert_state(
    job_id: str,
    status: str,
    *,
    now: dt.datetime | None = None,
    state_file: str | None = None,
    cooldown_s: float | None = None,
) -> dict[str, Any]:
    """Update per-(job_id, failure_class) dedupe state atomically and decide alert action.

    Releases the state file lock before returning so callers never hold it across
    HTTP push dispatches.
    """
    if status not in ("failed", "timeout", "skipped_locked", "ok"):
        return _no_alert_decision()

    target = _cfg.alert_state_path(state_file)
    parent = os.path.dirname(os.path.abspath(target)) or "."
    now_dt = _utc_now(now)
    now_iso = _utc_z(now_dt)
    effective_cooldown = (
        _cfg.alert_cooldown_seconds() if cooldown_s is None else max(0.0, float(cooldown_s))
    )

    os.makedirs(parent, exist_ok=True)
    with lpc._file_lock(target + ".lock"):
        if status == "ok" and not os.path.isfile(target):
            return _no_alert_decision()

        jobs = _load_alert_state_unlocked(target)

        if status == "ok":
            job_episodes = jobs.pop(job_id, None)
            if not job_episodes:
                return _no_alert_decision()
            _atomic_write_json_unlocked(target, {"version": 1, "jobs": jobs}, prefix=".alert_state.")
            recovered = sorted(
                fc for fc, ep in job_episodes.items() if isinstance(ep, dict) and bool(ep.get("alerted"))
            )
            if not recovered:
                return _no_alert_decision()
            total_count = sum(int(job_episodes[fc].get("count", 0)) for fc in recovered)
            return {
                "action": "recover",
                "dispatch_push": True,
                "push_suppressed": False,
                "failure_class": None,
                "count": 0,
                "suppressed_since_last_push": 0,
                "recovered_classes": recovered,
                "recovered_count": total_count,
            }

        job_episodes = jobs.setdefault(job_id, {})

        if status in ("failed", "timeout"):
            fclass = status
            locked_ep = job_episodes.get("skipped_locked")
            if isinstance(locked_ep, dict) and not locked_ep.get("alerted"):
                job_episodes.pop("skipped_locked", None)

            ep = job_episodes.get(fclass)
            if not isinstance(ep, dict) or not ep.get("alerted"):
                ep = {
                    "first_seen_at": now_iso,
                    "last_seen_at": now_iso,
                    "last_notified_at": now_iso,
                    "count": 1,
                    "suppressed_count": 0,
                    "alerted": True,
                }
                job_episodes[fclass] = ep
                _atomic_write_json_unlocked(target, {"version": 1, "jobs": jobs}, prefix=".alert_state.")
                return {
                    "action": "emit",
                    "dispatch_push": True,
                    "push_suppressed": False,
                    "failure_class": fclass,
                    "count": 1,
                    "suppressed_since_last_push": 0,
                    "recovered_classes": [],
                    "recovered_count": 0,
                }

            ep["last_seen_at"] = now_iso
            ep["count"] = int(ep.get("count", 0)) + 1
            decision = _evaluate_cooldown_episode(
                ep,
                fclass=fclass,
                now_dt=now_dt,
                now_iso=now_iso,
                effective_cooldown=effective_cooldown,
            )
            _atomic_write_json_unlocked(target, {"version": 1, "jobs": jobs}, prefix=".alert_state.")
            return decision

        # status == "skipped_locked"
        fclass = "skipped_locked"
        ep = job_episodes.get(fclass)
        if not isinstance(ep, dict):
            ep = {
                "first_seen_at": now_iso,
                "last_seen_at": now_iso,
                "last_notified_at": None,
                "count": 0,
                "suppressed_count": 0,
                "alerted": False,
            }
            job_episodes[fclass] = ep

        ep["last_seen_at"] = now_iso
        ep["count"] = int(ep.get("count", 0)) + 1

        if not ep.get("alerted"):
            if int(ep["count"]) < SKIPPED_LOCKED_ALERT_THRESHOLD:
                _atomic_write_json_unlocked(target, {"version": 1, "jobs": jobs}, prefix=".alert_state.")
                return {
                    "action": "none",
                    "dispatch_push": False,
                    "push_suppressed": False,
                    "failure_class": fclass,
                    "count": int(ep["count"]),
                    "suppressed_since_last_push": 0,
                    "recovered_classes": [],
                    "recovered_count": 0,
                }
            ep["alerted"] = True
            ep["last_notified_at"] = now_iso
            ep["suppressed_count"] = 0
            _atomic_write_json_unlocked(target, {"version": 1, "jobs": jobs}, prefix=".alert_state.")
            return {
                "action": "emit",
                "dispatch_push": True,
                "push_suppressed": False,
                "failure_class": fclass,
                "count": int(ep["count"]),
                "suppressed_since_last_push": 0,
                "recovered_classes": [],
                "recovered_count": 0,
            }

        decision = _evaluate_cooldown_episode(
            ep,
            fclass=fclass,
            now_dt=now_dt,
            now_iso=now_iso,
            effective_cooldown=effective_cooldown,
        )
        _atomic_write_json_unlocked(target, {"version": 1, "jobs": jobs}, prefix=".alert_state.")
        return decision


def write_status_snapshot(snapshot: dict[str, Any], *, path: str | None = None) -> bool:
    """Atomically write `status.json` (UTF-8, LF) under a cross-platform file lock."""
    target = _cfg.status_path(path)
    parent = os.path.dirname(os.path.abspath(target)) or "."
    try:
        payload = json.dumps(snapshot, indent=2, default=str, ensure_ascii=False) + "\n"
    except (TypeError, ValueError) as exc:
        lpc.log_event("ERROR", "status_snapshot_write_error", error=type(exc).__name__)
        return False
    try:
        os.makedirs(parent, exist_ok=True)
        with lpc._file_lock(target + ".lock"):
            tmp_name: str | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    newline="\n",
                    dir=parent,
                    prefix=".status.",
                    suffix=".tmp",
                    delete=False,
                ) as tf:
                    tmp_name = tf.name
                    tf.write(payload)
                    tf.flush()
                    os.fsync(tf.fileno())
                if os.name != "nt":
                    with contextlib.suppress(OSError):
                        os.chmod(tmp_name, 0o644)
                os.replace(tmp_name, target)
                tmp_name = None
            finally:
                if tmp_name and os.path.exists(tmp_name):
                    with contextlib.suppress(OSError):
                        os.unlink(tmp_name)
        return True
    except OSError as exc:
        lpc.log_event("ERROR", "status_snapshot_write_error", error=type(exc).__name__)
        return False


def _read_db_status_ro(db_file: str) -> dict[str, Any]:
    out: dict[str, Any] = {
        "db_present": False,
        "schema_version": 0,
        "sync_state": {},
        "jobs": {},
    }
    if not db_file or not os.path.isfile(db_file):
        return out
    out["db_present"] = True
    uri = f"{pathlib.Path(os.path.abspath(db_file)).as_uri()}?mode=ro"
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(uri, uri=True, timeout=5.0)
        con.row_factory = sqlite3.Row
    except sqlite3.Error:
        if con is not None:
            con.close()
        return out

    try:
        with contextlib.suppress(sqlite3.Error):
            row = con.execute("pragma user_version").fetchone()
            out["schema_version"] = int(row[0]) if row else 0

        with contextlib.suppress(sqlite3.Error):
            sync_row = con.execute(
                "select source, updated_at, last_good_at, last_good_soc,"
                " consecutive_rejections, last_rejected_at, alert_sent, last_reason"
                " from sync_state order by updated_at desc limit 1"
            ).fetchone()
            if sync_row is not None:
                out["sync_state"] = dict(sync_row)

        with contextlib.suppress(sqlite3.Error):
            has_jr = con.execute(
                "select 1 from sqlite_master where type='table' and name='job_runs'"
            ).fetchone()
            if has_jr:
                latest_rows = con.execute(
                    "select jr.job_id, jr.started_at, jr.finished_at, jr.duration_ms,"
                    " jr.status, jr.exit_code, jr.code_version"
                    " from job_runs jr"
                    " inner join ("
                    "   select job_id, max(id) as max_id from job_runs group by job_id"
                    " ) latest on jr.id = latest.max_id"
                    " order by jr.job_id asc"
                ).fetchall()
                out["jobs"] = {str(r["job_id"]): dict(r) for r in latest_rows}
    finally:
        con.close()
    return out


def configured_delivery_channels() -> dict[str, Any]:
    """Return non-secret external alert push channel status (`ha_notify` / `webhook` names only)."""
    channels: list[str] = []
    invalid: list[str] = []
    raw_ha = _cfg.ha_notify_service()
    if raw_ha:
        if _normalize_ha_notify_target(raw_ha) is not None:
            channels.append("ha_notify")
        else:
            invalid.append("ha_notify")
    raw_webhook = _cfg.alert_webhook_url()
    if raw_webhook:
        if _validate_http_url(raw_webhook):
            channels.append("webhook")
        else:
            invalid.append("webhook")
    out: dict[str, Any] = {"configured": bool(channels), "channels": channels}
    if invalid:
        out["invalid_channels"] = invalid
    return out


def build_status_snapshot(
    *,
    db_path: str | None = None,
    schedule_path: str | None = None,
    override_path: str | None = None,
    alerts_file: str | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Assemble the non-secret operational summary shared by `status.json` and `GET /status`."""
    resolved_db = ldb.db_path(db_path)
    db_info = _read_db_status_ro(resolved_db)

    paused_jobs: list[str] = []
    paused_reason = ""
    schedule_error: str | None = None
    try:
        # Late import: job_runner imports alerts at top level.
        from luxpower import job_runner as _jr

        eff = _jr.effective_jobs(schedule_path=schedule_path, override_path=override_path)
        for job in eff:
            if not job.get("enabled", True):
                paused_jobs.append(str(job["id"]))
                if not paused_reason and job.get("paused_reason"):
                    paused_reason = str(job["paused_reason"])
    except (OSError, ValueError) as exc:
        schedule_error = str(exc)

    recent_alerts = read_alerts(path=alerts_file, limit=20)
    snapshot: dict[str, Any] = {
        "updated_at": _utc_z(_utc_now(now)),
        "git_sha": lpc.code_version(),
        "bank_epoch": (os.environ.get("LUXPOWER_BANK_EPOCH") or "unassigned").strip() or "unassigned",
        "db_present": db_info["db_present"],
        "schema_version": db_info["schema_version"],
        "expected_schema_version": ldb.SCHEMA_VERSION,
        "sync_state": db_info["sync_state"],
        "paused_jobs": sorted(paused_jobs),
        "paused_reason": paused_reason,
        "jobs": db_info["jobs"],
        "alert_delivery": configured_delivery_channels(),
        "recent_alerts_count": len(recent_alerts),
        "latest_alert": recent_alerts[0] if recent_alerts else None,
    }
    if schedule_error is not None:
        snapshot["schedule_error"] = schedule_error
    return snapshot
