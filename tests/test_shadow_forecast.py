#!/usr/bin/env python3
"""Tests for the two-phase read-only shadow forecast scorer.

Run: python3 tests/test_shadow_forecast.py
No network: forecast and history readers are injected.
"""

import csv
import datetime
import os
import shutil
import sys
import tempfile
from unittest.mock import patch

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS)
import luxpower_common as lpc  # noqa: E402
import luxpower_shadow_forecast as sf  # noqa: E402
import forecast_live_shadow as live_shadow  # noqa: E402

PASSED, FAILED = 0, 0


def check(label, cond, extra=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"-> PASS: {label}")
    else:
        FAILED += 1
        print(f"-> FAIL: {label} {extra}")


def main():
    tmpdir = tempfile.mkdtemp(prefix="shadow-smoke-")
    try:
        cap_csv = os.path.join(tmpdir, "cap.csv")
        score_csv = os.path.join(tmpdir, "score.csv")
        day = datetime.date(2026, 10, 20)
        tz = datetime.datetime.now().astimezone().tzinfo
        start, _ = lpc.window_bounds(day, lpc.DAY_START_HOUR, lpc.DAY_START_HOUR + 24)

        def flat_power(watts):
            """Solar power held at `watts` across the whole operating day (24 h)."""
            return [(start + datetime.timedelta(minutes=15 * i), watts) for i in range(97)]

        forecast = lambda e, d: {h: 0.5 for h in range(10, 16)}   # 3.0 kWh

        # --- capture ----------------------------------------------------------
        row = sf.capture(day, env={}, forecast_fn=forecast, capture_csv=cap_csv,
                         version="abc1234")
        check("capture stamps SHADOW_CAPTURE", row["data_quality"] == "SHADOW_CAPTURE")
        check("capture records the parser version",
              str(row["forecast_parser_version"]) == str(sf.opt.FORECAST_PARSER_VERSION))
        check("capture records the code version", row["code_version"] == "abc1234")
        check("capture sums the hourly points", row["solar_forecast_kwh"] == 3.0,
              row["solar_forecast_kwh"])
        check("capture counts the hourly points", row["forecast_hours"] == 6)
        check("a second capture of the same day is skipped",
              sf.capture(day, env={}, forecast_fn=forecast, capture_csv=cap_csv) is None)
        check("only one capture row exists", len(sf.read_csv(cap_csv)) == 1)

        row_no = sf.capture(datetime.date(2026, 10, 19), env={},
                            forecast_fn=lambda e, d: {}, capture_csv=cap_csv, version="abc")
        check("a forecast with no entries is flagged, not scored",
              "NO_FORECAST_ENTRIES" in row_no["notes"], row_no["notes"])

        # --- score ------------------------------------------------------------
        srow = sf.build_score_row(day, 3.0, 2, env={},
                                  history_fn=lambda e, ent, s, t: flat_power(500.0),
                                  version="abc1234")
        check("score stamps SHADOW", srow["data_quality"] == "SHADOW")
        check("actual integrates the 500 W day to ~12 kWh",
              abs(srow["solar_actual_kwh"] - 12.0) < 0.2, srow["solar_actual_kwh"])
        check("error is (forecast-actual)/actual",
              srow["solar_error_pct"] == round((3.0 - srow["solar_actual_kwh"]) / srow["solar_actual_kwh"] * 100, 1),
              srow["solar_error_pct"])
        check("SoC is blank, not zero", srow["soc_at_1530"] == "")
        check("expected export is blank, not zero", srow["expected_export_kwh"] == "")
        check("realised cash is blank, not zero", srow["realised_cash_gbp"] == "")
        check("a large miss is flagged", "LARGE_MISS" in srow["notes"], srow["notes"])

        empty = sf.build_score_row(day, 3.0, 2, env={},
                                   history_fn=lambda e, ent, s, t: [], version="abc")
        check("a day with no generation data scores nothing",
              empty["solar_error_pct"] == "" and "NO_GENERATION_DATA" in empty["notes"])

        # --- pending selection + scoring run ---------------------------------
        later = datetime.datetime(2026, 10, 22, 9, 0)
        pend = sf.pending_captures(now=later, capture_csv=cap_csv, score_csv=score_csv)
        check("only the day that actually held a forecast is pending",
              [r["operating_day"] for r in pend] == ["2026-10-20"],
              str([r.get("operating_day") for r in pend]))
        early = datetime.datetime(2026, 10, 20, 12, 0)
        check("a capture is not scored before its operating day completes",
              [r["operating_day"] for r in
               sf.pending_captures(now=early, capture_csv=cap_csv, score_csv=score_csv)] == [],
              str([r.get("operating_day") for r in
                   sf.pending_captures(now=early, capture_csv=cap_csv, score_csv=score_csv)]))
        check("an unscorable capture (no forecast entries) is never scored later",
              all(r["operating_day"] != "2026-10-19" for r in pend))

        rows = sf.score_pending({}, history_fn=lambda e, ent, s, t: flat_power(500.0),
                                capture_csv=cap_csv, score_csv=score_csv, now=later)
        check("the pending day is scored", len(rows) == 1)
        rows2 = sf.score_pending({}, history_fn=lambda e, ent, s, t: flat_power(500.0),
                                 capture_csv=cap_csv, score_csv=score_csv, now=later)
        check("a scored day is not scored twice", rows2 == [])

        n, med, mae = sf.summarise(score_csv, 10)
        check("summary counts the scored day", n == 1, f"n={n}")
        check("summary reports the median error", med == rows[0]["solar_error_pct"], med)
        check("blank-scored rows are excluded from the summary",
              sf.summarise(score_csv, 10)[0] == 1)

        # --- guards -----------------------------------------------------------
        with open(cap_csv, "w", newline="") as f:
            f.write("wrong,header\n1,2\n")
        try:
            sf.capture(day, env={}, forecast_fn=forecast, capture_csv=cap_csv)
            check("appending into a drifted capture CSV is refused", False)
        except lpc.SchemaDriftError:
            check("appending into a drifted capture CSV is refused", True)

        src = open(os.path.join(SCRIPTS, "luxpower_shadow_forecast.py")).read()
        check("never touches the trial or optimizer-history CSV",
              "TRIAL_CSV" not in src and "luxpower_optimizer_history" not in src)
        check("never imports the inverter write path",
              "run_optimization" not in src and "log_execution_csv" not in src)
        check("only reads Home Assistant", "update_ha_sensor" not in src and "POST" not in src)

        # --- --no-write changes nothing ---------------------------------------
        before = open(score_csv).read()
        rc = sf.main(["--score-only", "--no-write", "--capture-csv", cap_csv,
                      "--score-csv", score_csv])
        check("--no-write exits 0", rc == 0, f"rc={rc}")
        check("--no-write appends nothing", open(score_csv).read() == before)

        # --- scheduler wiring: default scheduled run includes live alternative --
        with patch.object(sf.lpc, "load_ha_env", return_value={"HA_URL": "http://ha", "HA_TOKEN": "token"}), \
             patch.object(sf, "capture", return_value=None), \
             patch.object(sf, "score_pending", return_value=[]), \
             patch.object(live_shadow, "run", return_value="LIVE OPENMETEO SHADOW") as run_live, \
             patch("builtins.print") as printed:
            rc = sf.main([])
        check("scheduled shadow run calls live Open-Meteo comparison", rc == 0 and run_live.called)
        check("live comparison is included in scheduled output",
              any("LIVE OPENMETEO SHADOW" in str(c.args[0]) for c in printed.call_args_list))
        with patch.object(sf.lpc, "load_ha_env", return_value={"HA_URL": "http://ha", "HA_TOKEN": "token"}), \
             patch.object(sf, "capture", return_value=None), \
             patch.object(sf, "score_pending", return_value=[]), \
             patch.object(live_shadow, "run", side_effect=RuntimeError("forecast unavailable")), \
             patch("builtins.print") as printed:
            rc = sf.main([])
        check("live shadow failure does not fail existing shadow job", rc == 0)
        check("live shadow failure is distinctly reported",
              any("LIVE SHADOW FAILED" in str(c.args[0]) for c in printed.call_args_list))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    print()
    if FAILED:
        print(f"=== {FAILED} FAILED, {PASSED} passed ===")
        return 1
    print(f"=== ALL {PASSED} SHADOW TESTS PASSED ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
