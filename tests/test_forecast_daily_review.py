#!/usr/bin/env python3
"""Tests for the daily forecast-performance review tool.

Converted to pytest (TASK-43). The assertions are unchanged; the two cases that made
their own temp dir now take `tmp_path`, the module constant they used to save and restore
by hand is monkeypatched, and the runner is gone:
`pytest tests/test_forecast_daily_review.py`.
"""

import datetime

import pytest

pytestmark = pytest.mark.usefixtures("isolated_state")

from luxpower import forecast_daily_review as fdr  # noqa: E402

DAY = datetime.date(2026, 10, 26)


def test_om_parse_and_day_filter():
    def fake_fetch(url):
        return {
            "hourly": {
                "time": [f"{DAY}T{h:02d}:00" for h in range(6, 12)] + ["2026-10-27T07:00"],
                "shortwave_radiation": [100.0 * (h - 5) for h in range(6, 12)] + [999.0],
            }
        }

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


def test_score_day_loo_fit_and_append():
    ghi = {9: 0.1, 10: 0.2}
    # history k: three prior days, k = actual/ghi = 5.0, 7.0 and 20.0 -> median 7.0
    # (a mean would say 10.67, so this pins the median rather than a two-value average)
    r1 = fdr.score_alt_day(DAY, ghi, actual=3.0, history_k=[5.0, 7.0, 20.0])
    assert r1 is not None
    assert r1["k_used"] == 7.0, r1
    assert r1["days_in_fit"] == 3
    # forecast = 0.3 * 7.0 = 2.1 vs actual 3.0 -> -30%
    assert r1["error_pct"] == -30.0, r1
    # TASK-54: the row is appended to the store, not a CSV.
    rows = fdr._read(fdr.ALT_SCORES_CSV)
    assert len(rows) == 1 and rows[0]["operating_day"] == DAY.isoformat()
    # small actual: not scored
    assert fdr.score_alt_day(DAY, ghi, actual=0.01, history_k=[5.0]) is None
    # no history: not scored (no fit available)
    assert fdr.score_alt_day(DAY, ghi, actual=3.0, history_k=[]) is None


def test_review_table_and_streak():
    # TASK-54: seed the two stores the review reads instead of two CSVs.
    from luxpower import db as ldb

    ldb.write(
        "luxpower_shadow_score",
        {"computed_at": "t1", "operating_day": "2026-10-25", "solar_error_pct": 57.4, "notes": ""},
    )
    ldb.write(
        "luxpower_shadow_score",
        {"computed_at": "t2", "operating_day": "2026-10-26", "solar_error_pct": -20.0, "notes": "LARGE_MISS"},
    )
    ldb.write(
        "forecast_alt_scores",
        {
            "scored_at": "t",
            "operating_day": "2026-10-26",
            "ghi_kwh_m2": 0.4,
            "k_used": 6.0,
            "days_in_fit": 3,
            "forecast_kwh": 2.4,
            "actual_kwh": 2.8,
            "error_pct": -14.3,
        },
    )
    out = fdr.review(window=7)
    assert "2026-10-25 | 57.4 | -" in out, out
    assert "2026-10-26 | -20.0 | -14.3" in out, out
    assert "v3 LARGE_MISS streak: 1" in out, out
    assert "mean |err|" in out and "openmeteo" in out, out


# --- Issue #17: Comprehensive forecast_daily_review coverage hardening ----------


def test_om_historical_forecast_default_get_and_unknown_table(monkeypatch):
    import json

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps(
                {
                    "hourly": {
                        "time": [f"{DAY}T10:00", f"{DAY}T11:00"],
                        "shortwave_radiation": [500.0, None],
                    }
                }
            ).encode("utf-8")

    monkeypatch.setattr(fdr.urllib.request, "urlopen", lambda url, timeout=30: _Resp())
    ghi = fdr.om_historical_forecast(DAY)
    assert ghi == {10: 0.5}

    with pytest.raises(ValueError, match="no store table"):
        fdr._read("/tmp/not_a_known_table.csv")


