# LuxPower Optimizer v2.1 Optimization & Post-Planning Analysis Plan

## Core Optimization Policy & Priority Hierarchy

The optimization engine prioritizes **Minimizing Grid Spend** above **Maximizing Export Payout**:

1. **Primary Constraint — Minimal Spend (Peak Import Avoidance & Self-Consumption):**
   - Reserve sufficient battery SoC ($E_{\text{reserve}}$) to cover 100% of projected household consumption ($L_h$) during peak and post-peak rate windows (16:00 to 02:00) plus a **20% safety reserve floor** ($E_{\text{min\_buffer}}$) agreed for the 17-23 Oct trial window (was 15%):
     $$E_{\text{reserve}} = \frac{\sum_{h=16}^{1} \max(0, L_h - S_h \cdot k_{\text{weather}})}{\eta_{\text{discharge}}} + E_{\text{min\_buffer}}$$
   - **Rule:** Never allow battery discharge for grid export if it reduces battery SoC below $E_{\text{reserve}}$, preventing costly peak rate grid imports.

2. **Secondary Constraint — Maximum Payout (Grid Export Arbitrage):**
   - Only export energy when genuine surplus exists ($E_{\text{battery}} > E_{\text{reserve}}$) AND export arbitrage is net profitable considering round-trip efficiency ($\eta_{\text{RTL}} = \eta_{\text{charge}} \times \eta_{\text{discharge}} \approx 86.5\%$):
     $$\text{Profitability Gate}: (T_{\text{export\_peak}} \cdot \eta_{\text{RTL}}) > T_{\text{import\_offpeak}}$$

3. **Hierarchy Principle:**
   - **Spend Minimization > Export Payout:** Avoiding peak import spend (saving ~35p–40p/kWh) yields higher net financial benefit than exporting battery energy for payout (25p/kWh) when accounting for round-trip efficiency losses.

## Kanban Board

```
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
|               TO DO               |            IN PROGRESS            |       IN TESTING / VERIFICATION   |               DONE                |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
| [TASK-5] Post-Planning Analysis   |                                   |                                   | [TASK-0] Initial Diagnostic       |
|          Script Implementation    |                                   |                                   | [TASK-1] Timestamped Backups      |
|                                   |                                   |                                   | [TASK-2] Real-Time Physical SoC   |
| [TASK-6] Scheduled Cron Jobs for  |                                   |                                   |          & Drift Calibration Loop |
|          Post-Pass Review         |                                   |                                   | [TASK-3] Date-Aware Tariff Engine |
|                                   |                                   |                                   | [TASK-4] Median Load Profiling    |
| [TASK-8] Automated WebDAV Chart   |                                   |                                   |          & Outlier Guard          |
|          Sync Hook                |                                   |                                   | [TASK-7] Verification Suite &     |
|                                   |                                   |                                   |          Rollback Safety Guard    |
| [TASK-9] Architecture Review &    |                                   | [TASK-11] Stage 1 Twin Accuracy   | [TASK-10] Stage 0 Expectation-vs- |
|          Refactoring Assessment   |                                   |           (forecast parser fix,   |           Actual Trial Harness    |
|                                   |                                   |           calibration, anchor,    |           (read-only, daily log)  |
|                                   |                                   |           plan artifact)          |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
```

## Detailed Implementation Breakdown

### Task 1: Timestamped Backup Creation
- Copy `/opt/data/scripts/luxpower_optimizer.py` to `/opt/data/scripts/backups/luxpower_optimizer.py.bak.$(date +%Y%m%dT%H%M%S)`.
- Ensure fallback restoration path is verified.

### Task 2: Real-Time Physical SoC & Drift Calibration Loop
- Update `PASS_2_EVENING` in `luxpower_optimizer.py` to compare `virtual_soc_1530` with live `sensor.luxpower_battery_soc`.
- If drift $> 5\%$, re-calculate available discharge energy based on physical reality, logging the calibration event.

### Task 3: Dynamic Tariff Ingestion
- Attempt fetching state from `sensor.octopus_import_tariff` and `sensor.octopus_export_tariff` or `sensor.luxpower_import_rate` via HA REST API.
- **Octopus Flux Tariff Schedule (Verified from PDF `price-change-summary.pdf`):**
  - **Until 18 Oct 2026:** Off-Peak Import = `14.608 p/kWh`, Peak Export = `29.005 p/kWh`, Peak Import = `34.076 p/kWh`.
  - **From 19 Oct 2026:** Off-Peak Import = `16.088 p/kWh`, Peak Export = `30.164 p/kWh`, Peak Import = `37.203 p/kWh`.
