"""TDD suite for Issue #7: strictly read-only HTTP monitoring API (status_server.py)."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import pathlib
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

from luxpower import db as ldb


@contextlib.contextmanager
def _running_server(**kwargs):
    from luxpower import status_server as ss

    server = ss.create_server(host="127.0.0.1", port=0, **kwargs)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _request(url: str, method: str = "GET") -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, headers, resp.read()
    except urllib.error.HTTPError as exc:
        try:
            headers = {k.lower(): v for k, v in exc.headers.items()}
            return exc.code, headers, exc.read()
        finally:
            exc.close()


def _seed_store(tmp_path, now_utc: dt.datetime, *, sync_age_min: int = 2) -> str:
    db_file = str(tmp_path / "luxpower.db")
    con = ldb.connect(db_file)
    try:
        ldb.ensure_schema(con)
        con.execute("INSERT OR IGNORE INTO bank_epoch(epoch, starts_on) VALUES ('e2', '2026-11-28')")
        sync_ts = (now_utc - dt.timedelta(minutes=sync_age_min)).isoformat()
        con.execute(
            "INSERT INTO sync_state (source, updated_at, last_good_at, last_good_soc, consecutive_rejections)"
            " VALUES ('luxpower_portal', ?, ?, 62.5, 0)",
            (sync_ts, sync_ts),
        )
        ldb.insert_job_run(
            con,
            job_id="ha_sync",
            started_at=sync_ts,
            finished_at=sync_ts,
            duration_ms=250,
            status="ok",
            exit_code=0,
            stdout_tail="",
            stderr_tail="",
            code_version="abc1234",
        )
        from luxpower import common as lpc

        con.execute(
            "INSERT INTO trial_log (operating_day, bank_epoch, data_quality, forecast_parser_version,"
            " grading_version, soc_err_pts, expected_export_kwh, expected_export_effective_kwh,"
            " export_err_effective_pct)"
            " VALUES ('2026-11-28', 'e2', 'MEASURED', '3', ?, 1.2, 3.1, 2.8, 4.0)",
            (lpc.GRADING_VERSION,),
        )
        con.commit()
    finally:
        con.close()
    return db_file


def _table_counts(db_file: str) -> dict[str, int]:
    con = ldb.connect(db_file)
    try:
        tables = [
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        return {t: int(con.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]) for t in tables}
    finally:
        con.close()


def test_all_six_endpoints_get_and_head_and_readonly_proof(tmp_path, monkeypatch):
    from luxpower import alerts

    now_utc = dt.datetime(2026, 11, 29, 9, 0, tzinfo=dt.UTC)
    db_file = _seed_store(tmp_path, now_utc, sync_age_min=2)
    log_file = tmp_path / "luxpower.log"
    log_file.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "ts": "2026-11-29T08:50:00Z",
                        "level": "INFO",
                        "script": "ha_sync",
                        "event": "sync_run",
                        "soc": 62.0,
                    }
                ),
                "{corrupt log line",
                json.dumps({"ts": "2026-11-29T08:55:00Z", "level": "WARNING", "script": "watch", "event": "warn_test"}),
                json.dumps({"ts": "2026-11-29T08:58:00Z", "level": "ERROR", "script": "charts", "event": "err_test"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    alerts_file = tmp_path / "alerts.jsonl"
    alerts.append_alert(
        alerts.build_alert_record(job_id="watch", severity="WARNING", message="active event", now=now_utc),
        path=str(alerts_file),
    )
    override_file = tmp_path / "jobs_override.json"
    override_file.write_text(
        json.dumps({"disabled": ["luxpower_sim_pass1"], "reason": "W000"}),
        encoding="utf-8",
    )

    monkeypatch.setenv("LUXPOWER_GIT_SHA", "cafebabe")
    monkeypatch.setenv("LUXPOWER_BANK_EPOCH", "e2")
    monkeypatch.setenv("HA_TOKEN", "DO_NOT_LEAK_TOKEN")
    monkeypatch.setenv("LUXPOWER_ALERT_WEBHOOK_URL", "https://hooks.invalid/secret?key=DO_NOT_LEAK_HOOK")

    before_counts = _table_counts(db_file)

    with _running_server(
        db_path=db_file,
        log_path=str(log_file),
        alerts_file=str(alerts_file),
        override_path=str(override_file),
        clock=lambda: now_utc,
    ) as base:
        # 1. /health (200 healthy) + HEAD returns empty body
        code, headers, body = _request(f"{base}/health")
        assert code == 200
        health = json.loads(body.decode("utf-8"))
        assert health["ok"] is True
        assert health["schema_version"] == ldb.SCHEMA_VERSION
        h_code, h_headers, h_body = _request(f"{base}/health", method="HEAD")
        assert h_code == 200 and h_body == b"" and int(h_headers["content-length"]) == len(body)

        # 2. /status
        code, _, body = _request(f"{base}/status")
        assert code == 200
        status = json.loads(body.decode("utf-8"))
        assert status["git_sha"] == "cafebabe"
        assert status["bank_epoch"] == "e2"
        assert "luxpower_sim_pass1" in status["paused_jobs"]
        assert status["jobs"]["ha_sync"]["status"] == "ok"
        assert status["alert_delivery"] == {"configured": True, "channels": ["webhook"]}

        # 3. /alerts
        code, _, body = _request(f"{base}/alerts?limit=5")
        assert code == 200
        al_data = json.loads(body.decode("utf-8"))
        assert al_data["count"] == 1
        assert al_data["alerts"][0]["job_id"] == "watch"

        # 4. /preflight
        code, _, body = _request(f"{base}/preflight")
        assert code == 200
        pf_data = json.loads(body.decode("utf-8"))
        assert "checks" in pf_data and len(pf_data["checks"]) == 9

        # 5. /trial
        code, _, body = _request(f"{base}/trial")
        assert code == 200
        tr_data = json.loads(body.decode("utf-8"))
        assert tr_data["stage1_gate"]["ok"] == 1
        assert tr_data["stage1_gate"]["considered"] == 1
        assert len(tr_data["rows"]) == 1

        # 6. /logs with level filter (also skips corrupt lines cleanly)
        code, _, body = _request(f"{base}/logs?tail=10&level=WARNING")
        assert code == 200
        lg_data = json.loads(body.decode("utf-8"))
        assert [r["level"] for r in lg_data["entries"]] == ["WARNING", "ERROR"]

        # Ensure secrets never appear in ANY endpoint response
        for ep in ("/health", "/status", "/alerts", "/preflight", "/trial", "/logs"):
            _, _, raw = _request(f"{base}{ep}")
            text = raw.decode("utf-8")
            assert "DO_NOT_LEAK_TOKEN" not in text, f"token leaked in {ep}"
            assert "DO_NOT_LEAK_HOOK" not in text, f"webhook leaked in {ep}"

        # Unknown route -> 404; bad query params -> 400
        assert _request(f"{base}/nope")[0] == 404
        assert _request(f"{base}/alerts?limit=abc")[0] == 400
        assert _request(f"{base}/alerts?since=not-a-date")[0] == 400
        assert _request(f"{base}/logs?level=BOGUS")[0] == 400

    assert _table_counts(db_file) == before_counts, "status_server must never mutate luxpower.db"


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "PROPFIND", "post"])
def test_non_get_head_methods_rejected_with_405(tmp_path, method):
    now_utc = dt.datetime(2026, 11, 29, 9, 0, tzinfo=dt.UTC)
    db_file = _seed_store(tmp_path, now_utc)
    with _running_server(db_path=db_file, clock=lambda: now_utc) as base:
        code, headers, body = _request(f"{base}/health", method=method)
        assert code == 405
        assert headers.get("allow") == "GET, HEAD"
        assert "method not allowed" in body.decode("utf-8").lower()


def test_health_returns_503_when_db_missing_old_schema_or_sync_stale(tmp_path):
    now_utc = dt.datetime(2026, 11, 29, 9, 0, tzinfo=dt.UTC)

    # 1. Absent DB -> 503 on /health and NONE of the DB endpoints may create the DB file
    absent = tmp_path / "absent.db"
    with _running_server(db_path=str(absent), clock=lambda: now_utc) as base:
        code, _, body = _request(f"{base}/health")
        assert code == 503
        assert json.loads(body.decode("utf-8"))["ok"] is False
        assert _request(f"{base}/status")[0] == 200
        assert _request(f"{base}/preflight")[0] == 200
        assert _request(f"{base}/trial")[0] == 200
    assert not absent.exists()

    # 2. Stale ha_sync (> 45m) -> 503
    stale_dir = tmp_path / "stale"
    stale_dir.mkdir()
    stale_db = _seed_store(stale_dir, now_utc, sync_age_min=60)
    with _running_server(db_path=stale_db, clock=lambda: now_utc) as base:
        code, _, body = _request(f"{base}/health")
        assert code == 503
        data = json.loads(body.decode("utf-8"))
        assert data["ok"] is False
        assert any("stale" in r.lower() for r in data["reasons"])

    # 3. NULL last_good_at with fresh updated_at (continuous sync rejections) -> 503
    null_dir = tmp_path / "null_good"
    null_dir.mkdir()
    null_db = str(null_dir / "luxpower.db")
    con = ldb.connect(null_db)
    try:
        ldb.ensure_schema(con)
        fresh_ts = (now_utc - dt.timedelta(minutes=1)).isoformat()
        con.execute(
            "INSERT INTO sync_state (source, updated_at, last_good_at, last_good_soc, consecutive_rejections)"
            " VALUES ('luxpower_portal', ?, NULL, NULL, 12)",
            (fresh_ts,),
        )
        con.commit()
    finally:
        con.close()
    with _running_server(db_path=null_db, clock=lambda: now_utc) as base:
        code, _, body = _request(f"{base}/health")
        assert code == 503
        data = json.loads(body.decode("utf-8"))
        assert data["ok"] is False
        assert data["ha_sync_last_good_at"] is None
        assert any("last_good_at" in r.lower() for r in data["reasons"])

    # 4. Schema mismatch (v5) -> 503
    old_dir = tmp_path / "v5"
    old_dir.mkdir()
    old_db = _seed_store(old_dir, now_utc, sync_age_min=1)
    con = ldb.connect(old_db)
    try:
        con.execute("PRAGMA user_version = 5")
        con.commit()
    finally:
        con.close()
    with _running_server(db_path=old_db, clock=lambda: now_utc) as base:
        code, _, body = _request(f"{base}/health")
        assert code == 503
        data = json.loads(body.decode("utf-8"))
        assert data["ok"] is False
        assert any("schema" in r.lower() for r in data["reasons"])


def test_cli_port_validation_and_sigterm_shutdown(tmp_path):
    import socket

    from luxpower import status_server as ss

    with pytest.raises(SystemExit) as exc_info:
        ss.main(["--port", "70000"])
    assert exc_info.value.code == 2

    if sys.platform != "win32":
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        repo_root = pathlib.Path(__file__).resolve().parents[1]
        proc = subprocess.Popen(
            [
                sys.executable,
                str(repo_root / "bin" / "status_server.py"),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--db",
                str(tmp_path / "absent.db"),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 5.0
            ready = False
            while time.monotonic() < deadline:
                try:
                    code, _, _ = _request(f"http://127.0.0.1:{port}/health")
                    if code in (200, 503):
                        ready = True
                        break
                except OSError:
                    time.sleep(0.05)
            assert ready, "status_server subprocess did not become ready"
            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=5)
            assert rc == 0
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()


# --- Issue #17: Comprehensive status_server coverage hardening -------------------


def test_status_server_error_degraded_and_main_lifecycle(tmp_path, monkeypatch):
    from luxpower import status_server as ss

    # _utc_now default (no clock)
    assert ss._utc_now(None).tzinfo == dt.UTC

    # health_payload with corrupt DB (sqlite3.Error -> 503) & stale/bad sync timestamp
    corrupt_db = tmp_path / "corrupt.db"
    corrupt_db.write_bytes(b"not a sqlite file")
    code, body = ss.health_payload(db_path=str(corrupt_db))
    assert code == 503 and body["ok"] is False

    # trial_payload invalid limit -> 400; corrupt DB -> 503 with sanitized error (#170)
    code_t, body_t = ss.trial_payload(db_path=str(corrupt_db), query={"limit": ["bad"]})
    assert code_t == 400 and "error" in body_t
    code_t2, body_t2 = ss.trial_payload(db_path=str(corrupt_db))
    assert code_t2 == 503 and "error" in body_t2 and str(corrupt_db) not in body_t2["error"]

    # logs_payload invalid tail, blank lines, non-dict JSON, OSError on read
    code_l, body_l = ss.logs_payload(log_path=str(tmp_path / "none.log"), query={"tail": ["bad"]})
    assert code_l == 400 and "error" in body_l

    log_file = tmp_path / "luxpower.log"
    log_file.write_text(
        '\n{"level":"INFO","event":"ok"}\n[1,2,3]\nnot-json\n{"level":"ERROR","event":"boom"}\n',
        encoding="utf-8",
    )
    code_l2, body_l2 = ss.logs_payload(log_path=str(log_file), query={"level": ["WARNING"]})
    assert code_l2 == 200 and body_l2["count"] == 1
    assert body_l2["entries"][0]["event"] == "boom"

    # Unhandled route exception -> 500 without leaking traceback
    monkeypatch.setattr(ss, "health_payload", lambda **k: (_ for _ in ()).throw(RuntimeError("secret boom")))
    with _running_server(verbose=True) as base_url:
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(f"{base_url}/health", timeout=5)
        assert excinfo.value.code == 500
        err_body = excinfo.value.read().decode("utf-8")
        excinfo.value.close()
        assert "internal server error" in err_body
        assert "secret boom" not in err_body

    # main() invalid port -> SystemExit(2); clean KeyboardInterrupt shutdown -> 0
    with pytest.raises(SystemExit) as port_exc:
        ss.main(["--port", "70000"])
    assert port_exc.value.code == 2

    closed = {"done": False}

    class _FakeServer:
        def serve_forever(self, poll_interval=0.25):
            raise KeyboardInterrupt

        def server_close(self):
            closed["done"] = True

    monkeypatch.setattr(ss, "create_server", lambda **k: _FakeServer())
    assert ss.main(["--host", "127.0.0.1", "--port", "0"]) == 0
    assert closed["done"] is True


# --- Issue #89: backward chunked tail reading & bounded concurrency -------------


def test_logs_and_alerts_tail_backwards_with_parity_utf8_and_early_stop(tmp_path, monkeypatch):
    """#89: backward chunked reads match full scan on dense/sparse/UTF-8 and stop early."""
    import builtins

    from luxpower import alerts as _alerts
    from luxpower import status_server as ss

    # 1. Build a >180 KB log file with an early ERROR, UTF-8 multi-byte chars, CRLF, no trailing NL.
    log_file = tmp_path / "big.log"
    lines = [
        json.dumps({"ts": "2026-11-20T00:00:00Z", "level": "ERROR", "event": "early_err", "msg": "£0.99 early"}),
    ]
    for i in range(1500):
        lvl = "ERROR" if i == 1495 else "INFO"
        lines.append(
            json.dumps(
                {
                    "ts": f"2026-11-20T01:{i // 60:02d}:{i % 60:02d}Z",
                    "level": lvl,
                    "event": f"ev_{i}",
                    "pad": "£°" + ("x" * 90),
                }
            )
        )
    raw_bytes = ("\r\n".join(lines)).encode("utf-8")  # intentionally no trailing newline
    log_file.write_bytes(raw_bytes)
    assert len(raw_bytes) > 150_000

    # Force small chunks to exercise chunk boundaries thoroughly and track bytes read.
    bytes_read = {"n": 0}
    real_open = builtins.open

    class _CountingFile:
        def __init__(self, fh):
            self._fh = fh

        def read(self, size=-1):
            data = self._fh.read(size)
            bytes_read["n"] += len(data)
            return data

        def __getattr__(self, name):
            return getattr(self._fh, name)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self._fh.__exit__(*args)

    def counting_open(file, mode="r", *args, **kwargs):
        fh = real_open(file, mode, *args, **kwargs)
        if str(file) == str(log_file) and "b" in mode:
            return _CountingFile(fh)
        return fh

    monkeypatch.setattr(builtins, "open", counting_open)
    code, body = ss.logs_payload(log_path=str(log_file), query={"tail": ["5"]})
    assert code == 200
    assert body["count"] == 5
    assert [e["event"] for e in body["entries"]] == [f"ev_{i}" for i in range(1495, 1500)]
    assert body["entries"][-1]["pad"].startswith("£°")
    assert 0 < bytes_read["n"] < len(raw_bytes), (
        f"logs_payload read {bytes_read['n']}/{len(raw_bytes)} bytes instead of stopping early"
    )

    # Sparse ERROR filter must still scan back to byte 0 and return both errors in chronological order.
    code_err, body_err = ss.logs_payload(log_path=str(log_file), query={"level": ["ERROR"], "tail": ["5"]})
    assert code_err == 200
    assert [e["event"] for e in body_err["entries"]] == ["early_err", "ev_1495"]
    assert body_err["entries"][0]["msg"] == "£0.99 early"

    # 2. Same early-stop & sparse `since` parity for alerts.read_alerts.
    alerts_file = tmp_path / "alerts.jsonl"
    alert_lines = [
        json.dumps({"ts": "2026-11-19T10:00:00Z", "severity": "WARNING", "source": "s", "message": "old £1"}),
    ]
    for i in range(1200):
        alert_lines.append(
            json.dumps(
                {
                    "ts": f"2026-11-20T{(i // 3600):02d}:{(i // 60) % 60:02d}:{i % 60:02d}Z",
                    "severity": "INFO",
                    "source": "s",
                    "message": f"a_{i} £ " + ("y" * 90),
                }
            )
        )
    alerts_bytes = ("\n".join(alert_lines) + "\n").encode("utf-8")
    alerts_file.write_bytes(alerts_bytes)

    alert_bytes_read = {"n": 0}

    def counting_open_alerts(file, mode="r", *args, **kwargs):
        fh = real_open(file, mode, *args, **kwargs)
        if str(file) == str(alerts_file) and "b" in mode:
            return _CountingFile(fh)
        return fh

    monkeypatch.setattr(builtins, "open", counting_open_alerts)
    bytes_read["n"] = 0
    latest_alerts = _alerts.read_alerts(path=str(alerts_file), limit=3)
    alert_bytes_read["n"] = bytes_read["n"]
    assert [a["message"].split()[0] for a in latest_alerts] == ["a_1199", "a_1198", "a_1197"]
    assert 0 < alert_bytes_read["n"] < len(alerts_bytes), (
        f"read_alerts read {alert_bytes_read['n']}/{len(alerts_bytes)} bytes instead of stopping early"
    )

    # Sparse `since` filter matching only the very last 2 alerts: exact newest-first parity.
    since_alerts = _alerts.read_alerts(path=str(alerts_file), limit=10, since="2026-11-20T00:19:58Z")
    assert [a["message"].split()[0] for a in since_alerts] == ["a_1199", "a_1198"]


