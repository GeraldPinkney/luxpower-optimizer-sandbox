# Return-to-service runbook after HANCHU whole-bank replacement (P-42)

This runbook takes the system from completed hardware replacement to the point
where the Stage 0/Stage 1 trial is accruing valid `MEASURED` operating days
again. It is strictly read-only with respect to inverter settings: no Stage 2
write executor is deployed (`README.md`, `docs/stage2-control-path.md`), and
nothing in this procedure authorises `--execute` writes.

Operator rules:
- Run all test suites in a git worktree, never in `/opt/data/scripts`
  (`README.md`).
- Never invent, backfill, or relabel a fault-period day as `MEASURED`
  (`docs/outage-lifecycle.md`).
- Never resume `luxpower_sim_pass1` (`bin/optimizer.py PASS_1_MORNING`),
  `luxpower_sim_pass2` (`bin/optimizer.py PASS_2_EVENING`), or
  `luxpower_trial_log` (`bin/trial_log.py`) on a closed portal alarm alone;
  24 hours of live SoC telemetry must pass first.
- Stop at the first failed check and follow that stage's failure or undo step.

---

## Stage 1: Physical and BMS wiring checks before power-up

Source facts: `docs/installer-battery-fault-checklist.md`. Only a qualified
installer may work on the electrical equipment.

### What you do

1. Confirm inverter and plant identity on the handover sheet: LuxPower LXP
   3.6K, serial `2232005016`, plant `23681`.
2. Record the replacement bank identity for `bank_epoch` tracking:
   `[confirm: replacement HANCHU bank model, module count, and nominal kWh/Ah
   capacity from the installer handover sheet]`.
   (Original bank was 3 x `HOME-ESS-LV-3.2K`, 9.6 kWh / 176 Ah nominal.)
3. Before power-up, verify the inverter-to-battery **CAN** cable runs from the
   inverter battery/CAN port to the **CAN port of the primary battery**, not an
   RS485 port and not a subordinate module. Reseat both RJ45 ends and inspect
   for pushed-back pins.
4. Verify the **RS485** inter-battery chain connects primary (master) through
   every subordinate module cleanly.
5. Verify DIP switches on every module before wake:
   - Primary (`01`): `6:ON`, `1-5:OFF` (factory default for LuxPower).
   - Subordinates: `#5` and `#6` `OFF`; binary address bits `#1`-`#4` set
     sequentially (unit `02` = `#1` ON; unit `03` = `#1`+`#2` ON).
   - `[confirm: replacement bank DIP switch settings if HANCHU changed address
     bits on the new modules or firmware]`.
6. Confirm the inverter lithium battery type setting has not been changed away
   from lithium (`[confirm: expected inverter lithium battery brand / type
   code for the replacement HANCHU bank; original snapshot used code 6]`).
7. Power on in documented order: primary module (`01`) first, then
   subordinates, using the documented 2-second press of the battery power
   switch where needed, then close breakers per installer procedure.

### What you must see

- Every battery module shows `RUN` green and `ALM` red off.
- No loose RJ45 latches, swapped CAN/RS485 leads, or duplicate DIP addresses.
- Inverter powers up with battery connected and no power-stage fault
  (`faultCode 0`).

### What to do if you do not see it

- If any module stays dark, try the documented 2-second long press on its
  power switch.
- If `ALM` is red on one module or the inverter stays in `W000` immediately
  after power-up, stop commissioning and have the installer re-check DIP
  addresses, CAN/RS485 pinout, and module health. Do not bypass lithium BMS
  mode or enable inverter battery calibration while `W000` is open.

### How to undo

- Never disconnect the battery, PV, or AC input under load.
- Power off in documented order: open AC and battery breakers first, then turn
  off the battery power switches (subordinates, then primary).
- Park all Stage 1/trial optimizer jobs as paused and leave the replacement
  case open with the installer.

---

## Stage 2: Portal proof (bank visible, capacity, W000 closed)

Source facts: `src/luxpower/watch.py`, `src/luxpower/ha_sync.py`,
`docs/installer-battery-fault-checklist.md`, `docs/stage2-control-path.md`.

