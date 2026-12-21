# Pre-Mortem Checklist ("Where Could This Go Wrong?")

Consult this checklist during **Step 1 (Planning)** and again during **Step 4 (Final Diff Verification)**. Only list concrete, code-backed failure modes relevant to the files you are changing — skip items that do not apply.

## 1. Callers, Precedence & Imports
- Have you inspected concrete callers (including `bin/*.py` entry points and cron wrappers) for signature, return-value, or default-argument assumptions?
- Could a new import create a circular dependency when `bin/*.py` runs in a fresh interpreter (`tests/test_bin_entrypoints_import.py`)?
- If configuration comes from multiple sources (env vars, JSON files, defaults), is precedence unambiguous and tested?

## 2. OS, Encoding & Line-Ending Hazards
- Does the change work on both `ubuntu-latest` and `windows-latest` CI (path separators, `ZoneInfo("Europe/London")` with `tzdata`, UTF-8 file I/O with explicit `encoding="utf-8"`, LF line endings)?
- Are shell commands or subprocess invocations free of OS-specific assumptions (e.g., `python3` vs `sys.executable`, Bash-only quoting vs PowerShell)?

## 3. Concurrency, Locking & Resource Hygiene
- Could two processes run concurrently (e.g., 2-minute `ha_sync` + hourly/daily pass writing to SQLite WAL or `logs/luxpower.log`)?
- Is every file handle, socket, and SQLite connection closed deterministically (`with` / `try...finally`) so `tests/conftest.py` records zero `ResourceWarning` leaks?

## 4. Domain Invariants (Time, Units, Safety)
- **Time:** Are `now=` / `today=` injected, with `Europe/London` for daily slots / 02:00 operating-day boundary and UTC for stored timestamps? What happens on 23-hour / 25-hour DST transition days?
- **Units & rounding:** kWh (3 dp), SoC (1 dp), watts vs. watt-hours (`integrate_kwh`).
- **Fail loud:** Could any `except` block or `or <default>` silently fabricate a reading (10.0 SoC, 0%, all-entries forecast)?
- **Write safety:** Is the change strictly read-only with `WRITE_ALLOWLIST` untouched?

## 5. Rollback, Fixture & Upstream Promotion Risks
- Is `tests/fixtures/planner_golden.json` untouched (`tests/test_fixture_integrity.py`)?
- Is every new tracked `.py`/`.sh` file classified in `tests/repo_boundary_allowlist.json`?
- **Docs & contract sync (`tests/test_doc_sync.py`):** If `SCHEMA_VERSION`, `GRADING_VERSION`, `FORECAST_PARSER_VERSION`, tariff env overrides, planner constants, or `bin/*.py` entry points changed, have active docs (`README.md`, `deploy/README.md`, `docs/`) been updated in the same commit?
- Does the diff avoid unrelated edits/reformatting that would cause rebase conflicts against `upstream/main`?
- If deployed and reverted via `git revert`, does it leave behind any irreversible schema or state mutation?
