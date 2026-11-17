"""Tests for the single 02:00-02:00 Europe/London operating-day rule (P-70)."""

from __future__ import annotations

import datetime
from zoneinfo import ZoneInfo

import pytest

from luxpower import common as lpc
from luxpower import db as ldb
from luxpower import stage2_interlocks as s2i

LONDON = ZoneInfo("Europe/London")
UTC = datetime.timezone.utc


@pytest.mark.parametrize(
    "instant_london, expected",
    [
        (datetime.datetime(2026, 11, 17, 0, 30, tzinfo=LONDON), datetime.date(2026, 11, 16)),
        (datetime.datetime(2026, 11, 17, 1, 30, tzinfo=LONDON), datetime.date(2026, 11, 16)),
        (datetime.datetime(2026, 11, 17, 1, 59, tzinfo=LONDON), datetime.date(2026, 11, 16)),
        (datetime.datetime(2026, 11, 17, 2, 0, tzinfo=LONDON), datetime.date(2026, 11, 17)),
        (datetime.datetime(2026, 11, 17, 2, 1, tzinfo=LONDON), datetime.date(2026, 11, 17)),
        (datetime.datetime(2026, 11, 17, 15, 30, tzinfo=LONDON), datetime.date(2026, 11, 17)),
        (datetime.datetime(2026, 11, 17, 23, 59, tzinfo=LONDON), datetime.date(2026, 11, 17)),
    ],
    ids=lambda v: v.strftime("%H:%M") if isinstance(v, datetime.datetime) else str(v),
)
def test_london_gmt_boundary_agrees_across_all_consumers(instant_london, expected):
    assert lpc.operating_day_for(instant_london) == expected
    assert ldb.operating_day(instant_london.isoformat()) == expected.isoformat()
    assert ldb.operating_day(instant_london) == expected.isoformat()
    assert s2i._operating_day_for(instant_london) == expected.isoformat()


@pytest.mark.parametrize(
    "instant, expected",
    [
        (datetime.datetime(2026, 7, 15, 1, 30, tzinfo=LONDON), datetime.date(2026, 7, 14)),
        (datetime.datetime(2026, 7, 15, 0, 30, tzinfo=UTC), datetime.date(2026, 7, 14)),
        (datetime.datetime(2026, 7, 15, 2, 30, tzinfo=LONDON), datetime.date(2026, 7, 15)),
        (datetime.datetime(2026, 7, 15, 1, 30, tzinfo=UTC), datetime.date(2026, 7, 15)),
    ],
)
def test_bst_boundary_converts_to_europe_london(instant, expected):
    assert lpc.operating_day_for(instant) == expected
    assert ldb.operating_day(instant.isoformat()) == expected.isoformat()
    assert s2i._operating_day_for(instant) == expected.isoformat()


def test_operating_day_for_naive_datetime_interprets_as_london():
    assert lpc.operating_day_for(datetime.datetime(2026, 7, 15, 1, 30)) == datetime.date(2026, 7, 14)
    assert lpc.operating_day_for(datetime.datetime(2026, 7, 15, 2, 30)) == datetime.date(2026, 7, 15)
    assert isinstance(lpc.operating_day_for(None), datetime.date)


@pytest.mark.parametrize(
    "instant",
    [
        datetime.datetime(2026, 11, 17, 1, 59, tzinfo=LONDON),
        datetime.datetime(2026, 11, 17, 2, 0, tzinfo=LONDON),
        datetime.datetime(2026, 7, 15, 0, 30, tzinfo=UTC),
        datetime.datetime(2026, 7, 15, 1, 30, tzinfo=UTC),
    ],
)
def test_default_operating_day_is_one_day_behind_operating_day_for(instant):
    assert lpc.default_operating_day(instant) == lpc.operating_day_for(instant) - datetime.timedelta(days=1)
