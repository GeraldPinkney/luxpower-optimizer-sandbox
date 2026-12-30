"""TDD suite for Issue #6: standalone schedule manifest, job_runner, schema v6, and monitor decoupling."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

import pytest

from luxpower import config as cfg
from luxpower import db as ldb

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
TZ = ZoneInfo("Europe/London")


def _make_v5_db(db_path: pathlib.Path) -> None:
    """Create a realistic schema v5 DB without running migrate_v6."""
    con = sqlite3.connect(db_path)
    try:
        con.executescript(pathlib.Path(ldb.SCHEMA_PATH).read_text(encoding="utf-8"))
        con.executescript(pathlib.Path(ldb.PHASE2_SCHEMA_PATH).read_text(encoding="utf-8"))
        ldb.migrate_v4(con)
        ldb.migrate_v5(con)
        con.executescript(pathlib.Path(ldb.SCHEMA_V5_PATH).read_text(encoding="utf-8"))
        con.execute("INSERT OR IGNORE INTO bank_epoch(epoch, starts_on) VALUES ('e1', '2026-11-01')")
        con.execute(
            "INSERT INTO optimizer_history"
            " (timestamp, execution_pass, operating_day, bank_epoch, physical_soc, virtual_soc)"
            " VALUES ('2026-11-02T02:00:00+00:00', 'PASS_1_MORNING', '2026-11-02', 'e1', 50.0, 55.0)"
        )
        con.execute("PRAGMA user_version = 5")
        con.commit()
    finally:
        con.close()


# --------------------------------------------------------------------------- schema v6 & job_runs


def test_schema_v6_upgrades_v5_db_idempotently_and_preserves_rows(tmp_path):
    db_file = tmp_path / "v5_to_v6.db"
    _make_v5_db(db_file)

    assert ldb.SCHEMA_VERSION >= 6
    assert pathlib.Path(REPO_ROOT / "docs" / "db" / "schema_v6.sql").is_file()

    con = ldb.connect(str(db_file))
    try:
        assert ldb.schema_version(con) == 5
        changed_first = ldb.migrate_v6(con)
        assert changed_first == 1
        assert ldb.schema_version(con) == 6

        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "job_runs" in tables
        views = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='view'")}
        assert "v_trial_grading" in views
        assert con.execute("SELECT count(*) FROM optimizer_history").fetchone()[0] == 1

        # Second pass is a strict no-op
        changed_second = ldb.migrate_v6(con)
        assert changed_second == 0
        assert ldb.schema_version(con) == 6
    finally:
        con.close()


def test_record_job_run_refuses_missing_or_unmigrated_db(tmp_path):
    absent = str(tmp_path / "absent.db")
    assert (
        ldb.record_job_run(
            absent,
            job_id="ha_sync",
            started_at="2026-11-15T10:00:00+00:00",
            finished_at="2026-11-15T10:00:01+00:00",
            duration_ms=1000,
            status="ok",
            exit_code=0,
            stdout_tail="",
            stderr_tail="",
            code_version="abc1234",
        )
        is None
    )
    assert not os.path.exists(absent), "record_job_run must never auto-create the database"

    v5_file = tmp_path / "still_v5.db"
    _make_v5_db(v5_file)
    assert (
        ldb.record_job_run(
            str(v5_file),
            job_id="ha_sync",
            started_at="2026-11-15T10:00:00+00:00",
            finished_at="2026-11-15T10:00:01+00:00",
            duration_ms=1000,
            status="ok",
            exit_code=0,
            stdout_tail="",
            stderr_tail="",
            code_version="abc1234",
        )
        is None
    )
    con = sqlite3.connect(v5_file)
    try:
        assert ldb.schema_version(con) == 5, "record_job_run must never auto-migrate the database"
    finally:
        con.close()


def test_prune_job_runs_respects_per_job_retention(tmp_path):
    db_file = tmp_path / "prune.db"
    con = ldb.connect(str(db_file))
    try:
        ldb.ensure_schema(con)
        now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=dt.UTC)
        # ha_sync: 30d retention -> 40d old deleted, 10d old kept
        ldb.insert_job_run(
            con,
            job_id="ha_sync",
            started_at=(now - dt.timedelta(days=40)).isoformat(),
            finished_at=(now - dt.timedelta(days=40)).isoformat(),
            duration_ms=100,
            status="ok",
            exit_code=0,
            stdout_tail="",
            stderr_tail="",
            code_version="abc",
        )
        ldb.insert_job_run(
            con,
            job_id="ha_sync",
            started_at=(now - dt.timedelta(days=10)).isoformat(),
            finished_at=(now - dt.timedelta(days=10)).isoformat(),
            duration_ms=100,
            status="ok",
            exit_code=0,
            stdout_tail="",
            stderr_tail="",
            code_version="abc",
        )
        # daily job: 180d retention -> 200d old deleted, 60d old kept
        ldb.insert_job_run(
            con,
            job_id="luxpower_sim_pass1",
            started_at=(now - dt.timedelta(days=200)).isoformat(),
            finished_at=(now - dt.timedelta(days=200)).isoformat(),
            duration_ms=200,
            status="ok",
            exit_code=0,
            stdout_tail="",
            stderr_tail="",
            code_version="abc",
        )
        ldb.insert_job_run(
            con,
            job_id="luxpower_sim_pass1",
            started_at=(now - dt.timedelta(days=60)).isoformat(),
            finished_at=(now - dt.timedelta(days=60)).isoformat(),
            duration_ms=200,
            status="ok",
            exit_code=0,
            stdout_tail="",
            stderr_tail="",
            code_version="abc",
        )
        con.commit()

        deleted = ldb.prune_job_runs(con, {"ha_sync": 30, "luxpower_sim_pass1": 180}, now=now)
        assert deleted == 2
        remaining = list(con.execute("SELECT job_id, started_at FROM job_runs ORDER BY job_id"))
        assert len(remaining) == 2
        assert {r[0] for r in remaining} == {"ha_sync", "luxpower_sim_pass1"}
    finally:
        con.close()


# --------------------------------------------------------------------------- schedule & crontab


def test_schedule_manifest_and_crontab_are_valid_and_in_sync():
    from luxpower import job_runner as jr

    manifest = jr.load_schedule()
    assert manifest["timezone"] == "Europe/London"
    jobs = manifest["jobs"]
    assert len(jobs) == 14
    ids = [j["id"] for j in jobs]
    assert len(ids) == len(set(ids)), "job IDs must be unique"
    for job in jobs:
        assert "--execute" not in job.get("args", []), f"--execute forbidden in {job['id']}"
        assert (REPO_ROOT / job["script"]).is_file(), f"missing script for {job['id']}"
    watch = next(j for j in jobs if j["id"] == "watch")
    assert watch["enabled"] is True

    crontab_path = REPO_ROOT / "config" / "crontab"
    assert crontab_path.is_file()
    assert crontab_path.read_text(encoding="utf-8") == jr.render_crontab()


def test_schedule_rejects_execute_flag(tmp_path):
    from luxpower import job_runner as jr

    bad = tmp_path / "bad_schedule.json"
    bad.write_text(
        json.dumps(
            {
                "timezone": "Europe/London",
                "jobs": [
                    {
                        "id": "bad_pass",
                        "name": "Bad Pass",
                        "cron": "0 2 * * *",
                        "script": "bin/optimizer.py",
                        "args": ["PASS_1_MORNING", "--execute"],
                        "tier": 4,
                        "enabled": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="--execute"):
        jr.load_schedule(str(bad))


# --------------------------------------------------------------------------- job_runner execution


def _write_test_schedule(tmp_path: pathlib.Path, script_rel: str, **extra) -> pathlib.Path:
    job = {
        "id": "sample_job",
        "name": "Sample Job",
        "cron": "*/2 * * * *",
        "script": script_rel,
        "args": [],
        "tier": 2,
        "enabled": True,
        "timeout_s": 30,
        "silent_on_success": False,
        "retention_days": 30,
    }
    job.update(extra)
    sched = tmp_path / "schedule.json"
    sched.write_text(json.dumps({"timezone": "Europe/London", "jobs": [job]}), encoding="utf-8")
    return sched


def test_job_runner_executes_captures_output_records_db_and_log(tmp_path, monkeypatch):
    from luxpower import job_runner as jr

    db_file = tmp_path / "luxpower.db"
    con = ldb.connect(str(db_file))
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()

    log_file = tmp_path / "luxpower.log"
    monkeypatch.setenv("LUXPOWER_LOG", str(log_file))
    monkeypatch.setenv("LUXPOWER_GIT_SHA", "deadbee")

    script = tmp_path / "ok_script.py"
    script.write_text("import sys; print('hello stdout'); print('warn stderr', file=sys.stderr)\n", encoding="utf-8")
    sched = _write_test_schedule(tmp_path, str(script))

    rc = jr.run_job(
        "sample_job",
        schedule_path=str(sched),
        override_path=str(tmp_path / "missing_override.json"),
        db_path=str(db_file),
        locks_dir=str(tmp_path / "locks"),
        allow_external_scripts=True,
    )
    assert rc == 0

    rows = ldb.recent_job_runs(str(db_file), job_id="sample_job")
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "ok"
    assert row["exit_code"] == 0
    assert row["duration_ms"] >= 0
    assert "hello stdout" in row["stdout_tail"]
    assert "warn stderr" in row["stderr_tail"]
    assert row["code_version"] == "deadbee"

    log_lines = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(rec.get("event") == "job_run" and rec.get("job_id") == "sample_job" for rec in log_lines)


def test_job_runner_honours_jobs_override_and_fails_loud_on_corrupt_override(tmp_path, monkeypatch):
    from luxpower import job_runner as jr

    db_file = tmp_path / "luxpower.db"
    con = ldb.connect(str(db_file))
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()
    monkeypatch.setenv("LUXPOWER_LOG", str(tmp_path / "luxpower.log"))

    marker = tmp_path / "ran.txt"
    script = tmp_path / "touch.py"
    script.write_text(
        f"import pathlib; pathlib.Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n",
        encoding="utf-8",
    )
    sched = _write_test_schedule(tmp_path, str(script))
    override = tmp_path / "jobs_override.json"
    override.write_text(json.dumps({"disabled": ["sample_job"], "reason": "W000"}), encoding="utf-8")

    rc = jr.run_job(
        "sample_job",
        schedule_path=str(sched),
        override_path=str(override),
        db_path=str(db_file),
        locks_dir=str(tmp_path / "locks"),
        allow_external_scripts=True,
    )
    assert rc == 0
    assert not marker.exists(), "paused job must not execute"
    rows = ldb.recent_job_runs(str(db_file), job_id="sample_job")
    assert len(rows) == 1 and rows[0]["status"] == "skipped_paused" and rows[0]["exit_code"] is None

    # Corrupt override must fail loud (never silently run a possibly paused job)
    override.write_text("{not valid json", encoding="utf-8")
    rc_bad = jr.run_job(
        "sample_job",
        schedule_path=str(sched),
        override_path=str(override),
        db_path=str(db_file),
        locks_dir=str(tmp_path / "locks"),
        allow_external_scripts=True,
    )
    assert rc_bad != 0
    assert not marker.exists()


def test_job_runner_skips_overlapping_invocation_via_cross_process_lock(tmp_path, monkeypatch):
    from luxpower import job_runner as jr

    db_file = tmp_path / "luxpower.db"
    con = ldb.connect(str(db_file))
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()
    monkeypatch.setenv("LUXPOWER_LOG", str(tmp_path / "luxpower.log"))

    locks_dir = tmp_path / "locks"
    locks_dir.mkdir()
    lock_file = locks_dir / "sample_job.lock"
    ready_file = tmp_path / "lock_held.ready"

    # Hold the exact same cross-platform lock from a child subprocess
    holder_code = (
        "import pathlib, sys, time\n"
        f"sys.path.insert(0, {str(REPO_ROOT / 'src')!r})\n"
        "from luxpower.job_runner import try_job_lock\n"
        f"with try_job_lock({str(lock_file)!r}) as acquired:\n"
        "    assert acquired\n"
        f"    pathlib.Path({str(ready_file)!r}).write_text('ok', encoding='utf-8')\n"
        "    time.sleep(5)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", holder_code])
    try:
        deadline = time.monotonic() + 10.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready_file.exists(), "lock holder subprocess did not signal readiness"

        script = tmp_path / "noop.py"
        script.write_text("print('should not run')\n", encoding="utf-8")
        sched = _write_test_schedule(tmp_path, str(script))

        rc = jr.run_job(
            "sample_job",
            schedule_path=str(sched),
            override_path=str(tmp_path / "none.json"),
            db_path=str(db_file),
            locks_dir=str(locks_dir),
            allow_external_scripts=True,
        )
        assert rc == 0
        rows = ldb.recent_job_runs(str(db_file), job_id="sample_job")
        assert len(rows) == 1
        assert rows[0]["status"] == "skipped_locked"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_job_runner_records_nonzero_exit_and_timeout(tmp_path, monkeypatch):
    from luxpower import job_runner as jr

    db_file = tmp_path / "luxpower.db"
    con = ldb.connect(str(db_file))
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()
    monkeypatch.setenv("LUXPOWER_LOG", str(tmp_path / "luxpower.log"))

    fail_script = tmp_path / "fail.py"
    fail_script.write_text("import sys; print('boom', file=sys.stderr); sys.exit(3)\n", encoding="utf-8")
    sched_fail = _write_test_schedule(tmp_path, str(fail_script))

    rc = jr.run_job(
        "sample_job",
        schedule_path=str(sched_fail),
        override_path=str(tmp_path / "none.json"),
        db_path=str(db_file),
        locks_dir=str(tmp_path / "locks"),
        allow_external_scripts=True,
    )
    assert rc == 3
    rows = ldb.recent_job_runs(str(db_file), job_id="sample_job")
    assert rows[0]["status"] == "failed" and rows[0]["exit_code"] == 3
    assert "boom" in rows[0]["stderr_tail"]

    slow_script = tmp_path / "slow.py"
    slow_script.write_text("import time; time.sleep(5)\n", encoding="utf-8")
    sched_slow = _write_test_schedule(tmp_path, str(slow_script), timeout_s=0.2)
    rc_to = jr.run_job(
        "sample_job",
        schedule_path=str(sched_slow),
        override_path=str(tmp_path / "none.json"),
        db_path=str(db_file),
        locks_dir=str(tmp_path / "locks"),
        allow_external_scripts=True,
    )
    assert rc_to == 124
    rows = ldb.recent_job_runs(str(db_file), job_id="sample_job")
    assert rows[0]["status"] == "timeout"


# --------------------------------------------------------------------------- monitors with jobs_override.json


def test_trial_heartbeat_and_preflight_detect_paused_jobs_from_jobs_override(tmp_path, monkeypatch):
    from luxpower import preflight as pf
    from luxpower import trial_heartbeat as hb

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    override = config_dir / "jobs_override.json"
    override.write_text(
        json.dumps({"disabled": ["luxpower_sim_pass1", "watch"], "reason": "W000"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("LUXPOWER_CONFIG_DIR", str(config_dir))

    paused, err = hb.paused_optimizer_jobs(cfg.schedule_file())
    assert err is None
    assert any("pass 1" in name.lower() or "luxpower_sim_pass1" in name.lower() for name in paused)

    # Preflight collect reads schedule.json + jobs_override.json and flags paused Pass 1
    db_file = tmp_path / "pf.db"
    con = ldb.connect(str(db_file))
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()
    state = pf.collect(db_path=str(db_file), log_path=str(tmp_path / "no.log"), env={})
    jobs_by_id = {j["id"]: j for j in state["jobs"]}
    assert jobs_by_id["luxpower_sim_pass1"]["state"] == "paused"
    assert jobs_by_id["luxpower_sim_pass2"]["state"] == "scheduled"
    assert jobs_by_id["watch"]["state"] == "paused"
    check_jobs = {c.key: c for c in pf.evaluate(state, "2026-11-29T09:00:00+00:00").checks}["jobs"]
    assert check_jobs.status == "FAIL"
    assert "luxpower_sim_pass1" in check_jobs.detail or "Pass 1" in check_jobs.detail


@pytest.mark.parametrize(
    "label,local_date,probe_utc,shadow_utc,review_utc",
    [
        # BST summer (+01:00): 00:10 BST == 23:10 UTC previous UTC day
        (
            "bst_summer",
            (2026, 7, 15),
            "2026-07-14T23:10:05+00:00",
            "2026-07-15T08:00:05+00:00",
            "2026-07-15T08:20:05+00:00",
        ),
        # GMT winter (+00:00): 00:10 GMT == 00:10 UTC same day
        (
            "gmt_winter",
            (2026, 1, 15),
            "2026-01-15T00:10:05+00:00",
            "2026-01-15T09:00:05+00:00",
            "2026-01-15T09:20:05+00:00",
        ),
        # Spring forward (2026-03-29): 00:10 is GMT (00:10 UTC), 09:00/09:20 are BST (08:00/08:20 UTC)
        (
            "spring_forward",
            (2026, 3, 29),
            "2026-03-29T00:10:05+00:00",
            "2026-03-29T08:00:05+00:00",
            "2026-03-29T08:20:05+00:00",
        ),
        # Fall back (2026-10-25): 00:10 is BST (23:10 UTC Oct 24), 09:00/09:20 are GMT (09:00/09:20 UTC)
        (
            "fall_back",
            (2026, 10, 25),
            "2026-10-24T23:10:05+00:00",
            "2026-10-25T09:00:05+00:00",
            "2026-10-25T09:20:05+00:00",
        ),
    ],
)
def test_verify_daily_catchup_handles_bst_and_gmt_transitions(
    tmp_path, monkeypatch, label, local_date, probe_utc, shadow_utc, review_utc
):
    from luxpower import verify_daily_catchup as vdc

    db_file = tmp_path / f"{label}.db"
    con = ldb.connect(str(db_file))
    try:
        ldb.ensure_schema(con)
        for job_id, utc_ts in (
            ("forecast_plane_probe", probe_utc),
            ("shadow_forecast", shadow_utc),
            ("forecast_daily_review", review_utc),
        ):
            ldb.insert_job_run(
                con,
                job_id=job_id,
                started_at=utc_ts,
                finished_at=utc_ts,
                duration_ms=500,
                status="ok",
                exit_code=0,
                stdout_tail="ok",
                stderr_tail="",
                code_version="abc",
            )
        con.commit()
    finally:
        con.close()

    monkeypatch.setattr(vdc, "DB", str(db_file))
    now = dt.datetime(*local_date, 10, 0, tzinfo=TZ)
    problems: list[str] = []
    vdc.check_jobs(now, problems)
    vdc.check_output_today(now, problems)
    assert problems == [], f"{label} transition failed: {problems}"


def test_job_runner_silent_on_success_truncation_override_precedence_and_cli(tmp_path, monkeypatch, capsys):
    from luxpower import job_runner as jr

    db_file = tmp_path / "cli.db"
    con = ldb.connect(str(db_file))
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()
    monkeypatch.setenv("LUXPOWER_LOG", str(tmp_path / "luxpower.log"))

    # 1. silent_on_success suppresses stdout on exit 0 and truncates > MAX_OUTPUT_CHARS in DB
    big_script = tmp_path / "big.py"
    big_script.write_text("print('A' * 20000 + 'TAIL_MARKER')\n", encoding="utf-8")
    sched = _write_test_schedule(tmp_path, str(big_script), silent_on_success=True)

    rc = jr.run_job(
        "sample_job",
        schedule_path=str(sched),
        override_path=str(tmp_path / "none.json"),
        db_path=str(db_file),
        locks_dir=str(tmp_path / "locks"),
        allow_external_scripts=True,
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out == "", "silent_on_success must keep stdout quiet on exit 0"
    row = ldb.recent_job_runs(str(db_file), job_id="sample_job")[0]
    assert len(row["stdout_tail"]) == jr.MAX_OUTPUT_CHARS
    assert row["stdout_tail"].endswith("TAIL_MARKER\n")

    # 2. Override conflict precedence: disabled beats enabled
    override = tmp_path / "conflict.json"
    override.write_text(
        json.dumps({"disabled": ["sample_job"], "enabled": ["sample_job"], "reason": "pause wins"}),
        encoding="utf-8",
    )
    eff = jr.effective_jobs(str(sched), str(override))
    assert eff[0]["enabled"] is False and eff[0]["state"] == "paused"

    # 3. Scheduled --prune is wired on verify_daily_catchup in config/crontab
    crontab_text = jr.render_crontab()
    assert "python3 bin/job_runner.py --prune verify_daily_catchup\n" in crontab_text

    # 4. CLI flags: --render-crontab, --check-crontab (ok + missing), --list, --prune
    assert jr.main(["--render-crontab"]) == 0
    assert "bin/job_runner.py ha_sync" in capsys.readouterr().out
    assert jr.main(["--check-crontab"]) == 0
    assert jr.main(["--check-crontab", str(tmp_path / "missing.crontab")]) == 1
    assert jr.main(["--list", "--override", str(tmp_path / "none.json")]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed) == 14
    assert jr.main(["--prune", "--db", str(db_file)]) == 0
    assert "pruned" in capsys.readouterr().out


def test_job_runner_active_locks_and_sigterm_records_failed_143(tmp_path, monkeypatch):
    import signal

    from luxpower import alerts as _alerts
    from luxpower import job_runner as jr

    db_file = tmp_path / "luxpower.db"
    con = ldb.connect(str(db_file))
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()

    locks_dir = tmp_path / "locks"
    locks_dir.mkdir()
    alerts_file = tmp_path / "alerts.jsonl"
    status_file = tmp_path / "status.json"
    ready_file = tmp_path / "child.ready"

    # 1. Cross-platform active_job_locks() detects a held lock and clears on release
    assert jr.active_job_locks(str(locks_dir)) == []
    lock_path = locks_dir / "pass_probe.lock"
    with jr.try_job_lock(str(lock_path)) as acquired:
        assert acquired is True
        # From the same process, POSIX flock allows re-locking only on a separate fd? No:
        # separate open() fd on POSIX flock blocks! (And Windows msvcrt blocks on separate fd too.)
        assert jr.active_job_locks(str(locks_dir)) == ["pass_probe"]
    assert jr.active_job_locks(str(locks_dir)) == []

    if sys.platform == "win32":
        return

    # 2. POSIX end-to-end: SIGTERM sent to in-flight job_runner records job_runs (143) + alert + releases lock
    child_script = tmp_path / "slow_pass.py"
    child_script.write_text(
        "import pathlib, signal, sys, time\n"
        "def _stop(*_a):\n"
        "    time.sleep(0.2)\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, _stop)\n"
        f"pathlib.Path({str(ready_file)!r}).write_text('ready', encoding='utf-8')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    sched_file = tmp_path / "schedule.json"
    sched_file.write_text(
        json.dumps(
            {
                "timezone": "Europe/London",
                "jobs": [
                    {
                        "id": "slow_pass",
                        "name": "Slow Pass",
                        "cron": "0 2 * * *",
                        "script": str(child_script),
                        "args": [],
                        "tier": 4,
                        "enabled": True,
                        "timeout_s": 60,
                        "silent_on_success": False,
                        "alert_on_stdout": False,
                        "retention_days": 180,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    driver = (
        "import sys\n"
        f"sys.path.insert(0, {str(REPO_ROOT / 'src')!r})\n"
        "from luxpower import job_runner as jr\n"
        f"rc = jr.run_job('slow_pass', schedule_path={str(sched_file)!r}, "
        f"override_path={str(tmp_path / 'none.json')!r}, db_path={str(db_file)!r}, "
        f"locks_dir={str(locks_dir)!r}, allow_external_scripts=True)\n"
        "raise SystemExit(rc)\n"
    )
    env = os.environ.copy()
    env["LUXPOWER_DB"] = str(db_file)
    env["LUXPOWER_DATA_DIR"] = str(tmp_path)
    env["LUXPOWER_ALERTS_FILE"] = str(alerts_file)
    env["LUXPOWER_STATUS_FILE"] = str(status_file)
    env["LUXPOWER_LOG"] = str(tmp_path / "luxpower.log")
    env.pop("LUXPOWER_HA_NOTIFY_SERVICE", None)
    env.pop("LUXPOWER_ALERT_WEBHOOK_URL", None)

    proc = subprocess.Popen(
        [sys.executable, "-c", driver],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        deadline = time.monotonic() + 5.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready_file.exists(), "child job never started"
        assert jr.active_job_locks(str(locks_dir)) == ["slow_pass"]

        # Send double SIGTERM to verify one-shot handler never aborts DB/alert persistence
        proc.send_signal(signal.SIGTERM)
        time.sleep(0.05)
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=8.0)
        assert rc == 143
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()

    assert jr.active_job_locks(str(locks_dir)) == []
    runs = ldb.recent_job_runs(str(db_file), job_id="slow_pass", limit=5)
    assert len(runs) == 1
    assert runs[0]["status"] == "failed"
    assert runs[0]["exit_code"] == 143
    assert "SIGTERM" in (runs[0]["stderr_tail"] or "")

    monkeypatch.setenv("LUXPOWER_ALERTS_FILE", str(alerts_file))
    alerts = _alerts.read_alerts(path=str(alerts_file), limit=10)
    assert any(a.get("job_id") == "slow_pass" and a.get("exit_code") == 143 for a in alerts)
    assert status_file.is_file()
    status_data = json.loads(status_file.read_text(encoding="utf-8"))
    assert status_data["jobs"]["slow_pass"]["status"] == "failed"
    assert status_data["jobs"]["slow_pass"]["exit_code"] == 143


# --- Issue #17: Comprehensive job_runner coverage hardening ----------------------


def test_schedule_and_override_validation_errors(tmp_path):
    from luxpower import job_runner as jr

    # _validate_cron, _validate_args, _require_bool, _utc_now
    with pytest.raises(ValueError, match="invalid 5-field cron"):
        jr._validate_cron("bad cron", "j1")
    assert jr._validate_args(None, "j1") == []
    with pytest.raises(ValueError, match="list of strings"):
        jr._validate_args("not-a-list", "j1")
    with pytest.raises(ValueError, match="must be a boolean"):
        jr._require_bool({"enabled": "yes"}, "enabled", True, "j1")
    naive = dt.datetime(2026, 12, 9, 10, 0, 0)
    assert jr._utc_now(naive) == naive.replace(tzinfo=dt.UTC)
    assert jr._utc_now(dt.datetime(2026, 12, 9, 10, 0, 0, tzinfo=TZ)).tzinfo == dt.UTC

    # load_schedule malformed payloads
    def _write_sched(obj) -> str:
        p = tmp_path / "sched.json"
        p.write_text(json.dumps(obj), encoding="utf-8")
        return str(p)

    with pytest.raises(ValueError, match="must be a JSON object"):
        jr.load_schedule(_write_sched(["not-dict"]))
    with pytest.raises(ValueError, match="must declare timezone"):
        jr.load_schedule(_write_sched({"jobs": []}))
    with pytest.raises(ValueError, match="unknown timezone"):
        jr.load_schedule(_write_sched({"timezone": "Mars/Olympus", "jobs": []}))
    with pytest.raises(ValueError, match="non-empty jobs list"):
        jr.load_schedule(_write_sched({"timezone": "Europe/London", "jobs": []}))
    with pytest.raises(ValueError, match="non-object job entry"):
        jr.load_schedule(_write_sched({"timezone": "Europe/London", "jobs": ["bad"]}))
    with pytest.raises(ValueError, match="invalid job id"):
        jr.load_schedule(_write_sched({"timezone": "Europe/London", "jobs": [{"id": "BAD-ID"}]}))
    with pytest.raises(ValueError, match="duplicate job id"):
        jr.load_schedule(
            _write_sched(
                {
                    "timezone": "Europe/London",
                    "jobs": [
                        {"id": "j1", "cron": "0 * * * *", "script": "bin/watch.py"},
                        {"id": "j1", "cron": "0 * * * *", "script": "bin/watch.py"},
                    ],
                }
            )
        )
    with pytest.raises(ValueError, match="missing script"):
        jr.load_schedule(
            _write_sched(
                {
                    "timezone": "Europe/London",
                    "jobs": [{"id": "j1", "cron": "0 * * * *", "script": ""}],
                }
            )
        )
    with pytest.raises(ValueError, match="timeout_s must be positive"):
        jr.load_schedule(
            _write_sched(
                {
                    "timezone": "Europe/London",
                    "jobs": [{"id": "j1", "cron": "0 * * * *", "script": "bin/watch.py", "timeout_s": 0}],
                }
            )
        )
    with pytest.raises(ValueError, match="retention_days must be positive"):
        jr.load_schedule(
            _write_sched(
                {
                    "timezone": "Europe/London",
                    "jobs": [{"id": "j1", "cron": "0 * * * *", "script": "bin/watch.py", "retention_days": 0}],
                }
            )
        )

    # load_jobs_override malformed payloads + forced enabled override
    ov = tmp_path / "ov.json"
    ov.write_text(json.dumps(["bad"]), encoding="utf-8")
    with pytest.raises(ValueError, match="must be a JSON object"):
        jr.load_jobs_override(str(ov))
    ov.write_text(json.dumps({"disabled": "j1"}), encoding="utf-8")
    with pytest.raises(ValueError, match="'disabled' must be a list"):
        jr.load_jobs_override(str(ov))
    ov.write_text(json.dumps({"enabled": [123]}), encoding="utf-8")
    with pytest.raises(ValueError, match="'enabled' must be a list"):
        jr.load_jobs_override(str(ov))

    # effective_jobs forced-enabled path
    sched_ok = _write_sched(
        {
            "timezone": "Europe/London",
            "jobs": [{"id": "j1", "cron": "0 * * * *", "script": "bin/watch.py", "enabled": False}],
        }
    )
    ov.write_text(json.dumps({"enabled": ["j1"]}), encoding="utf-8")
    eff = jr.effective_jobs(sched_ok, str(ov))
    assert eff[0]["enabled"] is True and eff[0]["state"] == "scheduled"


def test_resolve_script_locks_classify_and_store_error_paths(tmp_path, monkeypatch, capsys):
    from luxpower import job_runner as jr

    # _resolve_script security & existence checks
    with pytest.raises(ValueError, match="must be repo-relative"):
        jr._resolve_script(str(tmp_path / "ext.py"), allow_external=False)
    with pytest.raises(ValueError, match="escapes repo root"):
        jr._resolve_script("../outside.py", allow_external=False)
    with pytest.raises(FileNotFoundError, match="not found"):
        jr._resolve_script("bin/does_not_exist_12345.py", allow_external=False)

    # _classify_stdout_severity warning fallback
    assert jr._classify_stdout_severity("some unexpected generic output") == "WARNING"
    assert jr._classify_stdout_severity("known fault cleared") == "INFO"

    # active_job_locks non-file entry & OSError resilience
    locks = tmp_path / "locks"
    locks.mkdir()
    (locks / "subdir.lock").mkdir()
    assert jr.active_job_locks(str(locks)) == []

    # _persist_and_log tolerates DB write errors
    monkeypatch.setattr(ldb, "record_job_run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db locked")))
    jr._persist_and_log(
        db_path=str(tmp_path / "x.db"),
        job_id="j1",
        started_at="2026-12-09T00:00:00+00:00",
        finished_at="2026-12-09T00:00:01+00:00",
        duration_ms=100,
        status="ok",
        exit_code=0,
        stdout_tail="",
        stderr_tail="",
        code_ver="abc",
        level="INFO",
    )
    assert "failed to record job_runs row" in capsys.readouterr().err


def test_run_job_config_error_unknown_script_error_prune_and_lock_error(tmp_path, monkeypatch, capsys):
    from luxpower import alerts as _alerts
    from luxpower import job_runner as jr

    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LUXPOWER_ALERTS_FILE", str(tmp_path / "alerts.jsonl"))
    monkeypatch.setenv("LUXPOWER_STATUS_FILE", str(tmp_path / "status.json"))

    # 1. Config error + status snapshot write error (does not mask return 2)
    bad_sched = tmp_path / "bad_sched.json"
    bad_sched.write_text("{not-json", encoding="utf-8")
    monkeypatch.setattr(_alerts, "write_status_snapshot", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("snap")))
    assert jr.run_job("j1", schedule_path=str(bad_sched), db_path=str(tmp_path / "db.sqlite")) == 2
    assert "configuration error" in capsys.readouterr().err
    monkeypatch.undo()

    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LUXPOWER_ALERTS_FILE", str(tmp_path / "alerts.jsonl"))
    monkeypatch.setenv("LUXPOWER_STATUS_FILE", str(tmp_path / "status.json"))

    db_file = tmp_path / "luxpower.db"
    con = ldb.connect(str(db_file))
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()

    # 2. Unknown job ID
    good_script = tmp_path / "ok_job.py"
    good_script.write_text("import sys; sys.stdout.write('hello_no_newline')\n", encoding="utf-8")
    sched = tmp_path / "sched.json"
    sched.write_text(
        json.dumps(
            {
                "timezone": "Europe/London",
                "jobs": [
                    {"id": "missing_script", "cron": "0 * * * *", "script": "bin/missing_xyz.py"},
                    {
                        "id": "ok_job",
                        "cron": "0 * * * *",
                        "script": str(good_script),
                        "silent_on_success": False,
                        "prune": True,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    assert jr.run_job("nope", schedule_path=str(sched), db_path=str(db_file)) == 2
    assert "unknown job id" in capsys.readouterr().err

    # 3. Missing script error recorded as failed + exit 2
    assert (
        jr.run_job("missing_script", schedule_path=str(sched), db_path=str(db_file), locks_dir=str(tmp_path / "locks"))
        == 2
    )
    assert "script error" in capsys.readouterr().err

    # 4. Run job with stdout without trailing newline + prune path + prune error resilience
    assert (
        jr.run_job(
            "ok_job",
            schedule_path=str(sched),
            db_path=str(db_file),
            locks_dir=str(tmp_path / "locks"),
            allow_external_scripts=True,
        )
        == 0
    )
    assert capsys.readouterr().out == "hello_no_newline\n"

    monkeypatch.setattr(ldb, "prune_job_runs", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("prune boom")))
    assert (
        jr.run_job(
            "ok_job",
            schedule_path=str(sched),
            db_path=str(db_file),
            locks_dir=str(tmp_path / "locks"),
            allow_external_scripts=True,
            prune=True,
        )
        == 0
    )
    assert "prune error" in capsys.readouterr().err

    # 5. Lock acquisition OSError -> exit 2
    @contextlib.contextmanager
    def _broken_lock(_path):
        raise OSError("permission denied")
        yield False

    monkeypatch.setattr(jr, "try_job_lock", _broken_lock)
    assert jr.run_job("ok_job", schedule_path=str(sched), db_path=str(db_file)) == 2
    assert "lock error" in capsys.readouterr().err


def test_job_runner_main_cli_modes(tmp_path, capsys):
    from luxpower import job_runner as jr

    sched = tmp_path / "sched.json"
    sched.write_text(
        json.dumps(
            {
                "timezone": "Europe/London",
                "jobs": [{"id": "j1", "cron": "0 * * * *", "script": "bin/watch.py"}],
            }
        ),
        encoding="utf-8",
    )

    # --check-crontab out-of-sync and missing
    bad_tab = tmp_path / "bad.cron"
    bad_tab.write_text("# stale\n", encoding="utf-8")
    assert jr.main(["--schedule", str(sched), "--check-crontab", str(bad_tab)]) == 1
    assert "out of sync" in capsys.readouterr().err

    # --prune without job_id: missing DB, v5 DB, and valid v6 DB
    missing_db = tmp_path / "absent.db"
    assert jr.main(["--schedule", str(sched), "--db", str(missing_db), "--prune"]) == 2
    assert "no store" in capsys.readouterr().err

    v5_db = tmp_path / "v5.db"
    _make_v5_db(v5_db)
    assert jr.main(["--schedule", str(sched), "--db", str(v5_db), "--prune"]) == 2
    assert "below schema v6" in capsys.readouterr().err

    v6_db = tmp_path / "v6.db"
    con = ldb.connect(str(v6_db))
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()
    assert jr.main(["--schedule", str(sched), "--db", str(v6_db), "--prune"]) == 0
    assert "pruned" in capsys.readouterr().out

    # No args -> argparse SystemExit(2)
    with pytest.raises(SystemExit) as excinfo:
        jr.main([])
    assert excinfo.value.code == 2


def test_job_runner_inprocess_sigterm_drain_and_msvcrt_lock_fallback(tmp_path, monkeypatch):
    import errno
    import signal

    from luxpower import job_runner as jr

    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LUXPOWER_ALERTS_FILE", str(tmp_path / "alerts.jsonl"))
    monkeypatch.setenv("LUXPOWER_STATUS_FILE", str(tmp_path / "status.json"))

    # 1. Exercise Windows msvcrt fallback branch deterministically via fake msvcrt
    class _FakeMsvcrt:
        LK_NBLCK = 1
        LK_UNLCK = 2

        def __init__(self, busy: bool = False) -> None:
            self.busy = busy
            self.calls: list[int] = []

        def locking(self, _fd: int, mode: int, _nbytes: int) -> None:
            self.calls.append(mode)
            if self.busy and mode == self.LK_NBLCK:
                raise OSError(errno.EACCES, "locked")

    locks_dir = tmp_path / "winlocks"
    lock_file = locks_dir / "ha_sync.lock"
    fake_free = _FakeMsvcrt(busy=False)
    monkeypatch.setattr(jr, "fcntl", None)
    monkeypatch.setattr(jr, "msvcrt", fake_free)
    with jr.try_job_lock(str(lock_file)) as got:
        assert got is True
    assert fake_free.calls == [1, 2]
    assert jr.active_job_locks(str(locks_dir)) == []

    fake_busy = _FakeMsvcrt(busy=True)
    monkeypatch.setattr(jr, "msvcrt", fake_busy)
    with jr.try_job_lock(str(lock_file)) as got:
        assert got is False
    assert jr.active_job_locks(str(locks_dir)) == ["ha_sync"]

    # Fallback when both fcntl and msvcrt are None
    monkeypatch.setattr(jr, "msvcrt", None)
    with jr.try_job_lock(str(lock_file)) as got:
        assert got is True
    monkeypatch.undo()

    # 2. Exercise in-process SIGTERM handler + _drain_stopped_child (grace -> kill -> TimeoutExpired)
    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LUXPOWER_ALERTS_FILE", str(tmp_path / "alerts.jsonl"))
    monkeypatch.setenv("LUXPOWER_STATUS_FILE", str(tmp_path / "status.json"))
    monkeypatch.setenv("LUXPOWER_GIT_SHA", "testsha")

    db_file = tmp_path / "luxpower.db"
    con = ldb.connect(str(db_file))
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()

    script = tmp_path / "stub.py"
    script.write_text("pass\n", encoding="utf-8")
    sched = tmp_path / "sched.json"
    sched.write_text(
        json.dumps(
            {
                "timezone": "Europe/London",
                "jobs": [{"id": "j_sig", "cron": "0 * * * *", "script": str(script), "timeout_s": 5}],
            }
        ),
        encoding="utf-8",
    )

    captured_handler: dict[str, object] = {}
    orig_signal = jr.signal.signal

    def _spy_signal(sig, handler):
        if sig == signal.SIGTERM and callable(handler):
            captured_handler["fn"] = handler
        return orig_signal(sig, handler)

    class _FakeChild:
        stdout = None
        stderr = None
        returncode = -15

        def __init__(self) -> None:
            self._calls = 0
            self.alive = True

        def poll(self):
            return None if self.alive else self.returncode

        def terminate(self):
            pass

        def kill(self):
            self.alive = False

        def wait(self, timeout=None):
            self.alive = False
            return self.returncode

        def communicate(self, timeout=None):
            self._calls += 1
            if self._calls == 1:
                fn = captured_handler["fn"]
                assert callable(fn)
                fn(signal.SIGTERM, None)
            if self._calls == 2:
                raise subprocess.TimeoutExpired(cmd="stub", timeout=3.0)
            raise subprocess.TimeoutExpired(cmd="stub", timeout=5.0, output=b"partial-out", stderr=b"partial-err")

    monkeypatch.setattr(jr.signal, "signal", _spy_signal)
    monkeypatch.setattr(jr.subprocess, "Popen", lambda *a, **k: _FakeChild())
    rc = jr.run_job(
        "j_sig",
        schedule_path=str(sched),
        db_path=str(db_file),
        locks_dir=str(tmp_path / "locks2"),
        allow_external_scripts=True,
    )
    assert rc == 128 + int(signal.SIGTERM)


def test_persist_and_log_surfaces_skipped_job_runs_write(tmp_path, monkeypatch):
    """#61: when record_job_run returns None, emit WARNING job_run_not_recorded and recorded=False."""
    from luxpower import job_runner as jr

    events: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(jr.lpc, "log_event", lambda lvl, ev, **f: events.append((lvl, ev, f)))

    absent_db = str(tmp_path / "missing.db")
    jr._persist_and_log(
        db_path=absent_db,
        job_id="ha_sync",
        started_at="2026-11-20T10:00:00+00:00",
        finished_at="2026-11-20T10:00:01+00:00",
        duration_ms=1000,
        status="ok",
        exit_code=0,
        stdout_tail="",
        stderr_tail="",
        code_ver="abc1234",
        level="INFO",
    )
    assert any(
        lvl == "WARNING" and ev == "job_run_not_recorded" and f.get("job_id") == "ha_sync" for lvl, ev, f in events
    ), events
    job_run_events = [f for _, ev, f in events if ev == "job_run"]
    assert len(job_run_events) == 1
    assert job_run_events[0]["status"] == "ok"
    assert job_run_events[0]["recorded"] is False

    # When DB is present and migrated, recorded=True and no warning emitted.
    events.clear()
    valid_db = tmp_path / "valid.db"
    con = ldb.connect(str(valid_db))
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()

    jr._persist_and_log(
        db_path=str(valid_db),
        job_id="ha_sync",
        started_at="2026-11-20T10:02:00+00:00",
        finished_at="2026-11-20T10:02:01+00:00",
        duration_ms=1000,
        status="ok",
        exit_code=0,
        stdout_tail="",
        stderr_tail="",
        code_ver="abc1234",
        level="INFO",
    )
    assert not any(ev == "job_run_not_recorded" for _, ev, _ in events)
    job_run_events_ok = [f for _, ev, f in events if ev == "job_run"]
    assert len(job_run_events_ok) == 1
    assert job_run_events_ok[0]["recorded"] is True


