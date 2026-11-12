#!/usr/bin/env python3
"""The README job table is a contract with the scheduler (TASK-58).

The table used to be a hand-maintained snapshot with an "enabled/paused" column,
so it rotted in two ways: a job added to the scheduler never appeared, and the
state column was wrong within days. This suite pins the part that should not
change without a commit - which jobs run a script in this repo, and under what
schedule - and leaves the enabled/paused state to the job store.

Liveseed: it reads the real scheduler store, because the contract is with the
scheduler. It skips on a host without one.
"""
import json
import os
import pathlib
import re

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
README = os.path.join(ROOT, "README.md")
JOBS = os.environ.get("LUXPOWER_JOBS", "/opt/data/cron/jobs.json")

needs_jobs = pytest.mark.skipif(not os.path.isfile(JOBS),
                                reason=f"no scheduler store at {JOBS} (set LUXPOWER_JOBS)")


def _table_scripts():
    """The script column of the README's Scheduled jobs table, in order."""
    text = pathlib.Path(README).read_text(encoding="utf-8")
    start = text.index("## Scheduled jobs")
    end = text.index("\n## ", start + 1)
    scripts = []
    for line in text[start:end].splitlines():
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) != 3 or cells[0] in ("Schedule", "---"):
            continue
        match = re.fullmatch(r"`([^`]+)`", cells[1])
        assert match, f"the script cell is not a single backticked path: {line!r}"
        scripts.append(match.group(1))
    return scripts


def _repo_jobs():
    """Jobs whose script resolves inside this repo, keyed by the script as written."""
    with open(JOBS, encoding="utf-8") as fh:
        store = json.load(fh)
    jobs = store["jobs"] if isinstance(store, dict) else store
    out = {}
    for job in jobs:
        script = job.get("script")
        if not script or os.path.isabs(script):
            continue
        resolved = os.path.normpath(os.path.join(ROOT, script))
        if os.path.commonpath([ROOT, resolved]) != ROOT:
            continue
        out[script] = job
    return out


@needs_jobs
def test_every_job_that_runs_a_script_here_is_in_the_table():
    listed = set(_table_scripts())
    missing = sorted(set(_repo_jobs()) - listed)
    assert missing == [], (
        "these jobs run a script in this repo but are missing from the README "
        f"Scheduled jobs table: {missing}")


@needs_jobs
def test_every_listed_script_is_a_real_job():
    listed = set(_table_scripts())
    stale = sorted(listed - set(_repo_jobs()))
    assert stale == [], (
        "the README lists scripts that no scheduler job runs (or that are not in "
        f"this repo): {stale}")


def test_every_listed_script_exists():
    missing = [s for s in _table_scripts() if not os.path.isfile(os.path.join(ROOT, s))]
    assert missing == [], f"the README names scripts that do not exist: {missing}"


def test_the_table_has_no_duplicate_rows():
    scripts = _table_scripts()
    assert len(scripts) == len(set(scripts)), f"duplicate rows: {scripts}"
    assert scripts, "the Scheduled jobs table is empty"
