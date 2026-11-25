## Linked Issue
Closes #

## Summary of Changes
<!-- Map changes directly to the issue's Acceptance Criteria -->
- 

## Safety & Invariants
- [ ] No inverter/device writes introduced; `WRITE_ALLOWLIST` unchanged
- [ ] `tests/fixtures/planner_golden.json` untouched (MD5 unchanged) — or explicit owner approval + diff attached
- [ ] Every new/removed tracked `.py`/`.sh` updated in `tests/repo_boundary_allowlist.json`
- [ ] No credentials, secrets, or runtime state (`logs/`, `.luxpower_*.json`) committed

## Verification
- [ ] `uv run python tests/test_repo_boundary.py`
- [ ] `uv run pytest -m "not live and not liveseed"` (0 failed, 0 `ResourceWarning` leaks)
- [ ] `uv run ruff check <touched files>`
- [ ] `uv run mypy src/luxpower` (no new errors)

## Follow-up Issues
<!-- Link any out-of-scope or follow-up issues logged, or write "None" -->
- None