### What you do

1. Log in to the LuxPower portal (`https://eu.luxpowertek.com/WManage/web/login`,
   which routes plant data to `https://server.luxpowertek.com`).
2. Open the portal event history screen at
   `https://server.luxpowertek.com/WManage/web/analyze/event`
   (API: `/WManage/api/analyze/event/list`).
3. Open the portal runtime and battery detail screens for serial `2232005016`
   (`[confirm: exact WManage web portal menu path and screen labels for
   Battery Detail / Module List and Inverter Runtime]`, backed by
   `getInverterRuntime` and `getInverterInfo`).
4. Run the read-only event watcher from `/opt/data/scripts` to confirm the
   code sees the portal state cleanly:
   ```sh
   /opt/hermes/.venv/bin/python3 bin/watch.py
   ```
   (Note: if `W000` is currently muted in `heartbeat_alert_state`, `bin/watch.py`
   will emit one recovery line and clear the mute when `W000` disappears from
   active events; see `src/luxpower/watch.py`.)
5. Optional read-only check of inverter parameters (no `--execute`):
   ```sh
   /opt/hermes/.venv/bin/python3 tools/probe_write_path.py
   ```

### What you must see

- Event screen (`.../WManage/web/analyze/event`): `W000` (`Communication failure
  with battery`) has a populated `renormalTime` and `status` = `CLOSE`, and no
  new `W000` event is `OPEN`.
- Battery detail (`getInverterInfo` / portal battery screen): `totalNumber` > 0
  (matching `batParallelNum` for the installed modules, e.g. `3`), non-empty
  module list, and reported capacity matching the replacement bank
  (`[confirm: reported module count (totalNumber) and nominal capacity/Ah
  expected for the replacement HANCHU bank]`).
- Runtime telemetry (`getInverterRuntime` / portal monitor):
  - `warningCode` = `0` and `faultCode` = `0` (not `warningCode 1`).
  - `bmsCharge` = `true` and `bmsDischarge` = `true` (when in normal range).
  - `maxChgCurr` > `0 A` (not `0 A`), `tBat` plausible (not `0 C` fault read).
  - Plausible `soc` (%) and `vBat` (V), with `pCharge` / `pDisCharge` responding
    to actual charge or load.
- `bin/watch.py` exits `0` with no active `W000` bullet.

### What to do if you do not see it

- If `W000` remains `OPEN`, `totalNumber` is `0`, `maxChgCurr` is `0 A`, or
  `bmsCharge`/`bmsDischarge` are `false`, the BMS link is not established.
  Return to Stage 1 with the installer on site.
- If `bin/watch.py` prints `CHECK_FAILED`, verify `/opt/data/.luxpower.env`
  exists with mode `600` (`LUX_USER`, `LUX_PASS`) and retry once network/portal
  is reachable.

### How to undo

- If portal proof fails, do not proceed to Stage 3 or Stage 4. Keep
  `luxpower_sim_pass1`, `luxpower_sim_pass2`, and `luxpower_trial_log` paused
  in `jobs_override.json` (or legacy `/opt/data/cron/jobs.json`).
- If `bin/watch.py` cleared the `W000` mute prematurely while `W000` flapped
  open again, re-mute only with explicit owner approval or leave `bin/watch.py`
  paused per owner policy (`docs/outage-lifecycle.md` / `jobs_override.json`).

---

## Stage 3: 24 h SoC liveness proof

Source facts: `src/luxpower/ha_sync.py`, `src/luxpower/trial_log.py`,
`src/luxpower/trial_heartbeat.py`, `src/luxpower/fault_window.py`.

A single spot reading is never proof: HA's recorder only writes a row when
`sensor.luxpower_battery_soc` changes, and `ha_sync.py` holds the last good
value on rejected reads (`runtime_is_usable`). You must prove live movement over
a full 24-hour window before resuming optimizer passes or trusting trial rows.

### What you do

