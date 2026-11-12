#!/usr/bin/env python3
"""Tests for the CSV-backed kanban board tool (tools/kanban.py).

The point of these tests is that the board's invariants are enforced by code
rather than by care: status is a closed vocabulary, ids are unique, a done card
carries proof, and the renderer never mutates the CSV.

Converted to pytest (TASK-44). The assertions are unchanged; the two classes that
built a temp dir in setUp now take `tmp_path`, and the runner is gone.
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import kanban  # noqa: E402


def _rows(*specs):
    return [dict(zip(kanban.FIELDS, s)) for s in specs]


# --- check_tasks ------------------------------------------------------------------

def test_clean_board_has_no_problems():
    rows = _rows(
        ("TASK-1", "Thing", "todo", "high", "gerald", "", "", "2026-10-30"),
        ("TASK-2", "Done thing", "done", "", "gerald", "abc1234", "", "2026-10-30"),
    )
    assert kanban.check_tasks(rows) == []


def test_unknown_status_is_an_error():
    rows = _rows(("TASK-1", "Thing", "in progress", "", "", "", "", ""))
    problems = kanban.check_tasks(rows)
    assert any("not one of" in p for p in problems), problems


def test_duplicate_id_is_an_error():
    rows = _rows(
        ("TASK-1", "One", "todo", "", "", "", "", ""),
        ("TASK-1", "Two", "todo", "", "", "", "", ""),
    )
    problems = kanban.check_tasks(rows)
    assert any("duplicate id" in p for p in problems), problems


def test_done_without_evidence_is_an_error():
    rows = _rows(("TASK-1", "Thing", "done", "", "gerald", "", "", ""))
    problems = kanban.check_tasks(rows)
    assert any("no evidence" in p for p in problems), problems


def test_active_card_needs_an_owner():
    rows = _rows(("TASK-1", "Thing", "in_progress", "", "", "", "", ""))
    problems = kanban.check_tasks(rows)
    assert any("no owner" in p for p in problems), problems


def test_bad_id_shape_is_an_error():
    rows = _rows(("TASK1", "Thing", "todo", "", "", "", "", ""))
    problems = kanban.check_tasks(rows)
    assert any("not TASK-n" in p for p in problems), problems


# --- normalise_id -----------------------------------------------------------------

def test_accepts_bracketed_and_lowercase():
    for raw in ("TASK-5", "[TASK-5]", "task-5", " P-3 "):
        want = raw.strip().strip("[]").upper()
        assert kanban.normalise_id(raw) == want


def test_rejects_junk():
    for raw in ("TASK5", "1234", "P-", "TASK-x"):
        with pytest.raises(kanban.KanbanError):
            kanban.normalise_id(raw)


# --- rendering --------------------------------------------------------------------

def test_render_leaves_file_byte_identical(tmp_path):
    path = str(tmp_path / "tasks.csv")
    rows = _rows(
        ("TASK-1", "A very long title that will certainly need wrapping " * 3,
         "todo", "high", "gerald", "", "", ""),
        ("TASK-2", "Done", "done", "", "gerald", "abc1234", "", ""),
    )
    kanban.write_tasks(rows, path)
    with open(path, "rb") as f:
        before = f.read()
    kanban.render_text(kanban.read_tasks(path), 30)
    kanban.render_markdown(kanban.read_tasks(path))
    with open(path, "rb") as f:
        after = f.read()
    assert before == after


def test_all_cards_appear_in_text_render():
    rows = _rows(
        ("TASK-1", "Alpha", "todo", "", "", "", "", ""),
        ("TASK-2", "Beta", "in_progress", "", "gerald", "", "", ""),
        ("TASK-3", "Gamma", "testing", "", "gerald", "", "", ""),
        ("TASK-4", "Delta", "done", "", "gerald", "abc1234", "", ""),
        ("P-9", "Epsilon", "proposed", "", "", "", "", ""),
    )
    text = kanban.render_text(rows, 20)
    for needle in ("Alpha", "Beta", "Gamma", "Delta", "Epsilon"):
        assert needle in text
    # every rendered line must be the same width or the board skews
    lines = [l for l in text.split("\n") if l.startswith("|")]
    assert len({len(l) for l in lines}) == 1, "ragged board lines"


def test_long_title_wraps_within_column():
    title = "x" * 100
    text = kanban.render_text(_rows(("TASK-1", title, "todo", "", "", "", "", "")), 20)
    body = [l for l in text.split("\n") if "xxxx" in l]
    assert len(body) > 1, "long title did not wrap"
    for line in body:
        cell = line.split("|")[1].strip()
        assert len(cell) <= 20


# --- legacy PLANS.md parsing ------------------------------------------------------

def test_in_progress_and_testing_are_distinct_columns(tmp_path):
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
    p = str(tmp_path / "PLANS.md")
    with open(p, "w") as f:
        f.write(plans)
    rows = kanban.parse_legacy_board(p)
    by_id = {r["id"]: r["status"] for r in rows}
    assert by_id["TASK-1"] == "todo"
    assert by_id["TASK-2"] == "in_progress"
    assert by_id["TASK-3"] == "testing"
    assert by_id["P-5"] == "proposed"


def test_evidence_lifted_out_of_title_parenthetical(tmp_path):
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
    p = str(tmp_path / "PLANS.md")
    with open(p, "w") as f:
        f.write(plans)
    rows = kanban.parse_legacy_board(p)
    card = next(r for r in rows if r["id"] == "TASK-9")
    assert card["status"] == "done"
    assert "abc1234" in card["evidence"]
    assert "abc1234" not in card["title"]
    assert "Review" in card["title"]


# --- move and add -----------------------------------------------------------------

@pytest.fixture
def board(tmp_path):
    """A one-card board on disk."""
    path = str(tmp_path / "tasks.csv")
    kanban.write_tasks(_rows(("TASK-1", "Thing", "todo", "", "", "", "", "")), path)
    return path


def test_move_changes_status_only(board):
    class A:
        csv = board
        id = "TASK-1"
        status = "done"
        evidence = "abc1234"
        updated = "2026-10-30"
    kanban.cmd_move(A)
    row = kanban.read_tasks(board)[0]
    assert row["status"] == "done"
    assert row["evidence"] == "abc1234"
    assert row["title"] == "Thing"


def test_add_refuses_duplicate(board):
    class A:
        csv = board
        id = "TASK-1"
        title = "Duplicate"
        status = "todo"
        priority = owner = evidence = notes = updated = ""
    with pytest.raises(kanban.KanbanError):
        kanban.cmd_add(A)
    assert len(kanban.read_tasks(board)) == 1
