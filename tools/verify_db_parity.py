#!/usr/bin/env python3
"""P-64 stage 1: prove the SQLite mirror matches the flat files exactly.

Compares the deployed database against a fresh in-memory import of the same
sources, using the same mapping code (`luxpower_db`), table by table:

    /opt/hermes/.venv/bin/python3 tools/verify_db_parity.py
    /opt/hermes/.venv/bin/python3 tools/verify_db_parity.py --db-path /tmp/x.db

Exit codes: 0 parity, 2 discrepancies, 3 unusable database.
Run this before switching any reader to SQLite and again after the first live
dual-write pass; a mismatch means the mirror is wrong, not the CSV.
"""
from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import luxpower_db as ldb  # noqa: E402


def main(argv=None):
    flat_write = ldb.flat_write()
    if not flat_write:
        print("note: flat-file writes are disabled (P-64 stage 4), so the CSV/JSON\n"
              "      files are a frozen export; rows written since the switch will\n"
              "      show as db-only. Use this checker during dual-write only.",
              file=sys.stderr)

    ap = argparse.ArgumentParser(description="compare the SQLite store with the flat files")
    ap.add_argument("--db-path", default=ldb.db_path())
    ap.add_argument("--live-dir", default="/opt/data/scripts")
    ap.add_argument("--logs-dir", default="/opt/data/scripts/logs")
    ap.add_argument("--bank-epoch", default="unassigned")
    args = ap.parse_args(argv)

    if not os.path.exists(args.db_path):
        print(f"REFUSING: no database at {args.db_path}", file=sys.stderr)
        return 3
    con = ldb.connect(args.db_path)
    try:
        version = ldb.schema_version(con)
        if version != ldb.SCHEMA_VERSION:
            print(f"REFUSING: schema v{version}, expected v{ldb.SCHEMA_VERSION}", file=sys.stderr)
            return 3
        result, problems = ldb.parity(con, args.live_dir, args.logs_dir, args.bank_epoch)
    finally:
        con.close()

    # Missing or differing rows are always failures: the DB has to hold what the
    # flat file holds. Rows only in the DB mean one of two things, and the switch
    # tells them apart: during dual-write it is drift, after the switch it is just
    # what has been written since the flat files froze.
    #
    # Mutable state is the exception. sync_state, heartbeat_alert_state and
    # virtual_battery_state are overwritten in place, so once flat writes stop the
    # frozen file and the live row diverge by design - comparing them reports a
    # permanent failure that says nothing. A *missing* row is still a failure: that
    # is data the store never got.
    mutable = {"sync_state", "heartbeat_alert_state", "virtual_battery_state"}
    bad = 0
    db_only = 0
    moved_on = 0
    print(f"{'table':26} {'source':>7} {'missing':>8} {'differs':>8} {'db-only':>8}")
    for table, (src, missing, diffs, extra, samples) in result.items():
        bad += missing
        if not flat_write and table in mutable:
            moved_on += diffs
            diffs = 0
        else:
            bad += diffs
        db_only += extra
        print(f"{table:26} {src:7d} {missing:8d} {diffs:8d} {extra:8d}")
        for row_key, fields in samples:
            print(f"   e.g. {row_key}: {fields}")
    for problem in problems:
        print(f"WARN {problem}")
    if db_only and flat_write:
        bad += db_only
    elif db_only:
        print(f"note: {db_only} row(s) exist only in the store - written after the flat files froze")
    if moved_on:
        print(f"note: {moved_on} mutable-state row(s) moved on since the flat files froze "
              f"(not counted; a missing row still would be)")
    print("PARITY OK" if bad == 0 else f"PARITY FAILED: {bad} discrepancy(ies)")
    return 0 if bad == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
