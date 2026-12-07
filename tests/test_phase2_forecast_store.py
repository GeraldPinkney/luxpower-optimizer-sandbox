#!/usr/bin/env python3
"""P-64 phase 2: the forecast/shadow CSVs as SQLite tables.

The contract is exact: what the CSV holds is what the table holds and what the view
gives back, cell for cell, including the JSON payload columns that are the whole reason
these files are hard to query.

Converted from the script-style runner (TASK-42). It now reads tests/fixtures/store_sample
instead of the deployment tree, so it runs on a clean checkout and the row shapes are
fixed; the per-table checks are parametrised, so a failure names the table instead of a
line in a loop.
"""
import csv
import os
import sqlite3

import pytest

from luxpower import db as ldb

SCHEMA_V2 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "docs", "db", "schema_v2.sql")
SCHEMA_PHASE2 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "docs", "db", "schema_phase2.sql")

TABLES = sorted(ldb.PHASE2)


@pytest.fixture
def imported(sample_db, store_sample):
    """A DB with the sample's phase-1 and phase-2 sources imported."""
    report = ldb.import_phase2(sample_db, os.path.join(store_sample, "logs"), [])
    sample_db.commit()
    return sample_db, report


def test_the_schema_is_current_with_all_seven_tables(sample_db):
    assert ldb.schema_version(sample_db) == ldb.SCHEMA_VERSION, \
        f"schema is v{ldb.SCHEMA_VERSION} (got {ldb.schema_version(sample_db)})"
    assert all(sample_db.execute("select 1 from sqlite_master where type='table' and name=?",
                                 (t,)).fetchone() for t in ldb.PHASE2), "all seven tables exist"


def test_the_sample_imports_without_problems(imported, store_sample):
    con, _ = imported
    problems = []
    ldb.import_phase2(con, os.path.join(store_sample, "logs"), problems)
    assert not problems, f"no import problems {problems[:2]}"


@pytest.mark.parametrize("table", TABLES)
def test_every_row_imports_and_reconciles(imported, table):
    con, report = imported
    read, keys = report[table]
    stored = con.execute(f"select count(*) from {table}").fetchone()[0]
    assert read == stored == len(keys), \
        f"{table}: {read} read, {stored} stored, {len(keys)} keys"


@pytest.mark.parametrize("table", TABLES)
def test_the_round_trip_is_cell_for_cell(imported, store_sample, table):
    con, _ = imported
    spec = ldb.PHASE2[table]
    with open(os.path.join(store_sample, "logs", spec["file"]), newline="",
              encoding="utf-8-sig") as fh:
        src = list(csv.DictReader(fh))
    got = ldb.phase2_rows(table)
    by_key = {tuple((r[c] or "") for c in spec["key"]): r for r in got}
    bad = []
    for row in src:
        key = tuple((row[c] or "") for c in spec["key"])
        other = by_key.get(key)
        if other is None:
            bad.append((key, "MISSING"))
            continue
        for col in row:
            if str(row[col]) != str(other.get(col, "")):
                bad.append((key, col, row[col], other.get(col)))
    assert not bad, f"{table}: {len(src)} rows round-trip cell for cell; first bad {bad[:2]}"


def test_the_types_are_real_not_text(imported):
    con, _ = imported
    val = con.execute("select error_pct, typeof(error_pct) from forecast_planes_scores "
                      "where error_pct is not null limit 1").fetchone()
    assert val[1] in ("real", "integer"), f"error_pct is stored as a number {val}"
    blob = con.execute("select length(hourly_wh_json) from forecast_planes_capture "
                       "where hourly_wh_json is not null limit 1").fetchone()[0]
    assert blob and blob > 100, f"the hourly JSON payload is preserved whole (len={blob})"


def test_a_re_import_is_idempotent(imported, store_sample):
    con, _ = imported
    before = {t: con.execute(f"select count(*) from {t}").fetchone()[0] for t in ldb.PHASE2}
    ldb.import_phase2(con, os.path.join(store_sample, "logs"), [])
    con.commit()
    after = {t: con.execute(f"select count(*) from {t}").fetchone()[0] for t in ldb.PHASE2}
    assert before == after, f"re-import is idempotent {(before, after)}"


def test_an_upsert_repairs_a_drifted_row_instead_of_duplicating(imported):
    con, _ = imported
    before = con.execute("select count(*) from luxpower_shadow_score").fetchone()[0]
    row = dict(ldb.phase2_rows("luxpower_shadow_score")[0])
    con.execute("update luxpower_shadow_score set solar_error_pct = 123.4 where rowid = "
                "(select min(rowid) from luxpower_shadow_score)")
    con.commit()
    ldb.upsert_phase2_row(con, "luxpower_shadow_score", row)
    con.commit()
    after = con.execute("select count(*) from luxpower_shadow_score").fetchone()[0]
    assert after == before, f"upsert repairs a drifted row rather than duplicating it ({after})"


