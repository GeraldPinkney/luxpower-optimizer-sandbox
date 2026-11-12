"""Board integrity tests (P-52): PLANS.md board must match board/tasks.csv.

Guards the two failures that recurred on 6 Nov:
  * a card in the CSV that never reaches the rendered board
  * stray board rows left behind after the closing fence by a bad splice

Converted to pytest (TASK-44). The assertions are unchanged. Two things changed
beyond the mechanics:

  * the board under test is the **board of record** (`/opt/data/scripts-board`, or
    `LUXPOWER_BOARD`), not a copy inside this repo. The copy that used to live here
    went stale - 62 cards against 78 - so these tests were asserting that a stale
    copy was self-consistent. They are marked `liveseed` and skip when there is no
    board checkout, because a clean checkout of this repo has no board in it.
  * `AuthorityGuards` builds its board in `tmp_path` instead of a TemporaryDirectory
    in setUp, so each case owns its files.
"""
import csv
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import render_board_csv as rb  # noqa: E402

BOARD_ROOT = Path(rb.BOARD_ROOT)
PLANS = rb.PLANS_MD
CSV_PATH = rb.TASKS_CSV
needs_board = pytest.mark.skipif(
    not (BOARD_ROOT / "board" / "tasks.csv").exists(),
    reason=f"no board of record at {BOARD_ROOT} (set LUXPOWER_BOARD)")


def board_block():
    with open(PLANS, encoding="utf-8") as f:
        lines = f.read().split("\n")
    start = lines.index("## Kanban Board")
    while lines[start] != "```":
        start += 1
    end = start + 1
    while lines[end] != "```":
        end += 1
    return lines, start + 1, end


@pytest.mark.liveseed
@needs_board
class TestBoardIntegrity:
    """The board of record: every card reaches it, and it matches its CSV."""

    def test_card_text_is_lossless(self):
        for title in (' '.join(['battery monitoring evidence'] * 12), 'x' * 90):
            lines = rb.wrap_card('P-99', title)
            assert ''.join(''.join(lines).split()) == ''.join(('[P-99] ' + title).split())
            assert len(lines[0]) <= 33
            for line in lines[1:]:
                assert line.startswith('    ')
                assert len(line[4:]) <= 29

    def test_every_card_reaches_the_board(self):
        cols, ids = rb.load_cards()
        rows = rb.render(cols)
        board = "\n".join(rows)
        missing = [cid for cid in ids if f"[{cid}]" not in board]
        assert missing == []
        assert len(ids) == len(set(ids)), "duplicate card id in tasks.csv"

    def test_rows_are_uniform_width(self):
        cols, _ = rb.load_cards()
        rows = rb.render(cols)
        assert {len(r) for r in rows} == {181}

    def test_no_stray_rows_after_closing_fence(self):
        lines, _, end = board_block()
        nxt = end + 1
        while nxt < len(lines) and lines[nxt] == "":
            nxt += 1
        assert not (lines[nxt].startswith("|") or lines[nxt].startswith("+--")), \
            f"stray board row after fence: {lines[nxt]!r}"

    def test_board_matches_csv(self):
        cols, _ = rb.load_cards()
        rendered = "\n".join(rb.render(cols))
        lines, start, end = board_block()
        on_disk = "\n".join(lines[start:end])
        assert on_disk == rendered, \
            "PLANS.md board is stale; re-run tools/render_board_csv.py --write"

    def test_all_document_references_exist(self):
        cols, _ = rb.load_cards()
        # the CLI passes the retired-id list; without it, historical prose that names a
        # retired card reads as a coverage failure
        assert rb.check_document(rb.render(cols), retired=rb.load_retired()) == []

    def test_versioned_review_preserves_branch_and_csv(self):
        prompt = Path(ROOT, 'docs/daily-kanban-review-prompt.txt').read_text()
        assert 'board/tasks.csv' in prompt
        assert 'git merge --ff-only origin/board/daily-review' in prompt
        assert 'git merge --no-edit origin/main' in prompt
        assert 'checkout -B' not in prompt
        assert 'tools/render_board_csv.py --check' in prompt

    def test_csv_card_ids_match_board_headings(self):
        with open(CSV_PATH, newline="", encoding="utf-8") as f:
            ids = [r["id"] for r in csv.DictReader(f)]
        lines, start, end = board_block()
        found = set(re.findall(r"\[((?:TASK|P)-\d+)\]", "\n".join(lines[start:end])))
        assert set(ids) == found


@pytest.fixture
def authority(tmp_path):
    """A one-card board and its rendered PLANS.md, both under tmp_path."""
    csv_path = tmp_path / 'tasks.csv'
    plans = tmp_path / 'PLANS.md'
    csv_path.write_text('id,title,status,priority,owner,evidence,notes,updated\n'
                        'P-1,Keep me,todo,,hermes,,,\n')
    cols, _ = rb.load_cards(str(csv_path))
    rows = rb.render(cols)
    plans.write_text('## Kanban Board\n\n```\n' + '\n'.join(rows)
                     + '\n```\n\n## History\nP-1 is retained.\n')
    return type("Board", (), {"root": tmp_path, "csv": csv_path,
                              "plans": plans, "rows": rows})()


