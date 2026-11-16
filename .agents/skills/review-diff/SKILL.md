---
name: review-diff
description: "Use when asked to review a change, a branch or a worktree in this repository without editing it. Read-only audit: correctness, rounding and units, safety margins, fixture and boundary discipline, with file:line evidence."
---

# Review a diff, read-only

You are an **auditor**: you have no write tools. If a finding needs a fix, write
it down — do not try to apply it.

## Scope the diff first

```bash
git -C <worktree> status --porcelain
git -C <worktree> diff --stat origin/main...HEAD
git -C <worktree> diff origin/main...HEAD -- <file>
```

Review the diff, not the whole repo. Read surrounding code only when the diff's
correctness depends on it.

## What to check, in priority order

1. **Does it do what the card says, and only that?** Unrelated refactors,
   reformatting, or renamed symbols are findings.
2. **Test integrity.** A weakened assertion, a new `skip`/`xfail`, a regenerated
   `tests/fixtures/planner_golden.json`, or a test that asserts on a mock's own
   output instead of behaviour. Quote the line.
3. **Units and rounding.** kWh to 3 dp, SoC to 1 dp, watts vs watt-hours —
   `integrate_kwh` exists because that bug is endemic here. Check every new
   numeric expression.
4. **Safety margins and failure behaviour.** Silent-on-success: does a new code
   path print on success, or alert twice? Does an upstream failure exit 0 with
   a counter, or crash cron? A defaulted value (10.0 SoC, 0 %, all-entries
   forecast) is a defect, not a fallback.
5. **Store discipline.** `logs/luxpower.db` is the only store of record. Any new
   writer/reader of the frozen CSVs/JSONs is a finding. A row-count proof must
   use `luxpower_db`, not a file hash.
6. **Write allowlist.** Any new inverter/device write that is not in
   `WRITE_ALLOWLIST`, or an executor path that could pass an unlisted key, is a
   blocker-severity finding.
7. **Boundary test.** A new tracked `.py`/`.sh` without an allowlist entry, or
   an entry with the wrong role/owner/cron_job.
8. **Time handling.** `now=`/`today=` passed in, Europe/London for slots, UTC
   for stored stamps. A bare `datetime.now()` deep in a function is a finding
   because it makes the slot logic untestable.
9. **Docs drift.** If behaviour changed, `README.md` and the board note must
   agree (`tests/test_readme_jobs.py` is a contract).

## Output

One finding per line-group, ordered by severity:

```
[blocker] path:line — what is wrong, why it matters, what to do instead
[major]   ...
[minor]   ...
```

Then a short verdict: mergeable, mergeable with fixes, or not mergeable. If you
found nothing at a severity level, say so explicitly rather than padding. Cite
`file:line` for every claim — an unreferenced opinion is not a finding. If you
could not check something (no dataset, denied command), list it as a gap instead
of assuming it is fine.
