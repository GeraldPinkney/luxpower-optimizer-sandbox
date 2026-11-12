#!/usr/bin/env python3
"""Kanban board from a CSV file of truth.

The board used to be ASCII art hand-drawn inside PLANS.md: five fixed-width
columns re-padded by hand on every edit, so a single long card title meant
re-flowing the whole block and merge conflicts on any parallel edit. This
replaces it with `board/tasks.csv` (one row per card, diffable, mergeable) and
a renderer that lays the board out itself.

Subcommands
    render      print the board (text columns by default, --markdown for a table)
    check       validate the CSV; exit 1 on any problem
    add         append a card
    move        change a card's status
    seed        one-off: parse the legacy ASCII board out of PLANS.md

Design rules this encodes
  * status is a closed vocabulary; a typo is an error, not a new column
  * a card's ID is unique and immutable - it is what commits and PRs cite
  * `done` requires evidence: a card marked done with no evidence is reported
    as a check failure, because "merged" and "deployed" are not the same thing
  * rendering never mutates the CSV; it is a pure read

No inverter or battery writes. No network. Stdlib only.
"""

import argparse
import csv
import os
import pathlib
import re
import sys
import textwrap

# The board of record is its own checkout; this repo no longer carries a copy of it.
# Override with LUXPOWER_BOARD for a different checkout or a fixture.
BOARD_ROOT = os.environ.get("LUXPOWER_BOARD", "/opt/data/scripts-board")
BOARD_DIR = os.path.join(BOARD_ROOT, "board")
TASKS_CSV = os.path.join(BOARD_DIR, "tasks.csv")
PLANS_MD = os.path.join(BOARD_ROOT, "PLANS.md")

FIELDS = ["id", "title", "status", "priority", "owner", "evidence", "notes", "updated"]

# Ordered columns. The key is what lives in the CSV; the label is what is printed.
COLUMNS = [
    ("todo", "TO DO"),
    ("in_progress", "IN PROGRESS"),
    ("testing", "IN TESTING / VERIFICATION"),
    ("done", "DONE"),
    ("proposed", "PROPOSED (needs nod)"),
]
STATUS_KEYS = [k for k, _ in COLUMNS]
STATUS_LABEL = dict(COLUMNS)

ID_RE = re.compile(r"^\[?((?:TASK|P)-\d+)\]?$")
CARD_RE = re.compile(r"^\[?((?:TASK|P)-[\w-]+)\]?\s*(.*)$")


class KanbanError(Exception):
    pass


def read_tasks(path=TASKS_CSV):
    """Rows as dicts. Missing file is an empty board, not an error."""
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as f:
        r = csv.DictReader(f)
        missing = [c for c in FIELDS if c not in (r.fieldnames or [])]
        if missing:
            raise KanbanError(f"{path}: header missing column(s): {', '.join(missing)}")
        return [{k: (row.get(k) or "").strip() for k in FIELDS} for row in r]


