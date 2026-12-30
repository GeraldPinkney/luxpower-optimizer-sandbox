"""Verification suite for the Stage 0 trial harness (luxpower_optimizer_trial_log.py).

The harness decides whether live mode is safe, so its maths is tested directly:
1. Energy integration over HA recorder series (zero-order hold across state changes).
2. Value-at / min-between lookups from SoC history.
3. Operating-day tariff selection across the 19 Oct Flux change.
4. Trial floor constant and breach detection.
5. Expectation parsing from the optimizer history CSV.
6. Default operating day = the day that finished at 02:00 today.

Converted from the script-style runner (TASK-41). The check names are kept verbatim
as assertion messages. The four operating-day boundary cases became parametrised;
the module-level `OPT_HISTORY_CSV` / `TRIAL_CSV` swaps became monkeypatch, so a case
cannot leak its test CSV into the next one; and the report section, which used to
run against one accumulating temp file, now seeds its own rows per case.
"""

import datetime

import pytest

from luxpower import trial_log as t

pytestmark = pytest.mark.usefixtures("isolated_state")

UTC = datetime.UTC

STORED_ROW = {
    "operating_day": "2026-10-16",
    "expected_solar_kwh": "8.66",
    "actual_solar_kwh": "12.92",
    "solar_err_pct": "49.2",
    "expected_soc_1530": "36.0",
    "actual_soc_1530": "100.0",
    "soc_err_pts": "64.0",
    "forecast_ok": "False",
    "expected_export_kwh": "5.53",
    "actual_export_kwh_peak": "3.247",
    "export_err_pct": "-41.3",
    "actual_export_total_kwh": "11.9",
    "export_outside_peak_kwh": "8.653",
    "expected_savings_gbp": "0.88",
    "actual_cash_gbp": "0.35",
    "cash_err_gbp": "-0.53",
    "peak_import_kwh": "0.149",
    "min_soc_evening": "32.0",
    "floor_breach": "False",
    "notes": "held",
    "forecast_parser_version": "1",
}


def utc(y, m, d, hh=0, mm=0):
    return datetime.datetime(y, m, d, hh, mm, tzinfo=UTC)


@pytest.fixture
def trial_csv(tmp_path):
    """The store the trial log writes to (TASK-55: there is no CSV).

    The name is kept so the cases below read the same; the fixture exists to make the
    dependency explicit, and `isolated_state` supplies the tmp store.
    """
    return tmp_path


@pytest.fixture
def history_csv():
    """The optimizer history the expectation parser reads, with three real rows.

    TASK-55: the parser reads the store, so the rows are seeded there. The name is
    kept so the cases below read the same.
    """
    from luxpower import db as ldb

    rows = [
        {
            "timestamp": "2026-10-15T01:00:46+00:00",
            "execution_pass": "PASS_1_MORNING",
            "physical_soc": 41,
            "virtual_soc": 36.0,
            "solar_forecast_today_kwh": 8.66,
            "target_cutoff_soc": 36.0,
            "ac_charge_action": "ENABLED",
            "exportable_surplus_kwh": 0,
            "export_target_watts": 0,
            "arbitrage_viable": True,
            "estimated_savings_gbp": 0.3,
            "status": "DRY_RUN_SUCCESS",
        },
        {
            "timestamp": "2026-10-15T14:30:46+00:00",
            "execution_pass": "PASS_2_EVENING",
            "physical_soc": 99,
            "virtual_soc": 99.0,
            "solar_forecast_today_kwh": 8.66,
            "target_cutoff_soc": 99.0,
            "ac_charge_action": "DISABLED",
            "exportable_surplus_kwh": 6.22,
            "export_target_watts": 2072,
            "arbitrage_viable": True,
            "estimated_savings_gbp": 0.65,
            "status": "CALIBRATED_DRY_RUN_SUCCESS",
        },
        {
            "timestamp": "2026-10-14T14:30:46+00:00",
            "execution_pass": "PASS_2_EVENING",
            "physical_soc": 98,
            "virtual_soc": 98.0,
            "solar_forecast_today_kwh": 8.66,
            "target_cutoff_soc": 98.0,
            "ac_charge_action": "DISABLED",
            "exportable_surplus_kwh": 9.9,
            "export_target_watts": 3000,
            "arbitrage_viable": True,
            "estimated_savings_gbp": 9.9,
            "status": "DRY_RUN_SUCCESS",
        },
    ]
    for row in rows:
        ldb.write("history", row)
    return rows


def lines_of(path):
    with open(path, encoding="utf-8") as f:
        return [line for line in f if line.strip()]


# --- 1. zero-order-hold energy integration --------------------------------------


def test_constant_load_integrates_to_energy():
    # 1000 W held for a full hour -> 1.0 kWh, with one state change plus tail.
    samples = [(utc(2026, 10, 15, 0, 0), 1000.0), (utc(2026, 10, 15, 0, 30), 1000.0)]
    kwh, held = t.integrate_kwh(samples, utc(2026, 10, 15, 0, 0), utc(2026, 10, 15, 1, 0))
    assert kwh == 1.0, "constant 1 kW over 1 h = 1.0 kWh"
    # Both the 30-min inter-sample gap and the 30-min tail exceed the 15-min
    # threshold, so the whole hour is flagged as held-by-assumption.
    assert held == 3600.0, "held-by-assumption duration = 3600s"


def test_a_long_plateau_is_not_discarded():
    # HA only records changes, so a constant plateau must not lose its energy.
    samples = [(utc(2026, 10, 15, 0, 0), 2000.0), (utc(2026, 10, 15, 3, 0), 2000.0)]
    kwh, _ = t.integrate_kwh(samples, utc(2026, 10, 15, 0, 0), utc(2026, 10, 15, 3, 0))
    assert kwh == 6.0, "2 kW plateau over 3 h = 6.0 kWh (no dropped energy)"


def test_zero_load_integrates_to_zero():
    samples = [(utc(2026, 10, 15, 0, 0), 0.0)]
    kwh, _ = t.integrate_kwh(samples, utc(2026, 10, 15, 0, 0), utc(2026, 10, 15, 2, 0))
    assert kwh == 0.0, "0 W for 2 h = 0.0 kWh"


def test_an_empty_series_flags_the_whole_window():
    kwh, held = t.integrate_kwh([], utc(2026, 10, 15, 0, 0), utc(2026, 10, 15, 1, 0))
    assert kwh == 0.0 and held == 3600.0, "empty series -> 0 kWh and full window flagged"


def test_integrate_kwh_clips_pre_start_boundary_state():
    """Issue #104 repro: HA boundary state before start carries forward from start without pre-start energy."""
    start = utc(2026, 10, 15, 15, 30)
    end = utc(2026, 10, 15, 16, 30)
    samples = [(utc(2026, 10, 15, 14, 0), 1000.0), (utc(2026, 10, 15, 16, 0), 0.0)]
    kwh, held = t.integrate_kwh(samples, start, end)
    assert kwh == 0.5
    assert held == 3600.0

    # Multiple pre-start samples: earlier pre-start intervals are ignored completely.
    multi = [(utc(2026, 10, 15, 13, 0), 5000.0), *samples]
    assert t.integrate_kwh(multi, start, end) == (0.5, 3600.0)

    # Single pre-start sample carries across the full window.
    single = [(utc(2026, 10, 15, 14, 0), 500.0)]
    assert t.integrate_kwh(single, start, end) == (0.5, 3600.0)


def test_integrate_kwh_clips_post_end_overshoot():
    """Issue #104 repro: intervals extending past end must stop at end."""
    start = utc(2026, 10, 15, 15, 30)
    end = utc(2026, 10, 15, 16, 30)
    samples = [(utc(2026, 10, 15, 15, 59), 1000.0), (utc(2026, 10, 15, 16, 59), 0.0)]
    kwh, held = t.integrate_kwh(samples, start, end)
    assert kwh == pytest.approx(0.517, abs=0.001)
    assert held == 3600.0


def test_integrate_kwh_all_samples_after_end_flags_full_window():
    start = utc(2026, 10, 15, 15, 30)
    end = utc(2026, 10, 15, 16, 30)
    samples = [(utc(2026, 10, 15, 17, 0), 2000.0), (utc(2026, 10, 15, 18, 0), 0.0)]
    assert t.integrate_kwh(samples, start, end) == (0.0, 3600.0)

    # Even on a short window below MAX_SAMPLE_GAP_S, zero in-window coverage flags the full span.
    short_end = utc(2026, 10, 15, 15, 40)
    assert t.integrate_kwh(samples, start, short_end) == (0.0, 600.0)


def test_integrate_kwh_head_gap_held_seconds_policy():
    """Uncovered head gaps > MAX_SAMPLE_GAP_S count in held_s; short <= 15m head offsets do not."""
    start = utc(2026, 10, 15, 15, 30)
    end = utc(2026, 10, 15, 16, 30)

    # 30-min uncovered head gap followed by dense 5-min samples -> 1800s held, 0.5 kWh.
    dense_late = [(utc(2026, 10, 15, 16, m), 1000.0) for m in range(0, 30, 5)]
    kwh, held = t.integrate_kwh(dense_late, start, end)
    assert kwh == pytest.approx(0.5, abs=0.001)
    assert held == 1800.0

    # 5-min uncovered head offset followed by dense 5-min samples -> 0s held.
    dense_near = [(start + datetime.timedelta(minutes=m), 1000.0) for m in range(5, 60, 5)]
    kwh2, held2 = t.integrate_kwh(dense_near, start, end)
    assert kwh2 == pytest.approx(55.0 / 60.0, abs=0.001)
    assert held2 == 0.0


