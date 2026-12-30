"""#238 gate: a grading view that carries raw and effective figures side by side.

Hermes-authored contract tests, written before the code, must fail at 3f867c6.

`v_trial_csv` is a published 26-column read contract and stays that way, so the two
columns #235 added never reach it — the nightly CSV still shows only `export_err_pct`,
the number that read -41 % to -67 % while the inverter obeyed. Widening that view would
break anything parsing 26 fields by position, so the grading gets its own view instead:
raw plan figure and floor-aware figure next to each other, so a reader can see both the
plan's optimism and the corrected expectation without choosing.

Two things these tests exist to catch:

- The live store is *already* v5. A view created only inside the version-gated
  `migrate_v5` would never appear there, and the first `select * from v_trial_grading`
  in production would fail a week later. So the view must be recreated by every
  `ensure_schema`, the way `v_optimizer_history_csv` is.
- `post_analysis.DEFAULT_FIELDS` is referenced by nothing but its own definition. A
  field added to a dead tuple looks like a contract and is not one.
"""

import os
import sqlite3

import pytest

from luxpower import db as ldb
from luxpower import post_analysis as pa

GRADING_COLUMNS = {
    "operating_day",
    "expected_export_kwh",
    "expected_export_effective_kwh",
    "export_err_pct",
    "export_err_effective_pct",
    "expected_savings_gbp",
    "actual_cash_gbp",
    "cash_err_gbp",
}


def _cols(con, view):
    return [r[1] for r in con.execute(f"pragma table_info({view})")]


def _insert_trial_row(con, **over):
    row = {
        "operating_day": "2026-10-13",
        "logged_at": "2026-10-13T20:00:00+00:00",
        "bank_epoch": "unassigned",  # the only epoch the schema seeds; P-62 swap history unresolved
        "expected_export_kwh": 5.63,
        "expected_export_effective_kwh": 2.668,
        "actual_export_kwh_peak": 2.733,
        "export_err_pct": -51.5,
        "export_err_effective_pct": 2.4,
        "expected_savings_gbp": 0.59,
        "actual_cash_gbp": 0.42,
        "cash_err_gbp": -0.17,
    }
    row.update(over)
    cols = ",".join(row)
    marks = ",".join("?" for _ in row)
    con.execute(f"insert into trial_log ({cols}) values ({marks})", tuple(row.values()))
    con.commit()


def test_grading_view_exists_after_ensure_schema(tmp_path):
    con = ldb.connect(str(tmp_path / "fresh.db"))
    try:
        ldb.ensure_schema(con)
        assert "v_trial_grading" in {r[0] for r in con.execute("select name from sqlite_master where type='view'")}
        assert set(_cols(con, "v_trial_grading")) >= GRADING_COLUMNS
    finally:
        con.close()


def test_published_trial_csv_contract_is_untouched(tmp_path):
    """26 columns, and none of the new grading: existing position-based readers keep working."""
    con = ldb.connect(str(tmp_path / "contract.db"))
    try:
        ldb.ensure_schema(con)
        csv_cols = _cols(con, "v_trial_csv")
        assert len(csv_cols) == 26, f"v_trial_csv is a published contract, got {len(csv_cols)}"
        assert "expected_export_effective_kwh" not in csv_cols
        assert "export_err_effective_pct" not in csv_cols
        assert "expected_export_kwh" in csv_cols, "the raw figure still leads the CSV"
    finally:
        con.close()


def test_view_is_recreated_on_a_store_that_is_already_v5(tmp_path):
    """The live store was migrated today; a version-gated CREATE VIEW would never reach it."""
    path = str(tmp_path / "already-v5.db")
    con = ldb.connect(path)
    try:
        ldb.ensure_schema(con)
        con.execute("drop view v_trial_grading")
        con.commit()
        assert con.execute("pragma user_version").fetchone()[0] == ldb.SCHEMA_VERSION, (
            "precondition: no version bump to do"
        )

        ldb.ensure_schema(con)  # second open of an already-current store
        assert "v_trial_grading" in {r[0] for r in con.execute("select name from sqlite_master where type='view'")}, (
            "ensure_schema must recreate the view without a schema-version change"
        )
        assert con.execute("pragma user_version").fetchone()[0] == ldb.SCHEMA_VERSION, (
            "and must not claim a new version"
        )
    finally:
        con.close()


