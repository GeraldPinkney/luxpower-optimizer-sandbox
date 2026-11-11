"""Runs the unconverted legacy suites under pytest (TASK-38).

Each entry is a standalone script that prints its own PASS/FAIL lines and returns
non-zero on failure. Driving it as a subprocess gives one command and one exit
code without rewriting 5,500 lines in one go; as a suite is converted
(TASK-39..TASK-44) its name comes off tests/conftest.py's LEGACY_SUITES and its
cases appear individually.

    pytest -q                 # everything
    pytest -q -m legacy       # only the unconverted suites
    pytest -q -m "not legacy" # only the converted ones

The list lives in conftest.py so the same names drive `collect_ignore`; a name here
that no longer exists fails loudly rather than silently dropping coverage.
"""
import os
import subprocess
import sys

import pytest

from conftest import LEGACY_SUITES, ROOT

# Suites that pin their own store behaviour and must see the real config they set up.
STORE_SUITES = {
    "tests/test_db_mirror.py",
    "tests/test_db_read_switch.py",
    "tests/test_phase2_forecast_store.py",
    "tests/test_migrate_csv_to_sqlite.py",
}
# Deliberately inspects the deployment store: it is the P-64 close-out checker, not
# a unit test, so isolating it would test nothing.
LIVE_STATE_SUITES = {"tests/test_p64_catchup.py"}
# The deployment tree is not a test environment: the suites resolve their state files
# relative to the repo root, so running them there rewrites live .luxpower_*.json
# (it did, 11 Nov - the state machine recorded a fake rejection). Tests are run from a
# worktree; the deployment tree's gate is the P-64 close-out check.
DEPLOYMENT_ROOT = "/opt/data/scripts"


@pytest.mark.legacy
@pytest.mark.parametrize("suite", LEGACY_SUITES, ids=lambda p: p.split("/")[-1][:-3])
def test_legacy_suite(suite, tmp_path):
    if ROOT == DEPLOYMENT_ROOT:
        pytest.skip("deployment tree: run pytest from a worktree; suites write ROOT-relative state")
    path = os.path.join(ROOT, suite)
    assert os.path.exists(path), f"{suite} is listed in LEGACY_SUITES but does not exist"
    env = os.environ.copy()
    # The autouse isolation fixture sets these for in-process tests; a subprocess
    # suite must start from its own defaults, not from a sibling test's tmp_path.
    for inherited in ("LUXPOWER_SYNC_STATE", "LUXPOWER_ALERT_MUTE", "LUXPOWER_DATA_DIR",
                      "LUXPOWER_DB_CONFIG", "LUXPOWER_DB", "LUXPOWER_READ", "LUXPOWER_FLAT_WRITE",
                      "LUXPOWER_DB_MIRROR"):
        env.pop(inherited, None)
    if suite not in LIVE_STATE_SUITES:
        # The deployment switch file must not decide what a test asserts.
        env["LUXPOWER_DB_CONFIG"] = str(tmp_path / "switch.json")
    if suite not in STORE_SUITES | LIVE_STATE_SUITES:
        # The P-64 read switch made several suites non-hermetic: they write temp flat
        # files and then read them back, but with read=sqlite the store answered
        # instead and the assertion tested deployment state. Pin the flat-file path
        # and a private database so a suite behaves identically in a worktree and in
        # the deployment tree. The store path is covered by STORE_SUITES.
        env.update({
            "LUXPOWER_READ": "csv",
            "LUXPOWER_FLAT_WRITE": "true",
            "LUXPOWER_DB_MIRROR": "0",
            "LUXPOWER_DB": str(tmp_path / "shim.db"),
        })
    proc = subprocess.run([sys.executable, path], cwd=ROOT, capture_output=True, text=True,
                          timeout=900, env=env)
    output = proc.stdout + proc.stderr
    assert proc.returncode == 0, f"{suite} exited {proc.returncode}\n{output[-3000:]}"
    # Every suite returns non-zero on failure and prints its own counts; these two
    # checks catch the failure that would otherwise hide: a suite that stops
    # asserting (drifts to a no-op) still exits 0, so require it to say something
    # and never to report a failed check.
    assert output.strip(), f"{suite} printed nothing - did it stop running its checks?"
    assert "-> FAIL" not in output, output[-3000:]
