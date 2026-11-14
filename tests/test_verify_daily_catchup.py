import datetime as dt
import importlib.util
import json
import os
import sqlite3
import sys
import warnings
from zoneinfo import ZoneInfo
import pytest

import luxpower_db as ldb

# Load the module under test from THIS checkout by path, never by `import
# tools.verify_daily_catchup`: test_p64_catchup puts the deployment tree at sys.path[0], so a
# name import can silently test /opt/data/scripts/tools/... instead of the file in this branch.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODULE_PATH = os.path.join(ROOT, "tools", "verify_daily_catchup.py")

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
    monkeypatch.setenv("P64_EXEC_DB", str(tmp_path / "executions.db"))
    monkeypatch.setenv("P64_OUTPUT_DIR", str(tmp_path / "output"))
    monkeypatch.setenv("P64_STATUS_LOG", str(tmp_path / "logs" / "p64_catchup.log"))
    return _load_module()

def test_parse_ts(env):
    assert env.parse_ts("") is None
    assert env.parse_ts(None) is None
    assert env.parse_ts("2024-01-01T12:00:00Z") == dt.datetime(2024, 1, 1, 12, 0, tzinfo=dt.timezone.utc)
    assert env.parse_ts("2024-01-01T12:00:00+02:00") == dt.datetime(2024, 1, 1, 12, 0, tzinfo=dt.timezone(dt.timedelta(hours=2)))
    assert env.parse_ts("2024-01-01T12:00:00") == dt.datetime(2024, 1, 1, 12, 0, tzinfo=dt.timezone.utc)
    assert env.parse_ts("garbage") is None

def test_check_jobs(env, tmp_path):
    now = dt.datetime(2024, 5, 2, 14, 0, tzinfo=TZ)
    
    # exec db absent
    problems = []
    env.check_jobs(now, problems)
    assert len(problems) == 1
    assert "cron execution log missing at" in problems[0]
    
    exec_db = tmp_path / "executions.db"
    con = sqlite3.connect(exec_db)
    con.executescript("""
        CREATE TABLE executions (job_id TEXT, claimed_at TEXT, status TEXT);
        CREATE TABLE cron_incidents (job_id TEXT, failure_type TEXT, state TEXT);
    """)
    con.commit()
    
    job_id = list(env.JOBS.keys())[0] # "8d9a3e13be9b" -> forecast_plane_probe (00:10)
    job_id2 = list(env.JOBS.keys())[1] # "7ffcd69b9010"
    job_id3 = list(env.JOBS.keys())[2]
    
    # a tracked job with no run today
    problems = []
    env.check_jobs(now, problems)
    assert any("forecast_plane_probe: no completed run today" in p for p in problems)

    # a completed run before its slot
    con.execute("INSERT INTO executions VALUES (?, ?, ?)", (job_id, "2024-05-02T00:05:00+01:00", "completed"))
    con.commit()
    problems = []
    env.check_jobs(now, problems)
    assert any("forecast_plane_probe: no run at/after its 00:10 slot today" in p for p in problems)

    # a failed run (add a completed run first so it doesn't just 'continue')
    con.execute("INSERT INTO executions VALUES (?, ?, ?)", (job_id2, "2024-05-02T10:00:00+01:00", "completed"))
    con.execute("INSERT INTO executions VALUES (?, ?, ?)", (job_id2, "2024-05-02T11:00:00+01:00", "failed"))
    con.commit()
    problems = []
    env.check_jobs(now, problems)
    assert any("luxpower_shadow_forecast: 1 non-completed run(s) today (failed)" in p for p in problems)
    
    # an open incident for a tracked job
    con.execute("INSERT INTO cron_incidents VALUES (?, ?, ?)", (job_id3, "crash", "open"))
    # an open incident for a job that is not tracked
    con.execute("INSERT INTO cron_incidents VALUES (?, ?, ?)", ("untracked_job", "crash", "open"))
    con.commit()
    
    problems = []
    env.check_jobs(now, problems)
    assert any("forecast_daily_review: open cron incident (crash)" in p for p in problems)
    assert not any("untracked_job" in p for p in problems)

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
    con.execute("INSERT INTO sync_state (source, updated_at) VALUES ('foo', '2024-05-02T12:00:00Z')") # now is 14:00 UK (13:00 UTC), so this is 1hr old
    con.commit()
    problems = []
    env.check_freshness(now, problems)
    assert any("the 2-minute sync has stopped" in p for p in problems)
    
    # fully fresh store
    con.execute("DELETE FROM forecast_planes_capture")
    for table, col, due in env.FRESH.values():
        con.execute(f"INSERT INTO {table} ({col}) VALUES ('2024-05-02T12:00:00Z')")
    con.execute("DELETE FROM sync_state")
    recent_sync = (now.astimezone(dt.timezone.utc) - dt.timedelta(minutes=20)).isoformat()
    con.execute("INSERT INTO sync_state (source, updated_at) VALUES ('foo', ?)", (recent_sync,))
    con.commit()
    
    problems = []
    env.check_freshness(now, problems)
    assert not problems
    con.close()

