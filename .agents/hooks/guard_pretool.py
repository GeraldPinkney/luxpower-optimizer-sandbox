#!/usr/bin/env python3
"""Antigravity PreToolUse safety hook for luxpower-optimizer-sandbox.

Reads Antigravity's JSON hook payload from stdin and writes a JSON decision
object (`allow`, `ask`, `force_ask`, or `deny`) to stdout. Stdlib-only so it
runs on Linux, macOS, and Windows with no extra dependencies.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import shlex
import sys
from typing import Any

_FILE_EDIT_TOOLS = {
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "apply_patch",
    "patch_file",
    "delete_file",
}

_PATH_ARG_KEYS = ("Path", "TargetFile", "path", "file_path", "target_file", "FilePath")
_PATCH_ARG_KEYS = ("Patch", "patch", "input", "Diff", "diff")

_SHELL_WRAPPERS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
_POWERSHELL_WRAPPERS = {"powershell", "powershell.exe", "pwsh", "pwsh.exe"}
_CMD_WRAPPERS = {"cmd", "cmd.exe"}
_SIMPLE_RUNNER_WRAPPERS = {"nohup", "time", "command", "exec"}
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_PYTHON_BIN_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)*)?|py)(?:\.exe)?$", re.IGNORECASE)
_SHELL_C_FLAG_RE = re.compile(r"^-[A-Za-z]*c[A-Za-z]*$")

_FIXTURE_PATH_RE = re.compile(r"(?:^|/)tests/fixtures(?:/|$)", re.IGNORECASE)
_UPSTREAM_REPO_RE = re.compile(r"GeraldPinkney/luxpower-optimizer(?![\w-])", re.IGNORECASE)
_GIT_PUSH_RE = re.compile(r"(?:^|[;&|\s])git(?:\s+-\S+(?:\s+\S+)?)*\s+push\b", re.IGNORECASE)
_GIT_PUSH_UPSTREAM_RE = re.compile(
    r"(?:^|[;&|\s])git(?:\s+-\S+(?:\s+\S+)?)*\s+push\b[^\n;&|]*\bupstream\b",
    re.IGNORECASE,
)
_GIT_REMOTE_UPSTREAM_RE = re.compile(
    r"(?:^|[;&|\s])git(?:\s+-\S+(?:\s+\S+)?)*\s+remote\s+set-url\b[^\n;&|]*\bupstream\b",
    re.IGNORECASE,
)
_GH_MUTATION_RE = re.compile(
    r"(?:^|[;&|\s])gh\s+(?:pr\s+(?:create|merge|close|edit|comment)|issue\s+(?:create|close|edit|comment)|project\s+\S+)",
    re.IGNORECASE,
)
_GH_APPROVAL_GATE_RE = re.compile(
    r"(?:^|[;&|\s])gh\s+(?:pr\s+(?:create|merge)|issue\s+close)\b",
    re.IGNORECASE,
)
_GOLDEN_UPDATE_RE = re.compile(r"test_planner_golden\.py\b[^\n;&|]*--update\b", re.IGNORECASE)

_PATCH_FILE_HEADER_RE = re.compile(
    r"^(?:\*\*\*\s+(?:Update|Add|Delete)\s+File:\s*(.+)|"
    r"\*\*\*\s+Move\s+to:\s*(.+)|"
    r"(?:\+\+\+|---)\s+(?:[ab]/)?([^\t\n]+))$",
    re.MULTILINE,
)
_HEREDOC_START_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
_REDIRECT_PREFIX_RE = re.compile(r"^(?:\d*&?>+|<+|&>|2>&1)+")
_PYTHON_QUOTED_STR_RE = re.compile(r"""(['"])((?:\\.|(?!\1).)+)\1""")
_DECISION_SEVERITY = {"allow": 0, "ask": 1, "force_ask": 2, "deny": 3}


def _normalize_path(raw_path: str) -> str:
    return raw_path.replace("\\", "/").strip()


def _is_env_secret_file(norm_path: str) -> bool:
    name = posixpath.basename(norm_path.rstrip("/")).lower()
    if name in {".env.example", ".env.template", ".env.sample"}:
        return False
    return name == ".env" or name.startswith(".env.") or name.endswith(".env")


def _is_secret_path_token(raw_token: str) -> bool:
    """Return True if a command token references a secret `.env` file or `/secrets` path."""
    cleaned = raw_token.strip().strip("'\"")
    cleaned = _REDIRECT_PREFIX_RE.sub("", cleaned).strip().strip("'\"")
    if not cleaned:
        return False

    candidates = [cleaned]
    if "=" in cleaned and not cleaned.startswith("/"):
        _, rhs = cleaned.split("=", 1)
        if rhs:
            candidates.append(rhs.strip("'\""))

    for cand in candidates:
        norm = _normalize_path(cand)
        if not norm:
            continue
        lower = norm.lower()
        if lower == "/secrets" or lower.startswith("/secrets/") or "/secrets/" in lower:
            return True
        if _is_env_secret_file(norm):
            return True
        if "/opt/data/" in lower and ".env" in posixpath.basename(lower):
            return True
    return False


def _extract_edit_paths(args: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in _PATH_ARG_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            paths.append(val)
    for key in _PATCH_ARG_KEYS:
        val = args.get(key)
        if not isinstance(val, str) or not val.strip():
            continue
        for match in _PATCH_FILE_HEADER_RE.finditer(val):
            raw = next((g for g in match.groups() if g), "")
            cleaned = raw.strip()
            if cleaned and cleaned != "/dev/null":
                paths.append(cleaned)
    return paths


def _evaluate_file_edit(args: dict[str, Any]) -> dict[str, str]:
    paths = _extract_edit_paths(args)
    if not paths:
        return {
            "decision": "force_ask",
            "reason": "File edit tool call had no recognizable target path; refusing to fail open.",
        }

    for raw_path in paths:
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


def _extract_command_substitutions(cmd: str) -> list[str]:
    """Extract `$(...)` and backtick command substitutions outside single-quoted strings."""
    extracted: list[str] = []
    i = 0
    n = len(cmd)
    in_single = False
    in_double = False
    while i < n:
        ch = cmd[i]
        if ch == "\\" and not in_single and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue
        if not in_single and ch == "$" and i + 1 < n and cmd[i + 1] == "(":
            depth = 1
            start = i + 2
            j = start
            sub_single = False
            sub_double = False
            while j < n and depth > 0:
                c = cmd[j]
                if c == "\\" and not sub_single and j + 1 < n:
                    j += 2
                    continue
                if c == "'" and not sub_double:
                    sub_single = not sub_single
                elif c == '"' and not sub_single:
                    sub_double = not sub_double
                elif not sub_single and not sub_double:
                    if c == "(":
                        depth += 1
                    elif c == ")":
                        depth -= 1
                j += 1
            inner = cmd[start : j - 1 if depth == 0 else j].strip()
            if inner:
                extracted.append(inner)
            i = j
            continue
        if not in_single and ch == "`":
            j = i + 1
            while j < n and cmd[j] != "`":
                if cmd[j] == "\\" and j + 1 < n:
                    j += 2
                else:
                    j += 1
            inner = cmd[i + 1 : j].strip()
            if inner:
                extracted.append(inner)
            i = j + 1
            continue
        i += 1
    return extracted


def _strip_heredocs(cmd: str) -> tuple[str, list[str]]:
    """Strip heredoc body lines so PR/comment text does not false-positive on `.env`/upstream.

    Returns `(cleaned_cmd, extracted_unquoted_heredoc_substitutions)`.
    """
    lines = cmd.splitlines()
    if len(lines) <= 1:
        return cmd, []

    out_lines: list[str] = []
    extra_subs: list[str] = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        match = _HEREDOC_START_RE.search(line)
        out_lines.append(line)
        idx += 1
        if match:
            quoted, delim = match.group(1), match.group(2)
            body_lines: list[str] = []
            while idx < len(lines):
                if lines[idx].strip() == delim:
                    idx += 1
                    break
                body_lines.append(lines[idx])
                idx += 1
            if not quoted and body_lines:
                extra_subs.extend(_extract_command_substitutions("\n".join(body_lines)))
    return "\n".join(out_lines), extra_subs


def _split_shell_segments(cmd: str) -> list[str]:
    """Split a shell command on unquoted `;`, `&&`, `||`, `|`, and newlines."""
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == "\\" and not in_single and i + 1 < n:
            buf.append(ch)
            buf.append(cmd[i + 1])
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if ch in (";", "\n"):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 1
                continue
            if ch in ("&", "|"):
                if i + 1 < n and cmd[i + 1] == ch:
                    i += 2
                else:
                    i += 1
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _peel_wrapper_tokens(tokens: list[str]) -> list[str]:
    """Strip leading env assignments and common runner wrappers (`uv run`, `env`, `sudo`, etc.)."""
    cur = list(tokens)
    for _ in range(8):
        while cur and _ENV_ASSIGN_RE.match(cur[0]):
            cur.pop(0)
        if not cur:
            return cur
        head = posixpath.basename(_normalize_path(cur[0])).lower()
        if head in _SIMPLE_RUNNER_WRAPPERS:
            cur.pop(0)
            continue
        if head == "env":
            cur.pop(0)
            while cur:
                if cur[0] == "--":
                    cur.pop(0)
                    break
                if cur[0] in ("-u", "--unset", "-C", "--chdir", "-S", "--split-string"):
                    cur = cur[2:]
                elif cur[0].startswith("-") or _ENV_ASSIGN_RE.match(cur[0]):
                    cur.pop(0)
                else:
                    break
            continue
        if head == "sudo":
            cur.pop(0)
            while cur:
                if cur[0] == "--":
                    cur.pop(0)
                    break
                if cur[0] in ("-u", "-g", "-C", "-h", "-p", "-r", "-t"):
                    cur = cur[2:]
                elif cur[0].startswith("-") or _ENV_ASSIGN_RE.match(cur[0]):
                    cur.pop(0)
                else:
                    break
            continue
        if head == "timeout":
            cur.pop(0)
            while cur and cur[0].startswith("-"):
                if cur[0] in ("-k", "-s", "--kill-after", "--signal"):
                    cur = cur[2:]
                else:
                    cur.pop(0)
            if cur:
                cur.pop(0)  # duration argument
            continue
        if head == "xargs":
            cur.pop(0)
            while cur and cur[0].startswith("-"):
                if cur[0] in ("-I", "-L", "-n", "-P", "-d", "-E", "-s", "-a"):
                    cur = cur[2:]
                else:
                    cur.pop(0)
            continue
        if head in ("uv", "uv.exe") and len(cur) >= 2 and cur[1] == "run":
            cur = cur[2:]
            while cur and cur[0].startswith("-"):
                if cur[0] == "--":
                    cur.pop(0)
                    break
                if cur[0] in (
                    "-p",
                    "--python",
                    "--with",
                    "--with-editable",
                    "--with-requirements",
                    "--extra",
                    "--group",
                    "--directory",
                    "--project",
                    "--env-file",
                ):
                    cur = cur[2:]
                else:
                    cur.pop(0)
            continue
        break
    return cur


def _extract_shell_c_payload(tokens: list[str]) -> str | None:
    if not tokens:
        return None
    head = posixpath.basename(_normalize_path(tokens[0])).lower()
    if head in _SHELL_WRAPPERS:
        i = 1
        while i < len(tokens):
            tok = tokens[i]
            if tok == "--":
                break
            if _SHELL_C_FLAG_RE.match(tok) or tok == "--command":
                return tokens[i + 1] if i + 1 < len(tokens) else None
            if not tok.startswith("-"):
                break
            i += 1
    elif head in _CMD_WRAPPERS:
        for i in range(1, len(tokens)):
            if tokens[i].lower() in ("/c", "/k"):
                return " ".join(tokens[i + 1 :]) if i + 1 < len(tokens) else None
    elif head in _POWERSHELL_WRAPPERS:
        for i in range(1, len(tokens)):
            if tokens[i].lower() in ("-c", "-command"):
                return " ".join(tokens[i + 1 :]) if i + 1 < len(tokens) else None
    return None


def _extract_python_c_payload(tokens: list[str]) -> str | None:
    if not tokens:
        return None
    head = posixpath.basename(_normalize_path(tokens[0])).lower()
    if not _PYTHON_BIN_RE.match(head):
        return None
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "-c":
            return tokens[i + 1] if i + 1 < len(tokens) else None
        if tok.startswith("-c") and len(tok) > 2:
            return tok[2:]
        if tok in ("-m", "--") or not tok.startswith("-"):
            return None
        if tok in ("-W", "-X"):
            i += 2
        else:
            i += 1
    return None


def _collect_inspectables(cmd: str, *, depth: int = 0) -> list[tuple[str, list[str], bool]]:
    """Expand a shell command into `(raw_text, tokens, is_python_code)` entries."""
    if depth > 5 or not cmd.strip():
        return []

    cleaned, heredoc_subs = _strip_heredocs(cmd)
    results: list[tuple[str, list[str], bool]] = []

    for sub in heredoc_subs + _extract_command_substitutions(cleaned):
        results.extend(_collect_inspectables(sub, depth=depth + 1))

    for seg in _split_shell_segments(cleaned):
        try:
            tokens = shlex.split(seg)
        except ValueError:
            results.append((seg, [], False))
            continue

        if not tokens:
            continue
        results.append((seg, tokens, False))

        peeled = _peel_wrapper_tokens(tokens)
        if peeled and peeled != tokens:
            peeled_text = shlex.join(peeled)
            results.append((peeled_text, peeled, False))
        effective = peeled or tokens

        shell_inner = _extract_shell_c_payload(effective)
        if shell_inner:
            results.extend(_collect_inspectables(shell_inner, depth=depth + 1))

        py_code = _extract_python_c_payload(effective)
        if py_code:
            results.append((py_code, [], True))

    return results


def _strip_prose_flag_values(peeled: list[str]) -> list[str]:
    """Drop message/body/title flag values for `git commit` and `gh pr/issue` commands."""
    if len(peeled) < 2:
        return peeled
    head = posixpath.basename(_normalize_path(peeled[0])).lower()
    sub = peeled[1].lower()
    skip_flags: set[str] = set()
    if head == "git" and sub == "commit":
        skip_flags = {"-m", "--message"}
    elif head == "gh" and sub in ("pr", "issue"):
        skip_flags = {"-m", "--message", "-b", "--body", "-t", "--title"}
    if not skip_flags:
        return peeled

    out: list[str] = [peeled[0], peeled[1]]
    i = 2
    while i < len(peeled):
        tok = peeled[i]
        if tok in skip_flags:
            i += 2
            continue
        if any(tok.startswith(f"{flag}=") for flag in skip_flags):
            i += 1
            continue
        out.append(tok)
        i += 1
    return out


def _git_subcommand_and_args(peeled: list[str]) -> tuple[str | None, list[str]]:
    """Return `(subcommand, rest)` for a `git ...` command, skipping global flags."""
    if not peeled or posixpath.basename(_normalize_path(peeled[0])).lower() not in ("git", "git.exe"):
        return None, []
    i = 1
    while i < len(peeled):
        tok = peeled[i]
        if tok in ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"):
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return tok.lower(), peeled[i + 1 :]
    return None, []


def _has_secret_access_in_tokens(tokens: list[str]) -> bool:
    if not tokens:
        return False

    peeled = _peel_wrapper_tokens(tokens)
    if not peeled:
        return False
    head = posixpath.basename(_normalize_path(peeled[0])).lower()
    sub = peeled[1].lower() if len(peeled) > 1 else ""

    # Read-only git searches over tracked files are safe unless `--no-index` is passed.
    if head == "git" and sub == "grep" and "--no-index" not in peeled:
        return False

    # For `rg` (ripgrep), skip the search pattern operand and only inspect path operands.
    if head in ("rg", "rg.exe"):
        has_explicit_pattern = False
        path_operands: list[str] = []
        i = 1
        seen_double_dash = False
        while i < len(peeled):
            tok = peeled[i]
            if not seen_double_dash and tok == "--":
                seen_double_dash = True
                i += 1
                continue
            if not seen_double_dash and tok.startswith("-"):
                if tok in ("-e", "--regexp"):
                    has_explicit_pattern = True
                    i += 2
                    continue
                if tok.startswith("--regexp="):
                    has_explicit_pattern = True
                    i += 1
                    continue
                if tok in ("-f", "--file"):
                    if i + 1 < len(peeled):
                        path_operands.append(peeled[i + 1])
                    has_explicit_pattern = True
                    i += 2
                    continue
                if tok in ("-g", "--glob", "-t", "--type", "-T", "--type-not", "-A", "-B", "-C", "-m", "--max-count"):
                    i += 2
                    continue
                i += 1
                continue
            path_operands.append(tok)
            i += 1
        targets = path_operands if has_explicit_pattern else path_operands[1:]
        return any(_is_secret_path_token(tok) for tok in targets)

    non_prose = _strip_prose_flag_values(peeled)
    return any(_is_secret_path_token(tok) for tok in non_prose[1:])


def _has_secret_access_in_python_code(code: str) -> bool:
    for match in _PYTHON_QUOTED_STR_RE.finditer(code):
        literal = match.group(2)
        if _is_secret_path_token(literal):
            return True
        for word in literal.split():
            if _is_secret_path_token(word):
                return True
    return False


def _evaluate_tokenized_command(tokens: list[str]) -> dict[str, str]:
    peeled = _peel_wrapper_tokens(tokens)
    if not peeled:
        return {"decision": "allow"}

    non_prose = _strip_prose_flag_values(peeled)
    non_prose_text = " ".join(non_prose)

    if _GOLDEN_UPDATE_RE.search(non_prose_text) and os.environ.get("LUXPOWER_ALLOW_FIXTURE_EDIT") != "1":
        return {
            "decision": "deny",
            "reason": (
                "Blocked `test_planner_golden.py --update`. "
                "Golden fixtures require explicit owner approval (see .agents/rules/golden-fixture.md)."
            ),
        }

    git_sub, git_args = _git_subcommand_and_args(peeled)
    is_git_upstream_target = any(
        arg.lower() == "upstream" or _UPSTREAM_REPO_RE.search(arg) for arg in git_args
    )
    if (
        (git_sub == "push" or (git_sub == "remote" and any(a.lower() == "set-url" for a in git_args)))
        and is_git_upstream_target
    ):
        return {
            "decision": "deny",
            "reason": (
                "Blocked push or remote mutation targeting upstream production repo "
                "`GeraldPinkney/luxpower-optimizer` (sandbox isolation rule in AGENTS.md)."
            ),
        }

    head = posixpath.basename(_normalize_path(peeled[0])).lower()
    if head in ("gh", "gh.exe") and len(non_prose) >= 3:
        gh_group = non_prose[1].lower()
        gh_action = non_prose[2].lower()
        is_gh_mutation = (
            (gh_group == "pr" and gh_action in ("create", "merge", "close", "edit", "comment"))
            or (gh_group == "issue" and gh_action in ("create", "close", "edit", "comment"))
            or gh_group == "project"
        )
        if is_gh_mutation and any(_UPSTREAM_REPO_RE.search(arg) for arg in non_prose[2:]):
            return {
                "decision": "deny",
                "reason": (
                    "Blocked GitHub write targeting upstream production repo "
                    "`GeraldPinkney/luxpower-optimizer`. Target `GeraldPinkney/luxpower-optimizer-sandbox` instead."
                ),
            }

    if _has_secret_access_in_tokens(tokens):
        return {
            "decision": "deny",
            "reason": (
                "Blocked shell command accessing secret `.env` or `/secrets` file. "
                "Credentials must never be read, copied, or modified (AGENTS.md)."
            ),
        }

    is_sandbox_ask = git_sub == "push" or (
        head in ("gh", "gh.exe")
        and len(non_prose) >= 3
        and (
            (non_prose[1].lower() == "pr" and non_prose[2].lower() in ("create", "merge"))
            or (non_prose[1].lower() == "issue" and non_prose[2].lower() == "close")
        )
    )
    if is_sandbox_ask:
        return {
            "decision": "ask",
            "reason": (
                "Remote git/GitHub mutation (`git push`, `gh pr create/merge`, `gh issue close`) "
                "requests user confirmation (AGENTS.md approval gate)."
            ),
        }

    return {"decision": "allow"}


def _evaluate_single_inspectable(raw_text: str, tokens: list[str], is_python_code: bool) -> dict[str, str]:
    if not is_python_code and tokens:
        return _evaluate_tokenized_command(tokens)

    scan_text = raw_text
    if is_python_code:
        # Collapse Python list/quote syntax so `['git', 'push', 'upstream', 'main']` is caught too.
        collapsed = re.sub(r"[\[\]()'\",]+", " ", raw_text)
        scan_text = f"{raw_text}\n{collapsed}"

    if _GOLDEN_UPDATE_RE.search(scan_text) and os.environ.get("LUXPOWER_ALLOW_FIXTURE_EDIT") != "1":
        return {
            "decision": "deny",
            "reason": (
                "Blocked `test_planner_golden.py --update`. "
                "Golden fixtures require explicit owner approval (see .agents/rules/golden-fixture.md)."
            ),
        }

    if _GIT_PUSH_UPSTREAM_RE.search(scan_text) or _GIT_REMOTE_UPSTREAM_RE.search(scan_text):
        return {
            "decision": "deny",
            "reason": (
                "Blocked push or remote mutation targeting upstream production repo "
                "`GeraldPinkney/luxpower-optimizer` (sandbox isolation rule in AGENTS.md)."
            ),
        }

    if _GH_MUTATION_RE.search(scan_text) and _UPSTREAM_REPO_RE.search(scan_text):
        return {
            "decision": "deny",
            "reason": (
                "Blocked GitHub write targeting upstream production repo "
                "`GeraldPinkney/luxpower-optimizer`. Target `GeraldPinkney/luxpower-optimizer-sandbox` instead."
            ),
        }

    if is_python_code:
        if _has_secret_access_in_python_code(raw_text):
            return {
                "decision": "deny",
                "reason": (
                    "Blocked Python command accessing secret `.env` or `/secrets` file. "
                    "Credentials must never be read, copied, or printed (AGENTS.md)."
                ),
            }
    elif any(_is_secret_path_token(tok) for tok in raw_text.split()):
        return {
            "decision": "deny",
            "reason": (
                "Blocked shell command accessing secret `.env` or `/secrets` file. "
                "Credentials must never be read, copied, or modified (AGENTS.md)."
            ),
        }

    if _GIT_PUSH_RE.search(scan_text) or _GH_APPROVAL_GATE_RE.search(scan_text):
        return {
            "decision": "ask",
            "reason": (
                "Remote git/GitHub mutation (`git push`, `gh pr create/merge`, `gh issue close`) "
                "requests user confirmation (AGENTS.md approval gate)."
            ),
        }

    return {"decision": "allow"}


def _evaluate_command(args: dict[str, Any]) -> dict[str, str]:
    cmd = args.get("CommandLine")
    if not isinstance(cmd, str) or not cmd.strip():
        return {"decision": "allow"}

    worst = {"decision": "allow"}
    for raw_text, tokens, is_python_code in _collect_inspectables(cmd):
        verdict = _evaluate_single_inspectable(raw_text, tokens, is_python_code)
        if _DECISION_SEVERITY[verdict["decision"]] > _DECISION_SEVERITY[worst["decision"]]:
            worst = verdict
            if worst["decision"] == "deny":
                return worst
    return worst


def evaluate(payload: dict[str, Any]) -> dict[str, str]:
    """Evaluate a PreToolUse hook payload and return an Antigravity decision object."""
    if not isinstance(payload, dict):
        return {
            "decision": "force_ask",
            "reason": "Malformed PreToolUse hook payload; refusing to fail open.",
        }

    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return {
            "decision": "force_ask",
            "reason": "Missing or malformed `toolCall` in PreToolUse payload; refusing to fail open.",
        }

    tool_name = tool_call.get("name")
    args = tool_call.get("args")
    if not isinstance(tool_name, str) or not tool_name or not isinstance(args, dict):
        return {
            "decision": "force_ask",
            "reason": "Missing tool name or args in PreToolUse payload; refusing to fail open.",
        }

    if tool_name in _FILE_EDIT_TOOLS:
        return _evaluate_file_edit(args)
    if tool_name == "run_command":
        return _evaluate_command(args)
    return {
        "decision": "force_ask",
        "reason": f"Unrecognized tool {tool_name!r} hit PreToolUse guard; refusing to fail open.",
    }


def main() -> int:
    raw = sys.stdin.read()
    if not raw.strip():
        decision = {
            "decision": "force_ask",
            "reason": "Empty stdin to PreToolUse guard; refusing to fail open.",
        }
    else:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            decision = {
                "decision": "force_ask",
                "reason": "Malformed JSON stdin to PreToolUse guard; refusing to fail open.",
            }
        else:
            decision = evaluate(payload)
    print(json.dumps(decision))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
