---
trigger: glob
globs: "**/src/**/*.py, **/bin/**/*.py, **/tests/**/*.py"
description: "Single source of truth for Python, data store, time, units, logging, cron, and test invariants."
---

# Python, Data & Test Invariants

## Data & Store Discipline
- `logs/luxpower.db` (SQLite, WAL) is the only store of record. Legacy CSV artefacts under `logs/` are a frozen archive (no new readers or writers).
- Live dot-state JSONs at the repo root (`.luxpower_sync_state.json`, `.luxpower_heartbeat_state.json`, `.luxpower_alert_mute.json`) are gitignored runtime state.
- Never use a file hash of `logs/luxpower.db` to prove it is unchanged (WAL checkpointing rewrites bytes on open). Prove unchanged state via per-table row counts through `luxpower.db`.
- `logs/luxpower.log` is a structured JSONL mirror written via `luxpower.common.log_event()` (5 MB × 3 generations, `LUXPOWER_LOG` / `LUXPOWER_DATA_DIR` / `LUXPOWER_LOG_LEVEL` overrides). It mirrors diagnostics; it never replaces stderr lines or alert bodies.

## Correctness, Units & Time
- **Fail loud, never fabricate:** Never introduce defaulted fallbacks (10.0 SoC, 0% placeholder, all-entries solar forecast). Reject bad readings, hold last good value, and alert on repetition.
- **Time handling:** Use `Europe/London` (`ZoneInfo("Europe/London")`) for daily slots and the 02:00 operating-day boundary; store timestamps in UTC. Always inject a clock (`now=`, `today=`) instead of calling `datetime.now()` deep inside logic.
- **Units & rounding:** kWh to 3 dp, SoC to 1 dp; keep watts vs. watt-hours distinct (`integrate_kwh` exists for that reason).
- **Forecast parser versioning:** Every history row stamps `forecast_parser_version` and code revision. If forecast semantics change, bump `FORECAST_PARSER_VERSION` explicitly.

## Cron & Entry-Point Hygiene
- Cron scripts are **silent on success** and alert once on failure. Transient upstream failures exit 0 after updating counters/alert logic.
- Never pipe a script inside a cron wrapper (`python foo.py 2>&1 | tail -20` hides non-zero exit codes). Capture output inside the script and exit with its status.
- Only `bin/*.py` may bootstrap `src/` onto `sys.path`; every `bin/*.py` must import cleanly with zero stderr in a fresh interpreter (`tests/test_bin_entrypoints_import.py`).

## Testing & Resource Hygiene
- `ResourceWarning` fails the pytest session (`tests/conftest.py`): close every file, socket, and SQLite connection deterministically (`with` blocks / `try...finally`).
- Tests must never touch live runtime state or external networks in the offline suite (`-m "not live and not liveseed"`): use `tmp_path`, `sample_db`, `seeded_sample_db`, or `pytestmark = pytest.mark.usefixtures("isolated_state")`.
- Never weaken, skip, `xfail`, or delete existing assertions to make a suite green.
- Every new tracked `.py`/`.sh` file requires a matching classification in `tests/repo_boundary_allowlist.json` in the same commit.
