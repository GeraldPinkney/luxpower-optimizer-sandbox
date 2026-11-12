#!/usr/bin/env python3
"""Compare the SQLite store against the frozen flat-file archive.

Since TASK-54 the store is the only writer, so the CSVs and JSON files are a frozen
export: rows written after the switch exist only in the store, and mutable state
(sync_state, heartbeat_alert_state, virtual_battery_state) has moved on by design.

That leaves one comparison worth making, and it is the one that caught TASK-57: an
append-only table must still hold exactly what the archive holds. A missing row or a
differing value means the store lost or mangled data the archive still has.

    /opt/hermes/.venv/bin/python3 tools/verify_db_parity.py
    /opt/hermes/.venv/bin/python3 tools/verify_db_parity.py --db-path /tmp/x.db

Exit codes: 0 parity, 2 discrepancies, 3 unusable database.
"""
from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import luxpower_db as ldb  # noqa: E402

# Overwritten in place, so the frozen file and the live row diverge by design once
# flat writes stop. A *missing* row is still a failure: that is data the store never got.
MUTABLE = {"sync_state", "heartbeat_alert_state", "virtual_battery_state"}


def main(argv=None):
    ap = argparse.ArgumentParser(description="compare the SQLite store with the flat-file archive")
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

    # An append-only table must hold exactly what the archive holds: a missing row or
    # a differing value means the store lost or mangled data. Rows only in the store
    # are what has been written since the archive froze, which is expected.
    bad = 0
    db_only = 0
    moved_on = 0
    print(f"{'table':26} {'source':>7} {'missing':>8} {'differs':>8} {'db-only':>8}")
    for table, (src, missing, diffs, extra, samples) in result.items():
        bad += missing
        if table in MUTABLE:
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
    if db_only:
        print(f"note: {db_only} row(s) exist only in the store - written after the archive froze")
    if moved_on:
        print(f"note: {moved_on} mutable-state row(s) moved on since the archive froze "
              f"(not counted; a missing row still would be)")
    print("PARITY OK" if bad == 0 else f"PARITY FAILED: {bad} discrepancy(ies)")
    return 0 if bad == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
