# LuxPower Optimizer v2.1 Optimization & Post-Planning Analysis Plan

## Kanban Board

```
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
|               TO DO               |            IN PROGRESS            |       IN TESTING / VERIFICATION   |               DONE                |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
| [TASK-1] Create Timestamped       | [Awaiting Gerald's Approval]      |                                   | [TASK-0] Initial Diagnostic &     |
|          Backups                  |                                   |                                   |          Morning Simulation Run   |
|                                   |                                   |                                   |                                   |
| [TASK-2] Real-Time Physical SoC   |                                   |                                   |                                   |
|          & Drift Calibration Loop |                                   |                                   |                                   |
|                                   |                                   |                                   |                                   |
| [TASK-3] Dynamic HA Tariff        |                                   |                                   |                                   |
|          Ingestion                |                                   |                                   |                                   |
|                                   |                                   |                                   |                                   |
| [TASK-4] Median Load Profiling    |                                   |                                   |                                   |
|          & Outlier Guard          |                                   |                                   |                                   |
|                                   |                                   |                                   |                                   |
| [TASK-5] Post-Planning Analysis   |                                   |                                   |                                   |
|          Script Implementation    |                                   |                                   |                                   |
|                                   |                                   |                                   |                                   |
| [TASK-6] Scheduled Cron Jobs for  |                                   |                                   |                                   |
|          Post-Pass Review         |                                   |                                   |                                   |
|                                   |                                   |                                   |                                   |
| [TASK-7] Verification Suite &     |                                   |                                   |                                   |
|          Rollback Safety Guard    |                                   |                                   |                                   |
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
- Fall back gracefully to `IMPORT_TARIFF_OFFPEAK_P = 15.0` and `EXPORT_TARIFF_PEAK_P = 25.0` if unavailable or invalid.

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

## Testing & Rollback Plan

### Testing Plan
1. **Syntax & Imports:** `/opt/hermes/.venv/bin/python3 -m py_compile /opt/data/scripts/luxpower_optimizer.py`
2. **Dry Run Pass 1:** `/opt/hermes/.venv/bin/python3 /opt/data/scripts/luxpower_optimizer.py PASS_1_MORNING`
3. **Dry Run Pass 2:** `/opt/hermes/.venv/bin/python3 /opt/data/scripts/luxpower_optimizer.py PASS_2_EVENING`
4. **Analysis Script Probe:** `/opt/hermes/.venv/bin/python3 /opt/data/scripts/luxpower_post_analysis.py --window 6h`
5. **JSON & CSV Integrity:** Verify output formatting and sensor state updates in Home Assistant.

### Automated Rollback Strategy
- If any test exits with non-zero exit code or fails validation, automatically restore `/opt/data/scripts/luxpower_optimizer.py` from backup.
- Clean up any temporary files created during testing.

## Delivery Schedule & Release Roadmap

| Release / Phase | Feature Branch | Included Tasks | Target Delivery | Deliverable / Milestone |
| :--- | :--- | :--- | :--- | :--- |
| **Phase 1: Safety & Calibration** | `feature/soc-calibration-and-backups` | **TASK-1** (Backups)<br>**TASK-2** (SoC Calibration)<br>**TASK-7** (Rollback Guard) | **Sat 10 Oct 2026**<br>*(Target: 18:00 BST)* | Physical SoC calibration loop & automated pre-run backup safety guards integrated into `luxpower_optimizer.py`. |
| **Phase 2: Dynamic Ingestion & Profiling** | `feature/tariff-and-median-load` | **TASK-3** (Dynamic Tariff)<br>**TASK-4** (Median Load Profiling) | **Sun 11 Oct 2026**<br>*(Target: 14:00 BST)* | Live Octopus/LuxPower tariff rates and 7-day rolling median load profiling with transient spike filtering. |
| **Phase 3: Post-Planning Analytics & Automation** | `feature/post-planning-analysis` | **TASK-5** (Post-Analysis Script)<br>**TASK-6** (Scheduled Cron Jobs) | **Mon 12 Oct 2026**<br>*(Target: 18:00 BST)* | Standalone `luxpower_post_analysis.py` performance tracker and automated morning (08:00) / evening (22:30) audit cron jobs. |
