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
            captured.append(
                {
                    "url": req.full_url,
                    "method": req.get_method(),
                    "headers": {k.lower(): v for k, v in req.header_items()},
                    "body": json.loads(req.data.decode()) if req.data else None,
                    "timeout": timeout,
                }
            )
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


@pytest.mark.parametrize(
    "shape",
    [
        {"HA_URL": "http://ha.local:8123/", "HA_TOKEN": "tok"},
        {"url": "http://ha.local:8123/", "token": "tok"},
    ],
    ids=["HA_URL-shape", "url-shape"],
)
def test_endpoint_accepts_both_config_shapes(shape):
    base, token = lpc.ha_endpoint(shape)
    first = sorted(shape)[0]
    assert (base, token) == ("http://ha.local:8123", "tok"), (
        f"{first} shape -> ('http://ha.local:8123', 'tok') got {(base, token)}"
    )


def test_env_file_parsing(tmp_path):
    path = tmp_path / ".env"
    path.write_text("# comment\n\nHA_URL=http://192.168.178.84:80\nHA_TOKEN=abc123\nOTHER=ignored\n")
    env = lpc.load_ha_env(str(path))
    assert env.get("HA_URL") == "http://192.168.178.84:80", f"HA_URL parsed {env}"
    assert env.get("HA_TOKEN") == "abc123", f"HA_TOKEN parsed {env}"
    assert "comment" not in str(env), "comment/blank lines ignored"
    missing = lpc.load_ha_env(str(tmp_path / "nope.env"))
    assert missing == {"HA_URL": "", "HA_TOKEN": ""}, f"missing file -> empty defaults (no raise) {missing}"


def test_publish_sends_discovery_then_state(ha):
    _, calls, _ = ha(
        lambda: lpc.publish_mqtt_sensor(
            {"HA_URL": "http://ha.local:8123", "HA_TOKEN": "tok"},
            "luxpower_optimizer_status",
            42,
            {"friendly_name": "Optimizer Status", "unit_of_measurement": "%"},
        )
    )
    assert len(calls) == 2, f"two POSTs {len(calls)}"
    assert all(c["url"] == "http://ha.local:8123/api/services/mqtt/publish" for c in calls), (
        "both to the mqtt publish service"
    )
    assert all(c["method"] == "POST" and c["headers"].get("authorization") == "Bearer tok" for c in calls), (
        "both POST with a bearer token and no trailing slash"
    )
    disc, state = calls
    assert disc["body"]["topic"] == "homeassistant/sensor/luxpower_optimizer_status/config", (
        f"discovery topic is homeassistant/sensor/<id>/config {disc['body']}"
    )
    assert state["body"]["topic"] == "homeassistant/sensor/luxpower_optimizer_status/state", (
        f"state topic is homeassistant/sensor/<id>/state {state['body']}"
    )
    assert disc["body"]["retain"] is True and state["body"]["retain"] is True, "both retained"
    cfg = json.loads(disc["body"]["payload"])
    assert cfg["unique_id"] == f"luxpower_optimizer_status_{lpc.INVERTER_SERIAL}", (
        f"discovery payload carries a unique_id tied to the inverter serial {cfg}"
    )
    assert (
        cfg["device"]["identifiers"] == [lpc.DEVICE_IDENTIFIER]
        and cfg["device"]["serial_number"] == lpc.INVERTER_SERIAL
    ), f"discovery payload keeps the device identity Stage 2 will match on {cfg.get('device')}"
    assert cfg["name"] == "Optimizer Status" and cfg["unit_of_measurement"] == "%", (
        f"friendly name and unit preserved {cfg}"
    )
    assert state["body"]["payload"] == "42", f"state published as a string {state['body']}"


def test_publish_warns_but_does_not_raise_when_ha_is_down(ha):
    result, _calls, stderr = ha(
        lambda: lpc.publish_mqtt_sensor({"url": "http://ha.local:8123", "token": "tok"}, "x", 1, {}), fail=True
    )
    assert result is None, "returned None instead of raising"
    assert "Failed MQTT discovery for x" in stderr and "Failed MQTT state publish for x" in stderr, (
        f"both warnings name the failing topic-publish kind {stderr}"
    )