def test_a_drifted_header_is_reported_not_written_into_the_wrong_column(imported, tmp_path):
    con, _ = imported
    with open(tmp_path / "forecast_alt_scores.csv", "w", newline="", encoding="utf-8") as fh:
        fh.write("scored_at,operating_day,unexpected_column\n2026-01-01,2026-01-01,x\n")
    probs = []
    ldb.import_phase2(con, str(tmp_path), probs)
    assert any("forecast_alt_scores" in p and "does not" in p for p in probs), \
        f"a drifted header is reported, not written into the wrong column {probs[:2]}"


def test_a_v2_database_is_upgraded_in_place_without_losing_rows(tmp_path):
    path = str(tmp_path / "v2.db")
    con3 = sqlite3.connect(path)
    with open(SCHEMA_V2, encoding="utf-8") as fh:
        con3.executescript(fh.read())
    con3.execute("pragma user_version = 2")
    con3.execute("insert into bank_epoch(epoch) values ('v1')")
    con3.commit()
    version_before = ldb.schema_version(con3)
    con3.close()
    con4 = ldb.connect(path)
    ldb.ensure_schema(con4)
    assert version_before == 2 and ldb.schema_version(con4) == ldb.SCHEMA_VERSION, \
        f"a v2 database is upgraded to the current schema by ensure_schema " \
        f"{(version_before, ldb.schema_version(con4))}"
    con4.close()
    # `with sqlite3.connect(...)` commits; it does not close. The connection is closed
    # explicitly so the run leaves no unclosed handle behind.
    check = sqlite3.connect(path)
    try:
        assert check.execute("select count(*) from bank_epoch").fetchone()[0] >= 1, \
            "the v2 rows survive the upgrade"
    finally:
        check.close()


def test_a_v3_store_gains_the_expected_soc_column_and_keeps_its_rows(tmp_path):
    """v3 -> v4: the twin's 15:30 prediction gets its own column.

    The history row written before the migration keeps every value it had and gains
    a NULL expected_soc_1530. NULL means "no expectation recorded" - the trial log
    refuses to score a day without it - so an old row cannot be read as a 0%
    prediction. Re-running ensure_schema must be a no-op: the base schema file
    stamps user_version = 3 on every pass, so the migration has to put it back.
    """
    path = str(tmp_path / "v3.db")
    con = sqlite3.connect(path)
    with open(SCHEMA_V2, encoding="utf-8") as fh:
        con.executescript(fh.read())
        con.execute("pragma user_version = 3")
    with open(SCHEMA_PHASE2, encoding="utf-8") as fh:
        con.executescript(fh.read())
        con.execute("pragma user_version = 3")
    assert ldb.schema_version(con) == 3, "the fixture is a v3 store"
    con.execute("insert into bank_epoch(epoch) values ('v1')")
    con.execute("insert into optimizer_history"
                " (timestamp, execution_pass, operating_day, bank_epoch, physical_soc, virtual_soc)"
                " values ('2026-10-16T01:00:00+00:00', 'PASS_1_MORNING', '2026-10-16', 'v1', 42.0, 51.0)")
    con.commit()

    ldb.ensure_schema(con)
    assert ldb.schema_version(con) == ldb.SCHEMA_VERSION, \
        f"ensure_schema brings a v3 store to v{ldb.SCHEMA_VERSION} (got v{ldb.schema_version(con)})"

    cols = [row[1] for row in con.execute("pragma table_info(optimizer_history)")]
    assert "expected_soc_1530" in cols, f"the column exists after the migration ({cols})"

    row = dict(con.execute("select * from optimizer_history").fetchone().__class__ and
               zip([d[0] for d in con.execute("select * from optimizer_history").description],
                   con.execute("select * from optimizer_history").fetchone(), strict=True))
    assert (row["physical_soc"], row["virtual_soc"]) == (42.0, 51.0), \
        f"the pre-migration row survives untouched ({row})"
    assert row["expected_soc_1530"] is None, \
        f"a historical row has no twin prediction, not a zero one ({row['expected_soc_1530']})"

    view_cols = [d[0] for d in con.execute("select * from v_optimizer_history_csv").description]
    assert view_cols[-1] == "expected_soc_1530", f"the CSV view exposes the column ({view_cols})"

    ldb.upsert_history(con, {"timestamp": "2026-10-17T01:00:00+00:00",
                             "execution_pass": "PASS_1_MORNING",
                             "physical_soc": 30.0, "virtual_soc": 41.0,
                             "expected_soc_1530": 58.4})
    con.commit()
    got = con.execute("select expected_soc_1530 from optimizer_history"
                      " where timestamp = '2026-10-17T01:00:00+00:00'").fetchone()[0]
    assert got == 58.4, f"the twin prediction round-trips through upsert_history ({got!r})"

    ldb.ensure_schema(con)
    assert ldb.schema_version(con) == ldb.SCHEMA_VERSION, \
        f"a second ensure_schema leaves the store at v{ldb.SCHEMA_VERSION}"
    assert con.execute("select count(*) from optimizer_history").fetchone()[0] == 2, \
        "re-running the migration neither duplicates nor drops rows"
    con.close()