# --- 2. SoC history lookups ------------------------------------------------------


def test_soc_history_lookups():
    soc = [
        (utc(2026, 10, 15, 12, 0), 80.0),
        (utc(2026, 10, 15, 15, 0), 95.0),
        (utc(2026, 10, 15, 16, 30), 90.0),
        (utc(2026, 10, 15, 18, 0), 60.0),
    ]
    at_1530 = t.value_at(soc, utc(2026, 10, 15, 15, 30))
    assert at_1530 == 95.0, "value at 15:30 = last sample at/before (95.0)"
    assert t.min_value_between(soc, utc(2026, 10, 15, 16, 0), utc(2026, 10, 16, 2, 0)) == 60.0, (
        "min SoC 16:00-02:00 = 60.0"
    )
    assert t.value_at(soc, utc(2026, 10, 15, 11, 0)) is None, "nothing before first sample -> None"


# --- 3. tariff tier across the 19 Oct Flux change --------------------------------


def test_tariff_tier_across_the_flux_change():
    pre = t.tariff_for(datetime.date(2026, 10, 18))
    post = t.tariff_for(datetime.date(2026, 10, 19))
    assert pre["export_peak_p"] == 29.005, "18 Oct uses pre-change rates"
    assert post["export_peak_p"] == 30.164, "19 Oct uses post-change rates"


# --- 4. trial floor and breach detection -----------------------------------------


def test_trial_floor_and_breach_detection():
    assert t.TRIAL_FLOOR_PERCENT == 20.0, "trial floor constant is 20.0"
    assert t.TRIAL_FLOOR_PERCENT > 19.9, "19.9% counts as a breach"
    assert not (t.TRIAL_FLOOR_PERCENT > 20.1), "20.1% does not breach"


# --- 5. expectation parsing from the optimizer history CSV -----------------------


def test_expectation_parsing_from_the_history_csv(history_csv):
    p1, p2 = t.read_expectations(datetime.date(2026, 10, 15))
    assert p1 is not None and p1["ac_charge_action"] == "ENABLED", "Pass 1 row found for 15 Oct"
    assert p2 is not None and t.fnum(p2, "exportable_surplus_kwh") == 6.22, (
        "Pass 2 row is 15 Oct, not the newer 14 Oct row"
    )
    assert t.fnum(p1, "does_not_exist") is None, "fnum returns None on missing key"
    p1_other, p2_other = t.read_expectations(datetime.date(2026, 10, 13))
    assert p1_other is None and p2_other is None, "day with no rows -> (None, None)"


# --- 6. default operating day window ---------------------------------------------


def test_the_operating_day_constants():
    assert t.DAY_START_HOUR == 2, "operating day starts at 02:00"
    assert t.PEAK_WINDOW == (16, 19), "peak window is 16:00-19:00"


@pytest.mark.parametrize(
    "when, expected, label",
    [
        (
            datetime.datetime(2026, 10, 17, 8, 0, tzinfo=UTC),
            datetime.date(2026, 10, 16),
            "at 08:00 on 17 Oct the last completed day is 16 Oct",
        ),
        (
            datetime.datetime(2026, 10, 16, 15, 0, tzinfo=UTC),
            datetime.date(2026, 10, 15),
            "at 15:00 on 16 Oct the last completed day is 15 Oct",
        ),
        # P-70: 01:00Z on 17 Oct is 02:00 BST, i.e. exactly on the boundary, so the 16 Oct
        # operating day has just closed. The previous expectation (15 Oct) encoded the
        # naive-UTC implementation that ignored the London conversion.
        (
            datetime.datetime(2026, 10, 17, 1, 0, tzinfo=UTC),
            datetime.date(2026, 10, 16),
            "at 01:00Z on 17 Oct (02:00 BST, window just closed) last completed day is 16 Oct",
        ),
        (
            datetime.datetime(2026, 10, 17, 3, 0, tzinfo=UTC),
            datetime.date(2026, 10, 16),
            "at 03:00 on 17 Oct the day that just closed is 16 Oct",
        ),
    ],
    ids=lambda v: v.isoformat() if isinstance(v, datetime.datetime) else "",
)
def test_default_operating_day_boundaries(when, expected, label):
    assert t.default_operating_day(when) == expected, label


# --- 12a. the trial CSV schema guard ---------------------------------------------


def test_two_appends_land_as_two_store_rows(trial_csv):
    """TASK-55: there is no CSV header to write once, so the property that survives is
    that two appends are two rows, each carrying the values it was given."""
    t.append_row({"operating_day": "2026-10-16", "actual_solar_kwh": "12.92"})
    t.append_row({"operating_day": "2026-10-17", "actual_solar_kwh": "11.0"})
    rows = {r["operating_day"]: r for r in t._rows_from_store()}
    assert sorted(rows) == ["2026-10-16", "2026-10-17"], "two appends are two rows, one per operating day"
    assert rows["2026-10-16"]["actual_solar_kwh"] == 12.92, "the first row keeps the value it was given"
    assert rows["2026-10-17"]["actual_solar_kwh"] == 11.0, "the second row keeps the value it was given"


# --- 12c/12d. daily reporting from a stored row ----------------------------------


def test_report_logged_day_reports_the_stored_numbers(trial_csv, capsys):
    t.append_row(STORED_ROW)
    found = t.report_logged_day(datetime.date(2026, 10, 16))
    out = capsys.readouterr().out
    assert found is True, "report_logged_day finds a stored day"
    assert "operating day 2026-10-16" in out and "nothing to do" not in out, (
        "it prints the day's report, not 'nothing to do'"
    )
    assert "8.66 kWh vs actual 12.92 kWh" in out and "min 32.0% vs floor 20.0%" in out, (
        "the stored numbers are what gets printed"
    )
    # Regression: the stored row carries floor_breach as the string "False", which is
    # truthy - this once printed a false floor BREACH.
    assert "-> ok" in out and "BREACH" not in out, "stored 'False' renders as ok, not BREACH"
    assert "within 5pts: no" in out, "stored 'False' forecast_ok renders as no"


def test_re_reporting_says_the_consumption_is_not_stored(trial_csv, capsys):
    t.append_row(STORED_ROW)
    t.report_logged_day(datetime.date(2026, 10, 16))
    out = capsys.readouterr().out
    assert "consumption not stored in this row" in out, (
        "re-reporting says so rather than showing a blank consumption figure"
    )


def test_an_unlogged_day_reports_false(trial_csv, capsys):
    t.append_row(STORED_ROW)
    missing = t.report_logged_day(datetime.date(2026, 10, 1))
    assert missing is False, "an unlogged day reports False (nothing invented)"


def test_a_genuine_breach_is_still_flagged(trial_csv, capsys):
    breach = dict(STORED_ROW)
    breach["floor_breach"] = "True"
    breach["operating_day"] = "2026-10-12"
    t.append_row(breach)
    t.report_logged_day(datetime.date(2026, 10, 12))
    assert "-> BREACH" in capsys.readouterr().out, "a stored 'True' floor_breach still reports BREACH"


def test_as_bool_handles_bools_and_strings():
    assert (
        t.as_bool(True) is True
        and t.as_bool("True") is True
        and t.as_bool("False") is False
        and t.as_bool(False) is False
        and t.as_bool("") is False
    ), "as_bool handles real bools and strings alike"


def test_a_re_measured_day_replaces_the_stored_row(trial_csv, capsys):
    """TASK-55: the store is keyed on operating_day, so a second measurement of the same
    day replaces the first instead of appending a duplicate. The old CSV could hold two
    rows for one day and read_logged_row had to pick the newest; that ambiguity is gone."""
    t.append_row(STORED_ROW)
    newer = dict(STORED_ROW)
    newer["actual_solar_kwh"] = "9.99"
    newer["soc_err_pts"] = "3.0"
    t.append_row(newer)
    got = t.read_logged_row(datetime.date(2026, 10, 16))
    captured = capsys.readouterr()
    assert got is not None and got["actual_solar_kwh"] == 9.99, "a re-measured day resolves to the newest measurement"
    assert "2 rows for operating day 2026-10-16" not in captured.err, (
        "the store cannot hold two rows for one day, so no duplicate is announced"
    )


# --- TASK-63 item 1: expected_soc_1530 column ------------------------------------


def _seed_soc_series(day, values_by_hm):
    local = t.lpc.LONDON_TZ
    return [(datetime.datetime.combine(day, datetime.time(hh, mm), tzinfo=local), val) for hh, mm, val in values_by_hm]


