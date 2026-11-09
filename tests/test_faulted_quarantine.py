#!/usr/bin/env python3
"""Tests for P-39: faulted-day quarantine.

Run: python3 tests/test_faulted_quarantine.py
"""

import csv
import datetime
import importlib.util
import os
import shutil
import sys
import tempfile

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS)
import luxpower_optimizer_trial_log as tl  # noqa: E402

PASSED, FAILED = 0, 0
CUR = str(tl.lpc.FORECAST_PARSER_VERSION)  # P-57: gate counts the current stamp


def check(label, cond, extra=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"-> PASS: {label}")
    else:
        FAILED += 1
        print(f"-> FAIL: {label} {extra}")


def main():
    tmpdir = tempfile.mkdtemp(prefix="p39-smoke-")
    try:
        day = datetime.date(2026, 10, 18)
        tz = datetime.datetime.now().astimezone().tzinfo
        start = datetime.datetime.combine(day, datetime.time(2, 0), tzinfo=tz)

        def series(values, step_h=6):
            return [(start + datetime.timedelta(hours=step_h * i), v)
                    for i, v in enumerate(values)]

        # --- liveness classification -----------------------------------------
        status, detail = tl.soc_liveness(series([71.0, 71.0, 71.0, 71.0, 71.0]), start, start)
        check("one value held 24h is FROZEN", status == "FROZEN", status)
        check("the frozen detail says how long it held", "24.0h" in detail, detail)

        status, _ = tl.soc_liveness(series([71.0, 70.0, 68.0]), start, start)
        check("a moving series is MEASURED", status == "MEASURED", status)

        status, _ = tl.soc_liveness([], start, start)
        check("no samples is MISSING", status == "MISSING", status)

        # a short flat stretch with a real change later is still a measurement
        status, _ = tl.soc_liveness(series([50.0, 50.0, 50.0, 51.0]), start, start)
        check("a flat stretch followed by a change is MEASURED", status == "MEASURED", status)

        check("only MEASURED maps to a countable day quality",
              tl.data_quality_for("MEASURED") == "MEASURED"
              and tl.data_quality_for("FROZEN") == "FAULTED"
              and tl.data_quality_for("MISSING") == "FAULTED")

        # --- the gate refuses quarantined days -------------------------------
        rows = [
            {"operating_day": "2026-10-16", "soc_err_pts": "2.0",
             "forecast_parser_version": CUR, "data_quality": "FAULTED",
             "soc_liveness": "FROZEN: single value 71.0% held for 24.0h (5 sample(s))"},
            {"operating_day": "2026-10-15", "soc_err_pts": "3.0",
             "forecast_parser_version": CUR, "data_quality": "MEASURED"},
        ]
        ok, considered, detail = tl.stage1_gate(rows=rows)
        check("a FAULTED day does not count, even with a passing error",
              considered == 1 and ok == 1, f"ok={ok} considered={considered}")
        check("the quarantined day is not the one counted",
              any("2026-10-15" in d for d in detail), str(detail))

        only_faulted = [rows[0]]
        ok2, cons2, det2 = tl.stage1_gate(rows=only_faulted)
        check("a trial of only faulted days counts nothing", (ok2, cons2) == (0, 0))
        check("and says they are quarantined",
              any("quarantined as FAULTED" in d for d in det2), str(det2))

        # legacy rows (no data_quality column at all) keep counting
        legacy = [{"operating_day": "2026-10-17", "soc_err_pts": "4.0",
                   "forecast_parser_version": CUR}]
        ok3, cons3, _ = tl.stage1_gate(rows=legacy)
        check("a legacy row without the column still counts", (ok3, cons3) == (1, 1))

        # --- schema: the new columns are in FIELDS ---------------------------
        check("FIELDS carries data_quality", "data_quality" in tl.FIELDS)
        check("FIELDS carries soc_liveness", "soc_liveness" in tl.FIELDS)
        check("FIELDS is 26 wide", len(tl.FIELDS) == 26, len(tl.FIELDS))

        # --- migration tool ---------------------------------------------------
        tool_path = os.path.join(SCRIPTS, "tools", "repair_trial_csv_schema.py")
        spec = importlib.util.spec_from_file_location("repair_trial", tool_path)
        tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tool)

        fixture = os.path.join(tmpdir, "trial.csv")
        old = tool.SCHEMAS[24]
        with open(fixture, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(old)
            row = {c: "" for c in old}
            row.update({"operating_day": "2026-10-17", "soc_err_pts": "4.0",
                        "forecast_parser_version": "2", "notes": "legacy"})
            w.writerow([row[c] for c in old])
        rows_out, rep, unres = tool.plan(fixture)
        check("the migration reads 24-wide rows", not unres and len(rows_out) == 1, str(unres))
        check("migrated rows are 26 wide", all(len(r) == 26 for r in rows_out))
        check("the legacy notes value survives",
              rows_out[0][tool.CURRENT.index("notes")] == "legacy")
        check("new columns are left empty, not invented",
              rows_out[0][tool.CURRENT.index("data_quality")] == "")
        rc = tool.main(["--file", fixture, "--apply"])
        check("apply exits 0", rc == 0, f"rc={rc}")
        with open(fixture, newline="") as f:
            reader = csv.DictReader(f)
            stored = list(reader)
        check("after migration the header is current", reader.fieldnames == tool.CURRENT)
        check("the migrated row is readable by column name",
              stored[0]["soc_err_pts"] == "4.0" and stored[0]["data_quality"] == "")
        check("a backup was written",
              any(f.startswith("trial.csv.bak.trial-schema.") for f in os.listdir(tmpdir)))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    print()
    if FAILED:
        print(f"=== {FAILED} FAILED, {PASSED} passed ===")
        return 1
    print(f"=== ALL {PASSED} QUARANTINE TESTS PASSED ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
