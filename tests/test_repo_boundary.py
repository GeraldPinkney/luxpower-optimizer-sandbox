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
import pathlib
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
ALLOWLIST = os.path.join(HERE, "repo_boundary_allowlist.json")
CRON_JOBS = (
    os.environ.get("LUXPOWER_SCHEDULE_FILE")
    or os.environ.get("HERMES_CRON_JOBS")
    or os.path.join(ROOT, "config", "schedule.json")
)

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
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    return {k: v for k, v in raw.items() if not k.startswith("_")}


def _resolve_module(mod_name, root):
    """Repo-relative file paths matching a dotted module name under root or root/src."""
    parts = mod_name.split(".")
    found = set()
    for rel_prefix in ((), ("src",)):
        for i in range(1, len(parts) + 1):
            pkg = os.path.join(*rel_prefix, *parts[:i], "__init__.py")
            if os.path.exists(os.path.join(root, pkg)):
                found.add(pkg.replace(os.sep, "/"))
        mod = os.path.join(*rel_prefix, *parts) + ".py"
        if os.path.exists(os.path.join(root, mod)):
            found.add(mod.replace(os.sep, "/"))
    return found


def local_imports(path, root=ROOT):
    """Repo-relative .py paths imported by `path` that exist in this repo."""
    try:
        tree = ast.parse(pathlib.Path(path).read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return set()
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found |= _resolve_module(alias.name, root)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                found |= _resolve_module(node.module, root)
                for alias in node.names:
                    if alias.name != "*":
                        found |= _resolve_module(f"{node.module}.{alias.name}", root)
            elif node.level > 0:
                base = os.path.dirname(os.path.abspath(path))
                for _ in range(node.level - 1):
                    base = os.path.dirname(base)
                parts = node.module.split(".") if node.module else []
                pkg_dir = os.path.join(base, *parts)
                for candidate in ([os.path.join(pkg_dir, "__init__.py"), pkg_dir + ".py"]
                                  + [os.path.join(pkg_dir, a.name + ".py")
                                     for a in node.names if a.name != "*"]):
                    if os.path.exists(candidate):
                        rel = os.path.relpath(candidate, os.path.abspath(root)).replace(os.sep, "/")
                        if not rel.startswith(".."):
                            found.add(rel)
    return found


def import_closure(entry, root=ROOT, seen=None):
    """`entry` plus everything it reaches through local imports."""
    seen = seen if seen is not None else set()
    if entry in seen or not entry.endswith(".py"):
        return seen
    seen.add(entry)
    for rel_path in local_imports(os.path.join(root, entry), root):
        import_closure(rel_path, root, seen)
    return seen


def cron_entry_files(jobs_path=CRON_JOBS, root=ROOT):
    """Repo files the scheduler runs, from each job's `script` field (supports shared scripts)."""
    if not os.path.exists(jobs_path):
        return None                                  # no scheduler here; skip that half
    with open(jobs_path, encoding="utf-8") as f:
        raw = json.load(f)
    jobs = raw if isinstance(raw, list) else raw.get("jobs", [])
    entries = []
    for job in jobs:
        script = (job.get("script") or "").strip()
        if not script:
            continue
        name = os.path.basename(script)
        path = script if os.path.exists(os.path.join(root, script)) else (
            name if os.path.exists(os.path.join(root, name)) else script
        )
        entries.append(
            {
                "job_id": job.get("id") or job.get("job_id"),
                "name": job.get("name"),
                "enabled": job.get("enabled", True),
                "path": path.replace("\\", "/"),
                "basename": name,
            }
        )
    return entries


def check(root=ROOT, allowlist=None, jobs_path=CRON_JOBS):
    """Return (errors, reachable, classified) for the whole repo."""
    allowlist = load_allowlist() if allowlist is None else allowlist
    files = tracked_files(root)
    entries = cron_entry_files(jobs_path, root)
    reachable = set()
    by_basename: dict[str, list[dict]] = {}
    if entries:
        for meta in entries:
            by_basename.setdefault(meta["basename"], []).append(meta)
            if meta["path"].endswith(".py") and os.path.exists(os.path.join(root, meta["path"])):
                reachable |= import_closure(meta["path"], root)
        # Standalone crontab invokes bin/job_runner.py directly when present
        runner = "bin/job_runner.py"
        if os.path.exists(os.path.join(root, runner)):
            reachable |= import_closure(runner, root)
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
            running_list = by_basename.get(os.path.basename(path), [])
            if not job_id:
                errors.append(f"NO_JOB {path}: role cron_entry but no cron_job recorded")
            elif not running_list:
                errors.append(f"NOT_SCHEDULED {path}: declared cron_entry for job {job_id}, but no job "
                              f"runs it any more — update the allowlist or the job")
            elif not any(str(r["job_id"]) == str(job_id) for r in running_list):
                first = running_list[0]
                errors.append(f"JOB_DRIFT {path}: allowlist says job {job_id}, scheduler runs it in "
                              f"{first['job_id']} ({first['name']})")

    for path in allowlist:
        if path not in files:
            errors.append(f"STALE_ALLOWLIST {path}: classified but not tracked — remove the entry")

    # The reverse direction: a job whose script this repo no longer provides.
    for meta in entries or []:
        if not os.path.exists(os.path.join(root, meta["path"])):
            errors.append(f"MISSING_SCRIPT {meta['basename']}: job {meta['job_id']} ({meta['name']}) runs it, "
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


# --- the gate's own tests (TASK-44) ------------------------------------------------
#
# Until now this file was only ever run against the real repo, so a mutation in
# check() - dropping the STALE_ALLOWLIST loop, say - would have gone unnoticed. Each
# error class below is now pinned by a case on a synthetic repo. `check()` and
# `main()` stay exactly as they are: the shim and the manual gate run the script.

import pytest  # noqa: E402


@pytest.fixture
def synthetic(tmp_path, monkeypatch):
    """Run check() over an injected file list, allowlist and scheduler."""
    def build(files, allowlist, jobs=None):
        monkeypatch.setattr(sys.modules[__name__], "tracked_files",
                            lambda root=ROOT: list(files))
        jobs_path = tmp_path / "jobs.json"
        jobs_path.write_text(json.dumps({"jobs": jobs or []}), encoding="utf-8")
        return check(root=str(tmp_path), allowlist=allowlist, jobs_path=str(jobs_path))
    return build


def test_a_clean_repo_passes(synthetic):
    errors, _, classified = synthetic(["a.py"], {"a.py": {"role": "library", "owner": "x"}})
    assert errors == []
    assert classified == {"a.py"}


def test_an_unclassified_script_is_an_error(synthetic):
    errors, _, _ = synthetic(["stray.py"], {})
    assert any(e.startswith("UNCLASSIFIED stray.py") for e in errors), errors


def test_a_bad_role_is_an_error(synthetic):
    errors, _, _ = synthetic(["a.py"], {"a.py": {"role": "wizard", "owner": "x"}})
    assert any(e.startswith("BAD_ROLE a.py") for e in errors), errors


def test_a_missing_owner_is_an_error(synthetic):
    errors, _, _ = synthetic(["a.py"], {"a.py": {"role": "library", "owner": ""}})
    assert any(e.startswith("NO_OWNER a.py") for e in errors), errors


def test_a_cron_entry_without_a_job_id_is_an_error(synthetic):
    errors, _, _ = synthetic(["a.py"], {"a.py": {"role": "cron_entry", "owner": "x"}})
    assert any(e.startswith("NO_JOB a.py") for e in errors), errors


def test_a_cron_entry_no_longer_scheduled_is_an_error(synthetic):
    errors, _, _ = synthetic(["a.py"], {"a.py": {"role": "cron_entry", "owner": "x",
                                                 "cron_job": "j1"}})
    assert any(e.startswith("NOT_SCHEDULED a.py") for e in errors), errors


def test_a_reachable_file_needs_no_classification(synthetic, tmp_path):
    """Reachability wins: a file a job runs is in the repo by definition.

    This is also why the JOB_DRIFT branch in check() is unreachable - a file whose job
    runs it is reachable, so it never reaches the classification loop. Reported on
    TASK-44 rather than papered over with a test that cannot pass.
    """
    (tmp_path / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    errors, reachable, _ = synthetic(["a.py"], {},
                                     jobs=[{"id": "j1", "name": "n", "script": "a.py"}])
    assert reachable == {"a.py"}
    assert errors == [], errors


def test_a_stale_allowlist_entry_is_an_error(synthetic):
    errors, _, _ = synthetic([], {"gone.py": {"role": "library", "owner": "x"}})
    assert any(e.startswith("STALE_ALLOWLIST gone.py") for e in errors), errors


def test_a_job_whose_script_is_missing_is_an_error(synthetic):
    errors, _, _ = synthetic([], {}, jobs=[{"id": "j1", "name": "n", "script": "gone.py"}])
    assert any(e.startswith("MISSING_SCRIPT gone.py") for e in errors), errors


def test_reachability_follows_local_imports(tmp_path, monkeypatch):
    (tmp_path / "entry.py").write_text("import lib\n", encoding="utf-8")
    (tmp_path / "lib.py").write_text("VALUE = 1\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "tracked_files",
                        lambda root=ROOT: ["entry.py", "lib.py"])
    jobs_path = tmp_path / "jobs.json"
    jobs_path.write_text(json.dumps({"jobs": [{"id": "j1", "name": "n",
                                               "script": "entry.py"}]}), encoding="utf-8")
    errors, reachable, _ = check(root=str(tmp_path), allowlist={}, jobs_path=str(jobs_path))
    assert errors == [], errors
    assert reachable == {"entry.py", "lib.py"}


def test_the_repo_passes_its_own_boundary_check():
    """The real gate: this checkout, its allowlist and config/schedule.json."""
    errors, reachable, classified = check()
    assert errors == [], errors
    assert reachable, "no cron entry point resolved - config/schedule.json is missing"
    assert classified, "nothing classified - the allowlist did not load"


if __name__ == "__main__":
    sys.exit(main())
