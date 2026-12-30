#!/usr/bin/env python3
"""TASK-32: the structured run log in luxpower_common.

The log exists because a silent successful cron run leaves no local evidence -
only the scheduler's own execution row - and a warning survives only if that run
happened to deliver a message. These cases pin the contract:

  * one JSON object per line: ts (UTC, Z), level, script, event, then details;
  * the path resolves at call time from LUXPOWER_LOG, then LUXPOWER_DATA_DIR;
  * level filtering, unknown level env values falling back to INFO;
  * size rotation keeping exactly LOG_BACKUPS generations;
  * concurrent writers lose nothing (flock, not RotatingFileHandler);
  * nothing is written to stdout or stderr, and a write failure is swallowed so a
    diagnostic can never take down the job it describes.
"""

import errno
import json
import os
import subprocess
import sys
import textwrap
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
from luxpower import common as lpc  # noqa: E402
from luxpower import logging as lp_log  # noqa: E402


@pytest.fixture(autouse=True)
def log_dir(tmp_path, monkeypatch):
    """Every case owns its log file; nothing reaches the deployment tree."""
    monkeypatch.setenv("LUXPOWER_LOG", str(tmp_path / "luxpower.log"))
    monkeypatch.delenv("LUXPOWER_LOG_LEVEL", raising=False)
    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(tmp_path))
    return tmp_path


def lines(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


# --- record shape -----------------------------------------------------------------


def test_a_record_is_one_json_line_with_ts_level_script_event_and_detail(log_dir):
    assert lpc.log_event("INFO", "sync_run", ok=True, soc=21.0) is True
    records = lines(log_dir / "luxpower.log")
    assert len(records) == 1, records
    record = records[0]
    assert record["level"] == "INFO" and record["event"] == "sync_run", record
    assert record["ok"] is True and record["soc"] == 21.0, record
    assert record["ts"].endswith("Z"), f"timestamp is UTC with a Z suffix {record['ts']}"
    assert record["script"], "the record names the script that wrote it"


def test_a_none_detail_is_omitted_rather_than_written_as_null(log_dir):
    lpc.log_event("WARNING", "read_rejected", reason=None, attempts=3)
    record = lines(log_dir / "luxpower.log")[0]
    assert "reason" not in record and record["attempts"] == 3, record


def test_a_non_serialisable_detail_is_stringified_not_dropped(log_dir):
    import datetime

    lpc.log_event("INFO", "plan_written", when=datetime.datetime(2026, 11, 15, 9, 20))
    record = lines(log_dir / "luxpower.log")[0]
    assert "2026-11-15" in str(record["when"]), record


# --- levels -----------------------------------------------------------------------


def test_the_default_level_is_info_and_debug_is_filtered(log_dir):
    assert lpc.log_level() == "INFO"
    assert lpc.log_event("DEBUG", "too_quiet") is False
    assert lpc.log_event("INFO", "kept") is True
    assert [r["event"] for r in lines(log_dir / "luxpower.log")] == ["kept"]


def test_the_level_env_widens_and_narrows(log_dir, monkeypatch):
    monkeypatch.setenv("LUXPOWER_LOG_LEVEL", "debug")
    assert lpc.log_event("DEBUG", "kept") is True
    monkeypatch.setenv("LUXPOWER_LOG_LEVEL", "WARNING")
    assert lpc.log_event("INFO", "dropped") is False
    assert lpc.log_event("ERROR", "kept_too") is True
    assert sorted(r["event"] for r in lines(log_dir / "luxpower.log")) == ["kept", "kept_too"]


def test_an_unknown_level_env_falls_back_to_info(log_dir, monkeypatch):
    monkeypatch.setenv("LUXPOWER_LOG_LEVEL", "LOUD")
    assert lpc.log_level() == "INFO"
    assert lpc.log_event("DEBUG", "dropped") is False


def test_an_unknown_level_argument_is_refused(log_dir):
    assert lpc.log_event("NOISY", "nope") is False
    assert lines(log_dir / "luxpower.log") == []


# --- location ---------------------------------------------------------------------


def test_the_path_follows_the_data_dir_when_no_file_is_named(tmp_path, monkeypatch):
    monkeypatch.delenv("LUXPOWER_LOG", raising=False)
    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(tmp_path / "data"))
    assert lpc.log_path() == str(tmp_path / "data" / "luxpower.log")
    assert lpc.log_event("INFO", "made_the_dir") is True
    assert (tmp_path / "data" / "luxpower.log").exists()


