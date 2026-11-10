#!/usr/bin/env python3
"""Tests for the portal read and mute contract of luxpower_watch.

The watchdog is the single portal read (its portal_active_events() is what the
trial heartbeat derives the known-fault window from), so its "active" definition
and its stdout contract are pinned here.

Run: python3 tests/test_luxpower_watch.py
"""

import contextlib
import io
import json
import os
import sys
import tempfile

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS)
import luxpower_watch as w  # noqa: E402

PASSED, FAILED = 0, 0


def check(label, cond, extra=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"-> PASS: {label}")
    else:
        FAILED += 1
        print(f"-> FAIL: {label} {extra}")


def raw_events():
    return [
        {"event": "W000", "eventText": "Communication failure with battery",
         "status": "OPEN", "renormalTime": "", "startTime": "2026-11-01 13:18:23",
         "eventTypeText": "Notice", "plantName": "Home", "serialNum": "2232005016"},
        {"event": "W004", "eventText": "Mains failure", "status": "CLOSE",
         "renormalTime": "2026-11-01 13:14:00", "startTime": "2026-11-01 13:13:00",
         "eventTypeText": "Fault", "plantName": "Home", "serialNum": "2232005016"},
        {"event": "W005", "eventText": "Grid lost", "status": "", "renormalTime": "",
         "startTime": "2026-11-09 02:00:00", "eventTypeText": "Fault",
         "plantName": "Home", "serialNum": "2232005016"},
    ]


def run_main(events=None, raises=False):
    """Run main() with a stubbed portal read; returns (stdout, rc)."""
    original = w.portal_active_events

    def fake(*_a, **_kw):
        if raises:
            raise RuntimeError("portal unreachable")
        return w.active_events(events if events is not None else raw_events())

    w.portal_active_events = fake
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = w.main()
    finally:
        w.portal_active_events = original
    return buf.getvalue(), rc


def main():
    tmpdir = tempfile.mkdtemp(prefix="watch-smoke-")
    mute_path = os.path.join(tmpdir, ".luxpower_alert_mute.json")
    original_mute = w.MUTE_FILE
    w.MUTE_FILE = mute_path
    try:
        def write_mutes(keys):
            with open(mute_path, "w") as f:
                json.dump({"muted": [{"key": k, "muted_at": "2026-11-10T12:00:00+00:00"}
                                     for k in keys]}, f)

        def read_mutes():
            with open(mute_path) as f:
                return [m["key"] for m in json.load(f)["muted"]]

        # --- what counts as active ---------------------------------------------
        active = w.active_events(raw_events())
        keys = [e["key"] for e in active]
        check("an OPEN event is active", "W000|Communication failure with battery" in keys, str(keys))
        check("a CLOSE event is not active", "W004|Mains failure" not in keys, str(keys))
        check("an empty renormalTime is active even without status",
              "W005|Grid lost" in keys, str(keys))
        check("the event key is code|text", keys == ["W000|Communication failure with battery",
                                                    "W005|Grid lost"], str(keys))

        # --- the shared read ----------------------------------------------------
        got = w.portal_active_events(fetch=lambda: raw_events())
        check("portal_active_events uses the injected fetch", [e["key"] for e in got] == keys,
              str(got))

        # --- stdout contract ----------------------------------------------------
        write_mutes([])
        out, rc = run_main()
        check("an unmuted active event is reported", "W000" in out and "⚠️" in out, out)
        check("the run exits 0", rc == 0, f"rc={rc}")
        check("the alert names the device and the start",
              "2232005016" in out and "2026-11-01 13:18:23" in out, out)

        write_mutes(["W000|Communication failure with battery"])
        out, rc = run_main()
        check("a muted event is dropped from the report", "W000" not in out, out)
        check("muting one event does not silence another", "W005" in out, out)

        write_mutes(["W000|Communication failure with battery", "W005|Grid lost"])
        out, rc = run_main()
        check("two muted events are both silent", out == "", out)
        check("the mute file is not rewritten while events stay active",
              read_mutes() == ["W000|Communication failure with battery", "W005|Grid lost"],
              str(read_mutes()))

        write_mutes(["W004|Mains failure"])
        out, rc = run_main()
        check("a mute whose event has cleared is announced once",
              out.count("event recovered") == 1, out)
        check("the recovery line carries the mute timestamp", "2026-11-10T12:00:00" in out, out)
        check("the cleared mute is dropped from the file", read_mutes() == [], str(read_mutes()))
        out2, _ = run_main()
        check("the recovery notice does not repeat", "event recovered" not in out2, out2)
        check("the still-active events are reported in that same run", "W000" in out, out)

        out, rc = run_main(raises=True)
        check("a failed read prints CHECK_FAILED", out.startswith("CHECK_FAILED"), out)
        check("a failed read exits 1", rc == 1, f"rc={rc}")
    finally:
        w.MUTE_FILE = original_mute
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)

    print()
    if FAILED:
        print(f"=== {FAILED} FAILED, {PASSED} passed ===")
        return 1
    print(f"=== ALL {PASSED} WATCH TESTS PASSED ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
