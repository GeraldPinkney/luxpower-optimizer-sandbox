#!/usr/bin/env python3
"""Tests for the two-phase read-only shadow forecast scorer.

No network: forecast and history readers are injected.

Converted to pytest (TASK-43). The assertions are unchanged. The old runner built one
temp dir and walked 34 checks in order, so a case could only pass after the ones before
it; each case now builds its own capture/score files under `tmp_path`. The scheduler
cases patch with monkeypatch and read stdout through capsys instead of patching
`builtins.print`.
"""

import datetime
import os
import pathlib
import sys
from types import SimpleNamespace

import pytest

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS)
import forecast_live_shadow as live_shadow  # noqa: E402
import luxpower_common as lpc  # noqa: E402
import luxpower_shadow_forecast as sf  # noqa: E402

DAY = datetime.date(2026, 10, 20)


@pytest.fixture
def shadow(tmp_path):
    """Paths, the day, and the two injected readers the scorer takes."""
    start, _ = lpc.window_bounds(DAY, lpc.DAY_START_HOUR, lpc.DAY_START_HOUR + 24)

    def flat_power(watts):
        """Solar power held at `watts` across the whole operating day (24 h)."""
        return [(start + datetime.timedelta(minutes=15 * i), watts) for i in range(97)]

    return SimpleNamespace(
        cap=str(tmp_path / "cap.csv"),
        score=str(tmp_path / "score.csv"),
        day=DAY,
        start=start,
        flat_power=flat_power,
        forecast=lambda e, d: {h: 0.5 for h in range(10, 16)},   # 3.0 kWh
    )


# --- capture ----------------------------------------------------------------------

def test_capture_stamps_and_sums_the_forecast(shadow):
    row = sf.capture(shadow.day, env={}, forecast_fn=shadow.forecast,
                     capture_csv=shadow.cap, version="abc1234")
    assert row["data_quality"] == "SHADOW_CAPTURE", "capture stamps SHADOW_CAPTURE"
    assert str(row["forecast_parser_version"]) == str(sf.opt.FORECAST_PARSER_VERSION), \
        "capture records the parser version"
    assert row["code_version"] == "abc1234", "capture records the code version"
    assert row["solar_forecast_kwh"] == 3.0, \
        f"capture sums the hourly points {row['solar_forecast_kwh']}"
    assert row["forecast_hours"] == 6, "capture counts the hourly points"


def test_a_second_capture_of_the_same_day_is_skipped(shadow):
    sf.capture(shadow.day, env={}, forecast_fn=shadow.forecast,
               capture_csv=shadow.cap, version="abc1234")
    assert sf.capture(shadow.day, env={}, forecast_fn=shadow.forecast,
                      capture_csv=shadow.cap) is None, \
        "a second capture of the same day is skipped"
    assert len(sf.read_csv(shadow.cap)) == 1, "only one capture row exists"


def test_a_forecast_with_no_entries_is_flagged_not_scored(shadow):
    row_no = sf.capture(datetime.date(2026, 10, 19), env={},
                        forecast_fn=lambda e, d: {}, capture_csv=shadow.cap, version="abc")
    assert "NO_FORECAST_ENTRIES" in row_no["notes"], \
        f"a forecast with no entries is flagged, not scored {row_no['notes']}"


# --- score ------------------------------------------------------------------------

def test_the_score_row_integrates_the_actual_and_blanks_what_it_cannot_know(shadow):
    srow = sf.build_score_row(shadow.day, 3.0, 2, env={},
                              history_fn=lambda e, ent, s, t: shadow.flat_power(500.0),
                              version="abc1234")
    assert srow["data_quality"] == "SHADOW", "score stamps SHADOW"
    assert abs(srow["solar_actual_kwh"] - 12.0) < 0.2, \
        f"actual integrates the 500 W day to ~12 kWh {srow['solar_actual_kwh']}"
    assert srow["solar_error_pct"] == round(
        (3.0 - srow["solar_actual_kwh"]) / srow["solar_actual_kwh"] * 100, 1), \
        f"error is (forecast-actual)/actual {srow['solar_error_pct']}"
    assert srow["soc_at_1530"] == "", "SoC is blank, not zero"
    assert srow["expected_export_kwh"] == "", "expected export is blank, not zero"
    assert srow["realised_cash_gbp"] == "", "realised cash is blank, not zero"
    assert "LARGE_MISS" in srow["notes"], f"a large miss is flagged {srow['notes']}"


def test_a_day_with_no_generation_data_scores_nothing(shadow):
    empty = sf.build_score_row(shadow.day, 3.0, 2, env={},
                               history_fn=lambda e, ent, s, t: [], version="abc")
    assert empty["solar_error_pct"] == "" and "NO_GENERATION_DATA" in empty["notes"], \
        "a day with no generation data scores nothing"


# --- pending selection and the scoring run ----------------------------------------

