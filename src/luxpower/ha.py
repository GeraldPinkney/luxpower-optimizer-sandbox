#!/usr/bin/env python3
"""Home Assistant REST, history, and MQTT client primitives plus CLI helper."""

from __future__ import annotations

import contextlib
import datetime
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from typing import Any

from luxpower import config as _cfg
from luxpower import logging as _lplog

HA_ENV_FILE = _cfg.DEFAULT_HA_ENV_FILE
DEFAULT_HA_URL = _cfg.DEFAULT_HA_URL

# Inverter device identity shared across MQTT discovery payloads.
INVERTER_SERIAL = _cfg.DEFAULT_INVERTER_SERIAL
DEVICE_IDENTIFIER = f"luxpower_inverter_{INVERTER_SERIAL}"
DEVICE_NAME = "LuxPower Inverter"
DEVICE_MANUFACTURER = "LuxPowerTek"
DEVICE_MODEL = "Hybrid Solar Inverter"


def _parse_env_file(path: str, *, strip_quotes: bool = False) -> dict[str, str]:
    """Read KEY=VALUE pairs from an env file (UTF-8), ignoring blanks and comments."""
    values: dict[str, str] = {}
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip()
                if strip_quotes and len(v) >= 2 and v.startswith('"') and v.endswith('"'):
                    v = v[1:-1]
                values[k] = v
    return values


def load_env(path: str | None = None) -> dict[str, str]:
    """Read raw KEY=VALUE pairs from the Home Assistant env file (returns {} if absent)."""
    env_file = _cfg.ha_env_file(path, module_value=HA_ENV_FILE) if path is None else path
    if env_file and os.path.exists(env_file):
        return _parse_env_file(env_file, strip_quotes=True)
    return {}


def load_ha_env(path: str | None = None, *, module_value: str | None = None) -> dict[str, str]:
    """Read HA_URL / HA_TOKEN from the env file (never logged).

    Tolerates a missing file and returns empty strings for optional callers.
    Explicit empty string ``path=""`` disables file reads without falling back.
    """
    resolved = (
        _cfg.ha_env_file(module_value=HA_ENV_FILE if module_value is None else module_value) if path is None else path
    )
    env: dict[str, str] = {"HA_URL": "", "HA_TOKEN": ""}
    if not resolved:
        return env
    with contextlib.suppress(OSError):
        env.update(_parse_env_file(resolved, strip_quotes=False))
    return env


def ha_endpoint(ha_config: Mapping[str, Any]) -> tuple[str, str]:
    """(base_url, token) from either {'HA_URL','HA_TOKEN'} or {'url','token'}."""
    base_url = str(ha_config.get("HA_URL") or ha_config.get("url") or "").rstrip("/")
    token = str(ha_config.get("HA_TOKEN") or ha_config.get("token") or "")
    return base_url, token


