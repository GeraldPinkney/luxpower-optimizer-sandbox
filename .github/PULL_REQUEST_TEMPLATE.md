## Linked Issue
Closes #

## Summary of Changes
<!-- Map changes directly to the issue's Acceptance Criteria -->
- 

## Pre-Mortem Check ("Where Could This Go Wrong?")
<!-- Brief summary of failure modes checked against the final diff and their mitigations -->
- 

## Safety & Invariants
- [ ] No inverter/device writes introduced; `WRITE_ALLOWLIST` unchanged
- [ ] `tests/fixtures/planner_golden.json` untouched (`tests/test_fixture_integrity.py` passes) — or explicit owner approval + diff attached
- [ ] Every new/removed tracked `.py`/`.sh` updated in `tests/repo_boundary_allowlist.json`
- [ ] No credentials, secrets, or runtime state (`logs/`, `.luxpower_*.json`) committed

## Verification
- [ ] `uv run python tests/test_fixture_integrity.py`
- [ ] `uv run python tests/test_repo_boundary.py`
- [ ] `uv run pytest -m "not live and not liveseed"` (0 failed, 0 `ResourceWarning` leaks)
- [ ] `uv run ruff check src tests bin .agents/hooks`
- [ ] `uv run mypy src/luxpower` and `uv run mypy --platform win32 src/luxpower` (no new errors)

## Follow-up Issues
<!-- Link any out-of-scope or follow-up issues logged, or write "None" -->
- None
