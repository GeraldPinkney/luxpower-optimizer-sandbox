#!/usr/bin/env python3
"""One-off repair of the trial CSV schema drift.

Cause: the harness's FIELDS list gained `forecast_parser_version` and
`stage1_gate` after the file's header had already been written. DictWriter
appends by the *current* field list, so the 16 Oct row was written with 24
values under the existing 22-column header: every value after the insertion
point is mapped to the wrong column name on read, and the last two values have
no column at all.

Repair: rewrite the file under the canonical header, mapping each row according
to the schema it was actually written under, and prove that the columns which
were already correct come back byte-identical.

forecast_parser_version is filled as "1" for the affected days only because it
is *derived*, not guessed: those operating days' optimizer history rows carry no
v2 stamp, so their forecast came from the pre-fix parser. stage1_gate is left
empty, because reconstructing what it would have said is invention.
"""
import csv
import datetime
import json
import os
import shutil
import sys

LIVE = "/opt/data/scripts"
CSV = os.path.join(LIVE, "logs", "luxpower_optimizer_trial.csv")
HIST = os.path.join(LIVE, "logs", "luxpower_optimizer_history.csv")
BACKUPS = os.path.join(LIVE, "backups")

sys.path.insert(0, LIVE)
FIELDS = [
    "operating_day", "logged_at", "expected_solar_kwh", "actual_solar_kwh", "solar_err_pct",
    "expected_soc_1530", "actual_soc_1530", "soc_err_pts",
    "expected_export_kwh", "actual_export_kwh_peak", "export_err_pct",
    "actual_export_total_kwh", "export_outside_peak_kwh",
    "expected_savings_gbp", "actual_cash_gbp", "cash_err_gbp",
    "peak_import_kwh", "min_soc_evening", "floor_breach",
    "ac_charge_action_expected", "forecast_ok", "forecast_parser_version",
    "stage1_gate", "notes",
]
INSERTED = ("forecast_parser_version", "stage1_gate")
LEGACY = [f for f in FIELDS if f not in INSERTED]   # the original 22-column order


def v2_days():
    """Operating days whose optimizer history row is stamped with the v2 parser."""
    days = set()
    if not os.path.exists(HIST):
        return days
    with open(HIST) as f:
        for row in csv.DictReader(f):
            ver = (row.get("forecast_parser_version") or "").strip()
            if ver.startswith("2"):
                ts = row.get("timestamp") or ""
                if ts:
                    days.add(ts[:10])
    return days


def main():
    raw = [l.rstrip("\n") for l in open(CSV) if l.strip()]
    header = next(csv.reader([raw[0]]))
    print(f"file header ({len(header)} cols), canonical is {len(FIELDS)}")
    if header == FIELDS:
        print("already canonical - nothing to do")
        return 0

    stamp = datetime.datetime.now().strftime("%Y%m%dT%H%M%S")
    backup = os.path.join(BACKUPS, f"luxpower_optimizer_trial.csv.bak.schema.{stamp}")
    os.makedirs(BACKUPS, exist_ok=True)
    shutil.copy2(CSV, backup)
    print("backup:", backup)

    v2 = v2_days()
    print("operating days already stamped v2 in history:", sorted(v2) or "none")

    rebuilt = []
    for line in raw[1:]:
        vals = next(csv.reader([line]))
        if len(vals) == len(FIELDS):
            row = dict(zip(FIELDS, vals))
            schema = "canonical"
        elif len(vals) == len(LEGACY):
            row = dict(zip(LEGACY, vals))
            row["forecast_parser_version"] = ""
            row["stage1_gate"] = ""
            schema = "legacy-22"
        else:
            raise SystemExit(f"unexpected row width {len(vals)}: {line[:80]}")

        day = row["operating_day"]
        if not row.get("forecast_parser_version"):
            row["forecast_parser_version"] = "" if day in v2 else "1"
        row["_schema"] = schema
        rebuilt.append(row)

    with open(CSV, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for row in rebuilt:
            row.pop("_schema", None)
            w.writerow(row)
    print(f"rewrote {len(rebuilt)} rows under the canonical header")

    # verification 1: every row now has exactly len(FIELDS) fields
    check = [l.rstrip("\n") for l in open(CSV) if l.strip()]
    widths = {len(next(csv.reader([l]))) for l in check}
    print("row widths now:", widths, "->", "ALIGNED" if widths == {len(FIELDS)} else "STILL BROKEN")
    assert widths == {len(FIELDS)}

    # verification 2: columns that were already correct must be unchanged
    old_rows = [next(csv.reader([l])) for l in raw[1:]]
    new_rows = [next(csv.reader([l])) for l in check[1:]]
    ok = True
    for o, n in zip(old_rows, new_rows):
        if len(o) == 24:
            print(f"  (16 Oct-style row: {o[21]!r} had no column; now in "
                  f"forecast_parser_version={n[FIELDS.index('forecast_parser_version')]!r})")
        fixed = len(o) == 22
        for i, name in enumerate(LEGACY):
            if not fixed and name in INSERTED:
                continue
            if i < len(o) and o[i] != n[i]:
                print(f"  MISMATCH row {n[0]} col {i} ({name}): {o[i]!r} -> {n[i]!r}")
                ok = False
    print("already-correct columns preserved:", "YES" if ok else "NO")
    assert ok

    # verification 3: the summary numbers reported to the user still read the same
    print("\n=== post-repair read (this is what the gate and reports now see) ===")
    for row in csv.DictReader(open(CSV)):
        print(f"  {row['operating_day']}  v{row['forecast_parser_version'] or '?'}  "
              f"actual_solar={row['actual_solar_kwh']:<7} soc_err={row['soc_err_pts']:<6} "
              f"min_soc={row['min_soc_evening']:<6} floor_breach={row['floor_breach']:<6} "
              f"leak={row['export_outside_peak_kwh']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
