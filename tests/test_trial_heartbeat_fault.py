"""Trial heartbeat: the derived known-fault window (P-59).

The window is the portal state, not a date: it opens while W000 is active and closes
when it is not, so an outage that outlives any particular date needs no
re-declaration. While it is open the expected-state conditions (jobs_paused,
soc_stale, pass_missing) are detected but never alerted; a surprise still is, with
the fault named as context. A portal read that cannot be verified may stand on the
last fresh observation for FAULT_STATE_HOURS, then suppression stops and the failure
is reported - silence must never rest on an unreadable portal.

Split by concern from the single legacy suite (TASK-40); labels are byte-identical.
"""
import datetime

import pytest
from heartbeat_harness import (
    DAY,
    DAY1,
    EVENING,
    HEALTHY_JOBS,
    NOON,
    PAUSED_JOBS,
    W000_START,
    at,
    both,
    broken_soc,
    fault_closed,
    fault_open,
    fault_other,
    fault_unreadable,
    morning,
    portal,
    stale_soc,
)

from luxpower import trial_heartbeat as hb

pytestmark = pytest.mark.usefixtures("isolated_state")


# --- E. a derived known-fault window suppresses the open alert -------------------

def test_an_active_known_fault_keeps_the_pass_missing_alert_quiet(heartbeat):
    heartbeat.write_jobs(HEALTHY_JOBS)
    heartbeat.write_history(morning())
    _, _, state = heartbeat.run(at(DAY, 17, 30))
    heartbeat.save_state(state)
    lines, _, after = heartbeat.run(at(DAY1, 18, 0), fault=fault_open)
    assert lines == [], "8k an active known fault keeps the pass_missing alert quiet"
    assert not any("recovered" in line for line in lines), \
        "8k no recovery is claimed while the fault is open"
    assert not any(k.startswith("pass_missing") for k in after), \
        "8k the open fault leaves no pass_missing alert history"
    assert (after.get("known_fault") or {}).get("open") is True, \
        "8k the derived window is recorded as an observation"


# --- the derivation reads the producer's real shape ------------------------------

def test_the_known_fault_is_found_in_the_producers_real_shape():
    produced = portal({"event": "W000",
                       "eventText": "Communication failure with battery",
                       "status": "OPEN", "renormalTime": "",
                       "startTime": W000_START})
    derived = hb.fault_state_from_events(produced, NOON)
    assert derived.get("open") is True, \
        "8n the known fault is found in the producer's real shape"
    assert derived.get("code") == "W000", "8n the derived fault code is W000"


def test_a_key_only_event_still_identifies_the_fault():
    derived = hb.fault_state_from_events(
        [{"key": "W000|Communication failure with battery",
          "message": "W000: Communication failure with battery",
          "start": W000_START}], NOON)
    assert derived.get("open") is True, "8n a key-only event still identifies the fault"


def test_an_unrelated_active_event_is_not_the_known_fault():
    derived = hb.fault_state_from_events(fault_other(), NOON)
    assert derived.get("open") is False, \
        "8n an unrelated active event is not the known fault"


# --- the open window: expected conditions silent, surprises not -------------------

def test_during_an_open_known_fault_the_expected_conditions_are_silent(heartbeat):
    heartbeat.write_jobs(PAUSED_JOBS)
    heartbeat.write_history(morning())
    lines, conds, state = heartbeat.run(EVENING, soc=stale_soc, fault=fault_open)
    assert lines == [], "8n during an open known fault the expected conditions are silent"
    assert {"jobs_paused", "soc_stale", "pass_missing"} <= {k for k, _ in conds}, \
        "8n the conditions were still detected, just not alerted"
    assert (state.get("known_fault") or {}).get("open") is True, \
        "8n the fault observation is cached in state"


