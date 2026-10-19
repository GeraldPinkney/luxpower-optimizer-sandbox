#!/usr/bin/env python3
"""Migrate the optimizer history CSV to the current schema, without changing data.

Why this exists
---------------
`logs/luxpower_optimizer_history.csv` is append-only and was created under the
12-column v1 schema. The writer has since grown to 20 columns (v3). Because
DictWriter appends using the *current* field list, every later row went in with
14 or 20 values under a 12-column header: `solar_forecast_today_kwh` read back
as `status`, and `forecast_parser_version` - the column the Stage 1 exit gate
counts on - did not exist as a readable column at all. That is why the gate has
always reported 0/4 "considering 0 days": it is a data-path bug, not a skill
measurement.

Row width is the only evidence of which schema a row was written under, and the
three widths seen (12 / 14 / 20) map exactly onto the three schema versions in
`luxpower_common.HISTORY_CSV_SCHEMA_VERSIONS`. Anything else is refused rather
than guessed.

Safety
------
* Dry-run by default; `--apply` is required to write.
* On `--apply` the original is copied to a timestamped backup first.
* Every legacy column is asserted value-for-value against the pre-migration
  parse; columns added after a row was written are left empty (no invention).
* Rows whose width has no known schema abort the whole migration, so a partial
  rewrite can't happen.

Usage
-----
    python3 tools/repair_optimizer_history_schema.py [--file PATH] [--apply]
"""

import argparse
import csv
import datetime
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import luxpower_common as lpc  # noqa: E402

DEFAULT_FILE = "/opt/data/scripts/logs/luxpower_optimizer_history.csv"


def read_rows(path):
    with open(path, newline="") as f:
        return list(csv.reader(f))


def plan_migration(path):
    """Return (rows_out, report_lines, unresolved) without writing anything."""
    raw = read_rows(path)
    if not raw:
        return [], ["file is empty - nothing to migrate"], []
    header, data = raw[0], raw[1:]
    out = []
    report = []
    unresolved = []
    widths = {}
    for idx, row in enumerate(data, start=2):
        if not any(v.strip() for v in row):      # blank line
            continue
        widths[len(row)] = widths.get(len(row), 0) + 1
        version, fields = lpc.schema_for_width(len(row))
        if fields is None:
            unresolved.append(f"line {idx}: {len(row)} columns, no known schema")
            continue
        mapped = dict(zip(fields, row))
        # never invent a value for a column the row predates
        out.append([mapped.get(col, "") for col in lpc.HISTORY_CSV_FIELDS])
    if unresolved:
        return [], report, unresolved

    report.append(f"header: {len(header)} columns (v1) -> {len(lpc.HISTORY_CSV_FIELDS)} columns (v3)")
    for width in sorted(widths):
        version = lpc.schema_for_width(width)[0]
        report.append(f"  {widths[width]:>3} row(s) of width {width} -> schema {version}")
    stamped = sum(1 for r in out if r[lpc.HISTORY_CSV_FIELDS.index("forecast_parser_version")].strip())
    report.append(f"  {stamped} row(s) carry a forecast_parser_version after migration")
    return out, report, unresolved


def verify(before_rows, after_rows):
    """Assert every pre-existing value survived at its own column name.

    Re-derives each legacy row from the migrated output and compares cell by
    cell. Returns a list of problems; empty means the rewrite is lossless.
    """
    problems = []
    if len(before_rows) != len(after_rows):
        return [f"row count changed: {len(before_rows)} -> {len(after_rows)}"]
    for i, (old, new) in enumerate(zip(before_rows, after_rows), start=2):
        version, fields = lpc.schema_for_width(len(old))
        for col, value in zip(fields, old):
            if new[lpc.HISTORY_CSV_FIELDS.index(col)] != value:
                problems.append(f"line {i}: column {col} changed {value!r} -> "
                                f"{new[lpc.HISTORY_CSV_FIELDS.index(col)]!r}")
    return problems


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--file", default=DEFAULT_FILE)
    ap.add_argument("--apply", action="store_true", help="write the migration (default: dry run)")
    args = ap.parse_args(argv)

    if not os.path.exists(args.file):
        print(f"FAIL: {args.file} does not exist")
        return 1

    rows_out, report, unresolved = plan_migration(args.file)
    print("=== migration plan ===")
    for line in report:
        print(line)
    if unresolved:
        print("\n=== REFUSING: rows with no known schema ===")
        for line in unresolved:
            print("  " + line)
        print("\nNothing written. Decide what these rows were written as before migrating.")
        return 2

    before = [r for r in read_rows(args.file)[1:] if any(v.strip() for v in r)]
    problems = verify(before, rows_out)
    if problems:
        print("\n=== REFUSING: migration is not lossless ===")
        for p in problems:
            print("  " + p)
        return 3
    print(f"\nverified: {len(rows_out)} row(s), every legacy value preserved at its own column name")

    if not args.apply:
        print("\ndry run - nothing written. Re-run with --apply to migrate.")
        return 0

    stamp = datetime.datetime.now().strftime("%Y%m%dT%H%M%S")
    backup = f"{args.file}.bak.schema-migration.{stamp}"
    shutil.copy2(args.file, backup)
    tmp = args.file + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(lpc.HISTORY_CSV_FIELDS)
        w.writerows(rows_out)
    os.replace(tmp, args.file)
    print(f"\nmigrated in place; backup at {backup}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