def test_the_canonical_dir_is_the_deployment_logs_directory(monkeypatch):
    monkeypatch.delenv("LUXPOWER_LOG", raising=False)
    monkeypatch.delenv("LUXPOWER_DATA_DIR", raising=False)
    assert lpc.log_path() == os.path.join("/opt/data/scripts/logs", "luxpower.log")


def test_an_unwritable_path_is_swallowed_not_raised(tmp_path, monkeypatch):
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory")
    monkeypatch.setenv("LUXPOWER_LOG", str(blocker / "luxpower.log"))
    assert lpc.log_event("ERROR", "cannot_write") is False


# --- rotation ---------------------------------------------------------------------


def test_the_log_rotates_by_size_and_keeps_three_generations(log_dir, monkeypatch):
    monkeypatch.setattr(lp_log, "LOG_MAX_BYTES", 400)
    monkeypatch.setattr(lp_log, "LOG_BACKUPS", 3)
    for index in range(40):
        lpc.log_event("INFO", "tick", index=index)
    path = str(log_dir / "luxpower.log")
    generations = [p for p in (path, f"{path}.1", f"{path}.2", f"{path}.3")]
    assert all(os.path.exists(p) for p in generations), generations
    assert not os.path.exists(f"{path}.4"), "no fourth generation is kept"
    assert os.path.getsize(path) <= 400, os.path.getsize(path)
    # newest record survives, oldest are gone
    newest = lines(path)[-1]
    assert newest["index"] == 39, newest


def test_rotation_never_loses_the_newest_record(log_dir, monkeypatch):
    monkeypatch.setattr(lp_log, "LOG_MAX_BYTES", 200)
    lpc.log_event("INFO", "before", pad="x" * 150)
    lpc.log_event("INFO", "after", pad="y" * 150)
    path = str(log_dir / "luxpower.log")
    assert [r["event"] for r in lines(path)] == ["after"], lines(path)
    assert [r["event"] for r in lines(f"{path}.1")] == ["before"], lines(f"{path}.1")


# --- concurrency ------------------------------------------------------------------


def test_concurrent_processes_lose_no_record(tmp_path):
    """Separate processes, as 2-minute cron runs are: flock, not logging.handlers."""
    src_dir = os.path.join(ROOT, "src")
    script = textwrap.dedent(f"""
        import os, sys
        sys.path.insert(0, {src_dir!r})
        from luxpower import common as lpc
        worker = sys.argv[1]
        for index in range(50):
            assert lpc.log_event("INFO", "tick", worker=worker, index=index)
    """)
    path = tmp_path / "luxpower.log"
    env = dict(os.environ, LUXPOWER_LOG=str(path), PYTHONPATH=src_dir)
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(n)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        for n in range(6)
    ]
    for proc in procs:
        out, err = proc.communicate(timeout=120)
        assert proc.returncode == 0, err.decode()
    records = lines(path)
    assert len(records) == 300, f"300 of 6x50 records survive, got {len(records)}"
    assert all(set(r) >= {"ts", "level", "script", "event"} for r in records)


# --- silence ----------------------------------------------------------------------


def test_the_script_field_names_the_running_entry_point(tmp_path):
    """Under cron the process is the script, so the field identifies the job."""
    script = tmp_path / "luxpower_probe_job.py"
    src_dir = os.path.join(ROOT, "src")
    script.write_text(
        "import sys\n"
        f"sys.path.insert(0, {src_dir!r})\n"
        "from luxpower import common as lpc\n"
        "lpc.log_event('INFO', 'probe')\n",
        encoding="utf-8",
    )
    path = tmp_path / "entry.log"
    proc = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, env=dict(os.environ, LUXPOWER_LOG=str(path))
    )
    assert proc.returncode == 0, proc.stderr
    assert lines(path)[0]["script"] == "luxpower_probe_job", lines(path)


def test_writing_a_record_prints_nothing(capsys, log_dir):
    lpc.log_event("ERROR", "loud_event", detail="x")
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == "", captured


# --- the mirror contract: diagnostics are logged, streams unchanged ----------------

