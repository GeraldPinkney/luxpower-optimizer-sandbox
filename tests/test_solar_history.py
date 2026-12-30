#!/usr/bin/env python3
"""Offline tests for TASK-73 / #100: solar forecast + PV yield history persistence."""

from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.usefixtures("isolated_state")

ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import backfill_solar_history as backfill  # noqa: E402

from luxpower import common as lpc  # noqa: E402
from luxpower import db as ldb  # noqa: E402
from luxpower import forecast_live_shadow as live_shadow  # noqa: E402
from luxpower import forecast_plane_probe as probe  # noqa: E402
from luxpower import shadow_forecast as sf  # noqa: E402
from luxpower import solar_history as sh  # noqa: E402


def _slot_map(day: dt.date, value_fn) -> dict[str, float]:
    return {slot.isoformat(): value_fn(i) for i, slot in enumerate(live_shadow.operating_slots(day))}


# --- 1. local_hour_to_utc ---------------------------------------------------------


def test_local_hour_to_utc_handles_bst_gmt_and_dst_transition():
    # BST day: 10:00 Europe/London == 09:00 UTC
    assert sh.local_hour_to_utc(dt.date(2026, 10, 20), 10) == dt.datetime(2026, 10, 20, 9, 0, tzinfo=dt.UTC)
    # GMT day: 10:00 Europe/London == 10:00 UTC
    assert sh.local_hour_to_utc(dt.date(2026, 11, 16), 10) == dt.datetime(2026, 11, 16, 10, 0, tzinfo=dt.UTC)
    # Autumn DST change day 2026-10-25 (clocks go back at 02:00 BST -> 01:00 GMT)
    assert sh.local_hour_to_utc(dt.date(2026, 10, 25), 0) == dt.datetime(2026, 10, 24, 23, 0, tzinfo=dt.UTC)
    assert sh.local_hour_to_utc(dt.date(2026, 10, 25), 1) == dt.datetime(2026, 10, 25, 0, 0, tzinfo=dt.UTC)
    assert sh.local_hour_to_utc(dt.date(2026, 10, 25), 2) == dt.datetime(2026, 10, 25, 2, 0, tzinfo=dt.UTC)
    assert sh.local_hour_to_utc(dt.date(2026, 10, 25), 10) == dt.datetime(2026, 10, 25, 10, 0, tzinfo=dt.UTC)


# --- 2. hours 0 and 1 operating_day rule -----------------------------------------


def test_hours_zero_and_one_derive_operating_day_via_operating_day_for():
    # Calendar date 2026-11-16 hours 00 and 01 belong to 2026-11-15's 02:00->02:00 window.
    rec = {
        "captured_at": "2026-11-16T00:10:14+00:00",
        "operating_day": "2026-11-16",
        "entry_id": "E_EAST",
        "hourly_wh_json": json.dumps({"0": 0.0, "1": 15.0, "10": 250.0}),
    }
    rows = sh.rows_from_plane_capture(rec)
    assert len(rows) == 3
    for row in rows:
        ts = dt.datetime.fromisoformat(row["target_ts"])
        assert row["operating_day"] == lpc.operating_day_for(ts).isoformat()
    assert rows[0]["operating_day"] != rows[2]["operating_day"]
    assert rows[1]["operating_day"] != rows[2]["operating_day"]

    # Helper re-stamps rows even if a caller supplied a stale literal operating_day.
    stale = [dict(r, operating_day="1999-01-01") for r in rows]
    restamped = sh.forecast_rows_with_derived_day(stale)
    for row in restamped:
        ts = dt.datetime.fromisoformat(row["target_ts"])
        assert row["operating_day"] == lpc.operating_day_for(ts).isoformat()


# --- 3. rows_from_plane_capture ---------------------------------------------------


def test_rows_from_plane_capture_converts_wh_to_kwh_and_keeps_zeros():
    hourly = {"7": 0.0, "8": 24.5, "9": None, "10": "", "12": 1234.0}
    rec = {
        "captured_at": "2026-10-20T00:10:14+01:00",
        "operating_day": "2026-10-20",
        "entry_id": "01M5F9K2EB0JZNVT7YCVQAZV0M",
        "hourly_wh_json": json.dumps(hourly),
    }
    rows = sh.rows_from_plane_capture(rec)
    assert len(rows) == 3
    by_ts = {r["target_ts"]: r for r in rows}
    ts7 = sh.local_hour_to_utc(dt.date(2026, 10, 20), 7).isoformat()
    ts8 = sh.local_hour_to_utc(dt.date(2026, 10, 20), 8).isoformat()
    ts12 = sh.local_hour_to_utc(dt.date(2026, 10, 20), 12).isoformat()
    assert by_ts[ts7]["forecast_kwh"] == 0.0
    assert by_ts[ts8]["forecast_kwh"] == 0.0245
    assert by_ts[ts12]["forecast_kwh"] == 1.234
    assert all(
        r["model_source"] == "forecast.solar"
        and r["curve_kind"] == "raw"
        and r["model_version"] is None
        and r["parser_version"] is None
        and r["plane_group"] == "01M5F9K2EB0JZNVT7YCVQAZV0M"
        and r["generated_at"] == rec["captured_at"]
        for r in rows
    )


