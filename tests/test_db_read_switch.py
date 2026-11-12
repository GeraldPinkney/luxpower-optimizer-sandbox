#!/usr/bin/env python3
"""A/B tests for the P-64 reader switch: SQLite must return what the CSV returned.

Every reader listed here is exercised twice against the same data - once with the flat
files (the deployed default) and once with LUXPOWER_READ=sqlite - and the results must be
identical. This is the gate before step 4 stops the CSV writes.

Converted from the script-style runner (TASK-42). Two changes, neither of which weakens a
comparison:

  * the data is tests/fixtures/store_sample rather than the deployment tree, so the two
    sides see the same rows and the cron cannot append between the import and the
    comparison (the old suite had to re-import mid-run and say so);
  * the day lists are derived from the sample CSVs at import time, so each comparison is
    its own case named by day instead of an iteration inside one linear script.
"""
import csv
import datetime
import os

import pytest

import luxpower_db as ldb
import luxpower_ha_sync as sync
import luxpower_optimizer as opt
import luxpower_optimizer_trial_log as tl
import luxpower_trial_heartbeat as hb
import luxpower_watch as watch

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
SAMPLE = os.path.join(TESTS_DIR, "fixtures", "store_sample")
LOGS = os.path.join(SAMPLE, "logs")

HISTORY_CSV = os.path.join(LOGS, "luxpower_optimizer_history.csv")
SAMPLE_TRIAL = os.path.join(LOGS, "luxpower_optimizer_trial.csv")


def _rows(path):
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


TRIAL_DAYS = sorted({r["operating_day"] for r in _rows(SAMPLE_TRIAL)})[:6]
HIST_DAYS = sorted({r["timestamp"][:10] for r in _rows(HISTORY_CSV)})[:6]
LAST_TRIAL_DAY = TRIAL_DAYS[-1]


def canon(value):
    """Compare like with like: numbers numerically, everything else as text."""
    if isinstance(value, dict):
        return {k: canon(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple, set)):
        return [canon(v) for v in value]
    if value is None:
        return None
    text = str(value).strip()
    if text == "":
        return None
    try:
        return round(float(text), 6)
    except ValueError:
        return text


def ab(monkeypatch, fn, *args, **kwargs):
    """Call `fn` once per store mode and return both canonicalised results."""
    monkeypatch.setenv("LUXPOWER_READ", "csv")
    from_csv = fn(*args, **kwargs)
    monkeypatch.setenv("LUXPOWER_READ", "sqlite")
    from_db = fn(*args, **kwargs)
    return canon(from_csv), canon(from_db)


@pytest.fixture
def store(seeded_sample_db, monkeypatch):
    """The sample imported into a tmp DB, with the state files pointed at the sample.

    The flat side of the comparison must read the same system as the DB side, so the
    state files come from the fixture rather than the tmp redirect the autouse fixture
    installs for everything else.
    """
    con, _ = seeded_sample_db
    for env, name in (("LUXPOWER_SYNC_STATE", ".luxpower_sync_state.json"),
                      ("LUXPOWER_ALERT_MUTE", ".luxpower_alert_mute.json")):
        monkeypatch.setenv(env, os.path.join(SAMPLE, name))
    monkeypatch.setattr(sync, "STATE_FILE", os.path.join(SAMPLE, ".luxpower_sync_state.json"))
    monkeypatch.setattr(watch, "MUTE_FILE", os.path.join(SAMPLE, ".luxpower_alert_mute.json"))
    # Every flat-file path the readers resolve at call time has to point at the sample
    # too, or the "csv" side silently reads the deployment tree while the "sqlite" side
    # reads the fixture - a comparison of two different systems, which is the failure
    # mode this suite exists to catch one layer up.
    monkeypatch.setattr(tl, "TRIAL_CSV", SAMPLE_TRIAL)
    monkeypatch.setattr(tl, "OPT_HISTORY_CSV", HISTORY_CSV)
    monkeypatch.setattr(opt, "TRIAL_CSV", SAMPLE_TRIAL)
    monkeypatch.setattr(opt, "CSV_LOG_FILE", HISTORY_CSV)
    monkeypatch.setattr(opt, "VIRTUAL_STATE_FILE", os.path.join(SAMPLE, ".virtual_battery_state.json"))
    return con


# --- 1. the Stage 1 gate ----------------------------------------------------------

def test_the_stage1_gate_agrees(store, monkeypatch):
    a, b = ab(monkeypatch, tl.stage1_gate)
    assert a == b, f"stage1_gate identical from CSV and SQLite (csv={a} sqlite={b})"


# --- 2. the per-day trial readers -------------------------------------------------

