# LuxPower optimizer and Home Assistant monitoring

This repository plans battery charging and peak export for a LuxPower inverter,
compares plans with Home Assistant history, and monitors solar forecasts and trial
health. The two optimizer passes **produce plans and publish HA sensors; they do
not automatically write inverter settings**. A Stage 2 executor is not deployed.
Manual write-proof tools exist and can change settings: do not run them without
explicit owner approval, even during an outage. See [control-path evidence](docs/stage2-control-path.md).

## Operational status (snapshot: 19 Nov 2026)

The W000 battery BMS communication fault is still open: the portal reports it
as an active, unrecovered event, with the last recorded cycles on 11 Nov. The
HANCHU bank goes back as a whole unit under warranty; the installer is away
until 28 Nov and there is no booked date. Until it is replaced the system is
read-only - no Stage 2 executor is deployed and nothing here writes inverter
settings.

The SoC/voltage pair is not credible while the fault is live: SoC has read
20.0 % since the W000 event on 18 Nov 11:19 while the pack reports 52.4 V, so
treat every SoC-dependent number (planner, post-analysis, trial rows) as
suspect (P-63).

The read-only jobs are enabled and running: HA sync every 2 m, Pass 1 02:00,
Pass 2 15:30, trial log 08:00, and the hourly heartbeat, which resumed on
19 Nov 08:13. The active-event watcher stays disabled (owner decision,
11 Nov 18:15): the heartbeat notices a run that stops happening, not a new
portal event.

Check the job store and telemetry for live state rather than treating this
dated snapshot as one. [Outage lifecycle and restart blockers](docs/outage-lifecycle.md)
separates operator policy from the checks in code; P-62 and P-42 on the board
own the fault and the return-to-service runbook.

**Stage 1 gate:** advisory, not a control interlock. It accepts only rows
stamped with the current forecast-parser version
(`is_current_forecast_parser`), so the old v2-versus-v3 mismatch no longer
rejects a qualifying day; rows stamped v1 or blank still do not qualify. Its
verdict is an input to the 4/4 decision, never an authorisation for Stage 2.

## How the planner and measurements work

- Pass 1 calculates off-peak charging needs; Pass 2 estimates peak export and a
  reserve. The model uses a 20% policy floor and a **25% commanded
  forced-discharge minimum**. These are software policy, not proof of a hardware
  limit; the last recorded inverter discharge cut-off was 10% (17 Oct).
- The planner uses a 10.0 kWh battery-model constant. That is an assumption, not
  a measured usable capacity; the installer checklist records a 9.6 kWh nominal
  bank. Do not treat either as proof of the current replacement bank's capacity.
- Forecast.Solar returns multiple dates and configurations. Parser v3 filters
  timestamps to the requested local day, sums the configured east/west (EW)
  entries, multiplies by the configured fit, then caps each hourly bucket at the
  configured AC ceiling. At this snapshot the live configuration is ×1.25 and
  3,600 W; the overlapping south baseline is excluded, not added. The fit is an
  evidence-based forecast configuration, not a battery-capacity measurement.
- `logs/forecast_plane_groups.json` is **gitignored runtime configuration**.
  If it is missing, unreadable, or names no entries, the planner warns on
  stderr and uses the in-code `FORECAST_FALLBACK_GROUP` - the same two EW
  entries at `forecast_scale` 1.0 and the 3,600 W cap - and raises rather
  than forecasting if even that list is empty. It no longer sums every
  Forecast.Solar entry; that fallback caused the P-46 over-forecast (>2x on
  the measured day). A fresh worktree without its own
  `logs/forecast_plane_groups.json` therefore plans on EW x1.0, not the
  deployed fit, so its output is not comparable with a deployed run.
- Calibration uses current-parser rows only, excludes `NO_PASS1_ROW` and
  forecasts <=0.5 kWh, takes at most the latest 14 ratios, defaults to 1.0
  below three usable rows, and clamps the median to 0.6-1.8.
- Shadow scoring snapshots a solar forecast and later compares it with
  measured PV generation. It makes no inverter writes and no optimizer pass,
  and keeps its rows in the store of record (`forecast_live_shadow_capture`
  and `forecast_live_shadow_score` in `logs/luxpower.db`); the `logs/*.csv`
  names survive in the code only as table keys. Its `SHADOW` rows do not
  count as trial days and battery-dependent fields are blank. Per-plane
  probes record the same kind of evidence in `forecast_planes_capture` and
  `forecast_planes_scores`; neither is a control action.