def ha_get(env: Mapping[str, Any], path: str, timeout: float = 25) -> Any:
    """GET a Home Assistant REST path and decode its JSON body."""
    base_url, token = ha_endpoint(env)
    req = urllib.request.Request(  # noqa: S310  # http/https URL from config or fixed endpoint
        f"{base_url}{path}",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as res:  # noqa: S310  # http/https URL from config or fixed endpoint
        return json.loads(res.read().decode("utf-8"))


def fetch_history(
    env: Mapping[str, Any],
    entity: str,
    start: datetime.datetime,
    end: datetime.datetime,
) -> list[tuple[datetime.datetime, float]]:
    """[(datetime_utc, float)] for entity in [start, end)."""
    q = urllib.parse.urlencode(
        {
            "filter_entity_id": entity,
            "end_time": end.astimezone(datetime.UTC).isoformat(),
            "minimal_response": "",
        }
    )
    start_iso = start.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    data = ha_get(env, f"/api/history/period/{start_iso}?{q}")
    out: list[tuple[datetime.datetime, float]] = []
    if isinstance(data, list):
        for series in data:
            for entry in series:
                raw = entry.get("state")
                ts_raw = entry.get("last_updated") or entry.get("last_changed")
                if raw in (None, "", "unknown", "unavailable") or not ts_raw:
                    continue
                try:
                    ts = datetime.datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                    out.append((ts.astimezone(datetime.UTC), float(raw)))
                except (ValueError, TypeError):
                    continue
    out.sort(key=lambda x: x[0])
    return out


def _post_mqtt(base_url: str, headers: dict[str, str], payload: dict[str, Any]) -> Exception | None:
    """POST one MQTT publish payload. Returns None on success, else the exception."""
    try:
        req = urllib.request.Request(  # noqa: S310  # http/https URL from config or fixed endpoint
            f"{base_url}/api/services/mqtt/publish",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10):  # noqa: S310  # http/https URL from config or fixed endpoint
            return None
    except Exception as exc:  # noqa: BLE001
        return exc


def _serialize_state(state_val: Any) -> str:
    """Format an HA sensor state, mapping None or empty strings to 'unknown' (#86)."""
    if state_val is None:
        return "unknown"
    text = str(state_val)
    return "unknown" if text.strip() == "" else text


def publish_mqtt_sensor(
    ha_config: Mapping[str, Any],
    object_id: str,
    state_val: Any,
    config_attrs: Mapping[str, Any],
) -> None:
    """Publish one sensor to HA over MQTT: discovery config first, then live state."""
    base_url, token = ha_endpoint(ha_config)
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    unique_id = f"{object_id}_{INVERTER_SERIAL}"
    disc_topic = f"homeassistant/sensor/{object_id}/config"
    state_topic = f"homeassistant/sensor/{object_id}/state"

    disc_payload = {
        "topic": disc_topic,
        "payload": json.dumps(
            {
                "name": config_attrs.get("friendly_name", object_id),
                "unique_id": unique_id,
                "state_topic": state_topic,
                "unit_of_measurement": config_attrs.get("unit_of_measurement"),
                "device_class": config_attrs.get("device_class"),
                "state_class": config_attrs.get("state_class"),
                "icon": config_attrs.get("icon"),
                "device": {
                    "identifiers": [DEVICE_IDENTIFIER],
                    "name": DEVICE_NAME,
                    "manufacturer": DEVICE_MANUFACTURER,
                    "model": DEVICE_MODEL,
                    "serial_number": INVERTER_SERIAL,
                },
            }
        ),
        "retain": True,
    }
    err = _post_mqtt(base_url, headers, disc_payload)
    if err is not None:
        print(f"Warning: Failed MQTT discovery for {object_id}: {err}", file=sys.stderr)
        _lplog.log_event("WARNING", "mqtt_discovery_failed", object_id=object_id, error=str(err))

    state_payload = {"topic": state_topic, "payload": _serialize_state(state_val), "retain": True}
    err = _post_mqtt(base_url, headers, state_payload)
    if err is not None:
        print(f"Warning: Failed MQTT state publish for {object_id}: {err}", file=sys.stderr)
        _lplog.log_event("WARNING", "mqtt_publish_failed", object_id=object_id, error=str(err))


def update_ha_sensor(
    ha_config: Mapping[str, Any],
    entity_id: str,
    state_val: Any,
    attributes: Mapping[str, Any] | None = None,
    *,
    timeout: float = 10.0,
) -> bool:
    """Set a Home Assistant entity's state and attributes over the REST API.

    Returns True on HTTP 200/201.

    P-56: POST /api/states/<entity_id> creates the entity on its own without a
    duplicate MQTT discovery twin; publish_mqtt_sensor() remains available for a
    caller that genuinely wants a broker-backed entity.
    """
    base_url, token = ha_endpoint(ha_config)
    attrs = dict(attributes) if attributes else {}

    payload = json.dumps({"state": _serialize_state(state_val), "attributes": attrs}).encode("utf-8")
    req = urllib.request.Request(  # noqa: S310  # http/https URL from config or fixed endpoint
        f"{base_url}/api/states/{entity_id}",
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:  # noqa: S310  # http/https URL from config or fixed endpoint
            if res.status in (200, 201):
                return True
            _lplog.log_event(
                "WARNING",
                "ha_sensor_update_failed",
                entity_id=entity_id,
                status=res.status,
            )
            return False
    except Exception as exc:  # noqa: BLE001
        print(f"Failed to update HA entity {entity_id}: {exc}", file=sys.stderr)
        _lplog.log_event("WARNING", "ha_sensor_update_failed", entity_id=entity_id, error=str(exc))
        return False


def ha_request(endpoint: str, method: str = "GET", data: Any = None) -> Any:
    """Make an ad-hoc Home Assistant REST API request using the configured env file."""
    env = load_env()
    base_url = env.get("HA_URL", DEFAULT_HA_URL).rstrip("/")
    token = env.get("HA_TOKEN", "")
    url = f"{base_url}/api/{endpoint.lstrip('/')}"

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    payload = json.dumps(data).encode("utf-8") if data else None
    req = urllib.request.Request(url, data=payload, headers=headers, method=method)  # noqa: S310  # http/https URL from config or fixed endpoint

    with urllib.request.urlopen(req, timeout=10) as res:  # noqa: S310  # http/https URL from config or fixed endpoint
        return json.loads(res.read().decode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = []

    if len(argv) < 1:
        print("Usage: ha.py [ping | states | state <entity_id> | service <domain> <service> [json_payload]]")
        return 1

    cmd = argv[0].lower()

    try:
        if cmd == "ping":
            res = ha_request("/")
            print(res.get("message", "Connected"))
        elif cmd == "states":
            states = ha_request("/states")
            for s in states:
                print(f"{s['entity_id']}: {s['state']} (updated: {s.get('last_updated', '')})")
        elif cmd == "state":
            if len(argv) < 2:
                print("Usage: ha.py state <entity_id>")
                return 1
            s = ha_request(f"/states/{argv[1]}")
            print(json.dumps(s, indent=2))
        elif cmd == "service":
            if len(argv) < 3:
                print("Usage: ha.py service <domain> <service> [json_payload]")
                return 1
            domain, service = argv[1], argv[2]
            try:
                payload = json.loads(argv[3]) if len(argv) > 3 else {}
            except json.JSONDecodeError as exc:
                print(f"Error parsing JSON payload: {exc}", file=sys.stderr)
                return 1

            res = ha_request(f"/services/{domain}/{service}", method="POST", data=payload)
            print(json.dumps(res, indent=2))
        else:
            print("Unknown command:", cmd)
    except urllib.error.HTTPError as exc:
        print(f"HTTP Error {exc.code}: {exc.reason}", file=sys.stderr)
        return 1

    return 0
