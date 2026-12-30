"""Trial heartbeat: default paths, the alert lifecycle, and main()'s persistence.

Split by concern from the single legacy suite (TASK-40): the operating-day pass
lifecycle lives in test_trial_heartbeat_passes.py and the derived known-fault window
in test_trial_heartbeat_fault.py. Every original check label is kept verbatim as the
assertion message, because that label is the failure message and the parity evidence.

The legacy suite was one linear narrative whose later cases depended on globals and
on the state file earlier cases left behind. Each case here builds its own tree via
the `heartbeat` fixture and re-establishes only the precondition it actually needs.
"""

import datetime
import os
import sqlite3

import pytest
from heartbeat_harness import (
    DAY,
    DAY1,
    EVENING,
    HEALTHY_JOBS,
    NOON,
    PAUSED_JOBS,
    at,
    both,
    fault_closed,
    fault_open,
    healthy_soc,
    morning,
    stale_soc,
)

from luxpower import common as lpc
from luxpower import db as ldb
from luxpower import trial_heartbeat as hb

pytestmark = pytest.mark.usefixtures("isolated_state")


def seed_history(rows):
    """Seed the store the heartbeat reads (TASK-54: the CSV is a frozen archive).

    The harness's `write_history` still writes the flat CSV, which nothing reads any
    more, so a case that seeded through it would be asserting against an empty store.
    """
    for row in rows:
        ldb.write("history", row)


# --- data dir is not the code dir ------------------------------------------------


def test_default_paths_are_the_live_tree(tmp_path, monkeypatch):
    from luxpower import config as _cfg

    # The autouse isolation fixture points LUXPOWER_DATA_DIR at tmp_path; this case is
    # about the default when nothing is configured, so drop it for the call.
    monkeypatch.delenv("LUXPOWER_DATA_DIR", raising=False)
    monkeypatch.delenv("LUXPOWER_DB", raising=False)
    paths = hb.resolve_paths()
    assert paths["data_dir"] == _cfg.DEFAULT_DATA_DIR, "default data dir is the live tree, not the code dir"
    assert "history" not in paths, "dead frozen-CSV history key must not be returned"
    assert "state" not in paths, "dead dot-file state key must not be returned"
    assert paths["db"] == _cfg.db_path()
    worktree_dir = os.path.dirname(os.path.abspath(hb.__file__))
    if worktree_dir != _cfg.DEFAULT_DATA_DIR:
        assert not paths["data_dir"].startswith(worktree_dir), "data_dir does not follow __file__ (the worktree bug)"
    else:
        assert paths["data_dir"].startswith(_cfg.DEFAULT_DATA_DIR), (
            "data_dir does not follow __file__ (running from the live tree)"
        )

    # Container layout: LUXPOWER_DATA_DIR=/data with no logs/ subdir resolves db directly under /data
    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(tmp_path))
    container_paths = hb.resolve_paths()
    assert container_paths["data_dir"] == str(tmp_path)
    assert container_paths["db"] == os.path.join(str(tmp_path), "luxpower.db")


# --- 1. healthy system is silent --------------------------------------------------


def test_a_healthy_trial_is_silent(heartbeat):
    seed_history(both())
    heartbeat.write_jobs(HEALTHY_JOBS)
    lines, conds, _ = heartbeat.run(NOON)
    assert lines == [], "a healthy trial prints nothing"
    assert conds == [], "a healthy trial has no conditions"


# --- 2. a history file in the configured data dir is read, not reported missing ----


def test_a_history_file_in_the_configured_data_dir_is_found(heartbeat):
    seed_history(morning())
    _, conds, _ = heartbeat.run(EVENING)
    assert not any("history_unreadable" in k for k, _ in conds), "a history file in the configured data dir is found"


# --- 3. a paused optimizer job alerts, once ---------------------------------------


def test_a_paused_optimizer_job_alerts_once(heartbeat):
    seed_history(both())
    heartbeat.write_jobs(PAUSED_JOBS)
    lines, _, state = heartbeat.run(NOON)
    assert any("jobs_paused" in line for line in lines), "a paused optimizer job alerts"
    assert any("Pass 1 Morning" in line for line in lines), "the alert names the paused job"
    hb.save_state(state)
    lines2, _, _ = heartbeat.run(NOON)
    assert lines2 == [], "the same paused job does not alert twice"


# --- 4. recovery is announced, and a recurrence alerts again ----------------------


