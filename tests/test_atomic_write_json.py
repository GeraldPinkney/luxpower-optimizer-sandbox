#!/usr/bin/env python3
"""Tests for luxpower_common.atomic_write_json (TASK-34).

Converted to pytest (TASK-44). The assertions are unchanged; the temp dirs are
`tmp_path` and the runner is gone: `pytest tests/test_atomic_write_json.py`.
"""

import json
import os

from luxpower import common as lpc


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


def test_atomic_write_json_bare_filename_and_dav_traversal_rejected(tmp_path, monkeypatch):
    """#183: bare filenames must not crash makedirs('') and WebDAV rejects '..' traversal."""
    monkeypatch.chdir(tmp_path)
    lpc.atomic_write_json("bare.json", {"ok": True})
    assert json.loads((tmp_path / "bare.json").read_text(encoding="utf-8")) == {"ok": True}

    env_file = tmp_path / ".nextcloud_dav.env"
    env_file.write_text(
        "NEXTCLOUD_USER=u\nNEXTCLOUD_APP_PASSWORD=p\nNEXTCLOUD_WEBDAV_URL=https://nc.invalid/remote.php/dav/files/u\n",
        encoding="utf-8",
    )
    assert lpc.publish_nextcloud_file("hi", "../escape.txt", dav_env_file=str(env_file)) is False
