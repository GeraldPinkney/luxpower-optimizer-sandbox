#!/usr/bin/env python3
"""LuxPower Cloud API to Home Assistant REST Sync Service.

Fetches live telemetry from server.luxpowertek.com and updates Home Assistant
sensors via Home Assistant REST API (http://192.168.178.84/api/states/).
"""

import http.cookiejar
import json
import os
import sys
import urllib.parse
import urllib.request

HA_ENV_FILE = "/opt/data/.homeassistant.env"

LOGIN_URL = "https://eu.luxpowertek.com/WManage/web/login"
RUNTIME_API = "https://server.luxpowertek.com/WManage/api/inverter/getInverterRuntime"
INFO_API = "https://server.luxpowertek.com/WManage/api/inverter/getInverterInfo"

USERNAME = os.environ.get("LUX_USER", "Gerald Pinkey")
PASSWORD = os.environ.get("LUX_PASS", "17BensonCloseNew")
INVERTER_SN = os.environ.get("LUX_SERIAL", "2232005016")

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"

def get_ha_config():
    config = {"url": "http://192.168.178.84", "token": ""}
    if os.path.exists(HA_ENV_FILE):
        with open(HA_ENV_FILE) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    k, v = line.split('=', 1)
                    if k.strip() == 'HA_URL':
                        config['url'] = v.strip()
                    elif k.strip() == 'HA_TOKEN':
                        config['token'] = v.strip()
    return config

def post_lux(opener, url, data):
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"User-Agent": UA,
                                          "Content-Type": "application/x-www-form-urlencoded"})
    with opener.open(req, timeout=15) as resp:
        return json.loads(resp.read().decode())

def publish_mqtt_sensor(ha_config, object_id, state_val, config_attrs):
    """Publish one sensor to HA over MQTT: discovery config first, then live state.
    """
    base_url = ha_config['url'].rstrip('/')
    token = ha_config['token']
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    # 1. Register MQTT Discovery Config
    unique_id = f"{object_id}_2232005016"
    disc_topic = f"homeassistant/sensor/{object_id}/config"
    state_topic = f"homeassistant/sensor/{object_id}/state"

    disc_payload = {
        "topic": disc_topic,
        "payload": json.dumps({
            "name": config_attrs.get("friendly_name", object_id),
            "unique_id": unique_id,
            "state_topic": state_topic,
            "unit_of_measurement": config_attrs.get("unit_of_measurement"),
            "device_class": config_attrs.get("device_class"),
            "state_class": config_attrs.get("state_class"),
            "icon": config_attrs.get("icon"),
            "device": {
                "identifiers": ["luxpower_inverter_2232005016"],
                "name": "LuxPower Inverter",
                "manufacturer": "LuxPowerTek",
                "model": "Hybrid Solar Inverter",
                "serial_number": "2232005016"
            }
        }),
        "retain": True
    }

    try:
        req_disc = urllib.request.Request(f"{base_url}/api/services/mqtt/publish",
                                           data=json.dumps(disc_payload).encode(),
                                           headers=headers, method="POST")
        with urllib.request.urlopen(req_disc, timeout=10) as res:
            pass
    except Exception as e:
        print(f"Warning: Failed MQTT discovery for {object_id}: {e}", file=sys.stderr)

    # 2. Publish Live State
    state_payload = {
        "topic": state_topic,
        "payload": str(state_val),
        "retain": True
    }
    try:
        req_state = urllib.request.Request(f"{base_url}/api/services/mqtt/publish",
                                            data=json.dumps(state_payload).encode(),
                                            headers=headers, method="POST")
        with urllib.request.urlopen(req_state, timeout=10) as res:
            pass
    except Exception as e:
        print(f"Warning: Failed MQTT state publish for {object_id}: {e}", file=sys.stderr)

