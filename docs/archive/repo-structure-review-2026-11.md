# Repository structure and test-practice review — 10 Nov 2026

Archived 19 Nov 2026. Every step of the six-step plan in section 5 has landed:
`bin/` and `src/luxpower/` exist, the ops scripts and their cron jobs live
outside this repo, the tests are pytest, and the CSV board is gone. The
proposed layout below is the layout that was built.

> **Status, 12 Nov 2026:** the sequencing in §5 is superseded by the TASK-35 split
> (TASK-58..61 on the board); the findings and the target layout in §4 still stand.
> Counts re-measured on 12 Nov: 16 root `.py` (15 modules plus the `sync_nextcloud_log`
> shim), 14 cron jobs carry a script, board tooling 696 code + 465 test lines, planner
> 800 lines. The `<300 lines of board tooling` target in §5 is dropped: after deleting
> `parse_legacy_board` and the three shims it is 579, and the rest is the P-52 guards.

Owner's question: the repo looks messy — npm logging material that has nothing to do with the
solar optimiser, poor directory structure, no clear entry point, unclear which files matter, and
test practice that does not look like TDD, in a repository that has grown too big for an algorithm
that is not complicated.

This review answers that with measurements. Nothing was moved, renamed or refactored to produce
it: the deliverable is findings plus a sequenced plan, and the plan waits for approval.

## Revision under review

- Live deploy tree `/opt/data/scripts`, branch `main`, `1c798dd` (this is the revision cron runs).
- 71 tracked files; 11,932 tracked Python/sh lines.
- 85 commits, 10 Oct – 10 Nov 2026.

Method: `git ls-files` inventory, the AST readability metrics script
(`docs/refactoring-review.md` method, re-run on this revision), an import-graph coverage map built
from the suites, `git log --name-only` for test/code chronology, and `/opt/data/cron/jobs.json` for
the real entry points.

## 1. Baseline numbers

| Bucket | Files | Lines |
|---|---|---|
| Product scripts (root `.py`/`.sh`) | 17 | 5,023 |
| Test suites (`tests/`) | 25 | 6,080 |
| Tooling (`tools/`) | 12 | 2,035 |
| Documentation (`README.md`, `PLANS.md`) | 2 | 1,112 |
| Documentation (`docs/`) | 7 | 1,022 |

The test tree is larger than the product tree. Five product files are over 400 lines; the largest
is `luxpower_optimizer.py` at 809 lines with `run_optimization()` at 246 lines (`:556`).

## 2. What the repository actually contains

Three unrelated systems share one flat root and one cron table:

| Domain | Files | Lines | Cron |
|---|---|---|---|
| Solar planner and trial measurement | `luxpower_optimizer.py` (809), `luxpower_common.py` (400), `luxpower_optimizer_trial_log.py` (485), `luxpower_sim_pass1.sh`, `luxpower_sim_pass2.sh`, `luxpower_trial_log.sh` | 1,694 + wrappers | 3 jobs |
| Forecast evidence (solar-only scoring) | `forecast_live_shadow.py` (622), `luxpower_shadow_forecast.py` (281), `tools/forecast_plane_probe.py` (345), `forecast_daily_review.sh`, `forecast_plane_probe_daily.sh` | 1,248 + wrappers | 2 jobs |
| Telemetry, alerts, reporting | `luxpower_ha_sync.py` (399), `ha.py` (62), `luxpower_watch.py` (191), `luxpower_trial_heartbeat.py` (616), `generate_solar_charts.py` (421) | 1,689 | 3 jobs |
| **Unrelated homelab operations** | `backup_watchdog.py` (107), `container_log_watchdog.py` (233), `container_update_check.py` (243), `github_device_auth_poll.py` (77), `sync_nextcloud_log.py` (13) | **673** | **4 jobs** |
| Board tooling | `tools/kanban.py` (435), `tools/render_board_csv.py` (187), 4 legacy shims, 5 manual probes | 2,035 | 1 job |

So "the optimiser repo" is roughly 4,600 lines of solar code plus 673 lines and four cron jobs of
homelab operations that have nothing to do with solar: containers, backups, GitHub device auth and
Nextcloud log shipping.

## 3. Findings

### (a) Production risk — credentials, and the card that tracked them is gone

A literal portal username and password are still embedded as fallbacks in four tracked files:

- `luxpower_ha_sync.py:44-45`
- `luxpower_watch.py:42-43`
- `tools/probe_write_path.py:58-59`
- `tools/test_write_propagation.py:67-68` (indirectly, via a `literal()` helper for `LUX_USER`/`LUX_PASS`)

