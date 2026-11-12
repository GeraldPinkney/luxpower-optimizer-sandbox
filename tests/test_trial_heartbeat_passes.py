"""Trial heartbeat: the operating-day pass_missing lifecycle.

Pins the defect class live evidence found on 10 Nov: a 00:05 run announced
"recovered - pass_missing" while 9 Nov's Pass 2 row was still absent, stayed
"recovered" through the 02:00 rollover, and only re-alerted at 04:09 when the next
pass fell due. Three causes, all pinned here: the due-time compare used the wall
clock instead of the checked day's schedule, the 02:00 day switch dropped the
previous day's unresolved miss, and a carried miss that aged out was announced as
"recovered" although its row had never been written.

Split by concern from the single legacy suite (TASK-40); labels are byte-identical.
Each case replays the short run sequence it needs through the helpers below, because
the original scenarios were a chain where 8c consumed the state file 8b wrote.
"""
import pytest

import luxpower_db as ldb
import luxpower_trial_heartbeat as hb
from heartbeat_harness import (DAY, DAY1, DAY2, HEALTHY_JOBS, at, both, evening,
                               morning)

pytestmark = pytest.mark.usefixtures("isolated_state")


def seed_history(rows):
    """Seed the store the heartbeat reads (TASK-54: the CSV is a frozen archive).

    The harness's `write_history` still writes the flat CSV, which nothing reads any
    more, so a case that seeded through it would be asserting against an empty store.
    """
    for row in rows:
        ldb.write("history", row)


def persist(h, state):
    """Replace the stored heartbeat state, as the state file used to be replaced.

    `save_state` upserts key by key and never deletes, so a key the run dropped (a
    recovered condition, a closed miss) would survive in the store and be replayed by
    the next run. The state file was a whole-file replace; this keeps that semantic.
    """
    h.reset_state()
    hb.save_state(state)


def miss_msgs(conds):
    return [m for k, msgs in conds if k == "pass_missing" for m in msgs]


# --- replaying the live 10 Nov sequence, one step at a time ----------------------
# Each helper leaves the state file exactly as the previous step's run would have.

def through_evening_miss(h):
    """8a: `day`'s Pass 2 is missing and the alert has been delivered."""
    h.write_jobs(HEALTHY_JOBS)
    seed_history(morning())
    _, _, state = h.run(at(DAY, 17, 30))
    persist(h, state)


def through_midnight(h):
    """8b: the 00:05 run, still on `day`'s operating day."""
    through_evening_miss(h)
    _, _, state = h.run(at(DAY1, 0, 5))
    persist(h, state)


def through_rollover(h):
    """8c: the 02:05 run, after the operating day rolled over to DAY1."""
    through_midnight(h)
    _, _, state = h.run(at(DAY1, 2, 5))
    persist(h, state)


def through_waking_morning(h):
    """8d: DAY1's Pass 1 row exists, `day`'s Pass 2 row still does not."""
    through_rollover(h)
    seed_history(morning() + morning(DAY1))
    _, _, state = h.run(at(DAY1, 4, 5))
    persist(h, state)


def through_quiet_second_day(h):
    """8e: 48h on and the trial is still logging nothing - no message a day."""
    through_waking_morning(h)
    seed_history(morning() + both(DAY1))
    _, _, state = h.run(at(DAY2, 2, 5))
    persist(h, state)


# --- A. the live 10 Nov sequence -------------------------------------------------

def test_an_evening_miss_alerts_on_the_operating_day(heartbeat):
    heartbeat.write_jobs(HEALTHY_JOBS)
    seed_history(morning())          # Pass 2 of `day` missing
    _, conds, state = heartbeat.run(at(DAY, 17, 30))
    assert any(k == "pass_missing" for k, _ in conds), \
        "8a an evening miss alerts on the operating day"
    assert any("PASS_2_EVENING" in m and str(DAY) in m for m in miss_msgs(conds)), \
        "8a the alert names the missing pass and day"
    persist(heartbeat, state)


def test_midnight_does_not_announce_a_recovery(heartbeat):
    through_evening_miss(heartbeat)
    lines, conds, _ = heartbeat.run(at(DAY1, 0, 5))          # 00:05
    assert not any("recovered - pass_missing" in l for l in lines), \
        "8b 00:05 does not announce a recovery while the row is missing"
    assert any("PASS_2_EVENING" in m and str(DAY) in m for m in miss_msgs(conds)), \
        "8b 00:05 still sees the missing evening pass"
    assert lines == [], "8b 00:05 is silent, the alert having already been delivered"