## Engine policy and formulas

Moved here from PLANS.md on 12 Nov 2026 (TASK-59): the policy, the formulas and the
tariff numbers are properties of the engine, so they belong with the code rather than
in the project record.

### Priority hierarchy: spend before payout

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

### SoC drift calibration
- Update `PASS_2_EVENING` in `src/luxpower/optimizer.py` to compare `virtual_soc_1530` with live `sensor.luxpower_battery_soc`.
- If drift $> 5\%$, re-calculate available discharge energy based on physical reality, logging the calibration event.

### Tariff schedule and arbitrage economics
- Attempt fetching state from `sensor.octopus_import_tariff` and `sensor.octopus_export_tariff` or `sensor.luxpower_import_rate` via HA REST API.
- **Octopus Flux Tariff Schedule (Verified from PDF `price-change-summary.pdf`):**
  - **Until 18 Oct 2026:** Off-Peak Import = `14.608 p/kWh`, Peak Export = `29.005 p/kWh`, Peak Import = `34.076 p/kWh`.
  - **From 19 Oct 2026:** Off-Peak Import = `16.088 p/kWh`, Peak Export = `30.164 p/kWh`, Peak Import = `37.203 p/kWh`.
- **Arbitrage Economics Post-Oct 19:**
  - Net Arbitrage Profit: $(30.164 \text{ p/kWh} \cdot 0.865) - 16.088 \text{ p/kWh} = 10.00 \text{ p/kWh}$.
  - Peak Avoidance Value: $37.203 \text{ p/kWh} - 16.088 \text{ p/kWh} = 21.115 \text{ p/kWh}$.
- Fall back gracefully to `IMPORT_TARIFF_OFFPEAK_P = 16.09` and `EXPORT_TARIFF_PEAK_P = 30.16` if HA sensors are unavailable.

### Load profile
- `get_historical_load_profile()` integrates measured consumption for each
  hour of the last `days` days - time-weighted, so a two-minute kettle spike
  contributes its 0.05 kWh, not 3.0 kWh - and takes a recency-weighted blend
  of the `recent_days` median and the full-window median. One unusual day
  cannot skew it, and recent heating or EV shifts still move it.
- Samples above `MAX_PLAUSIBLE_LOAD_W` are dropped as sensor glitches;
  nothing else is discarded, because dropping real load biases the profile
  low. There is no separate transient-spike filter.

## Tests and rollback

Run the suite from a worktree under test, not the deployment checkout: a case
that resolves a state path at call time writes the live `.luxpower_*.json` (two of
the TASK-37 leaks were found that way), and the deployment tree is what cron
executes. pytest lives in its own venv on the same interpreter as cron (3.13.5):

```sh
/opt/data/venvs/luxpower-tests/bin/python -m pytest -q
/opt/data/venvs/luxpower-tests/bin/python tests/test_repo_boundary.py
```

The gate is `0 failed` and exactly one skip - the frozen-SoC check, parked
until the bank is replaced. A `liveseed` case going red is a finding, not
noise: check the store before assuming the code changed. `AGENTS.md` carries the
rest of the contract: the byte-identical planner fixture, an allowlist entry for
every tracked script, and no ResourceWarning leaks.

The deployment tree has no suite of its own. Its gate is cron plus the P-64
store check, run by hand from `/opt/data/scripts`:

```sh
/opt/data/venvs/luxpower-tests/bin/python bin/verify_daily_catchup.py
```

Rollback is git: revert the merge on `main` and fast-forward the deployment
checkout. Copying `optimizer.py` into `backups/` before a run is
belt-and-braces only; `backups/` keeps the pre-deploy tarballs.

The golden planner fixture must remain byte-identical for documentation-only or
behaviour-preserving work. `tests/test_repo_boundary.py` checks that each tracked
Python/shell script is reachable from cron or classified; untracked files are not
covered.

## Scheduled jobs

Every cron job that runs a script in this repository, with the schedule it is
registered under. The table is a contract, not a snapshot: `tests/test_readme_jobs.py`
fails if a job in `/opt/data/cron/jobs.json` runs a script here and is missing from
this table, or if a script named here does not exist. Enabled/paused state is
deliberately absent — it changes without a commit, so read it from the job store.