1. Confirm `bin/ha_sync.py` (every 2 m), `bin/watch.py` (every 60 m), and
   `bin/trial_heartbeat.py` (every 60 m) are enabled and running. Keep
   `luxpower_sim_pass1`, `luxpower_sim_pass2`, and `luxpower_trial_log` paused
   for this 24 h window (or, if already enabled in read-only dry-run, do not
   count this 24 h proof day as a Stage 1 gate day).
2. Record the UTC start timestamp `T0` once Stage 2 passes.
3. Monitor `logs/luxpower.log` and `sync_state` across the 24 hours (`T0` to
   `T0 + 24h`), covering at least one overnight charge/discharge or morning PV
   ramp:
   ```sh
   jq -c 'select(.event=="sync_run") | {ts, soc, vbat, status, ok}' \
     /opt/data/scripts/logs/luxpower.log | tail -10
   ```
4. Check `sync_state` and `sensor.luxpower_battery_soc` history in Home
   Assistant at `T0 + 24h`, and check `bin/watch.py` for zero `W000` events
   during `[T0, T0 + 24h]`.

### What you must see (numbers that count as proof)

- **`ha_sync.py` continuity:** `sync_state.consecutive_rejections == 0`,
  `alert_sent == 0`, `last_reason == ""`, and `last_good_at` advancing every
  ~2 minutes (`<= 45` minutes old per `verify_daily_catchup.py`). Every
  `sync_run` line shows `ok: true`, `published: 7`, `sensors: 7`.
- **Heartbeat SoC freshness (`STALE_HOURS = 2.0`):** `trial_heartbeat.py`
  emits no `soc_stale` alert during active charge/discharge periods (`age <=
  2.0` h when battery energy is moving) and no `known_fault` open state.
- **Trial-harness liveness (`SOC_FROZEN_HOURS = 6.0`):** Over the 24 h window,
  `sensor.luxpower_battery_soc` has `distinct > 1` values (multiple real SoC
  transitions tracking charge and discharge), zero unexplained flatlines
  `>= 6.0` hours while charge/discharge power is non-zero, and SoC changes
  track `sensor.luxpower_battery_voltage` plausibly (`[confirm: whether P-63
  has added a dedicated SoC/voltage plausibility flag in HA or logs/luxpower.db
  by deploy time]`).
- **Zero portal fault overlap:** Zero `W000` events opened or re-opened in
  `[T0, T0 + 24h]` (note `FAULT_DAY_HOURS = 1.0` in `fault_window.py`
  disqualifies an entire operating day if `W000` overlaps `>= 1.0` hour).
- **Capacity sanity check:** Compare observed kWh charged/discharged against
  SoC delta (`[confirm: whether replacement bank usable capacity matches
  optimizer.BATTERY_CAPACITY_KWH = 10.0 or requires a planner constant
  update]`).

### What to do if you do not see it

- If `sensor.luxpower_battery_soc` flatlines for `>= 2.0` h while voltage or
  inverter power changes, or `trial_heartbeat.py` alerts `soc_stale`, or `W000`
  re-opens: reset the 24 h clock, capture `logs/luxpower.log` and portal event
  timestamps, and return to Stage 1/Stage 2 with the installer.
- If `sync_state` shows `consecutive_rejections >= 3` with `transport:*` or
  `missing:*`/`all_zero`: fix the portal/HA connectivity cause first, then
  restart the 24 h observation once clean 2-minute syncs resume.

### How to undo

- Keep `luxpower_sim_pass1`, `luxpower_sim_pass2`, and `luxpower_trial_log`
  paused in `jobs_override.json` (or legacy `/opt/data/cron/jobs.json`).
- Do not run `bin/trial_log.py` to force-grade any partial or frozen day as
  `MEASURED`.

---

## Stage 4: Deploy and migrate

Source facts: `AGENTS.md`, `README.md`, `src/luxpower/db.py`,
`docs/db/schema_v2.sql` through `docs/db/schema_v8.sql` (`SCHEMA_VERSION = 8`).

### What you do

