"""Tests for P-71 pure portal fault-window overlap logic."""

import datetime
from zoneinfo import ZoneInfo

import pytest

from luxpower import fault_window as fw
from luxpower import trial_heartbeat as hb

# Measured W000 portal records from the P-71 incident evidence.
PORTAL_RECORDS = [
    {
        "id": "71085187",
        "event": "W000",
        "status": "OPEN",
        "startTime": "2026-11-19 09:32:30",
        "renormalTime": "",
        "faultDuration": "_",
    },
    {
        "id": "71007422",
        "event": "W000",
        "status": "CLOSE",
        "startTime": "2026-11-18 11:19:59",
        "renormalTime": "2026-11-19 08:59:42",
        "faultDuration": "21.66",
    },
    {
        "id": "70471779",
        "event": "W000",
        "status": "CLOSE",
        "startTime": "2026-11-11 20:19:26",
        "renormalTime": "2026-11-18 10:50:07",
        "faultDuration": "158.51",
    },
    {
        "id": "70450983",
        "event": "W000",
        "status": "CLOSE",
        "startTime": "2026-11-11 13:19:14",
        "renormalTime": "2026-11-11 19:49:32",
        "faultDuration": "6.51",
    },
]


def test_known_fault_codes_shared_with_heartbeat():
    assert fw.KNOWN_FAULT_CODES == ("W000",)
    assert fw.FAULT_DAY_HOURS == 1.0
    assert hb.KNOWN_FAULT_CODES is fw.KNOWN_FAULT_CODES


def test_nov_18_overlap_is_faulted_with_both_event_ids():
    start = datetime.datetime(2026, 11, 18, 2, 0)
    end = datetime.datetime(2026, 11, 19, 2, 0)

    hours = fw.overlap_hours(PORTAL_RECORDS, start, end)
    faulted, note = fw.faulted_day(PORTAL_RECORDS, start, end)

    assert hours == pytest.approx(23.5022, abs=0.01)
    assert faulted is True
    assert note == "W000 23.5h in day (#70471779, #71007422)"


def test_nov_18_accepts_tz_aware_operating_day_bounds():
    london = ZoneInfo("Europe/London")
    start = datetime.datetime(2026, 11, 18, 2, 0, tzinfo=london)
    end = datetime.datetime(2026, 11, 19, 2, 0, tzinfo=london)

    faulted, note = fw.faulted_day(PORTAL_RECORDS, start, end)

    assert faulted is True
    assert note == "W000 23.5h in day (#70471779, #71007422)"


def test_open_event_ends_at_window_end():
    start = datetime.datetime(2026, 11, 19, 2, 0)
    end = datetime.datetime(2026, 11, 20, 2, 0)
    open_only = [
        {
            "id": "71085187",
            "event": "W000",
            "status": "OPEN",
            "startTime": "2026-11-19 09:32:30",
            "renormalTime": "_",
            "faultDuration": "_",
        }
    ]

    hours = fw.overlap_hours(open_only, start, end)
    faulted, note = fw.faulted_day(open_only, start, end)

    assert hours >= 14.5
    assert hours == pytest.approx(16.4583, abs=0.001)
    assert faulted is True
    assert note == "W000 16.5h in day (#71085187)"


def test_event_entirely_outside_window_gives_zero():
    start = datetime.datetime(2026, 11, 18, 2, 0)
    end = datetime.datetime(2026, 11, 19, 2, 0)
    outside = [PORTAL_RECORDS[3]]  # 70450983 on 2026-11-11

    assert fw.overlap_hours(outside, start, end) == 0.0
    assert fw.faulted_day(outside, start, end) == (False, "")


def test_unknown_code_is_ignored():
    start = datetime.datetime(2026, 11, 18, 2, 0)
    end = datetime.datetime(2026, 11, 19, 2, 0)
    events = [
        {
            "id": "99999999",
            "event": "W001",
            "status": "OPEN",
            "startTime": "2026-11-18 03:00:00",
            "renormalTime": "",
        }
    ]

    assert fw.overlap_hours(events, start, end) == 0.0
    assert fw.faulted_day(events, start, end) == (False, "")