def test_status_server_bounds_concurrency_and_returns_503_when_saturated(monkeypatch):
    """#89: concurrent requests beyond max_concurrent_requests receive 503 Service Unavailable."""
    from luxpower import status_server as ss

    entered = threading.Event()
    release = threading.Event()

    def slow_health(**_kw):
        entered.set()
        release.wait(timeout=5.0)
        return 200, {"ok": True}

    monkeypatch.setattr(ss, "health_payload", slow_health)

    srv = ss.create_server("127.0.0.1", 0, max_concurrent_requests=1)
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    server_thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    server_thread.start()
    try:
        first_result: dict[str, int] = {}

        def _req1():
            code, _, _ = _request(f"{base}/health")
            first_result["code"] = code

        t1 = threading.Thread(target=_req1)
        t1.start()
        assert entered.wait(timeout=5.0), "first request did not enter handler"

        # Second concurrent request must be shed immediately with 503 + Retry-After.
        code2, headers2, body2 = _request(f"{base}/health")
        assert code2 == 503
        assert "busy" in json.loads(body2.decode("utf-8")).get("error", "").lower()
        assert headers2.get("retry-after") is not None

        release.set()
        t1.join(timeout=5.0)
        assert first_result.get("code") == 200

        # Slot must be released after request 1 finishes.
        code3, _, _ = _request(f"{base}/health")
        assert code3 == 200
    finally:
        release.set()
        srv.shutdown()
        srv.server_close()
        server_thread.join(timeout=5.0)


