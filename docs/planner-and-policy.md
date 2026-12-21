# Planner Engine, Policy & Measurement Model

This document describes the evergreen planning physics, safety floors, tariff and
arbitrage rules, forecast parsing, load profiling, and shadow scoring implemented
by [`src/luxpower/planner.py`](../src/luxpower/planner.py) (pure deterministic math)
and orchestrated by [`src/luxpower/optimizer.py`](../src/luxpower/optimizer.py).

All constants named below live in `src/luxpower/planner.py` and are re-exported from
`src/luxpower/optimizer.py` for backward compatibility.

## 1. Two-Pass Operating Model

An operating day runs `02:00` → `02:00` `Europe/London` (`DAY_START_HOUR = 2`).
Both passes are read-only with respect to inverter settings: they produce a plan
artifact (`luxpower_optimizer_plan.json`), write an execution row and virtual twin
state to the SQLite store (`logs/luxpower.db`), and publish Home Assistant status
sensors.

- **Pass 1 (`PASS_1_MORNING`, 02:00 local):** Anchors on the observed physical SoC
  (`sensor.luxpower_battery_soc`), scans off-peak grid-charge targets in
  `CHARGE_SEARCH_STEP_KWH` (`0.1 kWh`) steps up to the inverter's AC window limit
  (`3 h × INVERTER_MAX_POWER_W = 9.0 kWh` AC) over the full `02:00`–`02:00` operating day
  to find the smallest charge that keeps battery energy above `MIN_BUFFER_PERCENT`
  (`20.0%`). The published inverter charge window starts at `02:05`
  (`AC_CHARGE_START_OFFSET_MINUTES = 5`, `#64`) so Pass 1 running at `02:00` sits outside
  the active AC-charge window and never triggers Stage 2 window-internal write blocks.
  During active AC charging (`target_charge > 0`), off-peak `02:00`–`05:00`
  house load is supplied via grid pass-through; when AC charging is disabled
  (`target_charge == 0`), the battery serves `02:00`–`05:00` load. Pass 1 then simulates
  the virtual battery trajectory to the `15:30` checkpoint (`expected_soc_1530`, from
  `05:00` when charging is enabled or `02:00` when disabled, integrating full hours
  `start_hour..14` plus half-weight hour `15` for `15:00`–`15:30`, clamping at the physical
  `0.0%` floor and recording any shortfall in `plan["deficit_kwh"]`). If no achievable target
  preserves the reserve floor through `02:00`, Pass 1 marks the plan infeasible
  (`INFEASIBLE_FORECAST` / `INFEASIBLE_FORECAST_DRY_RUN`): on low-solar days it requests
  a fail-safe `100.0%` charge (simulating from the achievable `9.0 kWh` AC cap), whereas
  on sunny days with an unavoidable post-saturation overnight shortfall it caps off-peak
  charging at the smallest target that eliminates avoidable morning deficits rather than
  importing redundant overnight grid energy. `arbitrage_viable` is computed via
  `is_arbitrage_profitable()` in both Pass 1 and Pass 2, and Pass 1 emits the day-ahead
  Option A `expected_bill_delta_gbp` on both `record` (`optimizer_history`) and `plan`.
- **Pass 2 (`PASS_2_EVENING`, 15:30 local):** Validates that the morning twin
  (`virtual_soc_1530`) is present and stamped for the current operating day; if missing or
  stale, Pass 2 degrades safely (`DRY_RUN_DEGRADED_NO_TWIN` / `EXECUTED_DEGRADED_NO_TWIN`,
  `eval_soc = physical_soc`, `soc_drift_percent = None`, `expected_soc_1530 = None`,
  `feasible = False`) while still computing the evening reserve floor. Otherwise it
  compares `virtual_soc_1530` against the live physical SoC (`sensor.luxpower_battery_soc`),
  computes `feasible` from `16:00`–`02:00` net evening coverage above the `20%` buffer,
  emits `export_worthwhile` on the plan artifact, sizes advisory `export_target_watts`
  (capped at `INVERTER_MAX_POWER_W = 3000 W`), aligns `estimated_savings_gbp` onto
  grid-side AC charge units (`exportable_kwh / ETA_CHARGE`), leaves `target_cutoff_soc = None`
  (so `sensor.luxpower_optimizer_target_soc` keeps its morning meaning all day), and records
  stateful floor-aware `virtual_soc_end_of_day` (clamped at physical `0.0%`).