def test_evaluate_reads_expected_soc_1530_instead_of_virtual_soc(trial_csv, monkeypatch):
    from luxpower import db as ldb

    day = datetime.date(2026, 10, 20)
    local = t.lpc.LONDON_TZ
    ldb.write(
        "history",
        {
            "timestamp": datetime.datetime.combine(day, datetime.time(2, 0), tzinfo=local).isoformat(),
            "execution_pass": "PASS_1_MORNING",
            "physical_soc": 41.0,
            "virtual_soc": 41.0,
            "expected_soc_1530": 58.4,
            "solar_forecast_today_kwh": 10.0,
            "target_cutoff_soc": 41.0,
            "ac_charge_action": "DISABLED",
            "exportable_surplus_kwh": 0.0,
            "export_target_watts": 0,
            "arbitrage_viable": True,
            "estimated_savings_gbp": 0.5,
            "status": "EXECUTED_SUCCESS",
            "forecast_parser_version": str(t.lpc.FORECAST_PARSER_VERSION),
        },
    )

    monkeypatch.setattr(
        t,
        "fetch_history",
        _healthy_ha_series(day, [(2, 0, 41.0), (15, 30, 60.0), (18, 0, 45.0)]),
    )

    row = t.evaluate({}, day, events=[])
    assert row["expected_soc_1530"] == 58.4
    assert row["soc_err_pts"] == 1.6


def test_evaluate_with_null_expected_soc_1530_yields_no_error_or_gate(trial_csv, monkeypatch):
    from luxpower import db as ldb

    day = datetime.date(2026, 10, 21)
    local = t.lpc.LONDON_TZ
    ldb.write(
        "history",
        {
            "timestamp": datetime.datetime.combine(day, datetime.time(2, 0), tzinfo=local).isoformat(),
            "execution_pass": "PASS_1_MORNING",
            "physical_soc": 41.0,
            "virtual_soc": 41.0,
            "solar_forecast_today_kwh": 10.0,
            "target_cutoff_soc": 41.0,
            "ac_charge_action": "DISABLED",
            "exportable_surplus_kwh": 0.0,
            "export_target_watts": 0,
            "arbitrage_viable": True,
            "estimated_savings_gbp": 0.5,
            "status": "EXECUTED_SUCCESS",
            "forecast_parser_version": str(t.lpc.FORECAST_PARSER_VERSION),
        },
    )

    # Actual 42.0 is within 5 pts of virtual_soc (41.0), so reading virtual_soc
    # would falsely pass the Stage 1 gate; NULL expected_soc_1530 must not.
    soc_samples = _seed_soc_series(day, [(2, 0, 41.0), (15, 30, 42.0), (18, 0, 35.0)])
    monkeypatch.setattr(
        t,
        "fetch_history",
        lambda env, entity, start, end: soc_samples if entity == t.ENTITY_SOC else [],
    )

    row = t.evaluate({}, day, events=[])
    assert row["expected_soc_1530"] is None
    assert row["soc_err_pts"] is None
    assert row["forecast_ok"] is None
    ok, considered, _ = t.stage1_gate()
    assert (ok, considered) == (0, 0)


def test_planner_record_carries_expected_soc_1530(tmp_path, monkeypatch):
    from luxpower import optimizer as lpo

    today = datetime.datetime.now(t.lpc.LONDON_TZ).date()
    monkeypatch.setattr(lpo, "PLAN_FILE", str(tmp_path / "plan.json"))
    monkeypatch.setattr(lpo, "FORECAST_GROUPS_JSON", str(tmp_path / "no-groups.json"))
    monkeypatch.setattr(
        lpo, "load_forecast_group", lambda *a, **k: ("EW", {"entries": ["e1"], "forecast_scale": 1.0, "cap_w": None})
    )
    monkeypatch.setattr(lpo, "load_ha_env", lambda *a, **k: {"HA_URL": "http://ha.invalid", "HA_TOKEN": "t"})
    monkeypatch.setattr(lpo, "fetch_physical_soc", lambda env: 42.0)
    monkeypatch.setattr(lpo, "get_historical_load_profile", lambda env, days=7: {h: 0.4 for h in range(24)})
    monkeypatch.setattr(
        lpo,
        "fetch_forecast_entries",
        lambda env: [("e1", {"wh_period": {f"{today.isoformat()}T{h:02d}:00:00+00:00": 900.0 for h in range(8, 17)}})],
    )
    monkeypatch.setattr(lpo, "update_ha_sensor", lambda *a, **k: True)
    monkeypatch.setattr(lpo, "publish_mqtt_sensor", lambda *a, **k: True)

    rec = lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True)
    twin_state = lpo.load_virtual_state()
    p1, _ = t.read_expectations(today)

    assert rec["expected_soc_1530"] == twin_state["virtual_soc_1530"]
    assert p1 is not None and t.fnum(p1, "expected_soc_1530") == twin_state["virtual_soc_1530"]
    assert rec["virtual_soc"] == rec["target_cutoff_soc"]


# --- P-70: operating-day row selection and scheduled-pass preference ----------


def _history_row(timestamp, execution_pass="PASS_1_MORNING", expected_soc_1530=60.0, **extra):
    row = {
        "timestamp": timestamp,
        "execution_pass": execution_pass,
        "physical_soc": 41.0,
        "virtual_soc": 41.0,
        "expected_soc_1530": expected_soc_1530,
        "solar_forecast_today_kwh": 10.0,
        "target_cutoff_soc": 41.0,
        "ac_charge_action": "DISABLED",
        "exportable_surplus_kwh": 0.0,
        "export_target_watts": 0,
        "arbitrage_viable": True,
        "estimated_savings_gbp": 0.5,
        "status": "DRY_RUN_SUCCESS",
        "forecast_parser_version": str(t.lpc.FORECAST_PARSER_VERSION),
    }
    row.update(extra)
    return row


def test_read_expectations_prefers_scheduled_pass1_over_replay(trial_csv, monkeypatch, capsys):
    from luxpower import db as ldb

    day = datetime.date(2026, 11, 16)
    ldb.write("history", _history_row("2026-11-16T02:00:00+00:00", expected_soc_1530=61.0))
    ldb.write("history", _history_row("2026-11-16T13:14:00+00:00", expected_soc_1530=91.0))

    p1, p2 = t.read_expectations(day)
    captured = capsys.readouterr()
    assert p2 is None
    assert p1 is not None
    assert p1["timestamp"] == "2026-11-16T02:00:00+00:00"
    assert t.fnum(p1, "expected_soc_1530") == 61.0
    assert captured.err == ""

    monkeypatch.setattr(
        t,
        "fetch_history",
        _healthy_ha_series(day, [(2, 0, 41.0), (15, 30, 62.0), (18, 0, 45.0)]),
    )
    graded = t.evaluate({}, day, events=[])
    assert graded["expected_soc_1530"] == 61.0
    assert graded["soc_err_pts"] == 1.0


def test_read_expectations_warns_when_falling_back_to_replay(trial_csv, capsys):
    from luxpower import db as ldb

    day = datetime.date(2026, 11, 16)
    ldb.write("history", _history_row("2026-11-16T13:14:00+00:00", expected_soc_1530=91.0))

    p1, _ = t.read_expectations(day)
    captured = capsys.readouterr()
    assert p1 is not None
    assert p1["timestamp"] == "2026-11-16T13:14:00+00:00"
    assert t.fnum(p1, "expected_soc_1530") == 91.0
    assert "WARNING:" in captured.err
    assert "PASS_1_MORNING" in captured.err
    assert "replay" in captured.err.lower()


def test_read_expectations_uses_0200_operating_day_not_calendar_date(trial_csv, capsys):
    from luxpower import db as ldb

    ldb.write("history", _history_row("2026-11-17T01:30:00+00:00", expected_soc_1530=55.0))

    p1_cal, p2_cal = t.read_expectations(datetime.date(2026, 11, 17))
    assert p1_cal is None and p2_cal is None
    assert capsys.readouterr().err == ""

    p1_op, _ = t.read_expectations(datetime.date(2026, 11, 16))
    captured = capsys.readouterr()
    assert p1_op is not None
    assert p1_op["timestamp"] == "2026-11-17T01:30:00+00:00"
    assert "WARNING:" in captured.err


def test_read_expectations_pass2_tie_breaks_on_earliest(trial_csv, capsys):
    from luxpower import db as ldb

    day = datetime.date(2026, 11, 16)
    ldb.write(
        "history",
        _history_row(
            "2026-11-16T16:30:00+00:00",
            execution_pass="PASS_2_EVENING",
            exportable_surplus_kwh=4.4,
        ),
    )
    ldb.write(
        "history",
        _history_row(
            "2026-11-16T14:30:00+00:00",
            execution_pass="PASS_2_EVENING",
            exportable_surplus_kwh=2.2,
        ),
    )

    _, p2 = t.read_expectations(day)
    assert capsys.readouterr().err == ""
    assert p2 is not None
    assert p2["timestamp"] == "2026-11-16T14:30:00+00:00"
    assert t.fnum(p2, "exportable_surplus_kwh") == 2.2