def test_check_parity(env, tmp_path, monkeypatch):
    store_db = tmp_path / "luxpower.db"
    # just create empty db
    sqlite3.connect(store_db).close()
    
    def mock_parity(con, root, logs_dir):
        return {
            "forecast_planes_capture": ("src1", 2, 0, 0, []),  # missing
            "forecast_planes_scores": ("src2", 0, 3, 0, [('val',)]),  # differing on normal table
            "sync_state": ("src3", 0, 4, 0, [('val2',)]),  # differing on KEYS_ONLY table (no problem)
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
    
    # output dir absent
    problems = []
    env.check_output_today(now, problems)
    assert not problems
    
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    
    job_id = list(env.JOBS.keys())[0] # "8d9a3e13be9b" -> forecast_plane_probe (00:10)
    job_folder = out_dir / job_id
    job_folder.mkdir()
    
    # today's file containing "Traceback"
    today_file = job_folder / "2024-05-02-12345.log"
    today_file.write_text("Some log\nTraceback (most recent call last):\nError")
    
    # same text in yesterday's file
    yesterday_file = job_folder / "2024-05-01-12345.log"
    yesterday_file.write_text("Traceback here too")
    
    problems = []
    env.check_output_today(now, problems)
    assert len(problems) == 1
    assert "today's output contains 'Traceback'" in problems[0]

def test_main(env, tmp_path, monkeypatch, capsys):
    # setup valid context so we can get everything clean
    exec_db = tmp_path / "executions.db"
    store_db = tmp_path / "luxpower.db"
    out_dir = tmp_path / "output"
    status_log = tmp_path / "logs" / "p64_catchup.log"
    # A fixed clock: the freshness check demands rows at/after the 09:00 and 09:20 slots, so a
    # test seeded at the current wall clock passes only after 09:20 and fails before it.
    fixed = dt.datetime(2026, 11, 13, 15, 0, tzinfo=TZ)

    # one problem -> exit 1
    assert env.main([], now=fixed) == 1
    
    out, err = capsys.readouterr()
    assert "FAILED:" in out
    
    # create all required things to make it clean
    con = sqlite3.connect(exec_db)
    con.executescript("""
        CREATE TABLE executions (job_id TEXT, claimed_at TEXT, status TEXT);
        CREATE TABLE cron_incidents (job_id TEXT, failure_type TEXT, state TEXT);
    """)
    now = fixed
    now_iso = now.isoformat()
    for job_id in env.JOBS.keys():
        con.execute("INSERT INTO executions VALUES (?, ?, ?)", (job_id, now_iso, "completed"))
    con.commit()
    con.close()
    
    con = sqlite3.connect(store_db)
    ldb.ensure_schema(con)
    for table, col, due in env.FRESH.values():
        con.execute(f"INSERT INTO {table} ({col}) VALUES (?)", (now_iso,))
    con.execute("INSERT INTO sync_state (source, updated_at) VALUES ('foo', ?)", (now_iso,))
    con.commit()
    con.close()
    
    def mock_parity(*a):
        return {}, None
    monkeypatch.setattr(ldb, "parity", mock_parity)
    
    # everything clean -> exit 0
    # status log parent dir absent, but it does not raise!
    assert env.main([], now=fixed) == 0
    
    out, err = capsys.readouterr()
    assert "all checks passed" in out
    assert not status_log.exists() # since logs/ dir missing
    
    # create logs dir for log append check
    status_log.parent.mkdir()
    
    # --json
    assert env.main(["--json"], now=fixed) == 0
    
    out, err = capsys.readouterr()
    data = json.loads(out)
    assert data["ok"] is True
    assert data["problems"] == []
    
    assert status_log.exists()
    logs = status_log.read_text().splitlines()
    assert len(logs) == 1
    assert "all checks passed" in logs[0]
