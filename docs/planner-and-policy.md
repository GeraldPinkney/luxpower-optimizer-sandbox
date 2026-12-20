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
  (`20.0%`). During active AC charging (`target_charge > 0`), off-peak `02:00`–`05:00`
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
  `is_arbitrage_profitable()` in both Pass 1 and Pass 2.
- **Pass 2 (`PASS_2_EVENING`, 15:30 local):** Validates that the morning twin
  (`virtual_soc_1530`) is present and stamped for the current operating day; if missing or
  stale, Pass 2 degrades safely (`DRY_RUN_DEGRADED_NO_TWIN` / `EXECUTED_DEGRADED_NO_TWIN`,
  `eval_soc = physical_soc`, `soc_drift_percent = None`, `expected_soc_1530 = None`,
  `feasible = False`) while still computing the evening reserve floor. Otherwise it
  compares `virtual_soc_1530` against the live physical SoC (`sensor.luxpower_battery_soc`),
  computes `feasible` from `16:00`–`02:00` net evening coverage above the `20%` buffer,
  emits `export_worthwhile` on the plan artifact, sizes advisory `export_target_watts`
  (capped at `INVERTER_MAX_POWER_W = 3000 W`), leaves `target_cutoff_soc = None` (so
  `sensor.luxpower_optimizer_target_soc` keeps its morning meaning all day), and records
  stateful floor-aware `virtual_soc_end_of_day` (clamped at physical `0.0%`).

## 2. Policy Constants & Hardware Assumptions

| Constant | Value | Meaning |
|---|---|---|
| `BATTERY_CAPACITY_KWH` | `10.0 kWh` | Usable battery capacity model constant (software assumption, not a measured bank capacity test). |
| `MIN_BUFFER_PERCENT` | `20.0%` | Minimum safety reserve floor (`2.0 kWh` in the 10.0 kWh model). |
| `FORCED_DISCHARGE_MIN_SOC_PERCENT` | `25.0%` | Commanded forced-discharge floor (`20%` safety floor + `5%` forecast-error margin). A future Stage 2 executor must refuse to command any discharge limit below this regardless of arithmetic. |
| `ETA_CHARGE` / `ETA_DISCHARGE` | `0.94` / `0.92` | One-way battery charge and discharge efficiencies (`ETA_RTL = 0.8648`). |
| `INVERTER_MAX_POWER_W` | `3000.0 W` | Maximum inverter charge/discharge power cap. |
| `DRIFT_THRESHOLD_PCT` | `5.0%` | Absolute 15:30 SoC drift threshold that triggers Pass 2 recalibration and aligns with the Stage 1 exit gate. |
| `MIN_EXPORTABLE_KWH` | `0.5 kWh` | Minimum surplus below which peak export is not attempted. |

Policy floors are software constraints, not proof of a hardware BMS cut-off or
replacement-bank usable capacity.

## 3. Priority Hierarchy: Spend Before Payout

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

   Both Pass 1 and Pass 2 price arbitrage via `arbitrage_savings_gbp()` using
   `ETA_RTL`; negative spreads are reported as real losses, never clamped to zero.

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

Active Octopus Flux rates are resolved deterministically by
`optimizer.get_live_tariffs()` → `planner.resolve_tariffs()` using:

1. **Date-tiered schedule (`OCTOPUS_FLUX_SCHEDULE`):** Selects the active tier in
   `src/luxpower/planner.py` (mirrored in `src/luxpower/common.py` for trial scoring
   and post-analysis) based on the operating date.
2. **Optional runtime environment overrides:** `IMPORT_TARIFF_OFFPEAK_P`,
   `EXPORT_TARIFF_PEAK_P`, and `IMPORT_TARIFF_PEAK_P` override the corresponding
   schedule fields (in `p/kWh`) when set in the process environment.

## 6. Solar Forecast Parsing, Fallback & Calibration

- **Parser versioning (`FORECAST_PARSER_VERSION = 3`):** Defined once in
  `src/luxpower/common.py` and re-exported by `src/luxpower/optimizer.py` so the
  planner, solar calibration, and Stage 1 exit gate always agree on which rows are
  comparable.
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
  `actual_solar_kwh / expected_solar_kwh` ratio over up to the latest
  `SOLAR_FACTOR_MAX_DAYS` (`14`) qualifying `trial_log` rows stamped with the current
  parser version, excluding `NO_PASS1_ROW`, `FAULTED` rows, and near-zero forecasts or
  actuals (`expected <= 0.5` or `actual <= 0.05`). Defaults to `1.0` below
  `SOLAR_FACTOR_MIN_DAYS` (`3`) usable days and clamps to `[0.6, 1.8]`.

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
