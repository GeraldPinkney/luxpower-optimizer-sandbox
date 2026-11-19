"""P-58: an empty LuxPower read must never become a Home Assistant state change.

The portal answers HTTP 200 with `success: true` and a zeroed body when its data
plane drops a request. That was published as SoC 0 % / 0.0 V for three minutes on
6 Nov 06:36, 8 Nov 02:12 and 8 Nov 14:03 - a 15:30 sample inside such a window
would score as a ~68-point SoC error and could quarantine a good day or fake a
bad one. These tests pin the guard, the hold-last-value behaviour, the
once-per-episode alert contract, the P-55 retry ladder and the stdout contract the
2-minute cron job delivers on.

Converted from the script-style runner (TASK-39). The check labels are kept
verbatim as assertion messages so a failure still reads the same.
"""
import contextlib
import io
import json
import urllib.error

import pytest

from luxpower import db as ldb
from luxpower import ha_sync as sync

pytestmark = pytest.mark.usefixtures("isolated_state")

# A real payload (portal read 9 Nov 2026 11:33, faulted battery: SoC held, no power flow).
LIVE = {
    "success": True, "soc": 68, "vBat": 522, "tBat": 0, "ppv": 379,
    "pToGrid": 0, "pToUser": 0, "consumptionPower": 0, "batPower": 0,
    "pCharge": 0, "pDisCharge": 0, "bmsCharge": False, "bmsDischarge": False,
    "maxChgCurr": 800, "statusText": "warning", "warningCode": 1, "faultCode": 0,
    "serialNum": "2232005016",
}

# The placeholder shape observed on 6 and 8 Nov: a "successful" body with no measurement.
PLACEHOLDER = {"success": True, "soc": 0, "vBat": 0, "ppv": 0, "pToGrid": 0,
               "pToUser": 0, "consumptionPower": 0, "statusText": "unknown"}


def payload(**over):
    body = dict(LIVE)
    body.update(over)
    return body


def http_error(code):
    return urllib.error.HTTPError("https://portal.test/api", code, "err", {}, None)


class Flaky:
    """Fetcher that replays a script of payloads/exceptions, then repeats the last."""

    def __init__(self, seq):
        self.seq = list(seq)
        self.calls = 0

    def __call__(self):
        item = self.seq[min(self.calls, len(self.seq) - 1)]
        self.calls += 1
        if isinstance(item, BaseException):
            raise item
        return item


@pytest.fixture
def ha_writes(monkeypatch):
    """Stub the HA side and record what would have been published."""
    written = []
    monkeypatch.setattr(sync, "get_ha_config", lambda: {"url": "http://ha.test", "token": "t"})
    monkeypatch.setattr(sync, "update_ha_sensor",
                        lambda cfg, entity, val, attrs=None: written.append((entity, val)) or True)
    return written


# --- the guard -------------------------------------------------------------

def test_payload_validation():
    ok, reason = sync.runtime_is_usable(LIVE)
    assert ok and reason == "ok", f"a real payload is usable {reason}"

    ok, reason = sync.runtime_is_usable(PLACEHOLDER)
    assert not ok and reason == "all_zero", f"the 6/8 Nov all-zero placeholder is rejected {reason}"

    ok, reason = sync.runtime_is_usable(payload(soc=0))
    assert ok, f"SoC 0 with pack voltage present is a real reading, not a placeholder {reason}"

    ok, reason = sync.runtime_is_usable({"success": False})
    assert not ok and reason == "api_failure", f"success:false is a failed read {reason}"

    ok, reason = sync.runtime_is_usable(None)
    assert not ok and reason == "no_payload", f"no body is no measurement {reason}"

    missing = {k: v for k, v in LIVE.items() if k != "soc"}
    ok, reason = sync.runtime_is_usable(missing)
    assert not ok and reason == "missing:soc", f"a partial body is rejected by name {reason}"

    partial = {k: v for k, v in LIVE.items() if k != "consumptionPower"}
    ok, reason = sync.runtime_is_usable(partial)
    assert not ok and "consumptionPower" in reason, f"any published field missing rejects the read {reason}"

    ok, reason = sync.runtime_is_usable(payload(soc="abc"))
    assert not ok and reason == "unparseable", f"non-numeric SoC is rejected {reason}"

    ok, reason = sync.runtime_is_usable(payload(soc=101))
    assert not ok and reason == "soc_out_of_range", f"out-of-range SoC is rejected {reason}"


# --- the counter and the alert contract ------------------------------------

