#!/usr/bin/env python3
"""Container entrypoint and dual-process supervisor for standalone `luxpower-optimizer` (#8).

Subcommands:
  * `serve` (default): fail-loud read-only DB schema gate (`?mode=ro`; never
    auto-creates or auto-migrates `luxpower.db`), then supervises `supercronic`
    and the strictly read-only `status_server` with clean `SIGTERM`/`SIGINT`
    propagation and immediate sibling teardown if either child exits.
  * `backup`: creates a verified online SQLite backup (`sqlite3.Connection.backup`)
    under `<backups>/luxpower.db.bak.<ts>[-<label>]` without modifying the source DB.
  * `migrate`: runs explicit `python -m luxpower.db migrate` (passes `--create`
    / `--db` through when supplied).
  * `preflight`: runs `bin/trial_preflight.py`.
  * `catchup`: runs `bin/verify_daily_catchup.py`.
  * `run <job_id>`: executes one job via `bin/job_runner.py` (rejects `--execute`).
"""

from __future__ import annotations

import argparse
import contextlib
import math
import os
import pathlib
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from typing import Any

from luxpower import alerts as _alerts
from luxpower import common as lpc
from luxpower import config as _cfg
from luxpower import db as ldb
from luxpower import job_runner as _job_runner

REPO_ROOT = pathlib.Path(_cfg.REPO_ROOT)
BIN_DIR = REPO_ROOT / "bin"
DEFAULT_CRONTAB_FILE = str(REPO_ROOT / "config" / "crontab")
DEFAULT_SUPERCRONIC_BIN = "supercronic"
DEFAULT_SHUTDOWN_TIMEOUT_S = 45.0
DEFAULT_ONESHOT_TIMEOUT_S = 300.0
RUN_TIMEOUT_HEADROOM_S = 60.0


def _contains_execute_flag(args: list[str]) -> bool:
    for arg in args:
        cleaned = str(arg).strip()
        if cleaned == "--execute" or cleaned.startswith("--execute="):
            return True
    return False


def check_db_ready(db_path: str | None = None) -> tuple[bool, str]:
    """Verify `luxpower.db` exists and is at `ldb.SCHEMA_VERSION` strictly read-only.

    Never creates or migrates the database file.
    """
    target = ldb.db_path(db_path)
    if os.path.isdir(target):
        return False, f"database path {target} is a directory, not a SQLite file"
    if not os.path.isfile(target):
        return False, f"database missing at {target}; run 'migrate' first"

    uri = f"{pathlib.Path(os.path.abspath(target)).as_uri()}?mode=ro"
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(uri, uri=True, timeout=5.0)
        # Touch sqlite_master so non-SQLite/corrupt files fail immediately.
        con.execute("select 1 from sqlite_master limit 1").fetchone()
        row = con.execute("pragma user_version").fetchone()
        ver = int(row[0]) if row else 0
    except sqlite3.Error as exc:
        return False, f"database unreadable at {target} ({type(exc).__name__}: {exc})"
    finally:
        if con is not None:
            con.close()

    if ver < ldb.SCHEMA_VERSION:
        return (
            False,
            f"database at {target} is schema v{ver}, expected v{ldb.SCHEMA_VERSION}; run 'migrate' first",
        )
    if ver > ldb.SCHEMA_VERSION:
        return (
            False,
            f"database at {target} is newer schema v{ver} than this image expects (v{ldb.SCHEMA_VERSION}); deploy a matching image",
        )
    return True, f"database at {target} ready (schema v{ver})"


def _normalize_child_crash_code(raw_rc: int) -> int:
    """Map an unexpected child exit code to a POSIX non-zero exit code."""
    if raw_rc < 0:
        return 128 + (-raw_rc)
    if raw_rc > 0:
        return raw_rc
    return 1


def oneshot_timeout_s() -> float:
    """Resolve one-shot child timeout (`LUXPOWER_ONESHOT_TIMEOUT_S`, default 300.0s) (#108)."""
    raw = (os.environ.get("LUXPOWER_ONESHOT_TIMEOUT_S") or "").strip()
    if not raw:
        return DEFAULT_ONESHOT_TIMEOUT_S
    try:
        val = float(raw)
    except ValueError as exc:
        raise ValueError(f"LUXPOWER_ONESHOT_TIMEOUT_S must be a positive number: {raw!r}") from exc
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError(f"LUXPOWER_ONESHOT_TIMEOUT_S must be > 0: {raw!r}")
    return val


