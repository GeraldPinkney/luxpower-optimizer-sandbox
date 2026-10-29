#!/usr/bin/env python3
"""Tests for luxpower_common.atomic_write_json (TASK-34).

Run: python3 tests/test_atomic_write_json.py
"""

import importlib.util
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

spec = importlib.util.spec_from_file_location("lpc", os.path.join(ROOT, "luxpower_common.py"))
lpc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lpc)


def test_write_round_trips_and_leaves_no_temp():
    tmpdir = tempfile.mkdtemp()
    path = os.path.join(tmpdir, "state.json")
    assert lpc.atomic_write_json(path, {"a": 1, "b": [2, 3]}) == path
    with open(path) as f:
        assert json.load(f) == {"a": 1, "b": [2, 3]}
    leftovers = [n for n in os.listdir(tmpdir) if ".tmp." in n]
    assert leftovers == [], leftovers


def test_creates_missing_parent_dirs():
    tmpdir = tempfile.mkdtemp()
    path = os.path.join(tmpdir, "sub", "dir", "plan.json")
    lpc.atomic_write_json(path, {"ok": True})
    with open(path) as f:
        assert json.load(f) == {"ok": True}


def test_overwrites_existing_file_atomically():
    tmpdir = tempfile.mkdtemp()
    path = os.path.join(tmpdir, "state.json")
    lpc.atomic_write_json(path, {"v": 1})
    lpc.atomic_write_json(path, {"v": 2})
    with open(path) as f:
        assert json.load(f) == {"v": 2}
    leftovers = [n for n in os.listdir(tmpdir) if ".tmp." in n]
    assert leftovers == [], leftovers


def test_failure_cleans_up_temp_file():
    tmpdir = tempfile.mkdtemp()
    path = os.path.join(tmpdir, "state.json")

    class Unserializable:
        pass

    try:
        lpc.atomic_write_json(path, {"bad": Unserializable()})
    except TypeError:
        pass
    else:
        raise AssertionError("unserializable object must raise")
    assert not os.path.exists(path), "target must not be created on failure"
    leftovers = [n for n in os.listdir(tmpdir) if ".tmp." in n]
    assert leftovers == [], leftovers


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"ok   {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL {t.__name__}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())