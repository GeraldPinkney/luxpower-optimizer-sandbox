---
name: fix-one-card
description: "Use when asked to implement or fix one kanban card in this repository (a behaviour change, a bug fix, a test failure). Gives the exact loop: locate the code, reproduce, patch the smallest thing, run the gates, report with evidence."
---

# Fix one card

You are working in a **Hermes-managed git worktree** of the luxpower-optimizer
repo. Hermes created it, owns git, and will review your diff. Do not commit,
push, branch, or create worktrees — those are denied and are not your job.
*(For interactive Antigravity work in `luxpower-optimizer-sandbox`, use
`issue-tdd-workflow` + `github-tracking` instead.)*

## 1. Read the card, not the repo

The card text names the files it expects you to touch. Read those files before
reading anything else. `AGENTS.md` at the repo root is already loaded as a rule;
obey it, especially the gates and the fixture rule.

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
- Every history/CSV row stamps `forecast_parser_version` and code rev. If you
  change forecast semantics, bump `FORECAST_PARSER_VERSION` and say so.
- New tracked `.py`/`.sh` file means a matching entry in
  `tests/repo_boundary_allowlist.json` **in the same change**, or the boundary
  gate fails. Do not add a file and leave the gate red.
- Never weaken, skip, `xfail` or delete an assertion to get green. If a test is
  genuinely wrong, say so in the report and leave it red — that is a finding.
- `ResourceWarning` is a failure in this repo: close every file, socket and
  connection you open.

## 4. Run the gates and paste the numbers

```bash
/opt/data/venvs/luxpower-tests/bin/python -m pytest -q
/opt/data/venvs/luxpower-tests/bin/python tests/test_repo_boundary.py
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
