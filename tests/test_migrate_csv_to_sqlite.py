#!/usr/bin/env python3
"""Tests for P-64: the v2 schema, the importer and the parity checker.

Run: /opt/hermes/.venv/bin/python3 tests/test_migrate_csv_to_sqlite.py
"""
import csv
import importlib.util
import os
import sqlite3
import tempfile

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
import sys
sys.path.insert(0, SCRIPTS)
import luxpower_common as lpc  # noqa: E402
import luxpower_db as ldb  # noqa: E402

PASSED, FAILED, SKIPPED = 0, 0, 0
SCHEMA = os.path.join(SCRIPTS, "docs", "db", "schema_v2.sql")
ETL = os.path.join(SCRIPTS, "tools", "migrate_csv_to_sqlite.py")
VERIFY = os.path.join(SCRIPTS, "tools", "verify_db_parity.py")
LIVE = os.environ.get("LUXPOWER_LIVE", "/opt/data/scripts")
LOGS = os.path.join(LIVE, "logs")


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


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def schema_checks():
    con = sqlite3.connect(":memory:")
    con.executescript(open(SCHEMA).read())
    check("user_version is 2", con.execute("pragma user_version").fetchone()[0] == 2)
    cols = [d[0] for d in con.execute("select * from v_optimizer_history_csv limit 0").description]
    check("history view equals HISTORY_CSV_FIELDS", cols == list(lpc.HISTORY_CSV_FIELDS),
          f"{len(cols)} vs {len(lpc.HISTORY_CSV_FIELDS)}")
    tcols = [d[0] for d in con.execute("select * from v_trial_csv limit 0").description]
    check("trial view keeps logged_at and export_err_pct",
          tcols[1] == "logged_at" and "export_err_pct" in tcols)
    info = {r[1]: r for r in con.execute("pragma table_info(trial_log)")}
    check("trial.logged_at is nullable (blank must be NULL, not '')", info["logged_at"][3] == 0)
    check("bank_epoch seed row exists",
          con.execute("select count(*) from bank_epoch where epoch='unassigned'").fetchone()[0] == 1)
    check("optimizer_history.bank_epoch references bank_epoch",
          [r[2] for r in con.execute("pragma foreign_key_list(optimizer_history)")] == ["bank_epoch"])
    try:
        con.execute("insert into optimizer_history(timestamp, execution_pass, operating_day, bank_epoch)"
                    " values ('2026-11-11T10:00:00+00:00','PASS_1_MORNING','11 Nov 2026','unassigned')")
        check("operating_day shape CHECK rejects free text", False)
    except sqlite3.IntegrityError:
        check("operating_day shape CHECK rejects free text", True)
    check("write_audit has no UNIQUE that could refuse an append",
          "UNIQUE" not in open(SCHEMA).read().split("CREATE TABLE IF NOT EXISTS write_audit")[1].split(");")[0])
    con.close()


def operating_day_checks():
    cases = [("2026-10-09T01:00:36+00:00", "2026-10-09", "02:00 BST is the same day"),
             ("2026-10-09T00:59:00+00:00", "2026-10-08", "01:59 BST is the previous day"),
             ("2026-12-09T02:00:00+00:00", "2026-12-09", "02:00 GMT is the same day"),
             ("2026-12-09T01:59:00+00:00", "2026-12-08", "01:59 GMT is the previous day")]
    for stamp, want, label in cases:
        check(label, ldb.operating_day(stamp) == want, f"{stamp} -> {ldb.operating_day(stamp)}")
    check("unparseable stamp returns None, not a 1970 sentinel", ldb.operating_day("nope") is None)


