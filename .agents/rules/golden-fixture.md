---
trigger: glob
globs: "tests/fixtures/*, tests/fixtures/*.json, tests/fixtures/*.txt"
description: "Invariants for planner golden fixtures and any other captured-output fixture."
---

# Golden fixtures are byte-identical, always

`tests/fixtures/planner_golden.json` (md5 `03e7a729a124299b325aada73162e5b1`) is
a **contract, not an output artefact**.

1. Never run `tests/test_planner_golden.py --update` and never rewrite the
   fixture file, not even to make a red test green. The fixture is the spec; if
   the planner disagrees with it, the planner is wrong.
2. A red golden test is a **finding to report**, not a problem to fix by
   regeneration. Stop, report the diff (which keys moved, by how much), and let
   the owner decide.
3. `--update` is only legitimate when the card explicitly says the behaviour
   changed on purpose and the owner has approved it. The regenerated diff must
   be pasted into the report so it can be reviewed before commit.
4. The same applies to every other file under `tests/fixtures/`: a fixture you
   edited to pass a test is a fabricated result.
5. If you cannot satisfy a test without touching a fixture, say so and stop.
   "I could not fix this without changing the fixture" is a valid, useful answer.