# --- 4. rows_from_live_shadow -----------------------------------------------------


def test_rows_from_live_shadow_extracts_three_curves_skips_empty_and_ghi():
    day = dt.date(2026, 11, 12)
    raw_curve = _slot_map(day, lambda i: round(0.1 * (i % 4), 4))
    cal_curve = _slot_map(day, lambda i: round(0.125 * (i % 4), 4))
    om_curve = _slot_map(day, lambda i: round(0.09 * (i % 4), 4))
    ghi_curve = _slot_map(day, lambda i: 0.999)

    rec = {
        "captured_at": "2026-11-11T09:00:14+00:00",
        "operating_day": day.isoformat(),
        "model_version": "openmeteo-live-v2",
        "forecast_parser_version": 3,
        "forecast_group_name": "EW",
        "ghi_curve_json": json.dumps(ghi_curve),
        "openmeteo_pv_curve_json": json.dumps(om_curve),
        "forecast_solar_raw_curve_json": json.dumps(raw_curve),
        "forecast_solar_curve_json": json.dumps(cal_curve),
    }
    rows = sh.rows_from_live_shadow(rec)
    assert len(rows) == 24 * 3
    kinds = {(r["model_source"], r["curve_kind"]) for r in rows}
    assert kinds == {
        ("forecast.solar", "raw"),
        ("forecast.solar", "calibrated"),
        ("open-meteo", "raw"),
    }
    assert all(r["forecast_kwh"] != 0.999 for r in rows)
    for r in rows:
        ts = dt.datetime.fromisoformat(r["target_ts"])
        assert r["operating_day"] == lpc.operating_day_for(ts).isoformat()
        assert r["plane_group"] == "EW"
        assert r["generated_at"] == "2026-11-11T09:00:14+00:00"
        if r["model_source"] == "forecast.solar":
            assert r["parser_version"] == "3"
            assert r["model_version"] is None
        else:
            assert r["model_version"] == "openmeteo-live-v2"
            assert r["parser_version"] is None

    # Empty {} curve contributes no rows.
    rec_empty_om = dict(rec, openmeteo_pv_curve_json="{}")
    rows2 = sh.rows_from_live_shadow(rec_empty_om)
    assert len(rows2) == 48
    assert all(r["model_source"] != "open-meteo" for r in rows2)

    # All empty curves yield 0 rows even if ghi_curve_json is populated.
    rec_only_ghi = dict(
        rec,
        openmeteo_pv_curve_json="{}",
        forecast_solar_raw_curve_json="{}",
        forecast_solar_curve_json="{}",
    )
    assert sh.rows_from_live_shadow(rec_only_ghi) == []


# --- 5. group_plane_rows ----------------------------------------------------------


def test_group_plane_rows_sums_present_members_and_merges_close_capture_stamps():
    east = sh.rows_from_plane_capture(
        {
            "captured_at": "2026-11-10T00:10:14+00:00",
            "operating_day": "2026-11-10",
            "entry_id": "EAST",
            "hourly_wh_json": json.dumps({"8": 100.0, "10": 250.0}),
        }
    )
    west = sh.rows_from_plane_capture(
        {
            "captured_at": "2026-11-10T00:10:15+00:00",
            "operating_day": "2026-11-10",
            "entry_id": "WEST",
            "hourly_wh_json": json.dumps({"10": 350.0, "16": 400.0}),
        }
    )
    south = sh.rows_from_plane_capture(
        {
            "captured_at": "2026-11-10T00:10:16+00:00",
            "operating_day": "2026-11-10",
            "entry_id": "SOUTH",
            "hourly_wh_json": json.dumps({"10": 9999.0}),
        }
    )
    grouped = sh.group_plane_rows(east + west + south, ["EAST", "WEST"], "EW")
    assert len(grouped) == 3
    # One shared generated_at across the batch (max of matching entries, not SOUTH).
    assert {r["generated_at"] for r in grouped} == {"2026-11-10T00:10:15+00:00"}
    by_ts = {r["target_ts"]: r for r in grouped}
    ts8 = sh.local_hour_to_utc(dt.date(2026, 11, 10), 8).isoformat()
    ts10 = sh.local_hour_to_utc(dt.date(2026, 11, 10), 10).isoformat()
    ts16 = sh.local_hour_to_utc(dt.date(2026, 11, 10), 16).isoformat()
    assert by_ts[ts8]["forecast_kwh"] == 0.1
    assert by_ts[ts10]["forecast_kwh"] == 0.6
    assert by_ts[ts16]["forecast_kwh"] == 0.4
    assert all(r["plane_group"] == "EW" and r["curve_kind"] == "raw" for r in grouped)