1. In the development worktree (never `/opt/data/scripts`), verify all gates
   pass on the candidate commit before merging to `main`:
   ```sh
   /opt/data/venvs/luxpower-tests/bin/python -m pytest -q
   /opt/data/venvs/luxpower-tests/bin/python tests/test_fixture_integrity.py
   /opt/data/venvs/luxpower-tests/bin/python tests/test_repo_boundary.py
   ```
   (Confirm `tests/fixtures/planner_golden.json` SHA-256 matches
   `tests/fixture_checksums.sha256` unless an owner-approved behaviour change
   intentionally updated it.)
2. After PR merge, take a timestamped backup of the live database in
   `/opt/data/scripts` before pulling or migrating (using SQLite online backup
   so WAL pages are included safely):
   ```sh
   mkdir -p /opt/data/scripts/backups
   sqlite3 /opt/data/scripts/logs/luxpower.db \
     ".backup '/opt/data/scripts/backups/luxpower.db.pre-rts-YYYYMMDD'"
   ```
3. Fast-forward `/opt/data/scripts` cleanly on `main`.
4. Check the database schema version, run the idempotent migration, and verify
   the resulting version:
   ```sh
   cd /opt/data/scripts
   PYTHONPATH=src /opt/data/venvs/luxpower-tests/bin/python -m luxpower.db version
   PYTHONPATH=src /opt/data/venvs/luxpower-tests/bin/python -m luxpower.db migrate
   ```
5. Record the replacement bank's `bank_epoch` (`hanchu-2-2026-11`) in
   `logs/luxpower.db` (`bank_epoch` table, setting `starts_on` to the actual
   swap date) and set `LUXPOWER_BANK_EPOCH=hanchu-2-2026-11` in the cron env
   file:
   ```sql
   INSERT INTO bank_epoch (epoch, starts_on, notes)
   VALUES ('hanchu-2-2026-11', 'YYYY-MM-DD', 'HANCHU replacement bank');
   ```
6. Confirm `logs/forecast_plane_groups.json` exists and is readable in
   `/opt/data/scripts/logs/` (`docs/planner-and-policy.md`,
   `docs/adr/0002-fail-closed-ew-forecast-fallback.md`: a missing file falls back
   to `FORECAST_FALLBACK_GROUP` at scale `1.0`).
7. Run the P-64 store freshness gate by hand:
   ```sh
   cd /opt/data/scripts
   /opt/data/venvs/luxpower-tests/bin/python bin/verify_daily_catchup.py
   ```

### What you must see

- Worktree pytest gate: `0 failed` and `1 skipped` (`[confirm: whether the 1
  skipped frozen-SoC test in the pytest gate is still skipped or unparked
  before deploy]`); `test_repo_boundary.py` prints `ALL BOUNDARY CHECKS PASSED`.
- `db.py migrate` prints:
  `/opt/data/scripts/logs/luxpower.db: schema v8 (expected v8)`
  (`SCHEMA_VERSION = 8` in `src/luxpower/store/migrations.py`, re-exported from
  `src/luxpower/db.py`).
- `bin/verify_daily_catchup.py` exits `0` (or only flags daily jobs that have
  not reached their scheduled time yet today).
- `bin/trial_preflight.py` must print `PREFLIGHT OK 9/9` before Stage 5 is
  started.

### What to do if you do not see it

- If `pytest` or `test_repo_boundary.py` fails in the worktree, **do not
  deploy** to `/opt/data/scripts`. Fix the failing code or allowlist entry in
  the worktree first.
- If `db.py migrate` reports a schema version higher than `SCHEMA_VERSION` (`8`),
  or fails with SQLite lock/error: stop, do not run any jobs, and restore from
  the backup taken in step 2.

### How to undo

- Fast-forward/reset `/opt/data/scripts` back to the pre-deploy commit on
  `main` (Hermes git step; see `docs/deployment-architecture.md`, `AGENTS.md`,
  and `backups/`).
- If the DB was modified and must be reverted, stop writers (`ha_sync.py` etc.)
  briefly, restore `/opt/data/scripts/backups/luxpower.db.pre-rts-YYYYMMDD`
  using `sqlite3 ... ".restore ..."`, and re-check `db.py version`.

---

## Stage 5: Resume scheduled jobs in dependency order