def test_the_rollover_does_not_clear_the_previous_days_miss(heartbeat):
    through_midnight(heartbeat)
    lines, conds, _ = heartbeat.run(at(DAY1, 2, 5))          # 02:05, after rollover
    assert (any(k == "pass_missing" for k, _ in conds)
            and not any("recovered - pass_missing" in l for l in lines)), \
        "8c the 02:00 rollover does not clear the previous day's miss"
    assert any(str(DAY) in m and "PASS_2_EVENING" in m for m in miss_msgs(conds)), \
        "8c the carried miss still names the previous operating day"


def test_todays_morning_pass_does_not_clear_yesterdays_miss(heartbeat):
    through_rollover(heartbeat)
    seed_history(morning() + morning(DAY1))
    _, conds, _ = heartbeat.run(at(DAY1, 4, 5))   # today's Pass 1 exists
    assert any(k == "pass_missing" for k, _ in conds), \
        "8d today's morning pass does not clear yesterday's missing evening pass"
    assert any(str(DAY) in m for m in miss_msgs(conds)), \
        "8d the surviving condition is about yesterday, not today"


def test_an_aged_out_miss_is_not_called_recovered(heartbeat):
    through_waking_morning(heartbeat)
    seed_history(morning() + both(DAY1))
    lines, _, state = heartbeat.run(at(DAY2, 2, 5))
    assert not any("recovered - pass_missing" in l for l in lines), \
        "8e an aged-out miss is still not called recovered"
    assert lines == [], "8e nothing is claimed while the trial is still not logging"
    assert bool(state.get("pass_missing")) or bool(state.get("pass_missing_earlier")), \
        "8e the unverified miss is still carried in state"


def test_an_aged_out_miss_is_reported_once_as_unresolved(heartbeat):
    # Rows are logging again, so the current check is clear - but the old row was
    # never written, and that is exactly what the heartbeat must say.
    through_quiet_second_day(heartbeat)
    seed_history(morning() + both(DAY1) + morning(DAY2))
    lines, _, state = heartbeat.run(at(DAY2, 4, 5))
    assert not any("recovered - pass_missing" in l for l in lines), \
        "8f an aged-out miss is never announced as recovered"
    assert any("pass_missing_unresolved" in l for l in lines), \
        "8f it is reported once as unresolved"
    assert any("PASS_2_EVENING" in l and str(DAY) in l for l in lines), \
        "8f the report names the pass and the day that were never logged"
    assert any("current" in l and ("not verified" in l or "unverified" in l)
               for l in lines), \
        "8f the report says the current check is clear but the row is unverified"
    assert not any(k.startswith("pass_missing") for k in state), \
        "8f closing the alert drops every pass_missing state key"
    persist(heartbeat, state)
    lines_again, _, _ = heartbeat.run(at(DAY2, 4, 5))
    assert lines_again == [], "8f the unresolved report is not repeated"


# --- B. a row that really appears is a genuine recovery --------------------------

def test_a_miss_alerts_even_when_later_rows_exist(heartbeat):
    seed_history(morning() + both(DAY1) + morning(DAY2))
    _, conds, state = heartbeat.run(at(DAY, 17, 30))
    assert any(k == "pass_missing" for k, _ in conds), \
        "8g a miss alerts even when later rows exist"
    persist(heartbeat, state)


def test_a_row_that_really_appears_is_announced_as_recovered(heartbeat):
    seed_history(morning() + both(DAY1) + morning(DAY2))
    _, _, state = heartbeat.run(at(DAY, 17, 30))
    persist(heartbeat, state)
    seed_history([morning()[0], evening()] + both(DAY1) + morning(DAY2))
    lines, _, recovered = heartbeat.run(at(DAY1, 4, 5))
    assert any("recovered - pass_missing" in l for l in lines), \
        "8h a row that really appears is announced as recovered"
    assert not any(k.startswith("pass_missing") for k in recovered), \
        "8h the recovery clears the alert state"


# --- C. a healthy following day does not clear a historical miss ------------------

