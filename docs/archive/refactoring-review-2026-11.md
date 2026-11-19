# Codebase Refactoring Review — Readability Focus

Archived 19 Nov 2026. This review was written before the TASK-35..61
restructure; the root modules and filenames it names (`luxpower_optimizer.py`,
`generate_solar_charts.py`, `luxpower_db.py`) no longer exist. Kept for the
reasoning, not as a description of the tree.

> **Historical review, not a current inventory.** This records the state at
> revision `11ced81`; the line numbers, branch, findings and proposed schedules
> below describe that snapshot; its recommendations are superseded. The
> deployment checkout stays on `main` and changes use separate worktrees.
> The old worktree paths in the review are historical, not current guidance.
> For current boundaries see the [script inventory](../script-inventory.md) and
> the [README](../../README.md); consult the board for current task status.

**Revision reviewed:** `feature/stage1-twin-accuracy` @ `11ced81` (cron's checkout at the time).
**Scope:** `/opt/data/scripts` — 19 Python files, ~3,100 lines.
**Method:** AST metrics over every file (function span, nesting depth, argument count, docstring
presence, line length, trailing whitespace, unused imports, cross-file duplication), then a manual
read of the largest units. No reformatting was applied. This answers **TASK-9** (Architecture Review
& Refactoring Assessment) on the kanban board.

**Ground rule for everything below:** readability changes must be behaviour-preserving and land with
the four existing suites green. Two items are *not* readability-only and are flagged as decisions.

---

## 1. Baseline metrics

| File | Lines | Funcs | Longest function |
| :--- | ---: | ---: | :--- |
| luxpower_optimizer.py | 687 | 17 | `run_optimization()` **235 lines**, depth 4 |
| nextcloud_log_audit.py | 420 | 9 | `audit()` 99, `generate_report()` 83 |
| generate_solar_charts.py | 414 | 4 | `generate_html_dashboard()` **231 lines**, `fetch_data()` depth 6 |
| luxpower_optimizer_trial_log.py | 308 | 9 | `evaluate()` 104 |
| container_update_check.py | 243 | 8 | `check_updates()` 61, depth 4 |
| tests/test_luxpower_optimizer_forecast.py | 230 | 8 | `run_calibration_tests()` 66 |
| luxpower_ha_sync.py | 222 | 5 | `sync_luxpower()` 82 |
| luxpower_common.py | 184 | 12 | (healthy — 12 small functions) |
| tests/test_luxpower_optimizer.py | 182 | 1 | `run_tests()` **157 lines** |
| nextcloud_log_review.py | 181 | 3 | `analyze_logs()` 80, `generate_report()` 58, depth 5 |
| nextcloud_calendar.py | 180 | 4 | `query_events()` 51, 6 arguments |
| tests/backtest_twin_accuracy.py | 161 | 4 | `main()` 50 |
| tests/test_luxpower_optimizer_trial_log.py | 143 | 3 | `run()` 99 |

Repo-wide: **23 functions over 15 lines with no docstring**, **83 lines over 100 characters**
(worst 249 and 246, both in tests), **59 blank lines carrying trailing whitespace**, and **5 unused
imports**.

---

## 2. P1 — must fix (production risk, not cosmetic)

### 2.1 Cron executes the working tree, and a branch switch silently changes production code

**What happened:** `git checkout -b <branch> main` rewrote the working tree to `main`'s content. Both
optimizer cron jobs and the 08:00 trial-log job execute **files in `/opt/data/scripts`**, not a commit
range. The result for the several minutes until I re-read the file: `luxpower_common.py`,
`luxpower_optimizer_trial_log.py` and
`luxpower_trial_log.sh` were absent (the 08:00 harness would have failed outright), and
`luxpower_optimizer.py` silently reverted to the pre-Stage-1 version — stale-forecast parser,
`MIN_BUFFER_PERCENT = 15.0`, no plan artifact. Nothing alerted; only my own re-read caught it.

**Fix:**
1. **Keep the main checkout on the live branch.** All other branches are worked in **git worktrees**
   (`/opt/data/scripts-review`, already created). The live tree never moves.
2. **Stamp the code version into every artifact.** `run_optimization()` writes branch + short commit
   (`git rev-parse --short HEAD`, `git branch --show-current`) into the plan artifact and the
   `luxpower_optimizer_history.csv` row, and the trial harness records it too. Then "which code
   produced this row" is answerable from the data.
3. Optional guard: the cron wrappers abort if the tree is not on an expected branch.

Item 2 also removes a real ambiguity in the current trial data: rows logged before/after the parser
fix differ in *which code* produced them, and only `forecast_parser_version` records that — the
commit is a stronger, universal marker.

### 2.2 Pass 1 publishes fields whose values are untrue, not merely zero

`run_optimization()` Pass 1 record (`luxpower_optimizer.py:560-561`):

```python
"exportable_surplus_kwh": 0.0, "export_target_watts": 0,
"arbitrage_viable": True, "estimated_savings_gbp": est_savings,
```

Pass 1 has no export logic at all — it plans a morning grid charge under the spend-minimisation
policy. Writing `arbitrage_viable: True` asserts a judgement that was never made, and `0`/`0.0`
assert "we calculated zero export" rather than "not applicable". Anything reading the CSV (including
the Stage 0 harness) cannot distinguish the two.

**Proposed:** use `None` for not-applicable fields in Pass 1, and keep `arbitrage_viable` only where
it is actually computed (Pass 2, line 625).

**Decision needed:** the Stage 0 harness reads this CSV, and the 17-23 Oct trial window is
mid-flight. Either (a) defer to after the window, or (b) add *new* columns (`not_applicable` markers)
and leave the existing ones untouched so the running series stays comparable. Recommendation: **(b)**
— the trial's integrity matters more than tidiness this week.

### 2.3 Safety-relevant magic numbers are unnamed

Every one of these is either a safety margin or a policy threshold, and none is named:

| Where | Literal | What it means |
| :--- | :--- | :--- |
| `:594` | `5.0` | drift threshold that triggers the calibration loop (duplicated from the Stage 1 gate) |
| `:492` | `0.1` | grid-charge search step, kWh |
| `:375,499,537,603` | `0.5` | default hourly load when history has no sample |
| `:607` | `3.0` | hours assumed for spreading export |
| `:607` | `0.5` | minimum exportable energy worth bothering with |
| `:373` | `range(2, 22)` | simulation window |
| `:535` | `range(5, 16)` | "simulate forward to 15:30" |

The `5.0` is the worst: the same concept already has a name in the Stage 1 gate path, so the
threshold can drift apart in two places. Extract `DRIFT_THRESHOLD_PCT`, `CHARGE_SEARCH_STEP_KWH`,
`DEFAULT_HOURLY_LOAD_KWH`, `EXPORT_SPREAD_HOURS`, `MIN_EXPORTABLE_KWH`, `SIM_DAY_WINDOW`,
`SIM_MORNING_END_HOUR` next to the existing constants at the top of the file.

### 2.4 One decision split across two conditionals

`if not feasible:` appears at `:513` (build the fail-safe plan) and again at `:528` (compute
`pass_status`), with the feasible branch interleaved. Merge into one `if not feasible: ... else: ...`
so the infeasibility path is read in one place.

---

## 3. P2 — structural (the real readability win)

### 3.1 `run_optimization()` — 235 lines doing six jobs

Lines `445-679` currently perform: timestamped backup; physical-SoC fetch + API-timeout fallback
record; tariff and forecast/calibration loading; Pass 1 planning *or* Pass 2 planning; trajectory
simulation; virtual-state persistence; record construction; plan-artifact construction; CSV logging;
three HA sensor publishes.

Proposed decomposition, all pure except the thin shell:

```python
def required_grid_charge_for(start_soc, solar, load, k_solar) -> float | None
def simulate_soc_trajectory(start_soc, solar, load, k_solar, until_hour) -> float
def build_pass1_plan(...) -> Plan     # no I/O
def build_pass2_plan(...) -> Plan     # no I/O
def build_plan_artifact(plan, forecast_detail, ...) -> dict   # shared keys in ONE place
def publish_status_sensors(ha_env, record) -> None
def run_optimization(mode, dry_run) -> dict   # ~40 lines of orchestration
```

The key extraction is `build_plan_artifact`: the two plan dicts (568-586 and 635-654) share ~15 keys
written twice.

### 3.2 The two record/plan literals duplicate ~15 keys and can already drift

Both branches hand-build records and plans with the same key names. They have **already diverged**:
Pass 1's plan carries `previous_virtual_end_of_day`, Pass 2's carries `observed_soc_1530`; Pass 1's
record has no `soc_drift_percent`/`calibration_event`. Nothing documents which keys are guaranteed
present, so the CSV schema exists only as 20 strings in `log_execution_csv` (`:420-427`) — a third
copy of the same knowledge.

Proposed: a `Plan` dataclass (or a `PASS_COMMON_FIELDS` dict plus per-mode extras) with the CSV
header derived from the dataclass fields. That makes the schema single-sourced and turns a missing
key into a construction error instead of a blank CSV cell.

### 3.3 Cross-file duplication of Home Assistant primitives

Near-verbatim copies, confirmed by diff:

| Function | Copies | Difference |
| :--- | :--- | :--- |
| `publish_mqtt_sensor()` | `luxpower_optimizer.py:147` (52 lines), `luxpower_ha_sync.py:50` (54 lines) | 12 diff lines, mostly parameter naming (`ha_env`/`ha_config`, `HA_URL`/`url`) |
| `update_ha_sensor()` | `luxpower_optimizer.py:200`, `luxpower_ha_sync.py:105` | same body |
| `load_ha_env()` | `luxpower_optimizer.py:136`, `generate_solar_charts.py:22` | same parse loop, different return shape |

`luxpower_common.py` exists and is already the shared home for this kind of primitive — but it is
currently only used by the *new* code. Move all three there (`load_ha_env`, `update_ha_sensor`,
`publish_mqtt_sensor`, plus a small `ha_get_json()` used by both the SoC fetch and the dashboard
fetcher) with an accept-both-shapes shim if needed, and delete the copies.

### 3.4 `generate_html_dashboard()` — 231 lines

Almost entirely one f-string containing an HTML document with inline CSS and a chart config
(`:191-409`). It cannot be read, diffed or previewed without scrolling through the whole function, and
editing CSS means editing Python. Extract to `templates/dashboard.html` with `{{placeholders}}` (or
split into `_DASHBOARD_CSS` / `_DASHBOARD_JS` / section builders). Also `fetch_data()` (`:36`) reaches
nesting depth 6 across 98 lines — flatten the per-sensor loops into a `fetch_sensors(names) -> dict`
helper.

### 3.5 Two Nextcloud log report generators

`nextcloud_log_audit.generate_report()` (83 lines) and `nextcloud_log_review.generate_report()`
(58 lines, depth 5) produce overlapping reports from overlapping inputs, in two files that both also
define `audit`/`analyze_logs`. Either consolidate into one module with a format parameter, or state
clearly in each module docstring what it is for and why both exist. `nextcloud_log_review.py` also
has an unused `sys` import — a sign it was copied from the other file.

### 3.6 Seven live scripts are not tracked by git at all

`git status` in the live checkout lists **8 untracked entries**:

```
container_update_check.py   github_device_auth_poll.py   ha.py
nextcloud_calendar.py       nextcloud_log_review.py
sync_nextcloud_log.py       sync_nextcloud_log_loop.py   whatsapp-bridge/
```

These are live tools — `nextcloud_calendar.py` is the documented CalDAV helper, `ha.py` wraps Home
Assistant, `container_update_check.py` is a monitoring script — with **no version history, no diffs,
and no backup beyond whatever the filesystem gives them**. They are excluded from every review,
including this one's duplication analysis (the `generate_report`/`load_a` overlaps above are worse
than reported because `nextcloud_log_review.py` and `nextcloud_calendar.py` are untracked copies of
patterns that also exist in tracked files). They are also invisible to the branch/worktree safety
argument in §2.1: a `git checkout` neither breaks nor protects them.

