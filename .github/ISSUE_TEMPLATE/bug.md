---
name: Bug Report
about: Report a reproducible defect for TDD bug fixing
title: "fix(<scope>): "
labels: "bug"
assignees: ""
---

## Summary
<!-- Concise description of the defect and affected module/job -->

## Reproduction
<!-- Exact command, input, timestamp/timezone, or failing test case -->
```bash
```

## Expected vs. Actual Behaviour
- **Expected:**
- **Actual:**

## Safety & Invariants Impact
- [ ] Affects read-only / `WRITE_ALLOWLIST` boundary?
- [ ] Affects `tests/fixtures/planner_golden.json`?
- [ ] Affects cron exit status, alert deduplication, or `logs/luxpower.db`?

## Acceptance Criteria
- [ ] Failing regression test written first (Red) and passing after fix (Green)
- [ ] `uv run python tests/test_fixture_integrity.py` and `uv run python tests/test_repo_boundary.py` pass
- [ ] `uv run pytest -m "not live and not liveseed"` passes with zero `ResourceWarning` leaks
- [ ] `uv run ruff check src tests bin .agents/hooks`, `uv run mypy src/luxpower`, and `uv run mypy --platform win32 src/luxpower` pass
