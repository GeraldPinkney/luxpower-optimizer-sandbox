"""Cross-cutting hazards the per-module suites cannot see.

Three families:

* two writers at once - the 2-minute sync and an hourly pass both mirror into the store, and
  a `database is locked` error there would drop a row (WAL plus a 5 s busy timeout is supposed
  to absorb it, and nothing proved that);
* window arithmetic at the edges - the load profile and the planner both slice days into hour
  windows, and `end_hour=24` / end<=start are the two cases a naive `combine` gets wrong;
* the declared column contracts - a dump or archive identifies a row's shape by its width.
"""

import datetime
import os
import subprocess
import sys
from zoneinfo import ZoneInfo

import pytest

from luxpower import common as lpc
from luxpower import db as ldb

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LONDON = ZoneInfo("Europe/London")

# Each child writes its own rows and reports how many landed. Kept small: the point is
# simultaneous writers, not throughput.
_WRITER = r"""
import json, sys
sys.path.insert(0, %r)
from luxpower import db as ldb
tag = sys.argv[1]
for i in range(12):
    ldb.write("history", {
        "timestamp": "2026-11-13T10:%%02d:00+00:00" %% i,
        "execution_pass": tag,
        "physical_soc": 50.0 + i,
        "virtual_soc": 50.0,
    })
print(json.dumps({"ok": True}))
"""


def _child_env(db):
    return dict(os.environ, LUXPOWER_DB=db, PYTHONDONTWRITEBYTECODE="1")


def test_two_processes_writing_at_once_both_land(tmp_path):
    db = str(tmp_path / "store.db")
    con = ldb.connect(db)
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()

    script = _WRITER % os.path.join(ROOT, "src")
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, tag],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_child_env(db),
        )
        for tag in ("PASS_1_MORNING", "PASS_2_EVENING")
    ]
    results = [(p.wait(timeout=120), *p.communicate()) for p in procs]

    for code, _out, err in results:
        assert code == 0, err
        assert "locked" not in err.lower(), err
    rows = ldb.history_rows(db)
    assert len(rows) == 24, f"expected both writers' rows, got {len(rows)}"
    passes = {r["execution_pass"] for r in rows}
    assert passes == {"PASS_1_MORNING", "PASS_2_EVENING"}


def test_window_bounds_handles_both_wrap_cases():
    day = datetime.date(2026, 11, 13)

    start, end = lpc.window_bounds(day, 23, 24, tz=LONDON)
    assert (start.day, start.hour) == (13, 23)
    assert (end.day, end.hour) == (14, 0), "end_hour 24 means midnight the next day"
    assert (end - start) == datetime.timedelta(hours=1)

    start, end = lpc.window_bounds(day, 23, 2, tz=LONDON)  # crosses midnight
    assert end.day == 14 and end.hour == 2
    assert (end - start) == datetime.timedelta(hours=3)

    start, end = lpc.window_bounds(day, 0, 1, tz=LONDON)
    assert (end - start) == datetime.timedelta(hours=1)


def test_the_24_hour_windows_cover_a_dst_day_in_absolute_time():
    """London 2026: 29 March is 23 h, 25 October is 25 h. Per-hour windows must follow.

    Measured in UTC, because subtracting two datetimes that share a ZoneInfo uses wall-clock
    arithmetic and would report 24 h for both. This is the property the load profile relies on:
    the nonexistent hour on the spring day is zero-width, the repeated hour on the autumn day
    is one window covering both passes.
    """
    utc = datetime.UTC

    def day_in_utc(date):
        total = datetime.timedelta(0)
        widths = []
        for hour in range(24):
            start, end = lpc.window_bounds(date, hour, hour + 1, tz=LONDON)
            width = end.astimezone(utc) - start.astimezone(utc)
            widths.append(width)
            total += width
        return total, widths

    total, widths = day_in_utc(datetime.date(2026, 3, 29))
    assert total == datetime.timedelta(hours=23)
    assert widths[1] == datetime.timedelta(0), "01:00 does not exist on the spring changeover"

    total, widths = day_in_utc(datetime.date(2026, 10, 25))
    assert total == datetime.timedelta(hours=25)
    assert widths[1] == datetime.timedelta(hours=2), "01:00 happens twice on the autumn changeover"

    total, widths = day_in_utc(datetime.date(2026, 11, 13))
    assert total == datetime.timedelta(hours=24)
    assert all(w == datetime.timedelta(hours=1) for w in widths)


