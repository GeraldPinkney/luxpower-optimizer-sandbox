"""#238 gate: trial restart preflight, read-only and machine-decided.

`docs/return-to-service.md` already carries the seven stages and the "what you must see"
lines; what it has never had is anything that *checks* them. This module turns those lines
into a verdict. Written before the code, red at base.

Design under test — two layers, so every rule is decidable without a live store:

    collect(db_path, log_path, cron_path, env) -> state dict      (I/O only, never writes)
    evaluate(state, now) -> Report                                 (pure)

`Report` carries `.checks` (key, status in OK/WARN/FAIL, detail), `.ok`, `.render()`.
Check keys, in order: store, epoch, epoch_rows, sync, liveness, fault, estimator, counting,
jobs. The WARN rule agreed with the owner: `epoch_rows` is WARN while no operating day has
closed since `starts_on`, FAIL once one has closed with no stamped row.
"""

import json
import os

from luxpower import db as ldb
from luxpower import preflight as pf

NEW_EPOCH = "hanchu-2-2026-11"
NOW = "2026-11-29T09:00:00+00:00"


# --------------------------------------------------------------------------- state helpers


def good_state(**over):
    """A state in which every check should pass. Override one key to break one check."""
    state = {
        "db_present": True,
        "user_version": ldb.SCHEMA_VERSION,
        "views": {"v_trial_csv", "v_trial_grading", "v_optimizer_history_csv"},
        "epochs": [{"epoch": NEW_EPOCH, "starts_on": "2026-11-28", "ends_on": None}],
        "env_epoch": NEW_EPOCH,
        "trial_rows": [
            {
                "operating_day": "2026-11-28",
                "bank_epoch": NEW_EPOCH,
                "data_quality": "MEASURED",
                "forecast_parser_version": "3",
                "grading_version": 2,
                "soc_err_pts": 1.4,
                "expected_export_effective_kwh": 2.67,
                "export_err_effective_pct": 4.1,
                "notes": "",
            }
        ],
        "history_rows": [{"bank_epoch": NEW_EPOCH, "forced_discharge_reserve_soc": 70.0}],
        "sync": {
            "last_good_at": "2026-11-29T08:58:00+00:00",
            "consecutive_rejections": 0,
            "last_reason": None,
            "alert_sent": 0,
        },
        "soc_series": [
            {"ts": f"2026-11-29T{h:02d}:00:00+00:00", "soc": 40 + (h % 5), "power_w": 300 if 8 <= h < 16 else -200}
            for h in range(24)
        ],
        "power_series": {"max_abs_w": 900.0},
        "jobs": [
            {"id": "142cc16d", "script": "bin/ha_sync.py", "state": "scheduled"},
            {"id": "f225fc4f", "script": "bin/trial_heartbeat.py", "state": "scheduled"},
            {"id": "3b853160", "script": "luxpower_sim_pass1.sh", "state": "scheduled"},
            {"id": "cad8602a", "script": "luxpower_sim_pass2.sh", "state": "scheduled"},
            {"id": "63a580a1", "script": "luxpower_trial_log.sh", "state": "scheduled"},
            {"id": "6ae0822d", "script": "bin/watch.py", "state": "paused"},
            {"id": "ed610900", "script": None, "state": "scheduled", "name": "RESUME LuxPower active-event alert"},
        ],
        "backup_age_h": 3.0,
        "gate": {"ok": 1, "considered": 1, "detail": ["2026-11-28: ok (1.4 pts)"], "epochs_in_window": {NEW_EPOCH}},
    }
    state.update(over)
    return state


def by_key(report):
    return {c.key: c for c in report.checks}


# --------------------------------------------------------------------------- green path


def test_all_checks_pass_on_a_healthy_state():
    report = pf.evaluate(good_state(), NOW)
    assert report.ok, report.render()
    assert [c.key for c in report.checks] == [
        "store",
        "epoch",
        "epoch_rows",
        "sync",
        "liveness",
        "fault",
        "estimator",
        "counting",
        "jobs",
    ]
    assert all(c.status == "OK" for c in report.checks)