## 2. Policy Constants & Hardware Assumptions

| Constant | Value | Meaning |
|---|---|---|
| `BATTERY_CAPACITY_KWH` | `10.0 kWh` | Usable battery capacity model constant (software assumption, not a measured bank capacity test). |
| `MIN_BUFFER_PERCENT` | `20.0%` | Minimum safety reserve floor (`2.0 kWh` in the 10.0 kWh model). |
| `FORCED_DISCHARGE_MIN_SOC_PERCENT` | `25.0%` | Commanded forced-discharge floor (`20%` safety floor + `5%` forecast-error margin). A future Stage 2 executor must refuse to command any discharge limit below this regardless of arithmetic. |
| `ETA_CHARGE` / `ETA_DISCHARGE` | `0.94` / `0.92` | One-way battery charge and discharge efficiencies (`ETA_RTL = 0.8648`). |
| `INVERTER_MAX_POWER_W` | `3000.0 W` | Maximum inverter charge/discharge power cap. |
| `AC_CHARGE_START_OFFSET_MINUTES` | `5` (`02:05`) | Off-peak AC charge start offset (`charge_window.start = "02:05"`, `#64`) so Pass 1 at `02:00` sits outside the active charge window for Stage 2 interlocks. |
| `DRIFT_THRESHOLD_PCT` | `5.0%` | Absolute 15:30 SoC drift threshold that triggers Pass 2 recalibration and aligns with the Stage 1 exit gate. |
| `MIN_EXPORTABLE_KWH` | `0.5 kWh` | Minimum surplus below which peak export is not attempted. |

Policy floors are software constraints, not proof of a hardware BMS cut-off or
replacement-bank usable capacity.

## 3. Priority Hierarchy & Cash Metrics: Spend Before Payout

The planning engine prioritizes **minimizing peak grid import spend** above
**maximizing peak export payout**:

1. **Primary Constraint — Peak Import Avoidance & Self-Consumption:**
   Reserve enough battery energy ($E_{\text{reserve}}$) to cover projected net
   household load ($L_h$) across the evening peak and post-peak window (`16:00` → `02:00`)
   accounting for discharge efficiency, plus the safety floor ($E_{\text{min\_buffer}}$):

   $$E_{\text{reserve}} = \frac{\sum_{h \in [16..23, 0, 1]} \max(0, L_h - S_h \cdot k_{\text{cal}})}{\eta_{\text{discharge}}} + E_{\text{min\_buffer}}$$

   Forced-discharge export must never drive battery SoC below the evening reserve floor
   (`forced_discharge_reserve_soc()`, clamped to `[FORCED_DISCHARGE_MIN_SOC_PERCENT, 100.0]`).

2. **Secondary Constraint — Net-Profitable Export Arbitrage:**
   Export surplus only when available energy exceeds `MIN_EXPORTABLE_KWH` **and** peak
   export net of round-trip losses beats off-peak import:

   $$(T_{\text{export\_peak}} \cdot \eta_{\text{RTL}}) > T_{\text{import\_offpeak}}$$

   Both Pass 1 (`required_grid_charge`) and Pass 2 (`exportable_kwh / ETA_CHARGE`)
   price arbitrage via `arbitrage_savings_gbp()` in grid-side AC kWh using `ETA_RTL`;
   negative spreads are reported as real losses, never clamped to zero.