def test_state_machine():
    state, event = sync.next_state({}, False, "all_zero", "t1")
    assert event is None and state["consecutive_rejections"] == 1, "first rejection is silent"
    state, event = sync.next_state(state, False, "all_zero", "t2")
    assert event is None and state["consecutive_rejections"] == 2, "second rejection is still silent"
    state, event = sync.next_state(state, False, "all_zero", "t3")
    assert event == ("alert", 3), f"third consecutive rejection raises one alert {event}"
    state, event = sync.next_state(state, False, "all_zero", "t4")
    assert event is None, f"a continuing outage does not re-alert {event}"
    state, event = sync.next_state(state, True, "ok", "t5", soc=68)
    assert event == ("recovered", 4), f"recovery is announced once {event}"
    assert state["consecutive_rejections"] == 0 and state["alert_sent"] is False, \
        "the counter and alert flag reset on recovery"
    state, event = sync.next_state(state, True, "ok", "t6", soc=68)
    assert event is None, f"a second good read says nothing {event}"

    state, event = sync.next_state({}, False, "all_zero", "t1")
    state, event = sync.next_state(state, True, "ok", "t2", soc=68)
    assert event is None, f"a one-read transient never notifies {event}"


# --- end to end: nothing is written to HA on a rejected read ---------------

def test_rejected_read_writes_nothing(ha_writes):
    # TASK-55: the sync state lives in the store, so there is no state file to read
    # back - the streak is asserted through the same reader the cron job uses.
    results = [sync.sync_luxpower(fetch=lambda: PLACEHOLDER, now=None)
               for _ in range(3)]
    assert all(r[0] is True for r in results) and ha_writes == [], \
        f"rejected reads report success without writing sensors results={results} written={ha_writes}"
    assert results[2][1] == ("alert", 3), f"the alert fires on the third rejected read {results[2]}"
    stored = ldb.sync_state()
    assert stored["consecutive_rejections"] == 3 and stored["last_reason"] == "all_zero", \
        f"the store records the streak and the reason {json.dumps(stored)}"

    ok, event, _state = sync.sync_luxpower(fetch=lambda: LIVE)
    assert ok and len(ha_writes) == 8, f"a real read resumes publishing all eight sensors ok={ok} written={ha_writes}"
    assert event == ("recovered", 3), f"and announces the recovery {event}"
    stored = ldb.sync_state()
    assert stored["consecutive_rejections"] == 0 and stored["last_good_soc"] == 68, \
        f"the store keeps the last good SoC {json.dumps(stored)}"


# --- P-55: bounded retry for transient portal failures ---------------------

def test_retry_ladder():
    sleeps = []
    f = Flaky([LIVE])
    got, used = sync.fetch_with_retry(f, sleep=sleeps.append)
    assert used == 1 and got is LIVE and sleeps == [], \
        f"a healthy portal is read once with no sleep used={used} sleeps={sleeps}"

    sleeps = []
    f = Flaky([http_error(502), LIVE])
    got, used = sync.fetch_with_retry(f, sleep=sleeps.append)
    assert used == 2 and got is LIVE and sleeps == [0.5], \
        f"one 502 is retried inside the same tick used={used} sleeps={sleeps}"

    sleeps = []
    f = Flaky([http_error(502)])
    try:
        sync.fetch_with_retry(f, sleep=sleeps.append)
        raised = None
    except sync.FetchFailed as exc:
        raised = exc
    assert raised is not None and raised.attempts == 3 and raised.reason == "transport:HTTP 502", \
        f"three consecutive 502s exhaust the ladder with a named reason {raised and (raised.reason, raised.attempts)}"
    assert sleeps == [0.5, 1.5], f"backoff is bounded (0.5s then 1.5s) {sleeps}"

    sleeps = []
    f = Flaky([http_error(401)])
    try:
        sync.fetch_with_retry(f, sleep=sleeps.append)
        raised = None
    except sync.FetchFailed as exc:
        raised = exc
    assert raised is not None and raised.attempts == 1 and sleeps == [], \
        f"a credential error is not retried {raised and raised.attempts} sleeps={sleeps}"

    clock = {"now": 0.0}

    def slow_clock():
        clock["now"] += 40.0
        return clock["now"]

    sleeps = []
    f = Flaky([http_error(503)])
    try:
        sync.fetch_with_retry(f, sleep=sleeps.append, monotonic=slow_clock)
        raised = None
    except sync.FetchFailed as exc:
        raised = exc
    assert raised is not None and raised.attempts == 2, \
        f"the deadline abandons the ladder instead of overrunning the next tick {raised and raised.attempts}"


# --- a transient failure that recovers must not cost a stale tick or an alert

