import datetime as dt
import importlib.util
import json
import os
import sqlite3
import sys
from zoneinfo import ZoneInfo

import pytest

from luxpower import db as ldb

# Load the module under test from THIS checkout by path, never by `import
# luxpower.verify_daily_catchup`: test_p64_catchup may load a separate instance.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODULE_PATH = os.path.join(ROOT, "src", "luxpower", "verify_daily_catchup.py")

TZ = ZoneInfo("Europe/London")


def _load_module():
    spec = importlib.util.spec_from_file_location("vdc_under_test", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["vdc_under_test"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("P64_DB", str(tmp_path / "luxpower.db"))
    monkeypatch.setenv("P64_STATUS_LOG", str(tmp_path / "logs" / "p64_catchup.log"))
    return _load_module()


def test_parse_ts(env):
    assert env.parse_ts("") is None
    assert env.parse_ts(None) is None
    assert env.parse_ts("2024-01-01T12:00:00Z") == dt.datetime(2024, 1, 1, 12, 0, tzinfo=dt.UTC)
    assert env.parse_ts("2024-01-01T12:00:00+02:00") == dt.datetime(
        2024, 1, 1, 12, 0, tzinfo=dt.timezone(dt.timedelta(hours=2))
    )
    assert env.parse_ts("2024-01-01T12:00:00") == dt.datetime(2024, 1, 1, 12, 0, tzinfo=dt.UTC)
    assert env.parse_ts("garbage") is None


def test_check_jobs(env, tmp_path):
    now = dt.datetime(2024, 5, 2, 14, 0, tzinfo=TZ)

    # store absent
    problems = []
    env.check_jobs(now, problems)
    assert len(problems) == 1
    assert "no store at" in problems[0]

    store_db = tmp_path / "luxpower.db"
    con = sqlite3.connect(store_db)
    try:
        ldb.ensure_schema(con)
        con.commit()

        job_id = list(env.JOBS.keys())[0]   # forecast_plane_probe (00:10)
        job_id2 = list(env.JOBS.keys())[1]  # shadow_forecast (09:00)
        job_id3 = list(env.JOBS.keys())[2]  # forecast_daily_review (09:20)

        # a tracked job with no run today
        problems = []
        env.check_jobs(now, problems)
        assert any("forecast_plane_probe: no completed run today" in p for p in problems)

        # a completed run before its 00:10 BST slot (00:05 BST == 23:05 UTC prev day)
        ldb.insert_job_run(
            con,
            job_id=job_id,
            started_at="2024-05-01T23:05:00+00:00",
            finished_at="2024-05-01T23:05:05+00:00",
            duration_ms=5000,
            status="ok",
            exit_code=0,
            stdout_tail="",
            stderr_tail="",
            code_version="abc",
        )
        con.commit()
        problems = []
        env.check_jobs(now, problems)
        assert any("forecast_plane_probe: no run at/after its 00:10 slot today" in p for p in problems)

        # a failed run alongside a completed run
        ldb.insert_job_run(
            con,
            job_id=job_id2,
            started_at="2024-05-02T09:00:00+00:00",
            finished_at="2024-05-02T09:00:05+00:00",
            duration_ms=5000,
            status="ok",
            exit_code=0,
            stdout_tail="",
            stderr_tail="",
            code_version="abc",
        )
        ldb.insert_job_run(
            con,
            job_id=job_id2,
            started_at="2024-05-02T10:00:00+00:00",
            finished_at="2024-05-02T10:00:05+00:00",
            duration_ms=5000,
            status="failed",
            exit_code=1,
            stdout_tail="",
            stderr_tail="boom",
            code_version="abc",
        )
        # a paused run for job 3 + failure for an untracked job (must not report untracked)
        ldb.insert_job_run(
            con,
            job_id=job_id3,
            started_at="2024-05-02T08:20:00+00:00",
            finished_at="2024-05-02T08:20:00+00:00",
            duration_ms=0,
            status="skipped_paused",
            exit_code=None,
            stdout_tail="",
            stderr_tail="",
            code_version="abc",
        )
        ldb.insert_job_run(
            con,
            job_id="untracked_job",
            started_at="2024-05-02T09:00:00+00:00",
            finished_at="2024-05-02T09:00:05+00:00",
            duration_ms=5000,
            status="failed",
            exit_code=1,
            stdout_tail="",
            stderr_tail="",
            code_version="abc",
        )
        con.commit()

        problems = []
        env.check_jobs(now, problems)
        assert any("luxpower_shadow_forecast: 1 failed run(s) today (failed)" in p for p in problems)
        assert any("forecast_daily_review: paused today" in p for p in problems)
        assert not any("untracked_job" in p for p in problems)
    finally:
        con.close()


def test_check_freshness(env, tmp_path):
    now = dt.datetime(2024, 5, 2, 14, 0, tzinfo=TZ)

    # store absent
    problems = []
    env.check_freshness(now, problems)
    assert len(problems) == 1
    assert "no store at" in problems[0]

    store_db = tmp_path / "luxpower.db"
    con = sqlite3.connect(store_db)
    try:
        ldb.ensure_schema(con)
        con.commit()

        # dropped table
        con.execute("DROP TABLE forecast_planes_capture")
        con.commit()
        problems = []
        env.check_freshness(now, problems)
        assert any("table unreadable" in p for p in problems)

        # a table with no rows
        con.execute("CREATE TABLE forecast_planes_capture (captured_at TEXT)")
        con.commit()
        problems = []
        env.check_freshness(now, problems)
        assert any("planes capture: no rows" in p for p in problems)

        # a newest row from yesterday
        con.execute("INSERT INTO forecast_planes_capture (captured_at) VALUES ('2024-05-01T12:00:00Z')")
        con.commit()
        problems = []
        env.check_freshness(now, problems)
        assert any("planes capture: newest row is 2024-05-01" in p for p in problems)
        assert any("expected today at/after 00:10" in p for p in problems)

        # a sync_state older than 45 minutes
        con.execute("INSERT INTO sync_state (source, updated_at) VALUES ('foo', '2024-05-02T12:00:00Z')")
        con.commit()
        problems = []
        env.check_freshness(now, problems)
        assert any("the 2-minute sync has stopped" in p for p in problems)

        # fully fresh store
        con.execute("DELETE FROM forecast_planes_capture")
        for table, col, _due in env.FRESH.values():
            con.execute(f"INSERT INTO {table} ({col}) VALUES ('2024-05-02T12:00:00Z')")
        con.execute("DELETE FROM sync_state")
        recent_sync = (now.astimezone(dt.UTC) - dt.timedelta(minutes=20)).isoformat()
        con.execute("INSERT INTO sync_state (source, updated_at) VALUES ('foo', ?)", (recent_sync,))
        con.commit()

        problems = []
        env.check_freshness(now, problems)
        assert not problems
    finally:
        con.close()


def test_check_parity(env, tmp_path, monkeypatch):
    store_db = tmp_path / "luxpower.db"
    sqlite3.connect(store_db).close()

    def mock_parity(con, root, logs_dir):
        return {
            "forecast_planes_capture": ("src1", 2, 0, 0, []),  # missing
            "forecast_planes_scores": ("src2", 0, 3, 0, [("val",)]),  # differing on normal table
            "sync_state": ("src3", 0, 4, 0, [("val2",)]),  # differing on KEYS_ONLY table (no problem)
            "trial_log": ("src4", 1, 0, 0, []),  # missing on KEYS_ONLY -> problem
        }, None

    monkeypatch.setattr(ldb, "parity", mock_parity)

    problems = []
    env.check_parity(problems)

    assert any("forecast_planes_capture: 2 row(s) from the frozen file are missing" in p for p in problems)
    assert any("forecast_planes_scores: 3 differing row(s)" in p for p in problems)
    assert any("trial_log: 1 row(s)" in p for p in problems)
    assert not any("sync_state" in p for p in problems)


def test_check_output_today(env, tmp_path):
    now = dt.datetime(2024, 5, 2, 14, 0, tzinfo=TZ)

    # store absent
    problems = []
    env.check_output_today(now, problems)
    assert not problems

    store_db = tmp_path / "luxpower.db"
    con = sqlite3.connect(store_db)
    try:
        ldb.ensure_schema(con)
        job_id = list(env.JOBS.keys())[0]  # forecast_plane_probe

        # today's run containing Traceback
        ldb.insert_job_run(
            con,
            job_id=job_id,
            started_at="2024-05-02T08:00:00+00:00",
            finished_at="2024-05-02T08:00:05+00:00",
            duration_ms=5000,
            status="ok",
            exit_code=0,
            stdout_tail="Some log\nTraceback (most recent call last):\nError",
            stderr_tail="",
            code_version="abc",
        )
        # yesterday's run containing Traceback (must be ignored)
        ldb.insert_job_run(
            con,
            job_id=job_id,
            started_at="2024-05-01T08:00:00+00:00",
            finished_at="2024-05-01T08:00:05+00:00",
            duration_ms=5000,
            status="ok",
            exit_code=0,
            stdout_tail="Traceback here too",
            stderr_tail="",
            code_version="abc",
        )
        con.commit()
    finally:
        con.close()

    problems = []
    env.check_output_today(now, problems)
    assert len(problems) == 1
    assert "today's output contains 'Traceback'" in problems[0]


def test_main(env, tmp_path, monkeypatch, capsys):
    store_db = tmp_path / "luxpower.db"
    status_log = tmp_path / "logs" / "p64_catchup.log"
    fixed = dt.datetime(2026, 11, 13, 15, 0, tzinfo=TZ)

    # absent store -> exit 1
    assert env.main([], now=fixed) == 1
    out, _ = capsys.readouterr()
    assert "FAILED:" in out

    con = sqlite3.connect(store_db)
    try:
        ldb.ensure_schema(con)
        now_utc = fixed.astimezone(dt.UTC).isoformat()
        for job_id in env.JOBS:
            ldb.insert_job_run(
                con,
                job_id=job_id,
                started_at=now_utc,
                finished_at=now_utc,
                duration_ms=100,
                status="ok",
                exit_code=0,
                stdout_tail="",
                stderr_tail="",
                code_version="abc",
            )
        for table, col, _due in env.FRESH.values():
            con.execute(f"INSERT INTO {table} ({col}) VALUES (?)", (now_utc,))
        con.execute("INSERT INTO sync_state (source, updated_at) VALUES ('foo', ?)", (now_utc,))
        con.commit()
    finally:
        con.close()

    monkeypatch.setattr(ldb, "parity", lambda *a: ({}, None))

    # everything clean -> exit 0 (logs/ dir absent does not raise)
    assert env.main([], now=fixed) == 0
    out, _ = capsys.readouterr()
    assert "all checks passed" in out
    assert not status_log.exists()

    status_log.parent.mkdir()
    assert env.main(["--json"], now=fixed) == 0
    out, _ = capsys.readouterr()
    data = json.loads(out)
    assert data["ok"] is True
    assert data["problems"] == []

    assert status_log.exists()
    logs = status_log.read_text(encoding="utf-8").splitlines()
    assert len(logs) == 1
    assert "all checks passed" in logs[0]