def test_pending_selection(shadow):
    sf.capture(shadow.day, env={}, forecast_fn=shadow.forecast,
               capture_csv=shadow.cap, version="abc1234")
    sf.capture(datetime.date(2026, 10, 19), env={}, forecast_fn=lambda e, d: {},
               capture_csv=shadow.cap, version="abc")
    later = datetime.datetime(2026, 10, 22, 9, 0)
    pend = sf.pending_captures(now=later, capture_csv=shadow.cap, score_csv=shadow.score)
    assert [r["operating_day"] for r in pend] == ["2026-10-20"], \
        f"only the day that actually held a forecast is pending {[r.get('operating_day') for r in pend]}"
    early = datetime.datetime(2026, 10, 20, 12, 0)
    assert [r["operating_day"] for r in
            sf.pending_captures(now=early, capture_csv=shadow.cap, score_csv=shadow.score)] == [], \
        "a capture is not scored before its operating day completes"
    assert all(r["operating_day"] != "2026-10-19" for r in pend), \
        "an unscorable capture (no forecast entries) is never scored later"


def test_scoring_is_idempotent(shadow):
    sf.capture(shadow.day, env={}, forecast_fn=shadow.forecast,
               capture_csv=shadow.cap, version="abc1234")
    later = datetime.datetime(2026, 10, 22, 9, 0)
    rows = sf.score_pending({}, history_fn=lambda e, ent, s, t: shadow.flat_power(500.0),
                            capture_csv=shadow.cap, score_csv=shadow.score, now=later)
    assert len(rows) == 1, "the pending day is scored"
    rows2 = sf.score_pending({}, history_fn=lambda e, ent, s, t: shadow.flat_power(500.0),
                             capture_csv=shadow.cap, score_csv=shadow.score, now=later)
    assert rows2 == [], "a scored day is not scored twice"


def test_the_summary_counts_and_medians_the_scored_days(shadow):
    sf.capture(shadow.day, env={}, forecast_fn=shadow.forecast,
               capture_csv=shadow.cap, version="abc1234")
    later = datetime.datetime(2026, 10, 22, 9, 0)
    rows = sf.score_pending({}, history_fn=lambda e, ent, s, t: shadow.flat_power(500.0),
                            capture_csv=shadow.cap, score_csv=shadow.score, now=later)
    n, med, mae = sf.summarise(shadow.score, 10)
    assert n == 1, f"summary counts the scored day n={n}"
    assert med == rows[0]["solar_error_pct"], f"summary reports the median error {med}"
    assert sf.summarise(shadow.score, 10)[0] == 1, \
        "blank-scored rows are excluded from the summary"


# --- guards -----------------------------------------------------------------------

def test_appending_into_a_drifted_capture_csv_is_refused(shadow):
    with open(shadow.cap, "w", newline="") as f:
        f.write("wrong,header\n1,2\n")
    raised = False
    try:
        sf.capture(shadow.day, env={}, forecast_fn=shadow.forecast, capture_csv=shadow.cap)
    except lpc.SchemaDriftError:
        raised = True
    assert raised, "appending into a drifted capture CSV is refused"


def test_the_module_never_touches_the_write_paths():
    with open(os.path.join(SCRIPTS, "luxpower_shadow_forecast.py"), encoding="utf-8") as f:
        src = f.read()
    assert "TRIAL_CSV" not in src and "luxpower_optimizer_history" not in src, \
        "never touches the trial or optimizer-history CSV"
    assert "run_optimization" not in src and "log_execution_csv" not in src, \
        "never imports the inverter write path"
    assert "update_ha_sensor" not in src and "POST" not in src, "only reads Home Assistant"


def test_no_write_changes_nothing(shadow):
    sf.capture(shadow.day, env={}, forecast_fn=shadow.forecast,
               capture_csv=shadow.cap, version="abc1234")
    with open(shadow.score, "w", newline="") as f:
        f.write("")
    before = pathlib.Path(shadow.score).read_text()
    rc = sf.main(["--score-only", "--no-write", "--capture-csv", shadow.cap,
                  "--score-csv", shadow.score])
    assert rc == 0, f"--no-write exits 0 rc={rc}"
    assert pathlib.Path(shadow.score).read_text() == before, "--no-write appends nothing"


# --- scheduler wiring: the default scheduled run includes the live alternative -----

@pytest.fixture
def scheduled(monkeypatch):
    """The scheduler's collaborators, stubbed: no HA, no capture, no scoring."""
    monkeypatch.setattr(sf.lpc, "load_ha_env",
                        lambda *a, **k: {"HA_URL": "http://ha", "HA_TOKEN": "token"})
    monkeypatch.setattr(sf, "capture", lambda *a, **k: None)
    monkeypatch.setattr(sf, "score_pending", lambda *a, **k: [])


def test_the_scheduled_run_includes_the_live_comparison(scheduled, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(live_shadow, "run",
                        lambda *a, **k: calls.append(1) or "LIVE OPENMETEO SHADOW")
    rc = sf.main([])
    out = capsys.readouterr().out
    assert rc == 0 and calls, "scheduled shadow run calls live Open-Meteo comparison"
    assert "LIVE OPENMETEO SHADOW" in out, "live comparison is included in scheduled output"


def test_a_live_shadow_failure_does_not_fail_the_job(scheduled, monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("forecast unavailable")
    monkeypatch.setattr(live_shadow, "run", boom)
    rc = sf.main([])
    out = capsys.readouterr().out
    assert rc == 0, "live shadow failure does not fail existing shadow job"
    assert "LIVE SHADOW FAILED" in out, "live shadow failure is distinctly reported"