def test_retry_recovery(ha_writes):
    ok, event, state = sync.sync_luxpower(fetch=Flaky([http_error(502), LIVE]))
    assert ok and len(ha_writes) == 8 and event is None, \
        f"a 502 that clears on retry still publishes all eight sensors ok={ok} written={len(ha_writes)} event={event}"
    assert state["consecutive_rejections"] == 0 and state["last_attempts"] == 2, \
        f"a recovered attempt is not counted as a rejected read {json.dumps(state)}"

    ha_writes.clear()
    results = [sync.sync_luxpower(fetch=Flaky([http_error(502)]))
               for _ in range(3)]
    assert ha_writes == [] and all(r[0] is True for r in results), \
        f"a sustained outage writes nothing for three cycles written={ha_writes}"
    assert results[2][1] == ("alert", 3) and results[2][2]["last_reason"] == "transport:HTTP 502", \
        f"the alert names the transport reason {results[2][1]} {results[2][2].get('last_reason')}"
    assert "transport:HTTP 502" in sync.format_event(results[2][1], results[2][2]), \
        f"the alert line carries that reason {sync.format_event(results[2][1], results[2][2])}"

    ok, event, state = sync.sync_luxpower(fetch=lambda: LIVE)
    assert ok and event == ("recovered", 3) and state["consecutive_rejections"] == 0, \
        f"the portal coming back clears the streak and announces recovery {event} {state.get('consecutive_rejections')}"


# --- the stdout contract the cron job delivers on --------------------------

def test_stdout_contract(ha_writes, capsys, tmp_path, monkeypatch):
    # run_cli() takes no state path, so it resolves sync.STATE_FILE at call time; point
    # that at tmp_path or the case writes .luxpower_sync_state.json into the repo root
    monkeypatch.setattr(sync, "STATE_FILE", str(tmp_path / "state.json"))
    rc_ok = sync.run_cli(fetch=lambda: LIVE)
    out = capsys.readouterr()
    assert rc_ok == 0 and out.out == "", \
        f"a good read exits 0 and prints nothing (2-min job with delivery on) rc={rc_ok} out={out.out!r}"

    for _ in range(3):
        rc_rej = sync.run_cli(fetch=lambda: PLACEHOLDER)
    out = capsys.readouterr()
    assert rc_rej == 0 and out.out.count("⚠️") == 1, \
        f"rejected reads still exit 0 and stay silent until the threshold rc={rc_rej} out={out.out!r}"

    rc_recover = sync.run_cli(fetch=lambda: LIVE)
    out = capsys.readouterr()
    assert rc_recover == 0 and "✅" in out.out and out.out.count("\n") == 1, \
        f"the recovery is the only other line printed rc={rc_recover} out={out.out!r}"


# --- a hard failure still fails loudly -------------------------------------

def test_missing_token_is_a_hard_failure(monkeypatch, capsys):
    monkeypatch.setattr(sync, "get_ha_config", lambda **kwargs: {"url": "http://ha.test", "token": ""})
    ok, _event, _state = sync.sync_luxpower(fetch=lambda: LIVE)
    assert ok is False, "a missing HA token is a hard failure, not a silent hold"


def test_get_ha_config_accepts_explicit_env_file(tmp_path, monkeypatch):
    explicit = tmp_path / "explicit.env"
    explicit.write_text("HA_URL=http://explicit.local\nHA_TOKEN=tok-123\n")
    monkeypatch.setenv("HA_ENV_FILE", str(tmp_path / "other.env"))
    cfg = sync.get_ha_config(ha_env_file=str(explicit))
    assert cfg == {"url": "http://explicit.local", "token": "tok-123"}


# --- TASK-95: BMS link decode, comms sensor, estimate attr, soc_history -----

@pytest.mark.parametrize("raw,expected", [
    ({"warningCode": 1}, ("failed", "battery communication failure (W000)")),
    ({"warningCode": 0}, ("ok", "")),
    ({"warningCode": 2}, ("ok", "")),
    ({"warningCode": 3}, ("failed", "battery communication failure (W000)")),
    ({}, ("unknown", "")),
    ({"warningCode": "1"}, ("failed", "battery communication failure (W000)")),
    ({"warningCode": None}, ("unknown", "")),
    ({"warningCode": "abc"}, ("unknown", "")),
])
def test_bms_link_decode(raw, expected):
    assert sync._bms_link(raw) == expected


