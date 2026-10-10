# LuxPower Inverter & Home Assistant Battery Optimizer

Automates morning off-peak battery grid charging and evening peak grid export for LuxPower Hybrid Inverters based on:
1. Hourly solar yield forecasts from Forecast.Solar.
2. Self-learning historical household load profiling from Home Assistant.
3. Inverter round-trip losses ($\eta_{RTL} \approx 86.5\%$) and economic arbitrage gates.
4. Digital Twin state tracking and live Home Assistant sensor updates.

---

## Features
- **Pass 1 Morning Optimization (`02:00 BST`):** Calculates overnight off-peak AC grid charging required to cover expected household consumption and reserve buffers.
- **Pass 2 Evening Optimization (`15:30 BST`):** Evaluates mid-afternoon battery state vs. remaining evening demand to determine profitable peak-rate grid export targets.
- **Digital Twin State Tracking:** Tracks virtual battery state (`.virtual_battery_state.json`) alongside physical inverter telemetry.
- **Home Assistant MQTT & REST Integration:** Automatically publishes sensor states and execution diagnostics to Home Assistant entities (`sensor.luxpower_optimizer_*`).
- **CSV Execution History:** Logs execution pass parameters, solar forecasts, target cutoff SoC, export targets, and estimated arbitrage savings.

---

## File Structure
- `luxpower_optimizer.py` — Core optimization engine.
- `luxpower_ha_sync.py` — Real-time telemetry sync service (runs every 2 minutes).
- `luxpower_watch.py` — Active event monitoring & watchdog script.
- `generate_solar_charts.py` — Dashboard visualizer generating HTML charts.
- `luxpower_sim_pass1.sh` / `luxpower_sim_pass2.sh` — Wrapper scripts for simulation cron jobs.

---

## Daily Schedule
| Time (BST) | Job / Script | Description |
| :--- | :--- | :--- |
| **Every 2 mins** | `luxpower_ha_sync.py` | Syncs LuxPower telemetry to Home Assistant |
| **02:00** | `luxpower_sim_pass1.sh` | Morning Pass 1 Simulation |
| **08:00** | `luxpower_post_analysis.py` | Morning Pass Post-Planning Analysis (v2.1) |
| **15:30** | `luxpower_sim_pass2.sh` | Evening Pass 2 Simulation |
| **22:30** | `luxpower_post_analysis.py` | Evening Pass Post-Planning Analysis (v2.1) |