3. **Option A Full Operating-Day Bill-Delta Cash Metric (`#123`, Schema v8, [ADR-0005](adr/0005-option-a-bill-delta-and-grading-cohorts.md)):**
   Grading (`trial_log.py` and `post_analysis.py`) evaluates realised financial performance
   over the full operating day (`02:00 D` → `02:00 D+1`, stepped in 1-hour UTC intervals
   mapped to `Europe/London` local hours so 23h spring-forward and 25h fall-back DST days
   are exact) via `common.compute_operating_day_bill_delta()`:
   - **`actual_bill_gbp`:** Observed net grid bill $\sum_h (\text{imp}_h \cdot T_{\text{imp},h} - \text{exp}_h \cdot T_{\text{exp},h}) / 100$.
   - **`baseline_bill_gbp`:** "No-battery / solar-only" counterfactual where each hour imports $\max(0, L_h - S_h)$ and exports $\max(0, S_h - L_h)$ at that hour's Flux band.
   - **`bill_delta_gbp`:** `baseline_bill_gbp - actual_bill_gbp` (positive = savings), written to `actual_cash_gbp` (`trial_log`) and `realized_gbp` (`post_analysis`).
   - **`expected_bill_delta_gbp`:** Day-ahead expectation computed on the identical 24h solar-only counterfactual by `planner.estimate_operating_day_bill()` in `PASS_1_MORNING` (stored on `optimizer_history`, `trial_log`, and `post_analysis`).
   - **Apples-to-apples variance & fail-closed nulls:** `cash_err_gbp = bill_delta_gbp - expected_bill_delta_gbp` and `realization_ratio = bill_delta_gbp / expected_bill_delta_gbp`. If any of the 4 energy series (`SOLAR`, `CONSUMPTION`, `IMPORT`, `EXPORT`) is empty, `bill_delta_gbp` is `None`; for pre-v8 history rows lacking `expected_bill_delta_gbp`, `cash_err_gbp` and `realization_ratio` remain `None` rather than mixing arbitrage-only expectations with full bill-delta actuals.

## 4. Pass 2 SoC Drift Calibration

In `PASS_2_EVENING` (`planner.plan_pass2()` / `optimizer._run_pass2()`):

- The planner compares the morning twin's `virtual_soc_1530` against the observed live
  `sensor.luxpower_battery_soc` reading (`drift_percent = round(abs(physical_soc - virtual_soc_1530), 1)`).
- When `drift_percent > DRIFT_THRESHOLD_PCT` (`5.0%`), `calibration_event` is set to
  `True`, Pass 2 emits a `CALIBRATION LOOP TRIGGERED` warning to `stderr`, and
  evening export/reserve sizing evaluates from `physical_soc` rather than the drifted
  virtual SoC.
- When drift is within `5.0%`, dry-run mode evaluates from `virtual_soc_1530` while
  live mode evaluates from `physical_soc`.

## 5. Tariffs & Environment Overrides

Active 6-band Octopus Flux rates (GSP `_H` Southern England, inc. VAT, verified via the
Octopus Energy public API `FLUX-IMPORT-23-02-14` & `FLUX-EXPORT-23-02-14`) are resolved
deterministically by `optimizer.get_live_tariffs()` → `planner.resolve_tariffs()` and
mapped per local hour via `flux_rates_for_hour()`:

1. **Date-tiered 6-band schedule (`OCTOPUS_FLUX_SCHEDULE` / `common.FLUX_SCHEDULE`):**
   Selects `PRE_OCT_19_2026` or `POST_OCT_19_2026` based on `TARIFF_TRANSITION_DATE`
   (`2026-10-19`):

   | Band (local `Europe/London`) | `PRE_OCT_19_2026` (p/kWh) | `POST_OCT_19_2026` (p/kWh) |
   |---|---|---|
   | Import off-peak (`02:00–05:00`) | `14.608` | `16.088` |
   | Import day (`05:00–16:00`, `19:00–02:00`) | `24.337` | `26.645` |
   | Import peak (`16:00–19:00`) | `34.076` | `37.203` |
   | Export off-peak (`02:00–05:00`) | `4.744` | `4.696` |
   | Export day (`05:00–16:00`, `19:00–02:00`) | `10.078` | `11.060` |
   | Export peak (`16:00–19:00`) | `29.005` | `30.164` |

2. **Optional runtime environment overrides (in `p/kWh`):** `IMPORT_TARIFF_OFFPEAK_P`,
   `IMPORT_TARIFF_DAY_P`, `IMPORT_TARIFF_PEAK_P`, `EXPORT_TARIFF_OFFPEAK_P`,
   `EXPORT_TARIFF_DAY_P`, and `EXPORT_TARIFF_PEAK_P` override the corresponding
   schedule fields when set in the process environment.

## 6. Solar Forecast Parsing, Fallback, Calibration & Grading Cohorts