def test_recovery_is_announced_and_a_recurrence_alerts(heartbeat):
    seed_history(both())
    heartbeat.write_jobs(PAUSED_JOBS)
    _, _, alerted = heartbeat.run(NOON)
    hb.save_state(alerted)
    heartbeat.write_jobs(HEALTHY_JOBS)
    lines3, _, recovered = heartbeat.run(NOON)
    assert any("recovered - jobs_paused" in line for line in lines3), "recovery is announced"
    hb.save_state(recovered)
    heartbeat.write_jobs(PAUSED_JOBS)
    lines4, _, _ = heartbeat.run(NOON)
    assert any("jobs_paused" in line for line in lines4), "a recurrence alerts again"


# --- 5. a missing pass row alerts ------------------------------------------------


def test_a_missing_pass_row_alerts(heartbeat):
    heartbeat.write_jobs(HEALTHY_JOBS)
    seed_history(morning())
    lines, _, _ = heartbeat.run(EVENING)
    assert any("pass_missing" in line for line in lines), "a missing Pass 2 row alerts"
    assert any("PASS_2_EVENING" in line and str(DAY) in line for line in lines), (
        "the alert says which pass and which day"
    )


# --- 6. a pass that is not yet due does not alert ---------------------------------


def test_a_pass_that_is_not_due_yet_is_not_reported_missing(heartbeat):
    heartbeat.write_jobs(HEALTHY_JOBS)
    seed_history(morning())
    lines, _, _ = heartbeat.run(at(DAY, 3, 30))
    assert lines == [], "a pass that is not due yet is not reported missing"


# --- 7. stale SoC alerts ----------------------------------------------------------


def test_a_stale_soc_alerts(heartbeat):
    heartbeat.write_jobs(HEALTHY_JOBS)
    seed_history(both())
    lines, _, _ = heartbeat.run(NOON, soc=stale_soc)
    assert any("soc_stale" in line for line in lines), "a frozen SoC alerts"
    assert any("81" not in line and "31.5" in line for line in lines), "the alert quantifies the staleness"


# --- 8p main(): persistence -------------------------------------------------------


def test_main_persists_the_alert(heartbeat, capsys):
    heartbeat.write_jobs(HEALTHY_JOBS)
    seed_history(morning())
    rc = heartbeat.run_main(heartbeat.argv(at(DAY, 17, 30)))
    out = capsys.readouterr().out
    assert rc == 0 and "pass_missing" in out, "8p main() exits 0 and prints the alert"
    assert heartbeat.read_state(), "8p main() persists the alert state"
    rc2 = heartbeat.run_main(heartbeat.argv(at(DAY, 17, 45)))
    out2 = capsys.readouterr().out
    assert rc2 == 0 and out2.strip() == "", "8p the persisted alert is not repeated by the next run"
    # a run that records a new day's miss while the alert is already open prints
    # nothing, so state must be saved on change and not only on output
    rc3 = heartbeat.run_main(heartbeat.argv(at(DAY1, 18, 0)))
    out3 = capsys.readouterr().out
    disk = heartbeat.read_state()
    assert rc3 == 0 and out3.strip() == "" and str(DAY1) in (disk.get("pass_missing_rows") or {}), (
        "8p a silent run still persists newly recorded misses"
    )


# --- 8q --no-state: read-only diagnostics ----------------------------------------


def test_no_state_leaves_the_live_state_file_byte_identical(heartbeat):
    from luxpower import config as _cfg

    # TASK-55: the state is a store table, not a JSON file, so "byte-identical" is
    # "the stored state is unchanged" - the same claim, against the only store there is.
    # The state is seeded first: comparing two empty dicts would pass without the run
    # ever being shown to avoid a write.
    hb.save_state({"pass_missing": f"{DAY}T18:05:13+00:00"})
    before = heartbeat.read_state()
    heartbeat.run_main(
        [
            "--no-state",
            "--now",
            at(DAY, 17, 30).isoformat(),
            "--data-dir",
            _cfg.DEFAULT_DATA_DIR,
            "--jobs-file",
            str(heartbeat.jobs),
        ]
    )
    assert heartbeat.read_state() == before, "8q --no-state leaves the live state file byte-identical"


