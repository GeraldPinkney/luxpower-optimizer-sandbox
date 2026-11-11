#!/usr/bin/env python3
"""P-64 phase 1: migrate the optimizer flat files into the SQLite store.

Read-only on every source. The mapping lives in `luxpower_db`, the same module the
live mirror and the parity checker use, so the ETL cannot drift from them.

    # dry run: throwaway DB, prints the reconciliation table
    /opt/hermes/.venv/bin/python3 tools/migrate_csv_to_sqlite.py

    # real run
    /opt/hermes/.venv/bin/python3 tools/migrate_csv_to_sqlite.py --apply \
        --db-path /opt/data/scripts/logs/luxpower.db --bank-epoch unassigned

    # compare an existing DB against the flat files, no writes
    /opt/hermes/.venv/bin/python3 tools/migrate_csv_to_sqlite.py --verify-only

Every source row must be accounted for: a run that stored fewer keys than it read
exits non-zero and names the missing keys. `--allow-loss` exists for a deliberate
partial import and records itself as such in migration_run.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import luxpower_db as ldb  # noqa: E402

TOOL_VERSION = "p64-etl-2"
LIVE = "/opt/data/scripts"
LOGS = os.path.join(LIVE, "logs")
SCRATCH = "/opt/data/cache/scratch/p64_dryrun.db"


def _check_version(con):
    version = ldb.schema_version(con)
    # v2 databases are upgraded in place by ensure_schema (additive only).
    if version not in (0, 2, ldb.SCHEMA_VERSION):
        print(f"REFUSING: {ldb.db_path()} is schema v{version}, this tool writes v{ldb.SCHEMA_VERSION}.",
              file=sys.stderr)
        return False
    return True


def _record_runs(con, report):
    for table, source, read, keys, missing, status in report:
        con.execute(
            "insert into migration_run (run_at, tool_version, source_path, source_rows,"
            " stored_rows, lost_rows, status, detail_json) values (?,?,?,?,?,?,?,?)",
            (ldb.dt.datetime.now(ldb.dt.timezone.utc).replace(microsecond=0).isoformat(),
             TOOL_VERSION, source, read, keys, missing,
             "ok" if missing == 0 else "LOST", json.dumps({"table": table})))


def main(argv=None):
    ap = argparse.ArgumentParser(description="P-64: migrate optimizer flat files into SQLite")
    ap.add_argument("--apply", action="store_true", help="write to --db-path (default: throwaway dry run)")
    ap.add_argument("--db-path", default=ldb.db_path())
    ap.add_argument("--bank-epoch", default="unassigned",
                    help="bank_epoch stamped on imported rows; 'unassigned' until the owner confirms one")
    ap.add_argument("--live-dir", default=LIVE, help="live checkout holding dot-state JSON")
    ap.add_argument("--logs-dir", default=LOGS, help="directory holding the CSV/log artifacts")
    ap.add_argument("--allow-loss", action="store_true", help="record a deliberate partial import instead of failing")
    ap.add_argument("--verify-only", action="store_true", help="compare an existing DB with the sources, write nothing")
    args = ap.parse_args(argv)

    if args.verify_only:
        if not os.path.exists(args.db_path):
            print(f"REFUSING: no database at {args.db_path}", file=sys.stderr)
            return 3
        con = ldb.connect(args.db_path)
        try:
            if not _check_version(con):
                return 3
            result, problems = ldb.parity(con, args.live_dir, args.logs_dir, args.bank_epoch)
        finally:
            con.close()
        bad = 0
        print(f"{'table':26} {'source':>7} {'missing':>8} {'differs':>8} {'db-only':>8}")
        for table, (src, missing, diffs, extra, samples) in result.items():
            bad += missing + diffs + extra
            print(f"{table:26} {src:7d} {missing:8d} {diffs:8d} {extra:8d}")
            for sample in samples:
                print(f"   e.g. {sample[0]}: {sample[1]}")
        for problem in problems:
            print(f"WARN {problem}")
        print("PARITY OK" if bad == 0 else f"PARITY FAILED: {bad} discrepancy(ies)")
        return 0 if bad == 0 else 2

    db_path = args.db_path if args.apply else SCRATCH
    if args.apply:
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    else:
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(db_path + suffix):
                os.remove(db_path + suffix)

    con = ldb.connect(db_path)
    try:
        if args.apply and os.path.exists(db_path) and not _check_version(con):
            return 3
        ldb.ensure_schema(con)
        if args.bank_epoch and args.bank_epoch != "unassigned":
            con.execute("insert or ignore into bank_epoch (epoch, starts_on, notes) values (?,?,?)",
                        (args.bank_epoch, None, "created by migrate_csv_to_sqlite"))
        report, problems = ldb.import_all(con, args.live_dir, args.logs_dir, args.bank_epoch)
        lost = sum(row[4] for row in report)
        _record_runs(con, report)
        if args.apply:
            con.commit()
        else:
            con.rollback()

        print(f"P-64 migration {'APPLIED to ' + db_path if args.apply else 'DRY RUN (no writes kept)'}"
              f"  bank_epoch={args.bank_epoch}")
        print(f"{'table':26} {'source':38} {'read':>5} {'keys':>5} {'lost':>5}  status")
        for table, source, read, keys, missing, status in report:
            print(f"{table:26} {source:38} {read:5d} {keys:5d} {missing:5d}  {status}")
        for problem in problems:
            print(f"WARN {problem}")
        if not args.apply:
            con.close()
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(db_path + suffix)
                except OSError:
                    pass
            con = None
        if lost and not args.allow_loss:
            print(f"FAIL: {lost} source key(s) not stored; use --allow-loss only if intended", file=sys.stderr)
            return 1
        return 0
    except sqlite3.Error as exc:
        con.rollback()
        print(f"SQLITE ERROR: {exc}", file=sys.stderr)
        return 2
    finally:
        if con is not None:
            con.close()


if __name__ == "__main__":
    sys.exit(main())