def test_view_passes_values_through_and_keeps_unknown_as_null(tmp_path):
    con = ldb.connect(str(tmp_path / "rows.db"))
    try:
        ldb.ensure_schema(con)
        _insert_trial_row(con)
        _insert_trial_row(
            con,
            operating_day="2026-11-20",
            expected_export_kwh=None,
            expected_export_effective_kwh=None,
            export_err_pct=None,
            export_err_effective_pct=None,
        )

        con.row_factory = sqlite3.Row
        rows = {r["operating_day"]: r for r in con.execute("select * from v_trial_grading")}
        assert set(rows) == {"2026-10-13", "2026-11-20"}, "ordered by day, both rows visible"

        oct_row = rows["2026-10-13"]
        assert oct_row["expected_export_kwh"] == 5.63
        assert oct_row["expected_export_effective_kwh"] == pytest.approx(2.668)
        assert oct_row["export_err_pct"] == -51.5
        assert oct_row["export_err_effective_pct"] == 2.4, "raw and effective both readable in one row"

        nov_row = rows["2026-11-20"]
        assert nov_row["expected_export_effective_kwh"] is None, "unknown stays NULL, never 0.0"
        assert nov_row["export_err_effective_pct"] is None
    finally:
        con.close()


def test_helper_reads_the_grading_view(tmp_path):
    """Consumers should not hand-roll SQL: sibling of db.trial_rows()."""
    path = str(tmp_path / "helper.db")
    con = ldb.connect(path)
    try:
        ldb.ensure_schema(con)
        _insert_trial_row(con)
    finally:
        con.close()
    rows = ldb.trial_grading_rows(path)
    assert len(rows) == 1
    assert rows[0]["expected_export_effective_kwh"] == pytest.approx(2.668)


def test_dead_tuple_is_gone():
    assert not hasattr(pa, "DEFAULT_FIELDS"), (
        "nothing referenced DEFAULT_FIELDS; a field added to it looked like a contract"
    )


def test_v5_doc_artifact_exists():
    """docs/db carries v2 and v4; the v5 migration needs the same artifact."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "docs", "db", "schema_v5.sql")
    assert os.path.exists(path), "docs/db/schema_v5.sql must exist"
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    for needle in (
        "v_trial_grading",
        "expected_export_effective_kwh",
        "export_err_effective_pct",
        "expected_gbp_effective",
        "forced_discharge_reserve_soc",
    ):
        assert needle in text, needle


def test_schema_v7_migration_is_idempotent_backfills_grading_v1_and_keeps_csv_frozen(tmp_path):
    """#55 + #121 + #75: consolidated Schema v7 migration from v6."""
    assert ldb.SCHEMA_VERSION >= 7
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    assert os.path.exists(os.path.join(root, "docs", "db", "schema_v7.sql"))

    db_path = str(tmp_path / "v6_to_v7.db")
    con = ldb.connect(db_path)
    try:
        # Build a v6 database explicitly without v7 columns, then insert a pre-v7 trial row.
        for sql_path in (ldb.SCHEMA_PATH, ldb.PHASE2_SCHEMA_PATH):
            with open(sql_path, encoding="utf-8") as fh:
                con.executescript(fh.read())
        ldb.migrate_v4(con)
        ldb.migrate_v5(con)
        with open(ldb.SCHEMA_V5_PATH, encoding="utf-8") as fh:
            con.executescript(fh.read())
        ldb.migrate_v6(con)
        assert ldb.schema_version(con) == 6
        _insert_trial_row(con, operating_day="2026-11-10")

        changed_first = ldb.migrate_v7(con)
        assert changed_first == 1
        assert ldb.schema_version(con) == 7

        # v_trial_csv stays strictly frozen at 26 columns.
        csv_cols = _cols(con, "v_trial_csv")
        assert len(csv_cols) == 26
        assert "expected_solar_raw_kwh" not in csv_cols
        assert "grading_version" not in csv_cols

        # New columns exist on trial_log and optimizer_history, and v_trial_grading exposes them.
        trial_cols = set(_cols(con, "trial_log"))
        assert {"expected_solar_raw_kwh", "grading_version"} <= trial_cols
        hist_cols = set(_cols(con, "optimizer_history"))
        assert "load_profile_source" in hist_cols
        grading_cols = set(_cols(con, "v_trial_grading"))
        assert {
            "expected_solar_kwh",
            "expected_solar_raw_kwh",
            "actual_solar_kwh",
            "forecast_parser_version",
            "grading_version",
            "bank_epoch",
        } <= grading_cols

        # Existing pre-v7 row was preserved and backfilled to grading_version = 1.
        row = con.execute(
            "select grading_version, expected_solar_raw_kwh from trial_log where operating_day='2026-11-10'"
        ).fetchone()
        assert row == (1, None)

        # Idempotent re-run reports no changes and keeps v7.
        assert ldb.migrate_v7(con) == 0
        assert ldb.schema_version(con) == 7
    finally:
        con.close()
