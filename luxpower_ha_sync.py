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

import luxpower_common as lpc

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

# Shared with luxpower_optimizer.py and generate_solar_charts.py (luxpower_common).
# ha_endpoint() accepts this module's {'url','token'} shape as well as HA_URL/HA_TOKEN.
publish_mqtt_sensor = lpc.publish_mqtt_sensor
update_ha_sensor = lpc.update_ha_sensor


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
