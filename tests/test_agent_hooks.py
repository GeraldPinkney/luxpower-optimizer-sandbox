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
    for tool_name in (
        "write_file",
        "edit_file",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
        "apply_patch",
        "patch_file",
        "delete_file",
        "run_command",
    ):
        assert any(re.search(pattern, tool_name) for pattern in pre_tool_matchers), (
            f"no PreToolUse matcher covers tool {tool_name!r}"
        )
    for readonly_tool in ("read_file", "view_file", "grep_search", "find_by_name", "list_dir"):
        assert not any(re.search(pattern, readonly_tool) for pattern in pre_tool_matchers), (
            f"read-only tool {readonly_tool!r} must not match PreToolUse hook"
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
        "bash -lc 'git push origin issue-53-pretool-guard-hardening'",
        "uv run gh pr merge 22 -R GeraldPinkney/luxpower-optimizer-sandbox --rebase",
    ],
)
def test_guard_requests_approval_on_remote_sandbox_mutations(cmd):
    guard = _load_guard_module()
    result = guard.evaluate({"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
    assert result["decision"] == "ask"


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


@pytest.mark.parametrize("raw_stdin", ["not-json", "", "   ", "[]"])
def test_guard_cli_fails_closed_on_empty_or_invalid_stdin(raw_stdin):
    proc = subprocess.run(
        [sys.executable, str(GUARD_SCRIPT)],
        input=raw_stdin,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["decision"] == "force_ask"


# --- Issue #53: wrapper unwrapping, shell .env scanning, mutating tools, fail-closed ---


@pytest.mark.parametrize(
    "cmd",
    [
        "bash -lc 'git push upstream main'",
        'sh -c "git push -u upstream issue-53"',
        "uv run git push upstream main",
        "env FOO=1 git remote set-url upstream https://example.com/repo.git",
        "bash -ec 'gh pr create -R GeraldPinkney/luxpower-optimizer --title test'",
        "python3 -c \"import subprocess; subprocess.run(['git', 'push', 'upstream', 'main'])\"",
        "python -c \"import os; os.system('git push upstream main')\"",
        "bash -lc 'uv run python tests/test_planner_golden.py --update'",
        "uv run --no-sync python -c \"import subprocess; subprocess.run(['gh', 'issue', 'close', '1', '-R', 'GeraldPinkney/luxpower-optimizer'])\"",
    ],
)
def test_guard_denies_wrapped_forbidden_commands(cmd, monkeypatch):
    monkeypatch.delenv("LUXPOWER_ALLOW_FIXTURE_EDIT", raising=False)
    guard = _load_guard_module()
    result = guard.evaluate({"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
    assert result["decision"] == "deny", f"expected deny for wrapped command: {cmd!r} -> {result}"


@pytest.mark.parametrize(
    "cmd",
    [
        "cat /opt/data/.luxpower.env",
        "cp /opt/data/.luxpower.env ./.env",
        "head -n 5 .env",
        "tail -n 2 .env.local",
        "grep TOKEN /opt/data/.homeassistant.env",
        "rg TOKEN /opt/data/.homeassistant.env",
        "cat /secrets/luxpower.env",
        "ls /secrets",
        "bash -lc 'cat /opt/data/.nextcloud_dav.env'",
        "python3 -c \"print(open('/opt/data/.luxpower.env').read())\"",
        'git commit -m "$(cat /opt/data/.luxpower.env)"',
        "echo SECRET=1 > .env",
        "source /opt/data/.homeassistant.env",
        "git grep --no-index TOKEN /opt/data/.luxpower.env",
    ],
)
def test_guard_denies_shell_secret_env_access(cmd):
    guard = _load_guard_module()
    result = guard.evaluate({"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
    assert result["decision"] == "deny", f"expected deny for secret command: {cmd!r} -> {result}"


@pytest.mark.parametrize(
    "cmd",
    [
        "cat .env.example",
        "cp .env.example .env.template",
        'git grep ".luxpower.env"',
        'git grep -n "HA_ENV_FILE"',
        r'rg "\.homeassistant\.env" src tests',
        r'rg -n "\.env" docs/',
        'git commit -m "chore(hooks): block .env secret reads and upstream pushes"',
        'git commit -m "chore(hooks): block git push upstream and test_planner_golden.py --update"',
        "gh issue comment 53 -R GeraldPinkney/luxpower-optimizer-sandbox --body-file - <<'EOF'\n"
        "No .env* edits or upstream pushes.\nEOF",
    ],
)
def test_guard_allows_safe_env_example_and_repo_searches(cmd):
    guard = _load_guard_module()
    result = guard.evaluate({"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
    assert result == {"decision": "allow"}, f"unexpected block on safe command: {cmd!r} -> {result}"


def test_guard_covers_multi_replace_apply_patch_and_delete_file(monkeypatch):
    monkeypatch.delenv("LUXPOWER_ALLOW_FIXTURE_EDIT", raising=False)
    guard = _load_guard_module()

    assert (
        guard.evaluate(
            {
                "toolCall": {
                    "name": "multi_replace_file_content",
                    "args": {"TargetFile": "tests/fixtures/planner_golden.json"},
                }
            }
        )["decision"]
        == "deny"
    )
    assert (
        guard.evaluate({"toolCall": {"name": "multi_replace_file_content", "args": {"TargetFile": ".env"}}})["decision"]
        == "deny"
    )
    assert guard.evaluate(
        {"toolCall": {"name": "multi_replace_file_content", "args": {"TargetFile": "src/luxpower/alerts.py"}}}
    ) == {"decision": "allow"}

    fixture_patch = "*** Begin Patch\n*** Update File: tests/fixtures/planner_golden.json\n@@\n-1\n+2\n*** End Patch\n"
    assert guard.evaluate({"toolCall": {"name": "apply_patch", "args": {"Patch": fixture_patch}}})["decision"] == "deny"

    env_patch = "*** Begin Patch\n*** Add File: .env.local\n+SECRET=1\n*** End Patch\n"
    assert guard.evaluate({"toolCall": {"name": "apply_patch", "args": {"patch": env_patch}}})["decision"] == "deny"

    safe_patch = "*** Begin Patch\n*** Update File: src/luxpower/alerts.py\n@@\n-a\n+b\n*** End Patch\n"
    assert guard.evaluate({"toolCall": {"name": "apply_patch", "args": {"Patch": safe_patch}}}) == {"decision": "allow"}

    assert (
        guard.evaluate({"toolCall": {"name": "delete_file", "args": {"Path": "/opt/data/.luxpower.env"}}})["decision"]
        == "deny"
    )


def test_guard_fails_closed_on_unknown_tool_or_missing_edit_path():
    guard = _load_guard_module()

    assert (
        guard.evaluate({"toolCall": {"name": "mystery_mutator", "args": {"Path": "src/a.py"}}})["decision"]
        == "force_ask"
    )
    assert guard.evaluate({"toolCall": {"name": "apply_patch", "args": {}}})["decision"] == "force_ask"
    assert guard.evaluate({"toolCall": {"name": "write_file", "args": {}}})["decision"] == "force_ask"
    assert guard.evaluate({})["decision"] == "force_ask"
    assert guard.evaluate({"toolCall": "not-a-dict"})["decision"] == "force_ask"


@pytest.mark.parametrize(
    "cmd",
    [
        "cp /tmp/x tests/fixtures/planner_golden.json",
        "sed -i 's/a/b/' tests/fixtures/planner_golden.json",
        "rm tests/fixtures/planner_golden.json",
        "gh api repos/GeraldPinkney/luxpower-optimizer/issues -X POST -f title=hi",
        "gh repo delete GeraldPinkney/luxpower-optimizer",
        "python3 - <<'PY'\nprint(open('/opt/data/.luxpower.env').read())\nPY",
        "printenv LUX_PASS",
        "cat ~/.ssh/id_ed25519",
    ],
)
def test_guard_denies_wave1_bypass_vectors(cmd, monkeypatch):
    """#167: block shell fixture edits, upstream gh api/repo writes, py heredocs, and env/SSH secrets."""
    monkeypatch.delenv("LUXPOWER_ALLOW_FIXTURE_EDIT", raising=False)
    guard = _load_guard_module()
    result = guard.evaluate({"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
    assert result["decision"] == "deny", f"expected deny for {cmd!r} -> {result}"


def test_guard_protects_checksum_manifest_and_gates_sandbox_gh_mutations(monkeypatch):
    """#167: protect fixture_checksums.sha256 and ask on gh pr ready/close/edit & issue create."""
    monkeypatch.delenv("LUXPOWER_ALLOW_FIXTURE_EDIT", raising=False)
    guard = _load_guard_module()

    assert (
        guard.evaluate({"toolCall": {"name": "write_file", "args": {"Path": "tests/fixture_checksums.sha256"}}})[
            "decision"
        ]
        == "deny"
    )

    for cmd in (
        "gh pr ready 10 -R GeraldPinkney/luxpower-optimizer-sandbox",
        "gh pr close 10 -R GeraldPinkney/luxpower-optimizer-sandbox",
        "gh pr edit 10 -R GeraldPinkney/luxpower-optimizer-sandbox --add-label bug",
        "gh issue create -R GeraldPinkney/luxpower-optimizer-sandbox --title x",
    ):
        result = guard.evaluate({"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
        assert result["decision"] == "ask", f"expected ask for {cmd!r} -> {result}"

    # Read-only gh api GET remains allowed.
    get_res = guard.evaluate(
        {
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "gh api repos/GeraldPinkney/luxpower-optimizer/issues"},
            }
        }
    )
    assert get_res["decision"] == "allow"