def test_render_is_one_line_when_green():
    text = pf.evaluate(good_state(), NOW).render()
    assert text.strip() == "PREFLIGHT OK 9/9"


# --------------------------------------------------------------------------- store


def test_v4_store_fails_store_check():
    c = by_key(pf.evaluate(good_state(user_version=4, views={"v_trial_csv"}), NOW))["store"]
    assert c.status == "FAIL" and str(ldb.SCHEMA_VERSION) in c.detail


def test_missing_grading_view_fails_store_check():
    c = by_key(pf.evaluate(good_state(views={"v_trial_csv"}), NOW))["store"]
    assert c.status == "FAIL" and "v_trial_grading" in c.detail


def test_missing_db_fails_without_raising():
    report = pf.evaluate({"db_present": False}, NOW)
    assert not report.ok and by_key(report)["store"].status == "FAIL"


# --------------------------------------------------------------------------- epoch


def test_unassigned_epoch_fails():
    c = by_key(pf.evaluate(good_state(env_epoch="unassigned"), NOW))["epoch"]
    assert c.status == "FAIL" and NEW_EPOCH not in c.detail


def test_epoch_absent_from_fk_table_fails_because_writes_would_fail():
    c = by_key(pf.evaluate(good_state(epochs=[{"epoch": "unassigned", "starts_on": None}]), NOW))["epoch"]
    assert c.status == "FAIL" and "bank_epoch" in c.detail


def test_epoch_without_start_date_fails():
    c = by_key(pf.evaluate(good_state(epochs=[{"epoch": NEW_EPOCH, "starts_on": None}]), NOW))["epoch"]
    assert c.status == "FAIL" and "starts_on" in c.detail


def test_epoch_rows_warns_until_a_day_has_closed():
    """No operating day has closed since starts_on: not a defect yet."""
    c = by_key(pf.evaluate(good_state(trial_rows=[], history_rows=[]), "2026-11-29T01:00:00+00:00"))["epoch_rows"]
    assert c.status == "WARN", c.detail


def test_epoch_rows_fails_once_a_day_has_closed_unstamped():
    stale = [
        {
            "operating_day": "2026-11-20",
            "bank_epoch": "unassigned",
            "data_quality": "FAULTED",
            "forecast_parser_version": "3",
            "soc_err_pts": None,
            "expected_export_effective_kwh": None,
            "export_err_effective_pct": None,
            "notes": "SOC_FROZEN",
        }
    ]
    c = by_key(pf.evaluate(good_state(trial_rows=stale, history_rows=[]), NOW))["epoch_rows"]
    assert c.status == "FAIL" and NEW_EPOCH in c.detail


# --------------------------------------------------------------------------- sync


def test_stale_sync_fails():
    c = by_key(
        pf.evaluate(
            good_state(
                sync={"last_good_at": "2026-11-29T06:00:00+00:00", "consecutive_rejections": 0, "last_reason": None}
            ),
            NOW,
        )
    )["sync"]
    assert c.status == "FAIL" and "45" in c.detail


def test_rejections_fail_sync_even_when_recently_good():
    c = by_key(
        pf.evaluate(
            good_state(
                sync={
                    "last_good_at": "2026-11-29T08:58:00+00:00",
                    "consecutive_rejections": 3,
                    "last_reason": "transport:timeout",
                }
            ),
            NOW,
        )
    )["sync"]
    assert c.status == "FAIL" and "transport:timeout" in c.detail


# --------------------------------------------------------------------------- liveness / fault


def test_frozen_soc_fails_liveness():
    frozen = [{"ts": f"2026-11-29T{h:02d}:00:00+00:00", "soc": 35, "power_w": 400} for h in range(24)]
    c = by_key(pf.evaluate(good_state(soc_series=frozen), NOW))["liveness"]
    assert c.status == "FAIL" and "6.0" in c.detail


def test_idle_battery_with_flat_soc_is_not_a_failure():
    """A bank at rest holding one SoC value is not a dead sensor."""
    flat = [{"ts": f"2026-11-29T{h:02d}:00:00+00:00", "soc": 68, "power_w": 0} for h in range(24)]
    c = by_key(pf.evaluate(good_state(soc_series=flat), NOW))["liveness"]
    assert c.status == "OK", c.detail