def update_ha_sensor(ha_config, entity_id, state_val, attributes=None):
    # 1. Update REST API state object with unique_id in attributes
    """Set a Home Assistant entity's state and attributes over the REST API.
    """
    attrs = attributes or {}
    object_id = entity_id.split(".")[-1]
    attrs["unique_id"] = f"{object_id}_2232005016"

    # 2. Publish MQTT Auto-Discovery
    publish_mqtt_sensor(ha_config, object_id, state_val, attrs)

    url = f"{ha_config['url'].rstrip('/')}/api/states/{entity_id}"
    payload = json.dumps({
        "state": str(state_val),
        "attributes": attrs
    }).encode('utf-8')

    headers = {
        "Authorization": f"Bearer {ha_config['token']}",
        "Content-Type": "application/json"
    }

    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            return res.status in (200, 201)
    except Exception as e:
        print(f"Failed to update HA entity {entity_id}: {e}", file=sys.stderr)
        return False

def sync_luxpower():
    """Poll the inverter's event log and mirror its telemetry into HA as sensors.
    """
    ha_cfg = get_ha_config()
    if not ha_cfg['token']:
        print("ERROR: Missing HA_TOKEN in /opt/data/.homeassistant.env", file=sys.stderr)
        return False

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    # 1. Login to LuxPower Portal
    login_body = urllib.parse.urlencode({"account": USERNAME, "password": PASSWORD}).encode()
    login_req = urllib.request.Request(LOGIN_URL, data=login_body, method="POST",
                                       headers={"User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"})
    with opener.open(login_req, timeout=15) as resp:
        resp.read()

    # 2. Fetch Runtime Telemetry
    data = post_lux(opener, RUNTIME_API, {"serialNum": INVERTER_SN})
    if not data.get("success"):
        print(f"ERROR: LuxPower API returned failure: {data}", file=sys.stderr)
        return False

    # 3. Map & Push to Home Assistant
    sensors = [
        ("sensor.luxpower_battery_soc", data.get("soc", 0), {
            "friendly_name": "LuxPower Battery SOC",
            "unit_of_measurement": "%",
            "device_class": "battery",
            "state_class": "measurement",
            "icon": "mdi:battery-high"
        }),
        ("sensor.luxpower_solar_power", data.get("ppv", 0), {
            "friendly_name": "LuxPower Solar Generation",
            "unit_of_measurement": "W",
            "device_class": "power",
            "state_class": "measurement",
            "icon": "mdi:solar-power"
        }),
        ("sensor.luxpower_grid_export", data.get("pToGrid", 0), {
            "friendly_name": "LuxPower Grid Export Power",
            "unit_of_measurement": "W",
            "device_class": "power",
            "state_class": "measurement",
            "icon": "mdi:transmission-tower-export"
        }),
        ("sensor.luxpower_grid_import", data.get("pToUser", 0), {
            "friendly_name": "LuxPower Grid Import Power",
            "unit_of_measurement": "W",
            "device_class": "power",
            "state_class": "measurement",
            "icon": "mdi:transmission-tower-import"
        }),
        ("sensor.luxpower_battery_voltage", (data.get("vBat", 0) or 0) / 10.0, {
            "friendly_name": "LuxPower Battery Voltage",
            "unit_of_measurement": "V",
            "device_class": "voltage",
            "state_class": "measurement",
            "icon": "mdi:sine-wave"
        }),
        ("sensor.luxpower_home_consumption", data.get("consumptionPower", 0), {
            "friendly_name": "LuxPower Home Load Consumption",
            "unit_of_measurement": "W",
            "device_class": "power",
            "state_class": "measurement",
            "icon": "mdi:home-lightning"
        }),
        ("sensor.luxpower_inverter_status", data.get("statusText", "unknown"), {
            "friendly_name": "LuxPower Inverter Status",
            "icon": "mdi:solar-panel-large",
            "fault_code": data.get("faultCode", 0),
            "warning_code": data.get("warningCode", 0),
            "fw_code": data.get("fwCode", ""),
            "serial_num": INVERTER_SN
        })
    ]

    success_count = 0
    for entity_id, val, attrs in sensors:
        if update_ha_sensor(ha_cfg, entity_id, val, attrs):
            success_count += 1

    return success_count == len(sensors)

if __name__ == "__main__":
    if sync_luxpower():
        print("LuxPower telemetry successfully synced to Home Assistant.")
        sys.exit(0)
    else:
        print("LuxPower telemetry sync completed with errors.", file=sys.stderr)
        sys.exit(1)