LIVE_PAYLOAD = {
    "success": True,
    "soc": 68,
    "vBat": 522,
    "tBat": 0,
    "ppv": 379,
    "pToGrid": 0,
    "pToUser": 0,
    "consumptionPower": 0,
    "batPower": 0,
    "pCharge": 0,
    "pDisCharge": 0,
    "bmsCharge": False,
    "bmsDischarge": False,
    "maxChgCurr": 800,
    "statusText": "warning",
    "warningCode": 1,
    "faultCode": 0,
    "serialNum": "2232005016",
}
PLACEHOLDER = {
    "success": True,
    "soc": 0,
    "vBat": 0,
    "ppv": 0,
    "pToGrid": 0,
    "pToUser": 0,
    "consumptionPower": 0,
    "statusText": "unknown",
}


@pytest.fixture
def sync_module(monkeypatch, isolated_state):
    """The 2-minute sync with its HA side stubbed, writing the tmp log."""
    from luxpower import ha_sync as sync

    monkeypatch.setattr(sync, "get_ha_config", lambda: {"url": "http://ha.test", "token": "t"})
    monkeypatch.setattr(sync, "update_ha_sensor", lambda *a, **k: True)
    return sync


def test_a_rejected_read_keeps_its_stderr_line_and_adds_a_log_record(sync_module, capsys, log_dir):
    ok, event, state = sync_module.sync_luxpower(fetch=lambda: PLACEHOLDER)
    captured = capsys.readouterr()
    assert ok is True, "a rejected read is a successful run with nothing to write"
    assert "LuxPower read rejected (all_zero)" in captured.err, (
        f"the existing stderr diagnostic is unchanged {captured.err!r}"
    )
    assert captured.out == "", "nothing is published to stdout on a rejected read"
    records = lines(log_dir / "luxpower.log")
    rejected = [r for r in records if r["event"] == "read_rejected"]
    assert rejected and rejected[0]["reason"] == "all_zero", records
    assert rejected[0]["level"] == "WARNING", rejected[0]
    assert rejected[0]["script"], "every record names the process that wrote it"


def test_a_healthy_run_logs_one_info_record_and_stays_silent(sync_module, capsys, log_dir):
    ok, event, state = sync_module.sync_luxpower(fetch=lambda: LIVE_PAYLOAD)
    captured = capsys.readouterr()
    assert ok is True and event is None, (ok, event)
    assert captured.out == "" and captured.err == "", f"a healthy run prints nothing - silent on success {captured}"
    runs = [r for r in lines(log_dir / "luxpower.log") if r["event"] == "sync_run"]
    assert len(runs) == 1, runs
    record = runs[0]
    assert record["level"] == "INFO" and record["ok"] is True, record
    assert record["soc"] == 68 and record["vbat"] == 52.2, record
    assert record["published"] == 8 and record["sensors"] == 8, record


# --- Windows msvcrt lock fallback -------------------------------------------------


def _fake_msvcrt(locking_fn):
    return types.SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=locking_fn)


def test_file_lock_uses_msvcrt_fallback_when_fcntl_unavailable(log_dir, monkeypatch):
    calls = []

    def fake_locking(fd, mode, nbytes):
        calls.append((os.lseek(fd, 0, os.SEEK_CUR), mode, nbytes))

    monkeypatch.setattr(lp_log, "fcntl", None)
    monkeypatch.setattr(lp_log, "msvcrt", _fake_msvcrt(fake_locking))
    assert lpc.log_event("INFO", "win_ok", val=1) is True
    assert calls == [(0, 2, 1), (0, 0, 1)]
    records = lines(log_dir / "luxpower.log")
    assert len(records) == 1 and records[0]["event"] == "win_ok"


def test_file_lock_msvcrt_retries_contention_then_succeeds(log_dir, monkeypatch):
    attempts = {"lock": 0, "unlock": 0}

    def fake_locking(fd, mode, nbytes):
        if mode == 2:
            attempts["lock"] += 1
            if attempts["lock"] < 3:
                raise OSError(errno.EACCES, "locked by sibling worker")
        else:
            attempts["unlock"] += 1

    monkeypatch.setattr(lp_log, "fcntl", None)
    monkeypatch.setattr(lp_log, "msvcrt", _fake_msvcrt(fake_locking))
    monkeypatch.setattr(lp_log.time, "sleep", lambda _s: None)
    assert lpc.log_event("INFO", "win_retry") is True
    assert attempts == {"lock": 3, "unlock": 1}
    assert [r["event"] for r in lines(log_dir / "luxpower.log")] == ["win_retry"]


