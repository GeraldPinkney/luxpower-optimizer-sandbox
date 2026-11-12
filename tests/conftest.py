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
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS = os.path.join(ROOT, "tests")

LEGACY_SUITES = [
]

collect_ignore = [os.path.basename(p) for p in LEGACY_SUITES]

# Converted so far: pytest imports and runs these directly, so the shim must not also
# drive them. Keep this list in step with LEGACY_SUITES.
CONVERTED = {
    "tests/test_ha_sync_guard.py",
    "tests/test_portal_credentials.py",
    "tests/test_ha_primitives.py",
    "tests/test_atomic_write_json.py",
    "tests/test_board_render.py",
    "tests/test_repo_boundary.py",
    "tests/test_kanban.py",
    "tests/test_p64_catchup.py",
    "tests/test_db_mirror.py",
    "tests/test_forecast_daily_review.py",
    "tests/test_forecast_group_filter.py",
    "tests/test_forecast_live_shadow_capture.py",
    "tests/test_forecast_live_shadow_fit.py",
    "tests/test_forecast_live_shadow_score.py",
    "tests/test_shadow_forecast.py",
    "tests/test_luxpower_optimizer_forecast.py",
    "tests/test_forecast_plane_probe.py",
    "tests/test_db_read_switch.py",
    "tests/test_migrate_csv_to_sqlite.py",
    "tests/test_phase2_forecast_store.py",
    # TASK-41: optimizer core - converted one file at a time as each lands.
    "tests/test_history_csv_schema.py",
    "tests/test_luxpower_optimizer.py",
    "tests/test_luxpower_optimizer_trial_log.py",
    "tests/test_planner_golden.py",
    "tests/test_stage1_gate_parser.py",
    # TASK-40: watchdog + heartbeat. The heartbeat legacy file is now three files by
    # concern (core, pass lifecycle, known-fault window).
    "tests/test_luxpower_watch.py",
    "tests/test_faulted_quarantine.py",
    "tests/test_trial_heartbeat.py",
    "tests/test_trial_heartbeat_passes.py",
    "tests/test_trial_heartbeat_fault.py",
}
assert not (CONVERTED & set(LEGACY_SUITES)), "a converted suite is still in LEGACY_SUITES"


@pytest.fixture(autouse=True)
def isolated_state_paths(tmp_path, monkeypatch):
    """No test may write deployment state.

    TASK-38 found a suite rewriting live `.luxpower_sync_state.json` because the state
    files resolve from each module's `__file__`, not from the working directory: an
    environment variable is enough for the heartbeat (it resolves at call time) but not
    for the sync and watchdog, which read their constants at import. So set the env for
    anything new, and patch the already-imported modules' constants.
    """
    state = tmp_path / ".luxpower_sync_state.json"
    mute = tmp_path / ".luxpower_alert_mute.json"
    monkeypatch.setenv("LUXPOWER_SYNC_STATE", str(state))
    monkeypatch.setenv("LUXPOWER_ALERT_MUTE", str(mute))
    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("LUXPOWER_DB_CONFIG", str(tmp_path / "switch.json"))
    (tmp_path / "logs").mkdir(exist_ok=True)
    for module_name, attribute, value in (("luxpower_ha_sync", "STATE_FILE", state),
                                          ("luxpower_watch", "MUTE_FILE", mute)):
        module = sys.modules.get(module_name)
        if module is not None:
            monkeypatch.setattr(module, attribute, str(value))
            assert str(tmp_path) in getattr(module, attribute), \
                f"{module_name}.{attribute} still points outside tmp_path"


@pytest.fixture(scope="session")
def store_sample():
    """The controlled fixture dataset for the store suites (TASK-42).

    See tests/fixtures/store_sample/README.md for provenance and for which rows are
    load-bearing. The suites used to seed themselves from the live tree, which made the
    case count production-dependent and the A/B comparison race the cron.
    """
    return os.path.join(TESTS, "fixtures", "store_sample")


@pytest.fixture
def sample_db(tmp_path, monkeypatch):
    """A fresh v-current DB with no rows, and LUXPOWER_DB pointed at it."""
    import luxpower_db as ldb
    path = str(tmp_path / "luxpower.db")
    con = ldb.connect(path)
    ldb.ensure_schema(con)
    monkeypatch.setenv("LUXPOWER_DB", path)
    yield con
    con.close()


@pytest.fixture
def seeded_sample_db(sample_db, store_sample):
    """The same, with every sample source imported: 6 phase-1 sources + 7 phase-2 tables."""
    import luxpower_db as ldb
    report, problems = ldb.import_all(sample_db, store_sample,
                                      os.path.join(store_sample, "logs"), "unassigned")
    sample_db.commit()
    assert not problems, f"the sample fixture does not import cleanly: {problems}"
    return sample_db, report


@pytest.fixture(scope="session")
def repo_root():
    return ROOT


@pytest.fixture(scope="session")
def scripts_dir():
    return ROOT


@pytest.fixture
def heartbeat(tmp_path, monkeypatch):
    """One tmp tree for a trial-heartbeat case (TASK-40).

    The converted suites (test_trial_heartbeat, _passes, _fault) share this fixture
    instead of the legacy suite's single linear tree, so a case never depends on the
    state file the previous case wrote. See tests/heartbeat_harness.py.
    """
    from heartbeat_harness import HeartbeatHarness
    return HeartbeatHarness(tmp_path, monkeypatch)
