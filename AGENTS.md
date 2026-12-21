# AGENTS.md — luxpower-optimizer

Read this before touching anything here. It is the brief for any coding agent
(Hermes, agy/Antigravity, Codex, Claude Code) working in this repository.

## Operating Modes (Read First)

This repository runs under **two distinct operating modes** — follow the git/commit rules for the mode you are in:

1. **Interactive Antigravity Sandbox (`luxpower-optimizer-sandbox`)**:
   - Work on a dedicated issue branch (`issue-<N>-<slug>`), follow `issue-tdd-workflow`, commit using Conventional Commits (`Closes #<N>`), and push the issue branch to `origin` + open a **Draft PR** as the default verification handoff (so the owner can optionally `git fetch` and test locally while CI runs). Stop before marking the PR ready, merging into `main`, or closing issues until approved.
   - Use `uv run ...` commands below. Never push directly to `main` or to `upstream` (`GeraldPinkney/luxpower-optimizer`).
2. **Hermes-Managed Production Worktree (`/opt/data/scripts-<topic>`)**:
   - Follow `fix-one-card`. **Hermes owns git**: do not commit, push, branch, or create worktrees. Hermes records `Delegated-by: agy/<conversation-id>` on the commit.
   - `/opt/data/scripts` is the live cron deployment — keep it checked out on `main` and clean; run experiments only in a worktree (`git worktree add /opt/data/scripts-<topic> -b <branch> origin/main`).

## Ground Rules (Always On)

1. **No inverter or device writes.** Read-only only: HA REST GETs, HA WebSocket reads, and the LuxPower portal read path. `WRITE_ALLOWLIST` in `src/luxpower/optimizer.py` names the six approved write categories; exercising them is an owner-only, supervised act.
2. **The trial is read-only until the bank is replaced.** Stage 2 must not write to the inverter (gated by P-62 and P-42, supervised and owner-only). Do not re-enable, reschedule, or "just test" a cron job without the owner asking for it.
3. **Credentials live in env files, never in code:** `/opt/data/.homeassistant.env`, `/opt/data/.luxpower.env`, `/opt/data/.nextcloud_dav.env`. Never print a value, never add a literal, never edit `.env*` files.
4. **Golden fixtures are byte-identical.** Never run `tests/test_planner_golden.py --update` and never edit files under `tests/fixtures/` without explicit owner approval. Integrity is pinned in one manifest: `tests/fixture_checksums.sha256` (verified by `tests/test_fixture_integrity.py` and `.agents/rules/golden-fixture.md`).
5. **Every tracked `.py`/`.sh` must be classified** in `tests/repo_boundary_allowlist.json` (role, owner, cron_job) in the same commit.
6. **Baseline is an invariant, not a hardcoded count.** `0 failed`, `0 ResourceWarning` leaks (enforced by `tests/conftest.py`), and only expected environment/parked skips (on the deployment host: `1 skipped` for the parked frozen-SoC check). Never weaken, skip, `xfail`, or delete existing assertions.

## Commands

### Antigravity / Sandbox (`uv`)
```bash
uv sync
uv run python tests/test_fixture_integrity.py
uv run python tests/test_repo_boundary.py
uv run ruff check src tests bin .agents/hooks
uv run mypy src/luxpower
uv run mypy --platform win32 src/luxpower
uv run pytest -m "not live and not liveseed"
```

### Deployment Host (Linux venv)
```bash
/opt/data/venvs/luxpower-tests/bin/python tests/test_fixture_integrity.py
/opt/data/venvs/luxpower-tests/bin/python tests/test_repo_boundary.py
/opt/data/venvs/luxpower-tests/bin/python -m pytest -q                    # offline-safe by default (pytest.ini excludes live & liveseed)
/opt/data/venvs/luxpower-tests/bin/python -m pytest -q -m liveseed        # opt-in live-store checks (requires schema == SCHEMA_VERSION, currently v8)
/opt/data/venvs/luxpower-tests/bin/python -m pytest -q -m ""              # opt-in full suite (including live & liveseed)
```
*(Production cron runs under `/opt/hermes/.venv/bin/python3` and Linux tests under `/opt/data/venvs/luxpower-tests/bin/python` using `requirements-dev.txt`. Keep production code free of new runtime dependencies.)*

## Directory Roles

Authoritative file-level inventories live in `tests/repo_boundary_allowlist.json` and `README.md` (`tests/test_readme_jobs.py` enforces the scheduled jobs contract):

