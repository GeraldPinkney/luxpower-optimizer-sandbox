"""Board integrity tests (P-52): PLANS.md board must match board/tasks.csv.

Guards the two failures that recurred on 6 Nov:
  * a card in the CSV that never reaches the rendered board
  * stray board rows left behind after the closing fence by a bad splice
"""
import csv
import os
import re
import sys
import unittest
import tempfile
import subprocess
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLANS = os.path.join(ROOT, "PLANS.md")
CSV_PATH = os.path.join(ROOT, "board", "tasks.csv")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import render_board_csv as rb  # noqa: E402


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


class BoardIntegrity(unittest.TestCase):
    def test_card_text_is_lossless(self):
        for title in (' '.join(['battery monitoring evidence'] * 12), 'x' * 90):
            lines = rb.wrap_card('P-99', title)
            self.assertEqual(''.join(''.join(lines).split()),
                             ''.join(('[P-99] ' + title).split()))
            self.assertLessEqual(len(lines[0]), 33)
            for line in lines[1:]:
                self.assertTrue(line.startswith('    '))
                self.assertLessEqual(len(line[4:]), 29)

    def test_every_card_reaches_the_board(self):
        cols, ids = rb.load_cards()
        rows = rb.render(cols)
        board = "\n".join(rows)
        missing = [cid for cid in ids if f"[{cid}]" not in board]
        self.assertEqual(missing, [])
        self.assertEqual(len(ids), len(set(ids)), "duplicate card id in tasks.csv")

    def test_rows_are_uniform_width(self):
        cols, _ = rb.load_cards()
        rows = rb.render(cols)
        self.assertEqual({len(r) for r in rows}, {181})

    def test_no_stray_rows_after_closing_fence(self):
        lines, _, end = board_block()
        nxt = end + 1
        while nxt < len(lines) and lines[nxt] == "":
            nxt += 1
        self.assertFalse(lines[nxt].startswith("|") or lines[nxt].startswith("+--"),
                         f"stray board row after fence: {lines[nxt]!r}")

    def test_board_matches_csv(self):
        cols, _ = rb.load_cards()
        rendered = "\n".join(rb.render(cols))
        lines, start, end = board_block()
        on_disk = "\n".join(lines[start:end])
        self.assertEqual(on_disk, rendered, "PLANS.md board is stale; re-run tools/render_board_csv.py --write")

    def test_all_document_references_exist(self):
        cols, _ = rb.load_cards()
        self.assertEqual(rb.check_document(rb.render(cols)), [])

    def test_versioned_review_preserves_branch_and_csv(self):
        prompt = Path(ROOT, 'docs/daily-kanban-review-prompt.txt').read_text()
        self.assertIn('board/tasks.csv', prompt)
        self.assertIn('git merge --ff-only origin/board/daily-review', prompt)
        self.assertIn('git merge --no-edit origin/main', prompt)
        self.assertNotIn('checkout -B', prompt)
        self.assertIn('tools/render_board_csv.py --check', prompt)

    def test_csv_card_ids_match_board_headings(self):
        with open(CSV_PATH, newline="", encoding="utf-8") as f:
            ids = [r["id"] for r in csv.DictReader(f)]
        lines, start, end = board_block()
        found = set(re.findall(r"\[((?:TASK|P)-\d+)\]", "\n".join(lines[start:end])))
        self.assertEqual(set(ids), found)


