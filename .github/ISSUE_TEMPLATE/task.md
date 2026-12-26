---
name: Agent Task
about: Scoped task structured for clean agentic delegation and TDD
title: ""
labels: ""
assignees: ""
---

## Context
<!-- Brief background, operational relevance, and why this task matters -->

## In Scope
- [ ] <!-- Specific deliverable 1 -->
- [ ] <!-- Specific deliverable 2 -->

## Out of Scope
- <!-- Explicitly call out adjacent work, cron changes, or refactors NOT to do here -->

## Safety & Invariants Check
- [ ] Read-only only — no inverter/device writes or changes to `WRITE_ALLOWLIST`
- [ ] `tests/fixtures/planner_golden.json` remains byte-identical (or explicit owner approval recorded)
- [ ] Any new tracked `.py`/`.sh` file is classified in `tests/repo_boundary_allowlist.json`

## Acceptance Criteria
- [ ] <!-- Concrete, verifiable condition 1 -->
- [ ] <!-- Concrete, verifiable condition 2 -->
- [ ] Tests added/updated following TDD (`uv run pytest -m "not live and not liveseed"` passes with zero `ResourceWarning` leaks; mark N/A for docs/config-only tasks)
- [ ] Fixture integrity and repo boundary checks pass (`uv run python tests/test_fixture_integrity.py` and `uv run python tests/test_repo_boundary.py`)
- [ ] Lint & type checks clean (`uv run ruff check src tests bin .agents/hooks`, `uv run mypy src/luxpower`, and `uv run mypy --platform win32 src/luxpower`)

## Test / Verification Notes
<!-- Edge cases, clock injection (now=/today=), DST/02:00 operating-day boundary, units/rounding (kWh 3 dp, SoC 1 dp), or fixtures to use -->
