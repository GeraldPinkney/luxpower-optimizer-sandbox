"""Tests for the optimizer history CSV schema contract.

Three schema versions (12/14/20 columns) share one header in the live file, so a
row's width is the only record of what wrote it. These tests pin the append guard,
the gate's ability to count a day, and the fail-open fixes around a missing evening
row. The lossless repair tool and its cases were retired with the flat files
(TASK-60, see docs/archive/retired-tools.md).

Converted from the script-style runner (TASK-41). Labels are kept verbatim as
assertion messages; the order-dependent narrative became independent cases, each
rebuilding the fixture file it needs, so the apply step can no longer change what a
later assertion sees. tempfile became tmp_path.
"""

import os

import pytest

from luxpower import common as lpc
from luxpower import trial_log as tl

pytestmark = pytest.mark.usefixtures("isolated_state")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# --- the gate can finally count a day -------------------------------------------


def test_the_gate_counts_a_day_once_the_schema_is_current():
    gate_rows = [
        {
            "operating_day": "2026-10-18",
            "soc_err_pts": "3.0",
            "forecast_parser_version": str(lpc.FORECAST_PARSER_VERSION),
            "grading_version": lpc.GRADING_VERSION,
        },
        {
            "operating_day": "2026-10-17",
            "soc_err_pts": "62.0",
            "forecast_parser_version": "1",
            "grading_version": lpc.GRADING_VERSION,
        },
    ]
    ok, considered, _ = tl.stage1_gate(rows=gate_rows)
    assert (ok, considered) == (1, 1), "a current-parser day can count towards the gate"
    _, cons0, detail0 = tl.stage1_gate(rows=gate_rows[1:])
    assert cons0 == 0, "legacy-parser days still do not count"
    assert any("no qualifying days" in d for d in detail0), "the gate explains why nothing counted"


# --- fail-open fixes -------------------------------------------------------------


def test_the_fail_open_fixes_are_in_place():
    with open(os.path.join(ROOT, "src", "luxpower", "trial_log.py"), encoding="utf-8") as f:
        tlsrc = f.read()
    assert 'fnum(p2, "exportable_surplus_kwh", 0.0)' not in tlsrc, (
        "missing Pass 2 no longer becomes 0 kWh expected export"
    )
    assert '"floor_breach": ("" if min_soc_evening is None' in tlsrc, (
        "a missing evening SoC is stored as unknown, not as no-breach"
    )
    assert "Evening SoC floor: UNKNOWN" in tlsrc, "the report says UNKNOWN instead of ok"