def test_recent_fault_note_fails_fault_check():
    row = good_state()["trial_rows"][0] | {"data_quality": "FAULTED", "notes": "W000 3.2h in day (#4711)"}
    c = by_key(pf.evaluate(good_state(trial_rows=[row]), NOW))["fault"]
    assert c.status == "FAIL" and "W000" in c.detail


# --------------------------------------------------------------------------- estimator


def test_missing_reserve_field_fails_estimator_check():
    c = by_key(pf.evaluate(good_state(history_rows=[{"bank_epoch": NEW_EPOCH}]), NOW))["estimator"]
    assert c.status == "FAIL" and "forced_discharge_reserve_soc" in c.detail


def test_measured_row_without_effective_figures_fails_estimator_check():
    row = good_state()["trial_rows"][0] | {"expected_export_effective_kwh": None, "export_err_effective_pct": None}
    c = by_key(pf.evaluate(good_state(trial_rows=[row]), NOW))["estimator"]
    assert c.status == "FAIL", "a silent revert to the optimistic estimator must be caught here"


def test_no_trial_rows_yet_is_not_a_failure():
    c = by_key(pf.evaluate(good_state(trial_rows=[]), NOW))["estimator"]
    assert c.status != "FAIL"


# --------------------------------------------------------------------------- counting


def test_gate_window_with_another_epoch_fails_counting():
    """stage1_gate() has no epoch filter; a pre-swap MEASURED row could satisfy a post-swap gate."""
    gate = good_state()["gate"] | {"epochs_in_window": {NEW_EPOCH, "unassigned"}}
    c = by_key(pf.evaluate(good_state(gate=gate), NOW))["counting"]
    assert c.status == "FAIL" and "unassigned" in c.detail


def test_counting_reports_d1_and_gate_verdict():
    c = by_key(pf.evaluate(good_state(), NOW))["counting"]
    assert c.status == "OK"
    assert "2026-11-28" in c.detail and "1/4" in c.detail


# --------------------------------------------------------------------------- jobs


def test_critical_job_paused_fails_jobs_check():
    jobs = [j for j in good_state()["jobs"] if j["id"] != "142cc16d"]
    c = by_key(pf.evaluate(good_state(jobs=jobs), NOW))["jobs"]
    assert c.status == "FAIL" and "ha_sync" in c.detail


def test_paused_watch_is_acceptable_only_with_a_resume_job():
    assert by_key(pf.evaluate(good_state(), NOW))["jobs"].status == "OK", "watch paused + RESUME scheduled is the plan"

    no_resume = [j for j in good_state()["jobs"] if j["id"] != "ed610900"]
    assert by_key(pf.evaluate(good_state(jobs=no_resume), NOW))["jobs"].status == "FAIL"


def test_stale_backup_fails_only_while_a_migration_is_pending():
    """A snapshot matters when a migration is about to touch the store, not afterwards."""
    c = by_key(
        pf.evaluate(
            good_state(user_version=4, views={"v_trial_csv", "v_optimizer_history_csv"}, backup_age_h=50.0), NOW
        )
    )["jobs"]
    assert c.status == "FAIL" and "backup" in c.detail and "migration" in c.detail


def test_stale_backup_on_a_current_store_warns_and_does_not_block():
    """Backups are off-box (rsync on dockerpi); a stale logs/ sibling is not a defect."""
    report = pf.evaluate(good_state(backup_age_h=66.8), NOW)
    c = by_key(report)["jobs"]
    assert c.status == "WARN" and "dockerpi" in c.detail
    assert report.ok, "a warning must not fail the preflight"


def test_missing_backup_before_a_migration_fails():
    c = by_key(pf.evaluate(good_state(user_version=4, views={"v_trial_csv"}, backup_age_h=None), NOW))["jobs"]
    assert c.status == "FAIL" and "snapshot" in c.detail


# --------------------------------------------------------------------------- collect(): I/O only


