"""SQLite connection setup, path resolution, read-only helper, and online backup."""

from __future__ import annotations

import contextlib
import datetime as dt
import os
import re
import sqlite3
import sys
import uuid
from pathlib import Path
from typing import Any

from luxpower import config as _cfg
from luxpower import logging as _lplog

DEFAULT_DB = _cfg.DEFAULT_DB_FILE
DAY_GLOB = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]"

_warned: set[str] = set()

_BACKUP_LABEL_RE = re.compile(r"\A[A-Za-z0-9._-]+\Z")
_BACKUP_IGNORED_SUFFIXES = ("-shm", "-wal", "-journal", ".tmp")


def db_path(path: str | None = None, *, module_value: str | None = None) -> str:
    """Resolve the SQLite store path (`path` > `LUXPOWER_DB` > `LUXPOWER_DATA_DIR/luxpower.db` > default)."""
    return _cfg.db_path(path, module_value=DEFAULT_DB if module_value is None else module_value)


def warn_once(message: str, *, warned: set[str] | None = None) -> None:
    """Emit each distinct store warning once per process and mirror it to luxpower.logging."""
    seen = _warned if warned is None else warned
    if message not in seen:
        seen.add(message)
        print(f"WARNING: {message}", file=sys.stderr)
        with contextlib.suppress(Exception):
            _lplog.log_event("WARNING", "store_warning", message=message)


def connect(path: str | None = None, *, timeout: float = 10.0) -> sqlite3.Connection:
    """Open a read-write SQLite connection with per-connection pragmas.

    A file that is not a database raises on the first pragma; the handle is closed
    before re-raising so a caller seeing the error is not also left holding a
    connection (TASK-56 counts the leak).
    """
    con = sqlite3.connect(db_path(path), timeout=timeout)
    try:
        con.execute(f"pragma busy_timeout = {max(0, int(timeout * 1000))}")
        con.execute("pragma foreign_keys = ON")
        con.execute("pragma synchronous = NORMAL")
    except sqlite3.Error:
        con.close()
        raise
    return con


def connect_readonly(
    path: str | None = None,
    *,
    timeout: float = 5.0,
    row_factory: Any = sqlite3.Row,
) -> sqlite3.Connection:
    """Open an existing SQLite database strictly read-only via an RFC 8089 URI (`?mode=ro`).

    Never auto-creates or mutates the target database file.
    """
    target = os.path.abspath(db_path(path))
    uri = f"{Path(target).as_uri()}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=timeout)
    try:
        con.execute(f"pragma busy_timeout = {max(0, int(timeout * 1000))}")
        if row_factory is not None:
            con.row_factory = row_factory
    except BaseException:
        con.close()
        raise
    return con


def _rows(con: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    cur = con.execute(sql, params)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row, strict=True)) for row in cur]


rows = _rows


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

    src_con = connect_readonly(src, timeout=30.0, row_factory=None)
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