# --- 6. Idempotency ---------------------------------------------------------------


def test_persist_forecast_and_yield_rows_are_idempotent_and_self_healing():
    f_rows = sh.rows_from_plane_capture(
        {
            "captured_at": "2026-11-10T00:10:14+00:00",
            "operating_day": "2026-11-10",
            "entry_id": "EAST",
            "hourly_wh_json": json.dumps({"9": 100.0, "10": 200.0}),
        }
    )
    assert sh.persist_forecast_rows(f_rows) == 2
    assert sh.persist_forecast_rows(f_rows) == 2

    # Self-healing update on same unique key updates forecast_kwh without duplicating.
    updated_f = [dict(f_rows[0], forecast_kwh=0.777), f_rows[1]]
    sh.persist_forecast_rows(updated_f)
    con = ldb.connect()
    try:
        count = con.execute("select count(*) from solar_forecast_history").fetchone()[0]
        assert count == 2
    finally:
        con.close()
    got_f = ldb.forecast_curve("2026-11-10", plane_group="EAST", model_source="forecast.solar", curve_kind="raw")
    assert [r["forecast_kwh"] for r in got_f] == [0.777, 0.2]

    y_rows = sh.yield_rows_from_lts(
        [
            {"start": "2026-11-10T09:00:00+00:00", "end": "2026-11-10T10:00:00+00:00", "mean": 250.0},
            {"start": "2026-11-10T10:00:00+00:00", "end": "2026-11-10T11:00:00+00:00", "mean": 500.0},
        ]
    )
    assert sh.persist_yield_rows(y_rows) == 2
    assert sh.persist_yield_rows(y_rows) == 2
    sh.persist_yield_rows([dict(y_rows[0], yield_kwh=0.333), y_rows[1]])
    con = ldb.connect()
    try:
        y_count = con.execute("select count(*) from solar_yield_history").fetchone()[0]
        assert y_count == 2
    finally:
        con.close()
    got_y = ldb.yield_day("2026-11-10")
    assert [r["yield_kwh"] for r in got_y] == [0.333, 0.5]


# --- 7. Readers: latest generated_at wins & ha_history > ha_lts -------------------


def test_readers_pick_latest_forecast_generation_and_prefer_ha_history():
    day = dt.date(2026, 11, 14)
    older = sh.rows_from_live_shadow(
        {
            "captured_at": "2026-11-13T09:00:00+00:00",
            "operating_day": day.isoformat(),
            "model_version": "openmeteo-live-v2",
            "forecast_parser_version": 3,
            "forecast_group_name": "EW",
            "forecast_solar_curve_json": json.dumps(_slot_map(day, lambda i: 0.1)),
            "forecast_solar_raw_curve_json": "{}",
            "openmeteo_pv_curve_json": "{}",
        }
    )
    newer = sh.rows_from_live_shadow(
        {
            "captured_at": "2026-11-13T12:00:00+00:00",
            "operating_day": day.isoformat(),
            "model_version": "openmeteo-live-v2",
            "forecast_parser_version": 3,
            "forecast_group_name": "EW",
            "forecast_solar_curve_json": json.dumps(_slot_map(day, lambda i: 0.42)),
            "forecast_solar_raw_curve_json": "{}",
            "openmeteo_pv_curve_json": "{}",
        }
    )
    sh.persist_forecast_rows(older + newer)
    curve = ldb.forecast_curve(day, plane_group="EW", model_source="forecast.solar", curve_kind="calibrated")
    assert len(curve) == 24
    assert all(r["generated_at"] == "2026-11-13T12:00:00+00:00" for r in curve)
    assert all(r["forecast_kwh"] == 0.42 for r in curve)

    # Yield reader prefers ha_history over ha_lts when both exist for a timestamp.
    ts_both = "2026-11-14T10:00:00+00:00"
    ts_lts_only = "2026-11-14T11:00:00+00:00"
    sh.persist_yield_rows(
        [
            {
                "timestamp": ts_both,
                "sample_source": "ha_lts",
                "operating_day": "2026-11-14",
                "yield_kwh": 0.999,
                "held_sample_seconds": 3600,
                "is_held": None,
                "data_quality": "ha_lts",
            },
            {
                "timestamp": ts_both,
                "sample_source": "ha_history",
                "operating_day": "2026-11-14",
                "yield_kwh": 0.5,
                "held_sample_seconds": 0,
                "is_held": 0,
                "data_quality": "ha_history",
            },
            {
                "timestamp": ts_lts_only,
                "sample_source": "ha_lts",
                "operating_day": "2026-11-14",
                "yield_kwh": 0.6,
                "held_sample_seconds": 3600,
                "is_held": None,
                "data_quality": "ha_lts",
            },
        ]
    )
    got = ldb.yield_day("2026-11-14")
    assert len(got) == 2
    assert got[0]["sample_source"] == "ha_history" and got[0]["yield_kwh"] == 0.5
    assert got[1]["sample_source"] == "ha_lts" and got[1]["yield_kwh"] == 0.6