def test_file_lock_msvcrt_timeout_returns_false_cleanly(log_dir, monkeypatch):
    clock = {"now": 0.0}
    unlocks = []

    def fake_monotonic():
        clock["now"] += 1.0
        return clock["now"]

    def always_locked(fd, mode, nbytes):
        if mode == 2:
            raise OSError(errno.EDEADLK, "persistent lock contention")
        unlocks.append((mode, nbytes))

    monkeypatch.setattr(lp_log, "fcntl", None)
    monkeypatch.setattr(lp_log, "msvcrt", _fake_msvcrt(always_locked))
    monkeypatch.setattr(lp_log.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(lp_log.time, "sleep", lambda _s: None)
    assert lpc.log_event("ERROR", "win_timeout") is False
    assert unlocks == []
    assert lines(log_dir / "luxpower.log") == []


def test_db_warn_once_mirrors_directly_via_luxpower_logging(log_dir, monkeypatch, capsys):
    from luxpower import db as ldb

    monkeypatch.setattr(ldb, "_warned", set())
    ldb.warn_once("synthetic store warning for #11")
    assert "synthetic store warning for #11" in capsys.readouterr().err
    records = [r for r in lines(log_dir / "luxpower.log") if r["event"] == "store_warning"]
    assert len(records) == 1
    assert records[0]["message"] == "synthetic store warning for #11"


# --- Issue #88: POSIX fcntl._file_lock LOCK_NB polling and timeout ----------------


def _fake_fcntl(flock_fn):
    return types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=flock_fn)


def test_file_lock_posix_retries_contention_then_succeeds(log_dir, monkeypatch):
    calls = []

    def fake_flock(_fh, flags):
        calls.append(flags)
        if flags & 2 and len([c for c in calls if c & 2]) < 3:
            raise BlockingIOError(errno.EAGAIN, "locked by sibling worker")

    monkeypatch.setattr(lp_log, "fcntl", _fake_fcntl(fake_flock))
    monkeypatch.setattr(lp_log.time, "sleep", lambda _s: None)
    assert lpc.log_event("INFO", "posix_retry") is True
    assert calls == [2 | 4, 2 | 4, 2 | 4, 8]
    assert [r["event"] for r in lines(log_dir / "luxpower.log")] == ["posix_retry"]


def test_file_lock_posix_timeout_raises_timeout_error_and_log_event_returns_false(log_dir, monkeypatch):
    clock = {"now": 0.0}
    unlocks = []
    seen_flags = []

    def fake_monotonic():
        clock["now"] += 1.0
        return clock["now"]

    def always_locked(_fh, flags):
        seen_flags.append(flags)
        if flags & 2:
            raise OSError(errno.EWOULDBLOCK, "persistent posix contention")
        unlocks.append(flags)

    monkeypatch.setattr(lp_log, "fcntl", _fake_fcntl(always_locked))
    monkeypatch.setattr(lp_log.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(lp_log.time, "sleep", lambda _s: None)

    lock_path = str(log_dir / "direct.lock")
    with pytest.raises(TimeoutError), lp_log._file_lock(lock_path, timeout=2.0):
        raise AssertionError("must not enter locked body on timeout")
    assert all(f == (2 | 4) for f in seen_flags)
    assert unlocks == []

    # log_event catches TimeoutError (OSError subclass) and returns False cleanly without writing
    assert lpc.log_event("ERROR", "posix_timeout") is False
    assert unlocks == []
    assert lines(log_dir / "luxpower.log") == []


@pytest.mark.skipif(lp_log.fcntl is None, reason="POSIX fcntl only")
def test_file_lock_posix_real_cross_process_timeout(log_dir):
    import time

    lock_file = log_dir / "held.lock"
    ready_file = log_dir / "held.ready"
    holder = textwrap.dedent(
        f"""
        import fcntl, pathlib, time
        with open({str(lock_file)!r}, "a", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            pathlib.Path({str(ready_file)!r}).write_text("ready", encoding="utf-8")
            time.sleep(5)
        """
    )
    proc = subprocess.Popen([sys.executable, "-c", holder])
    try:
        deadline = time.monotonic() + 5.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready_file.exists(), "lock holder subprocess did not acquire lock"

        t0 = time.monotonic()
        with pytest.raises(TimeoutError), lp_log._file_lock(str(lock_file), timeout=0.05):
            raise AssertionError("must not proceed unlocked")
        elapsed = time.monotonic() - t0
        assert elapsed < 1.5, f"_file_lock took too long to time out: {elapsed:.2f}s"
    finally:
        proc.terminate()
        proc.wait(timeout=5)
