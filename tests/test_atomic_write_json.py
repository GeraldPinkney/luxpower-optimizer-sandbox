#!/usr/bin/env python3
"""Tests for luxpower_common.atomic_write_json (TASK-34).

Converted to pytest (TASK-44). The assertions are unchanged; the temp dirs are
`tmp_path` and the runner is gone: `pytest tests/test_atomic_write_json.py`.
"""

import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

spec = importlib.util.spec_from_file_location("lpc", os.path.join(ROOT, "luxpower_common.py"))
lpc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lpc)


def test_write_round_trips_and_leaves_no_temp(tmp_path):
    path = str(tmp_path / "state.json")
    assert lpc.atomic_write_json(path, {"a": 1, "b": [2, 3]}) == path
    with open(path) as f:
        assert json.load(f) == {"a": 1, "b": [2, 3]}
    leftovers = [n for n in os.listdir(tmp_path) if ".tmp." in n]
    assert leftovers == [], leftovers


def test_creates_missing_parent_dirs(tmp_path):
    path = str(tmp_path / "sub" / "dir" / "plan.json")
    lpc.atomic_write_json(path, {"ok": True})
    with open(path) as f:
        assert json.load(f) == {"ok": True}


def test_overwrites_existing_file_atomically(tmp_path):
    path = str(tmp_path / "state.json")
    lpc.atomic_write_json(path, {"v": 1})
    lpc.atomic_write_json(path, {"v": 2})
    with open(path) as f:
        assert json.load(f) == {"v": 2}
    leftovers = [n for n in os.listdir(tmp_path) if ".tmp." in n]
    assert leftovers == [], leftovers


def test_failure_cleans_up_temp_file(tmp_path):
    path = str(tmp_path / "state.json")

    class Unserializable:
        pass

    raised = False
    try:
        lpc.atomic_write_json(path, {"bad": Unserializable()})
    except TypeError:
        raised = True
    assert raised, "unserializable object must raise"
    assert not os.path.exists(path), "target must not be created on failure"
    leftovers = [n for n in os.listdir(tmp_path) if ".tmp." in n]
    assert leftovers == [], leftovers
