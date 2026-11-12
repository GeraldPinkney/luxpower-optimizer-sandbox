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
import csv
import datetime

import pytest

import luxpower_optimizer_trial_log as t

pytestmark = pytest.mark.usefixtures("isolated_state")

UTC = datetime.timezone.utc

STORED_ROW = {
    "operating_day": "2026-10-16", "expected_solar_kwh": "8.66", "actual_solar_kwh": "12.92",
    "solar_err_pct": "49.2", "expected_soc_1530": "36.0", "actual_soc_1530": "100.0",
    "soc_err_pts": "64.0", "forecast_ok": "False", "expected_export_kwh": "5.53",
    "actual_export_kwh_peak": "3.247", "export_err_pct": "-41.3",
    "actual_export_total_kwh": "11.9", "export_outside_peak_kwh": "8.653",
    "expected_savings_gbp": "0.88", "actual_cash_gbp": "0.35", "cash_err_gbp": "-0.53",
    "peak_import_kwh": "0.149", "min_soc_evening": "32.0", "floor_breach": "False",
    "notes": "held", "forecast_parser_version": "1",
}


def utc(y, m, d, hh=0, mm=0):
    return datetime.datetime(y, m, d, hh, mm, tzinfo=UTC)


@pytest.fixture
def trial_csv(tmp_path, monkeypatch):
    """A trial CSV under tmp_path; append_row/read_logged_row resolve it per call."""
    path = tmp_path / "trial.csv"
    monkeypatch.setattr(t, "TRIAL_CSV", str(path))
    return path


@pytest.fixture
def history_csv(tmp_path, monkeypatch):
    """The optimizer history the expectation parser reads, with three real rows."""
    path = tmp_path / "hist.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["timestamp", "execution_pass", "physical_soc", "virtual_soc",
                         "solar_forecast_today_kwh", "target_cutoff_soc", "ac_charge_action",
                         "exportable_surplus_kwh", "export_target_watts", "arbitrage_viable",
                         "estimated_savings_gbp", "status"])
        writer.writerow(["2026-10-15T01:00:46+00:00", "PASS_1_MORNING", 41, 36.0, 8.66, 36.0,
                         "ENABLED", 0, 0, True, 0.3, "DRY_RUN_SUCCESS"])
        writer.writerow(["2026-10-15T14:30:46+00:00", "PASS_2_EVENING", 99, 99.0, 8.66, 99.0,
                         "DISABLED", 6.22, 2072, True, 0.65, "CALIBRATED_DRY_RUN_SUCCESS"])
        writer.writerow(["2026-10-14T14:30:46+00:00", "PASS_2_EVENING", 98, 98.0, 8.66, 98.0,
                         "DISABLED", 9.9, 3000, True, 9.9, "DRY_RUN_SUCCESS"])
    monkeypatch.setattr(t, "OPT_HISTORY_CSV", str(path))
    return path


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


# --- 2. SoC history lookups ------------------------------------------------------

def test_soc_history_lookups():
    soc = [(utc(2026, 10, 15, 12, 0), 80.0), (utc(2026, 10, 15, 15, 0), 95.0),
           (utc(2026, 10, 15, 16, 30), 90.0), (utc(2026, 10, 15, 18, 0), 60.0)]
    at_1530 = t.value_at(soc, utc(2026, 10, 15, 15, 30))
    assert at_1530 == 95.0, "value at 15:30 = last sample at/before (95.0)"
    assert t.min_value_between(soc, utc(2026, 10, 15, 16, 0),
                               utc(2026, 10, 16, 2, 0)) == 60.0, \
        "min SoC 16:00-02:00 = 60.0"
    assert t.value_at(soc, utc(2026, 10, 15, 11, 0)) is None, \
        "nothing before first sample -> None"


# --- 3. tariff tier across the 19 Oct Flux change --------------------------------

def test_tariff_tier_across_the_flux_change():
    pre = t.tariff_for(datetime.date(2026, 10, 18))
    post = t.tariff_for(datetime.date(2026, 10, 19))
    assert pre["export_peak_p"] == 29.005, "18 Oct uses pre-change rates"
    assert post["export_peak_p"] == 30.164, "19 Oct uses post-change rates"


# --- 4. trial floor and breach detection -----------------------------------------

def test_trial_floor_and_breach_detection():
    assert t.TRIAL_FLOOR_PERCENT == 20.0, "trial floor constant is 20.0"
    assert 19.9 < t.TRIAL_FLOOR_PERCENT, "19.9% counts as a breach"
    assert not (20.1 < t.TRIAL_FLOOR_PERCENT), "20.1% does not breach"


# --- 5. expectation parsing from the optimizer history CSV -----------------------

def test_expectation_parsing_from_the_history_csv(history_csv):
    p1, p2 = t.read_expectations(datetime.date(2026, 10, 15))
    assert p1 is not None and p1["ac_charge_action"] == "ENABLED", \
        "Pass 1 row found for 15 Oct"
    assert p2 is not None and t.fnum(p2, "exportable_surplus_kwh") == 6.22, \
        "Pass 2 row is 15 Oct, not the newer 14 Oct row"
    assert t.fnum(p1, "does_not_exist") is None, "fnum returns None on missing key"
    p1_other, p2_other = t.read_expectations(datetime.date(2026, 10, 13))
    assert p1_other is None and p2_other is None, "day with no rows -> (None, None)"