- **Parser & grading versioning (`FORECAST_PARSER_VERSION = 3`, `GRADING_VERSION = 3`):**
  Defined once in `src/luxpower/common.py` (with `is_current_forecast_parser()` and
  `is_current_grading_version()`) and re-exported by `src/luxpower/optimizer.py` so the
  planner, solar calibration, preflight, and Stage 1 exit gate always agree on which rows
  belong to the current cohort without mixing pre-v7 (`v1`), arbitrage-only (`v2`), and
  Option A bill-delta (`v3`) trial rows.
- **Per-plane EW filtering (`parse_forecast_entries()`):** Forecast.Solar returns
  multiple dates and Home Assistant config entries. Parser v3 filters stamps to the
  requested local day, prefers integrated `wh_period` over `watts` (deriving `dt_hours`
  from consecutive sorted same-day timestamps when falling back to `watts`), sums only
  the configured east/west (`EW`) plane-group entries (excluding overlapping legacy
  single-plane entries), multiplies by the group's `forecast_scale`, caps each hour
  at `cap_w / 1000`, and rounds to 3 dp.
- **Runtime config vs. fail-closed code fallback:** Tuned per-plane entries and fit
  parameters live in gitignored `logs/forecast_plane_groups.json` (or
  `/config/forecast_plane_groups.json` in Docker). If that file is missing, unreadable,
  or lacks the `EW` group, `load_forecast_group()` warns on `stderr` and narrows to
  the conservative in-code `FORECAST_FALLBACK_GROUP` (`EW` entries at scale `1.0` and
  physical AC ceiling) rather than summing every entry. If even the in-code fallback
  is empty, it raises `ForecastGroupConfigError`. See
  [ADR-0002](adr/0002-fail-closed-ew-forecast-fallback.md).
- **Rolling solar calibration (`solar_calibration_factor()`):** Computes the median
  `actual_solar_kwh / expected_solar_raw_kwh` ratio (regressing against the raw
  uncalibrated forecast, with pre-v7 rows dividing out their prior
  `solar_calibration_factor` so feedback converges to true bias $r$ rather than
  $\sqrt{r}$, `#55`) over up to the latest `SOLAR_FACTOR_MAX_DAYS` (`14`) qualifying
  `trial_log` rows stamped with the current parser version, excluding `NO_PASS1_ROW`,
  `FAULTED` rows, and near-zero forecasts or actuals (`expected <= 0.5` or
  `actual <= 0.05`). Defaults to `1.0` below `SOLAR_FACTOR_MIN_DAYS` (`3`) usable days
  and clamps to `[0.6, 1.8]`.

## 7. Historical Load Profiling

`optimizer.get_historical_load_profile()` integrates measured consumption power
(`sensor.luxpower_home_consumption`) per hour across the last `days` (default `28`)
using zero-order-hold time-weighted integration (`common.integrate_kwh()`), so a short
high-power appliance spike contributes its true kWh rather than its peak watts.

- Each hour blends the `recent_days` (default `7`) median (`0.60` weight) with the
  full-window baseline median (`0.40` weight), falling back per-hour to
  `DEFAULT_HOURLY_LOAD_KWH` when history is unavailable. With `return_detail=True`, it
  reports provenance (`"ha_history"`, `"ha_partial_default"`, or `"static_default"`),
  logs a `WARNING` event on fallback, and persists `load_profile_source` to both the plan
  artifact and `optimizer_history` (surfaced in `trial_log` notes).
- Readings above `MAX_PLAUSIBLE_LOAD_W` (`15,000 W`) are dropped as sensor glitches;
  no other filtering is applied so genuine high-load hours do not bias the profile low.

## 8. Shadow & Per-Plane Forecast Evidence

- **Live shadow scoring (`shadow_forecast.py` / `forecast_live_shadow.py`):** Captures
  solar forecasts and scores them against measured PV yield in
  `forecast_live_shadow_capture` and `forecast_live_shadow_score` inside
  `logs/luxpower.db`. Its `SHADOW` rows never count toward the Stage 1 trial gate and
  leave battery-dependent columns blank.
- **Per-plane probes (`forecast_plane_probe.py`):** Capture and score individual roof
  planes and candidate group scalings in `forecast_planes_capture` and
  `forecast_planes_scores` inside `logs/luxpower.db`. Neither job performs control
  writes.
