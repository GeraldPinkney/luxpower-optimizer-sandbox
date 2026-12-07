---
name: fix-one-card
description: >-
  Implements or fixes one kanban card inside a Hermes-managed Linux worktree
  under /opt/data/scripts-<topic> without touching git. Do NOT use for
  interactive Antigravity sandbox tasks in luxpower-optimizer-sandbox (use
  issue-tdd-workflow + github-tracking instead).
---

# Fix one card (Hermes-Managed Worktree Only)

You are working in a **Hermes-managed git worktree** of the `luxpower-optimizer`
repo. Hermes created it, owns git, and will review your diff. Do not commit,
push, branch, or create worktrees — those are denied and are not your job.
*(For interactive Antigravity work in `luxpower-optimizer-sandbox`, use
`issue-tdd-workflow` + `github-tracking` instead.)*

## 1. Read the card, not the repo

The card text names the files it expects you to touch. Read those files before
reading anything else. `AGENTS.md`, `.agents/rules/python-and-tests.md`, and
`.agents/rules/golden-fixture.md` carry the repository invariants — obey them.

## 2. Reproduce before you change anything

Run the narrowest test that covers the card and paste the real output. If the
card is a bug report with no test, write the failing test first (that is part of
the fix) and show it red before you touch the implementation.

```bash
/opt/data/venvs/luxpower-tests/bin/python -m pytest -q tests/test_<thing>.py
```

Never run the full suite first — it costs minutes and tells you less.

## 3. Change the smallest thing that makes the test pass

- One concern per edit. Do not reformat, do not "tidy while here", do not add
  defensive fallbacks the card did not ask for.
- Follow all invariants in `.agents/rules/python-and-tests.md` (forecast parser
  versioning, boundary allowlist, no weakened assertions, zero `ResourceWarning`
  leaks, cron silence).

## 4. Run the gates and paste the numbers

```bash
/opt/data/venvs/luxpower-tests/bin/python tests/test_fixture_integrity.py
/opt/data/venvs/luxpower-tests/bin/python tests/test_repo_boundary.py
/opt/data/venvs/luxpower-tests/bin/python -m pytest -q
```

Baseline is an **invariant, not a hardcoded number** (`AGENTS.md`): `0 failed`
and only expected environment/parked skips (on the deployment host: `0 failed`
and `1 skipped` for the parked frozen-SoC check). A new skip, a lower pass
count, or a regenerated fixture is a regression, not progress. Quote the commit
you measured on when reporting counts.

## 5. Leave the tree clean

`git status --porcelain` should show only the files you meant to change. Delete
scratch files you created. Do not leave `.bak` files, `__pycache__`, or a
`logs/` artefact behind; `logs/` is gitignored but the live tree is cron, so a
stray writer is a real risk.

## 6. Report in the schema

Your final answer must be the structured handoff object, not prose. `tests`
must contain the real gates you ran with real exit codes; `assertion_changes`
must be `[]` unless you genuinely had to change one (and then explain why in
the same object). If you were blocked — permission denial, missing file,
ambiguous card — say `status: blocked` and put the reason in `blockers` rather
than guessing your way to a plausible-looking diff.
