#!/usr/bin/env python3
"""Tests for the CSV-backed kanban board tool (tools/kanban.py).

The point of these tests is that the board's invariants are enforced by code
rather than by care: status is a closed vocabulary, ids are unique, a done card
carries proof, and the renderer never mutates the CSV.
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))

import kanban  # noqa: E402


def _rows(*specs):
    return [dict(zip(kanban.FIELDS, s)) for s in specs]


class TestCheck(unittest.TestCase):
    def test_clean_board_has_no_problems(self):
        rows = _rows(
            ("TASK-1", "Thing", "todo", "high", "gerald", "", "", "2026-10-30"),
            ("TASK-2", "Done thing", "done", "", "gerald", "abc1234", "", "2026-10-30"),
        )
        self.assertEqual(kanban.check_tasks(rows), [])

    def test_unknown_status_is_an_error(self):
        rows = _rows(("TASK-1", "Thing", "in progress", "", "", "", "", ""))
        problems = kanban.check_tasks(rows)
        self.assertTrue(any("not one of" in p for p in problems), problems)

    def test_duplicate_id_is_an_error(self):
        rows = _rows(
            ("TASK-1", "One", "todo", "", "", "", "", ""),
            ("TASK-1", "Two", "todo", "", "", "", "", ""),
        )
        problems = kanban.check_tasks(rows)
        self.assertTrue(any("duplicate id" in p for p in problems), problems)

    def test_done_without_evidence_is_an_error(self):
        rows = _rows(("TASK-1", "Thing", "done", "", "gerald", "", "", ""))
        problems = kanban.check_tasks(rows)
        self.assertTrue(any("no evidence" in p for p in problems), problems)

    def test_active_card_needs_an_owner(self):
        rows = _rows(("TASK-1", "Thing", "in_progress", "", "", "", "", ""))
        problems = kanban.check_tasks(rows)
        self.assertTrue(any("no owner" in p for p in problems), problems)

    def test_bad_id_shape_is_an_error(self):
        rows = _rows(("TASK1", "Thing", "todo", "", "", "", "", ""))
        problems = kanban.check_tasks(rows)
        self.assertTrue(any("not TASK-n" in p for p in problems), problems)


class TestNormaliseId(unittest.TestCase):
    def test_accepts_bracketed_and_lowercase(self):
        for raw in ("TASK-5", "[TASK-5]", "task-5", " P-3 "):
            want = raw.strip().strip("[]").upper()
            self.assertEqual(kanban.normalise_id(raw), want)

    def test_rejects_junk(self):
        for raw in ("TASK5", "1234", "P-", "TASK-x"):
            with self.assertRaises(kanban.KanbanError):
                kanban.normalise_id(raw)


class TestRenderDoesNotMutate(unittest.TestCase):
    def test_render_leaves_file_byte_identical(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "tasks.csv")
            rows = _rows(
                ("TASK-1", "A very long title that will certainly need wrapping " * 3,
                 "todo", "high", "gerald", "", "", ""),
                ("TASK-2", "Done", "done", "", "gerald", "abc1234", "", ""),
            )
            kanban.write_tasks(rows, path)
            before = open(path, "rb").read()
            kanban.render_text(kanban.read_tasks(path), 30)
            kanban.render_markdown(kanban.read_tasks(path))
            after = open(path, "rb").read()
            self.assertEqual(before, after)


class TestWrapAndColumns(unittest.TestCase):
    def test_all_cards_appear_in_text_render(self):
        rows = _rows(
            ("TASK-1", "Alpha", "todo", "", "", "", "", ""),
            ("TASK-2", "Beta", "in_progress", "", "gerald", "", "", ""),
            ("TASK-3", "Gamma", "testing", "", "gerald", "", "", ""),
            ("TASK-4", "Delta", "done", "", "gerald", "abc1234", "", ""),
            ("P-9", "Epsilon", "proposed", "", "", "", "", ""),
        )
        text = kanban.render_text(rows, 20)
        for needle in ("Alpha", "Beta", "Gamma", "Delta", "Epsilon"):
            self.assertIn(needle, text)
        # every rendered line must be the same width or the board skews
        lines = [l for l in text.split("\n") if l.startswith("|")]
        self.assertEqual(len({len(l) for l in lines}), 1, "ragged board lines")

    def test_long_title_wraps_within_column(self):
        title = "x" * 100
        text = kanban.render_text(_rows(("TASK-1", title, "todo", "", "", "", "", "")), 20)
        body = [l for l in text.split("\n") if "xxxx" in l]
        self.assertGreater(len(body), 1, "long title did not wrap")
        for line in body:
            cell = line.split("|")[1].strip()
            self.assertLessEqual(len(cell), 20)


class TestLegacyParse(unittest.TestCase):
    def test_in_progress_and_testing_are_distinct_columns(self):
        """The bug this guards: both headers begin with 'IN'."""
        plans = """## Kanban Board

```
+----------+-------------+-------------------+------+----------+
| TO DO    | IN PROGRESS | IN TESTING /      | DONE | PROPOSED |
|          |             | VERIFICATION      |      |          |
+----------+-------------+-------------------+------+----------+
| [TASK-1] | [TASK-2]    | [TASK-3] Gate     |      | [P-5]    |
| Widget   | Gadget      | 0/4 cannot count  |      | Proposal |
+----------+-------------+-------------------+------+----------+
```
"""
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "PLANS.md")
            with open(p, "w") as f:
                f.write(plans)
            rows = kanban.parse_legacy_board(p)
        by_id = {r["id"]: r["status"] for r in rows}
        self.assertEqual(by_id["TASK-1"], "todo")
        self.assertEqual(by_id["TASK-2"], "in_progress")
        self.assertEqual(by_id["TASK-3"], "testing")
        self.assertEqual(by_id["P-5"], "proposed")

    def test_evidence_lifted_out_of_title_parenthetical(self):
        plans = """## Kanban Board

```
+---------+-------------+---------+-------------------+----------+
| TO DO   | IN PROGRESS | IN TEST | DONE              | PROPOSED |
+---------+-------------+---------+-------------------+----------+
|         |             |         | [TASK-9] Review   |          |
|         |             |         | (PR #3, abc1234)  |          |
+---------+-------------+---------+-------------------+----------+
```
"""
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "PLANS.md")
            with open(p, "w") as f:
                f.write(plans)
            rows = kanban.parse_legacy_board(p)
        card = next(r for r in rows if r["id"] == "TASK-9")
        self.assertEqual(card["status"], "done")
        self.assertIn("abc1234", card["evidence"])
        self.assertNotIn("abc1234", card["title"])
        self.assertIn("Review", card["title"])


class TestMoveAndAdd(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.d.name, "tasks.csv")
        kanban.write_tasks(_rows(("TASK-1", "Thing", "todo", "", "", "", "", "")), self.path)

    def tearDown(self):
        self.d.cleanup()

    def test_move_changes_status_only(self):
        class A:
            csv = self.path
            id = "TASK-1"
            status = "done"
            evidence = "abc1234"
            updated = "2026-10-30"
        kanban.cmd_move(A)
        row = kanban.read_tasks(self.path)[0]
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["evidence"], "abc1234")
        self.assertEqual(row["title"], "Thing")

    def test_add_refuses_duplicate(self):
        class A:
            csv = self.path
            id = "TASK-1"
            title = "Duplicate"
            status = "todo"
            priority = owner = evidence = notes = updated = ""
        with self.assertRaises(kanban.KanbanError):
            kanban.cmd_add(A)
        self.assertEqual(len(kanban.read_tasks(self.path)), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