def test_a_no_state_diagnostic_reports_and_writes_nothing(heartbeat, capsys):
    heartbeat.write_jobs(HEALTHY_JOBS)
    seed_history(morning())
    rc = heartbeat.run_main(["--no-state"] + heartbeat.argv(at(DAY, 17, 30)))
    out = capsys.readouterr().out
    assert rc == 0 and "pass_missing" in out, "8q a --no-state diagnostic still reports a real miss"
    assert heartbeat.read_state() == {}, "8q a --no-state diagnostic writes no state"


# --- 8r check() is a pure read ---------------------------------------------------


def test_check_writes_no_state_file_by_itself(heartbeat):
    heartbeat.write_jobs(HEALTHY_JOBS)
    seed_history(both())
    heartbeat.run(at(DAY1, 4, 5))
    assert heartbeat.read_state() == {}, "8r check() writes no state by itself"


# --- independent-review regressions ----------------------------------------------


def test_an_aged_out_notice_does_not_claim_the_row_is_still_absent():
    notice = " ".join(
        hb.unresolved_notice({"count": 1, "first": str(DAY), "last": str(DAY), "names": ["PASS_2_EVENING"]})
    )
    assert "still absent" not in notice and "never appeared" not in notice, (
        "aged-out notice does not claim the row is still absent"
    )


def test_a_directory_as_history_is_reported_unreadable(tmp_path, monkeypatch):
    # TASK-55: the history is a store, not a CSV, so the unreadable input is a store
    # path that cannot be opened. An uncaught exception fails the case with this same
    # message, so the original try/except wrapper is redundant: read_passes must
    # return an error, not raise.
    bad = tmp_path / "history-directory"
    bad.mkdir()
    monkeypatch.setenv("LUXPOWER_DB", str(bad))
    _, err = hb.read_passes(DAY)
    assert bool(err), "a directory as history is reported unreadable"


def test_a_malformed_history_header_is_reported_unreadable(tmp_path, monkeypatch):
    # The CSV header is gone; the equivalent structural damage is a store that is not
    # the schema the reader expects. It must be reported, not read as "no rows".
    bad_db = tmp_path / "bad-history.db"
    con = sqlite3.connect(str(bad_db))
    con.execute("create table not_the_schema (x)")
    con.commit()
    con.close()
    monkeypatch.setenv("LUXPOWER_DB", str(bad_db))
    _, err = hb.read_passes(DAY)
    assert bool(err), "a malformed history header is reported unreadable"


def test_a_bom_prefixed_csv_is_parsed_correctly(tmp_path):
    # The BOM is an encoding concern of the CSV import, which is the only code that
    # still reads a CSV. The claim is unchanged: a BOM-prefixed file still yields the
    # pass, now through the store the heartbeat reads.
    bad_csv = tmp_path / "bom-history.csv"
    bad_csv.write_text(f"timestamp,execution_pass\n{DAY}T03:00:00+00:00,PASS_1_MORNING\n", encoding="utf-8-sig")
    con = ldb.connect()
    problems = []
    ldb.import_history(con, str(bad_csv), "unassigned", problems)
    con.commit()
    con.close()
    seen, err = hb.read_passes(DAY)
    assert not err and "PASS_1_MORNING" in seen, "a BOM-prefixed CSV is parsed correctly"


def test_an_aware_legacy_alert_and_naive_clock_do_not_crash(heartbeat):
    heartbeat.write_state({"pass_missing": f"{DAY}T18:05:13+00:00"})
    seed_history(morning())
    _, _, mixed_state = heartbeat.run(at(DAY1, 2, 5))
    assert bool(mixed_state.get("pass_missing")), "aware legacy alert and naive clock do not crash"


# --- main() wiring -----------------------------------------------------------------


def test_main_exits_zero(heartbeat):
    rc = heartbeat.run_main(
        ["--no-state", "--now", NOON.isoformat(), "--data-dir", str(heartbeat.data), "--jobs-file", str(heartbeat.jobs)]
    )
    assert rc == 0, "main() exits 0"


def test_no_state_flag_neither_reads_nor_writes_sqlite_heartbeat_state(heartbeat, monkeypatch):
    def _boom(*_args, **_kwargs):
        raise AssertionError("--no-state must neither read nor write SQLite heartbeat state")

    monkeypatch.setattr(hb, "load_state", _boom)
    monkeypatch.setattr(hb, "save_state", _boom)
    rc = heartbeat.run_main(
        ["--no-state", "--now", NOON.isoformat(), "--data-dir", str(heartbeat.data), "--jobs-file", str(heartbeat.jobs)]
    )
    assert rc == 0