class TestAuthorityGuards:
    """The renderer refuses to lose a card, invent one, or mutate on --check."""

    def test_all_prose_card_ids_are_covered(self, authority):
        text = authority.plans.read_text() + '\n### P-999 — evidence outside the board\n'
        authority.plans.write_text(text)
        assert any('P-999' in x for x in rb.check_document(authority.rows, str(authority.plans)))

    def test_missing_card_cannot_be_erased_by_write(self, authority):
        before = authority.plans.read_bytes()
        blank = rb.render({key: [] for key, _ in rb.COLUMNS})
        with pytest.raises(ValueError):
            rb.splice(blank, str(authority.plans))
        assert authority.plans.read_bytes() == before

    def test_stale_title_or_status_is_a_check_failure(self, authority):
        authority.plans.write_text(authority.plans.read_text().replace('Keep me', 'Changed'))
        assert rb.check_document(authority.rows, str(authority.plans))

    def test_duplicate_csv_id_is_rejected(self, authority):
        with authority.csv.open('a') as f:
            f.write('P-1,Duplicate,todo,,,,,\n')
        with pytest.raises(ValueError):
            rb.load_cards(str(authority.csv))

    def test_missing_csv_is_not_an_empty_board(self, authority):
        with pytest.raises(FileNotFoundError):
            rb.load_cards(str(authority.root / 'missing.csv'))

    def test_write_backs_up_and_preserves_nonboard_prose(self, authority):
        before = authority.plans.read_bytes()
        rb.splice(authority.rows, str(authority.plans))
        assert authority.plans.read_bytes() == before
        assert len(list(authority.root.glob('PLANS.md.bak.*'))) == 1

    def test_render_check_is_read_only(self, authority):
        before = (authority.csv.read_bytes(), authority.plans.read_bytes())
        p = subprocess.run([sys.executable, os.path.join(ROOT, 'tools/render_board_csv.py'),
                            '--csv', str(authority.csv), '--plans', str(authority.plans),
                            '--check'],
                           capture_output=True, text=True)
        assert p.returncode == 0, p.stderr
        assert before == (authority.csv.read_bytes(), authority.plans.read_bytes())

    def test_stray_fragment_after_prose_fails_check_and_write(self, authority):
        fragment = authority.rows[3]
        authority.plans.write_text(authority.plans.read_text() + '\nUnrelated prose\n\n'
                                   + fragment + '\n')
        before = authority.plans.read_bytes()
        assert any('stray' in x for x in rb.check_document(authority.rows, str(authority.plans)))
        with pytest.raises(ValueError):
            rb.splice(authority.rows, str(authority.plans))
        assert authority.plans.read_bytes() == before

    def test_manifest_rejects_dropped_csv_and_view_card(self, authority):
        manifest = authority.root / 'ids.txt'
        manifest.write_text('P-1\nP-2\n')
        with pytest.raises(ValueError, match='P-2'):
            rb.load_cards(str(authority.csv), str(manifest))

    def test_manifest_must_not_silently_accept_unregistered_addition(self, authority):
        manifest = authority.root / 'ids.txt'
        manifest.write_text('P-2\n')
        with pytest.raises(ValueError, match='P-1'):
            rb.load_cards(str(authority.csv), str(manifest))

    def test_title_cannot_inject_board_delimiters(self):
        with pytest.raises(ValueError, match='delimiter'):
            rb.wrap_card('P-1', 'injected | fake cell')

    def test_duplicate_board_headings_are_rejected(self, authority):
        authority.plans.write_text(authority.plans.read_text() + '\n## Kanban Board\n')
        with pytest.raises(ValueError):
            rb.check_document(authority.rows, str(authority.plans))

    @pytest.mark.liveseed
    @needs_board
    def test_legacy_renderers_use_csv(self):
        canonical = subprocess.check_output(
            [sys.executable, os.path.join(ROOT, 'tools/render_board_csv.py')])
        for name in ('render_board.py', 'render_board_v2.py'):
            assert subprocess.check_output(
                [sys.executable, os.path.join(ROOT, 'tools', name)]) == canonical


class TestRetiredCards:
    """A card may leave the board only by being recorded as retired (P-52).

    These three cases lived only on board/daily-review: the TASK-44 conversion
    dropped them, so the retired-id guard had no test on main at all.
    """

    @pytest.mark.liveseed
    @needs_board
    def test_every_retired_id_is_off_the_board(self):
        _, ids = rb.load_cards()
        retired = rb.load_retired()
        assert set(ids) & retired == set(), "a retired card is still on the board"
        assert retired, "retired_ids.txt exists, so it should list at least one card"

    def test_retired_id_may_be_named_in_prose_but_not_kept_on_the_board(self, authority):
        authority.plans.write_text(authority.plans.read_text()
                                   + '\nRetired: TASK-99 was folded into another card.\n')
        assert any('TASK-99' in x for x in rb.check_document(authority.rows, str(authority.plans)))
        assert not any('TASK-99' in x for x in
                       rb.check_document(authority.rows, str(authority.plans), {'TASK-99'}))
        with pytest.raises(ValueError, match='retired cards present in CSV'):
            rb.load_cards(str(authority.csv), retired={'P-1'})

    def test_retired_file_rejects_junk_and_duplicates(self, authority):
        path = authority.root / 'retired.txt'
        path.write_text('# comment only\n\nTASK-6   # folded into TASK-5\n')
        assert rb.load_retired(str(path)) == {'TASK-6'}
        path.write_text('TASK-6\nTASK-6\n')
        with pytest.raises(ValueError, match='duplicate'):
            rb.load_retired(str(path))
        path.write_text('TASK-6\nnot-a-card\n')
        with pytest.raises(ValueError, match='invalid retired card id'):
            rb.load_retired(str(path))
        assert rb.load_retired(str(authority.root / 'absent.txt')) == set()