def test_load_ha_env_accepts_explicit_env_file(tmp_path, monkeypatch):
    explicit = tmp_path / "ha.env"
    explicit.write_text("HA_URL=http://explicit.local\nHA_TOKEN=tok-t53\n")
    monkeypatch.setenv("HA_ENV_FILE", str(tmp_path / "other.env"))
    env = t.load_ha_env(ha_env_file=str(explicit))
    assert env == {"HA_URL": "http://explicit.local", "HA_TOKEN": "tok-t53"}


# --- P-71: portal fault-window grading and FAULTED persistence split ----------


def _seed_day_expectations(day):
    from luxpower import db as ldb

    local = t.lpc.LONDON_TZ
    ldb.write(
        "history",
        {
            "timestamp": datetime.datetime.combine(day, datetime.time(2, 0), tzinfo=local).isoformat(),
            "execution_pass": "PASS_1_MORNING",
            "physical_soc": 21.0,
            "virtual_soc": 21.0,
            "expected_soc_1530": 44.4,
            "solar_forecast_today_kwh": 10.0,
            "target_cutoff_soc": 21.0,
            "ac_charge_action": "DISABLED",
            "exportable_surplus_kwh": 0.0,
            "export_target_watts": 0,
            "arbitrage_viable": True,
            "estimated_savings_gbp": 0.50,
            "expected_bill_delta_gbp": 1.25,
            "status": "EXECUTED_SUCCESS",
            "forecast_parser_version": str(t.lpc.FORECAST_PARSER_VERSION),
        },
    )
    ldb.write(
        "history",
        {
            "timestamp": datetime.datetime.combine(day, datetime.time(15, 30), tzinfo=local).isoformat(),
            "execution_pass": "PASS_2_EVENING",
            "physical_soc": 20.0,
            "virtual_soc": 44.4,
            "solar_forecast_today_kwh": 10.0,
            "target_cutoff_soc": 20.0,
            "ac_charge_action": "DISABLED",
            "exportable_surplus_kwh": 5.0,
            "export_target_watts": 1500,
            "arbitrage_viable": True,
            "estimated_savings_gbp": 0.70,
            "status": "EXECUTED_SUCCESS",
            "forecast_parser_version": str(t.lpc.FORECAST_PARSER_VERSION),
        },
    )


def _mock_ha_series(day, soc_hm_vals):
    local = t.lpc.LONDON_TZ

    def at(hh, mm):
        return datetime.datetime.combine(day, datetime.time(hh, mm), tzinfo=local)

    soc_samples = [(at(hh, mm), val) for hh, mm, val in soc_hm_vals]
    solar_samples = [(at(10, 0), 2000.0), (at(12, 0), 0.0)]
    cons_samples = _dense_consumption_series(day, watts=400.0)
    export_samples = [(at(16, 0), 1000.0), (at(18, 0), 0.0)]
    import_samples = [(at(2, 0), 500.0), (at(4, 0), 0.0)]

    def fetch(env, entity, start, end):
        if entity == t.ENTITY_SOC:
            return soc_samples
        if entity == t.ENTITY_SOLAR:
            return solar_samples
        if entity == t.ENTITY_CONSUMPTION:
            return cons_samples
        if entity == t.ENTITY_EXPORT:
            return export_samples
        if entity == t.ENTITY_IMPORT:
            return import_samples
        return []

    return fetch


def test_evaluate_faulted_day_stores_faulted_and_nulls_derived_fields(trial_csv, monkeypatch):
    day = datetime.date(2026, 11, 18)
    _seed_day_expectations(day)
    # 18 Nov SoC moved briefly during the 30 min gap between W000 faults, so
    # soc_liveness alone is MEASURED while the portal W000 overlap is ~23.5h.
    monkeypatch.setattr(
        t,
        "fetch_history",
        _mock_ha_series(day, [(0, 0, 21.0), (10, 51, 18.0), (11, 3, 19.0), (11, 12, 20.0), (18, 0, 20.0)]),
    )
    events = [
        {
            "id": "71007422",
            "event": "W000",
            "status": "CLOSE",
            "startTime": "2026-11-18 11:19:59",
            "renormalTime": "2026-11-19 08:59:42",
        },
        {
            "id": "70471779",
            "event": "W000",
            "status": "CLOSE",
            "startTime": "2026-11-11 20:19:26",
            "renormalTime": "2026-11-18 10:50:07",
        },
    ]

    row = t.evaluate({}, day, events=events)
    stored = t.read_logged_row(day)

    for rec in (row, stored):
        assert rec["data_quality"] == "FAULTED"
        assert "W000 23.5h in day (#70471779, #71007422)" in rec["notes"]
        assert "SOC_UNSCORED" in rec["notes"]
        for nulled in ("solar_err_pct", "soc_err_pts", "export_err_pct", "cash_err_gbp", "forecast_ok", "stage1_gate"):
            assert rec[nulled] is None, f"{nulled} must be null on a FAULTED day"
        assert rec["expected_solar_kwh"] == 10.0
        assert rec["actual_solar_kwh"] == 4.0
        assert rec["expected_soc_1530"] == 44.4
        assert rec["actual_soc_1530"] == 20.0
        assert rec["expected_export_kwh"] == 5.0
        assert rec["actual_export_kwh_peak"] == 2.0
        assert rec["expected_savings_gbp"] == 0.7
        assert rec["actual_cash_gbp"] is not None
        assert rec["peak_import_kwh"] is not None
        assert rec["min_soc_evening"] == 20.0

    ok, considered, _ = t.stage1_gate()
    assert (ok, considered) == (0, 0)


def test_evaluate_portal_error_fails_closed_as_faulted(trial_csv, monkeypatch):
    day = datetime.date(2026, 11, 18)
    _seed_day_expectations(day)
    monkeypatch.setattr(
        t,
        "fetch_history",
        _mock_ha_series(day, [(2, 0, 41.0), (15, 30, 45.0), (18, 0, 35.0)]),
    )

    def boom():
        raise RuntimeError("portal unreachable")

    monkeypatch.setattr(t, "_fetch_portal_events", boom)

    row = t.evaluate({}, day)
    stored = t.read_logged_row(day)

    for rec in (row, stored):
        assert rec["data_quality"] == "FAULTED"
        assert "PORTAL_UNREADABLE: portal unreachable" in rec["notes"]
        for nulled in ("solar_err_pct", "soc_err_pts", "export_err_pct", "cash_err_gbp", "forecast_ok", "stage1_gate"):
            assert rec[nulled] is None
        assert rec["actual_soc_1530"] == 45.0
        assert rec["actual_solar_kwh"] == 4.0


def test_evaluate_empty_events_changes_nothing(trial_csv, monkeypatch):
    day = datetime.date(2026, 10, 20)
    _seed_day_expectations(day)
    monkeypatch.setattr(
        t,
        "fetch_history",
        _mock_ha_series(day, [(2, 0, 41.0), (15, 30, 46.0), (18, 0, 35.0)]),
    )

    row = t.evaluate({}, day, events=[])
    stored = t.read_logged_row(day)

    for rec in (row, stored):
        assert rec["data_quality"] == "MEASURED"
        assert rec["soc_err_pts"] == 1.6
        assert bool(rec["forecast_ok"]) is True
        assert rec["solar_err_pct"] == -60.0
        assert rec["export_err_pct"] == -60.0
        assert rec["cash_err_gbp"] is not None
        assert "W000" not in rec["notes"]
        assert "PORTAL_UNREADABLE" not in rec["notes"]


# --- #59: Europe/London windows and PEP 495 DST duration safety ----------------


@pytest.mark.parametrize(
    ("day", "expected_hours"),
    [
        (datetime.date(2026, 3, 28), 23.0),  # 02:00 Mar 28 GMT -> 02:00 Mar 29 BST = 23h
        (datetime.date(2026, 10, 24), 25.0),  # 02:00 Oct 24 BST -> 02:00 Oct 25 GMT = 25h
    ],
)
def test_soc_liveness_computes_true_elapsed_hours_across_london_dst(day, expected_hours):
    london = t.lpc.LONDON_TZ
    start = datetime.datetime.combine(day, datetime.time(2, 0), tzinfo=london)
    end = datetime.datetime.combine(day + datetime.timedelta(days=1), datetime.time(2, 0), tzinfo=london)
    samples = [(start, 55.0)]
    status, detail = t.soc_liveness(samples, start, end)
    assert status == "FROZEN"
    assert f"held for {expected_hours:.1f}h" in detail

    moving = [(start, 55.0), (end, 60.0)]
    status2, detail2 = t.soc_liveness(moving, start, end)
    assert status2 == "MEASURED"
    assert f"over {expected_hours:.1f}h" in detail2


