"""Shared pytest configuration for the optimizer suite (TASK-37).

Every suite in this repo is an ordinary pytest case. The scaffolding that carried the
conversion - `tests/test_legacy_shim.py`, the `LEGACY_SUITES` list and the autouse
`isolated_state_paths` redirect - is gone: each suite now owns its tmp paths, and the
proof is that a full run leaves the deployment tree byte-identical.

Nothing here may read the live store: tests that need a database build one in a
temp directory.
"""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS = os.path.join(ROOT, "tests")
# pyproject.toml declares `pythonpath = ["src"]`; this keeps the suites importable even if
# that declaration is lost, and matches what the bin/ shims do at runtime.
_SRC = os.path.join(ROOT, "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)


@pytest.fixture(scope="session")
def store_sample():
    """The controlled fixture dataset for the store suites (TASK-42).

    See tests/fixtures/store_sample/README.md for provenance and for which rows are
    load-bearing. The suites used to seed themselves from the live tree, which made the
    case count production-dependent and the A/B comparison race the cron.
    """
    return os.path.join(TESTS, "fixtures", "store_sample")


@pytest.fixture(autouse=True)
def pinned_run_log(tmp_path, monkeypatch):
    """TASK-32: no test run may write the deployment's run log.

    The log path resolves from LUXPOWER_LOG, then LUXPOWER_DATA_DIR, then the
    canonical logs/ directory - so an unpinned suite that exercises a warning path
    would append to the live log (and create logs/ in a worktree). Autouse because
    the failure is silent and the file is not part of any assertion; a suite that
    wants a specific log path sets LUXPOWER_LOG itself and overrides this.
    """
    if not os.environ.get("LUXPOWER_LOG"):
        monkeypatch.setenv("LUXPOWER_LOG", str(tmp_path / "luxpower.log"))
    if not os.environ.get("LUXPOWER_ALERTS_FILE"):
        monkeypatch.setenv("LUXPOWER_ALERTS_FILE", str(tmp_path / "alerts.jsonl"))
    if not os.environ.get("LUXPOWER_STATUS_FILE"):
        monkeypatch.setenv("LUXPOWER_STATUS_FILE", str(tmp_path / "status.json"))
    if not os.environ.get("LUXPOWER_ALERT_STATE_FILE"):
        monkeypatch.setenv("LUXPOWER_ALERT_STATE_FILE", str(tmp_path / "alert_state.json"))
    if not os.environ.get("LUXPOWER_LOCKS_DIR"):
        monkeypatch.setenv("LUXPOWER_LOCKS_DIR", str(tmp_path / "locks"))
    monkeypatch.delenv("LUXPOWER_ALERT_COOLDOWN_S", raising=False)
    monkeypatch.delenv("LUXPOWER_HA_NOTIFY_SERVICE", raising=False)
    monkeypatch.delenv("LUXPOWER_ALERT_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("LUXPOWER_REQUIRE_ALERT_DELIVERY", raising=False)


@pytest.fixture
def sample_db(tmp_path, monkeypatch):
    """A fresh v-current DB with no rows, and LUXPOWER_DB pointed at it."""
    from luxpower import db as ldb
    path = str(tmp_path / "luxpower.db")
    con = ldb.connect(path)
    ldb.ensure_schema(con)
    monkeypatch.setenv("LUXPOWER_DB", path)
    yield con
    con.close()


@pytest.fixture
def seeded_sample_db(sample_db, store_sample):
    """The same, with every sample source imported: 6 phase-1 sources + 7 phase-2 tables."""
    from luxpower import db as ldb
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


@pytest.fixture
def isolated_state(tmp_path, monkeypatch):
    """Pin the ambient state a suite must not inherit from the tree it runs in.

    The production code resolves these at call time from the repo root, so a suite that
    exercises it reads whatever the *deployment* has: a real mute file, a real
    `.luxpower_db_config.json` that switches the store to sqlite, real logs. In a
    worktree those files are absent and the same suite passes, which is why this used to
    be an autouse fixture - and why deleting it surfaced 15 failures in the deployment
    tree. It is opt-in now: a file that needs it says so with
    `pytestmark = pytest.mark.usefixtures("isolated_state")`, so the dependency is
    visible instead of global.
    """
    state = tmp_path / ".luxpower_sync_state.json"
    mute = tmp_path / ".luxpower_alert_mute.json"
    monkeypatch.setenv("LUXPOWER_SYNC_STATE", str(state))
    monkeypatch.setenv("LUXPOWER_ALERT_MUTE", str(mute))
    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(tmp_path / "logs"))
    (tmp_path / "logs").mkdir(exist_ok=True)

    # TASK-54: the store is the only writer, so a suite that exercises a write needs
    # one. It is as ambient as the state paths were - the production code resolves
    # LUXPOWER_DB from the repo root - so it is pinned here for the same reason.
    from luxpower import db as ldb
    db = str(tmp_path / "luxpower.db")
    con = ldb.connect(db)
    ldb.ensure_schema(con)
    con.close()
    monkeypatch.setenv("LUXPOWER_DB", db)

    for module_name, attribute, value in (("luxpower.ha_sync", "STATE_FILE", state),
                                          ("luxpower.watch", "MUTE_FILE", mute)):
        module = sys.modules.get(module_name)
        if module is not None:
            monkeypatch.setattr(module, attribute, str(value))
            assert str(tmp_path) in getattr(module, attribute), \
                f"{module_name}.{attribute} still points outside tmp_path"


# --- the ResourceWarning gate (TASK-56) --------------------------------------------

_LEAKS = []


def pytest_warning_recorded(warning_message, when, nodeid, location):
    """Collect every ResourceWarning so the session can fail on it.

    `-W error::ResourceWarning` cannot do this: an unclosed file is reported from
    `__del__`, so CPython prints it through the unraisable hook and the warning never
    reaches a filter - the flag exits 0 with leaks in place. A leak therefore has to be
    turned into a failure here, where the warnings plugin has already caught it.
    """
    if warning_message.category is ResourceWarning:
        where = f"{os.path.basename(warning_message.filename)}:{warning_message.lineno}"
        _LEAKS.append((where, str(warning_message.message)))


def pytest_sessionfinish(session, exitstatus):
    if not _LEAKS:
        return
    counts = {}
    for where, _ in _LEAKS:
        counts[where] = counts.get(where, 0) + 1
    print(f"\n\nTASK-56 GATE: {len(_LEAKS)} ResourceWarning(s) over {len(counts)} site(s):")
    for where, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"  {where:34s} {n:4d}")
    session.exitstatus = 1
