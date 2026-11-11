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


@pytest.mark.legacy
@pytest.mark.parametrize("suite", LEGACY_SUITES, ids=lambda p: p.split("/")[-1][:-3])
def test_legacy_suite(suite):
    path = os.path.join(ROOT, suite)
    assert os.path.exists(path), f"{suite} is listed in LEGACY_SUITES but does not exist"
    proc = subprocess.run([sys.executable, path], cwd=ROOT, capture_output=True, text=True, timeout=900)
    output = proc.stdout + proc.stderr
    assert proc.returncode == 0, f"{suite} exited {proc.returncode}\n{output[-3000:]}"
    # Every suite returns non-zero on failure and prints its own counts; these two
    # checks catch the failure that would otherwise hide: a suite that stops
    # asserting (drifts to a no-op) still exits 0, so require it to say something
    # and never to report a failed check.
    assert output.strip(), f"{suite} printed nothing - did it stop running its checks?"
    assert "-> FAIL" not in output, output[-3000:]
