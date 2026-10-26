#!/usr/bin/env python3
"""Tests for the append-only nextcloud.log sync (P-48).

Run: python3 tests/test_sync_nextcloud_log.py
No network, no docker: the runner seam is a scripted fake.
"""

import importlib.util
import json
import os
import sys
import tempfile

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = "/opt/data/nextcloud-tools"

spec = importlib.util.spec_from_file_location(
    "sync_nextcloud_log", os.path.join(TOOLS, "sync_nextcloud_log.py"))
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)

PASSED, FAILED = 0, 0


def check(label, cond, extra=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"-> PASS: {label}")
    else:
        FAILED += 1
        print(f"-> FAIL: {label} {extra}")


def make_runner(remote_size, dest_inode="inode-A", streamed=None):
    """A fake runner answering stat calls and recording streamed commands."""
    calls = []

    def runner(cmd):
        calls.append(cmd)
        if "sudo stat -c %s" in cmd:
            return 0, f"{remote_size}\n", ""
        if "docker exec" in cmd and "stat -c %i" in cmd:
            return 0, f"{dest_inode}\n", ""
        if "tail -c" in cmd or "sudo cat" in cmd:
            if streamed is not None:
                streamed.append(cmd)
            return 0, "", ""
        return 0, "", ""
    return runner, calls


def main():
    tmpdir = tempfile.mkdtemp(prefix="sync-test-")
    state = os.path.join(tmpdir, "state.json")
    try:
        # --- first run: no state -> full copy, offset anchored ---------------
        streamed = []
        runner, calls = make_runner(1000, streamed=streamed)
        rc = sync.sync(state_path=state, runner=runner)
        check("first run exits 0", rc == 0)
        check("first run streams the full log (cat)",
              any("sudo cat" in c for c in streamed), str(streamed))
        check("first run writes with tee (full copy)",
              any("tee" in c for c in streamed), str(streamed))
        st = json.load(open(state))
        check("state anchors offset at remote size", st["offset"] == 1000, str(st))
        check("state records the destination inode", st["dest_inode"] == "inode-A", str(st))

        # --- steady state: remote unchanged -> nothing streamed --------------
        streamed = []
        runner, _ = make_runner(1000, streamed=streamed)
        rc = sync.sync(state_path=state, runner=runner)
        check("unchanged log exits 0", rc == 0)
        check("unchanged log streams nothing", streamed == [], str(streamed))

        # --- growth: only the delta is streamed ------------------------------
        streamed = []
        runner, calls = make_runner(1500, streamed=streamed)
        rc = sync.sync(state_path=state, runner=runner)
        check("growth exits 0", rc == 0)
        check("growth streams tail -c +1001", any("tail -c +1001" in c for c in streamed),
              str(streamed))
        check("growth appends (cat >>), never tee",
              any("cat >>" in c for c in streamed) and not any("tee" in c for c in streamed),
              str(streamed))
        check("state advances to 1500", json.load(open(state))["offset"] == 1500)

        # --- rotation: remote shrank -> full re-copy -------------------------
        streamed = []
        runner, _ = make_runner(400, streamed=streamed)
        rc = sync.sync(state_path=state, runner=runner)
        check("rotation exits 0", rc == 0)
        check("rotation re-copies the full log",
              any("sudo cat" in c for c in streamed), str(streamed))
        check("state re-anchors at 400", json.load(open(state))["offset"] == 400)

        # --- replaced destination inode -> full re-copy ----------------------
        streamed = []
        runner, _ = make_runner(400, dest_inode="inode-B", streamed=streamed)
        rc = sync.sync(state_path=state, runner=runner)
        check("replaced destination exits 0", rc == 0)
        check("replaced destination re-copies in full",
              any("sudo cat" in c for c in streamed), str(streamed))

        # --- post-full-copy inode is re-statted (no full-copy loop) ----------
        st = json.load(open(state))
        check("state stores the post-write inode", st["dest_inode"] == "inode-B", str(st))
        streamed = []
        runner, _ = make_runner(400, dest_inode="inode-B", streamed=streamed)
        rc = sync.sync(state_path=state, runner=runner)
        check("next run after full copy streams nothing", rc == 0 and streamed == [],
              str(streamed))

        # --- remote failure -> error, offset not advanced ---------------------
        def failing_runner(cmd):
            if "sudo stat -c %s" in cmd:
                return 255, "", "ssh failed"
            return 0, "", ""
        rc = sync.sync(state_path=state, runner=failing_runner)
        check("remote failure exits 1", rc == 1)
        check("offset unchanged after failure", json.load(open(state))["offset"] == 400)
    finally:
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)

    print()
    if FAILED:
        print(f"=== {FAILED} FAILED, {PASSED} passed ===")
        return 1
    print(f"=== ALL {PASSED} SYNC TESTS PASSED ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())