def test_actual_kwh_missing_url_and_integration(tmp_path, monkeypatch):
    missing_env = tmp_path / "missing.env"
    monkeypatch.setattr(fdr, "HA_ENV_FILE", str(missing_env))
    with pytest.raises(RuntimeError, match="no HA_URL"):
        fdr.actual_kwh(DAY)

    env_file = tmp_path / "ha.env"
    env_file.write_text("HA_URL=http://ha.local:8123\nHA_TOKEN=tok\n", encoding="utf-8")
    monkeypatch.setattr(fdr, "HA_ENV_FILE", str(env_file))

    def fake_history(env, entity, start, end):
        assert env["HA_URL"] == "http://ha.local:8123"
        t0 = start + datetime.timedelta(hours=8)
        t1 = t0 + datetime.timedelta(hours=1)
        return [(t0, 1000.0), (t1, 0.0)]

    kwh = fdr.actual_kwh(DAY, history_fn=fake_history)
    assert kwh == pytest.approx(1.0, abs=0.05)


def test_review_empty_and_main_first_run_plus_idempotent_rerun(monkeypatch, capsys):
    from luxpower import db as ldb

    assert fdr.review() == "no shadow scores yet"

    yesterday = datetime.date.today() - datetime.timedelta(days=1)
    prior_day = yesterday - datetime.timedelta(days=1)
    # Seed one prior alt row so history_k is non-empty and yesterday can be scored
    ldb.write(
        "forecast_alt_scores",
        {
            "scored_at": "t0",
            "operating_day": prior_day.isoformat(),
            "ghi_kwh_m2": 1.0,
            "k_used": 4.0,
            "days_in_fit": 1,
            "forecast_kwh": 4.0,
            "actual_kwh": 5.0,
            "error_pct": -20.0,
        },
    )
    ldb.write(
        "luxpower_shadow_score",
        {
            "computed_at": "t1",
            "operating_day": yesterday.isoformat(),
            "solar_error_pct": 12.5,
            "notes": "",
        },
    )

    calls = {"om": 0, "act": 0}

    def fake_om(day):
        calls["om"] += 1
        assert day == yesterday
        return {11: 0.5, 12: 0.5}

    def fake_act(day):
        calls["act"] += 1
        assert day == yesterday
        return 4.0

    monkeypatch.setattr(fdr, "om_historical_forecast", fake_om)
    monkeypatch.setattr(fdr, "actual_kwh", fake_act)

    assert fdr.main([]) == 0
    out1 = capsys.readouterr().out
    assert yesterday.isoformat() in out1
    assert calls == {"om": 1, "act": 1}

    # Re-run on same day must be idempotent (no second fetch/append)
    assert fdr.main([]) == 0
    _ = capsys.readouterr().out
    assert calls == {"om": 1, "act": 1}
    assert len(fdr._read(fdr.ALT_SCORES_CSV)) == 2


def test_review_and_main_handle_none_mae_and_zero_ghi(monkeypatch, capsys):
    """#170: review() handles v3_mae=None and main() skips ghi_kwh_m2=0 rows cleanly."""
    from luxpower import db as ldb

    yesterday = datetime.date.today() - datetime.timedelta(days=1)
    ldb.write(
        "luxpower_shadow_score",
        {
            "computed_at": "t0",
            "operating_day": yesterday.isoformat(),
            "solar_error_pct": None,
            "notes": "",
        },
    )
    out = fdr.review()
    assert "n/a" in out

    ldb.write(
        "forecast_alt_scores",
        {
            "scored_at": "t0",
            "operating_day": (yesterday - datetime.timedelta(days=1)).isoformat(),
            "ghi_kwh_m2": 0.0,
            "k_used": 0.0,
            "days_in_fit": 0,
            "actual_kwh": 1.0,
            "forecast_kwh": 0.0,
            "error_pct": None,
        },
    )
    monkeypatch.setattr(fdr, "om_historical_forecast", lambda _d: {12: 1.0})
    monkeypatch.setattr(fdr, "actual_kwh", lambda _d: 2.0)
    assert fdr.main([]) == 0
    _ = capsys.readouterr()
