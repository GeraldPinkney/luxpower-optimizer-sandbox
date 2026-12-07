"""A store read failure must be visible, never mistaken for an empty result.

`phase2_rows_safe` used to catch every exception and return None, which made "the
store cannot be read" identical to "this artifact has never been stored". Three
consequences were measured on the v4 store (findings F3 and F5 of the migration
review, /opt/data/reviews/T63-v4-migration-review.md):

  * `capture()` re-read the day as "nothing captured yet" and wrote a second row
    for a day it had already captured;
  * `solar_calibration_factor()` reported "no_trial_log" for a read error, which
    is the same string it uses for a genuinely empty log, so an unreadable store
    planned at 1.0 with no way to tell the two apart;
  * `forecast_live_shadow._read` fell through to CSVs that are no longer written.

Contract these tests pin: absence of an artifact is not an error; a failure to
read one is.
"""
import datetime
import sqlite3

import pytest

from luxpower import common as lpc
from luxpower import db as ldb
from luxpower import shadow_forecast as shadow


def _v2_store(path):
    """A valid v2 store: base tables only, so the phase-2 artifacts are absent."""
    con = sqlite3.connect(path)
    try:
        with open(ldb.SCHEMA_PATH, encoding="utf-8") as fh:
            con.executescript(fh.read())
        con.execute("pragma user_version = 2")      # the schema files no longer stamp it
        con.commit()
    finally:
        con.close()


def _unreadable_store(tmp_path):
    """A path sqlite3 will open but cannot read: every query raises DatabaseError."""
    path = tmp_path / "broken.db"
    path.write_bytes(b"this is not a sqlite database\n" * 8)
    return str(path)


def test_a_phase2_read_failure_raises_instead_of_returning_none(tmp_path, monkeypatch):
    monkeypatch.setenv("LUXPOWER_DB", _unreadable_store(tmp_path))
    with pytest.raises(sqlite3.DatabaseError):
        ldb.phase2_rows_safe("luxpower_shadow_capture")


def test_an_artifact_the_store_never_held_still_returns_none(tmp_path, monkeypatch):
    path = str(tmp_path / "v2.db")
    _v2_store(path)
    monkeypatch.setenv("LUXPOWER_DB", path)
    assert ldb.phase2_rows_safe("luxpower_shadow_capture") is None, \
        "an artifact the store has never held is absence, not a failure"


def test_capture_does_not_write_after_a_failed_read(tmp_path, monkeypatch):
    monkeypatch.setenv("LUXPOWER_DB", _unreadable_store(tmp_path))
    writes = []
    monkeypatch.setattr(shadow, "append_row", lambda *a, **k: writes.append(a))
    with pytest.raises(sqlite3.DatabaseError):
        shadow.capture(day=datetime.date(2026, 11, 13),
                       forecast_fn=lambda env, day: {12: 1.0})
    assert writes == [], \
        "a failed read must not be read as 'nothing captured today' and write a duplicate"


def test_calibration_names_a_store_failure_instead_of_an_empty_log(tmp_path, monkeypatch):
    monkeypatch.setenv("LUXPOWER_DB", _unreadable_store(tmp_path))
    from luxpower import optimizer as opt
    factor, days, source = opt.solar_calibration_factor()
    assert (factor, days) == (1.0, 0), "the plan still proceeds on the safe default"
    assert source == "store_error", \
        f"an unreadable store must not report itself as {source!r}, which means 'empty log'"


def test_the_history_csv_contract_knows_the_v4_width():
    """v4 added expected_soc_1530 to the CSV view; the width map must say so."""
    label, fields = lpc.schema_for_width(21)
    assert label, "a 21-wide optimizer history row has no schema version label"
    assert fields[-1] == "expected_soc_1530", fields[-1]
    assert fields == lpc.HISTORY_CSV_FIELDS, \
        "the current field list must be the v4 one, or a dump writes the wrong header"