def _run_child_once(argv: list[str], *, timeout: float | None = None) -> int:
    try:
        effective_timeout = oneshot_timeout_s() if timeout is None else float(timeout)
    except ValueError as exc:
        print(f"entrypoint: invalid configuration — {exc}", file=sys.stderr)
        return 2
    try:
        proc = subprocess.run(argv, cwd=str(REPO_ROOT), check=False, timeout=effective_timeout)
        return int(proc.returncode)
    except subprocess.TimeoutExpired:
        print(
            f"entrypoint: child {argv[0]!r} timed out after {effective_timeout:.1f}s",
            file=sys.stderr,
        )
        lpc.log_event(
            "ERROR",
            "entrypoint_child_timeout",
            argv0=argv[0] if argv else "",
            timeout_s=round(effective_timeout, 2),
        )
        return 124
    except OSError as exc:
        print(f"entrypoint: failed to launch {argv[0]!r}: {exc}", file=sys.stderr)
        return 2


def shutdown_timeout_s() -> float:
    """Resolve graceful shutdown drain budget (`LUXPOWER_SHUTDOWN_TIMEOUT_S`, default 45.0s)."""
    raw = (os.environ.get("LUXPOWER_SHUTDOWN_TIMEOUT_S") or "").strip()
    if not raw:
        return DEFAULT_SHUTDOWN_TIMEOUT_S
    try:
        val = float(raw)
    except ValueError as exc:
        raise ValueError(f"LUXPOWER_SHUTDOWN_TIMEOUT_S must be a positive number: {raw!r}") from exc
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError(f"LUXPOWER_SHUTDOWN_TIMEOUT_S must be > 0: {raw!r}")
    return val


def wait_for_job_locks(
    locks_dir: str | None = None,
    *,
    timeout: float = DEFAULT_SHUTDOWN_TIMEOUT_S,
    poll_interval: float = 0.2,
) -> list[str]:
    """Wait up to `timeout` seconds for active per-job locks under locks_dir to clear."""
    active = _job_runner.active_job_locks(locks_dir)
    if not active:
        return []
    lpc.log_event("INFO", "entrypoint_draining_jobs", jobs=active, timeout_s=round(float(timeout), 2))
    deadline = time.monotonic() + max(0.0, float(timeout))
    step = max(0.02, float(poll_interval))
    while active and time.monotonic() < deadline:
        time.sleep(min(step, max(0.0, deadline - time.monotonic())))
        active = _job_runner.active_job_locks(locks_dir)
    if active:
        print(
            f"entrypoint: shutdown drain budget exhausted with active job lock(s): {', '.join(active)}",
            file=sys.stderr,
        )
        lpc.log_event("WARNING", "entrypoint_drain_timeout", jobs=active)
    return active


def _signal_process_group(proc: subprocess.Popen[Any], sig: int) -> None:
    """Send signal to a child's POSIX process group (falling back to proc.terminate/kill)."""
    if sys.platform != "win32" and hasattr(os, "killpg"):
        try:
            os.killpg(proc.pid, sig)
            return
        except OSError:
            pass
    if sig == getattr(signal, "SIGKILL", 9):
        with contextlib.suppress(OSError):
            proc.kill()
    else:
        with contextlib.suppress(OSError):
            proc.terminate()