# --- 8 & 9. persist_yield_for_day + yield_rows_from_lts ---------------------------


def test_persist_yield_for_day_from_injected_statistics_and_boundary_hours():
    day = dt.date(2026, 11, 15)
    slots = live_shadow.operating_slots(day)
    stats = [
        {
            "start": slot.isoformat(),
            "end": (slot + dt.timedelta(hours=1)).isoformat(),
            "mean": float(i * 100),
        }
        for i, slot in enumerate(slots)
    ]
    # Verify yield_rows_from_lts on calendar 00:00 and 01:00 as well.
    lts_boundary = sh.yield_rows_from_lts(
        [
            {"start": "2026-11-15T00:00:00+00:00", "mean": 120.0},
            {"start": "2026-11-15T01:00:00+00:00", "mean": 80.0},
            {"start": "2026-11-15T02:00:00+00:00", "end": "2026-11-15T03:00:00+00:00", "mean": 0.0},
            {"start": "2026-11-15T03:00:00+00:00", "mean": None},
        ]
    )
    assert len(lts_boundary) == 3
    assert (
        lts_boundary[0]["operating_day"]
        == lpc.operating_day_for(dt.datetime(2026, 11, 15, 0, 0, tzinfo=dt.UTC)).isoformat()
    )
    assert (
        lts_boundary[1]["operating_day"]
        == lpc.operating_day_for(dt.datetime(2026, 11, 15, 1, 0, tzinfo=dt.UTC)).isoformat()
    )
    assert lts_boundary[2]["operating_day"] == "2026-11-15" and lts_boundary[2]["yield_kwh"] == 0.0
    assert all(
        r["is_held"] is None
        and r["sample_source"] == "ha_lts"
        and r["held_sample_seconds"] is None
        and r["data_quality"] == "MEASURED"
        for r in lts_boundary
    )

    written = sh.persist_yield_for_day(day, source="ha_lts", fetch_fn=lambda *a: stats)
    assert written == 24
    stored = ldb.yield_day(day)
    assert len(stored) == 24
    expected_total = sum(row["mean"] / 1000.0 for row in stats)
    assert sum(r["yield_kwh"] for r in stored) == pytest.approx(expected_total, abs=1e-6)
    # 00:00 and 01:00 of 2026-11-16 belong to operating_day 2026-11-15 (and 02:00 belongs to 2026-11-16).
    by_ts = {r["timestamp"]: r for r in stored}
    assert by_ts["2026-11-16T00:00:00+00:00"]["operating_day"] == "2026-11-15"
    assert by_ts["2026-11-16T01:00:00+00:00"]["operating_day"] == "2026-11-15"


def test_persist_yield_for_day_auto_prefers_ha_history_and_computes_is_held():
    day = dt.date(2026, 11, 15)
    slots = live_shadow.operating_slots(day)
    # History starts at hour 10 (slot index 8):
    # - slot 8 (10:00Z): 5-min samples (not held -> is_held=0)
    # - slot 9..23 (11:00Z..01:00Z): single sample held across >900s (is_held=1)
    # - slots 0..7 (02:00Z..09:00Z): missing from ha_history -> filled from ha_lts
    samples = [(slots[8] + dt.timedelta(minutes=m), 1000.0) for m in range(0, 60, 5)]
    samples.append((slots[9], 200.0))
    samples.append((slots[10], 0.0))

    stats = [
        {"start": s.isoformat(), "end": (s + dt.timedelta(hours=1)).isoformat(), "mean": 999.0 if i >= 8 else 50.0}
        for i, s in enumerate(slots)
    ]
    written = sh.persist_yield_for_day(
        day,
        source="auto",
        fetch_fn=lambda *a: stats,
        history_fn=lambda *a: samples,
        env={},
    )
    assert written == 24
    stored = ldb.yield_day(day)
    assert len(stored) == 24
    by_ts = {r["timestamp"]: r for r in stored}

    # Uncovered slots 0..7 came from ha_lts (0.05 kWh).
    for i in range(8):
        r = by_ts[slots[i].isoformat()]
        assert r["sample_source"] == "ha_lts"
        assert r["yield_kwh"] == 0.05
        assert r["is_held"] is None
        assert r["held_sample_seconds"] is None
        assert r["data_quality"] == "MEASURED"

    # Covered slot 8 came from ha_history (1.0 kWh, NOT 0.999 from LTS), is_held=0.
    r8 = by_ts[slots[8].isoformat()]
    assert r8["sample_source"] == "ha_history"
    assert r8["yield_kwh"] == pytest.approx(1.0, abs=1e-6)
    assert r8["is_held"] == 0
    assert r8["held_sample_seconds"] == 0
    assert r8["data_quality"] == "MEASURED"

    # Covered slot 9 came from ha_history held for the full hour, is_held=1.
    r9 = by_ts[slots[9].isoformat()]
    assert r9["sample_source"] == "ha_history"
    assert r9["yield_kwh"] == pytest.approx(0.2, abs=1e-6)
    assert r9["is_held"] == 1
    assert r9["held_sample_seconds"] == 3600
    assert r9["data_quality"] == "HELD"

    # Never both sources for the same timestamp in the table.
    con = ldb.connect()
    try:
        total_rows = con.execute("select count(*) from solar_yield_history").fetchone()[0]
        assert total_rows == 24
    finally:
        con.close()


