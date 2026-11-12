#!/usr/bin/env python3
"""Re-import trial_log from the trial CSV, and drop rows the CSV does not have.

Why this exists (TASK-57): the trial ETL ran on 11 Nov against a CSV whose rows had
been written under a 22-column header, so every value after the insertion point read
back under the wrong name. The repair tool then rewrote the CSV to 26 columns twelve
minutes later, with flat writes already off - so the corrected rows never reached the
store. The store kept the shifted import, and nothing noticed because no test compares
trial_log against the CSV.

The import goes through `luxpower_db.upsert_trial`, the same function the ETL uses, so
there is no second column mapping to drift. `upsert_trial` is keyed on operating_day,
so re-running this is idempotent.

Dry-run by default. `--apply` writes; `--drop-orphans` also deletes store rows whose
operating_day is absent from the CSV (the phantom 10-12 row, which carries 10-16's
numbers under a day the trial never ran).

Usage:
    python3 tools/repair_trial_log_from_csv.py                 # show the diff
    python3 tools/repair_trial_log_from_csv.py --apply         # re-import
    python3 tools/repair_trial_log_from_csv.py --apply --drop-orphans

Exit codes: 0 nothing to do (or applied), 1 changes needed but not applied, 3 unusable
database or CSV.
"""
from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import luxpower_db as ldb  # noqa: E402
import luxpower_optimizer_trial_log as tl  # noqa: E402

# Columns compared and reported. operating_day is the key, so it is not compared.
COMPARE = [c for c in tl.FIELDS if c != "operating_day"]

# Flag columns hold 0/1 in the store and 'True'/'False' in the CSV; comparing them as
# text reports a difference on every row that is not one.
FLAGS = {"floor_breach", "forecast_ok"}


def _norm(column, value):
    """Compare as text: the CSV holds strings, the store holds typed values."""
    if value is None:
        return ""
    text = str(value).strip()
    if column in FLAGS:
        if text == "":
            return ""
        return "1" if text.lower() in ("1", "true") else "0"
    if isinstance(value, bool):
        return "1" if value else "0"
    try:
        return f"{float(text):.6f}"
    except ValueError:
        return text


def _store_rows(con):
    con.row_factory = None
    cols = ", ".join(tl.FIELDS)
    return {row[0]: dict(zip(tl.FIELDS, row))
            for row in con.execute(f"select {cols} from trial_log")}


def _csv_rows(path):
    import csv
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return {row["operating_day"]: row for row in csv.DictReader(fh)}


def main(argv=None):
    ap = argparse.ArgumentParser(description="re-import trial_log from the trial CSV")
    ap.add_argument("--db-path", default=ldb.db_path())
    ap.add_argument("--csv", default=tl.TRIAL_CSV)
    ap.add_argument("--apply", action="store_true", help="write the changes")
    ap.add_argument("--drop-orphans", action="store_true",
                    help="delete store rows whose operating_day is not in the CSV")
    args = ap.parse_args(argv)

    if not os.path.exists(args.db_path):
        print(f"REFUSING: no database at {args.db_path}", file=sys.stderr)
        return 3
    if not os.path.exists(args.csv):
        print(f"REFUSING: no CSV at {args.csv}", file=sys.stderr)
        return 3

    csv_rows = _csv_rows(args.csv)
    con = ldb.connect(args.db_path)
    try:
        version = ldb.schema_version(con)
        if version != ldb.SCHEMA_VERSION:
            print(f"REFUSING: schema v{version}, expected v{ldb.SCHEMA_VERSION}", file=sys.stderr)
            return 3
        store = _store_rows(con)

        print(f"store: {len(store)} row(s)  csv: {len(csv_rows)} row(s)")
        changed = 0
        for day in sorted(csv_rows):
            want = csv_rows[day]
            have = store.get(day)
            if have is None:
                print(f"  {day}: MISSING from the store - will insert")
                changed += 1
                continue
            diffs = [(c, have.get(c), want.get(c)) for c in COMPARE
                     if _norm(c, have.get(c)) != _norm(c, want.get(c))]
            if diffs:
                print(f"  {day}: {len(diffs)} column(s) differ")
                for col, old, new in diffs:
                    print(f"      {col:26} store={old!r:>28}  csv={new!r}")
                changed += 1

        orphans = sorted(set(store) - set(csv_rows))
        for day in orphans:
            row = store[day]
            print(f"  {day}: in the store but not in the CSV "
                  f"(logged_at={row.get('logged_at')!r}, "
                  f"data_quality={row.get('data_quality')!r})")
        if orphans and not args.drop_orphans:
            print(f"  {len(orphans)} orphan row(s) - pass --drop-orphans to delete them")

        if not changed and not orphans:
            print("nothing to do: the store already matches the CSV")
            return 0

        if not args.apply:
            print(f"DRY RUN: {changed} row(s) would be re-imported"
                  + (f", {len(orphans)} deleted" if args.drop_orphans else
                     f"; {len(orphans)} orphan(s) need --drop-orphans"))
            return 1

        for day in sorted(csv_rows):
            ldb.upsert_trial(con, csv_rows[day])
        if args.drop_orphans:
            for day in orphans:
                con.execute("delete from trial_log where operating_day = ?", (day,))
        con.commit()

        after = _store_rows(con)
        remaining = [d for d in csv_rows
                     if any(_norm(c, after.get(d, {}).get(c)) != _norm(c, csv_rows[d].get(c))
                            for c in COMPARE)]
        print(f"APPLIED: {changed} row(s) re-imported"
              + (f", {len(orphans)} orphan(s) deleted" if args.drop_orphans else "")
              + f"; store now {len(after)} row(s)")
        if remaining:
            print(f"STILL DIFFERENT after the write: {remaining}", file=sys.stderr)
            return 2
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