# --- Wave 4B: #103 (CRON_TZ), #106 (SIGTERM during bookkeeping), #107 (killpg) --


def test_render_crontab_emits_cron_tz_directive_and_check_crontab_works_without_tz_env(monkeypatch):
    """#103: render_crontab emits CRON_TZ=<tz> and --check-crontab works with TZ unset."""
    from luxpower import job_runner as jr

    monkeypatch.delenv("TZ", raising=False)
    rendered = jr.render_crontab()
    assert "CRON_TZ=Europe/London\n" in rendered
    assert jr.main(["--check-crontab"]) == 0


def test_sigterm_during_bookkeeping_preserves_completed_exit_code_and_job_run_row(tmp_path, monkeypatch):
    """#106: SIGTERM arriving after proc.communicate() must not abort persistence or overwrite exit 0."""
    if sys.platform == "win32":
        pytest.skip("POSIX SIGTERM test")

    import signal

    from luxpower import db as ldb
    from luxpower import job_runner as jr

    db_file = tmp_path / "bookkeep.db"
    con = ldb.connect(str(db_file))
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()

    fast_script = tmp_path / "fast_ok.py"
    fast_script.write_text("print('all good')\n", encoding="utf-8")
    sched_file = tmp_path / "schedule.json"
    sched_file.write_text(
        json.dumps(
            {
                "timezone": "Europe/London",
                "jobs": [
                    {
                        "id": "fast_ok",
                        "name": "Fast OK",
                        "cron": "0 2 * * *",
                        "script": str(fast_script),
                        "args": [],
                        "tier": 4,
                        "enabled": True,
                        "timeout_s": 30,
                        "silent_on_success": True,
                        "alert_on_stdout": False,
                        "retention_days": 180,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    real_persist = jr._persist_and_log
    sent_sigterm = {"done": False}

    def _persist_with_sigterm(**kwargs):
        if not sent_sigterm["done"]:
            sent_sigterm["done"] = True
            os.kill(os.getpid(), signal.SIGTERM)
        return real_persist(**kwargs)

    monkeypatch.setattr(jr, "_persist_and_log", _persist_with_sigterm)
    monkeypatch.setenv("LUXPOWER_DB", str(db_file))
    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LUXPOWER_STATUS_FILE", str(tmp_path / "status.json"))
    monkeypatch.setenv("LUXPOWER_ALERTS_FILE", str(tmp_path / "alerts.jsonl"))
    monkeypatch.setenv("LUXPOWER_LOG", str(tmp_path / "luxpower.log"))

    rc = jr.run_job(
        "fast_ok",
        schedule_path=str(sched_file),
        override_path=str(tmp_path / "none.json"),
        db_path=str(db_file),
        locks_dir=str(tmp_path / "locks"),
        allow_external_scripts=True,
    )
    assert sent_sigterm["done"] is True
    assert rc == 0, f"completed child exit_code must be preserved, got {rc}"
    runs = ldb.recent_job_runs(str(db_file), job_id="fast_ok", limit=5)
    assert len(runs) == 1
    assert runs[0]["status"] == "ok"
    assert runs[0]["exit_code"] == 0


def test_timeout_kills_entire_process_group_leaving_no_orphan_grandchild(tmp_path, monkeypatch):
    """#107: timed-out job kills its entire POSIX process group so grandchildren do not survive."""
    if sys.platform == "win32":
        pytest.skip("POSIX process group test")

    import signal

    from luxpower import db as ldb
    from luxpower import job_runner as jr

    db_file = tmp_path / "pgkill.db"
    con = ldb.connect(str(db_file))
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()

    pid_file = tmp_path / "grandchild.pid"
    spawner = tmp_path / "spawn_orphan.py"
    spawner.write_text(
        "import pathlib, subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    sched_file = tmp_path / "schedule.json"
    sched_file.write_text(
        json.dumps(
            {
                "timezone": "Europe/London",
                "jobs": [
                    {
                        "id": "spawn_orphan",
                        "name": "Spawn Orphan",
                        "cron": "0 2 * * *",
                        "script": str(spawner),
                        "args": [],
                        "tier": 4,
                        "enabled": True,
                        "timeout_s": 1,
                        "silent_on_success": True,
                        "alert_on_stdout": False,
                        "retention_days": 180,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("LUXPOWER_DB", str(db_file))
    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LUXPOWER_STATUS_FILE", str(tmp_path / "status.json"))
    monkeypatch.setenv("LUXPOWER_ALERTS_FILE", str(tmp_path / "alerts.jsonl"))
    monkeypatch.setenv("LUXPOWER_LOG", str(tmp_path / "luxpower.log"))

    rc = jr.run_job(
        "spawn_orphan",
        schedule_path=str(sched_file),
        override_path=str(tmp_path / "none.json"),
        db_path=str(db_file),
        locks_dir=str(tmp_path / "locks"),
        allow_external_scripts=True,
    )
    assert rc == 124
    assert pid_file.is_file(), "grandchild never started before timeout"
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    # Give kernel a brief moment to reap the killed grandchild.
    alive = True
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild_pid, 0)
        except ProcessLookupError:
            alive = False
            break
        time.sleep(0.05)
    if alive:
        with contextlib.suppress(OSError):
            os.kill(grandchild_pid, signal.SIGKILL)
    assert not alive, f"grandchild PID {grandchild_pid} survived job timeout!"


@pytest.mark.parametrize("bad_timeout", [float("nan"), float("inf"), float("-inf")])
def test_load_schedule_rejects_non_finite_timeout(tmp_path, bad_timeout):
    """#183: job_runner must reject non-finite timeout_s values."""
    sched = tmp_path / "schedule.json"
    sched.write_text(
        json.dumps(
            {
                "timezone": "Europe/London",
                "jobs": [
                    {
                        "id": "j1",
                        "cron": "0 * * * *",
                        "script": "bin/watch.py",
                        "timeout_s": bad_timeout,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    from luxpower import job_runner as jr

    with pytest.raises(ValueError, match="finite|positive"):
        jr.load_schedule(str(sched))