# --- Issue #114: Europe/London timezone handling (host-TZ independent) ----------


def test_london_operating_day_due_at_and_passes_from_rows_during_bst():
    """#114: UTC-aware clocks and UTC-stamped rows evaluate in Europe/London, not host TZ."""
    utc_0030 = datetime.datetime(2026, 7, 15, 0, 30, tzinfo=datetime.UTC)
    utc_0130 = datetime.datetime(2026, 7, 15, 1, 30, tzinfo=datetime.UTC)
    assert hb.operating_day(utc_0030) == datetime.date(2026, 7, 14)
    assert hb.operating_day(utc_0130) == datetime.date(2026, 7, 15)

    bst_day = datetime.date(2026, 7, 15)
    due = hb.due_at(bst_day, datetime.time(4, 0), utc_0130)
    assert due.tzinfo == lpc.LONDON_TZ
    assert due.astimezone(datetime.UTC) == datetime.datetime(2026, 7, 15, 3, 0, tzinfo=datetime.UTC)

    assert hb.missing_passes(bst_day, datetime.datetime(2026, 7, 15, 2, 45, tzinfo=datetime.UTC), set()) == []
    due_misses = hb.missing_passes(bst_day, datetime.datetime(2026, 7, 15, 3, 15, tzinfo=datetime.UTC), set())
    assert [name for _, name, _ in due_misses] == ["PASS_1_MORNING"]

    rows = [
        {"timestamp": "2026-07-15T23:30:00+00:00", "execution_pass": "PASS_2_EVENING"},
        {"timestamp": "2026-07-16T01:30:00+00:00", "execution_pass": "PASS_1_MORNING"},
        {"timestamp": "2026-07-15T00:30:00+01:00", "execution_pass": "PASS_1_MORNING"},
    ]
    assert hb._passes_from_rows(rows, datetime.date(2026, 7, 14)) == {"PASS_1_MORNING"}
    assert hb._passes_from_rows(rows, datetime.date(2026, 7, 15)) == {"PASS_2_EVENING"}
    assert hb._passes_from_rows(rows, datetime.date(2026, 7, 16)) == {"PASS_1_MORNING"}


def test_check_defaults_now_to_london_timezone(heartbeat):
    """#114: check(now=None) records an aware Europe/London timestamp in state."""
    heartbeat.write_jobs(HEALTHY_JOBS)
    _, _, state = hb.check(
        now=None,
        env={},
        paths=heartbeat.paths,
        soc_reader=healthy_soc,
        fault_reader=fault_closed,
    )
    observed = datetime.datetime.fromisoformat(state["known_fault"]["observed_at"])
    assert observed.tzinfo is not None


# --- Issue #81: separate sync liveness from BMS frozen-SoC detection ------------


def test_constant_100pct_plateau_with_fresh_sync_state_does_not_fire_soc_stale(heartbeat):
    """#81: a battery held at 100% for >2h must not alert when sync_state.last_good_at is fresh."""
    heartbeat.write_jobs(HEALTHY_JOBS)
    seed_history(morning(DAY))
    now = datetime.datetime(2026, 10, 19, 15, 0, tzinfo=lpc.LONDON_TZ)
    fresh_poll = (now - datetime.timedelta(minutes=2)).astimezone(datetime.UTC).isoformat()
    ldb.write(
        "sync_state",
        {
            "last_good_at": fresh_poll,
            "last_good_soc": 100.0,
            "consecutive_rejections": 0,
            "alert_sent": False,
        },
    )
    ldb.write(
        "soc_history",
        [
            {
                "timestamp": fresh_poll,
                "sample_source": "ha_sync",
                "operating_day": DAY.isoformat(),
                "inverter_sn": "2232005016",
                "physical_soc": 100.0,
                "is_held": 0,
                "data_quality": "OK",
            }
        ],
    )

    lines, conds, _ = heartbeat.run(now, soc=lambda _env: (100.0, 4.5, None))
    assert not any(k == "soc_stale" for k, _ in conds), f"unexpected soc_stale on 100% plateau: {conds}"
    assert lines == []