def import_checks():
    hist = os.path.join(LOGS, "luxpower_optimizer_history.csv")
    if not os.path.exists(hist):
        skip("import + parity", f"{hist} absent - not a live checkout")
        return
    tmp = tempfile.mkdtemp()
    db = os.path.join(tmp, "t.db")
    con = ldb.connect(db)
    ldb.ensure_schema(con)
    problems = []
    report, problems = ldb.import_all(con, LIVE, LOGS, "unassigned")
    con.commit()
    rows = {t: (read, keys, lost) for t, _, read, keys, lost, _ in report}
    check("every source key is stored", all(lost == 0 for _, _, lost in rows.values()), rows)
    check("history import keeps every run", rows["optimizer_history"][0] == rows["optimizer_history"][1],
          rows["optimizer_history"])
    multi = con.execute("select operating_day, execution_pass, count(*) c from optimizer_history"
                        " group by 1,2 having c>1 limit 1").fetchone()
    check("a re-run of one pass is a separate row", multi is not None)
    check("no row landed on the 1970 sentinel",
          con.execute("select count(*) from optimizer_history where operating_day='1970-01-01'").fetchone()[0] == 0)
    trial_ts = [r[0] for r in con.execute("select logged_at from trial_log")]
    check("trial logged_at is populated (not the old empty-string bug)",
          all(t for t in trial_ts), trial_ts)
    check("trial export_err_pct survived",
          any(r[0] is not None for r in con.execute("select export_err_pct from trial_log")))
    raws = con.execute("select count(*), count(distinct raw_json) from write_audit").fetchone()
    check("every audit line is stored verbatim", raws[0] == raws[1] and raws[0] > 0, raws)
    check("shape-specific audit keys survive",
          con.execute("select count(*) from write_audit where extra_json like '%changed%'").fetchone()[0] == 1)
    result, _ = ldb.parity(con, LIVE, LOGS, "unassigned")
    bad = sum(m + d + e for _, m, d, e, _ in result.values())
    check("parity between DB and sources is exact", bad == 0, result)

    # The checker must fail when the DB disagrees: delete one history row.
    con.execute("delete from optimizer_history where rowid = (select min(rowid) from optimizer_history)")
    con.commit()
    result, _ = ldb.parity(con, LIVE, LOGS, "unassigned")
    check("parity detects a missing row",
          result["optimizer_history"][1] == 1, result["optimizer_history"][:2])

    # CLI surface
    etl = load("etl", ETL)
    rc = etl.main(["--verify-only", "--db-path", db])
    check("--verify-only exits 2 on a discrepancy", rc == 2, f"rc={rc}")
    con.execute("delete from optimizer_history")
    con.commit()
    rc = etl.main(["--apply", "--db-path", db, "--bank-epoch", "unassigned"])
    check("a full re-import repairs the DB", rc == 0, f"rc={rc}")
    check("re-import restores every history run",
          con.execute("select count(*) from optimizer_history").fetchone()[0] == rows["optimizer_history"][0])
    con.close()

    # A row that cannot be parsed is reported, never stored.
    con = ldb.connect(os.path.join(tmp, "bad.db"))
    ldb.ensure_schema(con)
    badcsv = os.path.join(tmp, "luxpower_optimizer_history.csv")
    with open(badcsv, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(lpc.HISTORY_CSV_FIELDS))
        w.writeheader()
        w.writerow({"timestamp": "2026-10-08T11:29:00+00:00", "execution_pass": "PASS_1_MORNING"})
        w.writerow({"timestamp": "not-a-timestamp", "execution_pass": "PASS_1_MORNING"})
    problems = []
    read, keys = ldb.import_history(con, badcsv, "unassigned", problems)
    check("unparseable rows are reported, not silently dropped",
          read == 2 and len(keys) == 1 and len(problems) == 1, (read, keys, problems))
    con.close()


def main():
    schema_checks()
    operating_day_checks()
    import_checks()
    print()
    if FAILED:
        print(f"=== {FAILED} FAILED, {PASSED} passed, {SKIPPED} skipped ===")
        return 1
    print(f"=== ALL {PASSED} SQLITE TESTS PASSED ({SKIPPED} skipped) ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
