#!/usr/bin/env python3
"""Standalone job scheduler manifest loader, crontab generator, and job runner (#6).

Replaces Hermes cron + host-bound `*.sh` wrappers for standalone container
operation:
  * Loads and validates `config/schedule.json` (never permits `--execute`).
  * Applies host-mounted `jobs_override.json` (`disabled` / `enabled` / `reason`),
    failing loud if the override file exists but is malformed.
  * Acquires a cross-platform non-blocking per-job lock (POSIX `fcntl.flock`
    with `LOCK_NB`, Windows `msvcrt.locking` with `LK_NBLCK`).
  * Runs each job as an isolated subprocess (`sys.executable`) without piping,
    preserving exact exit codes while capturing stdout, stderr, and duration.
  * Records every run to `job_runs` in `luxpower.db` (schema v6) and mirrors a
    structured `job_run` event into `luxpower.log`.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import errno
import json
import math
import os
import pathlib
import re
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from luxpower import alerts as _alerts
from luxpower import common as lpc
from luxpower import config as _cfg
from luxpower import db as ldb

fcntl: Any
try:
    import fcntl as _fcntl
except ImportError:
    fcntl = None
else:
    fcntl = _fcntl

msvcrt: Any
try:
    import msvcrt as _msvcrt
except ImportError:
    msvcrt = None
else:
    msvcrt = _msvcrt

REPO_ROOT = _cfg.REPO_ROOT
DEFAULT_CRONTAB_FILE = os.path.join(REPO_ROOT, "config", "crontab")
MAX_OUTPUT_CHARS = 16384
DEFAULT_TIMEOUT_S = 300.0
DEFAULT_RETENTION_DAYS = 180
_CRON_FIELD_RE = re.compile(r"^[0-9*/,-]+$")
_JOB_ID_RE = re.compile(r"^[a-z0-9_]+$")


def _validate_cron(expr: str, job_id: str) -> None:
    parts = expr.strip().split()
    if len(parts) != 5 or not all(_CRON_FIELD_RE.match(p) for p in parts):
        raise ValueError(f"job {job_id!r} has invalid 5-field cron expression: {expr!r}")


def _validate_args(args: Any, job_id: str) -> list[str]:
    if args is None:
        return []
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise ValueError(f"job {job_id!r} args must be a list of strings")
    for token in args:
        if token == "--execute" or token.startswith("--execute="):
            raise ValueError(f"job {job_id!r} forbids --execute in standalone schedule")
    return list(args)


def _require_bool(entry: dict[str, Any], key: str, default: bool, job_id: str) -> bool:
    if key not in entry:
        return default
    value = entry[key]
    if not isinstance(value, bool):
        raise ValueError(f"job {job_id!r} field {key!r} must be a boolean, got {value!r}")
    return value


def _utc_now(now: dt.datetime | None) -> dt.datetime:
    if now is None:
        return dt.datetime.now(dt.UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=dt.UTC)
    return now.astimezone(dt.UTC)


def load_schedule(path: str | None = None) -> dict[str, Any]:
    """Load and validate the solar schedule manifest (`config/schedule.json`)."""
    target = _cfg.schedule_file(path)
    raw = json.loads(pathlib.Path(target).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"schedule manifest {target} must be a JSON object")
    tz = str(raw.get("timezone") or "").strip()
    if not tz:
        raise ValueError(f"schedule manifest {target} must declare timezone")
    try:
        ZoneInfo(tz)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"schedule manifest {target} has unknown timezone {tz!r}") from exc

    jobs_raw = raw.get("jobs")
    if not isinstance(jobs_raw, list) or not jobs_raw:
        raise ValueError(f"schedule manifest {target} must contain a non-empty jobs list")

    seen_ids: set[str] = set()
    validated: list[dict[str, Any]] = []
    for entry in jobs_raw:
        if not isinstance(entry, dict):
            raise ValueError(f"schedule manifest {target} contains non-object job entry")
        job_id = str(entry.get("id") or "").strip()
        if not job_id or not _JOB_ID_RE.match(job_id):
            raise ValueError(f"invalid job id {job_id!r} in {target}")
        if job_id in seen_ids:
            raise ValueError(f"duplicate job id {job_id!r} in {target}")
        seen_ids.add(job_id)

        cron = str(entry.get("cron") or "").strip()
        _validate_cron(cron, job_id)

        script = str(entry.get("script") or "").strip()
        if not script:
            raise ValueError(f"job {job_id!r} missing script")

        args = _validate_args(entry.get("args"), job_id)
        tier = int(entry.get("tier", 3))
        enabled = _require_bool(entry, "enabled", True, job_id)
        silent_on_success = _require_bool(entry, "silent_on_success", False, job_id)
        alert_on_stdout = _require_bool(entry, "alert_on_stdout", False, job_id)
        prune = _require_bool(entry, "prune", False, job_id)
        timeout_s = float(entry.get("timeout_s", DEFAULT_TIMEOUT_S))
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError(f"job {job_id!r} timeout_s must be positive and finite")
        retention_days = int(entry.get("retention_days", DEFAULT_RETENTION_DAYS))
        if retention_days <= 0:
            raise ValueError(f"job {job_id!r} retention_days must be positive")

        validated.append(
            {
                "id": job_id,
                "name": str(entry.get("name") or job_id),
                "cron": cron,
                "script": script,
                "args": args,
                "tier": tier,
                "enabled": enabled,
                "timeout_s": timeout_s,
                "silent_on_success": silent_on_success,
                "alert_on_stdout": alert_on_stdout,
                "prune": prune,
                "retention_days": retention_days,
            }
        )
    return {"timezone": tz, "jobs": validated}


def load_jobs_override(path: str | None = None) -> dict[str, Any]:
    """Load optional operator override (`jobs_override.json`).

    Missing file -> no overrides (empty sets).
    Present but unreadable or malformed -> raises so a typo never silently
    un-pauses jobs during an outage.
    """
    target = _cfg.jobs_override_file(path)
    if not os.path.exists(target):
        return {"disabled": set(), "enabled": set(), "reason": "", "path": target, "present": False}
    raw = json.loads(pathlib.Path(target).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"jobs override {target} must be a JSON object")

    disabled_raw = raw.get("disabled", [])
    enabled_raw = raw.get("enabled", [])
    if not isinstance(disabled_raw, list) or not all(isinstance(x, str) for x in disabled_raw):
        raise ValueError(f"jobs override {target} 'disabled' must be a list of job IDs")
    if not isinstance(enabled_raw, list) or not all(isinstance(x, str) for x in enabled_raw):
        raise ValueError(f"jobs override {target} 'enabled' must be a list of job IDs")
    reason = str(raw.get("reason") or "").strip()
    return {
        "disabled": {x.strip() for x in disabled_raw if x.strip()},
        "enabled": {x.strip() for x in enabled_raw if x.strip()},
        "reason": reason,
        "path": target,
        "present": True,
    }


def effective_jobs(
    schedule_path: str | None = None,
    override_path: str | None = None,
) -> list[dict[str, Any]]:
    """Return schedule jobs merged with runtime `jobs_override.json` state.

    Precedence: `disabled` in override > `enabled` in override > manifest `enabled`.
    """
    manifest = load_schedule(schedule_path)
    override = load_jobs_override(override_path)
    disabled = override["disabled"]
    forced_enabled = override["enabled"]
    reason = override["reason"]

    out: list[dict[str, Any]] = []
    for job in manifest["jobs"]:
        jid = job["id"]
        if jid in disabled:
            eff_enabled = False
            paused_reason = reason or "disabled in jobs_override.json"
        elif jid in forced_enabled:
            eff_enabled = True
            paused_reason = ""
        else:
            eff_enabled = bool(job["enabled"])
            paused_reason = "" if eff_enabled else "disabled in schedule.json"
        merged = dict(job)
        merged["enabled"] = eff_enabled
        merged["state"] = "scheduled" if eff_enabled else "paused"
        merged["paused_reason"] = paused_reason
        out.append(merged)
    return out


def render_crontab(schedule_path: str | None = None) -> str:
    """Render deterministic LF `supercronic` crontab from `config/schedule.json`."""
    manifest = load_schedule(schedule_path)
    tz = manifest["timezone"]
    lines = [
        f"# Generated from config/schedule.json (TZ={tz}) — do not edit by hand.",
        "# Verify sync: python3 bin/job_runner.py --check-crontab",
        f"CRON_TZ={tz}",
    ]
    for job in manifest["jobs"]:
        prune_flag = "--prune " if job.get("prune") else ""
        lines.append(f"{job['cron']} python3 bin/job_runner.py {prune_flag}{job['id']}")
    return "\n".join(lines) + "\n"


def _tail(text: str | None, limit: int = MAX_OUTPUT_CHARS) -> str:
    if not text:
        return ""
    if len(text) <= limit:
        return text
    return text[-limit:]


@contextlib.contextmanager
def try_job_lock(lock_path: str) -> Iterator[bool]:
    """Cross-platform non-blocking exclusive per-job lock; yields True if acquired."""
    parent = os.path.dirname(os.path.abspath(lock_path))
    if parent:
        os.makedirs(parent, exist_ok=True)

    if fcntl is not None:
        with open(lock_path, "a", encoding="utf-8") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, PermissionError):
                yield False
                return
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                    yield False
                    return
                raise
            try:
                yield True
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(fh, fcntl.LOCK_UN)
        return

    if msvcrt is not None:
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0)
        fd = os.open(lock_path, flags, 0o666)
        try:
            lock_fh = os.fdopen(fd, "r+b", buffering=0)
        except BaseException:
            os.close(fd)
            raise
        with lock_fh as lock:
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EDEADLK):
                    yield False
                    return
                raise
            try:
                yield True
            finally:
                with contextlib.suppress(OSError):
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        return

    yield True


def active_job_locks(locks_dir: str | None = None) -> list[str]:
    """Return sorted job IDs currently holding a per-job lock under locks_dir.

    Probes existing `*.lock` files with a non-blocking exclusive lock and releases
    immediately if unheld (intended for shutdown drain checks, not concurrent hot loops).
    """
    lock_root = pathlib.Path(_cfg.locks_dir(locks_dir))
    if not lock_root.is_dir():
        return []
    try:
        entries = sorted(lock_root.glob("*.lock"))
    except OSError:
        return []

    active: list[str] = []
    for entry in entries:
        try:
            if not entry.is_file():
                continue
        except OSError:
            continue

        if fcntl is not None:
            try:
                with open(entry, "rb") as fh:
                    try:
                        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except (BlockingIOError, PermissionError):
                        active.append(entry.stem)
                    except OSError as exc:
                        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                            active.append(entry.stem)
                        else:
                            raise
                    else:
                        with contextlib.suppress(OSError):
                            fcntl.flock(fh, fcntl.LOCK_UN)
            except OSError:
                continue
        elif msvcrt is not None:
            flags = os.O_RDWR | getattr(os, "O_BINARY", 0)
            try:
                fd = os.open(str(entry), flags)
            except OSError:
                continue
            try:
                lock_fh = os.fdopen(fd, "r+b", buffering=0)
            except OSError:
                with contextlib.suppress(OSError):
                    os.close(fd)
                continue
            except BaseException:
                with contextlib.suppress(OSError):
                    os.close(fd)
                raise
            try:
                with lock_fh as lock:
                    lock.seek(0)
                    try:
                        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    except OSError as exc:
                        if exc.errno in (errno.EACCES, errno.EDEADLK):
                            active.append(entry.stem)
                    else:
                        with contextlib.suppress(OSError):
                            lock.seek(0)
                            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                continue
    return sorted(active)


def _resolve_script(script: str, *, allow_external: bool) -> pathlib.Path:
    raw = pathlib.Path(script)
    if raw.is_absolute():
        if not allow_external:
            raise ValueError(f"scheduled script must be repo-relative: {script!r}")
        resolved = raw.resolve()
    else:
        repo = pathlib.Path(REPO_ROOT).resolve()
        resolved = (repo / raw).resolve()
        if not allow_external and os.path.commonpath([str(repo), str(resolved)]) != str(repo):
            raise ValueError(f"scheduled script escapes repo root: {script!r}")
    if not resolved.is_file():
        raise FileNotFoundError(f"scheduled script not found: {resolved}")
    return resolved


def _persist_and_log(
    *,
    db_path: str | None,
    job_id: str,
    started_at: str,
    finished_at: str,
    duration_ms: int,
    status: str,
    exit_code: int | None,
    stdout_tail: str,
    stderr_tail: str,
    code_ver: str,
    level: str,
    extra_log: dict[str, Any] | None = None,
) -> None:
    recorded = False
    try:
        row_id = ldb.record_job_run(
            db_path,
            job_id=job_id,
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=duration_ms,
            status=status,
            exit_code=exit_code,
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
            code_version=code_ver,
        )
        recorded = row_id is not None
        if not recorded:
            lpc.log_event(
                "WARNING",
                "job_run_not_recorded",
                job_id=job_id,
                db_path=db_path,
                status=status,
            )
    except Exception as exc:  # noqa: BLE001 - DB write failure must still log & report
        print(f"job_runner: failed to record job_runs row for {job_id}: {exc}", file=sys.stderr)
        lpc.log_event("ERROR", "job_run_store_error", job_id=job_id, error=str(exc))
    detail: dict[str, Any] = {
        "job_id": job_id,
        "status": status,
        "exit_code": exit_code,
        "duration_ms": duration_ms,
        "code_version": code_ver,
        "recorded": recorded,
    }
    if extra_log:
        detail.update(extra_log)
    lpc.log_event(level, "job_run", **detail)


def _retention_map(jobs: list[dict[str, Any]]) -> dict[str, int]:
    return {j["id"]: int(j.get("retention_days", DEFAULT_RETENTION_DAYS)) for j in jobs}


_WARNING_RE = re.compile(
    r"(?:⚠️|\bunrecovered\b|\bunresolved\b|\bcheck_failed\b|\bfailed\b|trial heartbeat\s*\[)",
    re.IGNORECASE,
)
_RECOVERY_RE = re.compile(
    r"(?:✅|\brecovered\b|\bknown fault cleared\b|\bcleared\b)",
    re.IGNORECASE,
)


def _classify_stdout_severity(message: str) -> str:
    """Return INFO only when stdout is purely a recovery/cleared notice; WARNING otherwise."""
    if _WARNING_RE.search(message):
        return "WARNING"
    non_empty = [ln for ln in message.splitlines() if ln.strip()]
    top_level = [ln for ln in non_empty if not ln[:1].isspace()] or non_empty
    if top_level and all(_RECOVERY_RE.search(ln) for ln in top_level):
        return "INFO"
    return "WARNING"


def _maybe_emit_alert_and_refresh_status(
    *,
    job: dict[str, Any],
    status: str,
    exit_code: int | None,
    stdout_tail: str,
    stderr_tail: str,
    code_ver: str,
    finished_dt: dt.datetime,
    db_path: str | None,
    schedule_path: str | None,
    override_path: str | None,
) -> None:
    """Emit standalone alert when warranted and atomically refresh `status.json`.

    Never raises: alert transport or status-file I/O failures must never mask a
    job's captured output or exit code.
    """
    job_id = str(job["id"])
    try:
        if status in ("failed", "timeout"):
            decision = _alerts.evaluate_job_alert_state(job_id, status, now=finished_dt)
            body = (
                stderr_tail.strip()
                or stdout_tail.strip()
                or f"job {job_id} exited with status={status} exit_code={exit_code}"
            )
            if decision["action"] == "emit":
                _alerts.emit_alert(
                    job_id=job_id,
                    severity="ERROR",
                    message=body,
                    exit_code=exit_code,
                    status=status,
                    code_version=code_ver,
                    now=finished_dt,
                    dispatch_push=bool(decision["dispatch_push"]),
                )
        elif status == "skipped_locked":
            decision = _alerts.evaluate_job_alert_state(job_id, status, now=finished_dt)
            if decision["action"] == "emit":
                count = int(decision.get("count", _alerts.SKIPPED_LOCKED_ALERT_THRESHOLD))
                body = (
                    f"job {job_id} skipped_locked for {count} consecutive ticks "
                    "(previous run still holding lock)"
                )
                _alerts.emit_alert(
                    job_id=job_id,
                    severity="WARNING",
                    message=body,
                    exit_code=exit_code,
                    status=status,
                    code_version=code_ver,
                    now=finished_dt,
                    dispatch_push=bool(decision["dispatch_push"]),
                )
        elif status == "ok":
            decision = _alerts.evaluate_job_alert_state(job_id, status, now=finished_dt)
            if decision["action"] == "recover":
                classes = ", ".join(decision.get("recovered_classes") or ())
                rec_count = int(decision.get("recovered_count", 0))
                _alerts.emit_alert(
                    job_id=job_id,
                    severity="INFO",
                    message=f"job {job_id} recovered (cleared {classes}; {rec_count} failed tick(s))",
                    exit_code=exit_code,
                    status=status,
                    code_version=code_ver,
                    now=finished_dt,
                    dispatch_push=True,
                )
            if job.get("alert_on_stdout") and stdout_tail.strip():
                body = stdout_tail.strip()
                _alerts.emit_alert(
                    job_id=job_id,
                    severity=_classify_stdout_severity(body),
                    message=body,
                    exit_code=exit_code,
                    status=status,
                    code_version=code_ver,
                    now=finished_dt,
                )
    except Exception as exc:  # noqa: BLE001 - alert failure must not mask child result
        lpc.log_event("ERROR", "job_runner_alert_error", job_id=job_id, error_type=type(exc).__name__)

    try:
        snap = _alerts.build_status_snapshot(
            db_path=db_path,
            schedule_path=schedule_path,
            override_path=override_path,
            now=finished_dt,
        )
        _alerts.write_status_snapshot(snap)
    except Exception as exc:  # noqa: BLE001 - status refresh failure must not mask child result
        lpc.log_event("ERROR", "job_runner_status_error", job_id=job_id, error_type=type(exc).__name__)


def run_job(
    job_id: str,
    *,
    schedule_path: str | None = None,
    override_path: str | None = None,
    db_path: str | None = None,
    locks_dir: str | None = None,
    now: dt.datetime | None = None,
    prune: bool = False,
    allow_external_scripts: bool = False,
) -> int:
    """Execute one scheduled job with override check, overlap lock, and DB/log recording."""
    try:
        jobs = effective_jobs(schedule_path=schedule_path, override_path=override_path)
    except (OSError, ValueError) as exc:
        print(f"job_runner: configuration error for {job_id}: {exc}", file=sys.stderr)
        lpc.log_event("ERROR", "job_runner_config_error", job_id=job_id, error=str(exc))
        try:
            snap = _alerts.build_status_snapshot(
                db_path=db_path,
                schedule_path=schedule_path,
                override_path=override_path,
                now=_utc_now(now),
            )
            _alerts.write_status_snapshot(snap)
        except Exception as snap_exc:  # noqa: BLE001 - status refresh must not mask config error
            lpc.log_event("ERROR", "job_runner_status_error", job_id=job_id, error_type=type(snap_exc).__name__)
        return 2

    by_id = {j["id"]: j for j in jobs}
    job = by_id.get(job_id)
    if job is None:
        print(f"job_runner: unknown job id {job_id!r}", file=sys.stderr)
        lpc.log_event("ERROR", "job_runner_unknown_job", job_id=job_id)
        return 2

    code_ver = lpc.code_version()
    started_dt = _utc_now(now)
    started_iso = started_dt.isoformat()

    if not job["enabled"]:
        _persist_and_log(
            db_path=db_path,
            job_id=job_id,
            started_at=started_iso,
            finished_at=started_iso,
            duration_ms=0,
            status="skipped_paused",
            exit_code=None,
            stdout_tail="",
            stderr_tail="",
            code_ver=code_ver,
            level="INFO",
            extra_log={"reason": job.get("paused_reason", "")},
        )
        _maybe_emit_alert_and_refresh_status(
            job=job,
            status="skipped_paused",
            exit_code=None,
            stdout_tail="",
            stderr_tail="",
            code_ver=code_ver,
            finished_dt=started_dt,
            db_path=db_path,
            schedule_path=schedule_path,
            override_path=override_path,
        )
        return 0

    lock_root = _cfg.locks_dir(locks_dir)
    lock_file = os.path.join(lock_root, f"{job_id}.lock")
    try:
        with try_job_lock(lock_file) as acquired:
            if not acquired:
                _persist_and_log(
                    db_path=db_path,
                    job_id=job_id,
                    started_at=started_iso,
                    finished_at=started_iso,
                    duration_ms=0,
                    status="skipped_locked",
                    exit_code=None,
                    stdout_tail="",
                    stderr_tail="",
                    code_ver=code_ver,
                    level="WARNING",
                )
                _maybe_emit_alert_and_refresh_status(
                    job=job,
                    status="skipped_locked",
                    exit_code=None,
                    stdout_tail="",
                    stderr_tail="",
                    code_ver=code_ver,
                    finished_dt=started_dt,
                    db_path=db_path,
                    schedule_path=schedule_path,
                    override_path=override_path,
                )
                return 0

            try:
                script_path = _resolve_script(job["script"], allow_external=allow_external_scripts)
            except (OSError, ValueError) as exc:
                print(f"job_runner: script error for {job_id}: {exc}", file=sys.stderr)
                err_tail = _tail(str(exc))
                _persist_and_log(
                    db_path=db_path,
                    job_id=job_id,
                    started_at=started_iso,
                    finished_at=started_iso,
                    duration_ms=0,
                    status="failed",
                    exit_code=2,
                    stdout_tail="",
                    stderr_tail=err_tail,
                    code_ver=code_ver,
                    level="ERROR",
                )
                _maybe_emit_alert_and_refresh_status(
                    job=job,
                    status="failed",
                    exit_code=2,
                    stdout_tail="",
                    stderr_tail=err_tail,
                    code_ver=code_ver,
                    finished_dt=started_dt,
                    db_path=db_path,
                    schedule_path=schedule_path,
                    override_path=override_path,
                )
                return 2

            cmd = [sys.executable, str(script_path), *job["args"]]
            t0 = time.monotonic()

            class _TerminatedBySignal(Exception):
                def __init__(self, signum: int) -> None:
                    super().__init__(f"signal {signum}")
                    self.signum = signum

            sigterm_hit = False

            def _on_sigterm(signum: int, _frame: Any) -> None:
                nonlocal sigterm_hit
                if sigterm_hit:
                    return
                sigterm_hit = True
                with contextlib.suppress(ValueError, OSError):
                    signal.signal(signal.SIGTERM, signal.SIG_IGN)
                raise _TerminatedBySignal(signum)

            def _decode_stream(raw: Any) -> str:
                if isinstance(raw, bytes):
                    return raw.decode("utf-8", errors="replace")
                return str(raw) if raw else ""

            def _signal_child_group(child: subprocess.Popen[str], sig: int) -> None:
                pid = getattr(child, "pid", None)
                if sys.platform != "win32" and hasattr(os, "killpg") and isinstance(pid, int) and pid > 0:
                    try:
                        os.killpg(pid, sig)
                        return
                    except OSError:
                        pass
                if sig == getattr(signal, "SIGKILL", 9):
                    with contextlib.suppress(OSError):
                        child.kill()
                else:
                    with contextlib.suppress(OSError):
                        child.terminate()

            def _drain_stopped_child(child: subprocess.Popen[str], *, grace_s: float) -> tuple[str, str]:
                if grace_s > 0:
                    _signal_child_group(child, signal.SIGTERM)
                    try:
                        return child.communicate(timeout=grace_s)
                    except subprocess.TimeoutExpired:
                        pass
                    except (AttributeError, ValueError, OSError):
                        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                            child.wait(timeout=grace_s)
                if child.poll() is None:
                    _signal_child_group(child, getattr(signal, "SIGKILL", 9))
                try:
                    return child.communicate(timeout=5.0)
                except subprocess.TimeoutExpired as drain_exc:
                    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                        child.wait(timeout=2.0)
                    return _decode_stream(drain_exc.stdout), _decode_stream(drain_exc.stderr)
                except (AttributeError, ValueError, OSError):
                    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                        child.wait(timeout=2.0)
                    return "", ""

            def _disarm_sigterm_for_bookkeeping() -> None:
                nonlocal sigterm_hit
                sigterm_hit = True
                if installed_sigterm:
                    with contextlib.suppress(ValueError, OSError):
                        signal.signal(signal.SIGTERM, signal.SIG_IGN)

            saved_sigterm: Any = None
            installed_sigterm = False
            try:
                with contextlib.suppress(ValueError, OSError):
                    saved_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
                    installed_sigterm = True

                proc: subprocess.Popen[str] | None = None
                try:
                    proc = subprocess.Popen(
                        cmd,
                        cwd=REPO_ROOT,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        start_new_session=(sys.platform != "win32"),
                    )
                    raw_out_text, raw_err_text = proc.communicate(timeout=job["timeout_s"])
                    # Disarm SIGTERM immediately once the child has completed so a late
                    # shutdown signal cannot overwrite exit_code or abort bookkeeping (#106).
                    _disarm_sigterm_for_bookkeeping()
                    duration_ms = max(0, int(round((time.monotonic() - t0) * 1000)))
                    finished_dt = (
                        started_dt + dt.timedelta(milliseconds=duration_ms)
                        if now is not None
                        else dt.datetime.now(dt.UTC)
                    )
                    finished_iso = finished_dt.isoformat()
                    exit_code = int(proc.returncode)
                    status = "ok" if exit_code == 0 else "failed"
                    stdout_tail = _tail(raw_out_text)
                    stderr_tail = _tail(raw_err_text)
                    level = "INFO" if exit_code == 0 else "ERROR"
                except _TerminatedBySignal as term_exc:
                    _disarm_sigterm_for_bookkeeping()
                    raw_out_text, raw_err_text = (
                        _drain_stopped_child(proc, grace_s=3.0) if proc is not None else ("", "")
                    )
                    duration_ms = max(0, int(round((time.monotonic() - t0) * 1000)))
                    finished_dt = (
                        started_dt + dt.timedelta(milliseconds=duration_ms)
                        if now is not None
                        else dt.datetime.now(dt.UTC)
                    )
                    finished_iso = finished_dt.isoformat()
                    exit_code = 128 + int(term_exc.signum)
                    status = "failed"
                    stdout_tail = _tail(raw_out_text)
                    stderr_tail = _tail(f"{raw_err_text}\njob_runner: terminated by SIGTERM".strip())
                    level = "ERROR"
                except subprocess.TimeoutExpired:
                    _disarm_sigterm_for_bookkeeping()
                    raw_out_text, raw_err_text = (
                        _drain_stopped_child(proc, grace_s=0.0) if proc is not None else ("", "")
                    )
                    duration_ms = max(0, int(round((time.monotonic() - t0) * 1000)))
                    finished_dt = (
                        started_dt + dt.timedelta(milliseconds=duration_ms)
                        if now is not None
                        else dt.datetime.now(dt.UTC)
                    )
                    finished_iso = finished_dt.isoformat()
                    exit_code = 124
                    status = "timeout"
                    stdout_tail = _tail(raw_out_text)
                    stderr_tail = _tail(f"{raw_err_text}\njob_runner: timed out after {job['timeout_s']}s".strip())
                    level = "ERROR"
                finally:
                    _disarm_sigterm_for_bookkeeping()
                    if proc is not None:
                        if proc.poll() is None:
                            _signal_child_group(proc, getattr(signal, "SIGKILL", 9))
                            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                                proc.wait(timeout=5.0)
                        if proc.stdout is not None:
                            with contextlib.suppress(OSError):
                                proc.stdout.close()
                        if proc.stderr is not None:
                            with contextlib.suppress(OSError):
                                proc.stderr.close()

                _persist_and_log(
                    db_path=db_path,
                    job_id=job_id,
                    started_at=started_iso,
                    finished_at=finished_iso,
                    duration_ms=duration_ms,
                    status=status,
                    exit_code=exit_code,
                    stdout_tail=stdout_tail,
                    stderr_tail=stderr_tail,
                    code_ver=code_ver,
                    level=level,
                )

                if prune or job.get("prune"):
                    try:
                        target_db = ldb.db_path(db_path)
                        if os.path.exists(target_db):
                            con = ldb.connect(target_db)
                            try:
                                if ldb.schema_version(con) >= 6:
                                    ldb.prune_job_runs(con, _retention_map(jobs), now=started_dt)
                            finally:
                                con.close()
                    except Exception as exc:  # noqa: BLE001 - prune failure must not mask child result
                        print(f"job_runner: prune error after {job_id}: {exc}", file=sys.stderr)
                        lpc.log_event("ERROR", "job_run_prune_error", job_id=job_id, error=str(exc))

                _maybe_emit_alert_and_refresh_status(
                    job=job,
                    status=status,
                    exit_code=exit_code,
                    stdout_tail=stdout_tail,
                    stderr_tail=stderr_tail,
                    code_ver=code_ver,
                    finished_dt=finished_dt,
                    db_path=db_path,
                    schedule_path=schedule_path,
                    override_path=override_path,
                )
            finally:
                if installed_sigterm:
                    with contextlib.suppress(ValueError, OSError):
                        signal.signal(signal.SIGTERM, saved_sigterm)

            emit_output = exit_code != 0 or not job["silent_on_success"]
            if emit_output:
                if stdout_tail:
                    sys.stdout.write(stdout_tail)
                    if not stdout_tail.endswith("\n"):
                        sys.stdout.write("\n")
                if stderr_tail:
                    sys.stderr.write(stderr_tail)
                    if not stderr_tail.endswith("\n"):
                        sys.stderr.write("\n")
            return exit_code
    except OSError as exc:
        print(f"job_runner: lock error for {job_id}: {exc}", file=sys.stderr)
        lpc.log_event("ERROR", "job_runner_lock_error", job_id=job_id, error=str(exc))
        return 2


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Standalone LuxPower job runner and schedule utility")
    ap.add_argument("job_id", nargs="?", help="Job ID from config/schedule.json to execute")
    ap.add_argument("--schedule", default=None, help="Override path to schedule.json")
    ap.add_argument("--override", default=None, help="Override path to jobs_override.json")
    ap.add_argument("--db", default=None, help="Override path to luxpower.db")
    ap.add_argument("--locks-dir", default=None, help="Override directory for per-job lock files")
    ap.add_argument("--render-crontab", action="store_true", help="Print supercronic crontab to stdout")
    ap.add_argument("--check-crontab", default=None, nargs="?", const=DEFAULT_CRONTAB_FILE,
                    help="Verify crontab file matches config/schedule.json")
    ap.add_argument("--list", action="store_true", help="List effective jobs as JSON")
    ap.add_argument("--prune", action="store_true", help="Prune aged job_runs rows per retention policy")
    args = ap.parse_args(argv)

    if args.render_crontab:
        sys.stdout.write(render_crontab(args.schedule))
        return 0

    if args.check_crontab is not None:
        expected = render_crontab(args.schedule)
        try:
            actual = pathlib.Path(args.check_crontab).read_text(encoding="utf-8")
        except OSError as exc:
            print(f"cannot read crontab {args.check_crontab}: {exc}", file=sys.stderr)
            return 1
        if actual != expected:
            print(f"crontab out of sync with schedule.json: {args.check_crontab}", file=sys.stderr)
            return 1
        return 0

    if args.list:
        print(json.dumps(effective_jobs(args.schedule, args.override), indent=2))
        return 0

    if args.prune and not args.job_id:
        jobs = load_schedule(args.schedule)["jobs"]
        target_db = ldb.db_path(args.db)
        if not os.path.exists(target_db):
            print(f"job_runner: no store at {target_db}", file=sys.stderr)
            return 2
        con = ldb.connect(target_db)
        try:
            if ldb.schema_version(con) < 6:
                print(f"job_runner: {target_db} is below schema v6", file=sys.stderr)
                return 2
            deleted = ldb.prune_job_runs(con, _retention_map(jobs))
            print(f"pruned {deleted} job_runs row(s)")
            return 0
        finally:
            con.close()

    if not args.job_id:
        ap.error("provide a job_id or one of --render-crontab / --check-crontab / --list / --prune")

    return run_job(
        args.job_id,
        schedule_path=args.schedule,
        override_path=args.override,
        db_path=args.db,
        locks_dir=args.locks_dir,
        prune=args.prune,
    )
