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

**Authority:** `board/tasks.csv` owns current card state; this fenced board is a
generated view. Historical prose is evidence, not a second status ledger.
See [board/README.md](board/README.md) for the lossless renderer, validation gates
and non-destructive daily-review branch workflow. Never reseed from stale main.

```
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
| TO DO                             | IN PROGRESS                       | IN TESTING / VERIFICATION         | DONE                              | PROPOSED (needs nod)              |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
| [TASK-5] Post-Planning Analysis   | [TASK-29] Daily kanban review &   | [TASK-11] Gate 0/4: no days       | [TASK-0] Initial Diagnostic       | [P-31] Export-leakage guard:      |
|     Script                        |     performance triage (cron      |     logged since 17 Oct. History  |                                   |     alert when more than 2 kWh    |
|     (luxpower_post_analysis.py)   |     08:30, run 7 Nov)             |     CSV schema repaired 21 Oct,   |                                   |     leaves the battery outside    |
|                                   |                                   |     so parser-v2 days can count   |                                   |     16:00-19:00 with no           |
|                                   |                                   |     once runs resume.             |                                   |     curtailment reason (18 Oct:   |
|                                   |                                   |                                   |                                   |     6.457 kWh of 6.464).          |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
| [TASK-6] Scheduled Cron Jobs for  | [TASK-33] Single trajectory sim:  | [TASK-10] Trial halted 18 Oct     | [TASK-1] Timestamped Backups      | [P-33] Twin metric provenance:    |
|     Post-Pass Review              |     required_grid_charge_for and  |     06:29 on owner's instruction  |                                   |     virtual_soc (37) and plan     |
|                                   |     Pass-1 inline sim are two     |     (W000 battery comms failure): |                                   |     expected_soc_1530 (62.4)      |
|                                   |     copies of the same battery    |     both passes and the trial log |                                   |     disagree, and a frozen SoC is |
|                                   |     walk, different floors. One   |     are paused. No day logged     |                                   |     scored as forecast skill. Fix |
|                                   |     function, parameterised       |     since 17 Oct.                 |                                   |     fields before any bias refit. |
|                                   |     floor; golden-verified same   |                                   |                                   |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
| [TASK-8] Automated WebDAV Chart   | [P-42] Return to service after    | [P-41] Shadow Pass 1: read-only   | [TASK-2] Real-Time Physical SoC & | [P-49] Fold CrowdSec log review   |
|     Sync Hook                     |     HANCHU battery replacement:   |     solar forecast scoring, cron  |     Drift Calibration Loop        |     into existing log-review      |
|                                   |     runbook in PLANS.md (physical |     daily 09:00. v3 scores        |                                   |     work: acquis parse rates,     |
|                                   |     check, BMS proof, SoC         |     d21-d27: -21.1/+64.1/+77.5/+2 |                                   |     whitelist hit ratio, bouncer  |
|                                   |     liveness 24h, deploy+migrate, |     02.7/+57.4/+43.3/-39.2 pct -  |                                   |     pull health                   |
|                                   |     resume jobs). Replacement     |     misses in both directions,    |                                   |                                   |
|                                   |     on/after 31 Oct; owner        |     all shape. Open-Meteo LOO fit |                                   |                                   |
|                                   |     returns 30 Oct                |     worse (41.3 vs 31.3 MAE)      |                                   |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
| [TASK-14] Credential Relocation   | [P-43] Evening/plane forecast     |                                   | [TASK-3] Date-Aware Tariff Engine | [P-55] HA sync resilience:        |
|     to env file                   |     calibration: per-plane probe  |                                   |                                   |     luxpower_ha_sync has no retry |
|                                   |     cron 00:10; EW group fitted   |                                   |                                   |     - 5 transient cloud failures  |
|                                   |     (x1.25-2.0 scales); d27 EWx2  |                                   |                                   |     in 24h (read timeout, 502,    |
|                                   |     -1.5 pct, d28 EWx2 -11.1 pct  |                                   |                                   |     DNS) each left the SoC sensor |
|                                   |     vs south -46.3 pct - day-type |                                   |                                   |     stale for a full 2-min tick.  |
|                                   |     gate is the candidate fix     |                                   |                                   |     Add bounded retry/backoff and |
|                                   |                                   |                                   |                                   |     alert only on N consecutive   |
|                                   |                                   |                                   |                                   |     failures.                     |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
| [TASK-15] Read-Only LuxPower      |                                   |                                   | [TASK-30] Forced-discharge        | [P-56] Retire the duplicate       |
|     Client + Fixtures             |                                   |                                   |     controller: impl d7f0b39 now  |     LuxPower entity set: the HACS |
|                                   |                                   |                                   |     on origin (branch             |     integration (sensor.luxpower_ |
|                                   |                                   |                                   |     stage2-allowlist-soc-limit),  |     inverter_luxpower_*) now runs |
|                                   |                                   |                                   |     no PR yet; writes gated on    |     alongside the 2-min script    |
|                                   |                                   |                                   |     gate 4/4 and the battery      |     (sensor.luxpower_*); both     |
|                                   |                                   |                                   |     fault clearing                |     live, identical values - pick |
|                                   |                                   |                                   |                                   |     one source of truth, repoint  |
|                                   |                                   |                                   |                                   |     dashboard/automations,        |
|                                   |                                   |                                   |                                   |     disable the other             |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
| [TASK-16] Dry-Run Executor (plan  |                                   |                                   | [TASK-4] Median Load Profiling &  | [P-57] Stage 1 trial gate parser  |
|     -> change set)                |                                   |                                   |     Outlier Guard                 |     mismatch: gate accepts v2 but |
|                                   |                                   |                                   |                                   |     planner stamps v3             |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
| [TASK-17] Interlocks & Safety     |                                   |                                   | [P-32] History-CSV schema         |                                   |
|     Rails                         |                                   |                                   |     contract: named header,       |                                   |
|                                   |                                   |                                   |     append guard, repair tool,    |                                   |
|                                   |                                   |                                   |     and a test that stage1_gate   |                                   |
|                                   |                                   |                                   |     counts a real parser-v2 day.  |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
| [TASK-18] Snapshot, Auto-Revert & |                                   |                                   | [TASK-7] Verification Suite &     |                                   |
|     Rollback Drill                |                                   |                                   |     Rollback Safety Guard         |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
| [TASK-19] Supervised First Live   |                                   |                                   | [TASK-9] Architecture Review      |                                   |
|     Write (gated on gate 4/4)     |                                   |                                   |                                   |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
| [TASK-20] 7-Day Live Trial &      |                                   |                                   | [TASK-12] Stage 2 Kanban Cards &  |                                   |
|     Scored Comparison             |                                   |                                   |     Secrets Audit                 |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
| [TASK-24] R4 Decompose            |                                   |                                   | [P-34] Deploy-parity check: alert |                                   |
|     run_optimization,             |                                   |                                   |     when live tree HEAD differs   |                                   |
|     single-source schema          |                                   |                                   |     from origin/main.             |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
| [TASK-25] R5 Dashboard Template   |                                   |                                   | [TASK-13] Control Path: cloud     |                                   |
|     Extraction                    |                                   |                                   |     read + write propagation      |                                   |
|                                   |                                   |                                   |     proven                        |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
| [TASK-26] R6 Nextcloud Report     |                                   |                                   | [TASK-21] R1 Polish Pass          |                                   |
|     Consolidation                 |                                   |                                   |                                   |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
| [TASK-27] R7 Code-Version         |                                   |                                   | [TASK-22] R2 Named Thresholds &   |                                   |
|     Stamping in Artifacts         |                                   |                                   |     Infeasibility Merge           |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
| [TASK-32] Structured logger: ts + |                                   |                                   | [P-35] Fault-aware pass gating:   |                                   |
|     level + detail to a rotating  |                                   |                                   |     skip charge/export passes     |                                   |
|     file in luxpower_common;      |                                   |                                   |     when battery SoC has not      |                                   |
|     replaces the print()          |                                   |                                   |     advanced for 2h or a W000 is  |                                   |
|     diagnostics                   |                                   |                                   |     open, and alert on the first  |                                   |
|                                   |                                   |                                   |     stale reading.                |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
| [P-51] Implement P-41 day-type    |                                   |                                   | [TASK-23] R3 De-duplicate HA      |                                   |
|     gate: brightness-gated EW     |                                   |                                   |     Primitives                    |                                   |
|     scale (full EWx2 on bright    |                                   |                                   |                                   |                                   |
|     days, shrunk on overcast) as  |                                   |                                   |                                   |                                   |
|     a tested feature in the       |                                   |                                   |                                   |                                   |
|     parser-v3 path, once the      |                                   |                                   |                                   |                                   |
|     per-plane capture evidence    |                                   |                                   |                                   |                                   |
|     split confirms the split.     |                                   |                                   |                                   |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
|                                   |                                   |                                   | [TASK-28] Write Allowlist: 3      |                                   |
|                                   |                                   |                                   |     settings approved & wired     |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
|                                   |                                   |                                   | [P-36] Trial harness fails open:  |                                   |
|                                   |                                   |                                   |     missing evening SoC reports   |                                   |
|                                   |                                   |                                   |     'floor ok' and a missing Pass |                                   |
|                                   |                                   |                                   |     2 becomes 0 kWh expected      |                                   |
|                                   |                                   |                                   |     export. Require UNKNOWN and a |                                   |
|                                   |                                   |                                   |     gate verdict that names       |                                   |
|                                   |                                   |                                   |     missing data.                 |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
|                                   |                                   |                                   | [P-37] Repo boundary: extract     |                                   |
|                                   |                                   |                                   |     non-optimizer tooling, add a  |                                   |
|                                   |                                   |                                   |     membership test (19 Oct)      |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
|                                   |                                   |                                   | [TASK-31] Docs refresh: README +  |                                   |
|                                   |                                   |                                   |     docs/ match the merged state  |                                   |
|                                   |                                   |                                   |     - shadow pass, plane model +  |                                   |
|                                   |                                   |                                   |     capacity fit, P-37 boundary,  |                                   |
|                                   |                                   |                                   |     outage write-proof allow-list |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
|                                   |                                   |                                   | [TASK-34] Atomic artifact writes: |                                   |
|                                   |                                   |                                   |     write_plan_artifact and       |                                   |
|                                   |                                   |                                   |     save_virtual_state write temp |                                   |
|                                   |                                   |                                   |     + rename so a crash cannot    |                                   |
|                                   |                                   |                                   |     leave torn JSON               |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
|                                   |                                   |                                   | [P-38] Heartbeat reads live tree  |                                   |
|                                   |                                   |                                   |     data dirs                     |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
|                                   |                                   |                                   | [P-39] Faulted days quarantined   |                                   |
|                                   |                                   |                                   |     from scoring                  |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
|                                   |                                   |                                   | [P-40] d7f0b39 tagged on origin:  |                                   |
|                                   |                                   |                                   |     tag stage2-allowlist-soc-limi |                                   |
|                                   |                                   |                                   |     t-d7f0b39                     |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
|                                   |                                   |                                   | [P-44] 21 Oct 13:51 write test:   |                                   |
|                                   |                                   |                                   |     owner-confirmed authorized;   |                                   |
|                                   |                                   |                                   |     outage write-proofs           |                                   |
|                                   |                                   |                                   |     allow-listed (verified +      |                                   |
|                                   |                                   |                                   |     reverted)                     |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
|                                   |                                   |                                   | [P-45] Worktree hygiene:          |                                   |
|                                   |                                   |                                   |     scripts-p37 and scripts-day3  |                                   |
|                                   |                                   |                                   |     removed, branches kept        |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
|                                   |                                   |                                   | [P-46] Shadow forecast fix: main  |                                   |
|                                   |                                   |                                   |     path summed south + EW planes |                                   |
|                                   |                                   |                                   |     = same roof twice (17.4 vs    |                                   |
|                                   |                                   |                                   |     8.5 kWh). Parser v3: EW group |                                   |
|                                   |                                   |                                   |     x1.25, cap 3600 W             |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
|                                   |                                   |                                   | [P-47] Plane-probe hour-boundary  |                                   |
|                                   |                                   |                                   |     test: tz pinned               |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
|                                   |                                   |                                   | [P-48] CrowdSec: hairpin          |                                   |
|                                   |                                   |                                   |     whitelist + append-only       |                                   |
|                                   |                                   |                                   |     nextcloud.log sync deployed   |                                   |
|                                   |                                   |                                   |     and verified                  |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
|                                   |                                   |                                   | [P-50] CrowdSec container stdout  |                                   |
|                                   |                                   |                                   |     capture dead since 12 Oct:    |                                   |
|                                   |                                   |                                   |     docker logs frozen across     |                                   |
|                                   |                                   |                                   |     restarts, startup banner      |                                   |
|                                   |                                   |                                   |     never appears; json-file      |                                   |
|                                   |                                   |                                   |     driver, log_media stdout.     |                                   |
|                                   |                                   |                                   |     Check host container log file |                                   |
|                                   |                                   |                                   |     first                         |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
|                                   |                                   |                                   | [P-52] Sort the kanban migration: |                                   |
|                                   |                                   |                                   |     3640ff4 seeded tasks.csv from |                                   |
|                                   |                                   |                                   |     stale main PLANS.md and       |                                   |
|                                   |                                   |                                   |     silently dropped the 22-29    |                                   |
|                                   |                                   |                                   |     Oct cards (TASK-31..34,       |                                   |
|                                   |                                   |                                   |     P-38..P-50), which the cron   |                                   |
|                                   |                                   |                                   |     had to restore by hand.       |                                   |
|                                   |                                   |                                   |     Reconcile CSV board with      |                                   |
|                                   |                                   |                                   |     PLANS.md, decide the          |                                   |
|                                   |                                   |                                   |     authoritative source going    |                                   |
|                                   |                                   |                                   |     forward, and add a regression |                                   |
|                                   |                                   |                                   |     test that the CSV board       |                                   |
|                                   |                                   |                                   |     covers every card id named in |                                   |
|                                   |                                   |                                   |     PLANS.md.                     |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
|                                   |                                   |                                   | [P-53] Container log-capture      |                                   |
|                                   |                                   |                                   |     watchdog: per-container       |                                   |
|                                   |                                   |                                   |     signal policy - crowdsec      |                                   |
|                                   |                                   |                                   |     judged on stdout (15m),       |                                   |
|                                   |                                   |                                   |     nginx-proxy-manager on        |                                   |
|                                   |                                   |                                   |     access-log freshness (30m);   |                                   |
|                                   |                                   |                                   |     silent on success, alerts     |                                   |
|                                   |                                   |                                   |     once, announces recovery      |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
|                                   |                                   |                                   | [P-54] CrowdSec acquisition:      |                                   |
|                                   |                                   |                                   |     nextcloud.log is 100%         |                                   |
|                                   |                                   |                                   |     unparsed (44 lines read, 44   |                                   |
|                                   |                                   |                                   |     unparsed, 0 poured). Diagnose |                                   |
|                                   |                                   |                                   |     the parser gap for the NPM    |                                   |
|                                   |                                   |                                   |     nextcloud vhost log format.   |                                   |
+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+-----------------------------------+
```