Source facts: `README.md` ("Scheduled jobs", 14 solar jobs in `config/schedule.json`),
`tests/repo_boundary_allowlist.json`, `src/luxpower/verify_daily_catchup.py`,
`src/luxpower/optimizer.py`, `src/luxpower/trial_log.py`,
`src/luxpower/post_analysis.py`.

Resume or verify jobs in dependency order below (`jobs_override.json` in standalone
Docker, or `/opt/data/cron/jobs.json` on the legacy host; Tier 1 non-solar shims apply
only to the legacy host deployment). Do not resume Tier 4 until Stages 1-4 are complete.

### What you do (dependency order)

**Tier 1 — Host home-infrastructure jobs (outside this repo; no battery/LuxPower dependency)**
1. `sync_nextcloud_log.py` (`every 2m`, job `7ae80a8095ae`): in
   `/opt/data/nextcloud-tools/`. Verify enabled.
2. `container_log_watchdog.py` (`every 30m`, job `a57e764fb3fa`): in
   `/opt/data/ops/`. Verify enabled.
3. `backup_watchdog.py` (`04:00 daily`, job `638b38e25a40`): in
   `/opt/data/ops/`. Verify enabled.
4. `container_update_check.py` (`06:00 daily`, job `32bc5dfc4bce`): in
   `/opt/data/ops/`. Verify enabled.

**Tier 2 — Telemetry and fault watchdogs (foundation for all solar/trial jobs)**
5. `bin/ha_sync.py` (`every 2m`, job `142cc16de963`): **resume/verify first**
   among LuxPower jobs. Populates HA sensors (`sensor.luxpower_battery_soc` and
   PV/load/grid/voltage sensors) and `sync_state` required by every pass,
   display, and scorer.
6. `bin/watch.py` (`every 60m`, job `6ae0822d5f69`): resume/verify next (with
   owner sign-off if previously muted/paused). Reads `portal_active_events()`
   so any recurring `W000` or new fault alerts immediately and clears any old
   mute cleanly.
7. `bin/trial_heartbeat.py` (`every 60m`, job `f225ccf978c6`): resume/verify
   alongside `watch.py`. Reads portal events, HA SoC, `optimizer_history`, and
   `jobs.json`; closes the known-fault suppression window once `W000` is gone.

**Tier 3 — Solar-only forecast scoring and kitchen display (no trial gating)**
8. `bin/forecast_plane_probe.py` (`00:10 daily`, job `8d9a3e13be9b`): safe
   once `ha_sync.py` is publishing `sensor.luxpower_solar_power`; captures and
   scores per-plane Forecast.Solar curves.
9. `bin/shadow_forecast.py` (`09:00 daily`, job `7ffcd69b9010`): safe once
   `ha_sync.py` and `logs/forecast_plane_groups.json` are healthy; writes
   `SHADOW` rows only (never counts toward `stage1_gate`).
10. `bin/forecast_daily_review.py` (`09:20 daily`, job `8ba21e13338e`): depends on
    the 09:00 `bin/shadow_forecast.py` score row and HA solar power.
11. `bin/verify_daily_catchup.py` (`09:40 daily`, job `a493964768da`):
    depends on the `00:10`, `09:00`, and `09:20` jobs plus live `sync_state`
    from `bin/ha_sync.py`.
12. `bin/solar_page.py` (`every 15m`, job `89853d99b294`): depends on
    live HA sensors from `bin/ha_sync.py` (and optionally `virtual_battery_state`
    from Tier 4); read-only display publish.

**Tier 4 — Two-pass dry-run optimizer and trial/post-pass consumers (after 24 h
liveness proof and schema v8)**
13. `luxpower_sim_pass1` (`02:00 daily`, job `3b8531604bb2`, runs
    `bin/optimizer.py PASS_1_MORNING`): resume **before** Pass 2 and Trial Log.
    Requires live physical SoC (`ha_sync.py`), schema v8 (`expected_soc_1530`,
    `expected_export_effective_kwh`, `expected_solar_raw_kwh`, `grading_version`,
    `expected_bill_delta_gbp`, `bill_delta_gbp`), and `trial_log` for
    `solar_calibration_factor()`. Remains **dry-run** (no `--execute`).
