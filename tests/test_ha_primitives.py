#!/usr/bin/env python3
"""Suite for the shared Home Assistant primitives in luxpower_common.

These were three near-verbatim copies before consolidation and had no test at all
- the MQTT copies could drift without anything noticing. Coverage here is on the
request that is actually sent: URL, method, headers, payload shape and the
return/failure contract that luxpower_ha_sync depends on.

Run under the cron interpreter: /opt/hermes/.venv/bin/python3
"""
import io
import json
import os
import sys
import tempfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
import luxpower_common as lpc  # noqa: E402

CAPTURED = []


class FakeResponse:
    def __init__(self, status=200, body=b"{}"):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake_urlopen(req, timeout=None):
    CAPTURED.append({
        "url": req.full_url,
        "method": req.get_method(),
        "headers": {k.lower(): v for k, v in req.header_items()},
        "body": json.loads(req.data.decode()) if req.data else None,
        "timeout": timeout,
    })
    return FakeResponse(status=int(os.environ.get("FAKE_STATUS", "200")))


def with_stub(fn, status=200, fail=False):
    CAPTURED.clear()
    original = lpc.urllib.request.urlopen
    def raising(*a, **k):
        raise OSError("connection refused")
    lpc.urllib.request.urlopen = raising if fail else fake_urlopen
    os.environ["FAKE_STATUS"] = str(status)
    err = io.StringIO()
    prev = sys.stderr
    sys.stderr = err
    try:
        result = fn()
    finally:
        lpc.urllib.request.urlopen = original
        sys.stderr = prev
        os.environ.pop("FAKE_STATUS", None)
    return result, list(CAPTURED), err.getvalue()


def main():
    checks, failures = 0, []

    def check(label, condition, detail=None):
        nonlocal checks
        checks += 1
        if condition:
            print(f"  ok   {label}")
        else:
            print(f"  FAIL {label} {detail}")
            failures.append(label)

    print("TEST 1: ha_endpoint accepts both config shapes")
    for shape in ({"HA_URL": "http://ha.local:8123/", "HA_TOKEN": "tok"},
                  {"url": "http://ha.local:8123/", "token": "tok"}):
        base, token = lpc.ha_endpoint(shape)
        check(f"{sorted(shape)[0]} shape -> ('http://ha.local:8123', 'tok')",
              (base, token) == ("http://ha.local:8123", "tok"), f"got {(base, token)}")

    print("TEST 2: load_ha_env parses the env file and survives a missing one")
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, ".env")
        with open(p, "w") as f:
            f.write("# comment\n\nHA_URL=http://192.168.178.84:80\nHA_TOKEN=abc123\nOTHER=ignored\n")
        env = lpc.load_ha_env(p)
        check("HA_URL parsed", env.get("HA_URL") == "http://192.168.178.84:80", env)
        check("HA_TOKEN parsed", env.get("HA_TOKEN") == "abc123", env)
        check("comment/blank lines ignored", "comment" not in str(env))
        missing = lpc.load_ha_env(os.path.join(d, "nope.env"))
        check("missing file -> empty defaults (no raise)",
              missing == {"HA_URL": "", "HA_TOKEN": ""}, missing)

    print("TEST 3: publish_mqtt_sensor sends discovery then state")
    _, calls, _ = with_stub(lambda: lpc.publish_mqtt_sensor(
        {"HA_URL": "http://ha.local:8123", "HA_TOKEN": "tok"}, "luxpower_optimizer_status", 42,
        {"friendly_name": "Optimizer Status", "unit_of_measurement": "%"}))
    check("two POSTs", len(calls) == 2, len(calls))
    check("both to the mqtt publish service",
          all(c["url"] == "http://ha.local:8123/api/services/mqtt/publish" for c in calls))
    check("both POST with a bearer token and no trailing slash",
          all(c["method"] == "POST" and c["headers"].get("authorization") == "Bearer tok" for c in calls))
    disc, state = calls
    check("discovery topic is homeassistant/sensor/<id>/config",
          disc["body"]["topic"] == "homeassistant/sensor/luxpower_optimizer_status/config", disc["body"])
    check("state topic is homeassistant/sensor/<id>/state",
          state["body"]["topic"] == "homeassistant/sensor/luxpower_optimizer_status/state", state["body"])
    check("both retained", disc["body"]["retain"] is True and state["body"]["retain"] is True)
    cfg = json.loads(disc["body"]["payload"])
    check("discovery payload carries a unique_id tied to the inverter serial",
          cfg["unique_id"] == f"luxpower_optimizer_status_{lpc.INVERTER_SERIAL}", cfg)
    check("discovery payload keeps the device identity Stage 2 will match on",
          cfg["device"]["identifiers"] == [lpc.DEVICE_IDENTIFIER]
          and cfg["device"]["serial_number"] == lpc.INVERTER_SERIAL, cfg.get("device"))
    check("friendly name and unit preserved",
          cfg["name"] == "Optimizer Status" and cfg["unit_of_measurement"] == "%", cfg)
    check("state published as a string", state["body"]["payload"] == "42", state["body"])

    print("TEST 4: publish_mqtt_sensor warns but does not raise when HA is down")
    result, calls, stderr = with_stub(lambda: lpc.publish_mqtt_sensor(
        {"url": "http://ha.local:8123", "token": "tok"}, "x", 1, {}), fail=True)
    check("returned None instead of raising", result is None)
    check("both warnings name the failing topic-publish kind",
          "Failed MQTT discovery for x" in stderr and "Failed MQTT state publish for x" in stderr, stderr)

    print("TEST 5: update_ha_sensor sets the state and returns the HTTP contract")
    ok, calls, _ = with_stub(lambda: lpc.update_ha_sensor(
        {"HA_URL": "http://ha.local:8123", "HA_TOKEN": "tok"},
        "sensor.luxpower_optimizer_target_soc", 38.0,
        {"friendly_name": "Target SoC", "unit_of_measurement": "%"}))
    check("returns True on 200", ok is True, ok)
    check("MQTT discovery+state then the REST state write",
          [c["url"] for c in calls] == ["http://ha.local:8123/api/services/mqtt/publish"] * 2
          + ["http://ha.local:8123/api/states/sensor.luxpower_optimizer_target_soc"],
          [c["url"] for c in calls])
    rest = calls[-1]
    check("state stringified in the REST body", rest["body"]["state"] == "38.0", rest["body"])
    check("unique_id injected into attributes",
          rest["body"]["attributes"]["unique_id"] == f"luxpower_optimizer_target_soc_{lpc.INVERTER_SERIAL}",
          rest["body"]["attributes"])
    check("caller attributes preserved",
          rest["body"]["attributes"]["friendly_name"] == "Target SoC", rest["body"]["attributes"])

    ok201, _, _ = with_stub(lambda: lpc.update_ha_sensor({"url": "http://h", "token": "t"}, "s.x", 1), status=201)
    check("returns True on 201", ok201 is True, ok201)
    ok500, _, stderr = with_stub(lambda: lpc.update_ha_sensor({"url": "http://h", "token": "t"}, "s.x", 1), status=500)
    check("returns False on 500 (ha_sync branches on this)", ok500 is False, ok500)
    okfail, _, stderr = with_stub(lambda: lpc.update_ha_sensor({"url": "http://h", "token": "t"}, "s.x", 1), fail=True)
    check("returns False and warns when the call raises",
          okfail is False and "Failed to update HA entity s.x" in stderr, f"{okfail} {stderr!r}")

    print(f"\n{'FAILED' if failures else 'ALL PASSED'}: {checks - len(failures)}/{checks} checks")
    for f in failures:
        print(f"  - {f}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
