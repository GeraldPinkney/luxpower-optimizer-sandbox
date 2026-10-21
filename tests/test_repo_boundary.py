#!/usr/bin/env python3
"""P-37: make repo membership a checked property, not a judgement nobody made.

Every tracked `.py`/`.sh` must be either

  1. **reachable** by import from a file the scheduler actually runs, or
  2. **classified** in `tests/repo_boundary_allowlist.json` with a role and an owner.

A stray script therefore fails a test instead of quietly joining the repo, and a cron
job that points at a file this repo no longer has fails too. Both directions matter:
the original problem was a directory that was a deploy target for three systems while
everyone called it "the optimizer repo".

Run: python3 tests/test_repo_boundary.py
"""

import ast
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
ALLOWLIST = os.path.join(HERE, "repo_boundary_allowlist.json")
CRON_JOBS = os.environ.get("HERMES_CRON_JOBS", "/opt/data/cron/jobs.json")

TRACKED_SUFFIXES = (".py", ".sh")
VALID_ROLES = {
    "cron_entry",       # the scheduler runs this file directly
    "library",          # imported by something above
    "cli_tool",         # run by a human
    "ops",              # shell/ops helper
    "shim_external",    # cron-contract wrapper around code that lives elsewhere
    "test",             # part of the suite
}


def tracked_files(root=ROOT):
    out = subprocess.run(["git", "-C", root, "ls-files"], capture_output=True, text=True)
    if out.returncode != 0:
        raise SystemExit(f"git ls-files failed: {out.stderr.strip()}")
    return [p for p in out.stdout.splitlines() if p.endswith(TRACKED_SUFFIXES)]


def load_allowlist(path=ALLOWLIST):
    with open(path) as f:
        raw = json.load(f)
    return {k: v for k, v in raw.items() if not k.startswith("_")}


def local_imports(path, root=ROOT):
    """Module names imported by `path` that exist as files in this repo."""
    try:
        tree = ast.parse(open(path, encoding="utf-8").read())
    except (OSError, SyntaxError):
        return set()
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module.split(".")[0])
    return {n for n in names if os.path.exists(os.path.join(root, n + ".py"))}


def import_closure(entry, root=ROOT, seen=None):
    """`entry` plus everything it reaches through local imports."""
    seen = seen if seen is not None else set()
    if entry in seen or not entry.endswith(".py"):
        return seen
    seen.add(entry)
    for mod in local_imports(os.path.join(root, entry), root):
        import_closure(mod + ".py", root, seen)
    return seen


def cron_entry_files(jobs_path=CRON_JOBS, root=ROOT):
    """Repo files the scheduler runs, from each job's `script` field."""
    if not os.path.exists(jobs_path):
        return None                                  # no scheduler here; skip that half
    with open(jobs_path) as f:
        raw = json.load(f)
    jobs = raw if isinstance(raw, list) else raw.get("jobs", [])
    by_name = {}
    for job in jobs:
        script = (job.get("script") or "").strip()
        if not script:
            continue
        name = os.path.basename(script)
        path = name if os.path.exists(os.path.join(root, name)) else script
        by_name[name] = {
            "job_id": job.get("id") or job.get("job_id"),
            "name": job.get("name"),
            "enabled": job.get("enabled", True),
            "path": path,
        }
    return by_name


def check(root=ROOT, allowlist=None, jobs_path=CRON_JOBS):
    """Return (errors, reachable, classified) for the whole repo."""
    allowlist = load_allowlist() if allowlist is None else allowlist
    files = tracked_files(root)
    entries = cron_entry_files(jobs_path, root)
    reachable = set()
    if entries:
        for name, meta in entries.items():
            if meta["path"].endswith(".py"):
                reachable |= import_closure(meta["path"], root)
    errors = []

    for path in files:
        if path in reachable:
            continue
        meta = allowlist.get(path)
        if meta is None:
            errors.append(f"UNCLASSIFIED {path}: not reachable from any cron entry point and not in "
                          f"repo_boundary_allowlist.json — classify it (role + owner) or remove it")
            continue
        role = meta.get("role")
        if role not in VALID_ROLES:
            errors.append(f"BAD_ROLE {path}: role {role!r} is not one of {sorted(VALID_ROLES)}")
        if not meta.get("owner"):
            errors.append(f"NO_OWNER {path}: classification must name an owner")
        if role == "cron_entry" and entries is not None:
            job_id = meta.get("cron_job")
            running = entries.get(os.path.basename(path))
            if not job_id:
                errors.append(f"NO_JOB {path}: role cron_entry but no cron_job recorded")
            elif running is None:
                errors.append(f"NOT_SCHEDULED {path}: declared cron_entry for job {job_id}, but no job "
                              f"runs it any more — update the allowlist or the job")
            elif str(running["job_id"]) != str(job_id):
                errors.append(f"JOB_DRIFT {path}: allowlist says job {job_id}, scheduler runs it in "
                              f"{running['job_id']} ({running['name']})")

    for path in allowlist:
        if path not in files:
            errors.append(f"STALE_ALLOWLIST {path}: classified but not tracked — remove the entry")

    # The reverse direction: a job whose script this repo no longer provides.
    for name, meta in (entries or {}).items():
        if not os.path.exists(os.path.join(root, meta["path"])):
            errors.append(f"MISSING_SCRIPT {name}: job {meta['job_id']} ({meta['name']}) runs it, "
                          f"but the file is not in this repo")

    classified = {p for p in files if p in allowlist}
    return errors, reachable, classified


def main():
    errors, reachable, classified = check()
    files = tracked_files()
    print(f"{len(files)} tracked scripts: {len(reachable)} reachable from cron, "
          f"{len(classified)} classified, {len(reachable & classified)} both")
    for e in errors:
        print("FAIL " + e)
    print(f"=== {'ALL BOUNDARY CHECKS PASSED' if not errors else f'{len(errors)} BOUNDARY FAILURES'} ===")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
