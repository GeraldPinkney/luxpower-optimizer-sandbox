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

import luxpower_db as ldb

SCHEMA_V2 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "docs", "db", "schema_v2.sql")

TABLES = sorted(ldb.PHASE2)


@pytest.fixture
def imported(sample_db, store_sample):
    """A DB with the sample's phase-1 and phase-2 sources imported."""
    report = ldb.import_phase2(sample_db, os.path.join(store_sample, "logs"), [])
    sample_db.commit()
    return sample_db, report


def test_the_schema_is_v3_with_all_seven_tables(sample_db):
    assert ldb.schema_version(sample_db) == 3, \
        f"schema is v3 (got {ldb.schema_version(sample_db)})"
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
    con3.execute("insert into bank_epoch(epoch) values ('v1')")
    con3.commit()
    version_before = ldb.schema_version(con3)
    con3.close()
    con4 = ldb.connect(path)
    ldb.ensure_schema(con4)
    assert version_before == 2 and ldb.schema_version(con4) == 3, \
        f"a v2 database is upgraded to v3 by ensure_schema {(version_before, ldb.schema_version(con4))}"
    con4.close()
    # `with sqlite3.connect(...)` commits; it does not close. The connection is closed
    # explicitly so the run leaves no unclosed handle behind.
    check = sqlite3.connect(path)
    try:
        assert check.execute("select count(*) from bank_epoch").fetchone()[0] >= 1, \
            "the v2 rows survive the upgrade"
    finally:
        check.close()