def _terminate_children(
    running: list[tuple[str, subprocess.Popen[Any]]],
    *,
    shutdown_timeout: float,
) -> None:
    if not running:
        return
    for _name, proc in running:
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.terminate()

    deadline = time.monotonic() + max(0.1, float(shutdown_timeout))
    while time.monotonic() < deadline:
        if all(proc.poll() is not None for _, proc in running):
            return
        time.sleep(0.05)

    # Budget expired with child(ren) still running (e.g. supercronic waiting on an overrunning job):
    # send SIGTERM to each child's process group first so job_runner.py can record exit 143 + alert,
    # giving a short grace window before final SIGKILL.
    still_alive = [(name, proc) for name, proc in running if proc.poll() is None]
    if still_alive and sys.platform != "win32":
        for name, proc in still_alive:
            print(
                f"entrypoint: drain budget reached; forwarding SIGTERM to process group of {name} (pid={proc.pid})",
                file=sys.stderr,
            )
            _signal_process_group(proc, signal.SIGTERM)
        grace_deadline = time.monotonic() + min(5.0, max(0.5, float(shutdown_timeout) * 0.2))
        while time.monotonic() < grace_deadline:
            if all(proc.poll() is not None for _, proc in still_alive):
                return
            time.sleep(0.05)

    for name, proc in running:
        if proc.poll() is None:
            print(f"entrypoint: escalating SIGKILL for {name} (pid={proc.pid})", file=sys.stderr)
            _signal_process_group(proc, getattr(signal, "SIGKILL", 9))
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=5.0)


def supervise_processes(
    specs: list[tuple[str, list[str]]],
    *,
    poll_interval: float = 0.25,
    shutdown_timeout: float = DEFAULT_SHUTDOWN_TIMEOUT_S,
    locks_dir: str | None = None,
) -> int:
    """Supervise child processes with clean SIGTERM/SIGINT shutdown and fail-fast sibling teardown."""
    if not specs:
        return 0

    stop_requested = False

    def _handle_stop(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    saved_handlers: list[tuple[signal.Signals, Any]] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(ValueError, OSError):
            prev = signal.signal(sig, _handle_stop)
            saved_handlers.append((sig, prev))

    children: list[tuple[str, subprocess.Popen[Any]]] = []
    terminated = False
    crashed = False
    exit_code = 0
    try:
        for name, cmd in specs:
            if stop_requested:
                break
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(REPO_ROOT),
                    start_new_session=(sys.platform != "win32"),
                )
            except OSError as exc:
                print(f"entrypoint: failed to start {name}: {exc}", file=sys.stderr)
                lpc.log_event("ERROR", "entrypoint_spawn_error", child=name, error=str(exc))
                _terminate_children(children, shutdown_timeout=shutdown_timeout)
                terminated = True
                return 2
            children.append((name, proc))

        while not stop_requested:
            exited: tuple[str, int] | None = None
            for name, proc in children:
                rc = proc.poll()
                if rc is not None:
                    exited = (name, int(rc))
                    break
            if exited is not None:
                crashed_name, crashed_rc = exited
                crashed = True
                exit_code = _normalize_child_crash_code(crashed_rc)
                print(
                    f"entrypoint: child {crashed_name!r} exited unexpectedly (code={crashed_rc}); stopping container",
                    file=sys.stderr,
                )
                lpc.log_event(
                    "ERROR",
                    "entrypoint_child_exited",
                    child=crashed_name,
                    exit_code=crashed_rc,
                    normalized_exit_code=exit_code,
                )
                break
            time.sleep(max(0.02, float(poll_interval)))

        drain_deadline = time.monotonic() + max(0.1, float(shutdown_timeout))
        active_before = _job_runner.active_job_locks(locks_dir)
        if active_before:
            print(
                f"entrypoint: draining active job(s) before exit (budget={shutdown_timeout:.0f}s): "
                f"{', '.join(active_before)}",
                file=sys.stderr,
            )
            lpc.log_event(
                "INFO",
                "entrypoint_shutdown_draining",
                jobs=active_before,
                budget_s=round(float(shutdown_timeout), 2),
            )
        _terminate_children(children, shutdown_timeout=shutdown_timeout)
        remaining = max(0.0, drain_deadline - time.monotonic())
        wait_for_job_locks(locks_dir, timeout=remaining)
        terminated = True
        return exit_code if crashed else 0
    finally:
        if not terminated and children:
            _terminate_children(children, shutdown_timeout=shutdown_timeout)
        for sig, prev in saved_handlers:
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig, prev)