def test_two_sub_hour_events_sum_past_threshold():
    start = datetime.datetime(2026, 11, 18, 2, 0)
    end = datetime.datetime(2026, 11, 19, 2, 0)
    events = [
        {
            "id": "1002",
            "event": "W000",
            "startTime": "2026-11-18 14:00:00",
            "renormalTime": "2026-11-18 14:36:00",
        },
        {
            "id": "1001",
            "event": "W000",
            "startTime": "2026-11-18 08:00:00",
            "renormalTime": "2026-11-18 08:36:00",
        },
    ]

    hours = fw.overlap_hours(events, start, end)
    faulted, note = fw.faulted_day(events, start, end)

    assert hours == pytest.approx(1.2, abs=1e-6)
    assert faulted is True
    assert note == "W000 1.2h in day (#1001, #1002)"


def test_sub_hour_blip_below_threshold_is_not_faulted():
    start = datetime.datetime(2026, 11, 18, 2, 0)
    end = datetime.datetime(2026, 11, 19, 2, 0)
    events = [
        {
            "id": "1003",
            "event": "W000",
            "startTime": "2026-11-18 10:00:00",
            "renormalTime": "2026-11-18 10:43:12",  # 0.72 h
        }
    ]

    assert fw.overlap_hours(events, start, end) == pytest.approx(0.72, abs=1e-4)
    assert fw.faulted_day(events, start, end) == (False, "")


def test_malformed_records_and_timestamps_skipped_without_raising():
    start = datetime.datetime(2026, 11, 18, 2, 0)
    end = datetime.datetime(2026, 11, 19, 2, 0)
    events = [
        None,
        "bad-entry",
        {"id": "bad1", "event": "W000", "startTime": "not-a-timestamp", "renormalTime": ""},
        {"id": "bad2", "event": "W000", "startTime": "2026-11-18 04:00:00", "renormalTime": "garbage"},
        {"id": "bad3", "event": "W000", "startTime": 12345, "renormalTime": ""},
        {"id": "good1", "event": "W000", "startTime": "2026-11-18 05:00:00", "renormalTime": "2026-11-18 06:30:00"},
    ]

    hours = fw.overlap_hours(events, start, end)
    faulted, note = fw.faulted_day(events, start, end)

    assert hours == pytest.approx(1.5, abs=1e-6)
    assert faulted is True
    assert note == "W000 1.5h in day (#good1)"


def test_fault_duration_agrees_with_computed_hours_for_closed_records():
    span_start = datetime.datetime(2026, 11, 1, 0, 0)
    span_end = datetime.datetime(2026, 11, 30, 0, 0)
    by_id = {rec["id"]: rec for rec in PORTAL_RECORDS}

    for eid, expected_duration in (("71007422", 21.66), ("70471779", 158.51)):
        rec = by_id[eid]
        computed = fw.overlap_hours([rec], span_start, span_end)
        assert round(computed, 2) == float(rec["faultDuration"]) == expected_duration


@pytest.mark.parametrize(
    ("day", "expected_hours"),
    [
        (datetime.date(2026, 3, 28), 23.0),  # 02:00 Mar 28 GMT -> 02:00 Mar 29 BST = 23h
        (datetime.date(2026, 10, 24), 25.0),  # 02:00 Oct 24 BST -> 02:00 Oct 25 GMT = 25h
    ],
)
@pytest.mark.parametrize("tz_aware", [True, False])
def test_overlap_hours_uses_true_elapsed_time_across_london_dst(day, expected_hours, tz_aware):
    """Operating day 02:00->02:00 is 23h on 2026-03-28 and 25h on 2026-10-24 in Europe/London."""
    tz = ZoneInfo("Europe/London") if tz_aware else None
    start = datetime.datetime.combine(day, datetime.time(2, 0), tzinfo=tz)
    end = datetime.datetime.combine(day + datetime.timedelta(days=1), datetime.time(2, 0), tzinfo=tz)
    open_event = [
        {
            "id": "dst1",
            "event": "W000",
            "status": "OPEN",
            "startTime": f"{day.isoformat()} 00:00:00",
            "renormalTime": "",
        }
    ]
    assert fw.overlap_hours(open_event, start, end) == pytest.approx(expected_hours, abs=1e-6)


def test_autumn_rollback_crossing_event_uses_fold1_for_renormal_time():
    """Naive portal event 01:50 (BST, fold=0) -> 01:10 (GMT, fold=1) on 2026-10-25 is 20 minutes."""
    london = ZoneInfo("Europe/London")
    start = datetime.datetime(2026, 10, 24, 2, 0, tzinfo=london)
    end = datetime.datetime(2026, 10, 25, 2, 0, tzinfo=london)
    events = [
        {
            "id": "fold1",
            "event": "W000",
            "startTime": "2026-10-25 01:50:00",
            "renormalTime": "2026-10-25 01:10:00",
        }
    ]
    assert fw.overlap_hours(events, start, end) == pytest.approx(20.0 / 60.0, abs=1e-6)