All four are `os.environ.get(...) or "<literal>"` — the environment wins when set, the literal is the
fallback. The literals have been in git history since the initial commit `75c69f7` (10 Oct).

The card that tracked this, **TASK-14 "Credential Relocation to env file"**, was retired on 8 Nov in
`99e41b4` ("docs(board): retire TASK-14 at owner request") with no note recording why and no code
change. `README.md:98-100` still describes the same literals as "a known defect (TASK-14)", so the
repository now points at a card that no longer exists while the defect is unchanged.

This is the highest-value finding in the review. Deleting the lines does not remove the values from
history; the only real remediation is rotating the credential and loading it from an env file, and
that is an owner action.

### (b) Structure

1. **Flat root, three domains.** 24 entries at the repository root, 15 importable modules side by
   side with `tests/`, `tools/`, `docs/` and `board/`. Nothing in the layout says which file is the
   planner, which is a library, and which belongs to container operations.
2. **The npm material you saw is a Node application inside the deploy tree.**
   `whatsapp-bridge/` (208 KB, 13 entries, `package.json` + `package-lock.json`, 6 `*.test.mjs`
   suites) sits in `/opt/data/scripts` — the directory cron executes from — although `.gitignore`
   records the P-37 decision that it is "not part of this system". It was never tracked, so it is
   absent from git history, but it is present in the deployed tree and in every local listing,
   review and backup. It was excluded from the repository on paper and never moved off disk.
   Separate from that, `container_log_watchdog.py` (233 lines) exists to babysit *container* logs —
   crowdsec and nginx-proxy-manager — which is why npm/Node appears in the ops code and the board
   as well.
3. **No single entry point, and the map is a snapshot.** Thirteen script-based cron jobs (eight
   `*.py`, five `.sh` wrappers) are the real entry points, documented only in a README table that is
   already stale: it lists the hourly watcher as **paused** (`README.md:70`) when it has been enabled
   again since this morning, and it says nothing about the pass scripts' resume conditions.
4. **`PLANS.md` is four documents.** 924 lines on `main` (1,219 on the board branch) acting as plan,
   decision log, daily-review history and rendered board. It is the largest single file in the repo
   and the least skimmable.
5. **Thirty-two `*.bak.*` files** are sitting in the deployed tree, ignored but present, from
   in-place edits over the last month. They make `ls` unreadable and every backup sweep ambiguous.

### (c) Test practice

1. **The chronology is not test-first.** 85 commits; 39 touch tests; only **3** are test-only, and
   none of those is a red test written before an implementation:

   | commit | date | what it added |
   |---|---|---|
   | `17cf5d2` | 17 Oct | golden planner fixture + harness (a safety net for refactoring, added before the R1/R2 work — the closest thing to test-first here) |
   | `d5e7ad5` | 28 Oct | a timezone pin in an existing probe test |
   | `9b2be83` | 10 Nov | one line in the repo-boundary allowlist |

   The other **36** commits land implementation and tests together, and the initial commit `75c69f7`
   added the whole suite and its tests at once. So: tests exist, and several are genuinely good, but
   the repository has no evidence of the red-green loop anywhere except the golden fixture.
2. **The suites are scripts, not tests.** No `pytest`, no `conftest.py`, no `requirements.txt` or
   `pyproject.toml`. Each suite is a standalone program with its own `check()` counter and a single
   `main()`; the largest is 524 lines (`tests/test_trial_heartbeat.py:103`), followed by 240 lines
   (`tests/test_luxpower_optimizer.py:24`) and 237 lines (`tests/test_ha_sync_guard.py:60`). A failure
   inside one `main()` gives you a line number in a 500-line function and no way to run a single
   case.
3. **Freshly added suites follow the same shape.** The watch contract suite added today
   (`tests/test_luxpower_watch.py`, 145 lines) is a script with a `check()` counter, because that is
   the local convention. It is consistent, and it is still not a unit-test framework.
4. **Four product modules have no suite at all:** `backup_watchdog.py`, `container_update_check.py`,
   `generate_solar_charts.py`, `github_device_auth_poll.py`. `ha.py` is exercised only indirectly.
   The planner and the trial log are well covered (8 and 5 suites respectively); the operational
   edges are not.
5. **What is good and should survive any restructure:** the golden planner fixture
   (`tests/test_planner_golden.py` + `tests/fixtures/planner_golden.json`) is a real behavioural net
   and has already caught regressions; `tests/test_repo_boundary.py` enforces that every tracked
   script is either reachable from cron or explicitly classified; and the suites are stdlib-only,
   so they run anywhere with no install step.