def require_alert_delivery() -> bool:
    """Parse ``LUXPOWER_REQUIRE_ALERT_DELIVERY`` (default false; fail loud on invalid values)."""
    raw = (os.environ.get("LUXPOWER_REQUIRE_ALERT_DELIVERY") or "").strip().lower()
    if raw in ("", "0", "false", "no", "off"):
        return False
    if raw in ("1", "true", "yes", "on"):
        return True
    raise ValueError(
        f"LUXPOWER_REQUIRE_ALERT_DELIVERY must be a boolean (0/1/true/false), got {raw!r}"
    )


def _cmd_serve(extra: list[str]) -> int:
    if extra:
        print(f"entrypoint: unexpected arguments for 'serve': {' '.join(extra)}", file=sys.stderr)
        return 2

    try:
        drain_timeout = shutdown_timeout_s()
        require_delivery = require_alert_delivery()
    except ValueError as exc:
        print(f"entrypoint: invalid configuration — {exc}", file=sys.stderr)
        return 2

    ok, msg = check_db_ready()
    if not ok:
        print(f"entrypoint: refusing to start — {msg}", file=sys.stderr)
        lpc.log_event("ERROR", "entrypoint_db_not_ready", detail=msg)
        return 2

    supercronic_bin = (os.environ.get("LUXPOWER_SUPERCRONIC_BIN") or "").strip() or DEFAULT_SUPERCRONIC_BIN
    resolved_supercronic = shutil.which(supercronic_bin) or (
        supercronic_bin if os.path.isfile(supercronic_bin) else None
    )
    if not resolved_supercronic:
        print(f"entrypoint: supercronic binary not found ({supercronic_bin!r})", file=sys.stderr)
        return 2

    crontab_path = (os.environ.get("LUXPOWER_CRONTAB_FILE") or "").strip() or DEFAULT_CRONTAB_FILE
    if not os.path.isfile(crontab_path):
        print(f"entrypoint: crontab file missing at {crontab_path}", file=sys.stderr)
        return 2

    try:
        expected_tz = str(_job_runner.load_schedule()["timezone"]).strip()
    except (OSError, ValueError) as exc:
        print(f"entrypoint: schedule manifest unreadable — {exc}", file=sys.stderr)
        return 2
    actual_tz = (os.environ.get("TZ") or "").strip()
    if actual_tz != expected_tz:
        print(
            f"entrypoint: refusing to start — TZ={actual_tz or '<unset>'!r} does not match "
            f"schedule.json timezone {expected_tz!r}",
            file=sys.stderr,
        )
        lpc.log_event(
            "ERROR",
            "entrypoint_tz_mismatch",
            actual_tz=actual_tz or None,
            expected_tz=expected_tz,
        )
        return 2

    delivery = _alerts.configured_delivery_channels()
    invalid_channels = delivery.get("invalid_channels") or []
    if invalid_channels:
        print(
            "entrypoint: WARNING — invalid alert delivery configuration for channel(s): "
            f"{', '.join(invalid_channels)} (check LUXPOWER_HA_NOTIFY_SERVICE / LUXPOWER_ALERT_WEBHOOK_URL)",
            file=sys.stderr,
        )
        lpc.log_event(
            "WARNING",
            "alert_delivery_invalid",
            invalid_channels=invalid_channels,
        )
    if not delivery["configured"]:
        if require_delivery:
            print(
                "entrypoint: refusing to start — LUXPOWER_REQUIRE_ALERT_DELIVERY is enabled "
                "but neither LUXPOWER_HA_NOTIFY_SERVICE nor LUXPOWER_ALERT_WEBHOOK_URL is validly configured",
                file=sys.stderr,
            )
            lpc.log_event(
                "ERROR",
                "entrypoint_alert_delivery_required",
                invalid_channels=invalid_channels,
            )
            return 2
        print(
            "entrypoint: WARNING — no external alert push delivery configured "
            "(set LUXPOWER_HA_NOTIFY_SERVICE and/or LUXPOWER_ALERT_WEBHOOK_URL; "
            "alerts will be written to alerts.jsonl only)",
            file=sys.stderr,
        )
        lpc.log_event(
            "WARNING",
            "alert_delivery_unconfigured",
            invalid_channels=invalid_channels,
        )

    lpc.log_event(
        "INFO",
        "entrypoint_serve_start",
        detail=msg,
        code_version=lpc.code_version(),
        shutdown_timeout_s=drain_timeout,
        alert_delivery_channels=delivery["channels"],
    )
    return supervise_processes(
        [
            ("supercronic", [resolved_supercronic, crontab_path]),
            ("status_server", [sys.executable, str(BIN_DIR / "status_server.py")]),
        ],
        shutdown_timeout=drain_timeout,
    )


