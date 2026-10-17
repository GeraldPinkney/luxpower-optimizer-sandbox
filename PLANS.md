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
| TO DO                             | IN PROGRESS                       | IN TESTING / VERIFICATION         | DONE                              |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
| [TASK-5] Post-Planning Analysis   | [TASK-29] Daily kanban review &   | [PRs #3-#8] open, awaiting owner  | [TASK-0] Initial Diagnostic       |
|     Script Implementation         |     performance triage (cron      |     review/merge                  | [TASK-1] Timestamped Backups      |
| [TASK-6] Scheduled Cron Jobs for  |     08:30, active from 17 Oct)    |                                   | [TASK-2] Real-Time Physical SoC & |
|     Post-Pass Review              |                                   |                                   |     Drift Calibration Loop        |
| [TASK-8] Automated WebDAV Chart   |                                   |                                   | [TASK-3] Date-Aware Tariff Engine |
|     Sync Hook                     |                                   |                                   | [TASK-4] Median Load Profiling &  |
| [TASK-14] Credential Relocation   |                                   |                                   |     Outlier Guard                 |
|     to env file                   |                                   |                                   | [TASK-7] Verification Suite &     |
| [TASK-15] Read-Only LuxPower      |                                   |                                   |     Rollback Safety Guard         |
|     Client + Fixtures             |                                   |                                   | [TASK-9] Architecture Review      |
| [TASK-16] Dry-Run Executor (plan  |                                   |                                   |     (readability review 17 Oct;   |
|     -> change set)                |                                   |                                   |     follow-up TASK-21-27)         |
| [TASK-17] Interlocks & Safety     |                                   |                                   | [TASK-10] Stage 0                 |
|     Rails                         |                                   |                                   |     Expectation-vs-Actual Trial   |
| [TASK-18] Snapshot, Auto-Revert & |                                   |                                   |     Harness (merged)              |
|     Rollback Drill                |                                   |                                   | [TASK-11] Stage 1 Twin Accuracy   |
| [TASK-19] Supervised First Live   |                                   |                                   |     (merged)                      |
|     Write                         |                                   |                                   | [TASK-12] Stage 2 Kanban Cards &  |
| [TASK-20] 7-Day Live Trial &      |                                   |                                   |     Secrets Audit                 |
|     Scored Comparison             |                                   |                                   | [TASK-13] Stage 2 Control Path:   |
| [TASK-21] R1 Polish Pass          |                                   |                                   |     cloud read verified, write    |
|     (imports, whitespace,         |                                   |                                   |     propagation proven 17 Oct     |
|     docstrings)                   |                                   |                                   |     (dongle fallback)             |
| [TASK-22] R2 Named Thresholds &   |                                   |                                   | [TASK-28] Write Allowlist: 3      |
|     Infeasibility Merge           |                                   |                                   |     settings approved & wired     |
| [TASK-23] R3 De-duplicate HA      |                                   |                                   |     (PRs #5, #8)                  |
|     Primitives                    |                                   |                                   |                                   |
| [TASK-24] R4 Decompose            |                                   |                                   |                                   |
|     run_optimization,             |                                   |                                   |                                   |
|     single-source schema          |                                   |                                   |                                   |
| [TASK-25] R5 Dashboard Template   |                                   |                                   |                                   |
|     Extraction                    |                                   |                                   |                                   |
| [TASK-26] R6 Nextcloud Report     |                                   |                                   |                                   |
|     Consolidation                 |                                   |                                   |                                   |
| [TASK-27] R7 Code-Version         |                                   |                                   |                                   |
|     Stamping in Artifacts         |                                   |                                   |                                   |
| [TASK-30] Forced-Discharge        |                                   |                                   |                                   |
|     Controller: sell peak surplus |                                   |                                   |                                   |
|     when it pays AND the reserve  |                                   |                                   |                                   |
|     covers demand to 02:00 above  |                                   |                                   |                                   |
|     the 20% floor; plus           |                                   |                                   |                                   |
|     attribution of the inverter's |                                   |                                   |                                   |
|     own 16:00-19:00 schedule      |                                   |                                   |                                   |
|     (approved 17 Oct; allowlist   |                                   |                                   |                                   |
|     wired in PR #8)               |                                   |                                   |                                   |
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

## Stage 2: Live Inverter Control (TASK-12 - TASK-20)

Full plan: `~/.hermes/plans/2026-10-17_033000-luxpower-optimizer-stage2-live-control.md`.
Approved 17 Oct 2026: read-only phases (S2.0-S2.6) may proceed in parallel with the Stage 1 gate;
write phases (S2.7-S2.8) are gated on `stage1_gate: 4/4`.

**Scope (updated 17 Oct, second extension):** execute `logs/luxpower_optimizer_plan.json` on the
inverter, changing **only** the six approved settings: `ac_charge_enable`, `ac_charge_window`,
`ac_charge_soc_limit`, `forced_discharge_enable` (`FUNC_FORCED_DISCHG_EN`),
`forced_discharge_soc_limit` (`HOLD_FORCED_DISCHG_SOC_LIMIT`) and `forced_discharge_window`
(reserved - the 16:00-19:00 window is not moved for now). The charge window was *already*
02:00-05:00, so enable+window alone would have changed nothing; the SOC limits are the levers that
actually modulate behaviour. Export power limits and the export window remain not approved.

**Forced-discharge controller (TASK-30, approved 17 Oct):** the optimiser may lower the inverter's
forced-discharge SOC limit - fixed at 70% since before the trial, which caps peak export at ~3.0 kWh
(16 Oct: 3.247 kWh actual vs 5.53 predicted) - to the computed reserve
`forced_discharge_reserve_soc` (in the plan artifact), or disable forced discharge entirely when
there is no surplus worth selling. The commanded limit may NEVER go below
`FORCED_DISCHARGE_MIN_SOC_PERCENT = 25.0` (trial floor 20% + 5-point forecast-error margin, agreed
17 Oct; REVIEW once the evening SoC error rate falls under the Stage 1 gate threshold). The
financial gate is computed per day: export only pays when export_price > offpeak_import /
roundtrip efficiency. Writes land behind the S2.4-S2.6 interlocks and stage1_gate 4/4, and nothing
arms while the owner is abroad. Safety floor 20% for the trial window; note the inverter's own
end-of-discharge floor is 10%, so nothing in hardware enforces 20%.

**Control path: DETERMINED - cloud WManage API** (TASK-13 closed 17 Oct). Evidence: reads verified
live (196 parameters via the cluster host `server.luxpowertek.com` after `needReloginCluster`), and a
write **propagation test** proved values reach the inverter: a 5-minute test window written into the
*spare* AC charge slot 1 moved 00:00->13:31-13:36 and was read back unchanged-in-intent, observed in
the app by the owner, then reverted and verified against the full 196-parameter snapshot. Slot 0 (the
live 02:00-05:00 schedule) was never written. Details and audit trail:
`docs/stage2-control-path.md` (PR #5), `logs/luxpower_write_audit.log`.

**The decisive finding: the write response flag is unreliable in both directions.** One write returned
`{"success": false, "msg": "DATAFRAME_TIMEOUT"}` and the value was applied anyway; and a malformed body
is "rejected as a no-op" per the reference client. Therefore the executor MUST write, read back,
compare, and retry-or-abort on mismatch - never trusting the response flag - and treat
`DATAFRAME_TIMEOUT` as "unknown state, must verify". Fallback path: local dongle TCP/8000 at
`192.168.178.59` (datalogSn `BA12232354`), only if the cloud path degrades.

Two register-read findings the plan did not anticipate: the inverter has **three** charge windows
(slots `_1`/`_2` unused - a spare slot can be used instead of overwriting the live schedule), and
`HOLD_AC_CHARGE_START_BATTERY_SOC` is outside the 0-127 read range, so it cannot be read back and
**must not be written** until it can.

**Mandatory safety mechanics for every write:** settings snapshot before the change; change set
checked against the allowlist in code; independent read-back after the change; auto-revert to the
snapshot if read-back disagrees, with both states recorded; kill switch
`/opt/data/scripts/.luxpower_execute_disabled` halts all writes; write-once-per-window idempotency;
no write below the 20% floor, outside 02:00-05:00, with a stale/infeasible plan, or while the Stage 1
gate is unmet.

**Secrets audit (TASK-12, 17 Oct):** the inverter account password appears as a **plaintext default
in two files** - `luxpower_watch.py` (lines 31-32) and `luxpower_ha_sync.py` (lines 22-23) - both
`os.environ.get("LUX_USER"/"LUX_PASS", "<literal>")`. TASK-14 relocates both to
`/opt/data/.luxpower.env` (mode 600) and removes the literals. Recommended: rotate the password
once relocated, since it has been in source. No other live secrets found outside env files;
`generate_solar_charts.py` and `nextcloud_calendar.py` load credentials from env files correctly.

## Refactoring Backlog (TASK-21 - TASK-27)

Source: `docs/refactoring-review.md` (PR #3) — an AST-metric review of the live revision with a manual
read of the largest units. Answers TASK-9; the work below is its implementation half.

**Hard rule for every step:** behaviour-preserving. The planner's golden output for a fixed input
(record + plan artifact) is captured before and must be reproduced byte-identically after, on top of
the four existing suites staying green. A step that cannot reproduce it does not merge.

| Card | Step | Content | Risk | Effort |
| :--- | :--- | :--- | :--- | :--- |
| TASK-21 | R1 | Unused imports, 59 whitespace-only blank lines, 83 long lines in library code, missing docstrings, one-name-per-concept | none | ~1h |
| TASK-22 | R2 | Name the safety-relevant literals (drift 5.0, charge step 0.1, default load 0.5, min exportable 0.5, spread 3.0, sim windows) and merge the two split infeasibility branches | low | ~1h |
| TASK-23 | R3 | Move `load_ha_env` / `update_ha_sensor` / `publish_mqtt_sensor` into `luxpower_common.py`, delete the duplicates in `luxpower_optimizer.py`, `luxpower_ha_sync.py`, `generate_solar_charts.py` | medium | ~1.5h |
| TASK-24 | R4 | Decompose `run_optimization` (235 lines, six jobs); single-source the record/plan/CSV schema so a missing key becomes a construction error | medium-high | ~3h |
| TASK-25 | R5 | Extract the 231-line dashboard HTML/CSS from `generate_html_dashboard` into a template | low | ~1.5h |
| TASK-26 | R6 | Consolidate the two Nextcloud log report generators | low | ~1.5h |
| TASK-27 | R7 | Stamp branch + short commit into the plan artifact, the history CSV and the trial log | low | ~0.5h |

**Ordering:** R2/R3/R4 touch the live planner. With the golden-output check in place they are safe
during the 17-23 Oct trial window, but the golden fixture must be captured from the *merged main*
revision first, so any divergence is attributable. R4 should land before TASK-16 (Stage 2 dry-run
executor), because the plan artifact schema is R4's output and Stage 2 consumes it.

**Housekeeping in the same pass (review section 3.6):** seven live scripts were untracked
(`container_update_check.py`, `github_device_auth_poll.py`, `ha.py`, `nextcloud_calendar.py`,
`nextcloud_log_review.py`, `sync_nextcloud_log.py`, `sync_nextcloud_log_loop.py`) — no history, no
diffs, invisible to review. Now tracked. `.gitignore` added for runtime artefacts (`logs/`,
`backups/`, `.virtual_battery_state.json`, `cache/`, `__pycache__/`) so `git status` is meaningful.

**Production incident that motivated R7 (17 Oct):** cron executes the *working tree*, not a commit.
A `git checkout -b <branch> main` silently reverted the live planner to the pre-Stage-1 version and
removed three files the 08:00 job needs. Detected on re-read, restored and verified byte-identical.
Fix: the main checkout now stays on `main`, all other branches are git worktrees, and R7 makes every
logged row name the code that produced it.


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
