---
name: github-tracking
description: >-
  Manages GitHub Issues, branches, pull requests, CI checks, and rebase-merges
  for GeraldPinkney/luxpower-optimizer-sandbox via the gh CLI. Use when
  inspecting backlog priorities, creating issues, opening/merging PRs, or
  closing completed work in the sandbox repository.
---

# GitHub Issues & PR Workflow (Sandbox)

Use the `gh` CLI to keep GitHub Issues, branches, and PRs synchronized with work in `luxpower-optimizer-sandbox`.

## Repository Configuration
- **Owner:** `GeraldPinkney`
- **Sandbox Repository (`origin`):** `GeraldPinkney/luxpower-optimizer-sandbox`
- **Upstream Production Repository (`upstream`, read-only):** `GeraldPinkney/luxpower-optimizer` (`push` disabled via `no_push`)
- **Upstream Production Board (do NOT modify from sandbox without explicit owner approval):** GitHub Project #4 `OptimusPrime`

> **Sandbox isolation rule:** Always target `GeraldPinkney/luxpower-optimizer-sandbox` (`origin`). Never push to `upstream`, open issues/PRs against `GeraldPinkney/luxpower-optimizer`, or edit Project #4 `OptimusPrime` unless the owner explicitly instructs you to promote a change upstream. (Enforced deterministically by `.agents/hooks/guard_pretool.py`.)

## Prerequisites Check
Verify authentication and required scopes (`repo`, `workflow`, `project`) before running GitHub commands:
```bash
gh auth status
```

## Common Operations

### 1. Inspect Open Issues & PRs
```bash
gh issue list -R GeraldPinkney/luxpower-optimizer-sandbox --state open
gh pr list -R GeraldPinkney/luxpower-optimizer-sandbox --state open
```

### 2. Create an Issue
Structure the issue body using `.github/ISSUE_TEMPLATE/task.md` (or `bug.md` for defects).

**Issue verification pre-flight (before creating):**
- Verify every cited file path, line range, symbol name, env var, and CLI flag against `HEAD` (never leave external/dangling IDs like `TASK-NN`).
- Check existing tests (including subprocess-driven tests like `tests/test_store_cli.py` that in-process `pytest-cov` misses) and SQLite `CHECK` constraints / frozen views (`v_trial_csv`) before claiming missing coverage or new status values.
- Check actual `tests/fixtures/planner_golden.json` impact accurately (mark the golden checkbox whenever `plan`/`record` keys or PASS_1/PASS_2 inputs change).
- State one concrete proposed design (or flag an explicit `Option A vs Option B` owner decision) instead of ambiguous "either X or Y" acceptance criteria.

> **Cross-platform quoting rule:** Always pipe multiline issue/PR/comment bodies via stdin using `--body-file -` instead of `--body "..."`, avoiding shell quoting issues on both Bash and PowerShell.

**Bash / zsh:**
```bash
gh issue create -R GeraldPinkney/luxpower-optimizer-sandbox --title "<concise title>" --body-file - <<'EOF'
<body following .github/ISSUE_TEMPLATE/task.md>
EOF
```

**PowerShell:**
```powershell
@'
<body following .github/ISSUE_TEMPLATE/task.md>
'@ | gh issue create -R GeraldPinkney/luxpower-optimizer-sandbox --title "<concise title>" --body-file -
```

### 3. Start Work on an Issue
1. Read the full issue details and comments:
   ```bash
   gh issue view <ISSUE_NUMBER> -R GeraldPinkney/luxpower-optimizer-sandbox
   ```
2. Ensure local `main` is clean and up to date, then cut a dedicated branch:
   ```bash
   git checkout -b issue-<ISSUE_NUMBER>-<short-slug>
   ```

### 4. Finish & Ship Work on an Issue (After User Approval)
1. Verify all local gates pass (`AGENTS.md` / `issue-tdd-workflow`):
   ```bash
   uv run python tests/test_fixture_integrity.py
   uv run python tests/test_repo_boundary.py
   uv run ruff check src tests bin .agents/hooks
   uv run mypy src/luxpower
   uv run mypy --platform win32 src/luxpower
   uv run pytest -m "not live and not liveseed"
   ```
2. Push the branch to `origin` (sandbox) and open a PR following `.github/PULL_REQUEST_TEMPLATE.md` (`Closes #<ISSUE_NUMBER>`):
   ```bash
   git push -u origin <BRANCH_NAME>
   gh pr create -R GeraldPinkney/luxpower-optimizer-sandbox --base main --head <BRANCH_NAME> --title "<conventional commit title>" --body-file - <<'EOF'
   ## Linked Issue
   Closes #<ISSUE_NUMBER>
   ...
   EOF
   ```
   *(On PowerShell, pipe a single-quoted here-string `@' ... '@ | gh pr create ... --body-file -`.)*
3. Wait for GitHub Actions runs (`CI` and `Docker Release`) to pass using the REST runs API (avoid `gh pr checks`, which can fail with GraphQL `403 checks:read` on scoped sandbox tokens):
   ```bash
   gh run list -R GeraldPinkney/luxpower-optimizer-sandbox --branch <BRANCH_NAME> --limit 5
   gh run watch <RUN_ID> -R GeraldPinkney/luxpower-optimizer-sandbox --exit-status
   ```
4. Rebase-merge the PR, delete the branch, and post a concise summary comment:
   ```bash
   gh pr merge <PR_NUMBER> -R GeraldPinkney/luxpower-optimizer-sandbox --rebase --delete-branch
   printf '%s\n' "Merged via #<PR_NUMBER> (CI passed). <concise summary>" | gh issue comment <ISSUE_NUMBER> -R GeraldPinkney/luxpower-optimizer-sandbox --body-file -
   ```
5. Verify the issue is `CLOSED` and local `main` is clean:
   ```bash
   gh issue view <ISSUE_NUMBER> -R GeraldPinkney/luxpower-optimizer-sandbox --json number,state,title
   git status --short
   git branch
   ```

## Syncing from Upstream (Read-Only)
To inspect or pull changes from production `GeraldPinkney/luxpower-optimizer`:
```bash
git fetch upstream
git log --oneline main..upstream/main
```

## Guardrails
- Never push commits, open PRs, merge PRs, or close issues without explicit user confirmation.
- Never re-enable `upstream` push or push to `GeraldPinkney/luxpower-optimizer` without explicit owner approval.