def test_evaluate_builds_london_bst_windows_even_under_utc_host(trial_csv, monkeypatch):
    """During BST (2026-07-15), 15:30 London is 14:30 UTC and 16:00-19:00 London is 15:00-18:00 UTC."""
    london = t.lpc.LONDON_TZ
    day = datetime.date(2026, 7, 15)
    _seed_day_expectations(day)

    captured_windows = {}
    base_fetch = _healthy_ha_series(day)

    def fake_fetch(env, entity, start, end):
        captured_windows.setdefault(entity, []).append((start, end))
        if entity == t.ENTITY_SOC:
            # 14:30 UTC = 15:30 BST (SoC 46.0%); 15:30 UTC = 16:30 BST (SoC 30.0%).
            # A broken UTC-offset window would pick 30.0% instead of 46.0%.
            return [
                (utc(2026, 7, 15, 1, 0), 41.0),
                (utc(2026, 7, 15, 14, 30), 46.0),
                (utc(2026, 7, 15, 15, 30), 30.0),
            ]
        return base_fetch(env, entity, start, end)

    monkeypatch.setattr(t, "fetch_history", fake_fetch)
    row = t.evaluate({}, day, events=[])

    assert row["actual_soc_1530"] == 46.0
    assert row["soc_err_pts"] == 1.6
    # #123: unified London BST fetch [00:00 D BST, 02:00 D+1 BST) covers both solar and operating day.
    exp_start, exp_end = captured_windows[t.ENTITY_EXPORT][0]
    assert exp_start.tzinfo == london
    assert exp_end.tzinfo == london
    assert exp_start.astimezone(UTC) == utc(2026, 7, 14, 23, 0)
    assert exp_end.astimezone(UTC) == utc(2026, 7, 16, 1, 0)
    imp_start, imp_end = captured_windows[t.ENTITY_IMPORT][0]
    assert imp_start.tzinfo == london
    assert imp_start.astimezone(UTC) == utc(2026, 7, 14, 23, 0)
    assert imp_end.astimezone(UTC) == utc(2026, 7, 16, 1, 0)
    # Peak export still integrates 16:00-19:00 BST (15:00-18:00 UTC) -> 2.0 kWh from _healthy_ha_series.
    assert row["actual_export_kwh_peak"] == 2.0


# --- #57: API_TIMEOUT_FALLBACK excluded and fallback-only days graded FAULTED --


def _seed_history_row(
    day,
    hh,
    mm,
    execution_pass,
    status,
    *,
    physical_soc=41.0,
    expected_soc_1530=58.0,
    solar_forecast=10.0,
    savings=0.5,
    exportable=0.0,
):
    from luxpower import db as ldb

    ldb.write(
        "history",
        {
            "timestamp": datetime.datetime.combine(day, datetime.time(hh, mm), tzinfo=t.lpc.LONDON_TZ).isoformat(),
            "execution_pass": execution_pass,
            "physical_soc": physical_soc,
            "virtual_soc": physical_soc,
            "expected_soc_1530": expected_soc_1530,
            "solar_forecast_today_kwh": solar_forecast,
            "target_cutoff_soc": physical_soc,
            "ac_charge_action": None if status == "API_TIMEOUT_FALLBACK" else "DISABLED",
            "exportable_surplus_kwh": exportable,
            "export_target_watts": None if status == "API_TIMEOUT_FALLBACK" else 0,
            "arbitrage_viable": None if status == "API_TIMEOUT_FALLBACK" else True,
            "estimated_savings_gbp": savings,
            "status": status,
            "forecast_parser_version": str(t.lpc.FORECAST_PARSER_VERSION),
        },
    )


def test_read_expectations_excludes_api_timeout_fallback_but_keeps_infeasible_forecast(trial_csv):
    day = datetime.date(2026, 11, 20)
    # Scheduled 02:00 PASS_1 timed out; retry at 02:15 succeeded with INFEASIBLE_FORECAST_DRY_RUN.
    _seed_history_row(
        day,
        2,
        0,
        "PASS_1_MORNING",
        "API_TIMEOUT_FALLBACK",
        physical_soc=None,
        expected_soc_1530=None,
        solar_forecast=None,
        savings=None,
        exportable=None,
    )
    _seed_history_row(
        day,
        2,
        15,
        "PASS_1_MORNING",
        "INFEASIBLE_FORECAST_DRY_RUN",
        physical_soc=42.0,
        expected_soc_1530=55.0,
        solar_forecast=4.2,
        savings=0.1,
    )
    _seed_history_row(
        day,
        15,
        30,
        "PASS_2_EVENING",
        "INFEASIBLE_FORECAST",
        physical_soc=54.0,
        expected_soc_1530=54.0,
        solar_forecast=4.2,
        savings=0.0,
        exportable=0.0,
    )

    p1, p2 = t.read_expectations(day)
    assert p1 is not None and p1["status"] == "INFEASIBLE_FORECAST_DRY_RUN"
    assert p2 is not None and p2["status"] == "INFEASIBLE_FORECAST"


@pytest.mark.parametrize("fallback_pass", ["PASS_1_MORNING", "PASS_2_EVENING"])
def test_evaluate_grades_fallback_only_pass_as_faulted(trial_csv, monkeypatch, fallback_pass):
    day = datetime.date(2026, 11, 21)
    if fallback_pass == "PASS_1_MORNING":
        _seed_history_row(
            day,
            2,
            0,
            "PASS_1_MORNING",
            "API_TIMEOUT_FALLBACK",
            physical_soc=None,
            expected_soc_1530=None,
            solar_forecast=None,
            savings=None,
            exportable=None,
        )
        _seed_history_row(day, 15, 30, "PASS_2_EVENING", "DRY_RUN_SUCCESS", exportable=3.0, savings=0.6)
    else:
        _seed_history_row(day, 2, 0, "PASS_1_MORNING", "DRY_RUN_SUCCESS", expected_soc_1530=58.0, savings=0.5)
        _seed_history_row(
            day,
            15,
            30,
            "PASS_2_EVENING",
            "API_TIMEOUT_FALLBACK",
            physical_soc=None,
            expected_soc_1530=None,
            solar_forecast=None,
            savings=None,
            exportable=None,
        )

    monkeypatch.setattr(
        t,
        "fetch_history",
        _mock_ha_series(day, [(2, 0, 41.0), (15, 30, 58.0), (18, 0, 35.0)]),
    )
    row = t.evaluate({}, day, events=[])
    stored = t.read_logged_row(day)

    for rec in (row, stored):
        assert rec["data_quality"] == "FAULTED"
        assert "API_TIMEOUT_FALLBACK" in rec["notes"]
        assert rec["soc_err_pts"] is None
        assert rec["forecast_ok"] is None

    ok, considered, _ = t.stage1_gate()
    assert (ok, considered) == (0, 0)


def test_evaluate_keeps_infeasible_forecast_day_measured(trial_csv, monkeypatch):
    day = datetime.date(2026, 11, 22)
    _seed_history_row(day, 2, 0, "PASS_1_MORNING", "INFEASIBLE_FORECAST_DRY_RUN", expected_soc_1530=56.0)
    _seed_history_row(day, 15, 30, "PASS_2_EVENING", "DRY_RUN_SUCCESS", exportable=2.0)

    monkeypatch.setattr(
        t,
        "fetch_history",
        _mock_ha_series(day, [(2, 0, 41.0), (15, 30, 57.0), (18, 0, 35.0)]),
    )
    row = t.evaluate({}, day, events=[])
    assert row["data_quality"] == "MEASURED"
    assert "API_TIMEOUT_FALLBACK" not in row["notes"]
    assert row["soc_err_pts"] == 1.0
    assert row["forecast_ok"] is True


# --- #58: empty required energy series and held home_consumption fault grading --


def _dense_consumption_series(day, watts=500.0):
    """Dense 10-minute home_consumption samples across the full London day (0s held)."""
    start, end = t.lpc.window_bounds(day, 0, 24, tz=t.lpc.LONDON_TZ)
    cur = start.astimezone(UTC)
    stop = end.astimezone(UTC)
    out = []
    while cur < stop:
        out.append((cur, watts))
        cur += datetime.timedelta(minutes=10)
    return out


def _healthy_ha_series(day, soc_hm_vals=None, *, overrides=None):
    """Healthy non-empty HA history for all entities (dense home_consumption)."""
    local = t.lpc.LONDON_TZ
    if soc_hm_vals is None:
        soc_hm_vals = [(2, 0, 41.0), (15, 30, 46.0), (18, 0, 35.0)]

    def at(hh, mm):
        return datetime.datetime.combine(day, datetime.time(hh, mm), tzinfo=local)

    data = {
        t.ENTITY_SOC: [(at(hh, mm), val) for hh, mm, val in soc_hm_vals],
        t.ENTITY_SOLAR: [(at(0, 0), 0.0), (at(10, 0), 2000.0), (at(12, 0), 0.0)],
        t.ENTITY_CONSUMPTION: _dense_consumption_series(day, watts=400.0),
        t.ENTITY_EXPORT: [(at(0, 0), 0.0), (at(16, 0), 1000.0), (at(18, 0), 0.0)],
        t.ENTITY_IMPORT: [(at(2, 0), 500.0), (at(4, 0), 0.0)],
    }
    if overrides:
        data.update(overrides)

    def fetch(env, entity, start, end):
        val = data.get(entity, [])
        return val(start, end) if callable(val) else val

    return fetch