### Board state — 28 Oct 08:30 (daily review run TASK-29)

FAULTED - day 11 of the W000 outage (last valid operating day 17 Oct). SoC still frozen at
71% (HA last update 18 Oct 03:07 UTC, ~221 h); replacement on or after 31 Oct, 4 days left.
Nothing new broke in the last 24 h: live tree clean at `d5e7ad5` == `origin/main`; watcher,
HA sync and heartbeat jobs all ok; pass/trial jobs still paused as expected; SoC sensor
readable. Shadow d26 (v3): +43.3% (2nd consecutive v3 LARGE_MISS). Open-Meteo hour-profile
fit (LOO 41.3% MAE) is worse than v3 (31.3%) - v3 stays the best available forecaster.
Plane probe d27 (bright, actual 10.278 kWh): EWx2 -1.5% vs south_baseline -26.9% on the
same day - the EW-group model wins where it matters. P-47 fixed and merged (PR #23).

### Board state — 26 Oct 08:30 (daily review run TASK-29)

FAULTED - day 9 of the W000 outage (last valid operating day 17 Oct). SoC frozen at 71%
(HA last update 18 Oct 03:07 UTC, ~197 h). Replacement on or after 31 Oct (owner returns
30 Oct): 5 days remain in the outage window.

1. **Fourth consecutive LARGE_MISS on the main shadow path.** The 25 Oct 09:00 run scored
   day 2026-10-24: forecast 7.527 vs actual 2.487 kWh (**+202.7% over**). Sequence now:
   -21.1% / +64.1% / +77.5% / +202.7%. Day 24 was the predicted all-variant stress case
   and the main path missed worst of all - the parser v3 fix (PR #21) cannot land too
   soon; its first scored day is day 25 (27 Oct 09:00 run).
2. **Plane probe day 25 (00:10 run, actual 11.031 kWh):** production az180 plane -7.1%,
   EWx1.75 group +4.8%, south baseline -7.1%. First day the EW group fit and the south
   baseline agree within a few percent - a bright, evenly-generated day separates the
   models less than the spiky ones did.
3. **Board repair.** The 25 Oct owner-session commits left the ASCII board corrupted:
   repeated column-header rows inside the table and a duplicated block after the closing
   fence. Rebuilt with `tools/render_board_v2.py` (same 35-char geometry, no card text
   lost, all rows exactly 181 chars); pre-edit backup `PLANS.md.bak.20261026`.
4. **Nothing new broke in the last 24 h.** Heartbeat tickers, HA 2-min sync, watch/alert,
   backup + container watchdogs all current; probe (00:10) and shadow (09:00) on
   schedule; live tree `02d5f98` == `origin/main` (P-48 shim, PR #22); SoC readable
   (frozen, expected); all three optimizer jobs still paused by design.

### Board state — 19 Oct 08:30 (daily review run TASK-29)

Three facts the board now reflects, each verified against git, the job store and live
telemetry, not the plan text:

1. **The trial is halted on purpose, because the battery is faulted.** At 06:28 on 18 Oct the
   owner messaged "Cancel any optimiser runs. This is because the inverter is broken and the
   batter..." and within 40 seconds all three jobs were paused: Pass 1 `3b8531604bb2`, Pass 2
   `cad8602a8489`, Trial Log `63a580a194b9` (`paused_at` 2026-10-18T06:29:02/03/04). The
   open event is `W000 Communication failure with battery`, muted in
   `.luxpower_alert_mute.json` with a "notify once on recovery" note. `sensor.luxpower_battery_soc`
   has been frozen at 71% since 18 Oct 04:07 BST (29 h and counting) while solar and load still
   update, i.e. the inverter is running solar-only with no usable BMS link. There is no Pass 2
   row for 18 Oct and no Pass 1 row for 19 Oct, so the 18 Oct figures in this run's report were
   reconstructed read-only from HA and deliberately NOT appended to the trial CSV. The previous
   board's "paused with no reason recorded" was wrong - the pause is deliberate and stays until
   the owner says otherwise.
2. **The Stage 1 gate cannot count a single day.** `stage1_gate()` reads
   `forecast_parser_version` from `logs/luxpower_optimizer_history.csv` with `csv.DictReader`, but
   that file's header names 12 columns while its rows carry 12, 14 and 20 values - the version is
   an unnamed tail field, so the key is always `""` and every day is filtered out. Gate is 0/4 by
   construction, considering **0** days. Moot until runs resume, but it is the next thing any
   resumed day will hit. The same drift family was already fixed for the *trial* CSV by 5979ac9
   (`trial-log-schema-guard`, on origin, still unreviewed).
3. **Merged work is not deployed.** The live tree `/opt/data/scripts` sits on `main` at `b1c0802`;
   `origin/main` is `2dd76d2`, four merges ahead (PRs #3-#6). Cron executes the working tree, so
   the merged refactors and the golden fixture are not what runs. TASK-30's implementation
   (`d7f0b39`) is now pushed to `origin/feature/stage2-allowlist-soc-limit` (yesterday it was
   local-only) but has no PR and is not in `main`.

### Accepted cards — 19 Oct (owner approved: "Yes, work on these today")

P-31, P-32, P-33, P-34, P-35 and P-36 are **accepted**, not proposed. Status of each after
today's work (branch `feature/trial-integrity-and-gate`):

- **P-32 (history-CSV schema contract) — DONE.** `luxpower_common.guard_csv_header()` refuses to
  append when a file's header does not match the code, and the optimizer history writer now calls
  it before every write. `tools/repair_optimizer_history_schema.py` migrates the live file
  losslessly: row width (12/14/20 values) identifies which of the three schema versions a row was
  written under, every legacy value is asserted to survive at its own column name, unknown widths
  abort the run rather than being guessed, and `--apply` takes a timestamped backup first. Proven
  on a copy of the live file: 38 rows, 38 migrated, 4 carry a readable `forecast_parser_version`
  afterwards. The gate's data path is now real — a parser-v2 day scores 1/4 in a fixture instead
  of every day being filtered out by construction.
- **P-36 (harness fails open) — DONE.** Three specific defects closed and tested: a missing Pass 2
  row no longer becomes "0 kWh expected export" (so an aborted pass can never look like an
  accurate forecast); a missing evening SoC is stored as unknown and printed as `UNKNOWN — no SoC
  samples`, not `-> ok`; and `stage1_gate` now says `UNREADABLE — 0/4 but no day can count yet`
  with the reason, instead of a bare 0/4.
- **P-35 / heartbeat (new `luxpower_trial_heartbeat.py`) — DONE (read-only).** Alerts once per
  condition, announces recovery, and re-alerts on recurrence. Detects: paused optimizer jobs,
  an expected pass with no row, battery SoC unchanged for >2 h, an unreadable SoC sensor, and
  reports any active muted fault as context. On the live system today it immediately flags the
  three paused jobs and a 29.3 h-frozen SoC — the 30-hour silent halt that this whole check exists
  because of.
- **Installer hand-off — DONE.** `docs/installer-battery-fault-checklist.md`: verified symptom
  data, the CAN/RS485 topology and DIP tables from HANCHU's manual, an ordered seven-step check
  list, three explicit "do not"s, and the questions to put to HANCHU and LuxPower.
- **P-31 / P-33 — still open, deliberately.** Both are ratio-style metrics computed from data
  that is currently meaningless (a frozen SoC and a halted trial). P-33's real blocker is
  provenance: `virtual_soc` (37) and plan `expected_soc_1530` (62.4) come from different sources,
  so a bias refit would be fitting a defect. P-31's leakage figure (6.457 kWh on 18 Oct) is a
  solar-only artefact, not a strategy failure.

Still outstanding and NOT done today: P-34 (deploy parity — the live tree is on `b1c0802` while
`origin/main` is `2dd76d2`; cron executes the working tree, so this needs an owner decision on
when to roll the live tree forward), and TASK-30's `d7f0b39`, which still has no PR.

### Accepted cards — 20 Oct (owner approved: "Yes, add new tasks 40 & 41")

#### P-40 — Push and tag `d7f0b39` before the approved controller can be lost

**Risk: none. Effort: ~5 minutes. Do this first.**

Verified 21 Oct: `refs/heads/feature/stage2-allowlist-soc-limit` **no longer exists on origin**, and
`git branch -r --contains d7f0b39` returns **0** remote branches while `git tag --contains d7f0b39`
returns **0** tags. TASK-30's approved forced-discharge reserve (allowlist extended to six settings)
survives only as a *local* branch — present in four local clones on 21 Oct, so not lost today, but
nothing on the remote references it. A re-clone, a disk loss, or a `git gc --prune` in the last clone
holding it takes it away permanently, and an approved Stage 2 controller is not reconstructible from a
description.

**Do:** push the branch to origin, create an annotated tag, and record both here.

- `git push origin feature/stage2-allowlist-soc-limit`
- `git tag -a stage2-allowlist-soc-limit-d7f0b39 d7f0b39 -m "TASK-30 forced-discharge reserve, approved 16 Oct; unmerged, preserved"`, then `git push origin --tags`
- Verify: `git ls-remote origin | grep -c d7f0b39` is non-zero and `git branch -r --contains d7f0b39` is non-empty.
- Optional follow-up (not this card): open the PR so it stops being an orphan branch. Merge decision
  stays with the owner.

#### P-41 — Read-only shadow Pass 1, so forecaster evidence accrues while the battery is faulted

**Effort: ~3h.**

Four operating days are now dark and the Stage 1 gate clock restarts from zero on resume. But the
*solar* half of the forecaster can still be measured while the battery is dead, because it does not
depend on the BMS at all: over the last five usable days the forecast has run a median **+38%**
over-forecast (2.085 kWh actual on 20 Oct against an 820 W peak, weather-driven). That is real,
actionable evidence sitting unused, and every further paused day throws more of it away.

**Do:** run the forecasting path in a read-only shadow mode that:
1. makes no inverter writes and cannot be confused with a control action (the six-setting allowlist is
   untouched, and no optimizer pass is executed);
2. appends to a **separate** shadow CSV — never the trial CSV — carrying `data_quality=SHADOW` and the
   code-version stamp, so shadow rows can never be counted as measured days;
3. scores **solar forecast error only**. SoC, export and cash require a live battery and must be left
   blank, not zero (the P-36 lesson: absence is not a measurement);
4. is scheduled so a run that silently stops is itself a heartbeat condition.

**Status (29 Oct, outage day 12):** shadow running daily since 23 Oct; six scored days.
v3 (parser-v3, commit-stamped) is now missing in **both directions**: five over-forecast days
(median +43%, worst 57.4% on 25 Oct) and one big under-forecast (27 Oct: 6.246 vs 10.278 kWh,
**−39.2%**). Misses stay weather-shape-driven: on bright, well-sampled days the plane probe is
near-exact (27 Oct EWx2 −1.5%), while the 28 Oct probe read EWx2 −11.1%, EWx1.75 −22.2%,
south_baseline −46.3% (actual 7.117 kWh) — EWx2 remains the best group. The Open-Meteo
hour-profile alternative is **dead**: LOO MAE 41.3% vs v3's 31.3%; the alt-fit scale/factors are
evidence only. Next idea on the card: a day-type gate (shrink the estimate on low/variable days)
needs the per-plane capture CSVs — test, don't tune.

**Explicit non-goal:** this does not resume the trial. It accrues forecaster evidence and nothing else.
Anything that could be mistaken for the Stage 1 gate counting a day is out of scope.

#### P-42 — Return to service after the HANCHU battery replacement

**Status: scheduled, not actionable until the owner is physically present.** Recorded 21 Oct on the
owner's instruction: *"I've organised a battery replacement by hanchu, but it will not be until I am
back. I cannot resolve the battery restart either until I am physically present."*

The owner returns **30 Oct**, so the bank is expected to be replaced on or after **31 Oct**: the system
runs battery-less for a further ~10 days and the trial stays paused for that whole window. **Nothing on
the board may assume a battery, a moving SoC, or a resumable trial before then.** No remote restart will
be attempted — LuxPower's W000 guidance (cable, battery brand, contact them) is exhausted, and the fault
is now a hardware replacement rather than a diagnostic problem.

Days **18 Oct – replacement date are void**: faulted, never scored, never counted by the Stage 1 gate.

**When the new bank is fitted, in this order:**
1. **Physical verification** (installer, `docs/installer-battery-fault-checklist.md`): CAN lead to the
   primary unit's CAN port, primary DIP `6:ON` / `1-5:OFF`, subordinate addresses, RS485 chain, all
   units powered in order (primary first).
2. **Live BMS proof, not absence-of-alarm**: `bmsCharge true`, `bmsDischarge true`, `maxChgCurr > 0`,
   `tBat` plausible (not the 0 °C seen throughout the fault), reported module count = 3, `W000`/`W004`
   closed. A closed event alone is not proof; the BMS permission flags are.
3. **SoC liveness for 24 h** before any day is scored — the gate must not see a frozen number twice.
4. **Deploy + migrate in one window**: live tree to merged `main`, then the history CSV migration, then
   confirm the heartbeat is green *before* the optimizer runs.
5. **Resume the jobs** in order: Pass 1 (02:00), Pass 2 (15:30), Trial Log (08:00); verify a row lands
   for the next operating day before leaving it unattended. Clear `.luxpower_known_outage.json` first.
6. **Clear the W000 mute** and confirm the single recovery notice fired.
7. **Calibration decision**: with the BMS link healthy a full-charge calibration is meaningful — but it
   is the inverter's periodic feature, not a HANCHU mode (HANCHU publishes none). Run it once after
   replacement to reset SOC, not as a fix.
8. **Re-baseline, do not back-fill**: the gate clock restarts on the first clean day. Void days stay
   void; nothing is reconstructed into the trial CSV.

**Effort:** ~1h of engineering around an installer visit. **Risk:** medium — it touches cron, the live
tree and the trial record in one window, which is why it is one runbook rather than four changes.

**Relapse 2, ongoing (recorded 2 Nov, updated 3 Nov):** the new bank came online 31 Oct 07:03,
charged to 69–70%, then dropped offline again by ~16:27 the same day. It flickered back briefly
(SoC 68 at 1 Nov 12:03) but W000 reopened at 13:18:23. As of **3 Nov 08:30 (day 17 of the outage)**
the SoC has been frozen at 68 % for **~44.5 h**, voltage at 52.2 V since 1 Nov 13:21, inverter
status `warning`. The booked window (`until: 31 Oct`) expired three days ago, so the system is
outside its suppression marker with no battery. This is the third bank outage of the fault and the
second failed bank in under three weeks: the liveness clock has reset again, and the return-to-service
plan still needs a **relapse path** (what to do if a freshly fitted bank drops within 24 h) plus a
HANCHU escalation card. No nod yet from the owner for any runbook amendment (P-42).

**Not yet accepted, needs a nod:** P-38 and P-39 (P-38 has since been delivered in PR #12).

**Also still unowned:** nothing on this board tracks the hardware escalation itself beyond the installer
checklist; the case follows the replacement booked with HANCHU.

### P-43 — Audit Forecast.Solar setup and calibrate the evening forecast separately

**Status: accepted (owner: "Agree to add task for evening shift").** Read-only review began 21 Oct.

The forced-discharge reserve protects the house from 19:00 to 02:00 using the solar forecast
multiplied by `solar_factor`. It uses the **same calibrated hourly curve** as the planner; the earlier
concern that the reserve used an uncalibrated curve was incorrect. The real limitation is that the
factor is a **single whole-day median** learned from completed parser-v2 trial rows, and currently
returns `1.0` because no qualifying days exist. That leaves the reserve on raw forecast values during
a known over-forecast period. In summer, however, there can be generation until ~21:00, so a seasonal
and time-of-day curve matters: over-crediting just 2 evening hours can lower the reserve too far.

**Live facts verified read-only (21 Oct):**

- Production entry `01M33W72VYB0GG6ZG729VB8KQ7`: **azimuth 180, declination 25, modules_power 4000,
  options empty** — no damping, **no inverter size**. Read from
  `/api/diagnostics/config_entry/<id>`; HA's azimuth scale is 0=N/90=E/180=S/270=W, and Forecast.Solar's
  API uses 0=south/+90=west, so HA 180 is a due-south plane.
- A second entry `01M33W7F1SAZJG7M0QZZCFAPMK` has the **same plane** and data frozen at 12–13 Oct with
  its entities disabled by the device registry: a stale duplicate. The planner already filters stamps
  by day, so it contributes nothing today. Delete only after checking dashboard/automation references.
- The LXP 3.6K cannot deliver more than 3600 W AC, but the plane is free to forecast up to 4000 W of DC
  output, so `inverter_size` is unset where it should cap unrealistic peaks.
- **Measured on 21 Oct (cloudy, so weather-confounded)**: forecast 4.425 kWh; actual hourly against
  forecast ran **0.14–0.43x through 07:00–11:00** and **1.57–1.59x through 13:00–14:00**. The residual
  error is a *shape* error (mornings over-predicted, afternoons under-predicted), not a uniform scale
  error. Two candidate causes: the array faces west of due south, or it is shaded in the morning —
  which are exactly what an azimuth change and `damping_morning` fix respectively.
- **Consequence for TASK-30:** the evening is *under*-forecast today, so setting
  `damping_evening` would shrink the 19:00–02:00 reserve the wrong way. Leave evening damping at `0`
  until evening-specific evidence exists; damping the morning is the candidate fix.

**Owner facts (21 Oct): 20 panels, split 10–10 east–west (approx); inverter 3600 W.**

That invalidates the single south plane outright: an east-west array produces a broad, late-peaking,
double-humped curve that no due-south plane can reproduce. Measured DC peak was **3789 W on 15 Oct**
while the plane claims 4000 W total, which a 4 kWp east-west array cannot reach in October — so the
configured `modules_power` is suspect as well. The inverter caps harvested energy regardless, which is
why `inverter_size` is now set to 3600 on the production entry: the cap models the physical limit.

**E/W experiment (production entry left as control):**

- baseline `01M33W72VYB0GG6ZG729VB8KQ7` — az180 / dec25 / 4000 W / **inverter 3600** (control)
- **EAST** `01M5F9K2EB0JZNVT7YCVQAZV0M` — az**90** / dec25 / **2000 W** (half the configured total)
- **WEST** `01M5F9K4DDRXFCVGXQK06D3G5B` — az**270** / dec25 / **2000 W**
- `logs/forecast_plane_groups.json` defines group **EW = EAST+WEST**, scored as a *sum* because the
  planner consumes the sum of all entries. Total kWp held constant at 4000 for the shape test, so any
  improvement is attributable to orientation alone.
- Stale duplicate entry `01M33W7F1SAZJG7M0QZZCFAPMK` deleted (owner approved).
- 21 Oct result: actual 2.31 kWh by 16:00 against 3.96 (south) and 3.56 (EW); **RMSE identical at
  0.194**, so one heavily clouded day cannot separate the orientations. Only accumulated days can.
- **Open contradiction on array size**: measured DC peak 3789 W (15 Oct) is unreachable for 4 kWp of
  east-west panels, implying the array is larger than the configured 4000 W — yet daily harvest
  (11.65 kWh on 19 Oct) is closer to what 4 kWp delivers. Panel nameplate wattage is required to settle
  whether `modules_power` is understated and how much the 3600 W inverter clips.
- Two probe bugs found and fixed before the data was used: hour buckets were UTC while forecast stamps
  are local (one hour out during BST), and a partial day held its last reading into the future.
- **No clear-sky day exists anywhere in the record (12–21 Oct).** Every day is spiky with passing cloud,
  so orientation cannot be fitted yet; a hand-rolled clear-sky irradiance model was tried and rejected
  because it implied an absurd 11–19 kWp, i.e. the model was wrong, not the array.
- The only model-independent fact: observed PV reached **3789 W**, above the 3600 W AC rating, so the
  sensor reads DC and the array is comfortably larger than 3.6 kWp. Anything beyond that is inference.
- Capacity is therefore **fitted, not assumed**: groups support `scales` (candidate installed kWp as a
  multiplier on the summed plane curve) and `cap_w` (inverter ceiling), so orientation and array size are
  estimated together from measured output once enough days accumulate.
- `tools/forecast_plane_probe.py` snapshots every entry's hourly curve per day and scores it against
  measured PV, splitting morning (07–11) from evening (16–21) so the two hypotheses separate.

**Do:**
1. Confirm the physical plane properties with the owner: panel count/kWp, compass bearing, tilt, and any
   tree/chimney shading (morning vs evening). Do not infer these from the forecast curve alone.
2. Keep the per-plane capture running daily and let the A/B/C scores accumulate; promote a variant to the
   production entry only when it beats the baseline on both mean bias and MAE across several days.
3. Set `inverter_size` to 3600 on the production entry once the plane itself is settled — it is a physical
   fact, not a fit, and only trims peaks the inverter cannot reach.
4. Fit the evening factor for **hours after the 16:00 peak window through 21:00** from accumulating
   hourly evidence, and feed it into `forced_discharge_reserve_soc()` with the monotonicity tests below.
5. Keep SoC, export and cash out of this fit: it is a PV-only forecast correction, independent of the
   dead battery. No inverter writes in this task.

**Acceptance:** a fixture covers an autumn no-evening-sun curve, a summer curve with generation
through ~21:00, and a forecast over-prediction near sunset; the fitted reserve is no less safe than
the conservative fallback. A live audit report lists plane settings and cites how each setting
matches the actual install. No HA or inverter mutation.

**Effort:** ~3h plus the UI settings/diagnostics review. **Risk:** low (read-only until separately
approved).

### Board state — 22 Oct 08:30 (daily review run TASK-29)

Everything in the 21 Oct afternoon burst was owner-driven (PRs merged from his GitHub, 21 Oct
13:30 – 22 Oct 01:06), not by the daily review. Verified facts now reflected in the board:

1. **Six review-accepted cards were delivered and merged**: P-37 (PR #20, live tree now
   `7313e9d` = `origin/main` — deploy parity holds), P-38 (PR #12 heartbeat, 19 clean hourly
   runs since), P-40 (`d7f0b39` tagged `stage2-allowlist-soc-limit-d7f0b39` on origin; note
   `d7f0b39` itself is NOT an ancestor of `main` — TASK-30's merged implementation came in via
   PR #16 on a separate lineage), P-41 (PR #14 + cron `7ffcd69b9010` daily 09:00; shadow
   capture row logged 21 Oct 13:35), P-39 (PR #15, faulted days quarantined from scoring),
   TASK-30 (PR #16; a follow-up write proof was recorded in `ae46806`).
2. **P-43 accepted and running**: per-plane probe cron `8d9a3e13be9b` (00:10 daily) ran once,
   ok; plane-model PRs #17/#18/#19 merged (capacity fitted from actuals, not nameplate).
3. **One thing needs the owner's confirmation**: `logs/luxpower_write_audit.log` shows an
   **inverter write test** on 21 Oct 13:51 (`HOLD_FORCED_DISCHG_SOC_LIMIT` 70→69, read-back
   verified, reverted to 70, collateral `HOLD_TIME` frame touched then restored). This is a
   write to the inverter during the declared W000 outage. It was followed by a dry-run proof
   commit `3b0592f` and doc `ae46806`, so it looks like the planned TASK-30 write-path proof —
   but the board cannot self-authorise an inverter write. Raised as P-44 (PROPOSED).
4. Nothing else broke in the last 24 h: HA sync green every 2 min (14,690 runs, streak 0),
   watch/alert and backup watchdog ok, three optimizer jobs still paused as designed, SoC
   frozen at 71% (HA last update 18 Oct 04:07 UTC = ~100 h frozen).

### Board state — 23 Oct 08:30 (daily review run TASK-29)

1. **First shadow score landed clean.** The 22 Oct 09:00 run (`7ffcd69b9010`) scored operating
   day 2026-10-21 as SHADOW: solar forecast 4.425 kWh vs actual 5.606 kWh (**-21.1%,
   under-forecast**), 47,340 s of holds, note `LONG_SAMPLE_HOLDS`. P-39 quarantine held —
   no faulted day entered the score file. Today's 09:00 run was pending at write time (08:30).
2. **Per-plane probe confirms the plane model.** The 23 Oct 00:10 run scored day 2026-10-22
   (actual 9.641 kWh): best group fit `EWx1.5/cap3600` at **-2.2%** vs the south baseline at
   **-19.9%** — the east-west plane model is materially better than the single-south assumption.
3. **Nothing broke in the last 24 h.** All jobs ok: HA sync every 2 min, watch/alert, backup
   watchdog, container watchdog, per-plane probe, shadow scoring. The three optimizer jobs
   remain paused by design; SoC frozen at 71% (HA last update 18 Oct 03:07 UTC, ~125 h).
4. **No new merges.** `origin/main` is still `7313e9d`; the 22 Oct board update (`7123262`)
   lives on this branch, parent = origin/main tip.

### Board state — 23 Oct (owner follow-up, same day)

1. **P-44 resolved by the owner** (Telegram): the 21 Oct 13:51 inverter write test
   (`HOLD_FORCED_DISCHG_SOC_LIMIT` 70→69→70, read-back verified, collateral frame restored) was
   **owner-authorized**, and verified-and-reverted one-shot write-path proofs are **allow-listed
   during declared outages**. Card moved PROPOSED → DONE.
2. **P-45 resolved by the owner**: `scripts-day3` (feature/p43-evening-forecast-calibration)
   pruned; worktrees are now exactly `scripts` (live) and `scripts-board` (board work). Branch
   kept. `tests/test_repo_boundary.py` re-run after the prune: ALL BOUNDARY CHECKS PASSED.
   Card moved PROPOSED → DONE.

### Board state — 25 Oct 08:30 (daily review run TASK-29)

FAULTED - day 8 of the W000 outage (last valid operating day 17 Oct). SoC frozen at 71%
(HA last update 18 Oct 03:07 UTC, ~173 h). Replacement on or after 31 Oct: 6 days remain.

1. **Third consecutive LARGE_MISS on the main shadow path.** The 24 Oct 09:00 run scored
   day 2026-10-23: forecast 7.634 vs actual 4.302 kWh (**+77.5% over**, `LARGE_MISS`).
   Sequence now: -21.1% / +64.1% / +77.5% - always over except day 21. The variance
   problem P-46 targets is confirmed with three points; it is not a one-off.
2. **The plane cross-check again exonerates the EW group.** For day 23 the plane probe's
   EWx1.25 fit was +4.7% while the main path was +77.5% - the main model said 7.6,
   the EW group said 4.5, actual was 4.3. Two independent days now show the divergence
   sits in the main path's own solar forecast, not in the plane scale factor.
3. **Day 24 (scored 26 Oct) will be a stress case:** the 00:10 probe measured only
   2.487 kWh actual and every variant over-forecast it (EWx1.25 +78%, south +63%).
   First all-variant-large-miss day; supports cumulative-MAE promotion, not per-day.
4. **Nothing new broke in the last 24 h.** Heartbeat tickers, HA 2-min sync, watch/alert,
   backup + container watchdogs all current; probe and shadow runs on schedule (00:10 /
   09:00); live tree `7313e9d` == `origin/main`; SoC readable (frozen, expected). All
   three optimizer jobs still paused by design. splice_v2 fence assert made dynamic.

### Board state — 24 Oct 08:30 (daily review run TASK-29)

FAULTED - day 7 of the W000 outage (last valid operating day 17 Oct). SoC frozen at 71%
(HA last update 18 Oct 03:07 UTC, ~148 h). Replacement on or after 31 Oct (owner returns
30 Oct): 7 days remain in the outage window.

1. **The shadow bias hypothesis is dead; the variance problem is real.** The 23 Oct 09:00
   run scored day 2026-10-22 as SHADOW: forecast 15.819 vs actual 9.641 kWh (**+64.1%,
   over-forecast**, note `LARGE_MISS`). Two scored days now pull in opposite directions
   (day 21: -21.1%; day 22: +64.1%), so a single-factor bias correction is the wrong tool.
2. **Cross-check that reframes the miss:** for the same day, the per-plane probe's best
   group fit (EWx1.5, merged code `7313e9d`) forecast **9.429 vs 9.641 actual (-2.2%)**
   while the main shadow forecast said 15.819. Same code revision, two forecast paths,
   6.4 kWh apart - the miss is in the main path, not in the plane fit. Raised as PROPOSED
   **P-46**.
3. **Per-plane day 23 flipped the scale pick:** actual 4.302 kWh; south_baseline -4.6%
   beat every EW variant (best EW was x1.25 at +4.7%). Cumulative 3-day mean |error|:
   EWx1.25 **10.9%** < EWx1.5 12.2% < south baseline 15.2%. The EW family still leads
   cumulatively, but the single-day argmin is unstable - a variant-promotion rule needs
   cumulative MAE + bias over several days, not one day's best.
4. **Nothing broke in the last 24 h.** Heartbeat tickers current (last success 24 Oct
   07:30 UTC); HA 2-min sync, watch/alert, backup and container watchdogs, per-plane probe
   and shadow scoring all ok. The three optimizer jobs remain paused by design; live tree
   `7313e9d` == `origin/main`; SoC readable (frozen, as expected). Worktrees are exactly
   `scripts` + `scripts-board` (P-45 verified live today).

## P-52 — CSV board authority and migration reconciliation

**Accepted 7 Nov:** owner instructed “Proceed with p52 then ask what else to work on”.
All 61 cards from `board/daily-review` at `bc6864a` are retained, including the
five missing from the main-only copy. P-53 keeps its verified DONE state and
watchdog evidence; no unrelated card state is changed by this work.

`board/tasks.csv` is authoritative. PLANS.md's fenced board is regenerated by
`tools/render_board_csv.py`; both historical renderer names now delegate to it.
The old `/tmp/board.txt` splicer is replaced by a CSV-backed compatibility entry.
Regression gates cover IDs referenced anywhere in this document, exact rendered
title/status content, lossless wrapping, duplicate IDs, refused card-erasing
writes, read-only checks, backups, and preservation of non-board prose.

The daily review brief is versioned in `docs/daily-kanban-review-prompt.txt`.
It preserves the review branch and merges remote review/main history instead of
resetting to main. Conflicts or divergence stop for explicit reconciliation;
no whole-file side selection, force-push or automatic reseeding is allowed.
The detailed workflow is in `board/README.md`. Scope is board/doc tooling only:
no planner, forecast, trial gate, cron pause state or inverter setting changes.

## Repo boundary

### P-37 — Extract non-optimizer tooling, and make repo membership a checked property

**Status: DONE (21 Oct).** Evidence: `tests/test_repo_boundary.py` passes over 36 tracked scripts
(9 reachable from cron, 36 classified); Nextcloud tooling now lives in `/opt/data/nextcloud-tools/`
with its own git repo and its own passing tests; the two prompt-driven Nextcloud jobs point at the
new home; `sync_nextcloud_log.py` is a documented shim because cron resolves `script` relative to
this directory; `whatsapp-bridge/` is gitignored with the rationale recorded. Full inventory in
`docs/script-inventory.md`. Raised 19 Oct; see below for why the R1–R7 round missed it. Not part of the R1–R7 refactor round; see "why it was missed" below.

`/opt/data/scripts` is not "the optimizer repo" in practice, it is a flat scripts directory that
happens to hold the optimizer. Of the 16 tracked `.py` files, only five are cron-executed and
optimizer-related, three are `.sh` wrappers for those, and the rest are unrelated tools:
`nextcloud_calendar.py` (a general CalDAV client needing a separate service credential),
`nextcloud_log_review.py`, `sync_nextcloud_log*.py`, `container_update_check.py`, `ha.py`,
`github_device_auth_poll.py`. Two of those (`container_update_check.py`, `sync_nextcloud_log.py`)
are **cron-executed**, so the directory is a live deploy target for more than one system.

**Do:**
1. Inventory every `.py` (tracked and untracked) and classify each by role: *cron-deployed*,
   *imported library*, *interactive tool*, *dead*. Record it in `docs/script-inventory.md` with the
   cron job id that runs it where applicable.
2. Extract the personal/Nextcloud tooling (`nextcloud_calendar.py`, the two `sync_nextcloud_log*`
   scripts, `nextcloud_log_review.py`) into its own repository/home. Keep the CalDAV client generic
   there; it must not be reachable from inverter-control code, which should not carry a credential
   path into an unrelated service.
3. **Cron coupling is the hazard, not the move.** Jobs resolve script filenames against
   `/opt/data/scripts` (`container_update_check.py` — "Container Update Watchdog";
   `sync_nextcloud_log.py` — "Nextcloud Log Sync for CrowdSec"), and cron executes the *working tree*.
   Any move must update `cron/jobs.json` in the same change, and must not be done via a branch
   checkout in the live tree.
4. Add `tests/test_repo_boundary.py`: for every tracked `.py`, assert it is either imported by a
   cron-run entry point or listed in an explicit allowlist with a role and an owner. A new stray
   script then fails a test instead of quietly joining the repo.
5. Resolve the still-open §3.6 question about `whatsapp-bridge/` (in the repo, or `.gitignore`).

**Out of scope, deliberate:** the separate idea of feeding calendar data into the load forecast
(occupancy, away periods, EV windows) is *not* this card. If it is ever built it belongs inside this
repo as a read-only `calendar_features` adapter with a cache so planning never blocks on network
auth — and with a fixture proving the features are stable when the calendar is unreachable.

**Risk:** low for the code (moves, no logic change); medium for operations because of the cron path
coupling in step 3. **Effort:** ~2h.

### Why the R1–R7 round did not catch it

It was seen — three times — and still not classified, because the round had no membership axis:

1. **The scope was complexity, not purpose.** PLANS.md describes the source as "an AST-metric review
   of the live revision with a manual read of the largest units". Selection therefore ranked files by
   size, duplication and hygiene *within the planner's execution path*. A 180-line standalone CLI
   scores well on all three: small, few dependencies, already docstringed. The metrics could not
   express "this file does not belong to this system".
2. **`nextcloud_calendar.py` is named three times in `docs/refactoring-review.md`.**
   §3.6 calls it "the documented CalDAV helper" among seven untracked scripts; §4.1 flags its unused
   `zoneinfo` import; §4.4 lists its `query_events` among the 23 functions missing docstrings. So it
   was read closely — but each of those findings is about the *file's quality*, not its *tenure*.
3. **§3.6's remedy settled the question in the wrong direction.** It proposed "add them to git (one
   commit, no logic change)". Tracking `nextcloud_calendar.py` made it a permanent member by default
   and closed the finding without ever asking whether it belonged. The one place membership *was*
   questioned was a directory — "decide deliberately whether `whatsapp-bridge/` belongs in the repo
   or in `.gitignore`" — and that is still open today.
4. **Duplication was the only route by which non-optimizer code entered scope.** R6/TASK-26
   consolidated "the two Nextcloud log report generators", which proves Nextcloud-adjacent code was
   fair game — but only via the `generate_report`/`load_a` twin analysis. A CalDAV helper with no
   twin had nothing to be deduplicated against, so no card was generated for it.
5. **The round's success criterion was behaviour-preservation with a golden planner output.** That is
   the right rule for a live control path, and it also means anything outside the planner has no
   fixture to fail and no golden output to protect. Files with no planner footprint were
   structurally invisible to the exit criteria.

**Root cause, one line:** the round asked "is this code good?" on three well-chosen axes and never
asked "is this code part of this system?" — and its one attempt to raise that question was answered
with version control instead of classification. Step 4 above (a boundary test) is the durable fix:
it converts a judgement that was never made into a check that fails by default.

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

### TASK-10 - Expectation-vs-Actual Trial Harness (Stage 0) - HALTED
Read-only harness (`luxpower_optimizer_trial_log.py`, `luxpower_trial_log.sh`) logging one row per
operating day (02:00 -> 02:00): forecast vs actual solar, predicted vs actual SoC@15:30, peak-window
export, exported-energy leakage outside 16:00-19:00, evening SoC floor breach, expected vs realised
cash. Cron job `63a580a194b9` runs daily at 08:00 and prints a `stage1_gate: N/4 days` line.
**Halted 18 Oct 06:29 with both passes, at the owner's instruction while the battery BMS link was
down (`W000`). Last logged day is 17 Oct. Do not re-enable before the fault clears.**

Known fail-open defects to fix with P-36: `min_value_between` returning `None` is rendered as
"floor ok" rather than unknown, a missing Pass 2 row becomes `expected_export = 0.0`, and
`expected_soc_1530` is taken from the history CSV's `virtual_soc` (37.0 for 18 Oct) while the plan
artifact's `expected_soc_1530` was 62.4 - two different quantities under one label.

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
Implementation `d7f0b39` (six-setting allowlist) is on `origin/feature/stage2-allowlist-soc-limit`
with no PR yet; nothing can be exercised while the trial is halted and no writes are permitted.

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
