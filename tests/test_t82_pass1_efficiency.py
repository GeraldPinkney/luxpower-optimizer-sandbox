"""#234 gate: PASS_1's cash estimate must price export at the round-trip fraction.

Hermes-authored contract tests (written before the fix, must fail at 095fa18).

The defect: PASS_1 multiplied the peak-export/off-peak-import spread by the grid-charge
energy without `ETA_RTL`, while PASS_2 - in the same record, two hundred lines later -
applied it. Every `expected_gbp`, `cash_err_gbp` and `realization_ratio` therefore carried
a 37 % optimistic numerator on charge days.

The golden scenarios run the tariffs in force before the 19 Oct Flux change
(export 29.005 p, off-peak import 14.608 p = the 14.397 p spread recorded in the fixture).
These tests fail on the arithmetic, not on style: the shared helper has to exist, has to use
ETA_RTL, and the recorded fixture value has to match the corrected number.

The two fixture tests asserted the post-regeneration values while the fixture still held the
pre-fix ones; they were gated on LUX_GOLDEN_FIXED=1 for the implementation run and the gate is
now removed, so a reverted estimate fails them as well as the golden.
"""

import json
import os

import pytest

from luxpower import optimizer as lpo

FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "planner_golden.json")

# Tariffs the golden scenarios run on (pre 19 Oct 2026).
G_EXPORT_PEAK = 29.005
G_IMPORT_OFFPEAK = 14.608
G_SPREAD = G_EXPORT_PEAK - G_IMPORT_OFFPEAK  # 14.397 as recorded in the fixture
G_MARGIN = G_EXPORT_PEAK * 0.8648 - G_IMPORT_OFFPEAK  # 10.476 after ETA_RTL


def _fixture(name):
    with open(FIXTURE, encoding="utf-8") as fh:
        return json.load(fh)[name]


def test_helper_prices_export_at_round_trip_efficiency():
    """2.43 kWh at the pre-October spread is worth 0.25, not the 0.35 the naive spread gives."""
    naive = round(2.43 * G_SPREAD / 100.0, 2)
    corrected = lpo.arbitrage_savings_gbp(2.43, G_EXPORT_PEAK, G_IMPORT_OFFPEAK)

    assert pytest.approx(14.397, abs=0.001) == G_SPREAD, "the spread the fixture recorded"
    assert naive == 0.35, "the pre-fix arithmetic; the fixture holds exactly this"
    assert corrected == 0.25

    # 2 dp on a 0.25 figure loses up to 0.005 GBP = 0.2 p/kWh, so the tolerance is loose
    # on purpose: this asserts the margin is the ETA_RTL one, not the 14.4 p naive spread.
    per_kwh = corrected / 2.43 * 100.0
    assert per_kwh == pytest.approx(G_MARGIN, abs=0.25)
    assert per_kwh < naive / 2.43 * 100.0 - 2.0, "the correction must move the estimate down"


def test_helper_is_the_only_margin_definition():
    """PASS_1 and PASS_2 must not be able to disagree: one helper, both passes."""
    assert lpo.arbitrage_savings_gbp(5.63, G_EXPORT_PEAK, G_IMPORT_OFFPEAK) == 0.59, (
        "the figure PASS_2 already reported for 13 Oct"
    )

    from luxpower import planner

    with open(planner.__file__, encoding="utf-8") as fh:
        planner_source = fh.read()
    with open(lpo.__file__, encoding="utf-8") as fh:
        optimizer_source = fh.read()
    assert planner_source.count("arbitrage_savings_gbp(") >= 3, "helper definition plus two call sites"
    assert 'ctx["export_peak_p"] - ctx["import_offpeak_p"]' not in planner_source + optimizer_source, (
        "the uncorrected spread must not survive anywhere in the planner"
    )


def test_helper_goes_negative_when_efficiency_kills_the_spread():
    """No clamping: a spread that is negative after efficiency is a real, reportable loss."""
    assert lpo.arbitrage_savings_gbp(1.0, 16.0, G_IMPORT_OFFPEAK) < 0
    assert lpo.arbitrage_savings_gbp(0.0, G_EXPORT_PEAK, G_IMPORT_OFFPEAK) == 0.0


def test_helper_takes_its_prices_from_the_caller():
    """A tariff change must move the estimate: the helper holds no prices of its own."""
    pre_october = lpo.arbitrage_savings_gbp(2.0, G_EXPORT_PEAK, G_IMPORT_OFFPEAK)
    flux = lpo.arbitrage_savings_gbp(2.0, 30.164, 16.088)
    assert pre_october == 0.21
    assert flux == 0.20


def test_recorded_estimate_matches_the_corrected_factor_and_decisions_are_untouched():
    """The fixture value moves by 0.7275x; the charge decision that produced it does not.

    If someone "fixes" the estimate by shrinking the charge instead of correcting the
    price, `target_cutoff_soc` / `expected_soc_1530` / `exportable_surplus_kwh` move and
    this test fails - which is the functionality miss these tests exist to catch.
    """
    rec = _fixture("pass1_execute_typical")["record"]
    # 42 % -> 45.8 % at 0.94 charge efficiency = 0.376 kWh of battery = 0.4 kWh of off-peak
    # grid energy (#54/#101), in 0.1 kWh search steps. That is the charge the estimate is priced on.
    assert rec["anchor_soc"] == 42.0
    assert rec["target_cutoff_soc"] == 45.8
    assert lpo.arbitrage_savings_gbp(0.4, G_EXPORT_PEAK, G_IMPORT_OFFPEAK) == 0.04
    assert rec["estimated_savings_gbp"] == 0.04, "0.4 kWh off-peak charge priced at ETA_RTL"
    assert rec["exportable_surplus_kwh"] == 0.0, "PASS_1 never plans an export"


def test_infeasible_path_scales_the_same_factor():
    """The 100 %-forced path must move by the same ratio, not be exempted."""
    rec = _fixture("pass1_infeasible_low_solar")["record"]
    assert rec["estimated_savings_gbp"] == 0.87, "was 1.19 before #234"
