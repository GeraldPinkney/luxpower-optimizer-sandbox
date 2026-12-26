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
        "forecast_plane_probe.py",
        "job_runner.py",
        "shadow_forecast.py",
        "status_server.py",
        "trial_heartbeat.py",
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
        ("forecast_plane_probe.py", ["invalid"], 2),
        ("job_runner.py", [], 2),
        ("shadow_forecast.py", ["--bogus-flag"], 2),
        ("solar_page.py", ["--bogus-flag"], 2),
        ("status_server.py", ["--bogus-flag"], 2),
        ("trial_heartbeat.py", ["--bogus-flag"], 2),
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

    # 2. bin/trial_preflight.py --json against empty current-schema (v8) DB exits 1 and emits valid JSON report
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


def test_remaining_bin_entrypoints_offline_cli_contracts(tmp_path):
    """Cover ha_sync, watch, trial_heartbeat, trial_log, forecast_daily_review, optimizer, and charts (#175)."""
    env = _isolated_env(tmp_path)
    env["LUXPOWER_DAV_ENV_FILE"] = str(tmp_path / "missing_dav.env")
    env["LUXPOWER_PLAN_FILE"] = str(tmp_path / "plan.json")
    env["LUXPOWER_VIRTUAL_STATE_FILE"] = str(tmp_path / "vstate.json")
    env["LUXPOWER_DASHBOARD_HTML"] = str(tmp_path / "dash.html")

    # 1. ha_sync.py: missing portal env fails loudly with exit code 2
    res_hs = _run_bin("ha_sync.py", [], env)
    assert res_hs.returncode == 2
    assert "credential file not found" in res_hs.stderr

    # 2. watch.py: missing portal env emits CHECK_FAILED and exits 1
    res_w = _run_bin("watch.py", [], env)
    assert res_w.returncode == 1
    assert "CHECK_FAILED" in res_w.stdout

    # 3. trial_heartbeat.py: --offline --no-state runs without touching network or state
    res_hb = _run_bin("trial_heartbeat.py", ["--offline", "--no-state", "--data-dir", str(tmp_path)], env)
    assert res_hb.returncode == 0, res_hb.stderr
    assert "offline mode" in res_hb.stdout

    # 4. trial_log.py: rejects invalid ISO date loudly (exit 1)
    res_tl = _run_bin("trial_log.py", ["not-a-date"], env)
    assert res_tl.returncode == 1
    assert "Invalid isoformat string" in res_tl.stderr

    # 5. forecast_daily_review.py: fails loudly when store DB is absent (exit 1)
    res_fdr = _run_bin("forecast_daily_review.py", [], env)
    assert res_fdr.returncode == 1
    assert "OperationalError" in res_fdr.stderr

    # 6. optimizer.py: prints dry-run banner and fails loudly when store DB is absent (exit 1)
    res_opt = _run_bin("optimizer.py", ["PASS_1_MORNING"], env)
    assert res_opt.returncode == 1
    assert "Dry Run: True" in res_opt.stdout
    assert "OperationalError" in res_opt.stderr

    # 7. charts.py: thin wrapper propagates luxpower.charts.main() exit status without hitting network
    charts_script = "charts.py"
    charts_probe = (
        "import pathlib, runpy, sys\n"
        f"sys.path.insert(0, {str(REPO_ROOT / 'src')!r})\n"
        "import luxpower.charts as mod\n"
        "called = []\n"
        "mod.main = lambda: (called.append(True) or 7)\n"
        "try:\n"
        f"    runpy.run_path({str(REPO_ROOT / 'bin' / charts_script)!r}, run_name='__main__')\n"
        "except SystemExit as exc:\n"
        "    assert called == [True] and exc.code == 7, (called, exc.code)\n"
    )
    res_ch = subprocess.run(
        [sys.executable, "-c", charts_probe],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert res_ch.returncode == 0, res_ch.stderr


def test_cli_contracts_cover_every_bin_entrypoint():
    """Meta-contract: all tracked bin/*.py entry points are named in this test module."""
    actual = sorted(p.name for p in (REPO_ROOT / "bin").glob("*.py"))
    src = pathlib.Path(__file__).read_text(encoding="utf-8")
    missing = [name for name in actual if f'"{name}"' not in src]
    assert missing == [], f"bin/*.py scripts missing CLI contract coverage: {missing}"