# --- 10. Reconciliation guard & backfill ------------------------------------------


def test_reconciliation_guard_flags_mismatch_above_threshold():
    ok = backfill.reconcile_day(3.740, 3.734)
    assert ok["mismatch"] is False and ok["flag"] == "OK"

    edge = backfill.reconcile_day(3.784, 3.734)
    assert edge["mismatch"] is False and edge["flag"] == "OK"

    bad = backfill.reconcile_day(3.800, 3.734)
    assert bad["mismatch"] is True and bad["flag"] == "RECONCILE_MISMATCH"
    assert bad["diff_kwh"] == pytest.approx(0.066, abs=1e-6)


def test_backfill_dry_run_pre_2026_11_09_and_apply_backup_and_v4_guard(tmp_path):
    db_file = str(tmp_path / "backfill.db")
    con = ldb.connect(db_file)
    try:
        ldb.ensure_schema(con)
        # Day 2026-10-25 (pre-2026-11-09): plane captures + scored actual only.
        ldb.upsert_phase2_row(
            con,
            "forecast_planes_capture",
            {
                "captured_at": "2026-10-25T00:10:14+00:00",
                "operating_day": "2026-10-25",
                "entry_id": "01M5F9K2EB0JZNVT7YCVQAZV0M",
                "label": "east",
                "forecast_kwh": 1.0,
                "hours": 2,
                "hourly_wh_json": json.dumps({"9": 400.0, "10": 600.0}),
            },
        )
        ldb.upsert_phase2_row(
            con,
            "forecast_planes_capture",
            {
                "captured_at": "2026-10-25T00:10:14+00:00",
                "operating_day": "2026-10-25",
                "entry_id": "01M5F9K4DDRXFCVGXQK06D3G5B",
                "label": "west",
                "forecast_kwh": 0.5,
                "hours": 2,
                "hourly_wh_json": json.dumps({"9": 200.0, "10": 300.0}),
            },
        )
        ldb.upsert_phase2_row(
            con,
            "forecast_planes_scores",
            {
                "scored_at": "2026-10-26T00:10:14+00:00",
                "operating_day": "2026-10-25",
                "entry_id": "group:EW",
                "label": "EW",
                "forecast_kwh": 1.5,
                "actual_kwh": 2.0,
                "hours_scored": 2,
            },
        )
        con.commit()
    finally:
        con.close()

    # Dry run with mismatched synthetic yield -> flags RECONCILE_MISMATCH, writes 0 rows, makes no backup.
    slots = live_shadow.operating_slots(dt.date(2026, 10, 25))
    bad_stats = [{"start": slots[0].isoformat(), "mean": 2500.0}]  # 2.5 kWh vs 2.0 scored -> diff +0.5
    dry = backfill.run_backfill(
        db_path=db_file,
        from_day=dt.date(2026, 10, 25),
        to_day=dt.date(2026, 10, 25),
        apply=False,
        fetch_fn=lambda *a: bad_stats,
        history_fn=lambda *a: [],
        env={},
    )
    assert dry["backup"] is None
    assert dry["days"][0]["flag"] == "RECONCILE_MISMATCH"
    assert "RECONCILE_MISMATCH" in backfill.format_day_line(dry["days"][0], apply=False)
    con = ldb.connect(db_file)
    try:
        assert con.execute("select count(*) from solar_forecast_history").fetchone()[0] == 0
        assert con.execute("select count(*) from solar_yield_history").fetchone()[0] == 0
    finally:
        con.close()

    # Apply with matching yield -> creates WAL-safe backup, writes only raw curves (no calibrated/open-meteo).
    good_stats = [{"start": slots[9].isoformat(), "mean": 2000.0}]
    applied = backfill.run_backfill(
        db_path=db_file,
        from_day=dt.date(2026, 10, 25),
        to_day=dt.date(2026, 10, 25),
        apply=True,
        fetch_fn=lambda *a: good_stats,
        history_fn=lambda *a: [],
        env={},
    )
    assert applied["backup"] is not None and Path(applied["backup"]).exists()
    assert ".bak." in Path(applied["backup"]).name
    assert applied["days"][0]["flag"] == "OK"
    assert (
        ldb.forecast_curve(
            "2026-10-25", plane_group="EW", model_source="forecast.solar", curve_kind="calibrated", path=db_file
        )
        == []
    )
    assert (
        ldb.forecast_curve("2026-10-25", plane_group="EW", model_source="open-meteo", curve_kind="raw", path=db_file)
        == []
    )
    ew_raw = ldb.forecast_curve(
        "2026-10-25", plane_group="EW", model_source="forecast.solar", curve_kind="raw", path=db_file
    )
    assert [r["forecast_kwh"] for r in ew_raw] == [0.6, 0.9]

    # Non-v4 DB refused on --apply without writing a backup.
    v3_db = str(tmp_path / "v3.db")
    con3 = ldb.connect(v3_db)
    try:
        ldb.ensure_schema(con3)
        con3.execute("pragma user_version = 3")
        con3.commit()
    finally:
        con3.close()
    with pytest.raises(RuntimeError, match="schema v3"):
        backfill.run_backfill(db_path=v3_db, from_day=dt.date(2026, 10, 25), to_day=dt.date(2026, 10, 25), apply=True)
    assert list(tmp_path.glob("v3.db.bak.*")) == []


