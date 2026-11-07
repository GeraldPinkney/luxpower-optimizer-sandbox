# Board authority and review workflow (P-52)

`board/tasks.csv` is the **only authority** for card identity, title, status,
owner, evidence and notes. The fenced table in `PLANS.md` is a generated view;
prose outside it is retained as historical evidence, not a second status ledger.
The older Python renderers are compatibility entry points to the same CSV.
Do not edit their card lists or regenerate CSV from an old document.

## Edit and validate

Back up the CSV before edits. Add/move cards with `tools/kanban.py` or edit CSV
with a CSV-aware tool, never string-split on commas. Preserve every existing row
and field except the intentional changes; `done` requires evidence. New proposals
need their detail/evidence recorded in the CSV and, when useful, PLANS prose.
`board/card_ids.txt` is an independent guardrail, not a status source: append a
new ID there when adding a card and commit it with the CSV. Never silently remove
an ID: card retirement requires an explicit owner-approved change. The renderer
refuses both CSV omissions and unregistered additions so a simultaneous stale
CSV and view cannot make lost cards look valid.

```sh
/opt/hermes/.venv/bin/python3 tools/kanban.py check
/opt/hermes/.venv/bin/python3 tools/render_board_csv.py --write
/opt/hermes/.venv/bin/python3 tools/render_board_csv.py --check
/opt/hermes/.venv/bin/python3 tests/test_board_render.py
/opt/hermes/.venv/bin/python3 tests/test_kanban.py
/opt/hermes/.venv/bin/python3 tests/test_repo_boundary.py
```

`--write` takes a timestamped backup and atomically refreshes only the fenced
view. It refuses to erase a card referenced anywhere in PLANS.md. `--check` is
read-only and checks document-wide ID coverage, exact rendered title/status
layout and no stray rows. Long titles/tokens wrap losslessly, always at 181
characters per row. Notes/evidence remain in CSV; use `kanban.py render --markdown`
for a detailed view. Missing CSV, duplicate IDs and invalid states are errors.

## Daily review branch (never reset it)

Work ONLY in `/opt/data/scripts-board` on `board/daily-review`. The live checkout
`/opt/data/scripts` stays on `main`; cron executes it. Run each command only if the
previous one succeeded. Stop on a dirty tree, divergence or merge conflict; report
it rather than overwriting, force-pushing, reseeding or resolving wholesale.

```sh
git status --porcelain                 # must be empty
git branch --show-current              # must be board/daily-review
git fetch origin
git merge --ff-only origin/board/daily-review
git merge --no-edit origin/main
```

Never use branch-reset checkout, hard reset, or "take our/their PLANS.md" to
reconcile. Before edits, save the reconciled CSV ID set/fields and compare after:
no card may disappear, and unrelated status/evidence must not change. A main merge
conflict needs card-by-card reconciliation, with the latest verified evidence,
not a blanket preference for either branch. Re-run all gates and review the diff.
Push normally; verify `git rev-parse HEAD` equals
`git ls-remote origin refs/heads/board/daily-review`.

## Merging review work into main

Use a feature worktree based on the reconciled review tip (which must contain
current `origin/main`), not a stale main-only copy. Preserve the complete card
set and evidence. Run every `tests/test_*.py` suite with the venv interpreter and
keep the planner golden fixture byte-identical. Classify every tracked script
in `tests/repo_boundary_allowlist.json`. Review the diff, open a PR, squash-merge,
and fast-forward the clean live `main` checkout only after approval and passing
gates. Before the squash, fast-forward `board/daily-review` to the verified
feature tip and push it normally; this preserves all review history and ensures
its tree matches the squash (otherwise squash ancestry causes conflicts). After
merging, fast-forward the clean live `main` checkout and merge `origin/main` into
the review branch without resetting it. Never delete the review worktree: cron
uses it. Do not resume optimizer jobs or write inverter settings as board work.

Daily job `a3abce4f95dd` uses the versioned brief in
`docs/daily-kanban-review-prompt.txt`. Update its board workflow alongside this
policy; retain its fault-aware reporting and human approval requirements.
