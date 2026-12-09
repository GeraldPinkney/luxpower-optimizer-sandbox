---
name: issue-tdd-workflow
description: >-
  Plans and implements a GitHub Issue in luxpower-optimizer-sandbox using the
  Plan + Pre-mortem -> Branch -> TDD (Red/Green/Refactor) -> Verify -> Local
  Commit handoff loop. Use for interactive Antigravity sandbox tasks (not
  Hermes-managed /opt/data/scripts worktrees).
---

# Issue Planning & TDD Delivery Workflow

Follow this end-to-end procedure when implementing an issue in `luxpower-optimizer-sandbox`.
All code, store, time, unit, and safety invariants live in `AGENTS.md` and
`.agents/rules/python-and-tests.md` (plus `.agents/rules/golden-fixture.md` for fixtures).

## 1. Context & Planning (Before Editing Code)
1. Read the full issue (`gh issue view <N> -R GeraldPinkney/luxpower-optimizer-sandbox`), `AGENTS.md`, and only the source/test files named by the issue.
2. Check approval gates before editing:
   - Inverter/device write or `WRITE_ALLOWLIST` change? **STOP — owner-only.**
   - Fixture change under `tests/fixtures/`? **STOP — see `.agents/rules/golden-fixture.md`.**
   - New dependency, new tracked `.py`/`.sh` file, cron change, public API change, or file deletion? **Ask first.**
3. Present a concise plan covering:
   - Target files and minimal behaviour change.
   - Concrete TDD test cases and edge cases.
   - **"Where could this go wrong?" pre-mortem** (consult `references/premortem-checklist.md` for concrete failure categories and bake mitigations into the plan).
   - Any ambiguities or approval gates to confirm.
4. Wait for user agreement before creating a branch or editing code.

## 2. Branch Setup
Cut a dedicated branch from clean `main`:
```bash
git checkout -b issue-<N>-<short-slug>
```

## 3. TDD Execution (Red -> Green -> Refactor)
*(For docs-, config-, or CI-only tasks with no runtime behaviour changes, mark TDD N/A and proceed directly to edits and Step 4.)*

1. **Red:** Write failing `pytest` test(s) in `tests/` covering the acceptance criteria and edge cases (`tmp_path`, `sample_db`, or `isolated_state` — never live state or network). Run the narrowest targeted suite and confirm it fails for the expected reason:
   ```bash
   uv run pytest tests/test_<target>.py
   ```
2. **Green:** Implement the minimal change to pass while obeying `.agents/rules/python-and-tests.md` and `AGENTS.md`. Never weaken, skip, `xfail`, or delete existing assertions.
3. **Refactor:** Clean up only the code you touched while keeping tests green. Do not reformat unrelated files.

## 4. Verification
Run all sandbox gates and paste real outputs:
```bash
uv run python tests/test_fixture_integrity.py
uv run python tests/test_repo_boundary.py
uv run ruff check src tests bin .agents/hooks
uv run mypy src/luxpower
uv run mypy --platform win32 src/luxpower
uv run pytest -m "not live and not liveseed"
```
Also verify:
- Run a read-only `review-diff` audit on non-trivial code diffs before committing, and re-check **"Where could this go wrong?"** (`references/premortem-checklist.md`) against the final diff.
- Any newly added `.py`/`.sh` file is staged and classified in `tests/repo_boundary_allowlist.json` before running `test_repo_boundary.py`.
- `git status --short` shows only files scoped to `#<N>` (no stray `logs/`, `.bak`, or scratch files).

## 5. Commit, Draft PR & Handoff
1. Commit on `issue-<N>-<short-slug>` using Conventional Commits with `Closes #<N>` in the commit body:
   ```bash
   git commit -m "<type>(<scope>): <concise summary>" -m "Closes #<N>"
   ```
2. Push `issue-<N>-<short-slug>` to `origin` and open a **Draft PR** against `main` (`gh pr create --draft`) as the default verification handoff so the owner can optionally `git fetch` and test locally while CI runs (never push to `main` directly or to `upstream`).
3. Provide a concise handoff with the Draft PR link, the one-line local checkout command (`git fetch origin && git checkout -B issue-<N>-<short-slug> origin/issue-<N>-<short-slug>`), changes mapped to each Acceptance Criterion, real verification outputs pasted verbatim, and any out-of-scope follow-up issues.
4. **Stop before marking the PR ready, merging into `main`, or closing the issue** until the user approves (then use `github-tracking` Step 4).
