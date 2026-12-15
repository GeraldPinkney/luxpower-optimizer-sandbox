"""Structured JSONL run log with cross-process locking and size rotation (TASK-32).

Cron scripts are silent on success, so a healthy run leaves no local evidence:
the only trace is the scheduler's own execution row, and a warning survives only
if that run happened to deliver a message. This is the durable side-channel: one
JSON object per line, append-only, rotated by size.

Deliberately NOT logging.handlers.RotatingFileHandler: the sync runs every two
minutes as its own process, and RotatingFileHandler's rename-on-rollover can drop
a line from a concurrent writer. Writes here take an exclusive file lock on a
sidecar lock file and rotate inside it, so concurrent processes cannot interleave
or lose a record.

The log is a mirror, never a substitute: a diagnostic that prints to stderr still
prints, so alert bodies are unchanged, and nothing that is silent on success
starts printing.
"""

from __future__ import annotations

import contextlib
import datetime
import errno
import json
import os
import sys
import time
from collections.abc import Iterator
from typing import Any

from luxpower import config as _cfg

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

LOG_CANONICAL_DIR = _cfg.DEFAULT_DATA_DIR
LOG_FILENAME = _cfg.DEFAULT_LOG_FILENAME
LOG_FILE_ENV = "LUXPOWER_LOG"           # explicit file (tests, probes)
LOG_LEVEL_ENV = "LUXPOWER_LOG_LEVEL"    # DEBUG/INFO/WARNING/ERROR, default INFO
LOG_MAX_BYTES = 5 * 1024 * 1024         # roll at 5 MB, keep three generations
LOG_BACKUPS = 3
LEVELS: tuple[str, ...] = ("DEBUG", "INFO", "WARNING", "ERROR")


def log_path() -> str:
    """The log file, resolved per call so LUXPOWER_DATA_DIR/LUXPOWER_LOG win."""
    return _cfg.log_path()


def log_level() -> str:
    """The minimum level written; an unknown value falls back to INFO."""
    value = (os.environ.get(LOG_LEVEL_ENV) or "INFO").strip().upper()
    return value if value in LEVELS else "INFO"


def _log_source() -> str:
    """The script this process is running, for the `script` field."""
    main = sys.modules.get("__main__")
    path = getattr(main, "__file__", None) or (sys.argv[0] if sys.argv else "")
    name = os.path.basename(path or "")
    return os.path.splitext(name)[0] or "luxpower"


def _rotate_log(path: str, keep: int) -> None:
    """Generation-shift under the writer's lock: log->.1, .1->.2, oldest dropped."""
    for index in range(keep, 0, -1):
        older = path if index == 1 else f"{path}.{index - 1}"
        if os.path.exists(older):
            os.replace(older, f"{path}.{index}")


@contextlib.contextmanager
def _file_lock(lock_path: str, timeout: float = 10.0) -> Iterator[None]:
    """Exclusive cross-process file lock: POSIX fcntl.flock, Windows msvcrt fallback."""
    if fcntl is not None:
        with open(lock_path, "a", encoding="utf-8") as lock:
            deadline = time.monotonic() + max(0.0, float(timeout))
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"timed out waiting for lock {lock_path}") from exc
                    time.sleep(0.005)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(lock, fcntl.LOCK_UN)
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
            deadline = time.monotonic() + timeout
            while True:
                lock.seek(0)
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EDEADLK) or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.005)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        return
    yield


def log_event(level: str | None, event: str, **detail: Any) -> bool:
    """Append one JSON line: ts (UTC, Z), level, script, event, then `detail`.

    Silent about its own failures: a diagnostic that cannot be written must not
    take down the job it is describing. Returns True when the record was written.
    """
    norm_level = (level or "INFO").strip().upper()
    if norm_level not in LEVELS or LEVELS.index(norm_level) < LEVELS.index(log_level()):
        return False
    record: dict[str, Any] = {
        "ts": datetime.datetime.now(datetime.UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
        "level": norm_level,
        "script": _log_source(),
        "event": event,
    }
    record.update({k: v for k, v in detail.items() if v is not None})
    try:
        data = (json.dumps(record, default=str, ensure_ascii=False) + "\n").encode("utf-8")
    except (TypeError, ValueError):
        return False
    path = log_path()
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with _file_lock(path + ".lock"):
            size = os.path.getsize(path) if os.path.exists(path) else 0
            if size and size + len(data) > LOG_MAX_BYTES:
                _rotate_log(path, LOG_BACKUPS)
            with open(path, "ab") as stream:
                stream.write(data)
        return True
    except OSError:
        return False
