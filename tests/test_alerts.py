"""TDD suite for Issue #7: standalone alerts.jsonl, atomic status.json, HA/webhook dispatch, and job_runner integration."""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import pathlib
import stat
import threading
import urllib.error

from luxpower import db as ldb


class _FakeResponse:
    def __init__(self, status: int = 200, body: bytes = b"{}"):
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_append_and_read_alerts_with_rotation_and_filtering(tmp_path, monkeypatch):
    from luxpower import alerts

    alerts_file = tmp_path / "alerts.jsonl"
    monkeypatch.setattr(alerts, "ALERTS_MAX_BYTES", 260)
    monkeypatch.setattr(alerts, "ALERTS_BACKUPS", 2)

    t1 = dt.datetime(2026, 11, 15, 8, 0, tzinfo=dt.UTC)
    t2 = dt.datetime(2026, 11, 15, 9, 0, tzinfo=dt.UTC)
    t3 = dt.datetime(2026, 11, 15, 10, 0, tzinfo=dt.UTC)

    for ts, msg in (
        (t1, "first alert " + "x" * 120),
        (t2, "second alert " + "y" * 120),
        (t3, "third alert"),
    ):
        rec = alerts.build_alert_record(
            job_id="ha_sync",
            severity="WARNING",
            message=msg,
            exit_code=0,
            status="ok",
            code_version="abc1234",
            now=ts,
        )
        assert alerts.append_alert(rec, path=str(alerts_file)) is True

    # Rotation created backup .1 without failing or losing newest alert
    assert (tmp_path / "alerts.jsonl.1").is_file()
    recent = alerts.read_alerts(path=str(alerts_file), limit=10)
    assert len(recent) >= 1
    assert recent[0]["message"] == "third alert"
    assert recent[0]["ts"].endswith("Z")

    # Test since + limit + corrupt JSONL line skipping on a non-rotated file
    plain = tmp_path / "plain_alerts.jsonl"
    monkeypatch.setattr(alerts, "ALERTS_MAX_BYTES", 1024 * 1024)
    for ts, msg in ((t1, "a1"), (t2, "a2"), (t3, "a3")):
        alerts.append_alert(
            alerts.build_alert_record(job_id="watch", severity="WARNING", message=msg, now=ts),
            path=str(plain),
        )
    with open(plain, "a", encoding="utf-8") as fh:
        fh.write("{corrupt json line\n")
        fh.write('"not-a-dict"\n')
    filtered = alerts.read_alerts(path=str(plain), since="2026-11-15T09:00:00Z", limit=10)
    assert [r["message"] for r in filtered] == ["a3", "a2"]
    limited = alerts.read_alerts(path=str(plain), limit=1)
    assert [r["message"] for r in limited] == ["a3"]
    assert alerts.read_alerts(path=str(plain), limit=0) == []