def test_collect_reads_a_real_store_and_never_writes(tmp_path):
    db_path = str(tmp_path / "preflight.db")
    con = ldb.connect(db_path)
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()
    with open(db_path, "rb") as fh:
        before = (os.path.getsize(db_path), fh.read(64))

    state = pf.collect(
        db_path=db_path, log_path=str(tmp_path / "absent.log"), cron_path=str(tmp_path / "absent.json"), env={}
    )
    assert state["db_present"] is True
    assert state["user_version"] == ldb.SCHEMA_VERSION
    assert "v_trial_grading" in state["views"]

    with open(db_path, "rb") as fh:
        after = (os.path.getsize(db_path), fh.read(64))
    assert before == after, "preflight must not write to the store"


def test_collect_survives_absent_inputs(tmp_path):
    state = pf.collect(
        db_path=str(tmp_path / "nope.db"),
        log_path=str(tmp_path / "nope.log"),
        cron_path=str(tmp_path / "nope.json"),
        env={},
    )
    assert state["db_present"] is False
    assert not pf.evaluate(state, NOW).ok


def test_cli_exit_code_and_output(tmp_path, capsys):
    db_path = str(tmp_path / "cli.db")
    con = ldb.connect(db_path)
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()
    code = pf.main(["--db", db_path, "--log", str(tmp_path / "x.log"), "--cron", str(tmp_path / "x.json"), "--json"])
    out = capsys.readouterr().out
    assert code == 1, "an empty store is not ready"
    parsed = json.loads(out)
    assert parsed["ok"] is False and len(parsed["checks"]) == 9


def test_backup_age_hours_scans_backups_and_ignores_temp_sidecars_and_empty(tmp_path, monkeypatch):
    monkeypatch.delenv("LUXPOWER_BACKUP_DIR", raising=False)
    monkeypatch.delenv("LUXPOWER_DATA_DIR", raising=False)

    # 1. Container layout: /data/luxpower.db with snapshots in /data/backups/
    data_dir = tmp_path / "data"
    backups_dir = data_dir / "backups"
    backups_dir.mkdir(parents=True)
    db_file = data_dir / "luxpower.db"
    db_file.write_bytes(b"placeholder")

    # Ignored artefacts: .tmp.*, -wal, -shm, -journal, and 0-byte files
    (backups_dir / "luxpower.db.bak.20261208T120000Z.tmp.1234").write_bytes(b"partial")
    (backups_dir / "luxpower.db.bak.20261208T120000Z-wal").write_bytes(b"wal")
    (backups_dir / "luxpower.db.bak.20261208T120000Z-shm").write_bytes(b"shm")
    (backups_dir / "luxpower.db.bak.20261208T120000Z-journal").write_bytes(b"jrn")
    (backups_dir / "luxpower.db.bak.20261208T120000Z").write_bytes(b"")
    assert pf._backup_age_hours(str(db_file)) is None

    # Valid non-empty snapshot in <data>/backups/
    snap = backups_dir / "luxpower.db.bak.20261208T120000Z-pre-v6"
    snap.write_bytes(b"SQLite format 3\x00" + b"x" * 64)
    age = pf._backup_age_hours(str(db_file))
    assert age is not None and 0.0 <= age < 1.0

    # 2. Legacy layout: <root>/logs/luxpower.db with snapshots in <root>/backups/
    legacy_root = tmp_path / "legacy"
    (legacy_root / "logs").mkdir(parents=True)
    (legacy_root / "backups").mkdir(parents=True)
    legacy_db = legacy_root / "logs" / "luxpower.db"
    legacy_db.write_bytes(b"placeholder")
    assert pf._backup_age_hours(str(legacy_db)) is None
    (legacy_root / "backups" / "luxpower.db.bak.20261208T120000Z").write_bytes(b"SQLite format 3\x00")
    legacy_age = pf._backup_age_hours(str(legacy_db))
    assert legacy_age is not None and 0.0 <= legacy_age < 1.0

    # 3. Explicit LUXPOWER_BACKUP_DIR override
    custom_dir = tmp_path / "custom_backups"
    custom_dir.mkdir()
    isolated_db = tmp_path / "isolated" / "luxpower.db"
    isolated_db.parent.mkdir()
    isolated_db.write_bytes(b"placeholder")
    monkeypatch.setenv("LUXPOWER_BACKUP_DIR", str(custom_dir))
    assert pf._backup_age_hours(str(isolated_db)) is None
    (custom_dir / "luxpower.db.bak.20261208T120000Z").write_bytes(b"SQLite format 3\x00")
    custom_age = pf._backup_age_hours(str(isolated_db))
    assert custom_age is not None and 0.0 <= custom_age < 1.0


