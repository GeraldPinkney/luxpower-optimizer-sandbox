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
import os
import pathlib
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from typing import Any

from luxpower import common as lpc
from luxpower import config as _cfg
from luxpower import db as ldb

REPO_ROOT = pathlib.Path(_cfg.REPO_ROOT)
BIN_DIR = REPO_ROOT / "bin"
DEFAULT_CRONTAB_FILE = str(REPO_ROOT / "config" / "crontab")
DEFAULT_SUPERCRONIC_BIN = "supercronic"
DEFAULT_SHUTDOWN_TIMEOUT_S = 10.0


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


def _run_child_once(argv: list[str]) -> int:
    try:
        proc = subprocess.run(argv, cwd=str(REPO_ROOT), check=False)
        return int(proc.returncode)
    except OSError as exc:
        print(f"entrypoint: failed to launch {argv[0]!r}: {exc}", file=sys.stderr)
        return 2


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

    for name, proc in running:
        if proc.poll() is None:
            print(f"entrypoint: escalating SIGKILL for {name} (pid={proc.pid})", file=sys.stderr)
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=5.0)


def supervise_processes(
    specs: list[tuple[str, list[str]]],
    *,
    poll_interval: float = 0.25,
    shutdown_timeout: float = DEFAULT_SHUTDOWN_TIMEOUT_S,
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
                proc = subprocess.Popen(cmd, cwd=str(REPO_ROOT))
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

        _terminate_children(children, shutdown_timeout=shutdown_timeout)
        terminated = True
        return exit_code if crashed else 0
    finally:
        if not terminated and children:
            _terminate_children(children, shutdown_timeout=shutdown_timeout)
        for sig, prev in saved_handlers:
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig, prev)


def _cmd_serve(extra: list[str]) -> int:
    if extra:
        print(f"entrypoint: unexpected arguments for 'serve': {' '.join(extra)}", file=sys.stderr)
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

    lpc.log_event(
        "INFO",
        "entrypoint_serve_start",
        detail=msg,
        code_version=lpc.code_version(),
    )
    return supervise_processes(
        [
            ("supercronic", [resolved_supercronic, crontab_path]),
            ("status_server", [sys.executable, str(BIN_DIR / "status_server.py")]),
        ]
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
    cmd.append(remaining[0])
    return _run_child_once(cmd)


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
