# 0005 — Option A Full Operating-Day Bill-Delta Cash Metric & Grading Cohorts

- **Status:** Accepted
- **Date:** 2026-12-20
- **Related Issue / PR:** #123 / PR #159

## Context

Prior to `#123` (grading ruleset v2), `trial_log.py` and `post_analysis.py` scored realised
cash strictly as peak-window export revenue minus off-peak grid import cost
(`actual_export * export_peak_p - offpeak_import * import_offpeak_p`). That model had
three structural limitations:

1. **Blind to avoided day and peak grid import:** Shifting cheap off-peak or midday solar
   energy to cover evening peak (`37.203 p/kWh`) or daytime (`26.645 p/kWh`) household load
   produced real bill savings even when peak export was `0 kWh`, yet the arbitrage-only
   formula reported `£0.00` or negative cash.
2. **Confounded overnight base-load with battery arbitrage:** All `02:00–05:00` grid import
   was debited against peak export even when much of it served normal overnight household
   consumption.
3. **PASS_2 DC-vs-AC efficiency mismatch:** `planner.plan_pass1()` passed grid-side AC charge
   (`required_grid_charge`) into `arbitrage_savings_gbp()`, while `planner.plan_pass2()`
   passed battery-side DC `exportable_kwh`, understating PASS_2 arbitrage value by
   `1 / ETA_CHARGE` (~6.4%).

## Decision

Adopt **Path 1 (Option A — full operating-day bill-delta against a solar-only counterfactual)**
together with PASS_2 DC/AC alignment, additive Schema v8, and `GRADING_VERSION = 3`:

1. **6-band Octopus Flux GSP `_H` (Southern England) schedule:** Store all six import and
   export bands (`import_offpeak_p`, `import_day_p`, `import_peak_p`, `export_offpeak_p`,
   `export_day_p`, `export_peak_p`) for both `PRE_OCT_19_2026` and `POST_OCT_19_2026` in
   `common.FLUX_SCHEDULE` and `planner.OCTOPUS_FLUX_SCHEDULE`, with matching runtime env
   overrides in `optimizer.get_live_tariffs()` and local-hour lookup `flux_rates_for_hour()`.
2. **Observed Option A counterfactual (`common.compute_operating_day_bill_delta()`):**
   Shared by `trial_log.py` and `post_analysis.py`. Steps across the true UTC span of the
   operating day (`02:00 D → 02:00 D+1`, handling 23h spring-forward and 25h fall-back UK
   DST transitions without double-counting or skipping hours) and computes:
   - `actual_bill_gbp` from observed grid import and export power,
   - `baseline_bill_gbp` from a no-battery / solar-only counterfactual (`max(0, load - solar)`
     imported, `max(0, solar - load)` exported each hour), and
   - `bill_delta_gbp = baseline_bill_gbp - actual_bill_gbp` (positive = savings), written to
     `actual_cash_gbp` (`trial_log`) and `realized_gbp` (`post_analysis`).
   Missing any of the four required energy series fails closed (`None`) rather than fabricating
   zero kWh.
3. **Planned apples-to-apples expectation (`planner.estimate_operating_day_bill()`):**
   `PASS_1_MORNING` simulates the same 24h operating day against the same solar-only
   counterfactual and emits `expected_bill_delta_gbp` on `record` (`optimizer_history`) and
   `plan`. `cash_err_gbp` and `realization_ratio` compare `bill_delta_gbp` against
   `expected_bill_delta_gbp`, staying `None` on pre-v8 history rows that lack
   `expected_bill_delta_gbp` (never mixing arbitrage expectations with full bill-delta
   actuals).
4. **PASS_2 DC/AC alignment:** `planner.plan_pass2()` passes `exportable_kwh / ETA_CHARGE`
   into `arbitrage_savings_gbp()`, placing PASS_1, PASS_2, and
   `trial_log.expected_arbitrage_cash_gbp()` on identical grid-side AC kWh units.
5. **Additive Schema v8 & `GRADING_VERSION = 3`:** `docs/db/schema_v8.sql` and idempotent
   `migrate_v8` add `expected_bill_delta_gbp` (`optimizer_history`) and
   `{expected_bill_delta_gbp, actual_bill_gbp, baseline_bill_gbp, bill_delta_gbp}`
   (`trial_log`, `post_analysis`) while keeping frozen published views `v_trial_csv`
   (26 columns) and `v_optimizer_history_csv` (21 columns) untouched and refreshing
   `v_trial_grading`. `GRADING_VERSION` bumps `2 → 3` so v1 and v2 rows remain quarantined
   from the Stage 1 exit gate cohort.

## Consequences

- **Positive:** Cash variance (`cash_err_gbp`) and `realization_ratio` are apples-to-apples
  across load shifting, solar self-consumption, and peak export arbitrage; `trial_log` and
  `post_analysis` share one DST-safe implementation; frozen CSV views and backward
  compatibility remain intact.
- **Negative / Trade-offs:** Carry-over battery SoC differences between `02:00 D` and
  `02:00 D+1` are not assigned a synthetic terminal credit on single days (they average out
  over multi-day windows, and both planned and actual models use the identical 24h boundary).
  Bumping `GRADING_VERSION` to `3` starts a fresh Stage 1 exit gate cohort.
- **Rollback / Reversal:** Restore the pre-v8 SQLite backup taken before `migrate`, revert
  commit `d73c1b7`, and restore the prior `tests/fixtures/planner_golden.json` checksum.

## Alternatives Considered

- **Path 2 (Dual columns keeping `actual_cash_gbp` as arbitrage minus night base-load):**
  Preserved legacy arbitrage semantics in `actual_cash_gbp` while storing Option A columns
  separately. Rejected because `actual_cash_gbp`, `cash_err_gbp`, and `realization_ratio`
  would continue to miss peak/daytime import avoidance — the primary economic driver of the
  battery policy.