# --- Issue #17: Comprehensive preflight.py coverage hardening -------------------


def test_preflight_resolvers_and_report_render_variants(tmp_path, monkeypatch):
    # Path resolvers env precedence
    monkeypatch.delenv("LUXPOWER_DB", raising=False)
    monkeypatch.delenv("LUXPOWER_LOG", raising=False)
    monkeypatch.delenv("LUXPOWER_DATA_DIR", raising=False)
    monkeypatch.delenv("LUXPOWER_SCHEDULE_FILE", raising=False)
    monkeypatch.delenv("LUXPOWER_CRON_JOBS", raising=False)

    monkeypatch.setenv("LUXPOWER_DB", "/custom/a.db")
    assert pf._resolve_db_path(None) == "/custom/a.db"
    monkeypatch.delenv("LUXPOWER_DB")
    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(tmp_path))
    assert pf._resolve_db_path(None) == os.path.join(str(tmp_path), "luxpower.db")
    assert pf._resolve_log_path(None) == os.path.join(str(tmp_path), pf.lpc.LOG_FILENAME)
    monkeypatch.setenv("LUXPOWER_LOG", "/custom/a.log")
    assert pf._resolve_log_path(None) == "/custom/a.log"
    monkeypatch.setenv("LUXPOWER_CRON_JOBS", "/custom/cron.json")
    assert pf._resolve_schedule_path(None) == "/custom/cron.json"
    monkeypatch.setenv("LUXPOWER_SCHEDULE_FILE", "/custom/sched.json")
    assert pf._resolve_schedule_path(None) == "/custom/sched.json"

    # Report.render() WARN-only and FAIL+WARN formatting
    warn_report = pf.evaluate(good_state(backup_age_h=60.0), NOW)
    warn_text = warn_report.render()
    assert "WARN jobs:" in warn_text and "PREFLIGHT OK 8/9 (1 warn)" in warn_text

    fail_report = pf.evaluate(good_state(env_epoch="unassigned", backup_age_h=60.0), NOW)
    fail_text = fail_report.render()
    assert "FAIL epoch:" in fail_text and "PREFLIGHT FAIL" in fail_text