### Verdict on "too big for what it is"

The algorithm itself is not the problem: `luxpower_optimizer.py` (809) + `luxpower_common.py` (400)
+ `luxpower_optimizer_trial_log.py` (485) is 1,694 lines for plan-today, measure-today and score-the
-gate, which is a reasonable size for what it does. The bulk is *around* it: 1,248 lines of forecast
evidence, 1,689 lines of telemetry/alerting/reporting, 673 lines of unrelated container operations,
2,035 lines of board tooling, 6,080 lines of test scripts, and 2,134 lines of prose. The repository
is not too big because the optimiser is complicated; it is too big because four systems and a task
board all live at one address.

## 4. Proposed target layout

```
luxpower-optimizer/
  bin/                  # cron entry points only - one thin main() per job
    pass1.py  pass2.py  trial_log.py  heartbeat.py  watch.py
    ha_sync.py  shadow.py  plane_probe.py  forecast_review.py  charts.py
  src/luxpower/         # importable library, no CLI
    planner.py  forecast.py  common.py  ha.py  sync.py  watch.py
    heartbeat.py  trial_log.py  shadow.py  charts.py
  ops/                  # not solar: candidates to leave this repo entirely
    backup_watchdog.py  container_log_watchdog.py
    container_update_check.py  github_device_auth_poll.py  sync_nextcloud_log.py
  tests/                # pytest, one file per module, golden fixture kept
  docs/  board/
  README.md             # what runs when, the repo map, and the deploy rule
```

Three rules that make it smaller as well as tidier:

1. **`bin/` is the only thing cron names.** A job's `script` becomes `bin/pass1.py`, so the entry
   points are enumerable from the cron table and from one directory listing.
2. **`src/luxpower/` has no `__main__`.** Anything with a CLI lives in `bin/` and calls the library,
   which is what makes the library testable without a subprocess.
3. **`ops/` is explicitly not solar.** The five operational scripts (673 lines, four cron jobs) move
   there first and leave the repository later, once their jobs run from their own directory.

`whatsapp-bridge/` moves out of the deployed tree entirely (`/opt/data/whatsapp-bridge/`), and the 32
`.bak` files are deleted (they are ignored, so this costs no history).

## 5. Sequenced plan, PR-sized, lowest risk first

Every step keeps `tests/test_planner_golden.py` byte-identical and ends with the full suite green.

| # | Step | Risk | Cron impact | Verification |
|---|---|---|---|---|
| 1 | This document; fix the README's stale job table and the dangling TASK-14 reference; add a repo map section; delete the 32 `.bak` files; move `whatsapp-bridge/` out of the tree | none (docs + untracked files) | none | `git status` clean, board gates unchanged |
| 2 | Move the five `ops/` scripts into `ops/` and repoint their four cron jobs; update `tests/repo_boundary_allowlist.json` in the same commit | low | 4 `script` paths change | one job fired manually per script, `last_status ok`, output identical to before |
| 3 | Introduce `src/luxpower/` + `bin/`, move the 15 root modules, rewrite imports, repoint all 13 script-based cron jobs in one atomic change | medium — this is the deploy | all paths change | full suite, golden byte-identical, each job fired once, `next_run_at` sane |
| 4 | Credentials: read `LUX_USER`/`LUX_PASS` from `/opt/data/.luxpower.env`, delete the literals, then **you rotate the portal password** (history rewrite is optional; rotation is the fix) | medium, owner action | none | grep shows no literals; each job reads the env file; portal call succeeds with the new credential |
| 5 | Tests to pytest: one file per module, keep the golden fixture, add suites for the four uncovered modules | low | none | `pytest -q` green; each new suite observed failing against a deliberately broken copy |
| 6 | Planner decompose (existing TASK-24 R4) once 3 and 5 have landed | medium | none | golden fixture byte-identical |

Steps 1 and 2 are safe to run now. Step 3 is the one to schedule deliberately: cron executes the
working tree, so moving files *is* a deployment, and the cron runner resolves relative script paths
under `/opt/data/scripts` only — a `bin/…` path is legal, but each job's `script` field must be
updated in the same commit or it stops dead with "Script not found".

## 6. What this review did not change

No code moved. No test edited or added. No cron job touched. No credential read, printed or altered.
`main` is still `1c798dd` and the deployed tree is untouched; the only artefact is this document on
branch `docs/repo-structure-review`.