- **Arbitrage Economics Post-Oct 19:**
  - Net Arbitrage Profit: $(30.164 \text{ p/kWh} \cdot 0.865) - 16.088 \text{ p/kWh} = 10.00 \text{ p/kWh}$.
  - Peak Avoidance Value: $37.203 \text{ p/kWh} - 16.088 \text{ p/kWh} = 21.115 \text{ p/kWh}$.
- Fall back gracefully to `IMPORT_TARIFF_OFFPEAK_P = 16.09` and `EXPORT_TARIFF_PEAK_P = 30.16` if HA sensors are unavailable.

### Task 4: Robust Median Load Profiling
- Update `get_historical_load_profile()` to compute hourly **median** values instead of simple mean over rolling 7 days.
- Filter out isolated transient spikes ($>3.5\text{ kW}$ lasting $<15\text{ mins}$) to keep baseload estimation stable.

### Task 5: Post-Planning Analysis Script (`luxpower_post_analysis.py`)
- Create standalone script `/opt/data/scripts/luxpower_post_analysis.py`.
- Queries HA history over specified time window (e.g. 02:00–08:00 or 15:30–22:30).
- Calculates:
  - $\Delta \text{Solar} = \text{Forecast} - \text{Actual Yield}$ (kWh)
  - $\Delta \text{Load} = \text{Forecasted Baseload} - \text{Actual Consumption}$ (kWh)
  - $\Delta \text{SoC} = \text{Predicted SoC} - \text{Actual SoC}$ (%)
  - $\text{Monetary Realization Ratio} = \frac{\text{Actual Savings}}{\text{Predicted Savings}}$
- Logs metrics to `/opt/data/scripts/logs/luxpower_post_analysis.csv` and publishes summary to `sensor.luxpower_optimizer_performance`.

### Task 6: Scheduled Cron Jobs
- Schedule Morning Post-Pass Review: `0 8 * * *` (`luxpower_post_analysis.py --pass MORNING`).
- Schedule Evening Post-Pass Review: `30 22 * * *` (`luxpower_post_analysis.py --pass EVENING`).

### Task 8: Automated WebDAV Chart Sync Hook
- Add an automated post-run trigger in `luxpower_optimizer.py` to execute `/opt/hermes/.venv/bin/python3 /opt/data/scripts/generate_solar_charts.py` via non-blocking subprocess or module import upon completing `PASS_1_MORNING` or `PASS_2_EVENING`.
- **Timing / Justification:** Fits best into **Phase 3 (Post-Planning Analytics & Automation)**. Executing chart regeneration immediately after optimizer runs guarantees Nextcloud WebDAV dashboard stays synchronously updated with live model outputs.

### Task 9: Overall Architecture Review & Refactoring Assessment
- Perform an architectural review evaluating whether to refactor the codebase from root scripts into a structured Python package (`luxpower_optimizer/`).
- **Architectural Patterns & Techniques to Evaluate:**
  - **Modular Package Structure & Separation of Concerns:** Split monolithic scripts into distinct modules (`config`, `clients/ha`, `models/battery`, `simulators`, `exporters/webdav`, `cli`).
  - **Domain-Driven Design (DDD):** Separate core domain models (Battery State, Solar Forecast, Tariff Engine) from infrastructure adapters (HA REST API, Nextcloud WebDAV, SQLite/JSON history logs).
  - **Dependency Injection & Interface Abstraction:** Abstract live HA API and WebDAV calls behind protocol interfaces/abstract base classes to enable unit testing without live network services.
  - **Configuration Management:** Centralize config via `pydantic-settings` or `dataclass` loading from `.env` / environment variables.
  - **Telemetry & Unified Data Store:** Replace ad-hoc JSON files (`.virtual_battery_state.json`) and CSV appending with a unified SQLite database or structured data access layer.
- **Timing / Justification:** Fits best into **Phase 4 (Architectural Consolidation & Refactoring)** immediately following Phase 2 & Phase 3 feature additions to prevent compounding technical debt.

## Stage 0 / Stage 1: Trial Instrumentation & Twin Accuracy

### TASK-10 - Expectation-vs-Actual Trial Harness (Stage 0) - DONE
Read-only harness (`luxpower_optimizer_trial_log.py`, `luxpower_trial_log.sh`) logging one row per
operating day (02:00 -> 02:00): forecast vs actual solar, predicted vs actual SoC@15:30, peak-window
export, exported-energy leakage outside 16:00-19:00, evening SoC floor breach, expected vs realised
cash. Cron job `63a580a194b9` runs daily at 08:00 and prints a `stage1_gate: N/4 days` line.

