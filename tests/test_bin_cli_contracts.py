"""Offline CLI contract tests for bin/*.py entry points (Issue #17)."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

import pytest

from luxpower import db as ldb

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _isolated_env(tmp_path: pathlib.Path) -> dict[str, str]:
    env = os.environ.copy()
    env["LUXPOWER_DATA_DIR"] = str(tmp_path)
    env["LUXPOWER_DB"] = str(tmp_path / "luxpower.db")
    env["LUXPOWER_LOG"] = str(tmp_path / "luxpower.log")
    env["LUXPOWER_ALERTS_FILE"] = str(tmp_path / "alerts.jsonl")
    env["LUXPOWER_STATUS_FILE"] = str(tmp_path / "status.json")
    env["LUXPOWER_HA_ENV_FILE"] = str(tmp_path / "missing_ha.env")
    env["LUXPOWER_ENV_FILE"] = str(tmp_path / "missing_lux.env")
    env["LUXPOWER_SOLAR_PUBLISH_STATE"] = str(tmp_path / "solar_publish_state.json")
    return env


def _run_bin(script: str, args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(REPO_ROOT / "bin" / script), *args],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )


@pytest.mark.parametrize(
    "script",
    [
        "entrypoint.py",
        "job_runner.py",
        "status_server.py",
        "trial_preflight.py",
        "verify_daily_catchup.py",
    ],
)
def test_argparse_bin_entrypoints_support_help(script, tmp_path):
    res = _run_bin(script, ["--help"], _isolated_env(tmp_path))
    assert res.returncode == 0, res.stderr
    assert "usage:" in res.stdout.lower()


@pytest.mark.parametrize(
    ("script", "args", "expected_code"),
    [
        ("entrypoint.py", ["--bogus-flag"], 2),
        ("job_runner.py", [], 2),
        ("solar_page.py", ["--bogus-flag"], 2),
        ("status_server.py", ["--bogus-flag"], 2),
        ("trial_preflight.py", ["--bogus-flag"], 2),
    ],
)
def test_bin_entrypoints_reject_invalid_cli_usage_nonzero(script, args, expected_code, tmp_path):
    res = _run_bin(script, args, _isolated_env(tmp_path))
    assert res.returncode == expected_code, f"{script} {args}: rc={res.returncode} err={res.stderr!r}"
    assert res.stderr.strip() != ""


def test_bin_job_runner_list_and_preflight_json_offline_contracts(tmp_path):
    env = _isolated_env(tmp_path)

    # 1. bin/job_runner.py --list runs offline and lists scheduled manifest jobs
    res_list = _run_bin("job_runner.py", ["--list"], env)
    assert res_list.returncode == 0, res_list.stderr
    assert "ha_sync" in res_list.stdout

    # 2. bin/trial_preflight.py --json against empty v6 DB exits 1 and emits valid JSON report
    db_file = tmp_path / "preflight.db"
    con = ldb.connect(str(db_file))
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()
    res_pf = _run_bin(
        "trial_preflight.py",
        ["--db", str(db_file), "--log", str(tmp_path / "no.log"), "--cron", str(tmp_path / "no.json"), "--json"],
        env,
    )
    assert res_pf.returncode == 1, res_pf.stderr
    payload = json.loads(res_pf.stdout)
    assert payload["ok"] is False and len(payload["checks"]) == 9

    # 3. bin/post_analysis.py with missing HA credentials exits 1 with a single FAIL line
    res_pa = _run_bin("post_analysis.py", [], env)
    assert res_pa.returncode == 1
    lines = res_pa.stdout.strip().splitlines()
    assert len(lines) == 1 and lines[0].startswith("FAIL:")
