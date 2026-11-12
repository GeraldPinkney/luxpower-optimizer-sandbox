#!/usr/bin/env python3
"""Lossless PLANS.md view of board/tasks.csv: --check or backed-up --write."""
import argparse
import datetime
import os
import re
import shutil
import sys
import tempfile
import textwrap
from pathlib import Path

import kanban

ROOT = Path(__file__).resolve().parents[1]
# The board of record is its own checkout (/opt/data/scripts-board), not a copy inside
# this repo: the copy that used to live here went stale (62 cards against 78) and the
# tests were asserting that a stale copy was self-consistent. Override with
# LUXPOWER_BOARD for a different checkout or a fixture.
BOARD_ROOT = Path(os.environ.get('LUXPOWER_BOARD', '/opt/data/scripts-board'))
TASKS_CSV = str(BOARD_ROOT / 'board/tasks.csv')
PLANS_MD = str(BOARD_ROOT / 'PLANS.md')
MANIFEST = str(BOARD_ROOT / 'board/card_ids.txt')
RETIRED = str(BOARD_ROOT / 'board/retired_ids.txt')
CW, FIRST, CONT = 35, 33, 29
INDENT = '    '
COLUMNS = kanban.COLUMNS
ID_RE = re.compile(r'\[((?:TASK|P)-\d+)\]')
REFERENCE_RE = re.compile(r'\b(?:TASK|P)-\d+\b')


def wrap_card(cid, title):
    """Wrap without a line cap, ellipsis or long-token truncation."""
    if '|' in title:
        raise ValueError(f'{cid}: title contains board delimiter |')
    return textwrap.wrap(f'[{cid}] {title.strip()}', width=FIRST,
                         subsequent_indent=INDENT, break_long_words=True,
                         break_on_hyphens=False)


def load_retired(path=RETIRED):
    """Retired card ids: deliberately absent from the CSV, still nameable in prose.

    Without this, retiring a card is blocked by the whole-document coverage guard
    the moment any historical note mentions its id, which pushed earlier
    consolidations towards either keeping dead cards or editing history. The file
    is the audit trail: an id may leave the board only by appearing here, the
    renderer refuses a CSV that still contains one, and an id that is neither on
    the board nor listed here is still a coverage failure.
    """
    if not path or not os.path.isfile(path):
        return set()
    out = []
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        item = line.split('#', 1)[0].strip()
        if not item:
            continue
        if not re.fullmatch(r'(?:TASK|P)-\d+', item):
            raise ValueError(f'invalid retired card id {item!r} in {path}')
        out.append(item)
    if len(set(out)) != len(out):
        raise ValueError(f'duplicate retired card id in {path}')
    return set(out)


def load_cards(path=TASKS_CSV, manifest=None, retired=None):
    """A missing or invalid source is never treated as an empty board."""
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    cards = kanban.read_tasks(path)
    problems = kanban.check_tasks(cards)
    if not cards:
        problems.append('empty authoritative board')
    if manifest is None and os.path.abspath(path) == os.path.abspath(TASKS_CSV):
        manifest = MANIFEST
    if manifest is not None:
        expected = Path(manifest).read_text(encoding='utf-8').splitlines()
        if not expected or len(set(expected)) != len(expected) or any(not re.fullmatch(r'(?:TASK|P)-\d+', x) for x in expected):
            problems.append('invalid card ID manifest')
        actual = {card['id'] for card in cards}
        missing, new = set(expected) - actual, actual - set(expected)
        if missing:
            problems.append('manifest cards missing from CSV: ' + ', '.join(sorted(missing)))
        if new:
            problems.append('CSV cards missing from manifest: ' + ', '.join(sorted(new)))
    if retired is None and os.path.abspath(path) == os.path.abspath(TASKS_CSV):
        retired = load_retired()
    if retired:
        back = {card['id'] for card in cards} & set(retired)
        if back:
            problems.append('retired cards present in CSV: ' + ', '.join(sorted(back)))
    if problems:
        raise ValueError('; '.join(problems))
    cols = {k: [] for k, _ in COLUMNS}
    for card in cards:
        cols[card['status']].append(wrap_card(card['id'], card['title']))
    return cols, [card['id'] for card in cards]