@pytest.mark.parametrize(
    "empty_entity",
    [
        t.ENTITY_SOLAR,
        t.ENTITY_CONSUMPTION,
        t.ENTITY_EXPORT,
        t.ENTITY_IMPORT,
    ],
)
def test_evaluate_empty_required_energy_series_grades_faulted(trial_csv, monkeypatch, empty_entity):
    day = datetime.date(2026, 11, 23)
    _seed_day_expectations(day)
    monkeypatch.setattr(t, "fetch_history", _healthy_ha_series(day, overrides={empty_entity: []}))

    row = t.evaluate({}, day, events=[])
    assert row["data_quality"] == "FAULTED"
    assert "EMPTY_" in row["notes"]
    assert row["soc_err_pts"] is None
    assert row["forecast_ok"] is None
    # #123 Option A: bill_delta requires all 4 energy series (solar, consumption, export, import).
    assert row["actual_cash_gbp"] is None
    assert row["cash_err_gbp"] is None
    ok, considered, _ = t.stage1_gate()
    assert (ok, considered) == (0, 0)


def test_evaluate_held_home_consumption_grades_faulted(trial_csv, monkeypatch):
    day = datetime.date(2026, 11, 24)
    _seed_day_expectations(day)
    local = t.lpc.LONDON_TZ
    # Single stuck 0 W sample for the entire 24h day -> 100% held >= threshold -> FAULTED.
    stuck_cons = [(datetime.datetime.combine(day, datetime.time(0, 0), tzinfo=local), 0.0)]
    monkeypatch.setattr(
        t,
        "fetch_history",
        _healthy_ha_series(day, overrides={t.ENTITY_CONSUMPTION: stuck_cons}),
    )

    row = t.evaluate({}, day, events=[])
    assert row["data_quality"] == "FAULTED"
    assert "CONSUMPTION_HELD" in row["notes"]
    assert row["soc_err_pts"] is None
    assert row["forecast_ok"] is None


def test_evaluate_healthy_long_held_solar_export_import_stay_measured(trial_csv, monkeypatch):
    """Overnight 0 W solar (~68% held) and 100% 0 W non-export/peak-import must stay MEASURED."""
    day = datetime.date(2026, 11, 25)
    _seed_day_expectations(day)
    local = t.lpc.LONDON_TZ

    def at(hh, mm):
        return datetime.datetime.combine(day, datetime.time(hh, mm), tzinfo=local)

    monkeypatch.setattr(
        t,
        "fetch_history",
        _healthy_ha_series(
            day,
            overrides={
                t.ENTITY_SOLAR: [(at(0, 0), 0.0), (at(9, 0), 1000.0), (at(15, 0), 0.0)],
                t.ENTITY_EXPORT: [(at(0, 0), 0.0)],  # 100% held 0 W on a non-export day
                t.ENTITY_IMPORT: [(at(0, 0), 0.0)],  # 100% held 0 W when battery covers all load
            },
        ),
    )

    row = t.evaluate({}, day, events=[])
    assert row["data_quality"] == "MEASURED"
    # #123 Option A: zero grid import/export -> £0 actual bill vs positive no-battery baseline bill.
    assert row["actual_bill_gbp"] == 0.0
    assert row["baseline_bill_gbp"] > 0.0
    assert row["actual_cash_gbp"] == row["baseline_bill_gbp"]
    assert row["soc_err_pts"] == 1.6
    assert row["forecast_ok"] is True


# --- #85: 15:30 SoC checkpoint freshness via SQLite soc_history & value_at max_age -


def test_value_at_optional_max_age_and_dst_safety():
    when = utc(2026, 10, 15, 15, 30)
    samples = [(utc(2026, 10, 15, 14, 0), 40.0), (utc(2026, 10, 15, 15, 0), 55.0)]
    # Default max_age=None preserves existing unbounded behavior.
    assert t.value_at(samples, when) == 55.0
    # Exact 30-min boundary passes; 29-min cap rejects 30-min-old sample.
    assert t.value_at(samples, when, max_age=datetime.timedelta(minutes=30)) == 55.0
    assert t.value_at(samples, when, max_age=datetime.timedelta(minutes=29)) is None

    # Spring-forward DST safety (2026-03-29): 00:45 GMT -> 02:10 BST is 25 true minutes (not 85!).
    london = t.lpc.LONDON_TZ
    dst_samples = [(datetime.datetime(2026, 3, 29, 0, 45, tzinfo=london), 62.0)]
    dst_when = datetime.datetime(2026, 3, 29, 2, 10, tzinfo=london)
    assert t.value_at(dst_samples, dst_when, max_age=datetime.timedelta(minutes=30)) == 62.0


def _seed_soc_history_polls(day, polls, db_path=None):
    """Seed SQLite soc_history rows: polls = [(hh, mm, soc, data_quality, is_held), ...]."""
    from luxpower import db as ldb

    local = t.lpc.LONDON_TZ
    rows = []
    for hh, mm, soc, quality, is_held in polls:
        ts = datetime.datetime.combine(day, datetime.time(hh, mm), tzinfo=local).astimezone(UTC)
        rows.append(
            {
                "timestamp": ts.isoformat(timespec="seconds"),
                "sample_source": "ha_sync",
                "operating_day": day.isoformat(),
                "inverter_sn": "2232005016",
                "physical_soc": soc,
                "is_held": is_held,
                "data_quality": quality,
            }
        )
    ldb.write("soc_history", rows, path=db_path)


def test_evaluate_1530_checkpoint_healthy_100pct_plateau_stays_measured(trial_csv, monkeypatch):
    """Sunny day holding 100% SoC from 13:00-16:00 (last HA change at 13:00) stays MEASURED with fresh soc_history."""
    day = datetime.date(2026, 11, 26)
    _seed_day_expectations(day)
    # Seed 2-min OK polls around 15:30 confirming BMS is live on the 100% plateau.
    _seed_soc_history_polls(
        day,
        [
            (13, 0, 100.0, "OK", 0),
            (15, 26, 100.0, "OK", 0),
            (15, 28, 100.0, "OK", 0),
            (15, 30, 100.0, "OK", 0),
        ],
    )
    # HA change-only recorder has last change at 13:00 (150 min before 15:30).
    monkeypatch.setattr(
        t,
        "fetch_history",
        _healthy_ha_series(day, [(2, 0, 41.0), (13, 0, 100.0), (17, 0, 60.0)]),
    )
    row = t.evaluate({}, day, events=[])
    assert row["data_quality"] == "MEASURED"
    assert row["actual_soc_1530"] == 100.0
    assert "SOC_1530" not in row["notes"]


def test_evaluate_1530_checkpoint_stale_or_bms_down_in_soc_history_grades_faulted(trial_csv, monkeypatch):
    # Case 1: telemetry dies at 14:00 (90 min before 15:30) after normal morning.
    day1 = datetime.date(2026, 11, 27)
    _seed_day_expectations(day1)
    _seed_soc_history_polls(
        day1,
        [
            (2, 0, 41.0, "OK", 0),
            (13, 0, 80.0, "OK", 0),
            (14, 0, 88.0, "OK", 0),
        ],
    )
    monkeypatch.setattr(
        t,
        "fetch_history",
        _healthy_ha_series(day1, [(2, 0, 41.0), (13, 0, 80.0), (14, 0, 88.0)]),
    )
    row1 = t.evaluate({}, day1, events=[])
    assert row1["data_quality"] == "FAULTED"
    assert "SOC_1530_" in row1["notes"]
    assert row1["soc_err_pts"] is None
    assert row1["forecast_ok"] is None

    # Case 2: soc_history polls at 15:28 are BMS_DOWN / is_held=1.
    day2 = datetime.date(2026, 11, 28)
    _seed_day_expectations(day2)
    _seed_soc_history_polls(
        day2,
        [
            (2, 0, 41.0, "OK", 0),
            (14, 0, 88.0, "OK", 0),
            (15, 28, 88.0, "BMS_DOWN", 1),
        ],
    )
    monkeypatch.setattr(
        t,
        "fetch_history",
        _healthy_ha_series(day2, [(2, 0, 41.0), (14, 0, 88.0), (18, 0, 40.0)]),
    )
    row2 = t.evaluate({}, day2, events=[])
    assert row2["data_quality"] == "FAULTED"
    assert "SOC_1530_" in row2["notes"]
    assert row2["soc_err_pts"] is None
    assert row2["forecast_ok"] is None

    ok, considered, _ = t.stage1_gate()
    assert (ok, considered) == (0, 0)