**Proposed:** add them to git (one commit, no logic change), decide deliberately whether
`whatsapp-bridge/` belongs in the repo or in `.gitignore`, and add a `.gitignore` for the true
runtime artefacts (`logs/`, `.virtual_battery_state.json`, `backups/`, `__pycache__`) so
`git status` is meaningful again — right now a genuine new untracked file is indistinguishable from
the permanent noise.

---

## 4. P3 — polish (cheap, do in one pass)

1. **Unused imports** — `luxpower_optimizer_trial_log.py:22` (`json`),
   `luxpower_ha_sync.py:12` (`time`), `luxpower_watch.py:20` (`tempfile`),
   `nextcloud_log_review.py:5` (`sys`), `nextcloud_calendar.py:13` (`zoneinfo`).
2. **59 blank lines with trailing whitespace**, 19 of them in `luxpower_optimizer.py`
   (`113,117,451,483,491,495,512,532,544,552,554,587,...`) — visible in every diff.
3. **83 lines over 100 characters.** Worst: `tests/test_nextcloud_log_audit.py:77-78` (249, 246),
   `luxpower_optimizer.py:596` (the calibration print), `:607`, `:603`, `:519`, `:525`,
   `generate_solar_charts.py:323,324,361`, `github_device_auth_poll.py:51`. Wrap the plausibly
   long-lived ones (library code); test assertion strings can stay.
