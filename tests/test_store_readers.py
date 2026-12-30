#!/usr/bin/env python3
"""The store readers against the frozen archive (TASK-55).

`test_db_read_switch` used to exercise every reader twice - once over the flat files and
once over SQLite - and assert the two agreed. With the csv mode gone (TASK-54/55) there
is nothing to compare the store against *inside* production, so the comparison is now
made against the frozen sample: the readers must return what the archived CSV/JSON says.

That is a stronger check than "both modes agree", because it does not let a defect that
affects both modes hide. The readers whose own suites already cover them
(`stage1_gate`, `read_expectations`, `read_passes`, `solar_calibration_factor`) are not
repeated here; the four that had no coverage anywhere else - `already_logged`,
`load_virtual_state`, `sync.load_state`, `watch.load_mutes` - plus `read_logged_row` and
the phase-2 tables, are.
"""

import csv
import datetime
import json
import os

import pytest

from luxpower import db as ldb
from luxpower import ha_sync as sync
from luxpower import optimizer as opt
from luxpower import trial_log as tl
from luxpower import watch as watch

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
SAMPLE = os.path.join(TESTS_DIR, "fixtures", "store_sample")
LOGS = os.path.join(SAMPLE, "logs")

TRIAL_CSV = os.path.join(LOGS, "luxpower_optimizer_trial.csv")


def _rows(path):
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


def _json(name):
    with open(os.path.join(SAMPLE, name), encoding="utf-8") as fh:
        return json.load(fh)


TRIAL_ROWS = _rows(TRIAL_CSV)
TRIAL_DAYS = sorted({r["operating_day"] for r in TRIAL_ROWS})
LAST_TRIAL_DAY = TRIAL_DAYS[-1]


def canon(value):
    """Compare like with like: numbers numerically, everything else as text."""
    if isinstance(value, dict):
        return {k: canon(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple, set)):
        return [canon(v) for v in value]
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip()
    if text == "":
        return None
    try:
        return round(float(text), 6)
    except ValueError:
        return text


@pytest.fixture
def store(seeded_sample_db):
    """The sample imported into a tmp store. The readers resolve only $LUXPOWER_DB."""
    con, _ = seeded_sample_db
    return con


# --- 1. a stored trial day --------------------------------------------------------


@pytest.mark.parametrize("day", TRIAL_DAYS)
def test_a_stored_day_is_already_logged(store, day):
    assert tl.already_logged(datetime.date.fromisoformat(day)), (
        f"already_logged {day}: the sample has a row for that day"
    )


def test_a_day_absent_from_the_sample_is_not_logged(store):
    absent = (datetime.date.fromisoformat(LAST_TRIAL_DAY) + datetime.timedelta(days=1)).isoformat()
    assert not tl.already_logged(datetime.date.fromisoformat(absent)), (
        f"already_logged {absent}: no row for a day the sample never saw"
    )


@pytest.mark.parametrize("day", TRIAL_DAYS)
def test_the_logged_row_matches_the_archive(store, day):
    archived = [r for r in TRIAL_ROWS if r["operating_day"] == day]
    assert archived, f"the archive has a row for {day}"
    got = tl.read_logged_row(datetime.date.fromisoformat(day))
    assert got is not None, f"read_logged_row {day} returns the stored row"
    for column in ("actual_solar_kwh", "expected_solar_kwh", "soc_err_pts"):
        if column not in archived[0]:
            continue
        assert canon(got.get(column)) == canon(archived[0][column]), (
            f"read_logged_row {day}: {column} matches the archive"
        )


# --- 2. the state machines --------------------------------------------------------


def test_the_virtual_battery_state_matches_the_archive(store):
    want = _json(".virtual_battery_state.json")
    assert canon(opt.load_virtual_state()) == canon(want), "load_virtual_state returns the archived state"


def test_the_sync_state_matches_the_archive(store):
    want = _json(".luxpower_sync_state.json")
    assert canon(sync.load_state()) == canon(want), "sync load_state returns the archived state"


def test_the_mute_list_matches_the_archive(store):
    want = _json(".luxpower_alert_mute.json").get("muted", [])
    assert canon(watch.load_mutes()) == canon(want), "watch load_mutes returns the archived list"


# --- 3. phase 2: every forecast/shadow artifact -----------------------------------


@pytest.mark.parametrize("table", sorted(ldb.PHASE2))
def test_the_phase2_row_count_matches_the_archive(store, table):
    spec = ldb.PHASE2[table]
    src = _rows(os.path.join(LOGS, spec["file"]))
    got = ldb.phase2_rows(table)
    assert len(src) == len(got), f"{table}: store row count matches the archive ({len(src)} vs {len(got)})"


@pytest.mark.parametrize("table", sorted(ldb.PHASE2))
def test_the_phase2_keys_match_the_archive(store, table):
    spec = ldb.PHASE2[table]
    src = _rows(os.path.join(LOGS, spec["file"]))
    got = ldb.phase2_rows(table)
    sample = spec["key"][0]
    assert sorted(str(r[sample]) for r in src) == sorted(str(r[sample]) for r in got), (
        f"{table}: same keys as the archive"
    )


def test_upsert_phase2_row_rejects_unknown_column(tmp_path):
    """#183: upsert_phase2_row must validate record keys against table_info before SQL interpolation."""
    db_file = str(tmp_path / "p2.db")
    con = ldb.connect(db_file)
    try:
        ldb.ensure_schema(con)
        with pytest.raises(ValueError, match="unknown column"):
            ldb.upsert_phase2_row(con, "forecast_alt_scores", {"scored_at": "t1", "bad_col; DROP": 1})
    finally:
        con.close()


def test_pass1_calibration_by_day_prefers_scheduled_0200_window(tmp_path):
    """#182: ad-hoc out-of-window run must not shadow the scheduled 02:00 ±3h PASS_1 calibration factor."""
    db_file = str(tmp_path / "cal.db")
    con = ldb.connect(db_file)
    try:
        ldb.ensure_schema(con)
        con.executemany(
            "INSERT INTO optimizer_history"
            " (timestamp, operating_day, execution_pass, status, solar_calibration_factor, bank_epoch)"
            " VALUES (?, ?, 'PASS_1_MORNING', 'OK', ?, 'unassigned')",
            [
                ("2026-11-16T08:30:00+00:00", "2026-11-16", 7.77),
                ("2026-11-16T02:00:35+00:00", "2026-11-16", 1.25),
                ("2026-11-16T18:00:00+00:00", "2026-11-17", 8.88),
                ("2026-11-17T02:00:35+00:00", "2026-11-17", 1.35),
            ],
        )
        con.commit()
    finally:
        con.close()

    cal = ldb.pass1_calibration_by_day(db_file)
    assert cal["2026-11-16"] == 1.25
    assert cal["2026-11-17"] == 1.35