14. `luxpower_sim_pass2` (`15:30 daily`, job `cad8602a8489`, runs
    `bin/optimizer.py PASS_2_EVENING`): depends on Pass 1's
    `virtual_battery_state.virtual_soc_1530` and live 15:30 physical SoC.
15. `bin/charts.py` (`21:05 daily`, job `b632e71e891c`): depends on HA daily
    history and `virtual_battery_state` updated by Pass 1 and Pass 2.
16. `luxpower_trial_log` (`08:00 daily`, job `63a580a194b9`, runs
    `bin/trial_log.py`): depends on a completed 02:00-02:00 operating day with
    both Pass 1 and Pass 2 rows in `optimizer_history`, HA history, and clean
    portal event state.
17. `bin/post_analysis.py` (`08:00` job `000e16b72111`, `22:30` job
    `2c9bafa0d6a2`): depends on
    `optimizer_history` (Pass 1 & Pass 2) and HA history; writes
    `post_analysis`, updates `sensor.luxpower_optimizer_performance`, and
    publishes the performance kiosk page.

### What you must see

- After one full daily cycle (`00:10` -> `02:00` -> `08:00` -> `09:00` ->
  `09:20` -> `09:40` -> `15:30` -> `21:05` -> `22:30`):
  - `bin/trial_heartbeat.py` prints nothing (silent on success) after its
    one-time `known fault cleared` notice.
  - `bin/verify_daily_catchup.py` exits `0`.
  - `logs/luxpower.log` shows clean `INFO` runs (`sync_run`, `heartbeat_run`,
    `watch_run`, `trial_log_run`, `post_analysis_complete`) with no `ERROR`.
  - `optimizer_history` has both `PASS_1_MORNING` and `PASS_2_EVENING` rows for
    the new operating day with `forecast_parser_version = '3'` and non-null
    `expected_soc_1530` on Pass 1.

### What to do if you do not see it

- If `bin/trial_heartbeat.py` alerts `jobs_paused` or `pass_missing`: check
  which Tier 4 job is still disabled or failed in `/opt/data/cron/executions.db`
  and `/opt/data/cron/output/`.
- If `bin/verify_daily_catchup.py` fails: read its printed problem lines and fix
  the named job or table before trusting any downstream report.
- If `bin/optimizer.py` logs `API_TIMEOUT_FALLBACK` or `INFEASIBLE_FORECAST`:
  inspect HA connectivity (`ha_sync.py`) and `logs/forecast_plane_groups.json`.

### How to undo

- Pause Tier 4 jobs (`63a580a194b9`, `cad8602a8489`, `3b8531604bb2`, plus the
  `post_analysis` job) first; then pause Tier 3/Tier 2 watchdogs only if
  required, leaving `bin/ha_sync.py` and Tier 1 shims running.

---

## Stage 6: First re-grade and verifying trial rows

Source facts: `src/luxpower/trial_log.py`, `src/luxpower/fault_window.py`,
`docs/outage-lifecycle.md`.

### What you do

1. **Leave untouched:**
   - The pre-fault rows of 13-17 Oct: `data_quality` is NULL there (they predate
     the quality column) and the owner has decided to leave them as history.
     Do not re-grade them.
   - Every fault-period day (from `2026-10-18` through the replacement and the
     24 h liveness proof day) where `W000` overlapped `>= 1.0` hour
     (`FAULT_DAY_HOURS = 1.0`) or SoC was `FROZEN`/`MISSING`. Never re-grade a
     fault-period day to make it `MEASURED`.