def test_integrate_kwh_holds_the_last_value_and_reports_gaps():
    """Samples must already be inside the window; callers filter before calling."""
    start = datetime.datetime(2026, 11, 13, 12, 0, tzinfo=datetime.UTC)
    end = start + datetime.timedelta(hours=1)

    assert lpc.integrate_kwh([], start, end) == (0.0, 3600.0)

    flat = [(start, 1000.0), (start + datetime.timedelta(minutes=30), 1000.0)]
    kwh, held = lpc.integrate_kwh(flat, start, end)
    assert kwh == pytest.approx(1.0, abs=0.001), "1 kW held for the whole hour is 1 kWh"
    assert held == 3600.0, "holds longer than MAX_SAMPLE_GAP_S are flagged for audit"

    # Sampled every five minutes nothing is held by assumption, and the energy is the same
    dense = [(start + datetime.timedelta(minutes=m), 1000.0) for m in range(0, 60, 5)]
    kwh, held = lpc.integrate_kwh(dense, start, end)
    assert kwh == pytest.approx(1.0, abs=0.01)
    assert held == 0.0, "a five-minute spacing is below the audit threshold"

    # A long hold inside the window is carried forward, and the gap is reported for audit
    held_long = [(start, 500.0), (start + datetime.timedelta(minutes=59), 0.0)]
    kwh, held = lpc.integrate_kwh(held_long, start, end)
    assert kwh == pytest.approx(0.492, abs=0.01)
    assert held == 3540.0, "the 59-minute stretch is held by assumption and must be reported"

    # An empty window reports the whole span as held, which is how a dead sensor shows up
    kwh, held = lpc.integrate_kwh([], start, start + datetime.timedelta(minutes=10))
    assert (kwh, held) == (0.0, 600.0)


def test_window_bounds_defaults_to_europe_london():
    """window_bounds with tz=None must resolve Europe/London, not host offset."""
    bst_start, bst_end = lpc.window_bounds(datetime.date(2026, 7, 15), 16, 19)
    assert bst_start.tzinfo == LONDON
    assert bst_end.tzinfo == LONDON
    assert bst_start.utcoffset() == datetime.timedelta(hours=1)
    assert bst_start.astimezone(datetime.UTC) == datetime.datetime(2026, 7, 15, 15, 0, tzinfo=datetime.UTC)
    assert bst_end.astimezone(datetime.UTC) == datetime.datetime(2026, 7, 15, 18, 0, tzinfo=datetime.UTC)

    gmt_start, gmt_end = lpc.window_bounds(datetime.date(2026, 11, 15), 16, 19)
    assert gmt_start.tzinfo == LONDON
    assert gmt_start.utcoffset() == datetime.timedelta(0)


@pytest.mark.parametrize(
    ("day", "expected_hours"),
    [
        (datetime.date(2026, 3, 29), 23),  # spring-forward: 00:00->24:00 is 23h
        (datetime.date(2026, 10, 25), 25),  # fall-back: 00:00->24:00 is 25h
    ],
)
def test_integrate_kwh_uses_true_elapsed_seconds_across_london_dst(day, expected_hours):
    """PEP 495: subtracting two ZoneInfo datetimes gives 24h wall-clock; convert to UTC first."""
    start, end = lpc.window_bounds(day, 0, 24, tz=LONDON)
    expected_seconds = expected_hours * 3600.0

    # Empty series must report true 23h / 25h held duration.
    kwh, held = lpc.integrate_kwh([], start, end)
    assert kwh == 0.0
    assert held == expected_seconds

    # Constant 1 kW load with London-tz timestamps across the transition must integrate to 23 / 25 kWh.
    mid = datetime.datetime.combine(day, datetime.time(12, 0), tzinfo=LONDON)
    kwh, held = lpc.integrate_kwh([(start, 1000.0), (mid, 1000.0)], start, end)
    assert kwh == pytest.approx(float(expected_hours), abs=0.001)
    assert held == expected_seconds

    # Pre-start and post-end samples must clip cleanly to [start, end) across the DST transition.
    before = start - datetime.timedelta(hours=2)
    after = end + datetime.timedelta(hours=2)
    kwh_clip, held_clip = lpc.integrate_kwh([(before, 1000.0), (after, 0.0)], start, end)
    assert kwh_clip == pytest.approx(float(expected_hours), abs=0.001)
    assert held_clip == expected_seconds


def test_integrate_kwh_zero_width_spring_forward_hour_returns_zero():
    """On 2026-03-29, 01:00->02:00 London is zero elapsed seconds; pre/post samples yield (0.0, 0.0)."""
    start, end = lpc.window_bounds(datetime.date(2026, 3, 29), 1, 2, tz=LONDON)
    samples = [
        (datetime.datetime(2026, 3, 29, 0, 30, tzinfo=LONDON), 3000.0),
        (datetime.datetime(2026, 3, 29, 2, 30, tzinfo=LONDON), 0.0),
    ]
    assert lpc.integrate_kwh(samples, start, end) == (0.0, 0.0)


def test_every_declared_csv_width_describes_that_many_fields():
    widths = lpc.HISTORY_CSV_SCHEMA_VERSIONS
    assert len(widths) >= 3
    for width, (label, fields) in widths.items():
        assert label, f"width {width} has no schema label"
        assert len(fields) == width, f"{label} declares {len(fields)} fields for width {width}"
        assert len(set(fields)) == width, f"{label} repeats a column name"


def test_the_current_width_is_the_one_the_store_actually_has(tmp_path):
    db = str(tmp_path / "store.db")
    con = ldb.connect(db)
    try:
        ldb.ensure_schema(con)
        width = len([r for r in con.execute("pragma table_info(v_optimizer_history_csv)")])
    finally:
        con.close()
    label, fields = lpc.schema_for_width(width)
    assert label, f"the store's view is {width} columns and no schema version claims it"
    assert fields == lpc.HISTORY_CSV_FIELDS