def test_update_sensor_contract(ha):
    ok, calls, _ = ha(
        lambda: lpc.update_ha_sensor(
            {"HA_URL": "http://ha.local:8123", "HA_TOKEN": "tok"},
            "sensor.luxpower_optimizer_target_soc",
            38.0,
            {"friendly_name": "Target SoC", "unit_of_measurement": "%"},
        )
    )
    assert ok is True, f"returns True on 200 {ok}"
    assert [c["url"] for c in calls] == ["http://ha.local:8123/api/states/sensor.luxpower_optimizer_target_soc"], (
        "exactly one REST state write and no MQTT publish (P-56: the discovery twin is gone) "
        f"{[c['url'] for c in calls]}"
    )
    rest = calls[-1]
    assert rest["body"]["state"] == "38.0", f"state stringified in the REST body {rest['body']}"
    assert "unique_id" not in rest["body"]["attributes"], (
        f"no MQTT-only unique_id attribute is injected into REST states {rest['body']['attributes']}"
    )
    assert rest["body"]["attributes"]["friendly_name"] == "Target SoC", (
        f"caller attributes preserved {rest['body']['attributes']}"
    )

    ok201, _c, _e = ha(lambda: lpc.update_ha_sensor({"url": "http://h", "token": "t"}, "s.x", 1), status=201)
    assert ok201 is True, f"returns True on 201 {ok201}"
    ok500, _c, _e = ha(lambda: lpc.update_ha_sensor({"url": "http://h", "token": "t"}, "s.x", 1), status=500)
    assert ok500 is False, f"returns False on 500 (ha_sync branches on this) {ok500}"
    okfail, _c, stderr = ha(lambda: lpc.update_ha_sensor({"url": "http://h", "token": "t"}, "s.x", 1), fail=True)
    assert okfail is False and "Failed to update HA entity s.x" in stderr, (
        f"returns False and warns when the call raises {okfail} {stderr!r}"
    )


def test_ha_state_serialization_maps_none_and_empty_to_unknown_and_forwards_timeout(ha, monkeypatch):
    """#86 + #87: None/empty serialise as 'unknown' (not 'None') on REST & MQTT; timeout is forwarded."""
    # REST update_ha_sensor: None, "", "   " -> "unknown"; numeric 0 / 0.0 / False stay literal!
    for missing_val in (None, "", "   "):
        ok, calls, _ = ha(
            lambda v=missing_val: lpc.update_ha_sensor(
                {"HA_URL": "http://ha.local:8123", "HA_TOKEN": "tok"},
                "sensor.luxpower_optimizer_performance",
                v,
                {"data_quality": "FAULTED"},
            )
        )
        assert ok is True
        assert calls[-1]["body"]["state"] == "unknown", (
            f"expected 'unknown' for {missing_val!r}, got {calls[-1]['body']}"
        )

    for valid_val, expected_str in [(0, "0"), (0.0, "0.0"), (False, "False")]:
        ok, calls, _ = ha(
            lambda v=valid_val: lpc.update_ha_sensor(
                {"HA_URL": "http://ha.local:8123", "HA_TOKEN": "tok"},
                "sensor.test_zero",
                v,
            )
        )
        assert ok is True
        assert calls[-1]["body"]["state"] == expected_str

    # MQTT publish_mqtt_sensor: None/"" -> "unknown"
    _, mqtt_calls, _ = ha(
        lambda: lpc.publish_mqtt_sensor(
            {"HA_URL": "http://ha.local:8123", "HA_TOKEN": "tok"},
            "luxpower_optimizer_perf",
            None,
            {"friendly_name": "Perf"},
        )
    )
    assert mqtt_calls[-1]["body"]["payload"] == "unknown"

    # #87: timeout parameter forwarded to urllib.request.urlopen
    seen_timeouts: list[float] = []

    class _FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        seen_timeouts.append(timeout)
        return _FakeResp()

    from luxpower import ha as lha

    monkeypatch.setattr(lha.urllib.request, "urlopen", fake_urlopen)
    assert lha.update_ha_sensor({"HA_URL": "http://h", "HA_TOKEN": "t"}, "sensor.x", 1, timeout=3.5) is True
    assert seen_timeouts == [3.5]

    # #77: non-200/201 HTTP response logs WARNING ha_sensor_update_failed with status code
    warn_events: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(lha._lplog, "log_event", lambda lvl, ev, **f: warn_events.append((lvl, ev, f)))

    class _Fake500:
        status = 500

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(lha.urllib.request, "urlopen", lambda req, timeout=None: _Fake500())
    assert lha.update_ha_sensor({"HA_URL": "http://h", "HA_TOKEN": "t"}, "sensor.x", 1) is False
    assert any(
        lvl == "WARNING" and ev == "ha_sensor_update_failed" and f.get("status") == 500 for lvl, ev, f in warn_events
    )


# --- Issue #17: Comprehensive luxpower.ha coverage hardening --------------------