def test_evaluate_stamps_grading_version_and_expected_solar_raw_kwh(trial_csv, monkeypatch):
    from luxpower import db as ldb

    day = datetime.date(2026, 11, 29)
    local = t.lpc.LONDON_TZ
    ldb.write(
        "history",
        {
            "timestamp": datetime.datetime.combine(day, datetime.time(2, 0), tzinfo=local).isoformat(),
            "execution_pass": "PASS_1_MORNING",
            "physical_soc": 40.0,
            "virtual_soc": 40.0,
            "expected_soc_1530": 55.0,
            "solar_forecast_today_kwh": 12.0,  # raw=10.0 * factor=1.2
            "solar_calibration_factor": 1.2,
            "target_cutoff_soc": 40.0,
            "ac_charge_action": "DISABLED",
            "exportable_surplus_kwh": 0.0,
            "export_target_watts": 0,
            "arbitrage_viable": True,
            "estimated_savings_gbp": 0.5,
            "status": "DRY_RUN_SUCCESS",
            "forecast_parser_version": str(t.lpc.FORECAST_PARSER_VERSION),
        },
    )
    monkeypatch.setattr(
        t,
        "fetch_history",
        _healthy_ha_series(day, [(2, 0, 40.0), (15, 30, 56.0), (18, 0, 35.0)]),
    )
    row = t.evaluate({}, day, events=[])
    stored = t.read_logged_row(day)
    grading = ldb.trial_grading_rows()

    assert row["grading_version"] == t.lpc.GRADING_VERSION == 3
    assert row["expected_solar_kwh"] == 12.0
    assert row["expected_solar_raw_kwh"] == pytest.approx(10.0, abs=0.001)
    assert stored is not None
    assert stored["grading_version"] == 3
    assert stored["expected_solar_raw_kwh"] == pytest.approx(10.0, abs=0.001)
    assert grading and grading[-1]["grading_version"] == 3
    assert grading[-1]["expected_solar_raw_kwh"] == pytest.approx(10.0, abs=0.001)


def test_evaluate_surfaces_non_measured_load_profile_source_in_notes(trial_csv, monkeypatch):
    """#75: non-ha_history load_profile_source on optimizer_history surfaces in trial_log notes."""
    from luxpower import db as ldb

    day = datetime.date(2026, 11, 30)
    local = t.lpc.LONDON_TZ
    ldb.write(
        "history",
        {
            "timestamp": datetime.datetime.combine(day, datetime.time(2, 0), tzinfo=local).isoformat(),
            "execution_pass": "PASS_1_MORNING",
            "physical_soc": 40.0,
            "virtual_soc": 40.0,
            "expected_soc_1530": 55.0,
            "solar_forecast_today_kwh": 10.0,
            "solar_calibration_factor": 1.0,
            "target_cutoff_soc": 40.0,
            "ac_charge_action": "DISABLED",
            "exportable_surplus_kwh": 0.0,
            "export_target_watts": 0,
            "arbitrage_viable": True,
            "estimated_savings_gbp": 0.5,
            "status": "DRY_RUN_SUCCESS",
            "forecast_parser_version": str(t.lpc.FORECAST_PARSER_VERSION),
            "load_profile_source": "static_default",
        },
    )
    monkeypatch.setattr(
        t,
        "fetch_history",
        _healthy_ha_series(day, [(2, 0, 40.0), (15, 30, 56.0), (18, 0, 35.0)]),
    )
    row = t.evaluate({}, day, events=[])
    assert "LOAD_PROFILE_STATIC_DEFAULT" in row["notes"]

    # Measured ha_history must not clutter notes with a fallback marker.
    day_ok = datetime.date(2026, 12, 1)
    ldb.write(
        "history",
        {
            "timestamp": datetime.datetime.combine(day_ok, datetime.time(2, 0), tzinfo=local).isoformat(),
            "execution_pass": "PASS_1_MORNING",
            "physical_soc": 40.0,
            "virtual_soc": 40.0,
            "expected_soc_1530": 55.0,
            "solar_forecast_today_kwh": 10.0,
            "solar_calibration_factor": 1.0,
            "target_cutoff_soc": 40.0,
            "ac_charge_action": "DISABLED",
            "exportable_surplus_kwh": 0.0,
            "export_target_watts": 0,
            "arbitrage_viable": True,
            "estimated_savings_gbp": 0.5,
            "status": "DRY_RUN_SUCCESS",
            "forecast_parser_version": str(t.lpc.FORECAST_PARSER_VERSION),
            "load_profile_source": "ha_history",
        },
    )
    monkeypatch.setattr(
        t,
        "fetch_history",
        _healthy_ha_series(day_ok, [(2, 0, 40.0), (15, 30, 56.0), (18, 0, 35.0)]),
    )
    row_ok = t.evaluate({}, day_ok, events=[])
    assert "LOAD_PROFILE_" not in row_ok["notes"]

    # PASS_1 measured + PASS_2 partial fallback -> surfaces PASS_2 fallback tag in notes.
    day_p2 = datetime.date(2026, 12, 2)
    ldb.write(
        "history",
        {
            "timestamp": datetime.datetime.combine(day_p2, datetime.time(2, 0), tzinfo=local).isoformat(),
            "execution_pass": "PASS_1_MORNING",
            "physical_soc": 40.0,
            "virtual_soc": 40.0,
            "expected_soc_1530": 55.0,
            "solar_forecast_today_kwh": 10.0,
            "solar_calibration_factor": 1.0,
            "target_cutoff_soc": 40.0,
            "ac_charge_action": "DISABLED",
            "exportable_surplus_kwh": 0.0,
            "export_target_watts": 0,
            "arbitrage_viable": True,
            "estimated_savings_gbp": 0.5,
            "status": "DRY_RUN_SUCCESS",
            "forecast_parser_version": str(t.lpc.FORECAST_PARSER_VERSION),
            "load_profile_source": "ha_history",
        },
    )
    ldb.write(
        "history",
        {
            "timestamp": datetime.datetime.combine(day_p2, datetime.time(15, 30), tzinfo=local).isoformat(),
            "execution_pass": "PASS_2_EVENING",
            "physical_soc": 56.0,
            "virtual_soc": 55.0,
            "solar_forecast_today_kwh": 10.0,
            "target_cutoff_soc": None,
            "ac_charge_action": "DISABLED",
            "exportable_surplus_kwh": 1.0,
            "export_target_watts": 333,
            "arbitrage_viable": True,
            "estimated_savings_gbp": 0.1,
            "status": "DRY_RUN_SUCCESS",
            "forecast_parser_version": str(t.lpc.FORECAST_PARSER_VERSION),
            "load_profile_source": "ha_partial_default",
        },
    )
    monkeypatch.setattr(
        t,
        "fetch_history",
        _healthy_ha_series(day_p2, [(2, 0, 40.0), (15, 30, 56.0), (18, 0, 35.0)]),
    )
    row_p2 = t.evaluate({}, day_p2, events=[])
    assert "LOAD_PROFILE_HA_PARTIAL_DEFAULT" in row_p2["notes"]


# --- Wave 2C: #67 (cash metric alignment), #82 (ok/considered), #83 (log keys) ---


def test_expected_arbitrage_cash_eliminates_p1_p2_double_count_and_double_eta(trial_csv, monkeypatch):
    """#67: trial_log and post_analysis agree on raw & effective cash without P1+P2 double-count or double ETA_DISCHARGE."""
    from luxpower import db as ldb
    from luxpower import post_analysis as pa

    day = datetime.date(2026, 10, 15)  # pre-Oct 19 tariff: export=29.005p, import_offpeak=14.608p
    local = t.lpc.LONDON_TZ
    # Seed P1=0.50, P2=0.70 with exportable_surplus_kwh=5.63, eval_soc=99.0 -> floor=70% -> eff_export=2.668 kWh AC.
    ldb.write(
        "history",
        {
            "timestamp": datetime.datetime.combine(day, datetime.time(2, 0), tzinfo=local).isoformat(),
            "execution_pass": "PASS_1_MORNING",
            "physical_soc": 40.0,
            "virtual_soc": 40.0,
            "expected_soc_1530": 99.0,
            "solar_forecast_today_kwh": 12.0,
            "solar_calibration_factor": 1.0,
            "target_cutoff_soc": 40.0,
            "ac_charge_action": "ENABLED",
            "exportable_surplus_kwh": 0.0,
            "export_target_watts": 0,
            "arbitrage_viable": True,
            "estimated_savings_gbp": 0.50,
            "expected_bill_delta_gbp": 1.50,
            "status": "DRY_RUN_SUCCESS",
            "forecast_parser_version": str(t.lpc.FORECAST_PARSER_VERSION),
        },
    )
    ldb.write(
        "history",
        {
            "timestamp": datetime.datetime.combine(day, datetime.time(15, 30), tzinfo=local).isoformat(),
            "execution_pass": "PASS_2_EVENING",
            "physical_soc": 99.0,
            "virtual_soc": 99.0,
            "solar_forecast_today_kwh": 12.0,
            "target_cutoff_soc": None,
            "ac_charge_action": "DISABLED",
            "exportable_surplus_kwh": 5.63,
            "export_target_watts": 1876,
            "arbitrage_viable": True,
            "estimated_savings_gbp": 0.70,
            "status": "DRY_RUN_SUCCESS",
            "forecast_parser_version": str(t.lpc.FORECAST_PARSER_VERSION),
        },
    )

    fetch = _healthy_ha_series(day, [(2, 0, 40.0), (15, 30, 99.0), (18, 0, 70.0)])
    monkeypatch.setattr(t, "fetch_history", fetch)
    monkeypatch.setattr(pa.lpc, "fetch_history", fetch)
    monkeypatch.setattr(pa.opt, "get_historical_load_profile", lambda env, now=None: {h: 0.4 for h in range(24)})

    tl_row = t.evaluate({}, day, events=[])
    pa_row = pa.evaluate_day({}, day, events=[])

    # Raw expectation must be PASS_2 (0.70), NOT P1+P2 (1.20)
    assert tl_row["expected_savings_gbp"] == 0.70
    assert pa_row["expected_gbp"] == 0.70

    # Effective expectation for eff_export=2.668 kWh AC:
    # (2.668 * 29.005 - (2.668 / 0.8648) * 14.608) / 100 = 0.32 (NOT 0.28 from double ETA_DISCHARGE, NOT 0.50+0.28=0.78!)
    assert tl_row["expected_export_effective_kwh"] == pytest.approx(2.668, abs=0.001)
    assert pa_row["expected_gbp_effective"] == 0.32

    # #123 Option A: trial_log and post_analysis agree on full operating-day bill_delta and apples-to-apples variance!
    assert tl_row["actual_cash_gbp"] == pa_row["realized_gbp"] == tl_row["bill_delta_gbp"]
    assert tl_row["cash_err_gbp"] == round(tl_row["actual_cash_gbp"] - 1.50, 2)
    assert pa_row["realization_ratio"] == round(pa_row["realized_gbp"] / 1.50, 4)


