#!/usr/bin/env python3
"""Strictly read-only internal HTTP monitoring API for `luxpower-optimizer` (#7).

Intended for binding on the internal `luxpower-monitor` Docker network so Hermes
can inspect optimizer health, runs, preflight, trial progress, alerts, and logs
without `/var/run/docker.sock` or opening a live WAL SQLite DB over `:ro` bind.

Invariants:
  * Stdlib-only (`http.server.ThreadingHTTPServer`), zero new runtime deps.
  * Accepts `GET` and `HEAD` only; rejects every other HTTP verb with `405` +
    `Allow: GET, HEAD`.
  * Opens `luxpower.db` strictly with `?mode=ro` (never creates or mutates DB).
  * Never exposes secrets, `.env` values, raw headers, or stack traces.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import signal
import sqlite3
import threading
import urllib.parse
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from luxpower import alerts as _alerts
from luxpower import common as lpc
from luxpower import config as _cfg
from luxpower import db as ldb
from luxpower import preflight as _pf
from luxpower.trial_log import GATE_DAYS, stage1_gate

MAX_ALERTS_LIMIT = 500
MAX_LOGS_TAIL = 1000
MAX_TRIAL_LIMIT = 365
DEFAULT_MAX_CONCURRENT_REQUESTS = 16
SYNC_STALE_MIN = _pf.SYNC_STALE_MIN
SYNC_FUTURE_TOLERANCE_MIN = _pf.SYNC_FUTURE_TOLERANCE_MIN


def _utc_now(clock: Callable[[], dt.datetime] | None = None) -> dt.datetime:
    now = clock() if clock is not None else dt.datetime.now(dt.UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=dt.UTC)
    return now.astimezone(dt.UTC)


def _open_ro(path: str) -> sqlite3.Connection:
    return ldb.connect_readonly(path, timeout=5.0)


def health_payload(
    *,
    db_path: str | None = None,
    now: dt.datetime | None = None,
) -> tuple[int, dict[str, Any]]:
    """Evaluate `/health`: 200 if DB schema == SCHEMA_VERSION and ha_sync <= 45m, else 503."""
    now_utc = _utc_now(lambda: now) if now is not None else _utc_now()
    resolved_db = ldb.db_path(db_path)
    reasons: list[str] = []
    schema_ver = 0
    sync_age_min: float | None = None
    last_good_at: str | None = None

    if not os.path.isfile(resolved_db):
        reasons.append("database missing")
    else:
        con: sqlite3.Connection | None = None
        try:
            con = _open_ro(resolved_db)
            row = con.execute("pragma user_version").fetchone()
            schema_ver = int(row[0]) if row else 0
            if schema_ver != ldb.SCHEMA_VERSION:
                reasons.append(f"schema version v{schema_ver} != expected v{ldb.SCHEMA_VERSION}")
            try:
                sync_row = con.execute(
                    "select last_good_at from sync_state order by updated_at desc limit 1"
                ).fetchone()
            except sqlite3.Error:
                sync_row = None
            raw_ts = sync_row["last_good_at"] if sync_row else None
            last_good_at = str(raw_ts) if raw_ts else None
            stamp = ldb.parse_ts(raw_ts)
            if stamp is None:
                reasons.append("ha_sync stale: no last_good_at timestamp")
            else:
                sync_age_min = round((now_utc - stamp.astimezone(dt.UTC)).total_seconds() / 60.0, 2)
                if sync_age_min < -SYNC_FUTURE_TOLERANCE_MIN:
                    reasons.append(
                        f"ha_sync invalid: last_good_at is in the future ({abs(sync_age_min):.1f}m ahead)"
                    )
                elif sync_age_min > SYNC_STALE_MIN:
                    reasons.append(
                        f"ha_sync stale: last_good_at {sync_age_min:.1f}m ago (> {SYNC_STALE_MIN}m)"
                    )
        except sqlite3.Error as exc:
            reasons.append(f"database unreadable ({type(exc).__name__})")
        finally:
            if con is not None:
                con.close()

    ok = not reasons
    status_code = HTTPStatus.OK if ok else HTTPStatus.SERVICE_UNAVAILABLE
    return int(status_code), {
        "ok": ok,
        "checked_at": now_utc.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "schema_version": schema_ver,
        "expected_schema_version": ldb.SCHEMA_VERSION,
        "ha_sync_last_good_at": last_good_at,
        "ha_sync_age_min": sync_age_min,
        "reasons": reasons,
    }


def status_payload(
    *,
    db_path: str | None = None,
    schedule_path: str | None = None,
    override_path: str | None = None,
    alerts_file: str | None = None,
    now: dt.datetime | None = None,
) -> tuple[int, dict[str, Any]]:
    snap = _alerts.build_status_snapshot(
        db_path=db_path,
        schedule_path=schedule_path,
        override_path=override_path,
        alerts_file=alerts_file,
        now=now,
    )
    return int(HTTPStatus.OK), snap


def _parse_int_param(
    query: dict[str, list[str]], name: str, *, default: int, minimum: int, maximum: int
) -> int:
    raw_list = query.get(name)
    if not raw_list:
        return default
    raw = raw_list[0].strip()
    try:
        val = int(raw)
    except ValueError as exc:
        raise ValueError(f"parameter {name!r} must be an integer") from exc
    if val < minimum or val > maximum:
        raise ValueError(f"parameter {name!r} must be between {minimum} and {maximum}")
    return val


def alerts_payload(
    *,
    alerts_file: str | None = None,
    query: dict[str, list[str]] | None = None,
) -> tuple[int, dict[str, Any]]:
    q = query or {}
    try:
        limit = _parse_int_param(q, "limit", default=50, minimum=1, maximum=MAX_ALERTS_LIMIT)
        since_raw = q.get("since", [None])[0]
        if since_raw is not None:
            since_raw = since_raw.strip() or None
        rows = _alerts.read_alerts(path=alerts_file, limit=limit, since=since_raw)
    except ValueError as exc:
        return int(HTTPStatus.BAD_REQUEST), {"error": str(exc)}
    return int(HTTPStatus.OK), {"count": len(rows), "alerts": rows}


def preflight_payload(
    *,
    db_path: str | None = None,
    log_path: str | None = None,
    schedule_path: str | None = None,
    override_path: str | None = None,
    now: dt.datetime | None = None,
) -> tuple[int, dict[str, Any]]:
    now_utc = _utc_now(lambda: now) if now is not None else _utc_now()
    state = _pf.collect(
        db_path=ldb.db_path(db_path),
        log_path=_cfg.log_path(log_path),
        cron_path=schedule_path,
        override_path=override_path,
    )
    report = _pf.evaluate(state, now_utc)
    return int(HTTPStatus.OK), report.as_dict()


def trial_payload(
    *,
    db_path: str | None = None,
    query: dict[str, list[str]] | None = None,
) -> tuple[int, dict[str, Any]]:
    q = query or {}
    try:
        limit = _parse_int_param(q, "limit", default=30, minimum=1, maximum=MAX_TRIAL_LIMIT)
    except ValueError as exc:
        return int(HTTPStatus.BAD_REQUEST), {"error": str(exc)}

    resolved_db = ldb.db_path(db_path)
    all_rows: list[dict[str, Any]] = []
    if os.path.isfile(resolved_db):
        con: sqlite3.Connection | None = None
        try:
            con = _open_ro(resolved_db)
            all_rows = [
                dict(r)
                for r in con.execute("select * from trial_log order by operating_day asc").fetchall()
            ]
        except sqlite3.Error:
            return int(HTTPStatus.SERVICE_UNAVAILABLE), {"error": "unable to read trial store"}
        finally:
            if con is not None:
                con.close()

    ok_count, considered, detail = stage1_gate(rows=all_rows)
    latest_rows = list(reversed(all_rows[-limit:]))
    return int(HTTPStatus.OK), {
        "stage1_gate": {
            "ok": ok_count,
            "considered": considered,
            "required": GATE_DAYS,
            "passed": ok_count >= GATE_DAYS and considered >= GATE_DAYS,
            "detail": detail,
        },
        "count": len(latest_rows),
        "rows": latest_rows,
    }


def logs_payload(
    *,
    log_path: str | None = None,
    query: dict[str, list[str]] | None = None,
) -> tuple[int, dict[str, Any]]:
    q = query or {}
    try:
        tail = _parse_int_param(q, "tail", default=100, minimum=1, maximum=MAX_LOGS_TAIL)
    except ValueError as exc:
        return int(HTTPStatus.BAD_REQUEST), {"error": str(exc)}

    min_level_idx = 0
    level_raw = q.get("level", [None])[0]
    if level_raw is not None and level_raw.strip():
        lvl = level_raw.strip().upper()
        if lvl not in lpc.LEVELS:
            return int(HTTPStatus.BAD_REQUEST), {
                "error": f"invalid level {lvl!r}; expected one of {', '.join(lpc.LEVELS)}"
            }
        min_level_idx = lpc.LEVELS.index(lvl)

    resolved_log = _cfg.log_path(log_path)
    collected: list[dict[str, Any]] = []
    if os.path.isfile(resolved_log):
        try:
            for line in _alerts.iter_lines_reverse(resolved_log):
                text = line.strip()
                if not text:
                    continue
                try:
                    rec = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                rec_lvl = str(rec.get("level") or "INFO").strip().upper()
                rec_idx = lpc.LEVELS.index(rec_lvl) if rec_lvl in lpc.LEVELS else 1
                if rec_idx < min_level_idx:
                    continue
                collected.append(rec)
                if len(collected) >= tail:
                    break
        except OSError:
            return int(HTTPStatus.SERVICE_UNAVAILABLE), {"error": "unable to read run log"}
    sliced = list(reversed(collected))
    return int(HTTPStatus.OK), {"count": len(sliced), "entries": sliced}


class ReadOnlyStatusServer(ThreadingHTTPServer):
    """Threaded stdlib HTTP server holding read-only configuration context."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        db_path: str | None = None,
        log_path: str | None = None,
        alerts_file: str | None = None,
        schedule_path: str | None = None,
        override_path: str | None = None,
        clock: Callable[[], dt.datetime] | None = None,
        verbose: bool = False,
        max_concurrent_requests: int = DEFAULT_MAX_CONCURRENT_REQUESTS,
    ) -> None:
        self.db_path = db_path
        self.log_path = log_path
        self.alerts_file = alerts_file
        self.schedule_path = schedule_path
        self.override_path = override_path
        self.clock = clock
        self.verbose = verbose
        self._request_slots = threading.BoundedSemaphore(max(1, int(max_concurrent_requests)))
        super().__init__(server_address, _ReadOnlyHandler)