def test_atomic_status_snapshot_writes_lf_utf8_and_cleans_temp_on_failure(tmp_path, monkeypatch):
    from luxpower import alerts

    status_file = tmp_path / "status.json"
    ok = alerts.write_status_snapshot(
        {"ok": True, "git_sha": "abc1234", "note": "café ✓"},
        path=str(status_file),
    )
    assert ok is True
    raw = status_file.read_bytes()
    assert b"\r\n" not in raw
    parsed = json.loads(raw.decode("utf-8"))
    assert parsed["note"] == "café ✓"
    if os.name != "nt":
        assert stat.S_IMODE(status_file.stat().st_mode) & 0o444 == 0o444
    assert [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []

    # Simulate os.replace failure -> returns False, leaves previous file intact, cleans .tmp
    def boom(_src, _dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    ok_fail = alerts.write_status_snapshot({"ok": False}, path=str(status_file))
    assert ok_fail is False
    assert [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []
    assert json.loads(status_file.read_text(encoding="utf-8"))["ok"] is True


def test_dispatch_ha_notify_and_webhook_and_redact_secrets_on_failure(tmp_path, monkeypatch):
    from luxpower import alerts

    log_file = tmp_path / "luxpower.log"
    monkeypatch.setenv("LUXPOWER_LOG", str(log_file))
    alerts_file = tmp_path / "alerts.jsonl"

    seen: list[tuple[str, dict[str, str], dict]] = []

    def fake_opener(req, timeout=10):
        headers = {k.lower(): v for k, v in req.header_items()}
        payload = json.loads(req.data.decode("utf-8"))
        seen.append((req.full_url, headers, payload))
        return _FakeResponse(status=200)

    res = alerts.emit_alert(
        job_id="trial_heartbeat",
        severity="WARNING",
        message="TRIAL HEARTBEAT [soc_stale]: frozen",
        exit_code=0,
        status="ok",
        code_version="abc1234",
        alerts_file=str(alerts_file),
        ha_service="notify.mobile_app_phone",
        ha_env={"HA_URL": "http://ha.local:8123/", "HA_TOKEN": "SUPER_SECRET_HA_TOKEN"},
        webhook_url="https://hooks.example.test/push?token=SUPER_SECRET_WEBHOOK_KEY",
        opener=fake_opener,
    )
    assert res["appended"] is True
    assert res["ha_notify"]["ok"] is True
    assert res["webhook"]["ok"] is True
    assert len(seen) == 2

    ha_url, ha_headers, ha_body = seen[0]
    assert ha_url == "http://ha.local:8123/api/services/notify/mobile_app_phone"
    assert ha_headers["authorization"] == "Bearer SUPER_SECRET_HA_TOKEN"
    assert "trial_heartbeat" in ha_body["title"]
    assert "soc_stale" in ha_body["message"]

    wh_url, wh_headers, wh_body = seen[1]
    assert wh_url == "https://hooks.example.test/push?token=SUPER_SECRET_WEBHOOK_KEY"
    assert wh_headers["content-type"] == "application/json"
    assert wh_body["job_id"] == "trial_heartbeat"
    assert wh_body["severity"] == "WARNING"

    # Transport failure -> must not raise AND must not leak secrets into logs/alerts
    def failing_opener(req, timeout=10):
        raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b"upstream error"))

    res_fail = alerts.emit_alert(
        job_id="ha_sync",
        severity="ERROR",
        message="portal unreachable",
        exit_code=1,
        status="failed",
        code_version="abc1234",
        alerts_file=str(alerts_file),
        ha_service="mobile_app_phone",
        ha_env={"HA_URL": "http://ha.local:8123", "HA_TOKEN": "SUPER_SECRET_HA_TOKEN"},
        webhook_url="https://hooks.example.test/push?token=SUPER_SECRET_WEBHOOK_KEY",
        opener=failing_opener,
    )
    assert res_fail["appended"] is True
    assert res_fail["ha_notify"]["ok"] is False
    assert res_fail["webhook"]["ok"] is False

    all_written = alerts_file.read_text(encoding="utf-8") + "\n" + log_file.read_text(encoding="utf-8")
    assert "SUPER_SECRET_HA_TOKEN" not in all_written
    assert "SUPER_SECRET_WEBHOOK_KEY" not in all_written


def test_dispatch_rejects_bad_urls_targets_userinfo_leaks_and_ha_env_errors(tmp_path, monkeypatch):
    from luxpower import alerts
    from luxpower import common as lpc

    log_file = tmp_path / "luxpower.log"
    monkeypatch.setenv("LUXPOWER_LOG", str(log_file))
    alerts_file = tmp_path / "alerts.jsonl"

    called: list[str] = []

    def tracking_opener(req, timeout=10):
        called.append(req.full_url)
        return _FakeResponse(status=200)

    rec = alerts.build_alert_record(job_id="watch", severity="WARNING", message="test")

    # 1. Invalid notify target chars (?, .., newline) rejected before any HTTP call
    for bad_service in ("mobile_app?x=1", "../other", "notify.foo#bar", "notify.a b"):
        out = alerts.dispatch_ha_notify(
            rec,
            service=bad_service,
            ha_env={"HA_URL": "http://ha.local:8123", "HA_TOKEN": "tok"},
            opener=tracking_opener,
        )
        assert out["ok"] is False
    assert called == []

    # 2. Non-HTTP HA_URL (e.g. file://) rejected
    out_file = alerts.dispatch_ha_notify(
        rec,
        service="mobile_app",
        ha_env={"HA_URL": "file:///etc/passwd", "HA_TOKEN": "tok"},
        opener=tracking_opener,
    )
    assert out_file["ok"] is False
    assert called == []

    # 3. Malformed IPv6 webhook URL & userinfo-only netloc rejected without raising or leaking secrets
    for bad_hook in ("https://[::1/", "https://user:SECRET_USERINFO@:8080/hook", "ftp://example.com/h"):
        out_wh = alerts.dispatch_webhook(rec, url=bad_hook, opener=tracking_opener)
        assert out_wh["ok"] is False
    assert called == []
    assert "SECRET_USERINFO" not in log_file.read_text(encoding="utf-8")

    # 4. _safe_host never exposes userinfo credentials even on weird URLs
    assert alerts._safe_host("https://user:SECRET_PASS@:8080/hook") == "unknown"
    assert alerts._safe_host("https://user:SECRET_PASS@hooks.example.test:8443/hook") == "hooks.example.test"

    # 5. load_ha_env() raising does NOT abort webhook dispatch in emit_alert()
    def corrupt_ha_env():
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad byte")

    monkeypatch.setattr(lpc, "load_ha_env", corrupt_ha_env)
    res = alerts.emit_alert(
        job_id="watch",
        severity="WARNING",
        message="still deliver webhook",
        alerts_file=str(alerts_file),
        ha_service="mobile_app",
        webhook_url="https://hooks.example.test/ok",
        opener=tracking_opener,
    )
    assert res["ha_notify"]["ok"] is False
    assert res["webhook"]["ok"] is True
    assert called == ["https://hooks.example.test/ok"]


def test_concurrent_alert_writers_do_not_drop_or_corrupt_lines(tmp_path):
    from luxpower import alerts

    alerts_file = tmp_path / "concurrent_alerts.jsonl"
    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            for n in range(10):
                rec = alerts.build_alert_record(job_id=f"w{idx}", severity="WARNING", message=f"msg-{idx}-{n}")
                assert alerts.append_alert(rec, path=str(alerts_file)) is True
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert errors == []
    got = alerts.read_alerts(path=str(alerts_file), limit=100)
    assert len(got) == 40


def _make_sched(
    tmp_path: pathlib.Path,
    script: pathlib.Path,
    *,
    alert_on_stdout: bool,
    timeout_s: int = 30,
) -> pathlib.Path:
    sched = tmp_path / "schedule.json"
    sched.write_text(
        json.dumps(
            {
                "timezone": "Europe/London",
                "jobs": [
                    {
                        "id": "demo_job",
                        "name": "Demo Job",
                        "cron": "*/2 * * * *",
                        "script": str(script),
                        "args": [],
                        "tier": 2,
                        "enabled": True,
                        "timeout_s": timeout_s,
                        "silent_on_success": False,
                        "alert_on_stdout": alert_on_stdout,
                        "retention_days": 30,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return sched


def test_job_runner_alert_integration_respects_silent_on_success_and_updates_status(tmp_path, monkeypatch):
    from luxpower import alerts
    from luxpower import job_runner as jr

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_file = data_dir / "luxpower.db"
    con = ldb.connect(str(db_file))
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()

    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(data_dir))
    monkeypatch.delenv("LUXPOWER_ALERTS_FILE", raising=False)
    monkeypatch.delenv("LUXPOWER_STATUS_FILE", raising=False)
    monkeypatch.delenv("LUXPOWER_HA_NOTIFY_SERVICE", raising=False)
    monkeypatch.delenv("LUXPOWER_ALERT_WEBHOOK_URL", raising=False)

    # 1. Silent watchdog at exit 0 -> ZERO alerts, status.json updated
    silent_script = tmp_path / "silent.py"
    silent_script.write_text("pass\n", encoding="utf-8")
    rc = jr.run_job(
        "demo_job",
        schedule_path=str(_make_sched(tmp_path, silent_script, alert_on_stdout=True)),
        override_path=str(tmp_path / "none.json"),
        db_path=str(db_file),
        locks_dir=str(data_dir / "locks"),
        allow_external_scripts=True,
    )
    assert rc == 0
    assert alerts.read_alerts() == []
    status_path = data_dir / "status.json"
    assert status_path.is_file()
    status = json.loads(status_path.read_text(encoding="utf-8"))
    assert status["jobs"]["demo_job"]["status"] == "ok"

    # 2. Chatty report job (alert_on_stdout=False) at exit 0 -> ZERO alerts
    report_script = tmp_path / "report.py"
    report_script.write_text("print('Daily optimizer plan summary')\n", encoding="utf-8")
    rc2 = jr.run_job(
        "demo_job",
        schedule_path=str(_make_sched(tmp_path, report_script, alert_on_stdout=False)),
        override_path=str(tmp_path / "none.json"),
        db_path=str(db_file),
        locks_dir=str(data_dir / "locks"),
        allow_external_scripts=True,
    )
    assert rc2 == 0
    assert alerts.read_alerts() == []

    # 3. Watchdog (alert_on_stdout=True) printing alert body at exit 0 -> WARNING alert emitted
    alert_script = tmp_path / "warn.py"
    alert_script.write_text("print('TRIAL HEARTBEAT [soc_stale]: frozen')\n", encoding="utf-8")
    rc3 = jr.run_job(
        "demo_job",
        schedule_path=str(_make_sched(tmp_path, alert_script, alert_on_stdout=True)),
        override_path=str(tmp_path / "none.json"),
        db_path=str(db_file),
        locks_dir=str(data_dir / "locks"),
        allow_external_scripts=True,
    )
    assert rc3 == 0
    got = alerts.read_alerts()
    assert len(got) == 1
    assert got[0]["severity"] == "WARNING"
    assert "soc_stale" in got[0]["message"]

    # 4. Report job exiting non-zero -> ERROR alert emitted
    fail_script = tmp_path / "fail.py"
    fail_script.write_text("import sys; print('kaboom', file=sys.stderr); sys.exit(2)\n", encoding="utf-8")
    rc4 = jr.run_job(
        "demo_job",
        schedule_path=str(_make_sched(tmp_path, fail_script, alert_on_stdout=False)),
        override_path=str(tmp_path / "none.json"),
        db_path=str(db_file),
        locks_dir=str(data_dir / "locks"),
        allow_external_scripts=True,
    )
    assert rc4 == 2
    got2 = alerts.read_alerts()
    assert len(got2) == 2
    assert got2[0]["severity"] == "ERROR"
    assert got2[0]["exit_code"] == 2
    assert "kaboom" in got2[0]["message"]


def test_job_runner_severity_classification_timeout_and_resilience(tmp_path, monkeypatch, capsys):
    from luxpower import alerts
    from luxpower import job_runner as jr

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_file = data_dir / "luxpower.db"
    con = ldb.connect(str(db_file))
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()

    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(data_dir))
    monkeypatch.delenv("LUXPOWER_ALERTS_FILE", raising=False)
    monkeypatch.delenv("LUXPOWER_STATUS_FILE", raising=False)

    # 1. Regression: watch.py active fault containing "unrecovered" MUST stay WARNING, never INFO!
    assert (
        jr._classify_stdout_severity("⚠️ ACTIVE LuxPower event(s) — 1 unrecovered:\n  [W000] Battery comm fault")
        == "WARNING"
    )
    # 2. Mixed recovery + warning in same stdout MUST stay WARNING
    assert (
        jr._classify_stdout_severity(
            "✅ LuxPower known fault cleared: W000\n⚠️ ACTIVE LuxPower event(s) — 1 unrecovered:\n  [E001] Grid fault"
        )
        == "WARNING"
    )
    assert (
        jr._classify_stdout_severity(
            "TRIAL HEARTBEAT RECOVERED: soc_stale cleared\nTRIAL HEARTBEAT [ha_sync]: stale 60m"
        )
        == "WARNING"
    )
    # 3. Pure recovery notice -> INFO
    assert jr._classify_stdout_severity("✅ LuxPower fault recovered: W000") == "INFO"
    assert jr._classify_stdout_severity("TRIAL HEARTBEAT RECOVERED: all checks green") == "INFO"

    # 4. Timeout -> ERROR with exit_code 124
    slow = tmp_path / "slow.py"
    slow.write_text("import time; time.sleep(5)\n", encoding="utf-8")
    rc_to = jr.run_job(
        "demo_job",
        schedule_path=str(_make_sched(tmp_path, slow, alert_on_stdout=False, timeout_s=1)),
        override_path=str(tmp_path / "none.json"),
        db_path=str(db_file),
        locks_dir=str(data_dir / "locks"),
        allow_external_scripts=True,
    )
    assert rc_to == 124
    latest = alerts.read_alerts(limit=1)[0]
    assert latest["severity"] == "ERROR"
    assert latest["exit_code"] == 124

    # 5. Alert/status exceptions must NEVER mask child stdout/stderr or exit code
    monkeypatch.setattr(alerts, "emit_alert", lambda **_kw: (_ for _ in ()).throw(RuntimeError("sink down")))
    monkeypatch.setattr(alerts, "write_status_snapshot", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("ro fs")))
    child = tmp_path / "child.py"
    child.write_text(
        "import sys; print('out-line'); print('err-line', file=sys.stderr); sys.exit(3)\n", encoding="utf-8"
    )
    capsys.readouterr()
    rc_err = jr.run_job(
        "demo_job",
        schedule_path=str(_make_sched(tmp_path, child, alert_on_stdout=False)),
        override_path=str(tmp_path / "none.json"),
        db_path=str(db_file),
        locks_dir=str(data_dir / "locks"),
        allow_external_scripts=True,
    )
    captured = capsys.readouterr()
    assert rc_err == 3
    assert "out-line" in captured.out
    assert "err-line" in captured.err

    # 6. Corrupt jobs_override.json surfaces schedule_error in status.json
    monkeypatch.undo()
    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(data_dir))
    monkeypatch.delenv("LUXPOWER_ALERTS_FILE", raising=False)
    monkeypatch.delenv("LUXPOWER_STATUS_FILE", raising=False)
    bad_override = tmp_path / "bad_override.json"
    bad_override.write_text("{invalid json", encoding="utf-8")
    rc_cfg = jr.run_job(
        "demo_job",
        schedule_path=str(_make_sched(tmp_path, child, alert_on_stdout=False)),
        override_path=str(bad_override),
        db_path=str(db_file),
        locks_dir=str(data_dir / "locks"),
        allow_external_scripts=True,
    )
    assert rc_cfg == 2
    snap = json.loads((data_dir / "status.json").read_text(encoding="utf-8"))
    assert "schedule_error" in snap


def test_alert_delivery_channel_status_and_no_secret_leak(tmp_path, monkeypatch):
    from luxpower import alerts

    db_file = tmp_path / "luxpower.db"
    con = ldb.connect(str(db_file))
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()

    # 1. Unconfigured (unset or whitespace)
    monkeypatch.delenv("LUXPOWER_HA_NOTIFY_SERVICE", raising=False)
    monkeypatch.delenv("LUXPOWER_ALERT_WEBHOOK_URL", raising=False)
    assert alerts.configured_delivery_channels() == {"configured": False, "channels": []}

    monkeypatch.setenv("LUXPOWER_HA_NOTIFY_SERVICE", "   ")
    monkeypatch.setenv("LUXPOWER_ALERT_WEBHOOK_URL", "  ")
    snap_empty = alerts.build_status_snapshot(db_path=str(db_file), override_path=str(tmp_path / "none.json"))
    assert snap_empty["alert_delivery"] == {"configured": False, "channels": []}

    # 2. HA notify only — target name never leaks into status snapshot
    monkeypatch.setenv("LUXPOWER_HA_NOTIFY_SERVICE", "notify.mobile_app_secret_phone")
    snap_ha = alerts.build_status_snapshot(db_path=str(db_file), override_path=str(tmp_path / "none.json"))
    assert snap_ha["alert_delivery"] == {"configured": True, "channels": ["ha_notify"]}
    assert "mobile_app_secret_phone" not in json.dumps(snap_ha)

    # 3. Both HA notify and webhook — neither target nor webhook secret URL leaks
    monkeypatch.setenv("LUXPOWER_ALERT_WEBHOOK_URL", "https://user:supersecret@hooks.example.com/tok123")
    snap_both = alerts.build_status_snapshot(db_path=str(db_file), override_path=str(tmp_path / "none.json"))
    assert snap_both["alert_delivery"] == {"configured": True, "channels": ["ha_notify", "webhook"]}
    dumped = json.dumps(snap_both)
    assert "supersecret" not in dumped
    assert "tok123" not in dumped
    assert "hooks.example.com" not in dumped

    # 4. Malformed values are reported as invalid_channels (not configured) without leaking raw strings
    monkeypatch.setenv("LUXPOWER_HA_NOTIFY_SERVICE", "notify.bad/secret_path")
    monkeypatch.setenv("LUXPOWER_ALERT_WEBHOOK_URL", "ftp://leaked_host/secret_tok")
    snap_bad = alerts.build_status_snapshot(db_path=str(db_file), override_path=str(tmp_path / "none.json"))
    assert snap_bad["alert_delivery"] == {
        "configured": False,
        "channels": [],
        "invalid_channels": ["ha_notify", "webhook"],
    }
    bad_dumped = json.dumps(snap_bad)
    assert "secret_path" not in bad_dumped
    assert "leaked_host" not in bad_dumped
    assert "secret_tok" not in bad_dumped

    # 5. Mixed: one valid + one malformed reports configured=True AND surfaces invalid_channels without leaking
    monkeypatch.setenv("LUXPOWER_HA_NOTIFY_SERVICE", "notify.mobile_app_phone")
    monkeypatch.setenv("LUXPOWER_ALERT_WEBHOOK_URL", "ftp://mixed_secret_host/tok")
    snap_mixed = alerts.build_status_snapshot(db_path=str(db_file), override_path=str(tmp_path / "none.json"))
    assert snap_mixed["alert_delivery"] == {
        "configured": True,
        "channels": ["ha_notify"],
        "invalid_channels": ["webhook"],
    }
    assert "mixed_secret_host" not in json.dumps(snap_mixed)


# --- Issue #17: Comprehensive alerts.py error-path coverage hardening ------------


def test_alerts_dispatch_transport_errors_and_edge_cases(tmp_path, monkeypatch):
    from luxpower import alerts

    # _utc_now naive + _validate_http_url invalid
    assert alerts._utc_now(dt.datetime(2026, 12, 9, 8, 0)).tzinfo == dt.UTC
    assert alerts._validate_http_url("http://") is False

    # read_alerts with blank lines, invalid JSON, non-dict JSON, and OSError
    af = tmp_path / "alerts.jsonl"
    af.write_text('\n{"ts":"2026-12-09T00:00:00Z","job_id":"j1"}\n[1,2]\nbad-json\n', encoding="utf-8")
    rows = alerts.read_alerts(path=str(af), limit=10)
    assert len(rows) == 1 and rows[0]["job_id"] == "j1"

    # dispatch_ha_notify: transport exception + missing credentials
    rec = alerts.build_alert_record(job_id="j1", severity="ERROR", message="fail")
    res_ha_err = alerts.dispatch_ha_notify(
        rec,
        service="notify.phone",
        ha_env={"HA_URL": "http://ha.local:8123", "HA_TOKEN": "tok"},
        opener=lambda req, timeout=10: (_ for _ in ()).throw(TimeoutError("ha timeout")),
    )
    assert res_ha_err["ok"] is False and res_ha_err["error"] == "TimeoutError"

    # dispatch_webhook: transport exception + invalid URL
    res_wh_err = alerts.dispatch_webhook(
        rec,
        url="https://hooks.example.com/alert",
        opener=lambda req, timeout=10: (_ for _ in ()).throw(ConnectionError("refused")),
    )
    assert res_wh_err["ok"] is False and res_wh_err["error"] == "ConnectionError"

    res_wh_bad = alerts.dispatch_webhook(rec, url="ftp://bad.example.com/hook")
    assert res_wh_bad["ok"] is False and "invalid" in res_wh_bad["error"]

    # _clamp_message, unknown severity fallback, _normalize_ha_notify_target edge cases
    assert len(alerts._clamp_message("x" * (alerts.MAX_ALERT_MESSAGE_CHARS + 50))) == alerts.MAX_ALERT_MESSAGE_CHARS
    assert alerts.build_alert_record(job_id="j1", severity="BOGUS", message="m")["severity"] == "WARNING"
    assert alerts._normalize_ha_notify_target("   ") is None
    assert alerts._normalize_ha_notify_target("notify/mobile_app") == "mobile_app"

    # append_alert serialization error & OSError
    monkeypatch.setattr(alerts.json, "dumps", lambda *a, **k: (_ for _ in ()).throw(ValueError("bad")))
    assert alerts.append_alert({"a": 1}, path=str(af)) is False
    monkeypatch.undo()
    monkeypatch.setattr(alerts.os, "makedirs", lambda *a, **k: (_ for _ in ()).throw(OSError("ro fs")))
    assert alerts.append_alert({"a": 1}, path=str(af)) is False
    monkeypatch.undo()

    # read_alerts OSError resilience
    orig_open = open
    monkeypatch.setattr("builtins.open", lambda *a, **k: (_ for _ in ()).throw(OSError("unreadable")))
    assert alerts.read_alerts(path=str(af), limit=5) == []
    monkeypatch.setattr("builtins.open", orig_open)

    # dispatch_ha_notify: missing creds & invalid HA_URL
    res_missing = alerts.dispatch_ha_notify(rec, service="notify.phone", ha_env={"HA_URL": "", "HA_TOKEN": ""})
    assert res_missing["ok"] is False and "missing" in res_missing["error"]
    res_bad_url = alerts.dispatch_ha_notify(rec, service="notify.phone", ha_env={"HA_URL": "ftp://ha", "HA_TOKEN": "t"})
    assert res_bad_url["ok"] is False and "invalid HA_URL" in res_bad_url["error"]

    # write_status_snapshot JSON serialization error and OSError on replace (temp file cleaned up)
    monkeypatch.setattr(alerts.json, "dumps", lambda *a, **k: (_ for _ in ()).throw(ValueError("bad json")))
    assert alerts.write_status_snapshot({"a": 1}, path=str(tmp_path / "status.json")) is False
    monkeypatch.undo()
    monkeypatch.setattr(alerts.os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert alerts.write_status_snapshot({"a": 1}, path=str(tmp_path / "status.json")) is False
    assert not list(tmp_path.glob(".status.*.tmp"))
    monkeypatch.undo()

    # _read_db_status_ro on corrupt sqlite file returns db_present=True safely
    bad_db = tmp_path / "corrupt.db"
    bad_db.write_bytes(b"corrupt")
    st = alerts._read_db_status_ro(str(bad_db))
    assert st["db_present"] is True and st["schema_version"] == 0


# --- Issues #63 & #88: job-failure dedupe, recovery alerts, and skipped_locked ----


def _setup_runner_env(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    db_file = data_dir / "luxpower.db"
    con = ldb.connect(str(db_file))
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()

    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(data_dir))
    monkeypatch.delenv("LUXPOWER_ALERTS_FILE", raising=False)
    monkeypatch.delenv("LUXPOWER_STATUS_FILE", raising=False)
    monkeypatch.delenv("LUXPOWER_ALERT_STATE_FILE", raising=False)
    monkeypatch.delenv("LUXPOWER_ALERT_COOLDOWN_S", raising=False)
    monkeypatch.delenv("LUXPOWER_HA_NOTIFY_SERVICE", raising=False)
    monkeypatch.setenv("LUXPOWER_ALERT_WEBHOOK_URL", "https://hooks.example.test/dedupe")
    return data_dir, db_file


def test_job_runner_dedupes_repeated_failures_and_emits_single_recovery(tmp_path, monkeypatch):
    from luxpower import alerts
    from luxpower import job_runner as jr

    data_dir, db_file = _setup_runner_env(tmp_path, monkeypatch)
    monkeypatch.setenv("LUXPOWER_HA_NOTIFY_SERVICE", "notify.mobile_app_test")
    pushed: list[dict] = []
    ha_pushed: list[dict] = []

    def fake_webhook(record, **kwargs):
        pushed.append(dict(record))
        return {"configured": True, "ok": True, "status_code": 200}

    def fake_ha_notify(record, **kwargs):
        ha_pushed.append(dict(record))
        return {"configured": True, "ok": True, "status_code": 200}

    monkeypatch.setattr(alerts, "dispatch_webhook", fake_webhook)
    monkeypatch.setattr(alerts, "dispatch_ha_notify", fake_ha_notify)

    fail_script = tmp_path / "fail.py"
    fail_script.write_text("import sys; print('ha publish error', file=sys.stderr); sys.exit(1)\n", encoding="utf-8")
    ok_script = tmp_path / "ok.py"
    ok_script.write_text("pass\n", encoding="utf-8")

    fail_sched = str(_make_sched(tmp_path, fail_script, alert_on_stdout=False))
    t0 = dt.datetime(2026, 12, 15, 8, 0, tzinfo=dt.UTC)

    # Tick 1 (T+0m): first failure fires push + appends audit record
    assert (
        jr.run_job(
            "demo_job",
            schedule_path=fail_sched,
            override_path=str(tmp_path / "none.json"),
            db_path=str(db_file),
            locks_dir=str(data_dir / "locks"),
            now=t0,
            allow_external_scripts=True,
        )
        == 1
    )
    assert len(pushed) == 1
    assert pushed[0]["severity"] == "ERROR"
    assert len(alerts.read_alerts(limit=20)) == 1
    assert (data_dir / "alert_state.json").is_file()

    # Ticks 2 & 3 (T+2m, T+4m): suppressed push inside 6h cooldown, but still audited to alerts.jsonl
    for offset_min in (2, 4):
        assert (
            jr.run_job(
                "demo_job",
                schedule_path=fail_sched,
                override_path=str(tmp_path / "none.json"),
                db_path=str(db_file),
                locks_dir=str(data_dir / "locks"),
                now=t0 + dt.timedelta(minutes=offset_min),
                allow_external_scripts=True,
            )
            == 1
        )
    assert len(pushed) == 1, "repeated failures within 6h cooldown must not re-fire push notifications"
    assert len(ha_pushed) == 1, "ha_notify must also be suppressed during 6h cooldown"
    audit = alerts.read_alerts(limit=20)
    assert len(audit) == 3, "every failure must still append an audit record to alerts.jsonl"
    assert audit[0].get("push_suppressed") is True

    # Tick 4 (T+6h1m): cooldown elapsed -> re-fires push notification
    assert (
        jr.run_job(
            "demo_job",
            schedule_path=fail_sched,
            override_path=str(tmp_path / "none.json"),
            db_path=str(db_file),
            locks_dir=str(data_dir / "locks"),
            now=t0 + dt.timedelta(hours=6, minutes=1),
            allow_external_scripts=True,
        )
        == 1
    )
    assert len(pushed) == 2
    assert len(alerts.read_alerts(limit=20)) == 4

    # Tick 5 (T+6h3m): transitions back to ok -> emits single INFO recovery alert & clears state
    ok_sched = str(_make_sched(tmp_path, ok_script, alert_on_stdout=False))
    assert (
        jr.run_job(
            "demo_job",
            schedule_path=ok_sched,
            override_path=str(tmp_path / "none.json"),
            db_path=str(db_file),
            locks_dir=str(data_dir / "locks"),
            now=t0 + dt.timedelta(hours=6, minutes=3),
            allow_external_scripts=True,
        )
        == 0
    )
    assert len(pushed) == 3
    assert pushed[-1]["severity"] == "INFO"
    assert pushed[-1]["status"] == "ok"
    assert "recovered" in pushed[-1]["message"].lower()

    # Tick 6 (T+6h5m): subsequent ok emits nothing
    assert (
        jr.run_job(
            "demo_job",
            schedule_path=ok_sched,
            override_path=str(tmp_path / "none.json"),
            db_path=str(db_file),
            locks_dir=str(data_dir / "locks"),
            now=t0 + dt.timedelta(hours=6, minutes=5),
            allow_external_scripts=True,
        )
        == 0
    )
    assert len(pushed) == 3
    assert len(alerts.read_alerts(limit=20)) == 5


def test_job_runner_dedupe_per_failure_class_cooldown_env_and_corrupt_state(tmp_path, monkeypatch):
    from luxpower import alerts
    from luxpower import job_runner as jr

    data_dir, db_file = _setup_runner_env(tmp_path, monkeypatch)
    monkeypatch.setenv("LUXPOWER_ALERT_COOLDOWN_S", "60")
    pushed: list[dict] = []

    monkeypatch.setattr(
        alerts,
        "dispatch_webhook",
        lambda record, **kwargs: pushed.append(dict(record)) or {"configured": True, "ok": True},
    )

    fail_script = tmp_path / "fail.py"
    fail_script.write_text("import sys; sys.exit(2)\n", encoding="utf-8")
    slow_script = tmp_path / "slow.py"
    slow_script.write_text("import time; time.sleep(5)\n", encoding="utf-8")
    ok_script = tmp_path / "ok.py"
    ok_script.write_text("pass\n", encoding="utf-8")

    t0 = dt.datetime(2026, 12, 15, 9, 0, tzinfo=dt.UTC)

    # Corrupt state file must degrade cleanly and not mask child exit code
    (data_dir / "alert_state.json").write_text("{corrupt json", encoding="utf-8")
    assert (
        jr.run_job(
            "demo_job",
            schedule_path=str(_make_sched(tmp_path, fail_script, alert_on_stdout=False)),
            override_path=str(tmp_path / "none.json"),
            db_path=str(db_file),
            locks_dir=str(data_dir / "locks"),
            now=t0,
            allow_external_scripts=True,
        )
        == 2
    )
    assert len(pushed) == 1
    assert not list(data_dir.glob(".alert_state.*.tmp"))

    # Distinct failure_class ("timeout") for the same job fires immediately even within cooldown of "failed"
    assert (
        jr.run_job(
            "demo_job",
            schedule_path=str(_make_sched(tmp_path, slow_script, alert_on_stdout=False, timeout_s=0.15)),
            override_path=str(tmp_path / "none.json"),
            db_path=str(db_file),
            locks_dir=str(data_dir / "locks"),
            now=t0 + dt.timedelta(seconds=10),
            allow_external_scripts=True,
        )
        == 124
    )
    assert len(pushed) == 2

    # Second timeout within 60s cooldown is suppressed; after 60s cooldown re-fires
    assert (
        jr.run_job(
            "demo_job",
            schedule_path=str(_make_sched(tmp_path, slow_script, alert_on_stdout=False, timeout_s=0.15)),
            override_path=str(tmp_path / "none.json"),
            db_path=str(db_file),
            locks_dir=str(data_dir / "locks"),
            now=t0 + dt.timedelta(seconds=25),
            allow_external_scripts=True,
        )
        == 124
    )
    assert len(pushed) == 2

    assert (
        jr.run_job(
            "demo_job",
            schedule_path=str(_make_sched(tmp_path, slow_script, alert_on_stdout=False, timeout_s=0.15)),
            override_path=str(tmp_path / "none.json"),
            db_path=str(db_file),
            locks_dir=str(data_dir / "locks"),
            now=t0 + dt.timedelta(seconds=75),
            allow_external_scripts=True,
        )
        == 124
    )
    assert len(pushed) == 3

    # Returning to ok clears both open failure classes with a single INFO recovery alert
    assert (
        jr.run_job(
            "demo_job",
            schedule_path=str(_make_sched(tmp_path, ok_script, alert_on_stdout=False)),
            override_path=str(tmp_path / "none.json"),
            db_path=str(db_file),
            locks_dir=str(data_dir / "locks"),
            now=t0 + dt.timedelta(seconds=90),
            allow_external_scripts=True,
        )
        == 0
    )
    assert len(pushed) == 4
    assert pushed[-1]["severity"] == "INFO"


def test_job_runner_alert_on_stdout_remains_exempt_from_failure_dedupe(tmp_path, monkeypatch):
    from luxpower import alerts
    from luxpower import job_runner as jr

    data_dir, db_file = _setup_runner_env(tmp_path, monkeypatch)
    pushed: list[dict] = []

    monkeypatch.setattr(
        alerts,
        "dispatch_webhook",
        lambda record, **kwargs: pushed.append(dict(record)) or {"configured": True, "ok": True},
    )

    warn_script = tmp_path / "warn.py"
    warn_script.write_text("print('TRIAL HEARTBEAT [soc_stale]: frozen')\n", encoding="utf-8")
    sched = str(_make_sched(tmp_path, warn_script, alert_on_stdout=True))
    t0 = dt.datetime(2026, 12, 15, 10, 0, tzinfo=dt.UTC)

    for idx in range(3):
        assert (
            jr.run_job(
                "demo_job",
                schedule_path=sched,
                override_path=str(tmp_path / "none.json"),
                db_path=str(db_file),
                locks_dir=str(data_dir / "locks"),
                now=t0 + dt.timedelta(minutes=idx * 2),
                allow_external_scripts=True,
            )
            == 0
        )
    assert len(pushed) == 3, "alert_on_stdout must remain exempt from job-failure dedupe"


def test_job_runner_skipped_locked_alerts_on_third_tick_dedupes_and_recovers(tmp_path, monkeypatch):
    import contextlib

    from luxpower import alerts
    from luxpower import job_runner as jr

    data_dir, db_file = _setup_runner_env(tmp_path, monkeypatch)
    pushed: list[dict] = []

    monkeypatch.setattr(
        alerts,
        "dispatch_webhook",
        lambda record, **kwargs: pushed.append(dict(record)) or {"configured": True, "ok": True},
    )

    ok_script = tmp_path / "ok.py"
    ok_script.write_text("pass\n", encoding="utf-8")
    sched = str(_make_sched(tmp_path, ok_script, alert_on_stdout=False))
    t0 = dt.datetime(2026, 12, 15, 11, 0, tzinfo=dt.UTC)

    @contextlib.contextmanager
    def _locked(_path):
        yield False

    orig_try_lock = jr.try_job_lock
    monkeypatch.setattr(jr, "try_job_lock", _locked)

    # 2 consecutive skipped_locked ticks followed by ok -> NO alert and NO spurious recovery
    for offset in (0, 2):
        assert (
            jr.run_job(
                "demo_job",
                schedule_path=sched,
                override_path=str(tmp_path / "none.json"),
                db_path=str(db_file),
                locks_dir=str(data_dir / "locks"),
                now=t0 + dt.timedelta(minutes=offset),
                allow_external_scripts=True,
            )
            == 0
        )
    assert pushed == []
    assert alerts.read_alerts(limit=20) == []

    monkeypatch.setattr(jr, "try_job_lock", orig_try_lock)
    assert (
        jr.run_job(
            "demo_job",
            schedule_path=sched,
            override_path=str(tmp_path / "none.json"),
            db_path=str(db_file),
            locks_dir=str(data_dir / "locks"),
            now=t0 + dt.timedelta(minutes=4),
            allow_external_scripts=True,
        )
        == 0
    )
    assert pushed == []
    assert alerts.read_alerts(limit=20) == []

    # 3 consecutive skipped_locked ticks -> alert fires on tick 3; tick 4 suppresses push but audits
    monkeypatch.setattr(jr, "try_job_lock", _locked)
    for idx, offset in enumerate((10, 12, 14, 16), start=1):
        assert (
            jr.run_job(
                "demo_job",
                schedule_path=sched,
                override_path=str(tmp_path / "none.json"),
                db_path=str(db_file),
                locks_dir=str(data_dir / "locks"),
                now=t0 + dt.timedelta(minutes=offset),
                allow_external_scripts=True,
            )
            == 0
        )
        if idx < 3:
            assert pushed == []
            assert alerts.read_alerts(limit=20) == []
        elif idx == 3:
            assert len(pushed) == 1
            assert pushed[0]["severity"] == "WARNING"
            assert pushed[0]["status"] == "skipped_locked"
            assert len(alerts.read_alerts(limit=20)) == 1
        else:
            assert len(pushed) == 1, "4th skipped_locked tick must be suppressed by cooldown"
            audit = alerts.read_alerts(limit=20)
            assert len(audit) == 2
            assert audit[0].get("push_suppressed") is True

    # Lock releases and job returns ok -> single INFO recovery alert
    monkeypatch.setattr(jr, "try_job_lock", orig_try_lock)
    assert (
        jr.run_job(
            "demo_job",
            schedule_path=sched,
            override_path=str(tmp_path / "none.json"),
            db_path=str(db_file),
            locks_dir=str(data_dir / "locks"),
            now=t0 + dt.timedelta(minutes=18),
            allow_external_scripts=True,
        )
        == 0
    )
    assert len(pushed) == 2
    assert pushed[-1]["severity"] == "INFO"
    assert "recovered" in pushed[-1]["message"].lower()
