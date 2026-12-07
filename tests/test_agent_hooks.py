"""Tests for Antigravity workspace lifecycle hooks (`.agents/hooks.json` & guard script)."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import re
import subprocess
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
HOOKS_JSON = REPO_ROOT / ".agents" / "hooks.json"
GUARD_SCRIPT = REPO_ROOT / ".agents" / "hooks" / "guard_pretool.py"


def _load_guard_module():
    assert GUARD_SCRIPT.is_file(), f"missing guard script at {GUARD_SCRIPT}"
    spec = importlib.util.spec_from_file_location("guard_pretool", GUARD_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_hooks_json_schema_and_matchers():
    assert HOOKS_JSON.is_file(), f"missing {HOOKS_JSON}"
    data = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))
    assert isinstance(data, dict) and data, "hooks.json must map hook names to definitions"

    pre_tool_matchers: list[str] = []
    commands: list[str] = []
    for _name, hook_def in data.items():
        for entry in hook_def.get("PreToolUse", []):
            pre_tool_matchers.append(entry["matcher"])
            for handler in entry.get("hooks", []):
                commands.append(handler["command"])

    assert pre_tool_matchers, "expected at least one PreToolUse hook"
    for tool_name in ("write_file", "edit_file", "write_to_file", "replace_file_content", "run_command"):
        assert any(re.search(pattern, tool_name) for pattern in pre_tool_matchers), (
            f"no PreToolUse matcher covers tool {tool_name!r}"
        )
    assert any("guard_pretool.py" in cmd for cmd in commands)
    assert GUARD_SCRIPT.is_file()


@pytest.mark.parametrize(
    ("tool_name", "arg_key", "target_path"),
    [
        ("write_file", "Path", "/repo/tests/fixtures/planner_golden.json"),
        ("edit_file", "Path", "tests/fixtures/store_sample/logs/history.csv"),
        ("write_to_file", "TargetFile", r"C:\work\luxpower\tests\fixtures\planner_golden.json"),
        ("replace_file_content", "TargetFile", "/repo/tests/fixtures/wmanage_login_eu.json"),
    ],
)
def test_guard_denies_fixture_edits_by_default(tool_name, arg_key, target_path, monkeypatch):
    monkeypatch.delenv("LUXPOWER_ALLOW_FIXTURE_EDIT", raising=False)
    guard = _load_guard_module()
    result = guard.evaluate({"toolCall": {"name": tool_name, "args": {arg_key: target_path}}})
    assert result["decision"] == "deny"
    assert "golden-fixture.md" in result["reason"]


def test_guard_allows_fixture_edit_with_explicit_override(monkeypatch):
    monkeypatch.setenv("LUXPOWER_ALLOW_FIXTURE_EDIT", "1")
    guard = _load_guard_module()
    result = guard.evaluate({"toolCall": {"name": "edit_file", "args": {"Path": "tests/fixtures/planner_golden.json"}}})
    assert result["decision"] == "allow"


@pytest.mark.parametrize(
    "secret_path",
    [
        ".env",
        ".env.local",
        "/opt/data/.luxpower.env",
        "/opt/data/.homeassistant.env",
        r"C:\repo\.nextcloud_dav.env",
    ],
)
def test_guard_denies_env_secret_file_edits(secret_path):
    guard = _load_guard_module()
    result = guard.evaluate({"toolCall": {"name": "write_file", "args": {"Path": secret_path}}})
    assert result["decision"] == "deny"
    assert "secret" in result["reason"].lower() or "credential" in result["reason"].lower()


def test_guard_allows_normal_source_and_test_edits():
    guard = _load_guard_module()
    for path in ("src/luxpower/optimizer.py", "tests/test_fixture_integrity.py", "AGENTS.md"):
        result = guard.evaluate({"toolCall": {"name": "edit_file", "args": {"Path": path}}})
        assert result == {"decision": "allow"}


@pytest.mark.parametrize(
    "cmd",
    [
        "git push upstream main",
        "git push -u upstream issue-21",
        "git remote set-url --push upstream git@github.com:GeraldPinkney/luxpower-optimizer.git",
        "gh pr create -R GeraldPinkney/luxpower-optimizer --title test",
        "gh issue close 10 -R GeraldPinkney/luxpower-optimizer",
        "uv run python tests/test_planner_golden.py --update",
    ],
)
def test_guard_denies_forbidden_commands(cmd, monkeypatch):
    monkeypatch.delenv("LUXPOWER_ALLOW_FIXTURE_EDIT", raising=False)
    guard = _load_guard_module()
    result = guard.evaluate({"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
    assert result["decision"] == "deny"


@pytest.mark.parametrize(
    "cmd",
    [
        "git push origin issue-21-repo-practices-hardening",
        "git push -u origin main",
        "gh pr create -R GeraldPinkney/luxpower-optimizer-sandbox --base main --head issue-21",
        "gh pr merge 22 -R GeraldPinkney/luxpower-optimizer-sandbox --rebase --delete-branch",
        "gh issue close 21 -R GeraldPinkney/luxpower-optimizer-sandbox",
    ],
)
def test_guard_forces_approval_on_remote_sandbox_mutations(cmd):
    guard = _load_guard_module()
    result = guard.evaluate({"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
    assert result["decision"] == "force_ask"


@pytest.mark.parametrize(
    "cmd",
    [
        "uv run pytest -m 'not live and not liveseed'",
        "uv run python tests/test_repo_boundary.py",
        "git status --short",
        "git commit -m 'chore: test'",
        "gh issue list -R GeraldPinkney/luxpower-optimizer-sandbox --state open",
        "gh pr checks 22 -R GeraldPinkney/luxpower-optimizer-sandbox --watch",
        "git fetch upstream",
    ],
)
def test_guard_allows_safe_commands(cmd):
    guard = _load_guard_module()
    result = guard.evaluate({"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
    assert result == {"decision": "allow"}


def test_guard_cli_stdin_stdout_contract():
    payload = json.dumps({"toolCall": {"name": "write_file", "args": {"Path": "tests/fixtures/planner_golden.json"}}})
    proc = subprocess.run(
        [sys.executable, str(GUARD_SCRIPT)],
        input=payload,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["decision"] == "deny"


def test_guard_cli_handles_empty_or_invalid_stdin_safely():
    proc = subprocess.run(
        [sys.executable, str(GUARD_SCRIPT)],
        input="not-json",
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["decision"] == "allow"
