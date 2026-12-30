"""Tests for the portal read and mute contract of luxpower_watch.

The watchdog is the single portal read (its portal_active_events() is what the
trial heartbeat derives the known-fault window from), so its "active" definition
and its stdout contract are pinned here.

Converted from the script-style runner (TASK-40). The check labels are kept
verbatim as assertion messages so a failure still reads the same. Two hermeticity
changes: the mute list lives in the isolated store instead of a module constant
pointing at the deployment tree (TASK-55: there is no mute file), and the portal
login is stubbed - test_portal_credentials owns the credential path, and exercising
stdout must not need a real login.
"""

import pytest

from luxpower import db as ldb
from luxpower import watch as w

W000_KEY = "W000|Communication failure with battery"
W005_KEY = "W005|Grid lost"


def raw_events():
    return [
        {
            "event": "W000",
            "eventText": "Communication failure with battery",
            "status": "OPEN",
            "renormalTime": "",
            "startTime": "2026-11-01 13:18:23",
            "eventTypeText": "Notice",
            "plantName": "Home",
            "serialNum": "2232005016",
        },
        {
            "event": "W004",
            "eventText": "Mains failure",
            "status": "CLOSE",
            "renormalTime": "2026-11-01 13:14:00",
            "startTime": "2026-11-01 13:13:00",
            "eventTypeText": "Fault",
            "plantName": "Home",
            "serialNum": "2232005016",
        },
        {
            "event": "W005",
            "eventText": "Grid lost",
            "status": "",
            "renormalTime": "",
            "startTime": "2026-11-09 02:00:00",
            "eventTypeText": "Fault",
            "plantName": "Home",
            "serialNum": "2232005016",
        },
    ]


pytestmark = pytest.mark.usefixtures("isolated_state")


@pytest.fixture
def mutes():
    """The mute list the watchdog reads, in the isolated store (TASK-55)."""

    class Mutes:
        @staticmethod
        def write(keys, muted_at="2026-11-10T12:00:00+00:00"):
            ldb.write("mute", [{"key": k, "muted_at": muted_at} for k in keys])

        @staticmethod
        def read():
            return [m["key"] for m in ldb.mutes()]

    Mutes.write([])
    return Mutes


@pytest.fixture
def run_main(monkeypatch):
    """Run main() with a stubbed portal read; returns the exit code."""

    def _run(events=None, raises=False):
        def fake(*_a, **_kw):
            if raises:
                raise RuntimeError("portal unreachable")
            return w.active_events(events if events is not None else raw_events())

        monkeypatch.setattr(w, "portal_active_events", fake)
        monkeypatch.setattr(w, "portal_credentials", lambda: ("user", "pass"))
        return w.main()

    return _run


def captured(run_main, capsys, **kwargs):
    """(stdout, rc) for one stubbed run - replaces redirect_stdout in the original."""
    rc = run_main(**kwargs)
    return capsys.readouterr().out, rc


# --- what counts as active -------------------------------------------------------


def test_an_open_event_is_active():
    keys = [e["key"] for e in w.active_events(raw_events())]
    assert W000_KEY in keys, "an OPEN event is active"


def test_a_close_event_is_not_active():
    keys = [e["key"] for e in w.active_events(raw_events())]
    assert "W004|Mains failure" not in keys, "a CLOSE event is not active"


def test_an_empty_renormal_time_is_active_even_without_status():
    keys = [e["key"] for e in w.active_events(raw_events())]
    assert W005_KEY in keys, "an empty renormalTime is active even without status"


def test_the_event_key_is_code_text():
    keys = [e["key"] for e in w.active_events(raw_events())]
    assert keys == [W000_KEY, W005_KEY], "the event key is code|text"


# --- the shared read -------------------------------------------------------------


def test_portal_active_events_uses_the_injected_fetch():
    got = w.portal_active_events(fetch=lambda: raw_events())
    assert [e["key"] for e in got] == [W000_KEY, W005_KEY], "portal_active_events uses the injected fetch"


# --- stdout contract -------------------------------------------------------------


def test_an_unmuted_active_event_is_reported(mutes, run_main, capsys):
    out, rc = captured(run_main, capsys)
    assert "W000" in out and "⚠️" in out, "an unmuted active event is reported"
    assert rc == 0, "the run exits 0"
    assert "2232005016" in out and "2026-11-01 13:18:23" in out, "the alert names the device and the start"


def test_a_muted_event_is_dropped_from_the_report(mutes, run_main, capsys):
    mutes.write([W000_KEY])
    out, _ = captured(run_main, capsys)
    assert "W000" not in out, "a muted event is dropped from the report"
    assert "W005" in out, "muting one event does not silence another"


def test_two_muted_events_are_both_silent(mutes, run_main, capsys):
    mutes.write([W000_KEY, W005_KEY])
    out, _ = captured(run_main, capsys)
    assert out == "", "two muted events are both silent"
    assert mutes.read() == [W000_KEY, W005_KEY], "the mute list is not rewritten while events stay active"


def test_a_mute_whose_event_cleared_is_announced_once(mutes, run_main, capsys):
    mutes.write(["W004|Mains failure"])
    out, _ = captured(run_main, capsys)
    assert out.count("event recovered") == 1, "a mute whose event has cleared is announced once"
    assert "2026-11-10T12:00:00" in out, "the recovery line carries the mute timestamp"
    assert mutes.read() == [], "the cleared mute is dropped from the store"
    assert "W000" in out, "the still-active events are reported in that same run"


def test_the_recovery_notice_does_not_repeat(mutes, run_main, capsys):
    # One run announces the cleared mute and drops it; the next run over the same
    # tree must say nothing about it. The still-active events are covered above.
    mutes.write(["W004|Mains failure"])
    captured(run_main, capsys)
    out, _ = captured(run_main, capsys)
    assert "event recovered" not in out, "the recovery notice does not repeat"


def test_a_failed_read_prints_check_failed(run_main, capsys):
    out, rc = captured(run_main, capsys, raises=True)
    assert out.startswith("CHECK_FAILED"), "a failed read prints CHECK_FAILED"
    assert rc == 1, "a failed read exits 1"


def test_portal_credentials_accepts_explicit_env_file(tmp_path, monkeypatch):
    from luxpower import watch

    explicit = tmp_path / "portal.env"
    explicit.write_text("LUX_USER=u1\nLUX_PASS=p1\n")
    monkeypatch.delenv("LUX_USER", raising=False)
    monkeypatch.delenv("LUX_PASS", raising=False)
    assert watch.portal_credentials(env_file=str(explicit)) == ("u1", "p1")