# --- Live pipeline wiring & dry_run ----------------------------------------------


def test_live_pipeline_wiring_and_dry_run_respects_flag(tmp_path, monkeypatch):
    day = dt.date(2026, 11, 15)
    groups_path = tmp_path / "groups.json"
    groups_path.write_text(json.dumps({"EW": ["EAST", "WEST"]}), encoding="utf-8")
    monkeypatch.setattr(probe, "GROUPS_JSON", str(groups_path))

    entries = [
        ("EAST", {"wh_period": {f"{day}T10:00:00+00:00": 1000}, "watts": {}}),
        ("WEST", {"wh_period": {f"{day}T10:00:00+00:00": 500}, "watts": {}}),
    ]
    planes = {"EAST": {}, "WEST": {}}

    # dry_run=True writes nothing to solar_forecast_history or forecast_planes_capture.
    probe.capture(day, env={}, fetch_fn=lambda e: entries, planes_fn=lambda e: planes, dry_run=True)
    assert ldb.forecast_curve(day, plane_group="EW", model_source="forecast.solar", curve_kind="raw") == []

    # dry_run=False persists per-plane raw + EW group raw.
    probe.capture(day, env={}, fetch_fn=lambda e: entries, planes_fn=lambda e: planes)
    ew = ldb.forecast_curve(day, plane_group="EW", model_source="forecast.solar", curve_kind="raw")
    assert len(ew) == 1 and ew[0]["forecast_kwh"] == 1.5

    # dry_run=True on score_day writes no yield; dry_run=False writes yield.
    samples = [
        (dt.datetime(2026, 11, 15, 10, 0, tzinfo=dt.UTC), 1200.0),
        (dt.datetime(2026, 11, 15, 11, 0, tzinfo=dt.UTC), 0.0),
    ]
    probe.score_day(day, env={}, history_fn=lambda *a: samples, dry_run=True)
    assert ldb.yield_day(day) == []
    probe.score_day(day, env={}, history_fn=lambda *a: samples)
    stored_y = {r["timestamp"]: r for r in ldb.yield_day(day)}
    assert stored_y["2026-11-15T10:00:00+00:00"]["yield_kwh"] == pytest.approx(1.2, abs=1e-6)

    # forecast_live_shadow.capture_day writes raw/calibrated/open-meteo unless dry_run=True.
    monkeypatch.setattr(
        live_shadow.opt,
        "load_forecast_group",
        lambda *a, **k: ("EW", {"cap_w": 3600.0, "forecast_scale": 1.25, "entries": ["EAST", "WEST"]}),
    )
    monkeypatch.setattr(live_shadow.opt, "solar_calibration_factor", lambda *a, **k: (1.1, 3, "trial_log"))
    shadow_day = dt.date(2026, 11, 16)
    live_shadow.capture_day(
        shadow_day,
        {},
        captures=[],
        scores=[],
        openmeteo_fn=lambda d: _slot_map(d, lambda i: 0.1),
        solar_fn=lambda _e, d: _slot_map(d, lambda i: 0.5),
        dry_run=True,
    )
    assert (
        ldb.forecast_curve(shadow_day, plane_group="EW", model_source="forecast.solar", curve_kind="calibrated") == []
    )
    live_shadow.capture_day(
        shadow_day,
        {},
        captures=[],
        scores=[],
        openmeteo_fn=lambda d: _slot_map(d, lambda i: 0.1),
        solar_fn=lambda _e, d: _slot_map(d, lambda i: 0.5),
        dry_run=False,
    )
    cal = ldb.forecast_curve(shadow_day, plane_group="EW", model_source="forecast.solar", curve_kind="calibrated")
    assert len(cal) == 24 and cal[0]["forecast_kwh"] == 0.55

    # shadow_forecast.score_pending writes yield unless dry_run=True.
    sf_day = dt.date(2026, 11, 12)
    sf.capture(sf_day, env={}, forecast_fn=lambda e, d: {10: 1.0}, version="abc")
    sf_samples = [
        (dt.datetime(2026, 11, 12, 10, 0, tzinfo=dt.UTC), 800.0),
        (dt.datetime(2026, 11, 12, 11, 0, tzinfo=dt.UTC), 0.0),
    ]
    later = dt.datetime(2026, 11, 14, 9, 0)
    sf.score_pending({}, history_fn=lambda *a: sf_samples, dry_run=True, now=later)
    assert ldb.yield_day(sf_day) == []
    sf.score_pending({}, history_fn=lambda *a: sf_samples, dry_run=False, now=later)
    sf_y = {r["timestamp"]: r for r in ldb.yield_day(sf_day)}
    assert sf_y["2026-11-12T10:00:00+00:00"]["yield_kwh"] == pytest.approx(0.8, abs=1e-6)


