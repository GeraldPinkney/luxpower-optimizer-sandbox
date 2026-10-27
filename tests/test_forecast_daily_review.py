#!/usr/bin/env python3
"""Tests for the daily forecast-performance review tool.

Run: python3 tests/test_forecast_daily_review.py
"""

import csv
import datetime
import importlib.util
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

spec = importlib.util.spec_from_file_location(
    "fdr", os.path.join(ROOT, "tools", "forecast_daily_review.py"))
fdr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fdr)

DAY = datetime.date(2026, 10, 26)


def test_om_parse_and_day_filter():
    def fake_fetch(url):
        return {"hourly": {"time": [f"{DAY}T{h:02d}:00" for h in range(6, 12)]
                           + ["2026-10-27T07:00"],
                           "shortwave_radiation": [100.0 * (h - 5) for h in range(6, 12)]
                           + [999.0]}}
    ghi = fdr.om_historical_forecast(DAY, fetch=fake_fetch)
    assert set(ghi) == set(range(6, 12)), ghi
    assert ghi[6] == 0.1 and 999.0 / 1000.0 not in ghi.values()


def test_om_raises_when_empty():
    try:
        fdr.om_historical_forecast(DAY, fetch=lambda url: {"hourly": {}})
    except RuntimeError:
        pass
    else:
        raise AssertionError("empty forecast must raise")


def test_score_day_loo_fit_and_append(tmpdir=None):
    tmpdir = tempfile.mkdtemp()
    old = fdr.ALT_SCORES_CSV
    fdr.ALT_SCORES_CSV = os.path.join(tmpdir, "alt.csv")
    try:
        ghi = {9: 0.1, 10: 0.2}
        # history k: two prior days, k = actual/ghi = 5.0 and 7.0 -> median 6.0
        r1 = fdr.score_alt_day(DAY, ghi, actual=3.0, history_k=[5.0, 7.0])
        assert r1 is not None
        assert r1["k_used"] == 6.0, r1
        assert r1["days_in_fit"] == 2
        # forecast = 0.3 * 6.0 = 1.8 vs actual 3.0 -> -40%
        assert r1["error_pct"] == -40.0, r1
        with open(fdr.ALT_SCORES_CSV, newline="") as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 1 and rows[0]["operating_day"] == DAY.isoformat()
        # small actual: not scored
        assert fdr.score_alt_day(DAY, ghi, actual=0.01, history_k=[5.0]) is None
        # no history: not scored (no fit available)
        assert fdr.score_alt_day(DAY, ghi, actual=3.0, history_k=[]) is None
    finally:
        fdr.ALT_SCORES_CSV = old


def test_review_table_and_streak(tmpdir=None):
    tmpdir = tempfile.mkdtemp()
    shadow = os.path.join(tmpdir, "shadow.csv")
    alt = os.path.join(tmpdir, "alt.csv")
    with open(shadow, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["computed_at", "operating_day",
                                          "solar_error_pct", "notes"])
        w.writeheader()
        w.writerow({"computed_at": "t", "operating_day": "2026-10-25",
                    "solar_error_pct": "57.4", "notes": ""})
        w.writerow({"computed_at": "t", "operating_day": "2026-10-26",
                    "solar_error_pct": "-20.0", "notes": "LARGE_MISS"})
    with open(alt, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fdr.ALT_FIELDS)
        w.writeheader()
        w.writerow({"scored_at": "t", "operating_day": "2026-10-26",
                    "ghi_kwh_m2": "0.4", "k_used": "6.0", "days_in_fit": "3",
                    "forecast_kwh": "2.4", "actual_kwh": "2.8",
                    "error_pct": "-14.3"})
    out = fdr.review(shadow_csv=shadow, alt_csv=alt, window=7)
    assert "2026-10-25 | 57.4 | -" in out, out
    assert "2026-10-26 | -20.0 | -14.3" in out, out
    assert "v3 LARGE_MISS streak: 1" in out, out
    assert "mean |err|" in out and "openmeteo" in out, out


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"ok   {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL {t.__name__}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())