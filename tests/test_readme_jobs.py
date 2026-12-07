#!/usr/bin/env python3
"""The README job table is a contract with the standalone schedule manifest (TASK-58 / #6).

Pins the parts that should not drift without a commit:
  * Every scheduled script in `config/schedule.json` appears in `README.md`.
  * Every script listed in `README.md` exists and is scheduled in `config/schedule.json`.
  * `config/schedule.json` carries unique job IDs, valid 5-field cron expressions,
    no `--execute` flags, and stays byte-identical to `config/crontab`.

Runs unconditionally in offline CI (no dependency on `/opt/data/cron/jobs.json`).
"""
import json
import os
import pathlib
import re

from luxpower import job_runner as jr

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
README = os.path.join(ROOT, "README.md")
SCHEDULE = (
    os.environ.get("LUXPOWER_SCHEDULE_FILE")
    or os.environ.get("LUXPOWER_JOBS")
    or os.path.join(ROOT, "config", "schedule.json")
)
CRONTAB = os.path.join(ROOT, "config", "crontab")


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
    with open(SCHEDULE, encoding="utf-8") as fh:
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


def test_every_job_that_runs_a_script_here_is_in_the_table():
    listed = set(_table_scripts())
    missing = sorted(set(_repo_jobs()) - listed)
    assert missing == [], (
        "these jobs run a script in this repo but are missing from the README "
        f"Scheduled jobs table: {missing}"
    )


def test_every_listed_script_is_a_real_job():
    listed = set(_table_scripts())
    stale = sorted(listed - set(_repo_jobs()))
    assert stale == [], (
        "the README lists scripts that no scheduler job runs (or that are not in "
        f"this repo): {stale}"
    )


def test_every_listed_script_exists():
    missing = [s for s in _table_scripts() if not os.path.isfile(os.path.join(ROOT, s))]
    assert missing == [], f"the README names scripts that do not exist: {missing}"


def test_the_table_has_no_duplicate_rows():
    scripts = _table_scripts()
    assert len(scripts) == len(set(scripts)), f"duplicate rows: {scripts}"
    assert scripts, "the Scheduled jobs table is empty"


def test_schedule_manifest_is_valid_readonly_and_crontab_in_sync():
    manifest = jr.load_schedule(SCHEDULE)
    assert manifest["timezone"] == "Europe/London"
    for job in manifest["jobs"]:
        assert "--execute" not in job["args"], f"--execute forbidden in {job['id']}"
        assert os.path.isfile(os.path.join(ROOT, job["script"])), f"missing {job['script']}"
    assert pathlib.Path(CRONTAB).read_text(encoding="utf-8") == jr.render_crontab(SCHEDULE)