4. **Missing docstrings** on 23 functions over 15 lines — worst offenders are the ones a newcomer
   reads first: `publish_mqtt_sensor`, `update_ha_sensor`, `sync_luxpower`, `check_updates`,
   `analyze_logs`, `query_events`.
5. **Names.** `s` and `l` for hourly solar and load (`:375,499,537`), `k_solar = solar_factor`
   (`:480`) — an alias for a name already good enough; use one. `anchor_source = "physical"` (`:481`)
   is a constant written into two dicts, which suggests a field that no longer varies: keep it for the
   artifact (Stage 2 will read it) but assign it once at module level.
6. **Tests as one long function.** `tests/test_luxpower_optimizer.py:23 run_tests()` is 157 lines and
   `test_luxpower_optimizer_forecast.py`'s two driver functions total 124 — one failure prints, but
   the failure is not localised. Split into one function per check so a regression names itself.

---

## 5. Deliberately *not* changing

- **The `for target_charge in [x * 0.1 ...]` linear search** (492-511). It looks naive, but the
  trajectory it guards is monotonic in the charge target, so the first feasible value is the answer;
  a bisection rewrite would be faster and *less* obviously correct. Extract it as a named function
  with a docstring, keep the algorithm.
- **`dry_run` threading.** Tempting to hide behind strategy objects, but its semantics are genuinely
  load-bearing (it selects `CALIBRATED_DRY_RUN_SUCCESS`, changes which SoC is recorded). Keep it
  explicit; just rename to make the *effect* obvious and document the three behaviours.