class _ReadOnlyHandler(BaseHTTPRequestHandler):
    """Handles GET/HEAD across the 6 monitoring routes; rejects all other verbs with 405."""

    server: ReadOnlyStatusServer  # type: ignore[assignment]
    timeout = 15

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        if self.server.verbose:
            super().log_message(format, *args)

    def _send_json(
        self,
        status_code: int,
        payload: dict[str, Any],
        *,
        head_only: bool = False,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = (json.dumps(payload, default=str, ensure_ascii=False) + "\n").encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _reject_method(self) -> None:
        self._send_json(
            int(HTTPStatus.METHOD_NOT_ALLOWED),
            {"error": "method not allowed", "allowed": ["GET", "HEAD"]},
            extra_headers={"Allow": "GET, HEAD"},
        )

    def _dispatch_read(self, *, head_only: bool) -> None:
        if not self.server._request_slots.acquire(blocking=False):
            self._send_json(
                int(HTTPStatus.SERVICE_UNAVAILABLE),
                {"error": "server busy"},
                head_only=head_only,
                extra_headers={"Retry-After": "1"},
            )
            return
        try:
            parsed = urllib.parse.urlsplit(self.path)
            route = parsed.path.rstrip("/") or "/"
            query = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
            now_utc = _utc_now(self.server.clock)

            try:
                if route == "/health":
                    code, payload = health_payload(db_path=self.server.db_path, now=now_utc)
                elif route == "/status":
                    code, payload = status_payload(
                        db_path=self.server.db_path,
                        schedule_path=self.server.schedule_path,
                        override_path=self.server.override_path,
                        alerts_file=self.server.alerts_file,
                        now=now_utc,
                    )
                elif route == "/alerts":
                    code, payload = alerts_payload(alerts_file=self.server.alerts_file, query=query)
                elif route == "/preflight":
                    code, payload = preflight_payload(
                        db_path=self.server.db_path,
                        log_path=self.server.log_path,
                        schedule_path=self.server.schedule_path,
                        override_path=self.server.override_path,
                        now=now_utc,
                    )
                elif route == "/trial":
                    code, payload = trial_payload(db_path=self.server.db_path, query=query)
                elif route == "/logs":
                    code, payload = logs_payload(log_path=self.server.log_path, query=query)
                else:
                    code, payload = int(HTTPStatus.NOT_FOUND), {"error": "not found", "path": route}
            except Exception as exc:  # noqa: BLE001 - never leak stack traces or secrets
                lpc.log_event("ERROR", "status_server_error", route=route, error_type=type(exc).__name__)
                code, payload = int(HTTPStatus.INTERNAL_SERVER_ERROR), {"error": "internal server error"}

            self._send_json(code, payload, head_only=head_only)
        finally:
            self.server._request_slots.release()

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler dispatch name
        self._dispatch_read(head_only=False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch_read(head_only=True)

    def do_POST(self) -> None:  # noqa: N802
        self._reject_method()

    def do_PUT(self) -> None:  # noqa: N802
        self._reject_method()

    def do_PATCH(self) -> None:  # noqa: N802
        self._reject_method()

    def do_DELETE(self) -> None:  # noqa: N802
        self._reject_method()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._reject_method()

    def do_TRACE(self) -> None:  # noqa: N802
        self._reject_method()

    def __getattr__(self, name: str) -> Any:
        # Reject any other HTTP method (CONNECT, PROPFIND, MKCOL, etc.) with 405, never 501.
        if name.startswith("do_"):
            return self._reject_method
        raise AttributeError(name)


def create_server(
    host: str | None = None,
    port: int | None = None,
    *,
    db_path: str | None = None,
    log_path: str | None = None,
    alerts_file: str | None = None,
    schedule_path: str | None = None,
    override_path: str | None = None,
    clock: Callable[[], dt.datetime] | None = None,
    verbose: bool = False,
    max_concurrent_requests: int = DEFAULT_MAX_CONCURRENT_REQUESTS,
) -> ReadOnlyStatusServer:
    bind_host = host if host is not None else _cfg.status_host()
    bind_port = port if port is not None else _cfg.status_port()
    return ReadOnlyStatusServer(
        (bind_host, bind_port),
        db_path=db_path,
        log_path=log_path,
        alerts_file=alerts_file,
        schedule_path=schedule_path,
        override_path=override_path,
        clock=clock,
        verbose=verbose,
        max_concurrent_requests=max_concurrent_requests,
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Strictly read-only LuxPower HTTP status server")
    ap.add_argument("--host", default=None, help="Bind host (default LUXPOWER_STATUS_HOST or 127.0.0.1)")
    ap.add_argument("--port", type=int, default=None, help="Bind port (default LUXPOWER_STATUS_PORT or 8080)")
    ap.add_argument("--db", default=None, help="Override path to luxpower.db")
    ap.add_argument("--log", default=None, help="Override path to luxpower.log")
    ap.add_argument("--alerts", default=None, help="Override path to alerts.jsonl")
    ap.add_argument("--schedule", default=None, help="Override path to schedule.json")
    ap.add_argument("--override", default=None, help="Override path to jobs_override.json")
    ap.add_argument("--verbose", action="store_true", help="Enable stderr HTTP access logging")
    args = ap.parse_args(argv)
    if args.port is not None and not (0 <= args.port <= 65535):
        ap.error(f"--port must be between 0 and 65535, got {args.port}")

    server = create_server(
        host=args.host,
        port=args.port,
        db_path=args.db,
        log_path=args.log,
        alerts_file=args.alerts,
        schedule_path=args.schedule,
        override_path=args.override,
        verbose=args.verbose,
    )

    def _stop(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    prev_sigterm: Any = None
    sigterm_installed = False
    with contextlib.suppress(ValueError, OSError):
        prev_sigterm = signal.signal(signal.SIGTERM, _stop)
        sigterm_installed = True

    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        if sigterm_installed:
            with contextlib.suppress(ValueError, OSError):
                signal.signal(signal.SIGTERM, prev_sigterm)
        server.server_close()
    return 0
