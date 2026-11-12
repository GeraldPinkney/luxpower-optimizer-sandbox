"""Shared pytest configuration for the optimizer suite (TASK-37).

Every suite in this repo is an ordinary pytest case. The scaffolding that carried the
conversion - `tests/test_legacy_shim.py`, the `LEGACY_SUITES` list and the autouse
`isolated_state_paths` redirect - is gone: each suite now owns its tmp paths, and the
proof is that a full run leaves the deployment tree byte-identical.

Nothing here may read the live store: tests that need a database build one in a
temp directory.
"""
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS = os.path.join(ROOT, "tests")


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