2. **Which day(s) to grade or re-grade:**
   - The **first day eligible to count** toward `stage1_gate` is the first full
     `02:00 -> 02:00` operating day (`D1`) after Stage 4/Stage 5 where **both**
     `PASS_1_MORNING` (02:00) and `PASS_2_EVENING` (15:30) ran with live SoC
     and `< 1.0` hour `W000` overlap.
   - `luxpower_trial_log` (`bin/trial_log.py`) grades `D1` automatically at `08:00` on `D1 + 1`.
   - Re-grade with `--force` **only** if an eligible post-replacement day was
     logged prematurely (for example before Pass 2 landed, or during a transient
     `PORTAL_UNREADABLE` read on a genuinely healthy day)
     (`[confirm: exact operating_day date(s) approved by owner for --force
     re-grading, if any]`):
     ```sh
     cd /opt/data/scripts
     /opt/hermes/.venv/bin/python3 bin/trial_log.py YYYY-MM-DD --force
     ```
   - If you re-grade a day in `trial_log`, also refresh `post_analysis` for
     that same day so the kiosk performance table agrees:
     ```sh
     /opt/hermes/.venv/bin/python3 bin/post_analysis.py YYYY-MM-DD
     ```

### What you must see afterwards

**On any `FAULTED` row** (left in place or re-checked on a swap/overlap day):
- `data_quality` = `'FAULTED'`.
- Raw measurements preserved: `expected_solar_kwh`, `expected_solar_raw_kwh`,
  `actual_solar_kwh`, `expected_soc_1530`, `actual_soc_1530`, `expected_export_kwh`,
  `actual_export_kwh_peak`, `actual_export_total_kwh`, `export_outside_peak_kwh`,
  `expected_savings_gbp`, `expected_bill_delta_gbp`, `actual_bill_gbp`,
  `baseline_bill_gbp`, `bill_delta_gbp`, `actual_cash_gbp`,
  `peak_import_kwh`, `min_soc_evening`, `floor_breach` (NULL when
  `min_soc_evening` is NULL), `ac_charge_action_expected`,
  `forecast_parser_version`, `grading_version`, `soc_liveness`.
- `notes` carries the reason(s): e.g. `SOC_FROZEN`, `SOC_MISSING`,
  `SOC_UNSCORED`, `NO_PASS1_ROW`, `NO_PASS2_ROW`, `API_TIMEOUT_FALLBACK`,
  `EMPTY_*_SERIES`, `CONSUMPTION_HELD`, `SOC_1530_*`, and/or the fault-window text
  `W000 <X.X>h in day (#<event_id>, ...)` (or `PORTAL_UNREADABLE: ...`).
- Derived judgements **NULL by design** (`src/luxpower/trial_log.py`):
  `solar_err_pct`, `soc_err_pts`, `export_err_pct`, `expected_export_effective_kwh`,
  `export_err_effective_pct`, `cash_err_gbp`, `forecast_ok`, `stage1_gate`.

**On the first clean post-replacement `MEASURED` row (`D1`):**
- `data_quality` = `'MEASURED'`.
- `soc_liveness` starts with `MEASURED:` (with `> 1` distinct value over the
  day).
- `forecast_parser_version` = `'3'` (`FORECAST_PARSER_VERSION = 3`) and
  `grading_version` = `3` (`GRADING_VERSION = 3`).
- `notes` is empty (or contains only non-fault hold tags, never
  `NO_PASS1_ROW`, `NO_PASS2_ROW`, `SOC_FROZEN`, `SOC_MISSING`, `SOC_UNSCORED`,
  `W000 ...h in day`, or `PORTAL_UNREADABLE`).
- `soc_err_pts` = `round(actual_soc_1530 - expected_soc_1530, 1)` (non-null)
  and `forecast_ok` = `1` (`True`) if `abs(soc_err_pts) <= 5.0` else `0`.
- Fields **NULL by design** on a `MEASURED` row:
  - `stage1_gate` in the `trial_log` table is **always NULL** (`evaluate()`
    never writes it; `report()` computes the `ok/considered` verdict dynamically
    from `stage1_gate()`).
  - `export_err_pct` is NULL if `expected_export_kwh` is NULL or `0.0`.
  - `solar_err_pct` is NULL if `expected_solar_kwh` is NULL or `0`.
  - `expected_savings_gbp` is NULL if neither Pass 1 nor Pass 2 recorded
    `estimated_savings_gbp`; `cash_err_gbp` is NULL if `expected_bill_delta_gbp`
    (from Pass 1) or any of the four required HA energy series is absent.
