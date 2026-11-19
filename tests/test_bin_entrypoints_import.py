#!/usr/bin/env python3
"""Gate: every bin/*.py entry point must import cleanly in a fresh interpreter.

Cron invokes bin/*.py entry points directly, whereas the rest of the test suite
imports library modules under src/luxpower/. That asymmetry allowed a circular
import between luxpower.forecast_plane_probe and luxpower.optimizer to pass all
tests and kill a daily cron job at import time (P-72).
"""

import os
import pathlib
import subprocess
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
BIN_ENTRYPOINTS = sorted((REPO_ROOT / "bin").glob("*.py"))


def test_bin_entrypoints_glob_finds_all_scripts():
    assert len(BIN_ENTRYPOINTS) >= 10, (
        f"expected at least 10 entry points under bin/, found {len(BIN_ENTRYPOINTS)}"
    )


@pytest.mark.parametrize("path", BIN_ENTRYPOINTS, ids=lambda p: p.name)
def test_bin_entrypoint_imports_cleanly(path, tmp_path):
    env = os.environ.copy()
    env["LUXPOWER_DATA_DIR"] = str(tmp_path)
    env.pop("PYTHONPATH", None)

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import runpy,sys; runpy.run_path(sys.argv[1], run_name='not_main')",
            str(path),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"{path.name} failed on import (rc={result.returncode}):\n{result.stderr}"
    )
    assert result.stderr == "", f"{path.name} wrote to stderr on import:\n{result.stderr}"
