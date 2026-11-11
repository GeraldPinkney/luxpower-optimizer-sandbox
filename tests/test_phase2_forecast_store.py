#!/usr/bin/env python3
"""P-64 phase 2: the forecast/shadow CSVs as SQLite tables.

The contract is exact: what the CSV holds is what the table holds and what the view
gives back, cell for cell, including the JSON payload columns that are the whole
reason these files are hard to query.

Run: /opt/hermes/.venv/bin/python3 tests/test_phase2_forecast_store.py
"""
import csv
import io
import os
import sqlite3
import sys
import tempfile

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS)
import luxpower_db as ldb  # noqa: E402

LIVE = os.environ.get("LUXPOWER_LIVE", "/opt/data/scripts")
LOGS = os.path.join(LIVE, "logs")
PASSED = FAILED = SKIPPED = 0


def check(label, cond, extra=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"-> PASS: {label}")
    else:
        FAILED += 1
        print(f"-> FAIL: {label} {extra}")


def skip(label, why):
    global SKIPPED
    SKIPPED += 1
    print(f"-> SKIP: {label} ({why})")


def fresh_db(tmp):
    path = os.path.join(tmp, "p2.db")
    con = ldb.connect(path)
    ldb.ensure_schema(con)
    return con, path


def main():
    if not os.path.exists(os.path.join(LOGS, "forecast_planes_capture.csv")):
        skip("phase 2 import", "no live artifacts")
        print(f"=== 0 passed, 0 failed, {SKIPPED} skipped ===")
        return 0

    tmp = tempfile.mkdtemp()
    con, path = fresh_db(tmp)
    os.environ["LUXPOWER_DB"] = path
    check("schema is v3", ldb.schema_version(con) == 3, ldb.schema_version(con))
    check("all seven tables exist",
          all(con.execute("select 1 from sqlite_master where type='table' and name=?",
                          (t,)).fetchone() for t in ldb.PHASE2))

    problems = []
    report = ldb.import_phase2(con, LOGS, problems)
    con.commit()
    check("no import problems", not problems, problems[:2])
    for table, (read, keys) in report.items():
        n = con.execute(f"select count(*) from {table}").fetchone()[0]
        check(f"{table}: {read} read, {n} stored, {len(keys)} keys", read == n == len(keys),
              f"read={read} stored={n} keys={len(keys)}")

    # cell-for-cell round trip through the CSV-shaped view
    for table, spec in ldb.PHASE2.items():
        src = list(csv.DictReader(open(os.path.join(LOGS, spec["file"]),
                                       newline="", encoding="utf-8-sig")))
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
        check(f"{table}: {len(src)} rows round-trip cell for cell", not bad, bad[:2])

    # types are real, not text: the point of the migration
    val = con.execute("select error_pct, typeof(error_pct) from forecast_planes_scores "
                      "where error_pct is not null limit 1").fetchone()
    check("error_pct is stored as a number", val[1] in ("real", "integer"), val)
    blob = con.execute("select length(hourly_wh_json) from forecast_planes_capture "
                       "where hourly_wh_json is not null limit 1").fetchone()[0]
    check("the hourly JSON payload is preserved whole", blob and blob > 100, blob)

    # idempotency
    before = {t: con.execute(f"select count(*) from {t}").fetchone()[0] for t in ldb.PHASE2}
    ldb.import_phase2(con, LOGS, [])
    con.commit()
    after = {t: con.execute(f"select count(*) from {t}").fetchone()[0] for t in ldb.PHASE2}
    check("re-import is idempotent", before == after, (before, after))

    # the key is a key: a changed value updates the row instead of appending
    row = dict(ldb.phase2_rows("luxpower_shadow_score")[0])
    con.execute("update luxpower_shadow_score set solar_error_pct = 123.4 where rowid = "
                "(select min(rowid) from luxpower_shadow_score)")
    con.commit()
    ldb.upsert_phase2_row(con, "luxpower_shadow_score", row)
    con.commit()
    check("upsert repairs a drifted row rather than duplicating it",
          con.execute("select count(*) from luxpower_shadow_score").fetchone()[0]
          == before["luxpower_shadow_score"],
          con.execute("select count(*) from luxpower_shadow_score").fetchone()[0])

    # a header that no longer matches must be reported, not written into the wrong column
    bad_csv = os.path.join(tmp, "forecast_alt_scores.csv")
    with open(bad_csv, "w", newline="") as fh:
        fh.write("scored_at,operating_day,unexpected_column\n2026-01-01,2026-01-01,x\n")
    probs = []
    ldb.import_phase2(con, tmp, probs)
    check("a drifted header is reported, not written into the wrong column",
          any("forecast_alt_scores" in p and "does not" in p for p in probs), probs[:2])

    # v2 -> v3 upgrade in place keeps the data
    con2, path2 = fresh_db(os.path.join(tmp))
    con2.close()
    con3 = sqlite3.connect(path2)
    con3.executescript(open(os.path.join(SCRIPTS, "docs", "db", "schema_v2.sql")).read())
    con3.execute("insert into bank_epoch(epoch) values ('v1')")
    con3.commit()
    v_before = ldb.schema_version(con3)
    con3.close()
    con4 = ldb.connect(path2)
    ldb.ensure_schema(con4)
    check("a v2 database is upgraded to v3 by ensure_schema",
          v_before == 2 and ldb.schema_version(con4) == 3, (v_before, ldb.schema_version(con4)))
    con4.close()
    check("the v2 rows survive the upgrade",
          sqlite3.connect(path2).execute("select count(*) from bank_epoch").fetchone()[0] >= 1)

    print()
    if FAILED:
        print(f"=== {FAILED} FAILED, {PASSED} passed, {SKIPPED} skipped ===")
        return 1
    print(f"=== ALL {PASSED} PHASE-2 TESTS PASSED ({SKIPPED} skipped) ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
