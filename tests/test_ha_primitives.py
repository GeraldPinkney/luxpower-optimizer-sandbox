"""Suite for the shared Home Assistant primitives in luxpower_common.

These were three near-verbatim copies before consolidation and had no test at all
- the MQTT copies could drift without anything noticing. Coverage here is on the
request that is actually sent: URL, method, headers, payload shape and the
return/failure contract that luxpower_ha_sync depends on.

Converted from the script-style runner (TASK-39); labels kept verbatim as assertion
messages. The urlopen stub is installed per test, so nothing reaches the network and
no test depends on another's leftovers.
"""
import io
import json

import pytest

from luxpower import common as lpc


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


@pytest.fixture
def ha(monkeypatch):
    """Install a urlopen stub and return (call, stderr) accessors.

    call(fn, status=200) runs fn with the stub in place and returns
    (result, captured_requests, stderr_text).
    """
    captured = []

    def make(status, fail):
        def fake_urlopen(req, timeout=None):
            captured.append({
                "url": req.full_url,
                "method": req.get_method(),
                "headers": {k.lower(): v for k, v in req.header_items()},
                "body": json.loads(req.data.decode()) if req.data else None,
                "timeout": timeout,
            })
            return FakeResponse(status=status)

        def raising(*a, **k):
            raise OSError("connection refused")

        return raising if fail else fake_urlopen

    def call(fn, status=200, fail=False):
        captured.clear()
        monkeypatch.setattr(lpc.urllib.request, "urlopen", make(status, fail))
        err = io.StringIO()
        monkeypatch.setattr("sys.stderr", err)
        result = fn()
        return result, list(captured), err.getvalue()

    return call


@pytest.mark.parametrize("shape", [
    {"HA_URL": "http://ha.local:8123/", "HA_TOKEN": "tok"},
    {"url": "http://ha.local:8123/", "token": "tok"},
], ids=["HA_URL-shape", "url-shape"])
def test_endpoint_accepts_both_config_shapes(shape):
    base, token = lpc.ha_endpoint(shape)
    first = sorted(shape)[0]
    assert (base, token) == ("http://ha.local:8123", "tok"), \
        f"{first} shape -> ('http://ha.local:8123', 'tok') got {(base, token)}"


def test_env_file_parsing(tmp_path):
    path = tmp_path / ".env"
    path.write_text("# comment\n\nHA_URL=http://192.168.178.84:80\nHA_TOKEN=abc123\nOTHER=ignored\n")
    env = lpc.load_ha_env(str(path))
    assert env.get("HA_URL") == "http://192.168.178.84:80", f"HA_URL parsed {env}"
    assert env.get("HA_TOKEN") == "abc123", f"HA_TOKEN parsed {env}"
    assert "comment" not in str(env), "comment/blank lines ignored"
    missing = lpc.load_ha_env(str(tmp_path / "nope.env"))
    assert missing == {"HA_URL": "", "HA_TOKEN": ""}, \
        f"missing file -> empty defaults (no raise) {missing}"


def test_publish_sends_discovery_then_state(ha):
    _, calls, _ = ha(lambda: lpc.publish_mqtt_sensor(
        {"HA_URL": "http://ha.local:8123", "HA_TOKEN": "tok"}, "luxpower_optimizer_status", 42,
        {"friendly_name": "Optimizer Status", "unit_of_measurement": "%"}))
    assert len(calls) == 2, f"two POSTs {len(calls)}"
    assert all(c["url"] == "http://ha.local:8123/api/services/mqtt/publish" for c in calls), \
        "both to the mqtt publish service"
    assert all(c["method"] == "POST" and c["headers"].get("authorization") == "Bearer tok"
               for c in calls), "both POST with a bearer token and no trailing slash"
    disc, state = calls
    assert disc["body"]["topic"] == "homeassistant/sensor/luxpower_optimizer_status/config", \
        f"discovery topic is homeassistant/sensor/<id>/config {disc['body']}"
    assert state["body"]["topic"] == "homeassistant/sensor/luxpower_optimizer_status/state", \
        f"state topic is homeassistant/sensor/<id>/state {state['body']}"
    assert disc["body"]["retain"] is True and state["body"]["retain"] is True, "both retained"
    cfg = json.loads(disc["body"]["payload"])
    assert cfg["unique_id"] == f"luxpower_optimizer_status_{lpc.INVERTER_SERIAL}", \
        f"discovery payload carries a unique_id tied to the inverter serial {cfg}"
    assert cfg["device"]["identifiers"] == [lpc.DEVICE_IDENTIFIER] \
        and cfg["device"]["serial_number"] == lpc.INVERTER_SERIAL, \
        f"discovery payload keeps the device identity Stage 2 will match on {cfg.get('device')}"
    assert cfg["name"] == "Optimizer Status" and cfg["unit_of_measurement"] == "%", \
        f"friendly name and unit preserved {cfg}"
    assert state["body"]["payload"] == "42", f"state published as a string {state['body']}"


def test_publish_warns_but_does_not_raise_when_ha_is_down(ha):
    result, _calls, stderr = ha(lambda: lpc.publish_mqtt_sensor(
        {"url": "http://ha.local:8123", "token": "tok"}, "x", 1, {}), fail=True)
    assert result is None, "returned None instead of raising"
    assert "Failed MQTT discovery for x" in stderr and "Failed MQTT state publish for x" in stderr, \
        f"both warnings name the failing topic-publish kind {stderr}"


def test_update_sensor_contract(ha):
    ok, calls, _ = ha(lambda: lpc.update_ha_sensor(
        {"HA_URL": "http://ha.local:8123", "HA_TOKEN": "tok"},
        "sensor.luxpower_optimizer_target_soc", 38.0,
        {"friendly_name": "Target SoC", "unit_of_measurement": "%"}))
    assert ok is True, f"returns True on 200 {ok}"
    assert [c["url"] for c in calls] == \
        ["http://ha.local:8123/api/states/sensor.luxpower_optimizer_target_soc"], \
        ("exactly one REST state write and no MQTT publish (P-56: the discovery twin is gone) "
         f"{[c['url'] for c in calls]}")
    rest = calls[-1]
    assert rest["body"]["state"] == "38.0", f"state stringified in the REST body {rest['body']}"
    assert "unique_id" not in rest["body"]["attributes"], \
        f"no MQTT-only unique_id attribute is injected into REST states {rest['body']['attributes']}"
    assert rest["body"]["attributes"]["friendly_name"] == "Target SoC", \
        f"caller attributes preserved {rest['body']['attributes']}"

    ok201, _c, _e = ha(lambda: lpc.update_ha_sensor({"url": "http://h", "token": "t"}, "s.x", 1), status=201)
    assert ok201 is True, f"returns True on 201 {ok201}"
    ok500, _c, _e = ha(lambda: lpc.update_ha_sensor({"url": "http://h", "token": "t"}, "s.x", 1), status=500)
    assert ok500 is False, f"returns False on 500 (ha_sync branches on this) {ok500}"
    okfail, _c, stderr = ha(lambda: lpc.update_ha_sensor({"url": "http://h", "token": "t"}, "s.x", 1), fail=True)
    assert okfail is False and "Failed to update HA entity s.x" in stderr, \
        f"returns False and warns when the call raises {okfail} {stderr!r}"
