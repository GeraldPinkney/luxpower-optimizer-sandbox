---
name: github-tracking
description: >-
  Use this skill when checking backlog priorities, creating issues, starting work
  on an issue, opening/merging PRs, or closing completed work for the
  luxpower-optimizer-sandbox repository via the gh CLI.
---

# GitHub Issues & PR Workflow (Sandbox)

Use the `gh` CLI to keep GitHub Issues, branches, and PRs synchronized with work in this sandbox repository.

## Repository Configuration
- **Owner:** `GeraldPinkney`
- **Sandbox Repository (`origin`):** `GeraldPinkney/luxpower-optimizer-sandbox`
- **Upstream Production Repository (`upstream`, read-only):** `GeraldPinkney/luxpower-optimizer` (`push` disabled via `no_push`)
- **Upstream Production Board (do NOT modify from sandbox without explicit owner approval):** GitHub Project #4 `OptimusPrime`

> **Sandbox isolation rule:** Always target `GeraldPinkney/luxpower-optimizer-sandbox` (`origin`). Never push to `upstream`, open issues/PRs against `GeraldPinkney/luxpower-optimizer`, or edit Project #4 `OptimusPrime` unless the owner explicitly instructs you to promote a change upstream.

## Prerequisites Check
Verify authentication and required scopes (`repo`, `workflow`, `project`) before running GitHub commands:
```powershell
gh auth status
```

## Common Operations

### 1. Inspect Open Issues & PRs
```powershell
gh issue list -R GeraldPinkney/luxpower-optimizer-sandbox --state open
gh pr list -R GeraldPinkney/luxpower-optimizer-sandbox --state open
```

### 2. Create an Issue
Structure the issue body using `.github/ISSUE_TEMPLATE/task.md` (`Context`, `In Scope`, `Out of Scope`, `Safety & Invariants Check`, `Acceptance Criteria`, `Test / Verification Notes`).

> **PowerShell quoting rule:** Always pipe multiline issue/PR/comment bodies via stdin using `--body-file -` instead of `--body $var`, because literal double quotes break PowerShell native argument parsing.

```powershell
$body = @'
<body following .github/ISSUE_TEMPLATE/task.md>
'@
$body | gh issue create -R GeraldPinkney/luxpower-optimizer-sandbox --title "<concise title>" --body-file -
```

### 3. Start Work on an Issue
1. Read the full issue details and comments:
   ```powershell
   gh issue view <ISSUE_NUMBER> -R GeraldPinkney/luxpower-optimizer-sandbox
   ```
2. Ensure local `main` is clean and up to date, then cut a dedicated branch:
   ```powershell
   git checkout -b issue-<ISSUE_NUMBER>-<short-slug>
   ```

### 4. Finish & Ship Work on an Issue (After User Approval)
1. Verify all local gates pass (see `AGENTS.md` and `issue-tdd-workflow`):
   ```powershell
   uv run python tests/test_repo_boundary.py
   uv run ruff check <touched files>
   uv run pytest -m "not live and not liveseed"
   ```
2. Push the branch to `origin` (sandbox) and open a PR following `.github/PULL_REQUEST_TEMPLATE.md` (`Closes #<ISSUE_NUMBER>`):
   ```powershell
   git push -u origin <BRANCH_NAME>
   $prBody = @'
   ## Linked Issue
   Closes #<ISSUE_NUMBER>
   ...
   '@
   $prBody | gh pr create -R GeraldPinkney/luxpower-optimizer-sandbox --base main --head <BRANCH_NAME> --title "<conventional commit title>" --body-file -
   ```
3. Wait for GitHub Actions CI (`check`) to pass:
   ```powershell
   gh pr checks <PR_NUMBER> -R GeraldPinkney/luxpower-optimizer-sandbox --watch --fail-fast
   ```
4. Rebase-merge the PR, delete the branch, and post a concise summary comment:
   ```powershell
   gh pr merge <PR_NUMBER> -R GeraldPinkney/luxpower-optimizer-sandbox --rebase --delete-branch
   "Merged via #<PR_NUMBER> (CI passed). <concise summary>" | gh issue comment <ISSUE_NUMBER> -R GeraldPinkney/luxpower-optimizer-sandbox --body-file -
   ```
5. Verify the issue is `CLOSED` and local `main` is clean:
   ```powershell
   gh issue view <ISSUE_NUMBER> -R GeraldPinkney/luxpower-optimizer-sandbox --json number,state,title
   git status --short
   git branch
   ```

## Syncing from Upstream (Read-Only)
To inspect or pull changes from production `GeraldPinkney/luxpower-optimizer`:
```powershell
git fetch upstream
git log --oneline main..upstream/main
```

## Guardrails
- Never push commits, open PRs, merge PRs, or close issues without explicit user confirmation.
- Never re-enable `upstream` push or push to `GeraldPinkney/luxpower-optimizer` without explicit owner approval.
