#!/usr/bin/env python3
"""Tests for the optimizer history CSV schema contract and its repair tool.

Run: python3 tests/test_history_csv_schema.py
"""

import csv
import datetime
import importlib.util
import os
import re
import shutil
import sys
import tempfile

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS)
import luxpower_common as lpc  # noqa: E402
import luxpower_optimizer_trial_log as tl  # noqa: E402

PASSED, FAILED = 0, 0


def check(label, cond, extra=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"-> PASS: {label}")
    else:
        FAILED += 1
        print(f"-> FAIL: {label} {extra}")


def load_tool():
    path = os.path.join(SCRIPTS, "tools", "repair_optimizer_history_schema.py")
    spec = importlib.util.spec_from_file_location("repair_history", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


V1 = lpc.HISTORY_CSV_SCHEMA_VERSIONS[12][1]
V2 = lpc.HISTORY_CSV_SCHEMA_VERSIONS[14][1]
V3 = lpc.HISTORY_CSV_SCHEMA_VERSIONS[20][1]


def write_drifted_csv(path):
    """A file exactly like the live one: v1 header, rows of 12/14/20 values."""
    rows = [
        list(V1),
        ["2026-10-08T11:29:00+00:00", "PASS_1_MORNING", "99.0", "65.0", "5.24", "65.0",
         "ENABLED", "0.0", "0", "True", "0.5", "DRY_RUN_SUCCESS"],
        ["2026-10-15T02:00:00+00:00", "PASS_1_MORNING", "20.0", "20.0", "6.1", "60.0",
         "ENABLED", "1.5", "120", "True", "0.31", "SUCCESS", "0.0", "False"],
        ["2026-10-17T15:30:00+00:00", "PASS_2_EVENING", "80.0", "79.0", "10.7", "55.0",
         "DISABLED", "5.8", "400", "True", "0.70", "SUCCESS", "-1.0", "False",
         "2", "42.0", "MEASURED", "0.98", "7", "True"],
    ]
    with open(path, "w", newline="") as f:
        csv.writer(f).writerows(rows)


def main():
    tmpdir = tempfile.mkdtemp(prefix="schema-smoke-")
    try:
        # --- guard: drift is refused, match is allowed, new file is allowed -----
        drifted = os.path.join(tmpdir, "drifted.csv")
        write_drifted_csv(drifted)
        try:
            lpc.guard_csv_header(drifted, lpc.HISTORY_CSV_FIELDS)
            check("drifted header raises SchemaDriftError", False)
        except lpc.SchemaDriftError as exc:
            check("drifted header raises SchemaDriftError", True)
            check("the error names the missing column",
                  "forecast_parser_version" in str(exc), str(exc)[:120])

        matched = os.path.join(tmpdir, "matched.csv")
        with open(matched, "w", newline="") as f:
            csv.writer(f).writerow(lpc.HISTORY_CSV_FIELDS)
        try:
            lpc.guard_csv_header(matched, lpc.HISTORY_CSV_FIELDS)
            check("matching header is allowed to append", True)
        except lpc.SchemaDriftError:
            check("matching header is allowed to append", False)

        fresh = os.path.join(tmpdir, "fresh.csv")
        try:
            lpc.guard_csv_header(fresh, lpc.HISTORY_CSV_FIELDS)
            check("a new/absent file is allowed", not os.path.exists(fresh))
        except lpc.SchemaDriftError:
            check("a new/absent file is allowed", False)

        # --- writer refuses to append into a drifted file ----------------------
        orig_csv = tl.__dict__.get("TRIAL_CSV")
        opt_guard_path = os.path.join(SCRIPTS, "luxpower_optimizer.py")
        with open(opt_guard_path) as f:
            src = f.read()
        check("the optimizer writer calls the schema guard",
              "guard_csv_header(CSV_LOG_FILE" in src)

        # --- repair tool: lossless, refuses unknown widths ---------------------
        tool = load_tool()
        rows_out, report, unresolved = tool.plan_migration(drifted)
        check("repair reads every known width", not unresolved and len(rows_out) == 3,
              f"unresolved={unresolved}")
        check("all rows come out 20 wide",
              all(len(r) == 20 for r in rows_out))
        idx = {c: i for i, c in enumerate(lpc.HISTORY_CSV_FIELDS)}
        check("a v1 row keeps its status column",
              rows_out[0][idx["status"]] == "DRY_RUN_SUCCESS",
              rows_out[0][idx["status"]])
        check("a v2 row keeps soc_drift_percent at its own name",
              rows_out[1][idx["soc_drift_percent"]] == "0.0"
              and rows_out[1][idx["status"]] == "SUCCESS")
        check("a v3 row keeps its parser version",
              rows_out[2][idx["forecast_parser_version"]] == "2")
        check("no value is invented for a column the row predates",
              rows_out[0][idx["forecast_parser_version"]] == "")

        before = [r for r in csv.reader(open(drifted))][1:]
        check("the migration verifies lossless", tool.verify(before, rows_out) == [])

        weird = os.path.join(tmpdir, "weird.csv")
        with open(weird, "w", newline="") as f:
            csv.writer(f).writerows([list(V1), ["x"] * 13])
        _, _, unres = tool.plan_migration(weird)
        check("an unknown row width is refused, not guessed", len(unres) == 1, str(unres))
        rc = tool.main(["--file", weird, "--apply"])
        check("the tool exits non-zero on an unknown width", rc == 2, f"rc={rc}")
        check("nothing was written when refusing",
              len([r for r in csv.reader(open(weird))][1][0]) == 1)

        # --- apply writes a backup and a readable file -------------------------
        rc = tool.main(["--file", drifted, "--apply"])
        check("apply exits 0", rc == 0, f"rc={rc}")
        backups = [f for f in os.listdir(tmpdir) if f.startswith("drifted.csv.bak.")]
        check("apply leaves a timestamped backup", len(backups) == 1, str(backups))
        with open(drifted, newline="") as f:
            reader = csv.DictReader(f)
            stored = list(reader)
        check("after migration every row is readable by column name",
              all(r.get("forecast_parser_version") is not None for r in stored))
        check("the migrated file no longer drifts",
              reader.fieldnames == list(lpc.HISTORY_CSV_FIELDS))

        # --- the gate can finally count a day ---------------------------------
        gate_rows = [
            {"operating_day": "2026-10-18", "soc_err_pts": "3.0",
             "forecast_parser_version": str(lpc.FORECAST_PARSER_VERSION)},
            {"operating_day": "2026-10-17", "soc_err_pts": "62.0", "forecast_parser_version": "1"},
        ]
        ok, considered, detail = tl.stage1_gate(rows=gate_rows)
        check("a current-parser day can count towards the gate", (ok, considered) == (1, 1),
              f"ok={ok} considered={considered} detail={detail}")
        ok0, cons0, detail0 = tl.stage1_gate(rows=gate_rows[1:])
        check("legacy-parser days still do not count", cons0 == 0)
        check("the gate explains why nothing counted",
              any("no qualifying days" in d for d in detail0), str(detail0))

        # --- fail-open fixes ---------------------------------------------------
        with open(os.path.join(SCRIPTS, "luxpower_optimizer_trial_log.py")) as f:
            tlsrc = f.read()
        check("missing Pass 2 no longer becomes 0 kWh expected export",
              'fnum(p2, "exportable_surplus_kwh", 0.0)' not in tlsrc)
        check("a missing evening SoC is stored as unknown, not as no-breach",
              '"floor_breach": ("" if min_soc_evening is None' in tlsrc)
        check("the report says UNKNOWN instead of ok",
              "Evening SoC floor: UNKNOWN" in tlsrc)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    print()
    if FAILED:
        print(f"=== {FAILED} FAILED, {PASSED} passed ===")
        return 1
    print(f"=== ALL {PASSED} SCHEMA TESTS PASSED ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
