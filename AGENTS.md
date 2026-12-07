# AGENTS.md — luxpower-optimizer

Read this before touching anything here. It is the brief for any coding agent
(Hermes, agy/Antigravity, Codex, Claude Code) working in this repository.

## Ground rules

1. **This tree is the deployment.** `/opt/data/scripts` is executed directly by
   cron; the working tree *is* the running code. Keep it checked out on `main`
   and clean. Do experiments in a worktree:
   `git worktree add /opt/data/scripts-<topic> -b <branch> origin/main`.
2. **No inverter or device writes.** Read-only only: HA REST GETs, HA WebSocket
   reads, and the LuxPower portal read path. `WRITE_ALLOWLIST` in
   `src/luxpower/optimizer.py` names the six approved write categories; exercising
   them is an owner-only, supervised act.
3. **The trial is read-only until the bank is replaced.** Stage 2 must not write
   to the inverter: P-62 (HANCHU whole-bank swap) and P-42 gate that, supervised
   and owner-only. The read-only readers are enabled and running: HA sync every
   2 m, Pass 1 `0 2 * * *`, Pass 2 `30 15 * * *`, trial log `0 8 * * *`, and the
   hourly heartbeat, which resumed on 19 Nov 2026 08:13. The active-event watcher
   stays disabled (owner decision, 11 Nov 18:15). Do not re-enable, reschedule or
   "just test" a cron job without the owner asking for it.
4. **Credentials live in env files, never in code:** `/opt/data/.homeassistant.env`,
   `/opt/data/.luxpower.env`, `/opt/data/.nextcloud_dav.env`. Never print a
   value, never add a literal.

## Gates — all must pass before a PR

```bash
/opt/data/venvs/luxpower-tests/bin/python -m pytest -q        # full suite
/opt/data/venvs/luxpower-tests/bin/python tests/test_repo_boundary.py
```

- **Baseline is an invariant, not a number.** `0 failed` and exactly `1
  skipped` (the frozen-SoC check parked until the HANCHU bank is replaced) are
  the gate; the collected count moves with every card, so compare it against
  the most recently merged PR rather than trusting a figure written here. A new
  skip, or any failure, is a regression — never adjust a count downwards to
  match a red run, and never quote a baseline without the commit it was taken
  at.
- **The planner golden fixture is byte-identical.** Never run
  `tests/test_planner_golden.py --update`. md5 of
  `tests/fixtures/planner_golden.json` (LF bytes) is
  `0ae7450c65493499b040254dc86d6725` (updated from `c0f7943dd7ebd68aa47bb957233e1ab5`
  in PR #236 / commit `3f867c6` for `ETA_RTL` PASS_1 export pricing; previously
  updated in P-70, owner approved 17 Nov 2026, adding `pass1_pre_0200_boundary`
  and pinning `operating_day` literals).
  Only a deliberate, owner-approved behaviour change justifies a new fixture,
  and the diff is reviewed before commit.
- **Every tracked `.py`/`.sh` needs an entry** in
  `tests/repo_boundary_allowlist.json` (role, owner, cron_job) in the same
  commit. A tracked-but-unclassified file fails the gate.
- pytest fails on `ResourceWarning` leaks (conftest hook): close every file and
  connection.
- Running the suite in this tree is safe — conftest redirects state — but it
  must leave the dot-state files and the store byte-identical. Prove that with
  per-table row counts, not file hashes.

## Data

- `logs/luxpower.db` (SQLite, WAL) is the only store of record. The CSV artefacts
  under `logs/` are a frozen archive: no writer, no reader, no migration switch
  since TASK-54/55. The dot-state JSONs at the repo root are **not** archive —
  `.luxpower_sync_state.json` (every 2 m), `.luxpower_heartbeat_state.json`
  (hourly) and `.luxpower_alert_mute.json` are live runtime state and are
  gitignored.
- **Do not use a hash of the DB as an "unchanged" proof.** WAL checkpointing
  rewrites bytes when the file is merely opened. Use per-table row counts via
  `luxpower_db`.
- `logs/luxpower.log` is the structured run log (TASK-32): JSONL, `log_event()` from
  `luxpower.common`, 5 MB × 3 generations, `LUXPOWER_LOG`/`LUXPOWER_DATA_DIR`/
  `LUXPOWER_LOG_LEVEL` overrides. It mirrors diagnostics; it never replaces a
  stderr line or an alert body. A new diagnostic prints *and* logs.

## Style that this repo enforces