- **Independent test suites per script** rather than one framework — fine, they are run by
  hand/cron and the zero-dependency constraint is deliberate.
- **`k_weather = 0.95` removal is already done** (Stage 1 replaced it with the calibration factor).

---

## 6. Proposed sequence (each step = one branch + PR, suites green before and after)

| Step | Content | Risk | Effort |
| :--- | :--- | :--- | :--- |
| **R1** | §4 polish: unused imports, whitespace, long lines in library code, docstrings, one-name-per-concept | none (no logic touched) | ~1h |
| **R2** | §2.3 + §2.4: named constants, merge the two infeasibility branches | low, but it moves safety thresholds — tests must pin the values | ~1h |
| **R3** | §3.3: de-duplicate HA primitives into `luxpower_common.py`, delete copies | medium — both cron scripts import it | ~1.5h |
| **R4** | §3.1 + §3.2: decompose `run_optimization`, single-source the plan/record schema | medium-high — the only place that writes planner state | ~3h |
| **R5** | §3.4: dashboard template extraction | low (visual — needs a before/after screenshot diff) | ~1.5h |
| **R6** | §3.5: Nextcloud report consolidation | low | ~1.5h |
| **R7** | §2.1: version stamping + worktree discipline (partially done: worktree exists) | low | ~0.5h |

Ordering note: **R2/R3/R4 touch the live planner.** They must not land during the 17-23 Oct trial
window unless Gerald accepts a discontinuity in the series — the safest window is 22 Oct onwards,
after the gate decision. R1, R5, R6 and the worktree half of R7 are safe at any time.

## 7. Kanban

- **TASK-9** (Architecture Review & Refactoring Assessment) — this document completes the review half;
  the implementation half becomes R1-R7 below.
- New cards proposed: **TASK-21** polish pass (R1), **TASK-22** named thresholds & infeasibility
  merge (R2), **TASK-23** HA primitive de-duplication (R3), **TASK-24** `run_optimization`
  decomposition (R4), **TASK-25** dashboard template (R5), **TASK-26** Nextcloud report consolidation
  (R6), **TASK-27** code-version stamping (R7).
- TASK-24 blocks Stage 2's executor work in one direction only: the plan artifact schema is R4's
  output, and Stage 2 consumes it — so R4 should land before TASK-16 (dry-run executor) if both are
  in flight.