def test_store_write_failure_raises_and_websocket_errors_loudly(tmp_path, monkeypatch):
    monkeypatch.setenv("LUXPOWER_DB", str(tmp_path / "missing" / "nope.db"))
    with pytest.raises(RuntimeError, match="sqlite write failed"):
        sh.persist_forecast_rows(
            [
                {
                    "generated_at": "2026-11-16T00:00:00+00:00",
                    "operating_day": "2026-11-16",
                    "target_ts": "2026-11-16T10:00:00+00:00",
                    "plane_group": "EW",
                    "model_source": "forecast.solar",
                    "curve_kind": "raw",
                    "forecast_kwh": 1.0,
                }
            ]
        )
    with pytest.raises(RuntimeError, match="HA_URL/HA_TOKEN"):
        sh.fetch_statistics_hourly(
            {},
            sh.SOLAR_POWER_ENTITY,
            dt.datetime(2026, 11, 15, 2, 0, tzinfo=dt.UTC),
            dt.datetime(2026, 11, 16, 2, 0, tzinfo=dt.UTC),
        )


def test_fetch_statistics_hourly_websocket_handshake_and_lazy_import(monkeypatch):
    # websockets is imported lazily inside fetch_statistics_hourly, not at module import time.
    import ast

    src = Path(sh.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    top_imports = {alias.name for node in tree.body if isinstance(node, ast.Import) for alias in node.names}
    assert "websockets" not in top_imports

    sent = []
    responses = iter(
        [
            json.dumps({"type": "auth_required"}),
            json.dumps({"type": "auth_ok"}),
            json.dumps(
                {
                    "id": 1,
                    "type": "result",
                    "success": True,
                    "result": {
                        sh.SOLAR_POWER_ENTITY: [
                            {"start": 1763172000000, "end": 1763175600000, "mean": 123.4},
                        ]
                    },
                }
            ),
        ]
    )

    class FakeWS:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def recv(self):
            return next(responses)

        async def send(self, msg):
            sent.append(json.loads(msg))

    fake_mod = type(sys)("websockets")
    fake_mod.connect = lambda url: FakeWS()
    monkeypatch.setitem(sys.modules, "websockets", fake_mod)

    start = dt.datetime(2025, 11, 15, 2, 0, tzinfo=dt.UTC)
    end = dt.datetime(2025, 11, 16, 2, 0, tzinfo=dt.UTC)
    rows = sh.fetch_statistics_hourly(
        {"HA_URL": "http://ha.local:8123", "HA_TOKEN": "tok"}, sh.SOLAR_POWER_ENTITY, start, end
    )
    assert len(rows) == 1 and rows[0]["mean"] == 123.4
    assert sent[0] == {"type": "auth", "access_token": "tok"}
    assert sent[1]["type"] == "recorder/statistics_during_period"
    assert sent[1]["period"] == "hour"
    assert sent[1]["types"] == ["mean"]
    assert sent[1]["statistic_ids"] == [sh.SOLAR_POWER_ENTITY]

    # Verify epoch milliseconds decode cleanly in yield_rows_from_lts.
    y_rows = sh.yield_rows_from_lts(rows)
    assert len(y_rows) == 1
    assert y_rows[0]["yield_kwh"] == 0.1234
    assert y_rows[0]["held_sample_seconds"] is None
    assert y_rows[0]["is_held"] is None
    assert y_rows[0]["data_quality"] == "MEASURED"


def test_solar_history_data_quality_activates_charts_held_branch():
    """#84: charts.py surfaces HELD for held ha_history days and MEASURED for normal/LTS days."""
    from luxpower import charts

    held_day = dt.date(2026, 11, 18)
    normal_day = dt.date(2026, 11, 19)
    lts_day = dt.date(2026, 11, 20)

    # Day 1: single sample held across an entire hour -> data_quality == HELD
    held_slots = live_shadow.operating_slots(held_day)
    sh.persist_yield_for_day(
        held_day,
        source="ha_history",
        samples=[(held_slots[10], 500.0), (held_slots[11], 0.0)],
        env={},
    )
    # Day 2: 5-min samples across all slots -> every slot is_held=0 -> data_quality == MEASURED
    norm_slots = live_shadow.operating_slots(normal_day)
    sh.persist_yield_for_day(
        normal_day,
        source="ha_history",
        samples=[
            (slot + dt.timedelta(minutes=m), 500.0 if i == 10 else 0.0)
            for i, slot in enumerate(norm_slots)
            for m in range(0, 60, 5)
        ],
        env={},
    )
    # Day 3: ha_lts -> data_quality == MEASURED
    lts_slots = live_shadow.operating_slots(lts_day)
    sh.persist_yield_for_day(
        lts_day,
        source="ha_lts",
        fetch_fn=lambda *a: [{"start": lts_slots[10].isoformat(), "end": lts_slots[11].isoformat(), "mean": 400.0}],
        env={},
    )

    # Seed one Open-Meteo forecast row per day so charts.py distinguishes MEASURED vs HELD
    # (without downgrading MEASURED to FIT_WARMUP).
    for d, slot in ((held_day, held_slots[10]), (normal_day, norm_slots[10]), (lts_day, lts_slots[10])):
        ldb.write(
            "solar_forecast",
            [
                {
                    "generated_at": slot.astimezone(dt.UTC).isoformat(),
                    "target_ts": slot.astimezone(dt.UTC).isoformat(),
                    "operating_day": d.isoformat(),
                    "plane_group": "EW",
                    "model_source": "open-meteo",
                    "curve_kind": "raw",
                    "forecast_kwh": 0.4,
                }
            ],
        )

    history = charts.load_comparison_history(db_path=ldb.db_path(), today=lts_day)
    by_day = {row["day"]: row for row in history["days"]}
    assert by_day[held_day.isoformat()]["data_quality"] == "HELD"
    assert by_day[normal_day.isoformat()]["data_quality"] == "MEASURED"
    assert by_day[lts_day.isoformat()]["data_quality"] == "MEASURED"


def test_yield_rows_for_day_handles_25h_and_23h_dst_days():
    # Autumn fallback operating day 2026-10-24 has 25 hours (repeated 01:00 London).
    autumn_day = dt.date(2026, 10, 24)
    autumn_slots = live_shadow.operating_slots(autumn_day)
    assert len(autumn_slots) == 25
    autumn_samples = [(slot + dt.timedelta(minutes=m), 1000.0) for slot in autumn_slots for m in range(0, 60, 5)]
    autumn_rows = sh.yield_rows_for_day(autumn_day, source="ha_history", samples=autumn_samples)
    assert len(autumn_rows) == 25
    assert sum(r["yield_kwh"] for r in autumn_rows) == pytest.approx(25.0, abs=1e-4)

    # Spring forward operating day 2026-03-28 has 23 hours (01:00 London skipped).
    spring_day = dt.date(2026, 3, 28)
    spring_slots = live_shadow.operating_slots(spring_day)
    assert len(spring_slots) == 23
    spring_samples = [(slot + dt.timedelta(minutes=m), 1000.0) for slot in spring_slots for m in range(0, 60, 5)]
    spring_rows = sh.yield_rows_for_day(spring_day, source="ha_history", samples=spring_samples)
    assert len(spring_rows) == 23
    assert sum(r["yield_kwh"] for r in spring_rows) == pytest.approx(23.0, abs=1e-4)


def test_backfill_cli_dry_run_on_seeded_sample_db(seeded_sample_db, monkeypatch, capsys):
    con, _ = seeded_sample_db
    db_path = con.execute("pragma database_list").fetchone()[2]
    rc = backfill.main(["--db", db_path, "--from", "2026-11-09", "--to", "2026-11-12", "--forecast"])
    assert rc == 0
    out = capsys.readouterr().out
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert len(lines) == 4
    assert all("[dry-run]" in ln for ln in lines)
    assert con.execute("select count(*) from solar_forecast_history").fetchone()[0] == 0