# --- 6. default operating day window ---------------------------------------------

def test_the_operating_day_constants():
    assert t.DAY_START_HOUR == 2, "operating day starts at 02:00"
    assert t.PEAK_WINDOW == (16, 19), "peak window is 16:00-19:00"


@pytest.mark.parametrize("when, expected, label", [
    (datetime.datetime(2026, 10, 17, 8, 0, tzinfo=UTC), datetime.date(2026, 10, 16),
     "at 08:00 on 17 Oct the last completed day is 16 Oct"),
    (datetime.datetime(2026, 10, 16, 15, 0, tzinfo=UTC), datetime.date(2026, 10, 15),
     "at 15:00 on 16 Oct the last completed day is 15 Oct"),
    (datetime.datetime(2026, 10, 17, 1, 0, tzinfo=UTC), datetime.date(2026, 10, 15),
     "at 01:00 on 17 Oct (window still open) last completed day is 15 Oct"),
    (datetime.datetime(2026, 10, 17, 3, 0, tzinfo=UTC), datetime.date(2026, 10, 16),
     "at 03:00 on 17 Oct the day that just closed is 16 Oct"),
], ids=lambda v: v.isoformat() if isinstance(v, datetime.datetime) else "")
def test_default_operating_day_boundaries(when, expected, label):
    assert t.default_operating_day(when) == expected, label


# --- 12a. the trial CSV schema guard ---------------------------------------------

def test_append_under_a_drifted_header_is_refused(trial_csv):
    inserted = ("forecast_parser_version", "stage1_gate")
    legacy = [f for f in t.FIELDS if f not in inserted]
    with open(trial_csv, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(legacy)
        writer.writerow([("2026-10-13" if i == 0 else "x") for i in range(len(legacy))])
    before = trial_csv.read_bytes()
    raised = ""
    try:
        t.append_row({"operating_day": "2026-10-16"})
    except t.SchemaDriftError as exc:
        raised = str(exc)
    assert raised, "append under a drifted header raises SchemaDriftError"
    assert trial_csv.read_bytes() == before, \
        "the file is left byte-identical (nothing corrupted)"


def test_a_fresh_file_gets_the_canonical_header_once(trial_csv):
    t.append_row({"operating_day": "2026-10-16", "actual_solar_kwh": "12.92"})
    t.append_row({"operating_day": "2026-10-17", "actual_solar_kwh": "11.0"})
    lines = lines_of(trial_csv)
    assert len(lines) == 3, "fresh file: header + 2 rows, header written once"
    assert next(csv.reader([lines[0]])) == t.FIELDS, \
        "fresh file header is canonical (24 cols)"
    assert all(len(next(csv.reader([line]))) == len(t.FIELDS) for line in lines), \
        "fresh file rows are aligned (24 cols each)"


# --- 12c/12d. daily reporting from a stored row ----------------------------------

def test_report_logged_day_reports_the_stored_numbers(trial_csv, capsys):
    t.append_row(STORED_ROW)
    found = t.report_logged_day(datetime.date(2026, 10, 16))
    out = capsys.readouterr().out
    assert found is True, "report_logged_day finds a stored day"
    assert "operating day 2026-10-16" in out and "nothing to do" not in out, \
        "it prints the day's report, not 'nothing to do'"
    assert "8.66 kWh vs actual 12.92 kWh" in out and "min 32.0% vs floor 20.0%" in out, \
        "the stored numbers are what gets printed"
    # Regression: the stored row carries floor_breach as the string "False", which is
    # truthy - this once printed a false floor BREACH.
    assert "-> ok" in out and "BREACH" not in out, "stored 'False' renders as ok, not BREACH"
    assert "within 5pts: no" in out, "stored 'False' forecast_ok renders as no"


def test_re_reporting_says_the_consumption_is_not_stored(trial_csv, capsys):
    t.append_row(STORED_ROW)
    t.report_logged_day(datetime.date(2026, 10, 16))
    out = capsys.readouterr().out
    assert "consumption not stored in this row" in out, \
        "re-reporting says so rather than showing a blank consumption figure"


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
    assert "-> BREACH" in capsys.readouterr().out, \
        "a stored 'True' floor_breach still reports BREACH"


def test_as_bool_handles_bools_and_strings():
    assert (t.as_bool(True) is True and t.as_bool("True") is True
            and t.as_bool("False") is False and t.as_bool(False) is False
            and t.as_bool("") is False), "as_bool handles real bools and strings alike"


def test_a_duplicated_day_resolves_to_the_newest_measurement(trial_csv, capsys):
    t.append_row(STORED_ROW)
    newer = dict(STORED_ROW)
    newer["actual_solar_kwh"] = "9.99"
    newer["soc_err_pts"] = "3.0"
    t.append_row(newer)
    got = t.read_logged_row(datetime.date(2026, 10, 16))
    captured = capsys.readouterr()
    assert got is not None and got["actual_solar_kwh"] == "9.99", \
        "a duplicated day resolves to the newest measurement"
    assert "2 rows for operating day 2026-10-16" in captured.err, \
        "the duplicate is announced on stderr, not silent"
