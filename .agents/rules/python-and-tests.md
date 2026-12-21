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
- **Frozen CSV view contracts & facade size:** `v_trial_csv` (26 columns, `docs/db/schema_v5.sql`) and `v_optimizer_history_csv` (21 columns) are frozen published read views — never alter them. Expose additive grading/history columns on the base tables (`trial_log`, `optimizer_history`, `post_analysis`) and `v_trial_grading` (refreshed in `docs/db/schema_v8.sql`, `SCHEMA_VERSION = 8`), and keep `src/luxpower/db.py` strictly `< 250` lines.

## Correctness, Units & Time
- **Fail loud, never fabricate:** Never introduce defaulted fallbacks (10.0 SoC, 0% placeholder, all-entries solar forecast). Reject bad readings, hold last good value, and alert on repetition.
- **HA change-only recorder semantics:** Home Assistant only records state *changes*, and identical `POST /api/states/` payloads do not advance `last_changed` *or* `last_updated`. Never use HA history gaps or `last_changed`/`last_updated` alone to judge liveness on flat plateaus (100% SoC, 0 W overnight solar, 0 W non-export peak); verify poll freshness via SQLite `soc_history` / `sync_state.last_good_at`.
- **Time handling:** Use `Europe/London` (`ZoneInfo("Europe/London")`) for daily slots and the 02:00 operating-day boundary; store timestamps in UTC. Always inject a clock (`now=`, `today=`) instead of calling `datetime.now()` deep inside logic. Because subtracting two datetimes sharing the same `ZoneInfo` performs wall-clock subtraction (PEP 495), convert both endpoints to `datetime.UTC` before calling `.total_seconds()` across DST boundaries.
- **Units & rounding:** kWh to 3 dp, SoC to 1 dp; keep watts vs. watt-hours distinct (`integrate_kwh` exists for that reason).
- **Forecast parser & grading cohort versioning:** Every history row stamps `forecast_parser_version` and code revision, and every `trial_log` row stamps `grading_version` (`GRADING_VERSION = 3`). If forecast semantics change, bump `FORECAST_PARSER_VERSION`; if trial grading/cash semantics change, bump `GRADING_VERSION` so cohorts never mix in `stage1_gate()`.

## Cron & Entry-Point Hygiene
- Cron scripts are **silent on success** and alert once on failure. Transient upstream failures exit 0 after updating counters/alert logic.
- Never pipe a script inside a cron wrapper (`python foo.py 2>&1 | tail -20` hides non-zero exit codes). Capture output inside the script and exit with its status.
- Only `bin/*.py` may bootstrap `src/` onto `sys.path`; every `bin/*.py` must import cleanly with zero stderr in a fresh interpreter (`tests/test_bin_entrypoints_import.py`).

## Testing & Resource Hygiene
- `ResourceWarning` fails the pytest session (`tests/conftest.py`): close every file, socket, and SQLite connection deterministically (`with` blocks / `try...finally`).
- Tests must never touch live runtime state or external networks in the offline suite (`-m "not live and not liveseed"`): use `tmp_path`, `sample_db`, `seeded_sample_db`, or `pytestmark = pytest.mark.usefixtures("isolated_state")`.
- Never weaken, skip, `xfail`, or delete existing assertions to make a suite green.
- Every new tracked `.py`/`.sh` file requires a matching classification in `tests/repo_boundary_allowlist.json` in the same commit.

## Cross-Platform I/O & Dynamic Config
- **Explicit UTF-8 & LF:** Always pass `encoding="utf-8"` on text `open()` / `Path.read_text()` / `Path.write_text()` calls (Windows defaults to `cp1252`), and pin `newline="\n"` on generated HTML and fixture-like outputs.
- **Guard POSIX-only stdlib:** Never import `fcntl` (or assume `selectors` works on pipes) unconditionally at top level; preserve Linux `fcntl` semantics with a bounded Windows fallback (see `_file_lock` in `src/luxpower/common.py`) and verify with `uv run mypy --platform win32 src/luxpower`.
- **Call-time `luxpower.config` resolution:** Never bind env-dependent paths at import time; bind only static `DEFAULT_*` constants at module level and resolve via `luxpower.config.*(path, module_value=...)` at call time. Normalize path equality with `os.path.normpath`.
- **Keep `config.py` stdlib-only and `bin/*.py` thin:** `src/luxpower/config.py` must import zero `luxpower.*` or relative modules, and `bin/*.py` must not forward `*_ENV_FILE`/`DEFAULT_*` constants or embed `/opt/data` literals (enforced by `tests/test_config.py`).
- **SQLite URIs & WAL recovery:** Always build read-only SQLite URIs via `f"{Path(os.path.abspath(path)).as_uri()}?mode=ro"` (RFC 8089; handles spaces and Windows drive paths, enforced by `tests/test_config.py`), and never open a freshly killed WAL database with `?mode=ro` before a read-write open recovers the WAL (`tests/test_store_cli.py`).