### TASK-11 - Twin Forecast Accuracy (Stage 1) - IN VERIFICATION
Root cause of the 60-point afternoon SoC error: the forecast parser collapsed today's, tomorrow's
and a stalled config entry's stamps by hour-of-day with an *assignment*, so the last entry processed
overwrote the live one. The planner ran for days on a four-day-old 8.66 kWh curve. Fixes:

- Stamps filtered to the requested day; per-hour values accumulated, never overwritten.
- `wh_period` (integrated Wh) preferred over `watts`.
- Stalled entries reported in the plan artifact (`stale: true`) instead of silently contributing.
- Calibration factor learned from parser-v2 trial rows only, median, clamped [0.6, 1.8].
- Morning pass anchors on observed physical SoC in dry-run too, so drift measures forecast skill.
- Infeasible forecast fails loudly (`INFEASIBLE_FORECAST`, full-charge request) instead of idling.
- Load profile is now time-weighted energy, not the median of instantaneous power.
- Plan artifact `logs/luxpower_optimizer_plan.json` is the interface Stage 2 will execute.

**Gate to open the live window:** `stage1_gate: 4/4 days` within 5 SoC points (the 18-21 Oct block),
measured only on parser-v2 days. Backtest (`tests/backtest_twin_accuracy.py`): OLD MAE 61.3 pts vs
ORACLE 3.1 pts - structure sound, forecast data was the error.

## Testing & Rollback Plan

### Testing Plan
0. **Full suites (always the venv interpreter - system python3 lacks `websockets`):**
   `tests/test_luxpower_optimizer.py`, `tests/test_luxpower_optimizer_forecast.py`,
   `tests/test_luxpower_optimizer_trial_log.py`, `tests/backtest_twin_accuracy.py`
1. **Syntax & Imports:** `/opt/hermes/.venv/bin/python3 -m py_compile /opt/data/scripts/luxpower_optimizer.py`
2. **Dry Run Pass 1:** `/opt/hermes/.venv/bin/python3 /opt/data/scripts/luxpower_optimizer.py PASS_1_MORNING`
3. **Dry Run Pass 2:** `/opt/hermes/.venv/bin/python3 /opt/data/scripts/luxpower_optimizer.py PASS_2_EVENING`
4. **Analysis Script Probe:** `/opt/hermes/.venv/bin/python3 /opt/data/scripts/luxpower_post_analysis.py --window 6h`
5. **JSON & CSV Integrity:** Verify output formatting and sensor state updates in Home Assistant.

### Automated Rollback Strategy
- If any test exits with non-zero exit code or fails validation, automatically restore `/opt/data/scripts/luxpower_optimizer.py` from backup.
- Clean up any temporary files created during testing.

## Delivery Schedule & Release Roadmap

| Release / Phase | Feature Branch | Included Tasks | Target Delivery | Deliverable / Milestone | Status |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Phase 1: Safety & Calibration** | `feature/soc-calibration-and-backups` | **TASK-1** (Backups)<br>**TASK-2** (SoC Calibration)<br>**TASK-7** (Rollback Guard) | **Sat 10 Oct 2026**<br>*(Target: 18:00 BST)* | Physical SoC calibration loop & automated pre-run backup safety guards integrated into `luxpower_optimizer.py`. | **VERIFIED & COMPLETED** |
| **Phase 2: Dynamic Ingestion & Profiling** | `feature/tariff-and-median-load` | **TASK-3** (Date-Aware Tariff Engine)<br>**TASK-4** (Median Load Profiling) | **Sun 11 Oct 2026**<br>*(Target: 14:00 BST)* | Live Octopus Flux date-aware tariff schedule and 7-day rolling median load profiling with transient spike filtering. | **VERIFIED & COMPLETED** |
| **Phase 3: Post-Planning Analytics & Automation** | `feature/post-planning-analysis` | **TASK-5** (Post-Analysis Script)<br>**TASK-6** (Scheduled Cron Jobs)<br>**TASK-8** (WebDAV Chart Sync Hook) | **Mon 12 Oct 2026**<br>*(Target: 18:00 BST)* | Standalone `luxpower_post_analysis.py` performance tracker, automated morning/evening audit cron jobs, and post-run WebDAV chart sync trigger. | **PLANNED** |
| **Phase 4: Architectural Consolidation & Refactoring** | `refactor/architecture-review` | **TASK-9** (Architecture & Refactoring Review) | **Tue 13 Oct 2026**<br>*(Target: 18:00 BST)* | Formal architectural review document & refactoring roadmap (evaluating modular packaging, DDD adapters, dependency injection, and unified config/DB store). | **PLANNED** |