def test_report_stage1_gate_prints_ok_over_considered_and_main_logs_real_keys(trial_csv, monkeypatch, capsys):
    """#82 + #83: report prints ok/considered (e.g. 2/2) with gate needs suffix; main logs non-null quality & stage1_gate once."""
    from luxpower import db as ldb

    local = t.lpc.LONDON_TZ
    days = [datetime.date(2026, 12, 5), datetime.date(2026, 12, 6)]
    for d in days:
        ldb.write(
            "history",
            {
                "timestamp": datetime.datetime.combine(d, datetime.time(2, 0), tzinfo=local).isoformat(),
                "execution_pass": "PASS_1_MORNING",
                "physical_soc": 40.0,
                "virtual_soc": 40.0,
                "expected_soc_1530": 55.0,
                "solar_forecast_today_kwh": 10.0,
                "solar_calibration_factor": 1.0,
                "target_cutoff_soc": 40.0,
                "ac_charge_action": "DISABLED",
                "exportable_surplus_kwh": 0.0,
                "export_target_watts": 0,
                "arbitrage_viable": True,
                "estimated_savings_gbp": 0.50,
                "status": "DRY_RUN_SUCCESS",
                "forecast_parser_version": str(t.lpc.FORECAST_PARSER_VERSION),
            },
        )

    # Seed Day 1 via evaluate()
    monkeypatch.setattr(t, "fetch_history", _healthy_ha_series(days[0], [(2, 0, 40.0), (15, 30, 56.0), (18, 0, 35.0)]))
    t.evaluate({}, days[0], events=[])
    capsys.readouterr()

    # Run Day 2 via main(): count stage1_gate() calls and capture trial_log_run event!
    gate_calls = []
    orig_gate = t.stage1_gate

    def spy_gate(*a, **k):
        gate_calls.append(True)
        return orig_gate(*a, **k)

    events: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(t, "stage1_gate", spy_gate)
    monkeypatch.setattr(t, "load_ha_env", lambda *a, **k: {"HA_URL": "http://ha.invalid", "HA_TOKEN": "tok"})
    monkeypatch.setattr(t, "fetch_history", _healthy_ha_series(days[1], [(2, 0, 40.0), (15, 30, 54.0), (18, 0, 35.0)]))
    monkeypatch.setattr(t, "_fetch_portal_events", lambda: [])
    monkeypatch.setattr(t.lpc, "log_event", lambda lvl, ev, **f: events.append((lvl, ev, f)))

    rc = t.main(day=days[1])
    out = capsys.readouterr().out
    assert rc == 0

    # #82: 2/2 days within 5 pts (gate needs 4), NOT 2/4!
    assert "stage1_gate: 2/2 days within 5 pts (gate needs 4)" in out, out
    assert "2/4 days within" not in out

    # #83: stage1_gate() computed ONCE and reused; trial_log_run carries non-null quality & stage1_gate
    assert len(gate_calls) == 1, f"expected stage1_gate() called once, got {len(gate_calls)}"
    run_events = [f for _, ev, f in events if ev == "trial_log_run"]
    assert len(run_events) == 1
    assert run_events[0]["quality"] == "MEASURED"
    assert run_events[0]["stage1_gate"] == {"ok": 2, "considered": 2, "required": 4, "passed": False}


def test_report_preserves_zero_export_and_zero_min_soc(capsys):
    """#176: 0.0 kWh planned export and 0.0% min_soc_evening must not be treated as blank/missing."""
    from luxpower import trial_log as tl

    row = {
        "expected_solar_kwh": 1.0,
        "actual_solar_kwh": 1.0,
        "solar_err_pct": 0.0,
        "expected_soc_1530": 50.0,
        "actual_soc_1530": 50.0,
        "soc_err_pts": 0.0,
        "forecast_ok": True,
        "expected_export_kwh": 0.0,
        "actual_export_kwh_peak": 0.0,
        "export_err_pct": 0.0,
        "actual_export_total_kwh": 0.0,
        "export_outside_peak_kwh": 0.0,
        "expected_savings_gbp": 0.0,
        "actual_cash_gbp": 0.0,
        "cash_err_gbp": 0.0,
        "peak_import_kwh": 0.0,
        "min_soc_evening": 0.0,
        "floor_breach": True,
        "data_quality": "MEASURED",
        "forecast_parser_version": 3,
        "notes": "",
    }
    tl.report(row, datetime.date(2026, 11, 20), actual_cons=5.0, gate=(1, 1, ["ok"]))
    out = capsys.readouterr().out
    assert "NO PLANNED TARGET" not in out
    assert "Peak-window export predicted 0.0 kWh" in out
    assert "Evening SoC floor: UNKNOWN" not in out
    assert "min 0.0%" in out


def _seed_soc_history(day, points, *, data_quality="OK", is_held=0):
    local = t.lpc.LONDON_TZ
    rows = []
    for hh, mm, soc in points:
        ts_utc = datetime.datetime.combine(day, datetime.time(hh, mm), tzinfo=local).astimezone(datetime.UTC)
        rows.append(
            {
                "timestamp": ts_utc.isoformat(timespec="seconds"),
                "sample_source": "ha_sync",
                "operating_day": t.lpc.operating_day_for(ts_utc).isoformat(),
                "inverter_sn": "2232005016",
                "physical_soc": float(soc),
                "is_held": is_held,
                "fresh_seconds": 120,
                "data_quality": data_quality,
            }
        )
    t.ldb.write("soc_history", rows)


def test_evaluate_falls_back_to_healthy_soc_history_when_ha_empty(trial_csv, monkeypatch):
    """#196: empty HA SoC history falls back to healthy SQLite soc_history and grades MEASURED."""
    day = datetime.date(2026, 11, 26)
    _seed_day_expectations(day)
    _seed_soc_history(day, [(1, 0, 42.0), (2, 0, 40.0), (15, 30, 56.0), (18, 0, 35.0)], data_quality="OK", is_held=0)
    monkeypatch.setattr(t, "fetch_history", _healthy_ha_series(day, overrides={t.ENTITY_SOC: []}))

    row = t.evaluate({}, day, events=[])
    assert row["data_quality"] == "MEASURED"
    assert row["actual_soc_1530"] == 56.0
    assert row["min_soc_evening"] == 35.0
    assert row["floor_breach"] is False
    assert row["soc_err_pts"] is not None
    assert row["forecast_ok"] is not None
    assert "SOC_FROM_STORE_FALLBACK" in row["notes"]
    assert row["soc_liveness"].startswith("MEASURED:")


def test_evaluate_both_ha_and_soc_history_empty_stays_missing_faulted(trial_csv, monkeypatch):
    """#196: when both HA and soc_history are empty, day remains MISSING/FAULTED."""
    day = datetime.date(2026, 11, 27)
    _seed_day_expectations(day)
    monkeypatch.setattr(t, "fetch_history", _healthy_ha_series(day, overrides={t.ENTITY_SOC: []}))

    row = t.evaluate({}, day, events=[])
    assert row["data_quality"] == "FAULTED"
    assert row["soc_liveness"].startswith("MISSING:")
    assert "SOC_MISSING" in row["notes"]
    assert row["soc_err_pts"] is None
    assert row["forecast_ok"] is None


def test_evaluate_store_only_bms_down_rows_stay_faulted(trial_csv, monkeypatch):
    """#196: fallback soc_history rows marked BMS_DOWN/is_held=1 must never grade MEASURED."""
    day = datetime.date(2026, 11, 28)
    _seed_day_expectations(day)
    _seed_soc_history(day, [(2, 0, 40.0), (15, 30, 56.0), (18, 0, 35.0)], data_quality="BMS_DOWN", is_held=1)
    monkeypatch.setattr(t, "fetch_history", _healthy_ha_series(day, overrides={t.ENTITY_SOC: []}))

    row = t.evaluate({}, day, events=[])
    assert row["data_quality"] == "FAULTED"
    assert row["soc_err_pts"] is None
    assert row["forecast_ok"] is None
    assert "SOC_FROM_STORE_FALLBACK" in row["notes"]
    assert not row["soc_liveness"].startswith("MEASURED:")