def write_tasks(rows, path=TASKS_CSV):
    """Write rows back atomically - a half-written board is worse than none."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for row in rows:
            w.writerow({k: row.get(k, "") for k in FIELDS})
    os.replace(tmp, path)


def normalise_id(raw):
    """Accept 'TASK-5', '[TASK-5]' or 'task-5'; return 'TASK-5'."""
    s = (raw or "").strip().strip("[]")
    m = ID_RE.match(s) if ID_RE.match(s) else None
    if m:
        return m.group(1).upper()
    s = s.upper()
    if not re.match(r"^(TASK|P)-\d+$", s):
        raise KanbanError(f"card id {raw!r} does not look like TASK-n or P-n")
    return s


def check_tasks(rows):
    """Return a list of human-readable problems; empty means clean."""
    problems = []
    seen = {}
    for i, row in enumerate(rows, start=2):
        rid = row.get("id", "")
        if not rid:
            problems.append(f"row {i}: empty id")
            continue
        if not ID_RE.match(rid):
            problems.append(f"row {i}: id {rid!r} is not TASK-n or P-n")
        key = rid.upper()
        if key in seen:
            problems.append(f"row {i}: duplicate id {rid} (first seen row {seen[key]})")
        else:
            seen[key] = i
        st = row.get("status", "")
        if st not in STATUS_KEYS:
            problems.append(f"row {i} ({rid}): status {st!r} not one of {', '.join(STATUS_KEYS)}")
        if not row.get("title"):
            problems.append(f"row {i} ({rid}): empty title")
        if st == "done" and not row.get("evidence"):
            problems.append(
                f"row {i} ({rid}): marked done with no evidence - cite the commit, "
                f"test or artifact that proves it"
            )
        if st in ("in_progress", "testing") and not row.get("owner"):
            problems.append(f"row {i} ({rid}): {st} but no owner")
    return problems


def _wrap_lines(text, width):
    if not text:
        return []
    return textwrap.wrap(" ".join(text.split()), width=width) or [""]


def _card_lines(row, width):
    """Card as wrapped display lines: '[ID] title' then notes, then evidence."""
    head = f"[{row['id']}] {row.get('title', '')}".strip()
    lines = _wrap_lines(head, width)
    extra = []
    if row.get("priority"):
        extra.append(f"prio: {row['priority']}")
    if row.get("owner"):
        extra.append(f"owner: {row['owner']}")
    if row.get("notes"):
        extra.append(row["notes"])
    if row.get("evidence"):
        extra.append(f"evidence: {row['evidence']}")
    if extra:
        lines.append("")
        lines.extend(_wrap_lines("  ".join(extra), width))
    return lines


def render_text(rows, col_width=32, gap=1):
    """Fixed-width board. Columns are padded by the renderer, not by hand."""
    by_status = {k: [r for r in rows if r.get("status") == k] for k in STATUS_KEYS}
    card_cols = []
    for key, label in COLUMNS:
        cards = by_status[key]
        lines = _wrap_lines(label.upper(), col_width)
        lines.append("-" * col_width)
        if not cards:
            lines.append("(empty)")
        for row in cards:
            lines.extend(_card_lines(row, col_width))
            lines.append("")
        card_cols.append(lines)

    height = max(len(c) for c in card_cols)
    sep = " " * gap + "|" + " " * gap
    border = ("+" + "-" * (col_width + 2 * gap)) * len(card_cols) + "+"
    out = [border]
    for i in range(height):
        cells = []
        for c in card_cols:
            cell = c[i] if i < len(c) else ""
            cells.append(" " * gap + cell.ljust(col_width) + " " * gap)
        out.append("|" + "|".join(cells) + "|")
    out.append(border)
    counts = "  ".join(f"{label.split()[0]}: {len(by_status[key])}" for key, label in COLUMNS)
    out.append(counts)
    return "\n".join(out)


def render_markdown(rows):
    """Markdown table - renders on Telegram, in git hosts and in PLANS.md."""
    by_status = {k: [r for r in rows if r.get("status") == k] for k in STATUS_KEYS}
    out = []
    for key, label in COLUMNS:
        cards = by_status[key]
        out.append(f"### {label} ({len(cards)})")
        out.append("")
        if not cards:
            out.append("_(empty)_")
            out.append("")
            continue
        for row in cards:
            title = " ".join((row.get("title") or "").split())
            bits = [f"**{row['id']}** — {title}"]
            meta = []
            if row.get("priority"):
                meta.append(f"prio {row['priority']}")
            if row.get("owner"):
                meta.append(f"owner {row['owner']}")
            if meta:
                bits.append(f" _({', '.join(meta)})_")
            if row.get("notes"):
                bits.append(f"  \n{' '.join(row['notes'].split())}")
            if row.get("evidence"):
                bits.append(f"  \nevidence: `{' '.join(row['evidence'].split())}`")
            out.append("- " + "".join(bits))
        out.append("")
    return "\n".join(out)


def _find(rows, card_id):
    want = normalise_id(card_id)
    for row in rows:
        if row["id"].upper() == want:
            return row
    raise KanbanError(f"no card {want} on the board")


def cmd_render(args):
    rows = read_tasks(args.csv)
    if args.status:
        keep = {s.strip() for s in args.status.split(",")}
        unknown = keep - set(STATUS_KEYS)
        if unknown:
            raise KanbanError(f"unknown status filter: {', '.join(sorted(unknown))}")
        rows = [r for r in rows if r.get("status") in keep]
    if not rows:
        print("board is empty", file=sys.stderr)
        return 0
    print(render_markdown(rows) if args.markdown else render_text(rows, args.width))
    return 0


def cmd_check(args):
    rows = read_tasks(args.csv)
    problems = check_tasks(rows)
    print(f"{len(rows)} card(s) in {os.path.relpath(args.csv)}")
    by_status = {}
    for row in rows:
        by_status[row.get("status", "?")] = by_status.get(row.get("status", "?"), 0) + 1
    for key, label in COLUMNS:
        print(f"  {label:32s} {by_status.get(key, 0)}")
    if problems:
        print("\nproblems:")
        for p in problems:
            print(f"  - {p}")
        return 1
    print("\nclean")
    return 0


def cmd_add(args):
    rows = read_tasks(args.csv)
    rid = normalise_id(args.id)
    if any(r["id"].upper() == rid for r in rows):
        raise KanbanError(f"card {rid} already exists - use 'move' to change it")
    rows.append({
        "id": rid, "title": args.title, "status": args.status,
        "priority": args.priority or "", "owner": args.owner or "",
        "evidence": args.evidence or "", "notes": args.notes or "",
        "updated": args.updated or "",
    })
    write_tasks(rows, args.csv)
    print(f"added {rid} -> {STATUS_LABEL[args.status]}")
    return 0


def cmd_move(args):
    rows = read_tasks(args.csv)
    row = _find(rows, args.id)
    row["status"] = args.status
    if args.evidence:
        row["evidence"] = args.evidence
    if args.updated:
        row["updated"] = args.updated
    write_tasks(rows, args.csv)
    print(f"moved {row['id']} -> {STATUS_LABEL[args.status]}")
    return 0


def parse_legacy_board(path=PLANS_MD):
    """Parse the hand-drawn ASCII board out of PLANS.md into rows.

    Cards span multiple physical lines within a fixed-width column, so a card
    starts where a cell goes empty -> non-empty and continues while non-empty.
    """
    lines = pathlib.Path(path).read_text(encoding="utf-8").split("\n")
    try:
        start = next(i for i, l in enumerate(lines) if l.startswith("## Kanban Board"))
    except StopIteration:
        raise KanbanError(f"no '## Kanban Board' heading in {path}")
    fence = next(j for j in range(start, len(lines)) if lines[j].startswith("```"))
    end = next(k for k in range(fence + 1, len(lines)) if lines[k].strip() == "```")
    rows = [l for l in lines[fence + 1:end] if l.startswith("|")]
    if not rows:
        raise KanbanError("no table rows inside the board block")

    def cells(line):
        return [c.strip() for c in line.strip().strip("|").split("|")]

    header = cells(rows[0])
    # Map header cells to status keys longest-label-first: "IN PROGRESS" and
    # "IN TESTING / VERIFICATION" both begin with "IN", so a first-word match
    # silently collapses them into one column and loses cards.
    key_for = {}
    by_len = sorted(COLUMNS, key=lambda kv: len(kv[1]), reverse=True)
    for h in header:
        up = h.upper().strip()
        for key, label in by_len:
            if up.startswith(label.upper()):
                key_for[h] = key
                break
        else:
            for key, label in by_len:
                if up.startswith(label.split()[0].upper()):
                    key_for[h] = key
                    break
    cards = []
    prev = {h: "" for h in header}
    cur = {h: [] for h in header}
    for line in rows[1:]:
        cs = cells(line)
        if len(cs) != len(header):
            continue
        for h, c in zip(header, cs):
            if not c:
                # An empty cell ends the card in this column.
                if cur[h]:
                    cards.append((key_for.get(h, "todo"), " ".join(cur[h])))
                    cur[h] = []
                prev[h] = c
                continue
            starts_card = bool(re.match(r"^\[?(?:TASK|P)-", c))
            # A new card also starts when the text begins with a card id even
            # though the previous line was non-empty. That matters when a column
            # header wraps onto a second line: the continuation is not a card,
            # and without this the next real card is appended to it and then
            # dropped as unparseable.
            if starts_card and cur[h]:
                cards.append((key_for.get(h, "todo"), " ".join(cur[h])))
                cur[h] = []
            cur[h].append(c)
            prev[h] = c
    for h in header:
        if cur[h]:
            cards.append((key_for.get(h, "todo"), " ".join(cur[h])))
    out = []
    for status, text in cards:
        text = re.sub(r"\s+", " ", text).strip()
        m = CARD_RE.match(text)
        if not m:
            continue
        rid, title = m.group(1).upper(), m.group(2).strip()
        # The legacy board carries proof inside parentheticals in the title:
        # "(71418a3)", "(PR #3)", "(c5b2c07)". Lift those into evidence so a
        # done card states its proof instead of burying it in prose.
        evidence = []
        for paren in re.findall(r"\(([^()]*)\)", title):
            if re.search(r"\bPR #\d+\b|\b[0-9a-f]{7,40}\b|merge [0-9a-f]{7}", paren):
                evidence.append(paren.strip())
        title = re.sub(r"\s*\(([^()]*)\)", lambda mm: "" if mm.group(1) in evidence else mm.group(0),
                       title).strip()
        title = re.sub(r"\s+", " ", title).strip()
        out.append({"id": rid, "title": title, "status": status,
                    "priority": "", "owner": "", "evidence": "; ".join(evidence),
                    "notes": "", "updated": "19 Oct"})
    return out


def cmd_seed(args):
    if os.path.exists(args.csv) and not args.force:
        raise KanbanError(f"{args.csv} already exists - pass --force to overwrite")
    rows = parse_legacy_board(args.plans)
    write_tasks(rows, args.csv)
    print(f"seeded {len(rows)} card(s) from {os.path.relpath(args.plans)} -> {args.csv}")
    for key, label in COLUMNS:
        print(f"  {label:32s} {sum(1 for r in rows if r['status'] == key)}")
    return 0


def build_parser():
    p = argparse.ArgumentParser(description="CSV-backed kanban board")
    p.add_argument("--csv", default=TASKS_CSV, help=f"board file (default {TASKS_CSV})")
    sub = p.add_subparsers(dest="cmd")

    r = sub.add_parser("render", help="print the board")
    r.add_argument("--markdown", action="store_true", help="markdown table instead of text columns")
    r.add_argument("--width", type=int, default=32, help="column width (text mode)")
    r.add_argument("--status", help="comma-separated status filter, e.g. todo,in_progress")
    r.set_defaults(func=cmd_render)

    c = sub.add_parser("check", help="validate the board")
    c.set_defaults(func=cmd_check)

    a = sub.add_parser("add", help="add a card")
    a.add_argument("id", help="card id, e.g. P-44 or TASK-31")
    a.add_argument("title")
    a.add_argument("--status", default="todo", choices=STATUS_KEYS)
    a.add_argument("--priority", help="e.g. high/med/low or 1-3")
    a.add_argument("--owner")
    a.add_argument("--evidence")
    a.add_argument("--notes")
    a.add_argument("--updated", help="ISO date or free text")
    a.set_defaults(func=cmd_add)

    m = sub.add_parser("move", help="change a card's status")
    m.add_argument("id")
    m.add_argument("status", choices=STATUS_KEYS)
    m.add_argument("--evidence", help="required to move to done, in practice")
    m.add_argument("--updated")
    m.set_defaults(func=cmd_move)

    s = sub.add_parser("seed", help="import the legacy ASCII board from PLANS.md")
    s.add_argument("--plans", default=PLANS_MD)
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_seed)
    return p


def main(argv):
    p = build_parser()
    args = p.parse_args(argv)
    if not getattr(args, "func", None):
        args = p.parse_args((argv or []) + ["render"])
    try:
        return args.func(args)
    except KanbanError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
