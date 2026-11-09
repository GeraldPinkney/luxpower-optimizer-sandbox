#!/usr/bin/env python3
"""P-58: an empty LuxPower read must never become a Home Assistant state change.

The portal answers HTTP 200 with `success: true` and a zeroed body when its data
plane drops a request. That was published as SoC 0 % / 0.0 V for three minutes on
6 Nov 06:36, 8 Nov 02:12 and 8 Nov 14:03 - a 15:30 sample inside such a window
would score as a ~68-point SoC error and could quarantine a good day or fake a
bad one. These tests pin the guard, the hold-last-value behaviour and the
once-per-episode alert contract.

Run: /opt/hermes/.venv/bin/python3 tests/test_ha_sync_guard.py
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import urllib.error

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS)

import luxpower_ha_sync as sync  # noqa: E402

PASSED, FAILED = 0, 0


def check(label, cond, extra=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"-> PASS: {label}")
    else:
        FAILED += 1
        print(f"-> FAIL: {label} {extra}")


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


def main():
    # --- the guard ---------------------------------------------------------
    ok, reason = sync.runtime_is_usable(LIVE)
    check("a real payload is usable", ok and reason == "ok", reason)

    ok, reason = sync.runtime_is_usable(PLACEHOLDER)
    check("the 6/8 Nov all-zero placeholder is rejected", not ok and reason == "all_zero", reason)

    ok, reason = sync.runtime_is_usable(payload(soc=0))
    check("SoC 0 with pack voltage present is a real reading, not a placeholder",
          ok, reason)

    ok, reason = sync.runtime_is_usable({"success": False})
    check("success:false is a failed read", not ok and reason == "api_failure", reason)

    ok, reason = sync.runtime_is_usable(None)
    check("no body is no measurement", not ok and reason == "no_payload", reason)

    missing = {k: v for k, v in LIVE.items() if k != "soc"}
    ok, reason = sync.runtime_is_usable(missing)
    check("a partial body is rejected by name", not ok and reason == "missing:soc", reason)

    partial = {k: v for k, v in LIVE.items() if k != "consumptionPower"}
    ok, reason = sync.runtime_is_usable(partial)
    check("any published field missing rejects the read",
          not ok and "consumptionPower" in reason, reason)

    ok, reason = sync.runtime_is_usable(payload(soc="abc"))
    check("non-numeric SoC is rejected", not ok and reason == "unparseable", reason)

    ok, reason = sync.runtime_is_usable(payload(soc=101))
    check("out-of-range SoC is rejected", not ok and reason == "soc_out_of_range", reason)

    # --- the counter and the alert contract --------------------------------
    state, event = sync.next_state({}, False, "all_zero", "t1")
    check("first rejection is silent", event is None and state["consecutive_rejections"] == 1)
    state, event = sync.next_state(state, False, "all_zero", "t2")
    check("second rejection is still silent", event is None and state["consecutive_rejections"] == 2)
    state, event = sync.next_state(state, False, "all_zero", "t3")
    check("third consecutive rejection raises one alert", event == ("alert", 3), str(event))
    state, event = sync.next_state(state, False, "all_zero", "t4")
    check("a continuing outage does not re-alert", event is None, str(event))
    state, event = sync.next_state(state, True, "ok", "t5", soc=68)
    check("recovery is announced once", event == ("recovered", 4), str(event))
    check("the counter and alert flag reset on recovery",
          state["consecutive_rejections"] == 0 and state["alert_sent"] is False)
    state, event = sync.next_state(state, True, "ok", "t6", soc=68)
    check("a second good read says nothing", event is None, str(event))

    state, event = sync.next_state({}, False, "all_zero", "t1")
    state, event = sync.next_state(state, True, "ok", "t2", soc=68)
    check("a one-read transient never notifies", event is None, str(event))

    # --- end to end: nothing is written to HA on a rejected read ----------
    written = []
    with tempfile.TemporaryDirectory(prefix="p58-") as tmp:
        state_path = os.path.join(tmp, "state.json")
        orig_cfg, orig_update = sync.get_ha_config, sync.update_ha_sensor
        sync.get_ha_config = lambda: {"url": "http://ha.test", "token": "t"}
        sync.update_ha_sensor = lambda cfg, entity, val, attrs=None: written.append((entity, val)) or True
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                results = [sync.sync_luxpower(state_path=state_path, fetch=lambda: PLACEHOLDER,
                                              now=None) for _ in range(3)]
            check("rejected reads report success without writing sensors",
                  all(r[0] is True for r in results) and written == [],
                  f"results={results} written={written}")
            check("the alert fires on the third rejected read",
                  results[2][1] == ("alert", 3), str(results[2]))
            stored = json.load(open(state_path))
            check("the state file records the streak and the reason",
                  stored["consecutive_rejections"] == 3 and stored["last_reason"] == "all_zero",
                  json.dumps(stored))

            ok, event, _state = sync.sync_luxpower(state_path=state_path, fetch=lambda: LIVE)
            check("a real read resumes publishing all seven sensors",
                  ok and len(written) == 7, f"ok={ok} written={written}")
            check("and announces the recovery", event == ("recovered", 3), str(event))
            stored = json.load(open(state_path))
            check("the state file keeps the last good SoC",
                  stored["consecutive_rejections"] == 0 and stored["last_good_soc"] == 68,
                  json.dumps(stored))
        finally:
            sync.get_ha_config, sync.update_ha_sensor = orig_cfg, orig_update

    # --- P-55: bounded retry for transient portal failures -----------------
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

    sleeps = []
    f = Flaky([LIVE])
    got, used = sync.fetch_with_retry(f, sleep=sleeps.append)
    check("a healthy portal is read once with no sleep", used == 1 and got is LIVE and sleeps == [],
          f"used={used} sleeps={sleeps}")

    sleeps = []
    f = Flaky([http_error(502), LIVE])
    got, used = sync.fetch_with_retry(f, sleep=sleeps.append)
    check("one 502 is retried inside the same tick", used == 2 and got is LIVE and sleeps == [0.5],
          f"used={used} sleeps={sleeps}")

    sleeps = []
    f = Flaky([http_error(502)])
    try:
        sync.fetch_with_retry(f, sleep=sleeps.append)
        raised = None
    except sync.FetchFailed as exc:
        raised = exc
    check("three consecutive 502s exhaust the ladder with a named reason",
          raised is not None and raised.attempts == 3 and raised.reason == "transport:HTTP 502",
          f"{raised and (raised.reason, raised.attempts)}")
    check("backoff is bounded (0.5s then 1.5s)", sleeps == [0.5, 1.5], sleeps)

    sleeps = []
    f = Flaky([http_error(401)])
    try:
        sync.fetch_with_retry(f, sleep=sleeps.append)
        raised = None
    except sync.FetchFailed as exc:
        raised = exc
    check("a credential error is not retried", raised is not None and raised.attempts == 1 and sleeps == [],
          f"{raised and raised.attempts} sleeps={sleeps}")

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
    check("the deadline abandons the ladder instead of overrunning the next tick",
          raised is not None and raised.attempts == 2, f"{raised and raised.attempts}")

    # a transient failure that recovers must not cost a stale tick or an alert
    written = []
    with tempfile.TemporaryDirectory(prefix="p55-") as tmp:
        state_path = os.path.join(tmp, "state.json")
        orig_cfg, orig_update = sync.get_ha_config, sync.update_ha_sensor
        sync.get_ha_config = lambda: {"url": "http://ha.test", "token": "t"}
        sync.update_ha_sensor = lambda cfg, entity, val, attrs=None: written.append((entity, val)) or True
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                ok, event, state = sync.sync_luxpower(
                    state_path=state_path, fetch=Flaky([http_error(502), LIVE]))
            check("a 502 that clears on retry still publishes all seven sensors",
                  ok and len(written) == 7 and event is None, f"ok={ok} written={len(written)} event={event}")
            check("a recovered attempt is not counted as a rejected read",
                  state["consecutive_rejections"] == 0 and state["last_attempts"] == 2, json.dumps(state))

            written.clear()
            with contextlib.redirect_stderr(io.StringIO()):
                results = [sync.sync_luxpower(state_path=state_path, fetch=Flaky([http_error(502)]))
                           for _ in range(3)]
            check("a sustained outage writes nothing for three cycles",
                  written == [] and all(r[0] is True for r in results), f"written={written}")
            check("the alert names the transport reason",
                  results[2][1] == ("alert", 3) and results[2][2]["last_reason"] == "transport:HTTP 502",
                  f"{results[2][1]} {results[2][2].get('last_reason')}")
            check("the alert line carries that reason",
                  "transport:HTTP 502" in sync.format_event(results[2][1], results[2][2]),
                  sync.format_event(results[2][1], results[2][2]))

            with contextlib.redirect_stderr(io.StringIO()):
                ok, event, state = sync.sync_luxpower(state_path=state_path, fetch=lambda: LIVE)
            check("the portal coming back clears the streak and announces recovery",
                  ok and event == ("recovered", 3) and state["consecutive_rejections"] == 0,
                  f"{event} {state.get('consecutive_rejections')}")
        finally:
            sync.get_ha_config, sync.update_ha_sensor = orig_cfg, orig_update

    # --- the stdout contract the cron job delivers on ---------------------
    written = []
    with tempfile.TemporaryDirectory(prefix="p58b-") as tmp:
        state_path = os.path.join(tmp, "state.json")
        orig_cfg, orig_update = sync.get_ha_config, sync.update_ha_sensor
        sync.get_ha_config = lambda: {"url": "http://ha.test", "token": "t"}
        sync.update_ha_sensor = lambda cfg, entity, val, attrs=None: True
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                rc_ok = sync.run_cli(fetch=lambda: LIVE)
            check("a good read exits 0 and prints nothing (2-min job with delivery on)",
                  rc_ok == 0 and out.getvalue() == "", f"rc={rc_ok} out={out.getvalue()!r}")

            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                for _ in range(3):
                    rc_rej = sync.run_cli(fetch=lambda: PLACEHOLDER)
            check("rejected reads still exit 0 and stay silent until the threshold",
                  rc_rej == 0 and out.getvalue().count("⚠️") == 1, f"rc={rc_rej} out={out.getvalue()!r}")

            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                rc_recover = sync.run_cli(fetch=lambda: LIVE)
            check("the recovery is the only other line printed",
                  rc_recover == 0 and "✅" in out.getvalue()
                  and out.getvalue().count("\n") == 1, f"rc={rc_recover} out={out.getvalue()!r}")
        finally:
            sync.get_ha_config, sync.update_ha_sensor = orig_cfg, orig_update

    # --- a hard failure still fails loudly ---------------------------------
    orig_cfg = sync.get_ha_config
    sync.get_ha_config = lambda: {"url": "http://ha.test", "token": ""}
    try:
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            ok, event, _state = sync.sync_luxpower()
        check("a missing HA token is a hard failure, not a silent hold", ok is False)
    finally:
        sync.get_ha_config = orig_cfg

    print()
    if FAILED:
        print(f"=== {FAILED} FAILED, {PASSED} passed ===")
        return 1
    print(f"=== ALL {PASSED} HA SYNC GUARD TESTS PASSED ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
