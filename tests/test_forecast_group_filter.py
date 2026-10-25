#!/usr/bin/env python3
"""Tests for the P-46 EW-group forecast filter (parser version 3).

Run: python3 tests/test_forecast_group_filter.py
No network: the HA entry fetch is injected.
"""

import datetime
import json
import os
import shutil
import sys
import tempfile

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS)
import luxpower_optimizer as opt  # noqa: E402

PASSED, FAILED = 0, 0


def check(label, cond, extra=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"-> PASS: {label}")
    else:
        FAILED += 1
        print(f"-> FAIL: {label} {extra}")


def fake_fetch(responses):
    """A fetch_forecast_entries seam returning per-entry hourly wh_period dicts."""
    def fetch(ha_env):
        return list(responses.items())
    return fetch


def hourly_resp(kwh_by_hour):
    return {"wh_period": {f"2026-10-20T{h:02d}:00:00+00:00": round(v * 1000)
                          for h, v in kwh_by_hour.items()},
            "watts": {}}


def main():
    tmpdir = tempfile.mkdtemp(prefix="fgf-")
    real_json = opt.FORECAST_GROUPS_JSON
    try:
        day = datetime.date(2026, 10, 20)
        groups = os.path.join(tmpdir, "groups.json")
        with open(groups, "w") as f:
            json.dump({"EW": {"entries": ["EW_EAST", "EW_WEST"],
                              "scales": [1.0, 1.25],
                              "forecast_scale": 1.25, "cap_w": 3600},
                       "south": {"entries": ["SOUTH"], "scales": [1.0],
                                 "cap_w": 3600}}, f)
        opt.FORECAST_GROUPS_JSON, real_json = groups, opt.FORECAST_GROUPS_JSON

        # 1.2 kWh per hour per EW plane, 12 kWh/h on the legacy south model.
        resp = {h: 1.2 for h in range(10, 16)}
        entries = {
            "EW_EAST": hourly_resp(resp),
            "EW_WEST": hourly_resp(resp),
            "SOUTH": hourly_resp({h: 12.0 for h in range(10, 16)}),
        }

        # --- filter + scale + cap --------------------------------------------
        opt.fetch_forecast_entries, orig = fake_fetch(entries), opt.fetch_forecast_entries
        try:
            hourly, detail = opt.get_hourly_solar_forecast(
                {}, day=day, return_detail=True)
        finally:
            opt.fetch_forecast_entries = orig

        check("legacy south entry is excluded",
              not detail["entries"]["SOUTH"]["used"])
        check("both EW entries are used",
              detail["entries"]["EW_EAST"]["used"] and detail["entries"]["EW_WEST"]["used"])
        check("detail names the group", detail["group"] == "EW", detail.get("group"))
        check("detail records the scale", detail.get("scale") == 1.25, detail.get("scale"))
        # (1.2 + 1.2) kWh/h x 1.25 = 3.0 kWh/h, under the 3.6 kWh cap
        check("forecast is the EW sum scaled by 1.25",
              all(abs(hourly[h] - 3.0) < 1e-9 for h in range(10, 16)), str(hourly))
        check("no other hours present", sorted(hourly) == list(range(10, 16)))
        check("parser version bumped to 3", opt.FORECAST_PARSER_VERSION == 3)

        # --- cap: push an hour over the 3.6 kWh ceiling -----------------------
        big = {"EW_EAST": hourly_resp({12: 9.0}),
               "EW_WEST": hourly_resp({12: 9.0})}
        opt.fetch_forecast_entries, orig = fake_fetch(big), opt.fetch_forecast_entries
        try:
            hourly_cap = opt.get_hourly_solar_forecast({}, day=day)
        finally:
            opt.fetch_forecast_entries = orig
        # 18 kWh x1.25 = 22.5 -> capped at 3.6 kWh (3600 W AC ceiling)
        check("an hour over the AC ceiling is capped at 3.6 kWh",
              hourly_cap.get(12) == 3.6, str(hour_cap_err(hourly_cap)))

        # --- fallbacks ---------------------------------------------------------
        opt.fetch_forecast_entries, orig = fake_fetch(entries), opt.fetch_forecast_entries
        try:
            missing = os.path.join(tmpdir, "nope.json")
            g = opt.load_forecast_group(path=missing)
            check("a missing group config falls back to legacy (None)", g is None)
            opt.FORECAST_GROUPS_JSON, saved = missing, opt.FORECAST_GROUPS_JSON
            try:
                h2, d2 = opt.get_hourly_solar_forecast({}, day=day, return_detail=True)
            finally:
                opt.FORECAST_GROUPS_JSON = saved
            check("legacy fallback uses every entry (no phantom exclusion)",
                  d2.get("group") == "legacy_all" and d2["entries"]["SOUTH"]["used"],
                  str(d2.get("group")))
            # legacy: (1.2+1.2+12) per hour x 6 h = 86.4 kWh
            check("legacy fallback sums all entries unscaled",
                  abs(sum(h2.values()) - 86.4) < 1e-6, str(sum(h2.values())))
        finally:
            opt.fetch_forecast_entries = orig

        bad = os.path.join(tmpdir, "bad.json")
        with open(bad, "w") as f:
            f.write("not json{")
        check("an unreadable group config falls back to legacy (None)",
              opt.load_forecast_group(path=bad) is None)
        empty = os.path.join(tmpdir, "empty.json")
        with open(empty, "w") as f:
            json.dump({"south": {"entries": ["SOUTH"]}}, f)
        check("a config without the EW group falls back to legacy (None)",
              opt.load_forecast_group(path=empty) is None)

        # --- the real group config parses and carries a forecast_scale ---------
        real = opt.load_forecast_group()
        check("the live group config resolves", real is not None, "None")
        if real:
            check("live group is EW with 2 entries and scale 1.25",
                  real[0] == "EW" and len(real[1]["entries"]) == 2
                  and real[1]["forecast_scale"] == 1.25
                  and real[1]["cap_w"] == 3600, str(real[1]))
    finally:
        opt.FORECAST_GROUPS_JSON = real_json
        shutil.rmtree(tmpdir, ignore_errors=True)

    print()
    if FAILED:
        print(f"=== {FAILED} FAILED, {PASSED} passed ===")
        return 1
    print(f"=== ALL {PASSED} FORECAST-GROUP-FILTER TESTS PASSED ===")
    return 0


def hour_cap_err(hourly):
    return hourly.get(12)


if __name__ == "__main__":
    sys.exit(main())