def test_a_surprise_still_alerts_during_an_open_fault(heartbeat):
    heartbeat.write_jobs(PAUSED_JOBS)
    heartbeat.write_history(morning())
    lines, _, _ = heartbeat.run(EVENING, soc=broken_soc, fault=fault_open)
    assert any("soc_unreadable" in line for line in lines), \
        "8n a surprise still alerts during an open fault"
    assert any(f"[active fault: W000: Communication failure with battery "
               f"(since {W000_START})]" in line for line in lines), \
        "8n the alert names the active fault as context"
    assert not any("{'key'" in line or "'muted_at'" in line for line in lines), \
        "8n no dict repr leaks into the context"


def test_a_non_w000_fault_does_not_suppress_the_expected_state_alerts(heartbeat):
    # a different fault must not explain away the expected-state alerts
    heartbeat.save_state({})
    lines, _, _ = heartbeat.run(EVENING, soc=stale_soc, fault=fault_other)
    assert any("soc_stale" in line for line in lines), \
        "8n a non-W000 fault does not suppress the expected-state alerts"


def test_the_fault_clearing_is_reported_once(heartbeat):
    # the fault closing brings alerting back, once, with the evidence
    heartbeat.write_jobs(PAUSED_JOBS)
    heartbeat.write_history(morning())
    _, _, open_state = heartbeat.run(EVENING, soc=stale_soc, fault=fault_open)
    heartbeat.save_state(open_state)
    lines, _, cleared = heartbeat.run(EVENING, soc=stale_soc, fault=fault_closed)
    assert any("known fault cleared" in line for line in lines), \
        "8n the fault clearing is reported once"
    assert any(f"W000 since {W000_START}" in line for line in lines), \
        "8n the cleared notice carries the evidence"
    assert any("soc_stale" in line for line in lines), "8n suppression lifts when the fault closes"
    heartbeat.save_state(cleared)
    lines2, _, _ = heartbeat.run(EVENING, soc=stale_soc, fault=fault_closed)
    assert not any("known fault cleared" in line for line in lines2), \
        "8n the cleared notice does not repeat"
    assert lines2 == [], "8n an already-alerted condition stays silent"


# --- unreadable portal: tolerance, then fall back to alerting --------------------

def cached(observed):
    return {"known_fault": {"open": True, "code": "W000",
                            "message": "W000: Communication failure with battery",
                            "start": W000_START,
                            "observed_at": observed.isoformat()}}


def test_a_failed_read_inside_the_tolerance_keeps_the_suppression(heartbeat):
    heartbeat.write_jobs(HEALTHY_JOBS)
    heartbeat.write_history(both())
    heartbeat.save_state(cached(EVENING - datetime.timedelta(hours=1)))
    lines, conds, _ = heartbeat.run(EVENING, soc=stale_soc, fault=fault_unreadable)
    assert lines == [], "8o a failed read inside the tolerance keeps the suppression"
    assert not any(k == "fault_state_unreadable" for k, _ in conds), \
        "8o the tolerance does not invent a fault-state alert"


def test_an_unverifiable_fault_state_stops_suppressing(heartbeat):
    heartbeat.write_jobs(HEALTHY_JOBS)
    heartbeat.write_history(both())
    heartbeat.save_state(cached(EVENING - datetime.timedelta(hours=4)))
    lines, _, _ = heartbeat.run(EVENING, soc=stale_soc, fault=fault_unreadable)
    assert any("soc_stale" in line for line in lines), \
        "8o an unverifiable fault state stops suppressing"
    assert any("fault_state_unreadable" in line for line in lines), \
        "8o the unreadable fault state is reported"
    assert any("must not silence" in line for line in lines), \
        "8o the failure says suppression was not applied"


def test_a_first_failed_read_with_no_cache_does_not_suppress(heartbeat):
    heartbeat.write_jobs(HEALTHY_JOBS)
    heartbeat.write_history(both())
    lines, _, _ = heartbeat.run(EVENING, soc=stale_soc, fault=fault_unreadable)
    assert any("soc_stale" in line for line in lines), \
        "8o a first failed read with no cache does not suppress"
    assert not any("known fault cleared" in line for line in lines), \
        "8o a failed read never claims the fault cleared"