class AuthorityGuards(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.csv = self.root / 'tasks.csv'
        self.plans = self.root / 'PLANS.md'
        self.csv.write_text('id,title,status,priority,owner,evidence,notes,updated\n'
                            'P-1,Keep me,todo,,hermes,,,\n')
        cols, _ = rb.load_cards(str(self.csv))
        self.rows = rb.render(cols)
        self.plans.write_text('## Kanban Board\n\n```\n' + '\n'.join(self.rows)
                              + '\n```\n\n## History\nP-1 is retained.\n')

    def test_all_prose_card_ids_are_covered(self):
        text = self.plans.read_text() + '\n### P-999 — evidence outside the board\n'
        self.plans.write_text(text)
        self.assertTrue(any('P-999' in x for x in rb.check_document(self.rows, str(self.plans))))

    def test_missing_card_cannot_be_erased_by_write(self):
        before = self.plans.read_bytes()
        blank = rb.render({key: [] for key, _ in rb.COLUMNS})
        with self.assertRaises(ValueError):
            rb.splice(blank, str(self.plans))
        self.assertEqual(self.plans.read_bytes(), before)

    def test_stale_title_or_status_is_a_check_failure(self):
        self.plans.write_text(self.plans.read_text().replace('Keep me', 'Changed'))
        self.assertTrue(rb.check_document(self.rows, str(self.plans)))

    def test_duplicate_csv_id_is_rejected(self):
        with self.csv.open('a') as f:
            f.write('P-1,Duplicate,todo,,,,,\n')
        with self.assertRaises(ValueError):
            rb.load_cards(str(self.csv))

    def test_missing_csv_is_not_an_empty_board(self):
        with self.assertRaises(FileNotFoundError):
            rb.load_cards(str(self.root / 'missing.csv'))

    def test_write_backs_up_and_preserves_nonboard_prose(self):
        before = self.plans.read_bytes()
        rb.splice(self.rows, str(self.plans))
        self.assertEqual(self.plans.read_bytes(), before)
        self.assertEqual(len(list(self.root.glob('PLANS.md.bak.*'))), 1)

    def test_render_check_is_read_only(self):
        before = (self.csv.read_bytes(), self.plans.read_bytes())
        p = subprocess.run([sys.executable, os.path.join(ROOT, 'tools/render_board_csv.py'),
                            '--csv', str(self.csv), '--plans', str(self.plans), '--check'],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(before, (self.csv.read_bytes(), self.plans.read_bytes()))

    def test_stray_fragment_after_prose_fails_check_and_write(self):
        fragment = self.rows[3]
        self.plans.write_text(self.plans.read_text() + '\nUnrelated prose\n\n' + fragment + '\n')
        before = self.plans.read_bytes()
        self.assertTrue(any('stray' in x for x in rb.check_document(self.rows, str(self.plans))))
        with self.assertRaises(ValueError):
            rb.splice(self.rows, str(self.plans))
        self.assertEqual(self.plans.read_bytes(), before)

    def test_manifest_rejects_dropped_csv_and_view_card(self):
        manifest = self.root / 'ids.txt'
        manifest.write_text('P-1\nP-2\n')
        with self.assertRaisesRegex(ValueError, 'P-2'):
            rb.load_cards(str(self.csv), str(manifest))

    def test_manifest_must_not_silently_accept_unregistered_addition(self):
        manifest = self.root / 'ids.txt'
        manifest.write_text('P-2\n')
        with self.assertRaisesRegex(ValueError, 'P-1'):
            rb.load_cards(str(self.csv), str(manifest))

    def test_title_cannot_inject_board_delimiters(self):
        with self.assertRaisesRegex(ValueError, 'delimiter'):
            rb.wrap_card('P-1', 'injected | fake cell')

    def test_duplicate_board_headings_are_rejected(self):
        self.plans.write_text(self.plans.read_text() + '\n## Kanban Board\n')
        with self.assertRaises(ValueError):
            rb.check_document(self.rows, str(self.plans))

    def test_legacy_renderers_use_csv(self):
        canonical = subprocess.check_output([sys.executable, os.path.join(ROOT, 'tools/render_board_csv.py')])
        for name in ('render_board.py', 'render_board_v2.py'):
            self.assertEqual(subprocess.check_output([sys.executable, os.path.join(ROOT, 'tools', name)]), canonical)


if __name__ == "__main__":
    unittest.main()
