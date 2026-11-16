import os
import json
import pytest
import urllib.error
import urllib.request
from unittest.mock import MagicMock

from luxpower import ha

@pytest.fixture(autouse=True)
def hermetic_ha_env(monkeypatch, tmp_path):
    """No command test may read deployment credentials from /opt/data."""
    monkeypatch.setenv("HA_ENV_FILE", str(tmp_path / "absent-homeassistant.env"))


@pytest.fixture
def mock_urlopen(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr(ha.urllib.request, "urlopen", mock)
    return mock

def test_load_env_absent(tmp_path, monkeypatch):
    env_file = tmp_path / ".homeassistant.env"
    monkeypatch.setenv("HA_ENV_FILE", str(env_file))
    assert ha.load_env() == {}

def test_load_env_parsing(tmp_path, monkeypatch):
    env_file = tmp_path / ".homeassistant.env"
    env_file.write_text(
        "\n"
        "# comment\n"
        "KEY1=VALUE1\n"
        " KEY2 = VALUE2 \n"
        "KEY3=V=A=L=U=E\n"
        'KEY4="VALUE4"\n'
        'KEY5="V=A=L=U=E"\n'
    )
    monkeypatch.setenv("HA_ENV_FILE", str(env_file))
    env = ha.load_env()
    assert env == {
        "KEY1": "VALUE1",
        "KEY2": "VALUE2",
        "KEY3": "V=A=L=U=E",
        "KEY4": "VALUE4",
        "KEY5": "V=A=L=U=E",
    }

def test_ha_request_url_building(mock_urlopen, monkeypatch):
    monkeypatch.setenv("HA_ENV_FILE", "/does/not/exist")
    
    # Test base default
    mock_ctx = MagicMock()
    mock_ctx.read.return_value = b'{}'
    mock_urlopen.return_value.__enter__.return_value = mock_ctx
    
    ha.ha_request("/test")
    
    req = mock_urlopen.call_args[0][0]
    assert req.full_url == "http://192.168.178.84/api/test"
    
    # Test custom HA_URL
    monkeypatch.setattr(ha, "load_env", lambda: {"HA_URL": "http://example.com/"})
    ha.ha_request("/test")
    req = mock_urlopen.call_args[0][0]
    assert req.full_url == "http://example.com/api/test"

def test_ha_request_headers(mock_urlopen, monkeypatch):
    monkeypatch.setattr(ha, "load_env", lambda: {"HA_TOKEN": "mytoken"})
    mock_ctx = MagicMock()
    mock_ctx.read.return_value = b'{}'
    mock_urlopen.return_value.__enter__.return_value = mock_ctx
    
    ha.ha_request("test")
    req = mock_urlopen.call_args[0][0]
    assert req.get_header("Authorization") == "Bearer mytoken"
    assert req.get_header("Content-type") == "application/json"

def test_ha_request_payloads(mock_urlopen, monkeypatch):
    monkeypatch.setattr(ha, "load_env", lambda: {})
    mock_ctx = MagicMock()
    mock_ctx.read.return_value = b'{}'
    mock_urlopen.return_value.__enter__.return_value = mock_ctx
    
    # GET no body
    ha.ha_request("test")
    req = mock_urlopen.call_args[0][0]
    assert req.data is None
    
    # POST body
    data = {"key": "value"}
    ha.ha_request("test", method="POST", data=data)
    req = mock_urlopen.call_args[0][0]
    assert req.method == "POST"
    assert json.loads(req.data.decode("utf-8")) == data

def test_main_401_error(mock_urlopen, capsys):
    err = urllib.error.HTTPError("url", 401, "Unauthorized", {}, None)
    mock_urlopen.side_effect = err
    
    assert ha.main(["state", "sensor.x"]) == 1
    captured = capsys.readouterr()
    assert "HTTP Error 401" in captured.err

def test_main_states(mock_urlopen, capsys):
    mock_ctx = MagicMock()
    mock_ctx.read.return_value = json.dumps([
        {"entity_id": "sensor.a", "state": "10", "last_updated": "2020-01-01"},
        {"entity_id": "sensor.b", "state": "20"}
    ]).encode("utf-8")
    mock_urlopen.return_value.__enter__.return_value = mock_ctx
    
    assert ha.main(["states"]) == 0
    captured = capsys.readouterr()
    assert "sensor.a: 10 (updated: 2020-01-01)" in captured.out
    assert "sensor.b: 20 (updated: )" in captured.out

def test_main_usage_and_dispatch(mock_urlopen, capsys):
    # Empty
    assert ha.main([]) == 1
    captured = capsys.readouterr()
    assert "Usage: ha.py" in captured.out
    
    # State without entity
    assert ha.main(["state"]) == 1
    captured = capsys.readouterr()
    assert "Usage: ha.py state" in captured.out
    
    # Unknown command
    assert ha.main(["bogus"]) == 0
    captured = capsys.readouterr()
    assert "Unknown command: bogus" in captured.out
    
    # Service post
    mock_ctx = MagicMock()
    mock_ctx.read.return_value = b'{}'
    mock_urlopen.return_value.__enter__.return_value = mock_ctx
    assert ha.main(["service", "light", "turn_on", '{"entity_id": "light.x"}']) == 0
    req = mock_urlopen.call_args[0][0]
    assert req.full_url.endswith("/api/services/light/turn_on")
    assert req.method == "POST"
    assert json.loads(req.data.decode("utf-8")) == {"entity_id": "light.x"}

def test_main_malformed_json_service(capsys):
    assert ha.main(["service", "light", "turn_on", '{"bad": json']) == 1
    captured = capsys.readouterr()
    assert "Error parsing JSON payload" in captured.err