- `src/luxpower/` — importable library package (planner, HA/portal readers, SQLite store, forecasts, telemetry, reporting, Stage 2 interlocks/preflight).
- `bin/` — thin cron and manual entry points; only `bin/*.py` bootstrap `src/` on `sys.path`.
- Root `*.sh` — legacy cron shell wrappers calling `bin/*.py`.
- `tools/` — manual write-path probes (owner-approved only) and one-off backfill tools.
- `tests/` — pytest suites, `conftest.py` isolation/`ResourceWarning` gate, `fixture_checksums.sha256`, and `repo_boundary_allowlist.json`.
- `docs/` — architecture, runbooks, DB schemas, dated reviews (`docs/reviews/`), ADRs (`docs/adr/`), and historical archive (`docs/archive/`).
- `.agents/` — tracked Antigravity rules (`rules/`), skills (`skills/`), and deterministic `PreToolUse` safety hooks (`hooks.json`, `hooks/guard_pretool.py`).

The production kanban board is **GitHub Project #4 `OptimusPrime`** (issues in `GeraldPinkney/luxpower-optimizer`). Do not edit board data or tooling from here; `/opt/data/scripts-board` is archived and read-only.

## Project Rules, Skills & Hooks

- `.agents/rules/golden-fixture.md` (`glob: **/tests/fixtures/**`) — byte-identical contract for fixtures.
- `.agents/rules/python-and-tests.md` (`glob: **/src/**/*.py, **/bin/**/*.py, **/tests/**/*.py`) — code, data/store, time, units, logging, and cron invariants.
- `.agents/rules/docker-and-ci.md` (`glob: **/Dockerfile, **/.dockerignore, **/deploy/**, **/.github/workflows/**`) — container build, Compose hardening, secret hygiene, and workflow YAML invariants.
- `.agents/hooks.json` + `.agents/hooks/guard_pretool.py` — deterministic `PreToolUse` safety guards (blocks fixture/`.env` edits, secret shell reads, and upstream pushes; requests confirmation (`ask`) on remote sandbox mutations; fails closed (`force_ask`) on unknown/malformed payloads).
- `.agents/skills/issue-tdd-workflow/SKILL.md` — interactive sandbox delivery loop (Plan + pre-mortem → Branch → TDD → Verify → Commit & Draft PR handoff).
- `.agents/skills/github-tracking/SKILL.md` — OS-neutral `gh` CLI workflow for `luxpower-optimizer-sandbox`.
- `.agents/skills/review-diff/SKILL.md` — read-only diff auditor (`file:line` evidence).
- `.agents/skills/evolve-conventions/SKILL.md` — capture repeated mistakes or review lessons into tests, rules, `AGENTS.md`, or `docs/adr/`.
- `.agents/skills/fix-one-card/SKILL.md` — Hermes-managed Linux worktree loop only.

## Delegation, Scope & Approval Gates

- **One issue per branch (sandbox):** Scope every change to a single GitHub Issue on `issue-<N>-<slug>`. Log out-of-scope bugs or refactors as follow-up issues.
- **Clarify & plan first:** For non-trivial changes, present a concise plan (target files, edge cases, TDD test cases, and a *"Where could this go wrong?"* pre-mortem) before editing code.
- **TDD (Red → Green → Refactor):** Write failing `pytest` test(s) first, implement the minimal fix, then refactor while staying green. *(Mark TDD N/A for docs-, config-, or CI-only tasks.)*
- **Hermes scratch & delegation hygiene (deployment host):** Never write to a fixed path under `/opt/data/cache/scratch` — use `mktemp -d /opt/data/cache/scratch/run-XXXXXX` and delete afterwards; use `/opt/data/.local/bin/ghc` for comments. Hermes commits include `Delegated-by: agy/<conversation-id>`.
- **Default sandbox handoff (Draft PR):** Pushing `issue-<N>-<slug>` to `origin` (`luxpower-optimizer-sandbox`) and opening a **Draft PR** is the default verification handoff so the owner can optionally `git fetch` and test locally while CI runs.
- **Approval gates (always ask first):** New dependencies, public API/schema/architecture changes, fixture or `WRITE_ALLOWLIST` changes, cron changes, deleting files or data, pushing directly to `main`, marking PRs ready / merging PRs, closing issues, or touching upstream `GeraldPinkney/luxpower-optimizer`.

## Definition of Done

1. `uv run python tests/test_fixture_integrity.py` and `uv run python tests/test_repo_boundary.py` pass.
2. `uv run pytest -m "not live and not liveseed"` passes with `0 failed` and `0 ResourceWarning` leaks (plus full deployment-host gates before promoting upstream).
3. `uv run ruff check src tests bin .agents/hooks` and `uv run mypy` (`linux` + `--platform win32` on `src/luxpower`) pass with no new errors.
4. Changes are scoped to the active issue, re-checked against *"Where could this go wrong?"*, committed on the issue branch (sandbox mode) with `Closes #<N>`, pushed to `origin` as a **Draft PR** for optional local verification, and handed off with real command outputs pasted verbatim.
