"""TASK-57: the trial_log repair tool, and the parity checker's mutable-state rule.

The store held the pre-repair (shifted) import for two days plus a phantom row, and
nothing noticed because no test compared trial_log against the CSV. These cases pin the
repair tool's behaviour and the distinction the parity checker now draws: an append-only
table must match the frozen CSV exactly, while mutable state that moved on after the
switch must not be reported as a failure.
"""
import csv
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import luxpower_db as ldb  # noqa: E402
import repair_trial_log_from_csv as repair  # noqa: E402
import verify_db_parity as parity  # noqa: E402


def _csv_rows(path):
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return {r["operating_day"]: r for r in csv.DictReader(fh)}


def _store_value(con, day, column):
    row = con.execute(f"select {column} from trial_log where operating_day = ?",
                      (day,)).fetchone()
    return None if row is None else row[0]


@pytest.fixture
def store(seeded_sample_db, store_sample):
    """The sample store, committed, plus the CSV it was imported from."""
    con, _ = seeded_sample_db
    con.commit()
    return con, os.path.join(store_sample, "logs", "luxpower_optimizer_trial.csv")


def test_a_clean_store_reports_nothing_to_do(store, capsys):
    con, csv_path = store
    rc = repair.main(["--db-path", con.execute("pragma database_list").fetchone()[2],
                      "--csv", csv_path])
    assert rc == 0, capsys.readouterr().out
    assert "nothing to do" in capsys.readouterr().out


def test_a_wrong_value_is_reported_and_a_dry_run_writes_nothing(store, capsys):
    con, csv_path = store
    day = sorted(_csv_rows(csv_path))[0]
    con.execute("update trial_log set actual_solar_kwh = 99.5 where operating_day = ?", (day,))
    con.commit()
    rc = repair.main(["--db-path", con.execute("pragma database_list").fetchone()[2],
                      "--csv", csv_path])
    out = capsys.readouterr().out
    assert rc == 1, out
    assert "actual_solar_kwh" in out and "DRY RUN" in out
    assert _store_value(con, day, "actual_solar_kwh") == 99.5, \
        "a dry run must not write"


def test_apply_restores_the_csv_value(store, capsys):
    con, csv_path = store
    day = sorted(_csv_rows(csv_path))[0]
    want = float(_csv_rows(csv_path)[day]["actual_solar_kwh"])
    con.execute("update trial_log set actual_solar_kwh = 99.5 where operating_day = ?", (day,))
    con.commit()
    rc = repair.main(["--db-path", con.execute("pragma database_list").fetchone()[2],
                      "--csv", csv_path, "--apply"])
    assert rc == 0, capsys.readouterr().out
    assert _store_value(con, day, "actual_solar_kwh") == pytest.approx(want)


def test_apply_is_idempotent(store, capsys):
    con, csv_path = store
    db = con.execute("pragma database_list").fetchone()[2]
    assert repair.main(["--db-path", db, "--csv", csv_path, "--apply"]) == 0
    capsys.readouterr()
    assert repair.main(["--db-path", db, "--csv", csv_path, "--apply"]) == 0
    assert "nothing to do" in capsys.readouterr().out


def test_a_missing_row_is_reinserted(store, capsys):
    con, csv_path = store
    day = sorted(_csv_rows(csv_path))[0]
    con.execute("delete from trial_log where operating_day = ?", (day,))
    con.commit()
    assert repair.main(["--db-path", con.execute("pragma database_list").fetchone()[2],
                        "--csv", csv_path, "--apply"]) == 0
    assert _store_value(con, day, "operating_day") == day


def test_an_orphan_is_reported_but_kept_without_the_flag(store, capsys):
    con, csv_path = store
    con.execute("insert into trial_log (operating_day, bank_epoch, actual_solar_kwh) "
                "values ('2026-10-12', 'unassigned', 12.92)")
    con.commit()
    rc = repair.main(["--db-path", con.execute("pragma database_list").fetchone()[2],
                      "--csv", csv_path])
    out = capsys.readouterr().out
    assert rc == 1, out
    assert "2026-10-12" in out and "--drop-orphans" in out
    assert _store_value(con, "2026-10-12", "operating_day") == "2026-10-12", \
        "an orphan is only deleted when the flag is passed"


def test_drop_orphans_deletes_the_phantom_row(store, capsys):
    con, csv_path = store
    con.execute("insert into trial_log (operating_day, bank_epoch, actual_solar_kwh) "
                "values ('2026-10-12', 'unassigned', 12.92)")
    con.commit()
    rc = repair.main(["--db-path", con.execute("pragma database_list").fetchone()[2],
                      "--csv", csv_path, "--apply", "--drop-orphans"])
    assert rc == 0, capsys.readouterr().out
    assert _store_value(con, "2026-10-12", "operating_day") is None


def test_a_flag_column_is_not_reported_as_a_difference(store, capsys):
    """The store holds 0/1 and the CSV holds 'False'/'True' for the same value."""
    con, csv_path = store
    day = sorted(_csv_rows(csv_path))[0]
    con.execute("update trial_log set floor_breach = 0, forecast_ok = 0 where operating_day = ?",
                (day,))
    con.commit()
    assert repair.main(["--db-path", con.execute("pragma database_list").fetchone()[2],
                        "--csv", csv_path]) == 0, capsys.readouterr().out


# --- the parity checker's mutable-state rule -------------------------------------

def _parity_args(con, store_sample):
    return ["--db-path", con.execute("pragma database_list").fetchone()[2],
            "--live-dir", store_sample,
            "--logs-dir", os.path.join(store_sample, "logs")]


def test_parity_ignores_mutable_state_that_moved_on(store, store_sample, monkeypatch, capsys):
    con, _ = store
    monkeypatch.setenv("LUXPOWER_FLAT_WRITE", "0")
    con.execute("update sync_state set last_good_soc = 99.0")
    con.commit()
    rc = parity.main(_parity_args(con, store_sample))
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "moved on since the flat files froze" in out


def test_parity_still_fails_on_a_missing_mutable_row(store, store_sample, monkeypatch, capsys):
    con, _ = store
    monkeypatch.setenv("LUXPOWER_FLAT_WRITE", "0")
    con.execute("delete from sync_state")
    con.commit()
    rc = parity.main(_parity_args(con, store_sample))
    assert rc == 2, capsys.readouterr().out


def test_parity_still_fails_on_an_append_only_table(store, store_sample, monkeypatch, capsys):
    con, csv_path = store
    monkeypatch.setenv("LUXPOWER_FLAT_WRITE", "0")
    day = sorted(_csv_rows(csv_path))[0]
    con.execute("update trial_log set actual_solar_kwh = 99.5 where operating_day = ?", (day,))
    con.commit()
    rc = parity.main(_parity_args(con, store_sample))
    out = capsys.readouterr().out
    assert rc == 2, out
    assert "trial_log" in out
