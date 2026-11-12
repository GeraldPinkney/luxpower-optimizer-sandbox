#!/usr/bin/env python3
"""Tests for P-64: the v2 schema, the importer and the parity checker.

Converted from the script-style runner (TASK-42). Two changes, both about what the suite
reads rather than what it asserts:

  * the import/parity cases ran against the deployment tree and skipped on a clean
    checkout; they now run against tests/fixtures/store_sample, so they always execute
    and the row shapes are fixed and reviewable (see that directory's README).
  * the schema and operating_day cases never needed a checkout at all; each case now
    builds its own DB instead of sharing one temp dir down a linear chain.
"""
import csv
import importlib.util
import os
import sqlite3

import pytest

import luxpower_common as lpc
import luxpower_db as ldb

SCHEMA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "docs", "db", "schema_v2.sql")
TOOLS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools")
ETL = os.path.join(TOOLS, "migrate_csv_to_sqlite.py")


def load_tool(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def schema():
    """The v2 schema in memory, from the checked-in DDL."""
    con = sqlite3.connect(":memory:")
    with open(SCHEMA, encoding="utf-8") as fh:
        con.executescript(fh.read())
    yield con
    con.close()


# --- schema ----------------------------------------------------------------------

def test_the_v2_schema_has_the_views_and_keys_the_readers_need(schema):
    assert schema.execute("pragma user_version").fetchone()[0] == 2, "user_version is 2"
    cols = [d[0] for d in schema.execute("select * from v_optimizer_history_csv limit 0").description]
    assert cols == list(lpc.HISTORY_CSV_FIELDS), \
        f"history view equals HISTORY_CSV_FIELDS ({len(cols)} vs {len(lpc.HISTORY_CSV_FIELDS)})"
    tcols = [d[0] for d in schema.execute("select * from v_trial_csv limit 0").description]
    assert tcols[1] == "logged_at" and "export_err_pct" in tcols, \
        "trial view keeps logged_at and export_err_pct"
    info = {r[1]: r for r in schema.execute("pragma table_info(trial_log)")}
    assert info["logged_at"][3] == 0, "trial.logged_at is nullable (blank must be NULL, not '')"
    assert schema.execute("select count(*) from bank_epoch where epoch='unassigned'"
                          ).fetchone()[0] == 1, "bank_epoch seed row exists"
    assert [r[2] for r in schema.execute("pragma foreign_key_list(optimizer_history)")] == ["bank_epoch"], \
        "optimizer_history.bank_epoch references bank_epoch"


def test_the_schema_refuses_what_it_must_and_nothing_more(schema):
    try:
        schema.execute("insert into optimizer_history(timestamp, execution_pass, operating_day, bank_epoch)"
                       " values ('2026-11-11T10:00:00+00:00','PASS_1_MORNING','11 Nov 2026','unassigned')")
    except sqlite3.IntegrityError:
        pass
    else:
        pytest.fail("operating_day shape CHECK rejects free text")
    with open(SCHEMA, encoding="utf-8") as fh:
        audit = fh.read().split("CREATE TABLE IF NOT EXISTS write_audit")[1].split(");")[0]
    assert "UNIQUE" not in audit, "write_audit has no UNIQUE that could refuse an append"


# --- operating day ---------------------------------------------------------------

@pytest.mark.parametrize("stamp, want, label", [
    ("2026-10-09T01:00:36+00:00", "2026-10-09", "02:00 BST is the same day"),
    ("2026-10-09T00:59:00+00:00", "2026-10-08", "01:59 BST is the previous day"),
    ("2026-12-09T02:00:00+00:00", "2026-12-09", "02:00 GMT is the same day"),
    ("2026-12-09T01:59:00+00:00", "2026-12-08", "01:59 GMT is the previous day"),
])
def test_the_operating_day_starts_at_two_local(stamp, want, label):
    assert ldb.operating_day(stamp) == want, label


def test_an_unparseable_stamp_is_none_not_a_sentinel():
    assert ldb.operating_day("nope") is None, \
        "unparseable stamp returns None, not a 1970 sentinel"


# --- import ----------------------------------------------------------------------

def test_the_importer_stores_every_source_key(seeded_sample_db):
    con, report = seeded_sample_db
    rows = {t: (read, keys, lost) for t, _, read, keys, lost, _ in report}
    assert all(lost == 0 for _, _, lost in rows.values()), \
        f"every source key is stored {rows}"
    assert rows["optimizer_history"][0] == rows["optimizer_history"][1], \
        f"history import keeps every run {rows['optimizer_history']}"
    multi = con.execute("select operating_day, execution_pass, count(*) c from optimizer_history"
                        " group by 1,2 having c>1 limit 1").fetchone()
    assert multi is not None, "a re-run of one pass is a separate row"


def test_the_importer_keeps_the_values_that_used_to_be_lost(seeded_sample_db):
    con, _ = seeded_sample_db
    assert con.execute("select count(*) from optimizer_history where operating_day='1970-01-01'"
                       ).fetchone()[0] == 0, "no row landed on the 1970 sentinel"
    trial_ts = [r[0] for r in con.execute("select logged_at from trial_log")]
    assert all(trial_ts), f"trial logged_at is populated (not the old empty-string bug) {trial_ts}"
    assert any(r[0] is not None for r in con.execute("select export_err_pct from trial_log")), \
        "trial export_err_pct survived"


def test_the_audit_log_is_stored_verbatim_and_keeps_its_shapes(seeded_sample_db):
    con, _ = seeded_sample_db
    raws = con.execute("select count(*), count(distinct raw_json) from write_audit").fetchone()
    assert raws[0] == raws[1] and raws[0] > 0, f"every audit line is stored verbatim {raws}"
    assert con.execute("select count(*) from write_audit where extra_json like '%changed%'"
                       ).fetchone()[0] == 1, "shape-specific audit keys survive"


def test_parity_is_exact_and_detects_a_missing_row(seeded_sample_db, store_sample):
    con, report = seeded_sample_db
    logs = os.path.join(store_sample, "logs")
    result, _ = ldb.parity(con, store_sample, logs, "unassigned")
    bad = sum(m + d + e for _, m, d, e, _ in result.values())
    assert bad == 0, f"parity between DB and sources is exact {result}"
    # The checker must fail when the DB disagrees: delete one history row.
    con.execute("delete from optimizer_history where rowid = (select min(rowid) from optimizer_history)")
    con.commit()
    result, _ = ldb.parity(con, store_sample, logs, "unassigned")
    assert result["optimizer_history"][1] == 1, \
        f"parity detects a missing row {result['optimizer_history'][:2]}"


def test_the_cli_verifies_and_repairs(seeded_sample_db, store_sample, tmp_path):
    con, report = seeded_sample_db
    rows = {t: (read, keys, lost) for t, _, read, keys, lost, _ in report}
    db = os.environ["LUXPOWER_DB"]
    logs = os.path.join(store_sample, "logs")
    etl = load_tool("etl", ETL)
    con.execute("delete from optimizer_history where rowid = (select min(rowid) from optimizer_history)")
    con.commit()
    rc = etl.main(["--verify-only", "--db-path", db, "--live-dir", store_sample, "--logs-dir", logs])
    assert rc == 2, f"--verify-only exits 2 on a discrepancy (rc={rc})"
    con.execute("delete from optimizer_history")
    con.commit()
    rc = etl.main(["--apply", "--db-path", db, "--bank-epoch", "unassigned",
                   "--live-dir", store_sample, "--logs-dir", logs])
    assert rc == 0, f"a full re-import repairs the DB (rc={rc})"
    assert con.execute("select count(*) from optimizer_history").fetchone()[0] == \
        rows["optimizer_history"][0], "re-import restores every history run"


def test_unparseable_rows_are_reported_not_silently_dropped(sample_db, tmp_path):
    con = sample_db
    badcsv = tmp_path / "luxpower_optimizer_history.csv"
    with open(badcsv, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(lpc.HISTORY_CSV_FIELDS))
        writer.writeheader()
        writer.writerow({"timestamp": "2026-10-08T11:29:00+00:00", "execution_pass": "PASS_1_MORNING"})
        writer.writerow({"timestamp": "not-a-timestamp", "execution_pass": "PASS_1_MORNING"})
    problems = []
    read, keys = ldb.import_history(con, str(badcsv), "unassigned", problems)
    assert read == 2 and len(keys) == 1 and len(problems) == 1, \
        f"unparseable rows are reported, not silently dropped {(read, keys, problems)}"


# --- the live tree, deliberately ---------------------------------------------------

@pytest.mark.liveseed
def test_the_live_tree_still_imports_cleanly(tmp_path, monkeypatch):
    """The sample is frozen, so this is the one check that sees today's real artifacts.

    Read-only against LUXPOWER_LIVE and it skips when there is no deployment tree. It
    asserts on the import's own report rather than running parity against a second
    import, because the cron writes those files while a run is in progress and a
    two-import comparison would race it.
    """
    live = os.environ.get("LUXPOWER_LIVE", "/opt/data/scripts")
    if not os.path.exists(os.path.join(live, "logs", "luxpower_optimizer_history.csv")):
        pytest.skip(f"no deployment tree at {live}")
    path = str(tmp_path / "live.db")
    con = ldb.connect(path)
    ldb.ensure_schema(con)
    monkeypatch.setenv("LUXPOWER_DB", path)
    report, problems = ldb.import_all(con, live, os.path.join(live, "logs"), "unassigned")
    con.commit()
    rows = {t: (read, keys, lost) for t, _, read, keys, lost, _ in report if read}
    assert not problems, f"the live tree imports without problems {problems[:2]}"
    assert all(lost == 0 for _, _, lost in rows.values()), \
        f"every live source key is stored {rows}"
    con.close()