def test_preflight_read_db_soc_series_and_jobs_parsers(tmp_path):
    import sqlite3

    # 1. Corrupt DB file handled gracefully without raising
    bad_db = tmp_path / "corrupt.db"
    bad_db.write_bytes(b"not sqlite")
    st_bad = pf._read_db_state(str(bad_db))
    assert st_bad["db_present"] is True and st_bad["user_version"] == 0

    # 2. DB without v_trial_grading falls back to trial_log
    v3_db = tmp_path / "no_view.db"
    con = sqlite3.connect(str(v3_db))
    try:
        con.execute("CREATE TABLE trial_log (operating_day TEXT, data_quality TEXT)")
        con.execute("INSERT INTO trial_log VALUES ('2026-11-28', 'MEASURED')")
        con.commit()
    finally:
        con.close()
    st_v3 = pf._read_db_state(str(v3_db))
    assert len(st_v3["trial_rows"]) == 1 and st_v3["trial_rows"][0]["operating_day"] == "2026-11-28"

    # 3. Real v6 DB with populated rows
    v6_db = tmp_path / "full.db"
    con = ldb.connect(str(v6_db))
    try:
        ldb.ensure_schema(con)
        con.execute("INSERT OR IGNORE INTO bank_epoch (epoch, starts_on) VALUES (?, ?)", (NEW_EPOCH, "2026-11-28"))
        ldb.upsert_trial(
            con,
            {
                "operating_day": "2026-11-28",
                "bank_epoch": NEW_EPOCH,
                "data_quality": "MEASURED",
                "forecast_parser_version": "3",
                "soc_err_pts": 1.2,
                "expected_export_effective_kwh": 2.0,
                "export_err_effective_pct": 3.0,
            },
        )
        con.commit()
    finally:
        con.close()
    st_v6 = pf._read_db_state(str(v6_db))
    assert len(st_v6["trial_rows"]) == 1 and st_v6["trial_rows"][0]["bank_epoch"] == NEW_EPOCH

    # 4. _read_soc_series parses valid sync_run lines and filters bad lines + >48h old points
    log_file = tmp_path / "luxpower.log"
    log_file.write_text(
        "\n"
        "not-json\n"
        '{"event":"other","ts":"2026-11-29T01:00:00Z","soc":50}\n'
        '{"event":"sync_run","ts":"bad-ts","soc":50}\n'
        '{"event":"sync_run","ts":"2026-11-29T01:00:00Z","soc":true}\n'
        '{"event":"sync_run","ts":"2026-11-29T01:00:00Z","soc":"nanx"}\n'
        '{"event":"sync_run","ts":"2026-11-25T01:00:00Z","soc":30,"power_w":100}\n'
        '{"event":"sync_run","ts":"2026-11-29T02:00:00Z","soc":45,"ppv":"bad","power":250}\n'
        '{"event":"sync_run","ts":"2026-11-29T08:00:00Z","soc":55,"power_w":-150}\n',
        encoding="utf-8",
    )
    series = pf._read_soc_series(str(log_file))
    assert len(series) == 2
    assert series[0]["soc"] == 45.0 and series[0]["power_w"] == 250.0
    assert series[1]["soc"] == 55.0 and series[1]["power_w"] == -150.0

    # 5. _read_jobs: unreadable JSON, standalone schedule.json + bad override, legacy jobs dict/list
    bad_sched = tmp_path / "bad.json"
    bad_sched.write_text("{broken", encoding="utf-8")
    jobs, err = pf._read_jobs(str(bad_sched))
    assert jobs == [] and err is not None and "schedule unreadable" in err

    standalone = tmp_path / "schedule.json"
    standalone.write_text(
        json.dumps(
            {
                "timezone": "Europe/London",
                "jobs": [{"id": "ha_sync", "cron": "*/5 * * * *", "script": "bin/ha_sync.py", "enabled": True}],
            }
        ),
        encoding="utf-8",
    )
    jobs_s, err_s = pf._read_jobs(str(standalone), override_path=str(tmp_path / "none.json"))
    assert err_s is None and len(jobs_s) == 1 and jobs_s[0]["state"] == "scheduled"

    bad_ov = tmp_path / "bad_ov.json"
    bad_ov.write_text('["bad"]', encoding="utf-8")
    jobs_e, err_e = pf._read_jobs(str(standalone), override_path=str(bad_ov))
    assert jobs_e == [] and err_e is not None and "schedule/override unreadable" in err_e

    legacy = tmp_path / "legacy.json"
    legacy.write_text(
        json.dumps(
            [
                "skip-me",
                {"job_id": "j1", "script": "bin/ha_sync.py", "enabled": True},
                {"id": "j2", "script": "bin/watch.py", "enabled": False},
            ]
        ),
        encoding="utf-8",
    )
    jobs_l, err_l = pf._read_jobs(str(legacy))
    assert err_l is None and len(jobs_l) == 2
    assert jobs_l[0]["state"] == "scheduled" and jobs_l[1]["state"] == "paused"

    not_list = tmp_path / "not_list.json"
    not_list.write_text(json.dumps({"jobs": "nope"}), encoding="utf-8")
    assert pf._read_jobs(str(not_list)) == ([], None)