def test_stale_sync_state_alerts_soc_stale_and_w000_suppresses_it(heartbeat):
    """#81: stale sync_state.last_good_at triggers soc_stale even if HA age looks fresh; W000 suppresses."""
    heartbeat.write_jobs(HEALTHY_JOBS)
    seed_history(morning(DAY))
    now = datetime.datetime(2026, 10, 19, 15, 0, tzinfo=lpc.LONDON_TZ)
    stale_poll = (now - datetime.timedelta(hours=3, minutes=30)).astimezone(datetime.UTC).isoformat()
    ldb.write(
        "sync_state",
        {
            "last_good_at": stale_poll,
            "last_good_soc": 70.0,
            "consecutive_rejections": 5,
            "alert_sent": True,
        },
    )

    lines, conds, _ = heartbeat.run(now, soc=healthy_soc, fault=fault_closed)
    assert any(k == "soc_stale" for k, _ in conds)
    assert any("soc_stale" in line for line in lines)

    heartbeat.reset_state()
    lines_w000, conds_w000, _ = heartbeat.run(now, soc=healthy_soc, fault=fault_open)
    assert any(k == "soc_stale" for k, _ in conds_w000)
    assert lines_w000 == []


def test_bms_held_signal_in_soc_history_or_comms_sensor_alerts_without_w000_and_suppresses_with_w000(heartbeat):
    """#81: fresh sync + BMS held (soc_history.is_held=1 or battery_comms='failed') alerts unless W000 open."""
    heartbeat.write_jobs(HEALTHY_JOBS)
    seed_history(morning(DAY))
    now = datetime.datetime(2026, 10, 19, 15, 0, tzinfo=lpc.LONDON_TZ)
    fresh_poll = (now - datetime.timedelta(minutes=2)).astimezone(datetime.UTC).isoformat()
    ldb.write(
        "sync_state",
        {
            "last_good_at": fresh_poll,
            "last_good_soc": 55.0,
            "consecutive_rejections": 0,
            "alert_sent": False,
        },
    )
    ldb.write(
        "soc_history",
        [
            {
                "timestamp": fresh_poll,
                "sample_source": "ha_sync",
                "operating_day": DAY.isoformat(),
                "inverter_sn": "2232005016",
                "physical_soc": 55.0,
                "is_held": 1,
                "data_quality": "BMS_DOWN",
            }
        ],
    )

    lines, conds, _ = heartbeat.run(now, soc=healthy_soc, fault=fault_closed)
    assert any(k == "soc_stale" for k, _ in conds)
    assert any("soc_stale" in line for line in lines)

    heartbeat.reset_state()
    lines_w000, conds_w000, _ = heartbeat.run(now, soc=healthy_soc, fault=fault_open)
    assert any(k == "soc_stale" for k, _ in conds_w000)
    assert lines_w000 == []

    heartbeat.reset_state()
    ldb.write(
        "soc_history",
        [
            {
                "timestamp": (now - datetime.timedelta(minutes=1)).astimezone(datetime.UTC).isoformat(),
                "sample_source": "ha_sync",
                "operating_day": DAY.isoformat(),
                "inverter_sn": "2232005016",
                "physical_soc": 55.0,
                "is_held": 0,
                "data_quality": "OK",
            }
        ],
    )
    lines_comms, conds_comms, _ = hb.check(
        now=now,
        env={},
        paths=heartbeat.paths,
        soc_reader=healthy_soc,
        fault_reader=fault_closed,
        bms_reader=lambda _env, **_kw: (True, "sensor.luxpower_battery_comms reports 'failed'"),
    )
    assert any(k == "soc_stale" for k, _ in conds_comms)
    assert any("soc_stale" in line for line in lines_comms)


def test_cached_fault_uses_utc_across_autumn_dst_fallback():
    """#180: across UK fall-back (2026-10-25), 00:30 BST -> 01:30 GMT is 2h elapsed, not 1h."""
    from zoneinfo import ZoneInfo

    london = ZoneInfo("Europe/London")
    seen = datetime.datetime(2026, 10, 25, 0, 30, tzinfo=london)
    # 25 hours earlier? Actually 2026-10-25 00:30 BST = 2026-10-24 23:30 UTC.
    # FAULT_STATE_HOURS + 0.5h later in UTC:
    now_utc = seen.astimezone(datetime.UTC) + datetime.timedelta(hours=hb.FAULT_STATE_HOURS + 0.5)
    now_london = now_utc.astimezone(london)
    state = {"known_fault": {"open": True, "code": "W000", "observed_at": seen.isoformat()}}
    # Under wall-clock subtraction on fallback day, now_london - seen is 0.5h LESS than UTC elapsed!
    assert hb.cached_fault(state, now_london) is None
