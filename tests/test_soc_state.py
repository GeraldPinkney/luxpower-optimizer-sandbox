"""Tests for the soc_state function in luxpower_trial_heartbeat."""

import datetime
import json
import urllib.error

import pytest

from luxpower import trial_heartbeat as lth


class FakeResponse:
    def __init__(self, body=b"{}"):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture
def stub_urlopen(monkeypatch):
    captured = []

    def make_stub(body=b"{}", fail=False, exc=None):
        def fake_urlopen(req, timeout=None):
            captured.append(
                {
                    "url": req.full_url,
                    "headers": {k.lower(): v for k, v in req.header_items()},
                }
            )
            if fail or exc:
                raise exc or OSError("socket error")
            return FakeResponse(body=body)

        return fake_urlopen

    def setup(body=b"{}", fail=False, exc=None):
        captured.clear()
        monkeypatch.setattr(lth.urllib.request, "urlopen", make_stub(body, fail, exc))
        return captured

    return setup


def test_healthy(stub_urlopen):
    now = datetime.datetime.now(datetime.UTC)
    three_hours_ago = now - datetime.timedelta(hours=3)
    body = json.dumps({"state": "68", "last_changed": three_hours_ago.isoformat()}).encode("utf-8")
    captured = stub_urlopen(body=body)

    env = {"HA_URL": "http://ha", "HA_TOKEN": "token"}
    value, age, err = lth.soc_state(env, "sensor.battery")

    assert err is None
    assert value == 68.0
    assert 2.99 < age < 3.01
    assert len(captured) == 1


def test_last_updated_fallback(stub_urlopen):
    now = datetime.datetime.now(datetime.UTC)
    three_hours_ago = now - datetime.timedelta(hours=3)
    body = json.dumps({"state": "68", "last_updated": three_hours_ago.isoformat()}).encode("utf-8")
    stub_urlopen(body=body)

    env = {"HA_URL": "http://ha", "HA_TOKEN": "token"}
    value, age, err = lth.soc_state(env, "sensor.battery")

    assert err is None
    assert value == 68.0
    assert 2.99 < age < 3.01


def test_timestamp_unparseable(stub_urlopen):
    body = json.dumps({"state": "68", "last_changed": "not a timestamp"}).encode("utf-8")
    stub_urlopen(body=body)

    env = {"HA_URL": "http://ha", "HA_TOKEN": "token"}
    value, age, err = lth.soc_state(env, "sensor.battery")

    assert err is None
    assert value == 68.0
    assert age is None


def test_state_unavailable(stub_urlopen):
    now = datetime.datetime.now(datetime.UTC)
    three_hours_ago = now - datetime.timedelta(hours=3)
    body = json.dumps({"state": "unavailable", "last_changed": three_hours_ago.isoformat()}).encode("utf-8")
    stub_urlopen(body=body)

    env = {"HA_URL": "http://ha", "HA_TOKEN": "token"}
    value, age, err = lth.soc_state(env, "sensor.battery")

    assert err is None
    assert value is None
    assert 2.99 < age < 3.01


def test_network_errors(stub_urlopen):
    stub_urlopen(exc=urllib.error.HTTPError("http://ha", 401, "Unauthorized", {}, None))

    env = {"HA_URL": "http://ha", "HA_TOKEN": "token"}
    value, age, err = lth.soc_state(env, "sensor.battery")
    assert value is None
    assert age is None
    assert "sensor.battery" in err
    assert "401" in err

    stub_urlopen(fail=True)
    value, age, err = lth.soc_state(env, "sensor.battery")
    assert value is None
    assert age is None
    assert "sensor.battery" in err


def test_missing_config(stub_urlopen):
    captured = stub_urlopen()

    value, age, err = lth.soc_state({"HA_TOKEN": "token"}, "sensor.battery")
    assert err == "HA_URL/HA_TOKEN not configured"
    assert value is None
    assert age is None
    assert len(captured) == 0

    value, age, err = lth.soc_state({"HA_URL": "http://ha"}, "sensor.battery")
    assert err == "HA_URL/HA_TOKEN not configured"
    assert len(captured) == 0


def test_trailing_slash(stub_urlopen):
    captured = stub_urlopen(body=json.dumps({"state": "68"}).encode("utf-8"))

    env = {"HA_URL": "http://ha/", "HA_TOKEN": "token"}
    lth.soc_state(env, "sensor.battery")

    assert len(captured) == 1
    assert captured[0]["url"] == "http://ha/api/states/sensor.battery"


def test_naive_timestamp(stub_urlopen):
    now = datetime.datetime.now(datetime.UTC)
    naive_stamp = (now - datetime.timedelta(hours=3)).replace(tzinfo=None).isoformat()

    body = json.dumps({"state": "68", "last_changed": naive_stamp}).encode("utf-8")
    stub_urlopen(body=body)

    env = {"HA_URL": "http://ha", "HA_TOKEN": "token"}
    value, age, err = lth.soc_state(env, "sensor.battery")

    assert err is None
    assert value == 68.0
    assert 2.99 < age < 3.01


def test_last_reported_takes_precedence_over_stale_last_changed(stub_urlopen):
    """#81: HA 2024.4+ last_reported proves sync freshness on a constant 100% plateau."""
    now = datetime.datetime.now(datetime.UTC)
    four_hours_ago = now - datetime.timedelta(hours=4)
    two_min_ago = now - datetime.timedelta(minutes=2)
    body = json.dumps(
        {
            "state": "100",
            "last_changed": four_hours_ago.isoformat(),
            "last_updated": four_hours_ago.isoformat(),
            "last_reported": two_min_ago.isoformat(),
        }
    ).encode("utf-8")
    stub_urlopen(body=body)

    env = {"HA_URL": "http://ha", "HA_TOKEN": "token"}
    value, age, err = lth.soc_state(env, "sensor.battery")

    assert err is None
    assert value == 100.0
    assert age is not None and age < 0.1


def test_bms_held_state_reads_ha_battery_comms_sensor(stub_urlopen, tmp_path):
    """#81: bms_held_state flags HA sensor.luxpower_battery_comms == 'failed' and clears on 'ok'."""
    missing_db = str(tmp_path / "no_store.db")
    env = {"HA_URL": "http://ha", "HA_TOKEN": "token"}

    stub_urlopen(body=json.dumps({"state": "failed"}).encode("utf-8"))
    held, reason = lth.bms_held_state(env, db_path=missing_db, day=datetime.date(2026, 10, 19))
    assert held is True
    assert reason and "battery_comms" in reason

    stub_urlopen(body=json.dumps({"state": "ok"}).encode("utf-8"))
    held_ok, reason_ok = lth.bms_held_state(env, db_path=missing_db, day=datetime.date(2026, 10, 19))
    assert held_ok is False
    assert reason_ok is None