def test_preflight_check_edge_cases_and_text_cli(tmp_path, capsys):
    # _check_store missing job_runs table
    c_store = by_key(pf.evaluate(good_state(tables={"trial_log"}), NOW))["store"]
    assert c_store.status == "FAIL" and "job_runs" in c_store.detail

    # _check_epoch_rows with invalid starts_on
    c_er = by_key(
        pf.evaluate(
            good_state(trial_rows=[], history_rows=[], epochs=[{"epoch": NEW_EPOCH, "starts_on": "not-a-date"}]),
            NOW,
        )
    )["epoch_rows"]
    assert c_er.status == "FAIL"

    # _check_sync: missing last_good_at, invalid now_dt, stale + rejections
    assert by_key(pf.evaluate(good_state(sync={}), NOW))["sync"].status == "FAIL"
    assert by_key(pf.evaluate(good_state(), "not-a-ts"))["sync"].status == "FAIL"
    c_stale_rej = by_key(
        pf.evaluate(
            good_state(
                sync={
                    "last_good_at": "2026-11-29T06:00:00+00:00",
                    "consecutive_rejections": 2,
                    "last_reason": "http500",
                }
            ),
            NOW,
        )
    )["sync"]
    assert c_stale_rej.status == "FAIL" and "http500" in c_stale_rej.detail

    # _check_liveness: empty -> WARN; short active span (<6h) -> OK; malformed entries ignored
    assert by_key(pf.evaluate(good_state(soc_series=[]), NOW))["liveness"].status == "WARN"
    short_flat = [
        "bad-item",
        {"ts": "2026-11-29T07:00:00+00:00", "soc": "bad"},
        {"ts": "2026-11-29T07:00:00+00:00", "soc": 50, "power_w": "bad"},
        {"ts": "2026-11-29T08:00:00+00:00", "soc": 50, "power_w": 500},
    ]
    assert by_key(pf.evaluate(good_state(soc_series=short_flat), NOW))["liveness"].status == "OK"

    # _check_fault with no trial rows -> OK; _check_estimator with only FAULTED rows -> WARN
    assert by_key(pf.evaluate(good_state(trial_rows=[]), NOW))["fault"].status == "OK"
    faulted_only = [good_state()["trial_rows"][0] | {"data_quality": "FAULTED"}]
    assert by_key(pf.evaluate(good_state(trial_rows=faulted_only), NOW))["estimator"].status == "WARN"

    # _check_jobs: jobs_error, unreadable backup_age_h, script+args matching
    assert by_key(pf.evaluate(good_state(jobs_error="broken schedule"), NOW))["jobs"].status == "FAIL"
    c_bad_age = by_key(pf.evaluate(good_state(backup_age_h="not-a-number"), NOW))["jobs"]
    assert c_bad_age.status == "FAIL" and "backup age unreadable" in c_bad_age.detail

    # _job_matches with req_arg mismatch vs match
    assert (
        pf._job_matches(
            {"id": "x", "script": "bin/optimizer.py", "args": ["--pass2"]}, "other", ("bin/optimizer.py",), "--pass1"
        )
        is False
    )
    assert (
        pf._job_matches(
            {"id": "x", "script": "bin/optimizer.py", "args": ["--pass1"]}, "other", ("bin/optimizer.py",), "--pass1"
        )
        is True
    )

    # main() without --json prints rendered text
    code = pf.main(
        ["--db", str(tmp_path / "nope.db"), "--log", str(tmp_path / "x.log"), "--cron", str(tmp_path / "x.json")]
    )
    assert code == 1
    assert "PREFLIGHT FAIL" in capsys.readouterr().out


# --- Issue #90: missing/unparseable power_w must not coerce to 0.0 W ------------


def test_read_soc_series_emits_none_for_missing_or_unparseable_power(tmp_path):
    """#90: missing/unparseable power_w becomes None while legitimate 0.0 stays 0.0."""
    log_file = tmp_path / "sync.jsonl"
    lines = [
        json.dumps({"event": "sync_run", "ts": "2026-11-29T01:00:00+00:00", "soc": 50}),
        json.dumps({"event": "sync_run", "ts": "2026-11-29T02:00:00+00:00", "soc": 50, "power_w": "bad"}),
        json.dumps({"event": "sync_run", "ts": "2026-11-29T03:00:00+00:00", "soc": 50, "power_w": None}),
        json.dumps({"event": "sync_run", "ts": "2026-11-29T04:00:00+00:00", "soc": 50, "power_w": 0.0}),
    ]
    log_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    series = pf._read_soc_series(str(log_file))
    assert [p["power_w"] for p in series] == [None, None, None, 0.0]