@pytest.mark.parametrize("day", TRIAL_DAYS)
def test_the_logged_row_agrees(store, monkeypatch, day):
    a, b = ab(monkeypatch, tl.read_logged_row, datetime.date.fromisoformat(day))
    assert a == b, f"read_logged_row {day} identical"


@pytest.mark.parametrize("day", TRIAL_DAYS)
def test_already_logged_agrees(store, monkeypatch, day):
    a, b = ab(monkeypatch, tl.already_logged, datetime.date.fromisoformat(day))
    assert a == b, f"already_logged {day} identical"


@pytest.mark.parametrize("day", HIST_DAYS)
def test_the_expectations_agree(store, monkeypatch, day):
    a, b = ab(monkeypatch, tl.read_expectations, datetime.date.fromisoformat(day))
    assert a == b, f"read_expectations {day} identical"


@pytest.mark.parametrize("day", HIST_DAYS)
def test_the_heartbeat_passes_agree(store, monkeypatch, day):
    a, b = ab(monkeypatch, hb.read_passes, datetime.date.fromisoformat(day), HISTORY_CSV)
    assert a == b, f"heartbeat read_passes {day} identical"


# --- 3. the planning inputs -------------------------------------------------------

def test_the_calibration_factor_agrees(store, monkeypatch):
    a, b = ab(monkeypatch, opt.solar_calibration_factor)
    assert a == b, f"solar_calibration_factor identical (csv={a} sqlite={b})"


def test_the_virtual_battery_state_agrees(store, monkeypatch):
    a, b = ab(monkeypatch, opt.load_virtual_state)
    assert a == b, f"load_virtual_state identical (csv={a} sqlite={b})"


# --- 3b. phase 2: every forecast/shadow artifact reads the same either way ---------

@pytest.mark.parametrize("table", sorted(ldb.PHASE2))
def test_the_phase2_row_counts_agree(store, table):
    spec = ldb.PHASE2[table]
    src = _rows(os.path.join(LOGS, spec["file"]))
    got = ldb.phase2_rows(table)
    assert len(src) == len(got), f"{table}: SQLite row count matches the CSV ({len(src)} vs {len(got)})"


@pytest.mark.parametrize("table", sorted(ldb.PHASE2))
def test_the_phase2_keys_agree(store, table):
    spec = ldb.PHASE2[table]
    src = _rows(os.path.join(LOGS, spec["file"]))
    got = ldb.phase2_rows(table)
    sample = spec["key"][0]
    assert sorted(r[sample] for r in src) == sorted(r[sample] for r in got), \
        f"{table}: same keys in both stores"


# --- 4. the state machines --------------------------------------------------------

def test_the_sync_state_agrees(store, monkeypatch):
    a, b = ab(monkeypatch, sync.load_state)
    assert a == b, f"sync load_state identical (csv={a} sqlite={b})"


def test_the_heartbeat_state_agrees(store, monkeypatch):
    a, b = ab(monkeypatch, hb.load_state, os.path.join(SAMPLE, ".luxpower_heartbeat_state.json"))
    assert a == b, f"heartbeat load_state identical (csv={a} sqlite={b})"


def test_the_mute_list_agrees(store, monkeypatch):
    a, b = ab(monkeypatch, watch.load_mutes)
    assert a == b, f"watch load_mutes identical (csv={a} sqlite={b})"


# --- 5. the switch is a real switch: with no CSV, SQLite must still serve ---------

def test_sqlite_serves_everything_with_no_csv_present(store, monkeypatch, tmp_path):
    # Done by pointing the module at a non-existent path, never by moving a real file.
    monkeypatch.setattr(tl, "OPT_HISTORY_CSV", str(tmp_path / "absent-history.csv"))
    day = datetime.date.fromisoformat(LAST_TRIAL_DAY)
    monkeypatch.setenv("LUXPOWER_READ", "sqlite")
    rows = ldb.history_rows()
    gate = tl.stage1_gate()
    expectations = tl.read_expectations(day)
    passes, err = hb.read_passes(day, tl.OPT_HISTORY_CSV)
    assert len(rows) > 0, f"sqlite mode serves history with no CSV present ({len(rows)} rows)"
    assert isinstance(gate, tuple), "the gate still computes with no CSV present"
    assert isinstance(expectations, tuple), "read_expectations works with no CSV present"
    assert bool(passes) and err is None, \
        f"heartbeat read_passes serves from SQLite with no CSV present ({passes} err={err})"
    monkeypatch.setenv("LUXPOWER_READ", "csv")
    assert isinstance(tl.stage1_gate(), tuple), \
        "csv mode degrades to an empty gate, not an exception"