def render(cols):
    border = '+' + '+'.join('-' * CW for _ in COLUMNS) + '+'
    rows = [border, '|' + '|'.join(f' {label:<{CW - 1}}' for _, label in COLUMNS) + '|', border]
    for index in range(max(map(len, cols.values()), default=0)):
        cards = [cols[key][index] if index < len(cols[key]) else [] for key, _ in COLUMNS]
        for line in range(max(map(len, cards))):
            cells = [card[line] if line < len(card) else '' for card in cards]
            rows.append('|' + '|'.join(' ' + cell.ljust(FIRST) + ' ' for cell in cells) + '|')
        rows.append(border)
    if any(len(row) != 181 for row in rows):
        raise ValueError('board rows must be exactly 181 characters')
    return rows


def block_bounds(lines):
    """Locate by heading and fences, never fixed line numbers."""
    if lines.count('## Kanban Board') != 1:
        raise ValueError('expected exactly one Kanban Board heading')
    try:
        heading = lines.index('## Kanban Board')
        start = lines.index('```', heading + 1)
        end = lines.index('```', start + 1)
    except ValueError as exc:
        raise ValueError('missing Kanban Board heading or fences') from exc
    return start, end


def coverage_problems(rows, text, retired=()):
    ids = ID_RE.findall('\n'.join(rows))
    problems = []
    if len(ids) != len(set(ids)):
        problems.append('duplicate rendered card id')
    missing = set(REFERENCE_RE.findall(text)) - set(ids) - set(retired or ())
    if missing:
        problems.append('cards referenced in PLANS.md missing from CSV board: ' + ', '.join(sorted(missing)))
    return problems


def stray_board_rows(lines, start, end):
    """Find fixed-width board fragments anywhere outside the canonical fence."""
    stray = []
    for i, line in enumerate(lines):
        if start < i < end:
            continue
        if len(line) == 181 and (all(line[p] == '|' for p in (0, 36, 72, 108, 144, 180)) or
                                 all(line[p] == '+' for p in (0, 36, 72, 108, 144, 180))):
            stray.append(i + 1)
    return stray


def check_document(rows, path=PLANS_MD, retired=()):
    """Check whole-document IDs, exact title/status layout and fences."""
    text = Path(path).read_text(encoding='utf-8')
    lines = text.split('\n')
    start, end = block_bounds(lines)
    problems = coverage_problems(rows, text, retired)
    if lines[start + 1:end] != rows:
        problems.append('PLANS.md board is stale; run tools/render_board_csv.py --write')
    stray = stray_board_rows(lines, start, end)
    if stray:
        problems.append('stray board rows outside the closing fence at lines: ' + ', '.join(map(str, stray)))
    return problems


def splice(rows, path=PLANS_MD, retired=()):
    """Refuse card loss; back up then atomically replace only the fenced view."""
    path = Path(path)
    text = path.read_text(encoding='utf-8')
    problems = coverage_problems(rows, text, retired)
    if any(len(row) != 181 for row in rows):
        problems.append('board rows must be exactly 181 characters')
    if problems:
        raise ValueError('; '.join(problems))
    lines = text.split('\n')
    start, end = block_bounds(lines)
    if stray_board_rows(lines, start, end):
        raise ValueError('stray board rows need manual reconciliation before writing')
    output = '\n'.join(lines[:start + 1] + rows + lines[end:])
    stamp = datetime.datetime.now().strftime('%Y%m%dT%H%M%S%f')
    shutil.copy2(path, str(path) + '.bak.' + stamp)
    fd, tmp = tempfile.mkstemp(prefix=path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(output)
            stream.flush()
            os.fsync(stream.fileno())
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return end - start - 1, len(rows), len(output.split('\n'))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--write', action='store_true')
    mode.add_argument('--check', action='store_true')
    parser.add_argument('--csv', default=TASKS_CSV)
    parser.add_argument('--plans', default=PLANS_MD)
    parser.add_argument('--retired', default=RETIRED,
                        help='retired card ids: nameable in prose, refused on the board')
    args = parser.parse_args(argv)
    try:
        retired = load_retired(args.retired)
        cols, ids = load_cards(args.csv, retired=retired)
        rows = render(cols)
        if set(ids) != set(ID_RE.findall('\n'.join(rows))):
            raise ValueError('render lost a CSV card')
        if args.check:
            problems = check_document(rows, args.plans, retired)
            if problems:
                raise ValueError('; '.join(problems))
            print(f'clean: {len(ids)} cards, {len(rows)} rows, width 181; full-document coverage verified')
        elif args.write:
            old, new, total = splice(rows, args.plans, retired)
            print(f'spliced: {old} -> {new} board lines, {len(ids)} cards, PLANS.md {total} lines, width 181')
        else:
            print('\n'.join(rows))
        return 0
    except (ValueError, OSError, kanban.KanbanError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