def test_ha_load_env_ha_get_and_fetch_history(tmp_path, monkeypatch):
    import datetime as dt

    from luxpower import ha as lha

    # load_env strips surrounding double quotes; missing returns {}
    env_file = tmp_path / ".ha.env"
    env_file.write_text('# comment\nHA_URL="http://ha.local:8123/"\nHA_TOKEN="tok123"\n', encoding="utf-8")
    assert lha.load_env(str(env_file)) == {"HA_URL": "http://ha.local:8123/", "HA_TOKEN": "tok123"}
    assert lha.load_env(str(tmp_path / "missing.env")) == {}
    assert lha.load_ha_env("") == {"HA_URL": "", "HA_TOKEN": ""}

    # ha_get + fetch_history (valid, Z timestamp, unknown/unavailable, bad float, out-of-order, non-list)
    responses = [
        json.dumps(
            [
                [
                    {"state": "200.5", "last_updated": "2026-12-09T11:00:00Z"},
                    {"state": "unknown", "last_updated": "2026-12-09T10:30:00Z"},
                    {"state": "unavailable", "last_changed": "2026-12-09T10:20:00Z"},
                    {"state": "not-a-float", "last_updated": "2026-12-09T10:15:00Z"},
                    {"state": "100.0", "last_changed": "2026-12-09T10:00:00+00:00"},
                    {"state": "50.0"},
                ]
            ]
        ).encode("utf-8"),
        b'{"unexpected": true}',
    ]
    seen_urls: list[str] = []

    def fake_urlopen(req, timeout=None):
        seen_urls.append(req.full_url)
        return FakeResponse(status=200, body=responses.pop(0))

    monkeypatch.setattr(lha.urllib.request, "urlopen", fake_urlopen)
    start = dt.datetime(2026, 12, 9, 9, 0, tzinfo=dt.UTC)
    end = dt.datetime(2026, 12, 9, 12, 0, tzinfo=dt.UTC)
    pts = lha.fetch_history({"HA_URL": "http://ha.local:8123/", "HA_TOKEN": "tok"}, "sensor.pv", start, end)
    assert len(pts) == 2
    assert pts[0][1] == 100.0 and pts[1][1] == 200.5
    assert pts[0][0] < pts[1][0]
    assert "filter_entity_id=sensor.pv" in seen_urls[0]

    # Non-list payload yields empty list cleanly
    assert lha.fetch_history({"HA_URL": "http://ha.local:8123", "HA_TOKEN": "tok"}, "sensor.pv", start, end) == []


def test_ha_request_and_main_cli_subcommands(tmp_path, monkeypatch, capsys):
    import urllib.error

    from luxpower import ha as lha

    env_file = tmp_path / ".ha.env"
    env_file.write_text("HA_URL=http://ha.local:8123\nHA_TOKEN=tok\n", encoding="utf-8")
    monkeypatch.setenv("LUXPOWER_HA_ENV", str(env_file))

    def fake_urlopen(req, timeout=None):
        url = req.full_url
        if url.endswith("/api/"):
            return FakeResponse(body=b'{"message": "API running."}')
        if url.endswith("/api/states"):
            return FakeResponse(body=b'[{"entity_id":"sensor.soc","state":"55","last_updated":"2026-12-09T08:00:00Z"}]')
        if url.endswith("/api/states/sensor.soc"):
            return FakeResponse(body=b'{"entity_id":"sensor.soc","state":"55"}')
        if url.endswith("/api/services/notify/phone"):
            return FakeResponse(body=b'[{"ok": true}]')
        raise urllib.error.HTTPError(url, 404, "Not Found", hdrs=None, fp=None)  # type: ignore[arg-type]

    monkeypatch.setattr(lha.urllib.request, "urlopen", fake_urlopen)

    assert lha.main(None) == 1
    assert "Usage:" in capsys.readouterr().out

    assert lha.main(["ping"]) == 0
    assert "API running." in capsys.readouterr().out

    assert lha.main(["states"]) == 0
    assert "sensor.soc: 55" in capsys.readouterr().out

    assert lha.main(["state"]) == 1
    assert "Usage: ha.py state" in capsys.readouterr().out
    assert lha.main(["state", "sensor.soc"]) == 0
    assert '"state": "55"' in capsys.readouterr().out

    assert lha.main(["service", "notify"]) == 1
    assert "Usage: ha.py service" in capsys.readouterr().out
    assert lha.main(["service", "notify", "phone", "{bad-json"]) == 1
    assert "Error parsing JSON payload" in capsys.readouterr().err
    assert lha.main(["service", "notify", "phone", '{"message":"hi"}']) == 0
    assert '"ok": true' in capsys.readouterr().out

    assert lha.main(["bogus"]) == 0
    assert "Unknown command: bogus" in capsys.readouterr().out

    assert lha.main(["state", "sensor.missing"]) == 1
    assert "HTTP Error 404" in capsys.readouterr().err