def test_a_healthy_following_day_does_not_clear_a_historical_miss(heartbeat):
    seed_history(morning())
    _, _, state = heartbeat.run(at(DAY, 17, 30))
    persist(heartbeat, state)
    # the following day logs both its passes; `day`'s evening row is still absent
    seed_history(morning() + both(DAY1))
    lines, conds, state2 = heartbeat.run(at(DAY1, 17, 30))
    assert not any("recovered - pass_missing" in l for l in lines), \
        "8i a healthy following day does not announce a recovery"
    assert any(k == "pass_missing" for k, _ in conds), \
        "8i the historical miss is still reported as open"
    assert lines == [], "8i the alert stays silent, having already been delivered"
    assert str(DAY) in (state2.get("pass_missing_rows") or {}), \
        "8i state still tracks the dated miss"


# --- D. a continuous outage is one message, not one per day ----------------------

def test_a_continuous_outage_is_one_message(heartbeat):
    heartbeat.write_jobs(HEALTHY_JOBS)
    seed_history(morning())
    msgs = []
    for when in (at(DAY, 17, 30), at(DAY1, 18, 0), at(DAY2, 18, 0)):
        lines, _, state = heartbeat.run(when)
        persist(heartbeat, state)
        msgs.extend(lines)
    assert sum(1 for m in msgs if m.startswith("TRIAL HEARTBEAT")) == 1, \
        "8j a continuous outage is one message, not one per day"
    assert not any("recovered - pass_missing" in m for m in msgs), \
        "8j no recovery is claimed at any point in the outage"


# --- F. legacy state: bare string timestamps only --------------------------------

def test_a_legacy_string_timestamp_alert_is_upgraded_not_replayed(heartbeat):
    seed_history(morning() + both(DAY1))
    heartbeat.write_state({"jobs_paused": "2026-10-18T09:00:00",
                           "pass_missing": f"{DAY}T18:05:13"})
    lines, _, state = heartbeat.run(at(DAY1, 2, 5))
    assert not any("TRIAL HEARTBEAT [pass_missing]" in l for l in lines), \
        "8l a legacy string-timestamp alert is not replayed"
    assert str(DAY) in (state.get("pass_missing_rows") or {}), \
        "8l the legacy alert is upgraded to a dated miss"
    persist(heartbeat, state)
    lines2, _, _ = heartbeat.run(at(DAY1, 18, 0))
    assert not any("recovered - pass_missing" in l for l in lines2), \
        "8l the upgraded miss is still never called recovered"


def test_a_legacy_alert_whose_row_exists_is_a_real_recovery(heartbeat):
    seed_history([morning()[0], evening()] + both(DAY1))
    heartbeat.write_state({"pass_missing": f"{DAY}T18:05:13"})
    lines, _, _ = heartbeat.run(at(DAY1, 2, 5))
    assert any("recovered - pass_missing" in l for l in lines), \
        "8m a legacy alert whose row exists now is a real recovery"


def test_an_unreadable_legacy_alert_is_reported_unresolved(heartbeat):
    seed_history(both() + both(DAY1))
    heartbeat.write_state({"pass_missing": "not-a-timestamp"})
    lines, _, _ = heartbeat.run(at(DAY1, 4, 5))
    assert (not any("recovered - pass_missing" in l for l in lines)
            and any("pass_missing_unresolved" in l for l in lines)), \
        "8n an unreadable legacy alert is reported unresolved, not recovered"


# --- G. an unreadable history file is not evidence of recovery -------------------

def test_an_unreadable_history_file_is_not_a_recovery(heartbeat):
    seed_history(morning())
    _, _, state = heartbeat.run(at(DAY, 17, 30))
    persist(heartbeat, state)
    # TASK-55: there is no history file to remove. The equivalent is a store whose
    # history view is gone: the read fails, and a failed read is not evidence.
    con = ldb.connect(heartbeat.db)
    con.execute("drop view v_optimizer_history_csv")
    con.commit()
    con.close()
    lines, conds, state2 = heartbeat.run(at(DAY1, 4, 5))
    assert any(k == "history_unreadable" for k, _ in conds), \
        "8o an unreadable history file alerts"
    assert not any("recovered - pass_missing" in l for l in lines), \
        "8o an unreadable history file is not a pass_missing recovery"
    assert bool(state2.get("pass_missing")) or bool(state2.get("pass_missing_earlier")), \
        "8o the open alert survives an unreadable history file"