def test_naive_portal_timestamps_parse_as_london_even_with_utc_window():
    """During BST, naive portal '16:00-17:00' is 15:00-16:00 UTC even when bounds are UTC-aware."""
    start = datetime.datetime(2026, 7, 15, 15, 0, tzinfo=datetime.UTC)
    end = datetime.datetime(2026, 7, 15, 16, 0, tzinfo=datetime.UTC)
    events = [
        {
            "id": "bst1",
            "event": "W000",
            "startTime": "2026-07-15 16:00:00",
            "renormalTime": "2026-07-15 17:00:00",
        }
    ]
    assert fw.overlap_hours(events, start, end) == pytest.approx(1.0, abs=1e-6)


# --- Issue #105: merge overlapping fault intervals before summing ----------------


def test_overlapping_duplicate_faults_do_not_double_count_across_quarantine_threshold():
    """#105: two concurrent 40-min W000 records equal 40 min (0.67h), not 80 min (FAULTED)."""
    start = datetime.datetime(2026, 11, 15, 2, 0, tzinfo=ZoneInfo("Europe/London"))
    end = datetime.datetime(2026, 11, 16, 2, 0, tzinfo=ZoneInfo("Europe/London"))
    events = [
        {"id": "dup1", "event": "W000", "startTime": "2026-11-15 10:00:00", "renormalTime": "2026-11-15 10:40:00"},
        {"id": "dup2", "event": "W000", "startTime": "2026-11-15 10:00:00", "renormalTime": "2026-11-15 10:40:00"},
    ]
    assert fw.overlap_hours(events, start, end) == pytest.approx(40.0 / 60.0, abs=1e-6)
    assert fw.faulted_day(events, start, end) == (False, "")


def test_partial_nested_and_disjoint_overlaps_merge_accurately():
    """#105: partial overlaps, nested intervals, and disjoint intervals union cleanly."""
    start = datetime.datetime(2026, 11, 15, 2, 0, tzinfo=ZoneInfo("Europe/London"))
    end = datetime.datetime(2026, 11, 16, 2, 0, tzinfo=ZoneInfo("Europe/London"))

    # Partial overlap: 10:00-10:45 U 10:30-11:15 = 10:00-11:15 (1.25h -> faulted)
    partial = [
        {"id": "p2", "event": "W000", "startTime": "2026-11-15 10:30:00", "renormalTime": "2026-11-15 11:15:00"},
        {"id": "p1", "event": "W000", "startTime": "2026-11-15 10:00:00", "renormalTime": "2026-11-15 10:45:00"},
    ]
    assert fw.overlap_hours(partial, start, end) == pytest.approx(1.25, abs=1e-6)
    faulted, note = fw.faulted_day(partial, start, end)
    assert faulted is True
    assert "#p1, #p2" in note
    assert "1.2h" in note

    # Nested interval: 10:00-11:00 U 10:15-10:45 = 1.0h
    nested = [
        {"id": "outer", "event": "W000", "startTime": "2026-11-15 10:00:00", "renormalTime": "2026-11-15 11:00:00"},
        {"id": "inner", "event": "W000", "startTime": "2026-11-15 10:15:00", "renormalTime": "2026-11-15 10:45:00"},
    ]
    assert fw.overlap_hours(nested, start, end) == pytest.approx(1.0, abs=1e-6)

    # Touching + disjoint: [10:00, 10:30) U [10:30, 11:00) U [14:00, 14:30) = 1.5h
    touching = [
        {"id": "t1", "event": "W000", "startTime": "2026-11-15 10:00:00", "renormalTime": "2026-11-15 10:30:00"},
        {"id": "t2", "event": "W000", "startTime": "2026-11-15 10:30:00", "renormalTime": "2026-11-15 11:00:00"},
        {"id": "t3", "event": "W000", "startTime": "2026-11-15 14:00:00", "renormalTime": "2026-11-15 14:30:00"},
    ]
    assert fw.overlap_hours(touching, start, end) == pytest.approx(1.5, abs=1e-6)
