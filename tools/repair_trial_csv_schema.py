#!/usr/bin/env python3
"""Migrate the trial CSV to the current schema by row width, losslessly.

The trial CSV is append-only and its header was written once. Every time FIELDS
gained a column, later rows went in with more values than the header had, so
every value after the insertion point read back under the wrong name.

This tool maps each row according to the schema its *width* identifies, proves
that every pre-existing column survives at its own name, and refuses anything it
cannot classify rather than guessing.

  width 22 -> pre parser-version schema
  width 24 -> parser-version + stage1_gate schema
  width 26 -> current schema (adds data_quality, soc_liveness - P-39)

Dry-run by default; --apply takes a timestamped backup first.

Usage:
    python3 tools/repair_trial_csv_schema.py [--file PATH] [--apply]
"""

import argparse
import csv
import datetime
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import luxpower_optimizer_trial_log as tl  # noqa: E402

DEFAULT_FILE = "/opt/data/scripts/logs/luxpower_optimizer_trial.csv"

CURRENT = list(tl.FIELDS)

# Column sets as they were actually written, oldest first. Each is a prefix-and-
# insert of the next; width alone identifies them, which is the only evidence the
# file offers (it has one header, written by the first version).
SCHEMAS = {
    22: [f for f in CURRENT if f not in ("forecast_parser_version", "stage1_gate",
                                         "data_quality", "soc_liveness")],
    24: [f for f in CURRENT if f not in ("data_quality", "soc_liveness")],
    26: CURRENT,
}


def plan(path):
    with open(path, newline="") as f:
        raw = list(csv.reader(f))
    if not raw:
        return [], ["file is empty - nothing to migrate"], []
    out, report, unresolved = [], [], []
    widths = {}
    for idx, row in enumerate(raw[1:], start=2):
        if not any(v.strip() for v in row):
            continue
        widths[len(row)] = widths.get(len(row), 0) + 1
        fields = SCHEMAS.get(len(row))
        if fields is None:
            unresolved.append(f"line {idx}: {len(row)} columns, no known schema")
            continue
        mapped = dict(zip(fields, row))
        out.append([mapped.get(c, "") for c in CURRENT])
    if unresolved:
        return [], report, unresolved
    report.append(f"header: {len(raw[0])} columns -> {len(CURRENT)} columns")
    for w in sorted(widths):
        report.append(f"  {widths[w]:>3} row(s) of width {w}")
    report.append(f"  current-schema rows: {widths.get(len(CURRENT), 0)}")
    return out, report, unresolved


def verify(before, after):
    problems = []
    if len(before) != len(after):
        return [f"row count changed: {len(before)} -> {len(after)}"]
    for i, (old, new) in enumerate(zip(before, after), start=2):
        fields = SCHEMAS.get(len(old))
        for col, val in zip(fields, old):
            if new[CURRENT.index(col)] != val:
                problems.append(f"line {i}: {col} changed {val!r} -> {new[CURRENT.index(col)]!r}")
    return problems


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default=DEFAULT_FILE)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    if not os.path.exists(args.file):
        print(f"FAIL: {args.file} does not exist")
        return 1
    rows_out, report, unresolved = plan(args.file)
    print("=== migration plan ===")
    for line in report:
        print(line)
    if unresolved:
        print("\n=== REFUSING: rows with no known schema ===")
        for line in unresolved:
            print("  " + line)
        return 2
    with open(args.file, newline="") as f:
        before = [r for r in list(csv.reader(f))[1:] if any(v.strip() for v in r)]
    problems = verify(before, rows_out)
    if problems:
        print("\n=== REFUSING: not lossless ===")
        for p in problems:
            print("  " + p)
        return 3
    print(f"\nverified: {len(rows_out)} row(s), every legacy value preserved")
    if not args.apply:
        print("\ndry run - nothing written. Re-run with --apply.")
        return 0
    stamp = datetime.datetime.now().strftime("%Y%m%dT%H%M%S")
    backup = f"{args.file}.bak.trial-schema.{stamp}"
    shutil.copy2(args.file, backup)
    tmp = args.file + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(CURRENT)
        w.writerows(rows_out)
    os.replace(tmp, args.file)
    print(f"migrated in place; backup at {backup}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