def test_liveness_warns_on_flat_soc_with_majority_missing_power_while_keeping_report_ok():
    """#90: flat SoC with >50% missing power_w -> WARN (Report.ok stays True); 0.0W stays OK."""
    # >50% missing power_w over 8h -> WARN, Report.ok == True
    missing_power_series = [
        {"ts": f"2026-11-29T{h:02d}:00:00+00:00", "soc": 50.0, "power_w": None} for h in range(1, 9)
    ]
    rep_missing = pf.evaluate(good_state(soc_series=missing_power_series), NOW)
    assert rep_missing.ok is True
    c_missing = by_key(rep_missing)["liveness"]
    assert c_missing.status == "WARN"
    assert "power_w" in c_missing.detail

    # Legitimate 0.0W at rest over 8h -> OK
    at_rest_series = [{"ts": f"2026-11-29T{h:02d}:00:00+00:00", "soc": 50.0, "power_w": 0.0} for h in range(1, 9)]
    rep_rest = pf.evaluate(good_state(soc_series=at_rest_series), NOW)
    assert rep_rest.ok is True
    assert by_key(rep_rest)["liveness"].status == "OK"

    # Flat SoC over 8h with active power despite some missing samples -> FAIL
    active_frozen_series = [
        {"ts": "2026-11-29T01:00:00+00:00", "soc": 50.0, "power_w": None},
        {"ts": "2026-11-29T05:00:00+00:00", "soc": 50.0, "power_w": 350.0},
        {"ts": "2026-11-29T09:00:00+00:00", "soc": 50.0, "power_w": 400.0},
    ]
    rep_frozen = pf.evaluate(good_state(soc_series=active_frozen_series), NOW)
    assert rep_frozen.ok is False
    assert by_key(rep_frozen)["liveness"].status == "FAIL"

    # Moving SoC with all power_w missing -> still OK (SoC movement itself proves liveness)
    moving_series = [
        {"ts": "2026-11-29T01:00:00+00:00", "soc": 50.0, "power_w": None},
        {"ts": "2026-11-29T08:00:00+00:00", "soc": 62.0, "power_w": None},
    ]
    rep_moving = pf.evaluate(good_state(soc_series=moving_series), NOW)
    assert rep_moving.ok is True
    assert by_key(rep_moving)["liveness"].status == "OK"


# --- Issue #111: reject future last_good_at in preflight._check_sync ------------


def test_sync_check_rejects_future_last_good_at_beyond_2m_and_tolerates_minor_skew():
    """#111: preflight._check_sync fails on >2m future timestamps, tolerates <=2m NTP skew."""
    import datetime as _dt

    now_dt = _dt.datetime.fromisoformat(NOW)
    future_5m = (now_dt + _dt.timedelta(minutes=5)).isoformat()
    skew_1m = (now_dt + _dt.timedelta(minutes=1)).isoformat()

    rep_fut = pf.evaluate(
        good_state(sync={"last_good_at": future_5m, "consecutive_rejections": 0}),
        NOW,
    )
    assert rep_fut.ok is False
    c_fut = by_key(rep_fut)["sync"]
    assert c_fut.status == "FAIL"
    assert "future" in c_fut.detail.lower()

    rep_skew = pf.evaluate(
        good_state(sync={"last_good_at": skew_1m, "consecutive_rejections": 0}),
        NOW,
    )
    assert rep_skew.ok is True
    assert by_key(rep_skew)["sync"].status == "OK"


def test_estimator_allows_none_error_pct_when_expected_export_is_zero():
    """#176: export_err_effective_pct is legitimately None when expected_export_effective_kwh == 0.0."""
    st = good_state()
    st["trial_rows"] = [
        {
            "operating_day": "2026-11-15",
            "bank_epoch": st["env_epoch"],
            "data_quality": "MEASURED",
            "expected_export_effective_kwh": 0.0,
            "export_err_effective_pct": None,
        }
    ]
    chk = pf._check_estimator(st)
    assert chk.status == "OK", chk