@pytest.mark.parametrize("over,expected_state,expected_estimate,expected_meaning", [
    ({"warningCode": 1, "batteryColor": "red"}, "failed", True, "battery communication failure (W000)"),
    ({"warningCode": 0, "batteryColor": "green"}, "ok", False, ""),
    ({}, "unknown", False, ""),
])
def test_bms_sensors_and_estimate_attribute(monkeypatch, over, expected_state, expected_estimate, expected_meaning):
    published = {}
    monkeypatch.setattr(sync, "get_ha_config", lambda: {"url": "http://ha.test", "token": "t"})
    monkeypatch.setattr(
        sync,
        "update_ha_sensor",
        lambda cfg, entity, val, attrs=None: published.__setitem__(entity, (val, attrs)) or True,
    )
    body = {k: v for k, v in LIVE.items() if k != "warningCode"}
    body.update(over)
    ok, _event, _state = sync.sync_luxpower(fetch=lambda: body)
    assert ok is True
    assert len(published) == 8

    soc_val, soc_attrs = published["sensor.luxpower_battery_soc"]
    assert soc_val == body["soc"]
    assert soc_attrs["estimate"] is expected_estimate

    comms_val, comms_attrs = published["sensor.luxpower_battery_comms"]
    assert comms_val == expected_state
    assert comms_attrs == {
        "friendly_name": "LuxPower Battery Comms",
        "icon": "mdi:battery-heart-variant",
        "warning_code": body.get("warningCode"),
        "fault_code": body.get("faultCode"),
        "battery_color": body.get("batteryColor"),
        "status_text": body.get("statusText"),
        "warning_meaning": expected_meaning,
    }

    inv_val, inv_attrs = published["sensor.luxpower_inverter_status"]
    assert inv_val == body["statusText"]
    assert set(inv_attrs.keys()) == {
        "friendly_name", "icon", "fault_code", "warning_code", "fw_code", "serial_num"
    }


def test_soc_history_row_builder():
    import datetime
    import re

    now = datetime.datetime(2026, 11, 19, 1, 30, tzinfo=datetime.timezone.utc)
    failed_row = sync._soc_history_row(payload(soc=20, warningCode=1), now=now)
    assert failed_row["is_held"] == 1
    assert failed_row["data_quality"] == "BMS_DOWN"
    assert failed_row["operating_day"] == "2026-11-18"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", failed_row["operating_day"])
    assert failed_row["timestamp"] == "2026-11-19T01:30:00+00:00"
    assert failed_row["sample_source"] == "ha_sync"
    assert failed_row["inverter_sn"] == sync.INVERTER_SN
    assert failed_row["physical_soc"] == 20.0
    assert failed_row["virtual_soc"] is None
    assert failed_row["drift_pct"] is None
    assert failed_row["calibration_triggered"] is None
    assert failed_row["fresh_seconds"] is None

    ok_row = sync._soc_history_row(payload(soc=55, warningCode=0), now=now)
    assert ok_row["is_held"] == 0
    assert ok_row["data_quality"] == "OK"

    unknown_body = {k: v for k, v in LIVE.items() if k != "warningCode"}
    unknown_row = sync._soc_history_row(unknown_body, now=now)
    assert unknown_row["is_held"] is None
    assert unknown_row["data_quality"] == "UNKNOWN"


def test_sync_writes_soc_history_row_to_temp_db(ha_writes, monkeypatch):
    import datetime
    import os

    now = datetime.datetime(2026, 11, 19, 12, 0, tzinfo=datetime.timezone.utc)
    ok, _event, _state = sync.sync_luxpower(
        fetch=lambda: payload(soc=20, warningCode=1, batteryColor="red"),
        now=now,
    )
    assert ok is True
    assert len(ha_writes) == 8

    con = ldb.connect(os.environ["LUXPOWER_DB"])
    try:
        rows = con.execute(
            "select timestamp, sample_source, operating_day, inverter_sn, bank_epoch, "
            "physical_soc, virtual_soc, drift_pct, calibration_triggered, is_held, "
            "fresh_seconds, data_quality from soc_history"
        ).fetchall()
    finally:
        con.close()
    assert rows == [(
        "2026-11-19T12:00:00+00:00",
        "ha_sync",
        "2026-11-19",
        sync.INVERTER_SN,
        "unassigned",
        20.0,
        None,
        None,
        None,
        1,
        None,
        "BMS_DOWN",
    )]


def test_sync_broken_db_logs_warning_without_raising(ha_writes, monkeypatch, capsys, tmp_path):
    import os

    orig_save = sync.save_state

    def save_then_break_db(state):
        orig_save(state)
        monkeypatch.setenv("LUXPOWER_DB", str(tmp_path / "missing-dir" / "broken.db"))

    monkeypatch.setattr(sync, "save_state", save_then_break_db)
    ok, event, _state = sync.sync_luxpower(fetch=lambda: payload(soc=20, warningCode=1))
    captured = capsys.readouterr()
    assert ok is True and event is None
    assert len(ha_writes) == 8
    assert "soc_history write failed" in captured.err

    log_file = os.environ["LUXPOWER_LOG"]
    with open(log_file, encoding="utf-8") as fh:
        events = [json.loads(line) for line in fh if line.strip()]
    assert any(
        e.get("event") == "soc_history_write_failed" and e.get("level") == "WARNING"
        for e in events
    ), events
