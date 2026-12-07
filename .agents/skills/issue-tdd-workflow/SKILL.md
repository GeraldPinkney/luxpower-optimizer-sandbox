---
name: issue-tdd-workflow
description: >-
  Use this skill when planning or implementing a GitHub Issue in this
  luxpower-optimizer sandbox using the Plan -> Branch -> TDD (Red/Green/Refactor)
  -> Verify -> Local Commit handoff workflow while obeying all optimizer safety
  invariants.
---

# Issue Planning & TDD Delivery Workflow

Follow this end-to-end procedure when picking up an issue in `luxpower-optimizer-sandbox`.

## 1. Context & Planning (Before Editing Code)
1. Read the full issue (`gh issue view <N> -R GeraldPinkney/luxpower-optimizer-sandbox`), `AGENTS.md`, and only the relevant source/test files named by the issue.
2. Check approval gates before editing:
   - Any inverter/device write or `WRITE_ALLOWLIST` change? **STOP — owner-only, never implement without explicit approval.**
   - Any change to `tests/fixtures/planner_golden.json` or another fixture? **STOP — see `.agents/rules/golden-fixture.md`.**
   - New dependency, new tracked `.py`/`.sh` file, cron change, public API change, or file deletion? **Ask first.**
3. Present a concise plan covering:
   - Target files and minimal behaviour change
   - Concrete TDD test cases and edge cases (including `now=`/`today=` clock injection, Europe/London DST / 02:00 operating-day boundary, rounding/units, and failure modes)
   - **"Where could this go wrong?" pre-mortem:** concrete, code-backed failure modes (precedence clashes, OS/encoding/locking/race hazards, live-host vs sandbox differences, circular imports, silent fallbacks) and the mitigations baked into the plan
   - Any ambiguities to confirm
4. Wait for user agreement before creating a branch or editing code.

## 2. Branch Setup
Cut a dedicated branch from clean `main`:
```powershell
git checkout -b issue-<N>-<short-slug>
```

## 3. TDD Execution (Red -> Green -> Refactor)
*(For docs-, config-, or CI-only tasks with no runtime behavior changes, mark TDD N/A and proceed directly to edits and Step 4.)*

1. **Red:** Write failing `pytest` test(s) in `tests/` covering the acceptance criteria and edge cases (use `tmp_path` and `isolated_state`/`sample_db` fixtures — never touch live state or network). Run the narrowest targeted test file and confirm it fails for the expected reason:
   ```powershell
   uv run pytest tests/test_<target>.py
   ```
2. **Green:** Implement the minimal change under `src/luxpower/` (or `bin/`) to make the tests pass. Respect repo invariants:
   - **Fail loud, never fabricate** (no silent 10.0 SoC / 0% / all-entries fallbacks).
   - **Units & rounding:** kWh to 3 dp, SoC to 1 dp, watts vs watt-hours via `integrate_kwh`.
   - **Time:** inject `now=`/`today=`; Europe/London for daily slots, UTC for stored stamps.
   - **Store:** `logs/luxpower.db` (SQLite WAL) is the only store of record.
   - **Boundary:** every new tracked `.py`/`.sh` must be classified in `tests/repo_boundary_allowlist.json` in the same commit.
   - **Resource hygiene:** close every file, socket, and SQLite connection (`ResourceWarning` fails the test suite).
   - **Cron silence:** cron scripts stay silent on success and alert once on failure.
   - Never weaken, skip, `xfail`, or delete existing assertions.
3. **Refactor:** Clean up only the code you touched while keeping tests green. Do not reformat unrelated files.

## 4. Verification
Run the quality gates and record real outputs:
```powershell
uv run python tests/test_repo_boundary.py
uv run ruff check <touched files>
uv run pytest -m "not live and not liveseed"
```
Also verify:
- Re-check **"Where could this go wrong?"** against the final diff (and incorporate any newly discovered failure modes or mitigations before committing/handing off).
- `tests/fixtures/planner_golden.json` is untouched (unless owner-approved).
- Zero `ResourceWarning` leaks (`conftest.py` enforces this automatically).
- `git status --short` shows only files scoped to `#<N>` (no stray `logs/`, `.bak`, or scratch files).

## 5. Local Commit & Handoff
1. Commit locally on `issue-<N>-<short-slug>` using Conventional Commits with `Closes #<N>` in the commit body:
   ```powershell
   git commit -m "<type>(<scope>): <concise summary>" -m "Closes #<N>"
   ```
2. Provide a concise handoff mapping changes to each Acceptance Criterion, pasting real verification command outputs, and listing any follow-up issues discovered out of scope.
3. **Stop before pushing, opening a PR, merging, or closing the issue** until the user approves (then use `github-tracking` Step 4).