- Cron scripts are **silent on success** and alert once on failure. No progress
  chatter, no per-run success line; transient upstream failures exit 0 after
  counters/alert logic.
- **A cron wrapper must not pipe its script.** `python foo.py 2>&1 | tail -20`
  reports the pipeline's last status, so a crash reaches the scheduler as ok —
  that is how the 19 Nov plane-probe ImportError went unnoticed. Capture output
  inside the script and exit with its status.
- **Fail loud, never fabricate.** A defaulted value (10.0 SoC, a 0 % placeholder,
  an all-entries solar forecast) is a defect, not a fallback. The existing
  pattern: reject the reading, hold the last good value, alert on repetition.
- Time: Europe/London for daily slots, UTC for stored stamps. Pass a clock in
  (`now=`, `today=`) rather than calling `datetime.now()` deep in a function —
  that is what makes the daily-slot logic testable.
- Rounding and units matter: kWh to 3 dp, SoC to 1 dp, watts vs watt-hours is
  the most common bug in this codebase (`integrate_kwh` exists for that reason).
- **Never write to a fixed scratch path.** `/opt/data/cache/scratch` is pruned
  only after 24 h idle, so a name reused by the next scheduled run still exists
  and Hermes refuses to overwrite it — that has already cost a daily-review run
  a false "file edit failed" against the delivered report. Per run, make a
  fresh directory: `d=$(mktemp -d /opt/data/cache/scratch/run-XXXXXX)`, write
  inside `$d`, delete it afterwards. For issue and PR comments use the wrapper
  instead of a file of your own choosing:
  `/opt/data/.local/bin/ghc <number> [-R owner/repo] <<'EOF'` … `EOF`. It
  mktemp's the body itself, removes it, exits 1 on an empty body and 2 on a
  usage error, and prints the comment URL. Writes outside `/opt/data` are
  denied, so `/tmp` is not an escape.

## Map

`README.md` holds the repo map and the job table (`tests/test_readme_jobs.py`
makes it a contract). Roughly:

- `bin/` — thin entry points, cron and manual (`watch.py`, `ha_sync.py`,
  `optimizer.py`, `trial_log.py`, `trial_heartbeat.py`, `shadow_forecast.py`,
  `charts.py`, `solar_page.py`, `post_analysis.py`, `sync_nextcloud_log.py`,
  `forecast_plane_probe.py`, `forecast_daily_review.py`, plus the manual P-64
  store gate `verify_daily_catchup.py`, which no job runs); only `bin/*.py`
  bootstrap `src/` on `sys.path`.
- `src/luxpower/` — importable package: planner `optimizer.py`, sync `ha_sync.py`,
  watchdog `watch.py`, heartbeat `trial_heartbeat.py`, trial harness `trial_log.py`,
  store `db.py`, shared primitives `common.py`, HA helper `ha.py`, forecast
  `shadow_forecast.py`, `forecast_live_shadow.py`, `forecast_plane_probe.py`,
  `forecast_daily_review.py`, charts `charts.py`, `solar_page.py`, post-analysis
  `post_analysis.py`, gate `verify_daily_catchup.py`.
- Root — `.sh` cron wrappers (`luxpower_sim_pass1.sh`, `luxpower_sim_pass2.sh`,
  `luxpower_trial_log.sh`, `forecast_plane_probe_daily.sh`,
  `forecast_daily_review.sh`, `kitchen_solar_publish.sh`) calling `bin/*.py`, plus
  the four `/opt/data/ops` shims (`backup_watchdog.py`, `container_log_watchdog.py`,
  `container_update_check.py`, `github_device_auth_poll.py`).
- `tools/` — manual write-path probes (`probe_write_path.py`,
  `test_write_propagation.py`, `test_forced_discharge_write.py`) and the one-off
  `backfill_solar_history.py`.

The kanban board is **GitHub Project #4 `OptimusPrime`** (issues in
`GeraldPinkney/luxpower-optimizer`). Do not edit board data or tooling from here; the old CSV
board repository `/opt/data/scripts-board` is archived and read-only.

## Delegation record

If agy/Antigravity/Codex produced the change, record it in the commit so the
delegated share is measurable:

```
Delegated-by: agy/<conversation-id>
```

The id is in the run envelope, in `/opt/data/logs/agy-runs.jsonl`, and in the
NDJSON run log under `/opt/data/logs/agy/`. Hermes writes the commit; the agent
never does. A commit without the trailer reads as hand-written work, and the
share report then counts it as 0 % — the report is
`scripts/delegation_share.py` in the `coding-agent-delegation` skill
(`/opt/data/skills/autonomous-ai-agents/coding-agent-delegation/`); it is not in
this repo:

```bash
python3 /opt/data/skills/autonomous-ai-agents/coding-agent-delegation/scripts/delegation_share.py \
  trailers --repo . --since 7.day
```

`.agents/rules/` and `.agents/skills/` are **tracked** for that reason: `agy`
loads them from the checkout it runs in, and a worktree only carries what is
committed, so an untracked copy silently disappears on the next `git worktree
add`. They are the harness's rules and procedures, not this repo's code.

## Scope

Change only the files the task names. If the work needs a new file, a new
dependency, a cron change or a fixture update, stop and ask. Behave as if the
gates above are the definition of done, and paste their output rather than
describing it.

## Antigravity / Sandbox Workflow

When working interactively in the isolated `luxpower-optimizer-sandbox` checkout
(instead of a Hermes-managed worktree on `/opt/data/scripts`):

### Local Dev Commands (`uv`)
- Sync dev environment: `uv sync`
- Offline test suite: `uv run pytest -m "not live and not liveseed"`
- Repo boundary gate: `uv run python tests/test_repo_boundary.py`
- Lint touched files: `uv run ruff check <files>`
- Type check baseline: `uv run mypy src/luxpower`

*(Production cron still runs under `/opt/hermes/.venv/bin/python3` and Linux tests
under `/opt/data/venvs/luxpower-tests/bin/python` using `requirements-dev.txt`.
Keep production code free of new runtime dependencies.)*

### Project Skills & Rules
- `.agents/rules/golden-fixture.md` — byte-identical contract for `tests/fixtures/`.
- `.agents/skills/issue-tdd-workflow/SKILL.md` — Plan -> Branch -> TDD (Red/Green/Refactor) -> Verify -> Local Commit handoff.
- `.agents/skills/github-tracking/SKILL.md` — GitHub Issues, PRs, CI watch, and rebase-merge workflow for `luxpower-optimizer-sandbox`.
- `.agents/skills/review-diff/SKILL.md` — read-only diff auditor.
- `.agents/skills/fix-one-card/SKILL.md` — Hermes-managed Linux worktree loop.

### Delegation, Scope, Branching & Approval Gates
- **One issue per branch:** Scope every change to a single GitHub Issue on a dedicated branch (`issue-<N>-<slug>`). Log out-of-scope bugs or refactors as follow-up issues instead of mixing them in.
- **Clarify & plan first:** For non-trivial changes, present a concise plan (target files, edge cases, and TDD test cases) before editing code.
- **Pre-mortem ("Where could this go wrong?"):** During both planning and execution, deliberately ask *"where will this go wrong?"* (inspecting concrete callers, precedence, OS/encoding/locking/race hazards, and rollback/promotion risks) and incorporate concrete mitigations directly into the plan, implementation, and handoff response.
- **TDD (Red -> Green -> Refactor):** Write failing `pytest` test(s) first, implement the minimal change to pass, then refactor while staying green. Never skip, weaken, or delete existing assertions. *(Mark TDD N/A for docs-, config-, or CI-only tasks.)*
- **Local commits:** Commit verified changes locally on the issue branch using Conventional Commits (`feat:`, `fix:`, `docs:`, `chore:`, `test:`, `refactor:`) with `Closes #<N>` in the body.
- **PR & merge convention:** Once approved, open a PR on `origin` (`luxpower-optimizer-sandbox`) linked via `Closes #<N>`, wait for GitHub Actions CI (`check`) to pass, and merge with `--rebase --delete-branch`.
- **Approval gates:** Always ask before adding new dependencies, changing public APIs/architecture, modifying fixtures or `WRITE_ALLOWLIST`, touching cron jobs, deleting files or data, pushing branches, opening/merging PRs, closing issues, or touching upstream `GeraldPinkney/luxpower-optimizer`.

### Definition of Done (Sandbox)
1. `uv run python tests/test_repo_boundary.py` passes.
2. `uv run pytest -m "not live and not liveseed"` passes with zero failures and zero `ResourceWarning` leaks (plus full deployment-host gates before promoting upstream).
3. `uv run ruff check` is clean on touched files and `tests/fixtures/planner_golden.json` is untouched unless owner-approved.
4. Changes are scoped to the active issue, committed locally on the issue branch, and handed off with real command outputs and any follow-up issues logged.
