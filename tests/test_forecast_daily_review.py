#!/usr/bin/env python3
"""Tests for the daily forecast-performance review tool.

Converted to pytest (TASK-43). The assertions are unchanged; the two cases that made
their own temp dir now take `tmp_path`, the module constant they used to save and restore
by hand is monkeypatched, and the runner is gone:
`pytest tests/test_forecast_daily_review.py`.
"""

import csv
import datetime
import importlib.util
import os

import pytest
import sys

pytestmark = pytest.mark.usefixtures("isolated_state")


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
    raised = False
    try:
        fdr.om_historical_forecast(DAY, fetch=lambda url: {"hourly": {}})
    except RuntimeError:
        raised = True
    assert raised, "empty forecast must raise"


def test_score_day_loo_fit_and_append(tmp_path, monkeypatch):
    monkeypatch.setattr(fdr, "ALT_SCORES_CSV", str(tmp_path / "alt.csv"))
    ghi = {9: 0.1, 10: 0.2}
    # history k: three prior days, k = actual/ghi = 5.0, 7.0 and 20.0 -> median 7.0
    # (a mean would say 10.67, so this pins the median rather than a two-value average)
    r1 = fdr.score_alt_day(DAY, ghi, actual=3.0, history_k=[5.0, 7.0, 20.0])
    assert r1 is not None
    assert r1["k_used"] == 7.0, r1
    assert r1["days_in_fit"] == 3
    # forecast = 0.3 * 7.0 = 2.1 vs actual 3.0 -> -30%
    assert r1["error_pct"] == -30.0, r1
    with open(fdr.ALT_SCORES_CSV, newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 1 and rows[0]["operating_day"] == DAY.isoformat()
    # small actual: not scored
    assert fdr.score_alt_day(DAY, ghi, actual=0.01, history_k=[5.0]) is None
    # no history: not scored (no fit available)
    assert fdr.score_alt_day(DAY, ghi, actual=3.0, history_k=[]) is None


def test_review_table_and_streak(tmp_path):
    shadow = str(tmp_path / "shadow.csv")
    alt = str(tmp_path / "alt.csv")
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