# --- Issue #111: reject future last_good_at in /health --------------------------


def test_health_rejects_future_last_good_at_beyond_tolerance_and_allows_minor_skew(tmp_path):
    """#111: last_good_at > 2m in the future returns 503; minor NTP skew (<=2m) stays 200."""
    from luxpower import db as ldb
    from luxpower import status_server as ss

    db_file = str(tmp_path / "future_sync.db")
    con = ldb.connect(db_file)
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()

    now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=dt.UTC)

    # 5 minutes in the future -> 503 unhealthy
    ldb.write(
        "sync_state",
        {
            "last_good_at": (now + dt.timedelta(minutes=5)).isoformat(),
            "last_good_soc": 60.0,
            "consecutive_rejections": 0,
            "alert_sent": False,
        },
        path=db_file,
    )
    code_fut, body_fut = ss.health_payload(db_path=db_file, now=now)
    assert code_fut == 503
    assert body_fut["ok"] is False
    assert any("future" in r.lower() for r in body_fut["reasons"])

    # 1 minute in the future (within 2m NTP skew tolerance) -> 200 healthy
    ldb.write(
        "sync_state",
        {
            "last_good_at": (now + dt.timedelta(minutes=1)).isoformat(),
            "last_good_soc": 60.0,
            "consecutive_rejections": 0,
            "alert_sent": False,
        },
        path=db_file,
    )
    code_skew, body_skew = ss.health_payload(db_path=db_file, now=now)
    assert code_skew == 200
    assert body_skew["ok"] is True


def test_trial_and_logs_return_503_on_read_errors(tmp_path, monkeypatch):
    """#170: DB/log read failures must return 503 Service Unavailable, never 200 with empty arrays."""
    from luxpower import alerts as _alerts
    from luxpower import status_server as ss

    db_file = tmp_path / "broken.db"
    db_file.write_text("not a sqlite database", encoding="utf-8")
    code_t, body_t = ss.trial_payload(db_path=str(db_file))
    assert code_t == 503
    assert "error" in body_t
    assert str(tmp_path) not in body_t["error"]

    log_file = tmp_path / "unreadable.log"
    log_file.write_text('{"level":"INFO"}\n', encoding="utf-8")

    def boom(_path):
        raise OSError("permission denied at /secret/path")

    monkeypatch.setattr(_alerts, "iter_lines_reverse", boom)
    code_l, body_l = ss.logs_payload(log_path=str(log_file))
    assert code_l == 503
    assert "error" in body_l
    assert "/secret/path" not in body_l["error"]
