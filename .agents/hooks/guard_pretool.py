#!/usr/bin/env python3
"""Antigravity PreToolUse safety hook for luxpower-optimizer-sandbox.

Reads Antigravity's JSON hook payload from stdin and writes a JSON decision
object (`allow`, `force_ask`, or `deny`) to stdout. Stdlib-only so it runs on
Linux, macOS, and Windows with no extra dependencies.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import sys
from typing import Any

_FILE_EDIT_TOOLS = {
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
}

_FIXTURE_PATH_RE = re.compile(r"(?:^|/)tests/fixtures(?:/|$)", re.IGNORECASE)
_UPSTREAM_REPO_RE = re.compile(r"GeraldPinkney/luxpower-optimizer(?![\w-])", re.IGNORECASE)
_GIT_PUSH_RE = re.compile(r"(?:^|[;&|]\s*)git(?:\s+-\S+(?:\s+\S+)?)*\s+push\b", re.IGNORECASE)
_GIT_PUSH_UPSTREAM_RE = re.compile(
    r"(?:^|[;&|]\s*)git(?:\s+-\S+(?:\s+\S+)?)*\s+push\b[^\n;&|]*\bupstream\b",
    re.IGNORECASE,
)
_GIT_REMOTE_UPSTREAM_RE = re.compile(
    r"(?:^|[;&|]\s*)git\s+remote\s+set-url\b[^\n;&|]*\bupstream\b",
    re.IGNORECASE,
)
_GH_MUTATION_RE = re.compile(
    r"(?:^|[;&|]\s*)gh\s+(?:pr\s+(?:create|merge|close|edit|comment)|issue\s+(?:create|close|edit|comment)|project\s+\S+)",
    re.IGNORECASE,
)
_GH_APPROVAL_GATE_RE = re.compile(
    r"(?:^|[;&|]\s*)gh\s+(?:pr\s+(?:create|merge)|issue\s+close)\b",
    re.IGNORECASE,
)
_GOLDEN_UPDATE_RE = re.compile(r"test_planner_golden\.py\b[^\n;&|]*--update\b", re.IGNORECASE)


def _normalize_path(raw_path: str) -> str:
    return raw_path.replace("\\", "/").strip()


def _is_env_secret_file(norm_path: str) -> bool:
    name = posixpath.basename(norm_path).lower()
    if name in {".env.example", ".env.template", ".env.sample"}:
        return False
    return name == ".env" or name.startswith(".env.") or name.endswith(".env")


def _evaluate_file_edit(args: dict[str, Any]) -> dict[str, str]:
    raw_path = args.get("Path") or args.get("TargetFile") or ""
    if not isinstance(raw_path, str) or not raw_path:
        return {"decision": "allow"}

    norm_path = _normalize_path(raw_path)

    if _is_env_secret_file(norm_path):
        return {
            "decision": "deny",
            "reason": (
                f"Blocked edit to credential/secret file {raw_path!r}. "
                "Credentials live in external env files and must never be modified or committed (AGENTS.md)."
            ),
        }

    if _FIXTURE_PATH_RE.search(norm_path) and os.environ.get("LUXPOWER_ALLOW_FIXTURE_EDIT") != "1":
        return {
            "decision": "deny",
            "reason": (
                f"Blocked edit to protected fixture {raw_path!r}. "
                "See .agents/rules/golden-fixture.md — fixtures require explicit owner approval "
                "(set LUXPOWER_ALLOW_FIXTURE_EDIT=1 only after approval)."
            ),
        }

    return {"decision": "allow"}


def _evaluate_command(args: dict[str, Any]) -> dict[str, str]:
    cmd = args.get("CommandLine") or ""
    if not isinstance(cmd, str) or not cmd.strip():
        return {"decision": "allow"}

    if _GOLDEN_UPDATE_RE.search(cmd) and os.environ.get("LUXPOWER_ALLOW_FIXTURE_EDIT") != "1":
        return {
            "decision": "deny",
            "reason": (
                "Blocked `test_planner_golden.py --update`. "
                "Golden fixtures require explicit owner approval (see .agents/rules/golden-fixture.md)."
            ),
        }

    if _GIT_PUSH_UPSTREAM_RE.search(cmd) or _GIT_REMOTE_UPSTREAM_RE.search(cmd):
        return {
            "decision": "deny",
            "reason": (
                "Blocked push or remote mutation targeting upstream production repo "
                "`GeraldPinkney/luxpower-optimizer` (sandbox isolation rule in AGENTS.md)."
            ),
        }

    if _GH_MUTATION_RE.search(cmd) and _UPSTREAM_REPO_RE.search(cmd):
        return {
            "decision": "deny",
            "reason": (
                "Blocked GitHub write targeting upstream production repo "
                "`GeraldPinkney/luxpower-optimizer`. Target `GeraldPinkney/luxpower-optimizer-sandbox` instead."
            ),
        }

    if _GIT_PUSH_RE.search(cmd) or _GH_APPROVAL_GATE_RE.search(cmd):
        return {
            "decision": "force_ask",
            "reason": (
                "Remote git/GitHub mutation (`git push`, `gh pr create/merge`, `gh issue close`) "
                "requires explicit user confirmation (AGENTS.md approval gate)."
            ),
        }

    return {"decision": "allow"}


def evaluate(payload: dict[str, Any]) -> dict[str, str]:
    """Evaluate a PreToolUse hook payload and return an Antigravity decision object."""
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return {"decision": "allow"}

    tool_name = tool_call.get("name")
    args = tool_call.get("args")
    if not isinstance(tool_name, str) or not isinstance(args, dict):
        return {"decision": "allow"}

    if tool_name in _FILE_EDIT_TOOLS:
        return _evaluate_file_edit(args)
    if tool_name == "run_command":
        return _evaluate_command(args)
    return {"decision": "allow"}


def main() -> int:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        payload = {}
    decision = evaluate(payload) if isinstance(payload, dict) else {"decision": "allow"}
    print(json.dumps(decision))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