| Schedule | Script | Job |
|---|---|---|
| every 2m | `bin/ha_sync.py` | LuxPower HA Sync Service |
| every 2m | `bin/sync_nextcloud_log.py` | Nextcloud Log Sync for CrowdSec |
| every 15m | `kitchen_solar_publish.sh` | Kitchen panel solar page publish |
| every 15m | `kitchen_panel_watch.py` | Kitchen panel health watchdog (#11 K9) |
| every 30m | `container_log_watchdog.py` | Container log watchdog (P-53) |
| every 60m | `bin/watch.py` | LuxPower active-event alert |
| every 60m | `bin/trial_heartbeat.py` | LuxPower trial heartbeat |
| 00:10 daily | `forecast_plane_probe_daily.sh` | Forecast.Solar per-plane scoring (P-43) |
| 02:00 daily | `luxpower_sim_pass1.sh` | LuxPower Optimizer Simulation - Pass 1 |
| 04:00 daily | `backup_watchdog.py` | Backup watchdog |
| 06:00 daily | `container_update_check.py` | Container Update Watchdog |
| 08:00 daily | `luxpower_trial_log.sh` | LuxPower Optimizer Trial Log (Stage 0) |
| 09:00 daily | `bin/shadow_forecast.py` | LuxPower shadow forecast score |
| 09:20 daily | `forecast_daily_review.sh` | Forecast performance daily review (P-41) |
| 09:40 daily | `verify_daily_catchup_daily.sh` | LuxPower store freshness gate (P-64) |
| 15:30 daily | `luxpower_sim_pass2.sh` | LuxPower Optimizer Simulation - Pass 2 |
| 21:05 daily | `bin/charts.py` | Solar dashboard render + Nextcloud publish |
| 08:00 & 22:30 daily | `bin/post_analysis.py` | Post-pass expected vs. actual DB metrics, HA sensor & performance page |

Prompt jobs (the daily kanban review, the Nextcloud log reviews and the resume
reminders) carry no script and are not listed here.
Times are scheduler-local (Europe/London), so they shift between GMT and BST.

## Repository map

| Path | What lives there |
|---|---|
| `bin/` | thin entry points, cron and manual (`watch.py`, `ha_sync.py`, `optimizer.py`, `trial_log.py`, `trial_heartbeat.py`, `shadow_forecast.py`, `charts.py`, `solar_page.py`, `post_analysis.py`, `sync_nextcloud_log.py`, `verify_daily_catchup.py`, `forecast_plane_probe.py`, `forecast_daily_review.py`) |
| `src/luxpower/` | importable library package (`optimizer.py`, `common.py`, `db.py`, `trial_log.py`, `ha_sync.py`, `watch.py`, `trial_heartbeat.py`, `shadow_forecast.py`, `forecast_live_shadow.py`, `forecast_plane_probe.py`, `forecast_daily_review.py`, `charts.py`, `solar_page.py`, `post_analysis.py`, `verify_daily_catchup.py`, `ha.py`) |
| `*.sh` | cron shell wrappers calling `bin/optimizer.py`, `bin/trial_log.py`, `bin/forecast_plane_probe.py`, `bin/forecast_daily_review.py`, `bin/solar_page.py`, `bin/verify_daily_catchup.py` |
| `*_watchdog.py`, `container_update_check.py`, `github_device_auth_poll.py` | five-line `/opt/data/ops/` compatibility shims at repo root; `bin/sync_nextcloud_log.py` delegates to `/opt/data/nextcloud-tools/` |
| `tools/` | human-run write-path probes (`probe_write_path.py`, `test_write_propagation.py`, `test_forced_discharge_write.py`) |
| `tests/` | pytest suites (one file per module), fixtures and the golden planner fixture |
| `docs/` | design notes, dated code reviews (`docs/reviews/`), archived reviews and the DB schema |
| `logs/` | runtime store and logs (gitignored) |
| `backups/` | timestamped backups and pre-deploy tarballs (gitignored) |

The board of record is **GitHub Project #4 `OptimusPrime`** (owner `GeraldPinkney`) with its
issues in `GeraldPinkney/luxpower-optimizer` — card IDs are the `[TASK-n]`/`[P-n]` prefix of the
issue title. Nothing board-related lives in this repo. The former CSV board repository,
`GeraldPinkney/scripts-board`, was archived on 17 Nov 2026 and is read-only: do not add cards to
it, quote it as current, or reintroduce CSV board tooling here (TASK-59, board migration).

### The run log (TASK-32)

`logs/luxpower.log` — one JSON object per line, `ts` (UTC, `Z`) + `level` + `script` +
`event` + details — is the durable record of what each run did. It exists because cron
scripts are silent on success: the scheduler's execution row showed that the 2-minute sync
was running on 11 Nov, but nothing recorded the SoC/voltage it was publishing, so a healthy
sync and a run that had gone quiet looked the same from outside. `luxpower.common.log_event()`
appends it; writes take an `flock` on `luxpower.log.lock` and rotate at 5 MB keeping three
generations (`lib/logging`'s `RotatingFileHandler` can drop a line from a concurrent writer,
and the sync runs every two minutes as its own process).

It is a **mirror, never a substitute**: a diagnostic that prints to stderr still prints, so
alert bodies are unchanged, and nothing that is silent on success starts printing. Set
`LUXPOWER_LOG` to override the file, `LUXPOWER_DATA_DIR` to move the default, and
`LUXPOWER_LOG_LEVEL` (`DEBUG`/`INFO`/`WARNING`/`ERROR`, default `INFO`) to change the
threshold. Example:

```sh
jq -c 'select(.event=="sync_run") | {ts, soc, vbat, ok}' logs/luxpower.log | tail -5
jq -r 'select(.level!="INFO") | "\(.ts) \(.level) \(.script) \(.event)"' logs/luxpower.log | tail
```

## Repository and operations

- `src/luxpower/optimizer.py` — planner, forecast parser and policy constants.
- `src/luxpower/common.py` — shared history, tariff and schema helpers.
- `src/luxpower/trial_log.py` — trial measurement and advisory Stage 1 gate.
- `src/luxpower/trial_heartbeat.py` — once-per-condition alerts and recovery notices.
- `src/luxpower/shadow_forecast.py`, `src/luxpower/forecast_plane_probe.py` — solar-only evidence.
- `src/luxpower/ha_sync.py`, `src/luxpower/watch.py` — HA telemetry and event alerts.
- `tools/` — diagnostics and manual probes; some probes can write.
- `tests/` — pytest suites (one file per module) and the golden planner fixture.
- The board is **not here.** It is GitHub Project #4 `OptimusPrime` plus the issues in this
  repository. The CSV board repository, `GeraldPinkney/scripts-board`, was archived on
  17 Nov 2026 and is read-only; this repo keeps only the code the board talks about.
- [Script inventory](docs/script-inventory.md) — deployment boundary. Non-solar implementations
  and their tests live outside this repo: `/opt/data/ops/` (backup/container/GitHub tools) and
  `/opt/data/nextcloud-tools/` (Nextcloud tooling and the manual restore drill). The four five-line
  `*_watchdog.py` / `container_update_check.py` / `github_device_auth_poll.py` compatibility
  entry points, plus `sync_nextcloud_log.py`, only delegate there; no operational logic lives
  in those shims. Cron names and schedules are unchanged. The WhatsApp bridge is not this
  repo's: it is Hermes's own platform adapter, and Hermes resolves it to
  `/opt/data/scripts/whatsapp-bridge` (the `HERMES_HOME` mirror, because the install tree is
  read-only) — that directory is Hermes's, not a repo artefact, and deleting it only makes
  Hermes re-copy it. The stale duplicate at `/opt/data/whatsapp-bridge` was removed on
  12 Nov 2026; nothing read it.
- [Return-to-service runbook](docs/return-to-service.md) — what to do after the HANCHU
  whole-bank replacement, stage by stage, with the job order and the numbers that count
  as proof (P-42).
- [Historical refactoring review](docs/archive/refactoring-review-2026-11.md),
  [historical repo-structure review](docs/archive/repo-structure-review-2026-11.md),
  [historical installer handoff](docs/installer-battery-fault-checklist.md),
  and [dated code reviews](docs/reviews/README.md).

Cron executes the **working tree** at `/opt/data/scripts`, not an abstract commit.
Keep it on `main`; make changes in a separate worktree, test, use a PR, then
fast-forward the clean deployment checkout. Runtime logs are gitignored. Secrets
must not be versioned. The portal login lives in `/opt/data/.luxpower.env` (mode 600,
`LUX_USER` and `LUX_PASS`), read through `luxpower.common.load_portal_env()`; no script
carries a literal (TASK-36). A missing key fails the job with one line naming the file
rather than logging in with an empty password. The old literals remain in git history
by owner decision - rotation, not deletion, is what would retire them.

How each legacy suite became a pytest case, and the leaks that conversion
exposed, is recorded in
[docs/archive/test-conversion-history.md](docs/archive/test-conversion-history.md).
