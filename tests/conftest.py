"""Shared pytest configuration for the optimizer suite (TASK-37 / TASK-38).

The repo's suites were written as standalone scripts with their own `check()` and
`main()`. Converting them is TASK-39..TASK-44, one module family at a time. Until
then `tests/test_legacy_shim.py` runs them as subprocesses so a single `pytest -q`
covers everything and a regression shows up in one command instead of 26.

LEGACY_SUITES is the one list. It drives the shim AND `collect_ignore`, because
pytest would otherwise import these files as test modules - they are scripts, they
do work at import time, and they need the runtime interpreter's packages. Removing
a name from this list is how a suite graduates (TASK-39..TASK-44).

Nothing here may read the live store: tests that need a database build one in a
temp directory.
"""
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS = os.path.join(ROOT, "tests")

LEGACY_SUITES = [
    "tests/test_atomic_write_json.py",
    "tests/test_board_render.py",
    "tests/test_db_mirror.py",
    "tests/test_db_read_switch.py",
    "tests/test_faulted_quarantine.py",
    "tests/test_forecast_daily_review.py",
    "tests/test_forecast_group_filter.py",
    "tests/test_forecast_live_shadow.py",
    "tests/test_forecast_plane_probe.py",
    "tests/test_ha_primitives.py",
    "tests/test_ha_sync_guard.py",
    "tests/test_history_csv_schema.py",
    "tests/test_kanban.py",
    "tests/test_luxpower_optimizer.py",
    "tests/test_luxpower_optimizer_forecast.py",
    "tests/test_luxpower_optimizer_trial_log.py",
    "tests/test_luxpower_watch.py",
    "tests/test_migrate_csv_to_sqlite.py",
    "tests/test_p64_catchup.py",
    "tests/test_phase2_forecast_store.py",
    "tests/test_planner_golden.py",
    "tests/test_portal_credentials.py",
    "tests/test_repo_boundary.py",
    "tests/test_shadow_forecast.py",
    "tests/test_stage1_gate_parser.py",
    "tests/test_trial_heartbeat.py",
]

collect_ignore = [os.path.basename(p) for p in LEGACY_SUITES]


@pytest.fixture(scope="session")
def repo_root():
    return ROOT


@pytest.fixture(scope="session")
def scripts_dir():
    return ROOT
