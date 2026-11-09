#!/usr/bin/env python3
"""P-57: the Stage 1 exit gate and the planner must agree on the forecast parser stamp.

The gate hardcoded parser v2 while the planner had moved to v3, so no row could
ever satisfy the gate - it reported "no qualifying days" forever. These tests pin
the alignment in both directions (gate counts what the planner writes; calibration
trusts the same rows) and prove the stamp comes from one constant, so the next
version bump cannot silently desynchronise them again.

Run: /opt/hermes/.venv/bin/python3 tests/test_stage1_gate_parser.py
"""

import csv
import os
import sys
import tempfile

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS)

import luxpower_common as lpc  # noqa: E402
import luxpower_optimizer as opt  # noqa: E402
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


def gate_row(day, version, err="2.0", quality="MEASURED"):
    return {"operating_day": day, "soc_err_pts": err,
            "forecast_parser_version": version, "data_quality": quality}


def write_trial_csv(rows):
    fd, path = tempfile.mkstemp(prefix="p57-trial-", suffix=".csv")
    os.close(fd)
    fields = ["operating_day", "forecast_parser_version", "expected_solar_kwh",
              "actual_solar_kwh", "notes"]
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fields})
    return path


def main():
    current = str(lpc.FORECAST_PARSER_VERSION)

    # --- one constant, three readers -------------------------------------
    check("the planner re-exports the common constant",
          opt.FORECAST_PARSER_VERSION == lpc.FORECAST_PARSER_VERSION,
          f"planner={opt.FORECAST_PARSER_VERSION} common={lpc.FORECAST_PARSER_VERSION}")
    check("the trial harness reads the same constant",
          tl.lpc.FORECAST_PARSER_VERSION == lpc.FORECAST_PARSER_VERSION)

    # --- the gate accepts what the planner writes ------------------------
    ok, considered, detail = tl.stage1_gate(rows=[gate_row("2026-11-10", current)])
    check(f"gate counts a day stamped v{current}", (ok, considered) == (1, 1),
          f"ok={ok} considered={considered} {detail}")

    ok, considered, _ = tl.stage1_gate(rows=[gate_row("2026-11-10", f"{current}.0")])
    check("gate counts the float spelling of the same stamp", (ok, considered) == (1, 1),
          f"ok={ok} considered={considered}")

    # --- and still refuses the parsers it was written to exclude ---------
    for legacy in ("1", "2", "2.0", "", None):
        ok, considered, detail = tl.stage1_gate(rows=[gate_row("2026-10-18", legacy)])
        check(f"gate refuses a v{legacy!r} row", (ok, considered) == (0, 0),
              f"ok={ok} considered={considered}")
    _, _, detail = tl.stage1_gate(rows=[gate_row("2026-10-18", "2")])
    check("the empty-gate message names the current parser version",
          f"v{current}" in " ".join(detail), str(detail))

    # --- calibration trusts exactly the same stamp -----------------------
    path = write_trial_csv([
        {"operating_day": "2026-11-08", "forecast_parser_version": current,
         "expected_solar_kwh": "10.0", "actual_solar_kwh": "12.0"},
        {"operating_day": "2026-11-09", "forecast_parser_version": f"{current}.0",
         "expected_solar_kwh": "10.0", "actual_solar_kwh": "12.0"},
        {"operating_day": "2026-11-07", "forecast_parser_version": "2",
         "expected_solar_kwh": "10.0", "actual_solar_kwh": "30.0"},
    ])
    try:
        factor, days, source = opt.solar_calibration_factor(min_days=2, trial_csv=path)
        check("calibration counts only the current-parser rows", days == 2, f"days={days}")
        check("calibration reads the v3 ratios, not the v2 outlier",
              abs(factor - 1.2) < 1e-6 and source == "trial_log", f"factor={factor} source={source}")
    finally:
        os.unlink(path)

    # --- one bump moves every reader at once -----------------------------
    original = lpc.FORECAST_PARSER_VERSION
    try:
        lpc.FORECAST_PARSER_VERSION = original + 1
        ok, considered, _ = tl.stage1_gate(rows=[gate_row("2026-11-10", str(original))])
        check("after a version bump the old stamp stops counting in the gate",
              (ok, considered) == (0, 0), f"ok={ok} considered={considered}")
        ok, considered, _ = tl.stage1_gate(rows=[gate_row("2026-11-10", str(original + 1))])
        check("and the new stamp counts immediately", (ok, considered) == (1, 1),
              f"ok={ok} considered={considered}")
        path = write_trial_csv([
            {"operating_day": "2026-11-08", "forecast_parser_version": str(original),
             "expected_solar_kwh": "10.0", "actual_solar_kwh": "20.0"}])
        try:
            _, days, _ = opt.solar_calibration_factor(min_days=1, trial_csv=path)
            check("calibration follows the same bump in the same run", days == 0, f"days={days}")
        finally:
            os.unlink(path)
    finally:
        lpc.FORECAST_PARSER_VERSION = original

    print()
    if FAILED:
        print(f"=== {FAILED} FAILED, {PASSED} passed ===")
        return 1
    print(f"=== ALL {PASSED} GATE/PARSER ALIGNMENT TESTS PASSED ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