def _cmd_run(extra: list[str]) -> int:
    if extra and extra[0] in ("-h", "--help"):
        print("usage: entrypoint.py run [--prune] <job_id>")
        return 0
    if not extra:
        print("entrypoint: usage: run [--prune] <job_id>", file=sys.stderr)
        return 2
    prune = False
    remaining: list[str] = []
    for arg in extra:
        if arg == "--prune":
            prune = True
        elif arg.startswith("-"):
            print(f"entrypoint: unsupported flag for 'run': {arg!r}", file=sys.stderr)
            return 2
        else:
            remaining.append(arg)
    if len(remaining) != 1:
        print("entrypoint: usage: run [--prune] <job_id>", file=sys.stderr)
        return 2
    cmd = [sys.executable, str(BIN_DIR / "job_runner.py")]
    if prune:
        cmd.append("--prune")
    job_id = remaining[0]
    cmd.append(job_id)
    run_timeout: float | None = None
    with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
        manifest = _job_runner.load_schedule()
        for job in manifest.get("jobs", ()):
            if job.get("id") == job_id:
                run_timeout = float(job["timeout_s"]) + RUN_TIMEOUT_HEADROOM_S
                break
    return _run_child_once(cmd, timeout=run_timeout)


def _cmd_backup(extra: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="entrypoint.py backup",
        description="Take an atomic, verified online SQLite backup of luxpower.db.",
    )
    target_group = parser.add_mutually_exclusive_group()
    target_group.add_argument("--label", default=None, help="optional suffix tag (e.g. pre-v6)")
    target_group.add_argument("--output", default=None, help="explicit destination file path (mutually exclusive with --label)")
    parser.add_argument("--db", default=None, help="source SQLite DB path (default: LUXPOWER_DB)")
    try:
        args = parser.parse_args(extra)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        info = ldb.backup_db(args.db, output_path=args.output, label=args.label)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"entrypoint: backup failed — {exc}", file=sys.stderr)
        lpc.log_event("ERROR", "entrypoint_db_backup_failed", error=str(exc))
        return 2

    lpc.log_event(
        "INFO",
        "entrypoint_db_backup",
        path=info["path"],
        bytes=info["bytes"],
        user_version=info["user_version"],
    )
    print(f"backup: {info['path']} ({info['bytes']} bytes, schema v{info['user_version']})")
    return 0


def _usage() -> str:
    return (
        "usage: entrypoint.py [serve | backup [--label SLUG] [--output PATH] [--db PATH] | "
        "migrate [--create] [--db PATH] | preflight [ARGS...] | catchup [ARGS...] | run [--prune] <job_id>]"
    )


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if _contains_execute_flag(raw):
        print("entrypoint: --execute is forbidden in standalone read-only container mode", file=sys.stderr)
        return 2

    if not raw:
        return _cmd_serve([])

    cmd, extra = raw[0], raw[1:]
    if cmd in ("-h", "--help", "help"):
        print(_usage())
        return 0
    if cmd == "serve":
        return _cmd_serve(extra)
    if cmd == "backup":
        return _cmd_backup(extra)
    if cmd == "migrate":
        return _run_child_once([sys.executable, "-m", "luxpower.db", "migrate", *extra])
    if cmd == "preflight":
        return _run_child_once([sys.executable, str(BIN_DIR / "trial_preflight.py"), *extra])
    if cmd == "catchup":
        return _run_child_once([sys.executable, str(BIN_DIR / "verify_daily_catchup.py"), *extra])
    if cmd == "run":
        return _cmd_run(extra)

    print(f"entrypoint: unknown command {cmd!r}\n{_usage()}", file=sys.stderr)
    return 2