- Gate output on stdout: `stage1_gate: <ok>/<considered> days within 5 pts (gate needs 4) (considering <considered>: ...)`
  where `<considered>` only counts `MEASURED` rows stamped with **both**
  `forecast_parser_version = '3'` and `grading_version = 3` (`GATE_DAYS = 4`,
  need not be consecutive). Remember: even `4/4` is advisory, not Stage 2 write
  authorisation.
- `D1` (the earliest `MEASURED` row for `hanchu-2-2026-11`) and the Stage 1 gate
  verdict come from preflight check 8 (`counting`) in `bin/trial_preflight.py`.

### What to do if you do not see it

- If `D1` is marked `FAULTED` with `W000 ...h in day`, check the portal event
  window; do not override it.
- If `D1` shows `NO_PASS1_ROW` or `NO_PASS2_ROW`, confirm Tier 4 pass schedules
  and `optimizer_history` timestamps (`02:00` and `15:30` Europe/London).
- If `D1` shows `SOC_FROZEN` or `SOC_MISSING`, return to Stage 3 and investigate
  `ha_sync.py` and the BMS link.

### How to undo

- `trial_log` is keyed on `operating_day` (`PRIMARY KEY`). Never run manual
  SQL `UPDATE`s to flip `FAULTED` to `MEASURED`.
- If a re-grade was triggered in error on the wrong date, restore `trial_log`
  (and `post_analysis`) from the Stage 4 SQLite backup or re-run
  `bin/trial_log.py YYYY-MM-DD --force` once the underlying store/HA input is
  verified.

---

## Stage 7: Rollback and clean parking matrix

Use this stage whenever any stage fails and you must park the system without
leaving half-written state in SQLite, JSON artifacts, or cron.

### What you do

1. **Quiesce in reverse dependency order:** pause Tier 4 (`63a580a194b9`,
   `cad8602a8489`, `3b8531604bb2`, and `post_analysis`), then Tier 3/2 only as
   needed; leave `bin/ha_sync.py` (`142cc16de963`) and Tier 1 shims running
   unless the host/DB itself is being restored.
2. **Code and DB state check:**
   - `logs/luxpower.db` commits per transaction (`db.py`) and
     `logs/luxpower_optimizer_plan.json` writes via temp-file + `os.replace`
     (`atomic_write_json`), so an aborted pass leaves no torn row or partial
     JSON.
   - If Stage 4 deployed bad code or schema, roll `/opt/data/scripts` back to
     the pre-deploy commit on `main` and restore the Stage 4 `.backup` DB file
     only after pausing writers.
3. **Park hardware safely (if Stage 1/2 faulted):** follow Stage 1 power-off
   order (breakers off first, then battery switches; never under load).

### What you must see

- `jobs_override.json` (or legacy `/opt/data/cron/jobs.json`) has
  `luxpower_sim_pass1`, `luxpower_sim_pass2`, and `luxpower_trial_log` disabled
  (or dry-run passes explicitly parked per owner decision).
- `PYTHONPATH=src /opt/data/venvs/luxpower-tests/bin/python -m luxpower.db version`
  prints the expected integer version (`v8` / `SCHEMA_VERSION`) with no SQLite
  corruption or uncommitted lock error.
- `sqlite3 /opt/data/scripts/logs/luxpower.db "PRAGMA integrity_check;"`
  returns `ok`.
- No inverter settings were modified (verify with read-only
  `tools/probe_write_path.py` if needed, or portal parameter view).

### What to do if you do not see it

- If `PRAGMA integrity_check;` fails or `db.py version` mismatches the parked
  code version: stop `bin/ha_sync.py` temporarily, restore from
  `/opt/data/scripts/backups/luxpower.db.pre-rts-YYYYMMDD` via `sqlite3 ...
  ".restore ..."`, re-verify `integrity_check`, then resume `bin/ha_sync.py`.

### How to undo (re-enter return-to-service)

- Once the blocking fault is resolved with the installer and owner, restart at
  **Stage 1** (if hardware changed) or **Stage 2** (if portal/software only)
  and re-establish the full **Stage 3** 24 h SoC liveness window before
  re-enabling Tier 4.
