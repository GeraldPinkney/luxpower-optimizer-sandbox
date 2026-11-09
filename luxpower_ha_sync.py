#!/usr/bin/env python3
"""LuxPower Cloud API to Home Assistant REST Sync Service.

Fetches live telemetry from server.luxpowertek.com and updates Home Assistant
sensors via Home Assistant REST API (http://192.168.178.84/api/states/).

P-58: an empty read is not a measurement. The portal answers HTTP 200 with
`success: true` and a zeroed/partial body when its data plane drops the request
(eight HTTP 502s on 9 Nov recovered into reads that would have published SoC 0 %
and 0.0 V for three minutes, and three such 3-minute placeholders were recorded
on 6/8 Nov). A payload that is missing published fields, or reports SoC 0 % with
0.0 V, is treated as a failed read: nothing is written, HA keeps the last good
value, and a notice is emitted only once per episode (on the third consecutive
rejection) plus one recovery line when a real read returns - the same
once-per-condition contract as luxpower_watch.py.
"""

import contextlib
import datetime
import http.cookiejar
import json
import os
import sys
import tempfile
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

# Consecutive rejected reads before one notice is emitted (2-min job: ~6 minutes).
REJECT_ALERT_AFTER = int(os.environ.get("LUXPOWER_SYNC_ALERT_AFTER", "3"))

# Every field this module publishes, plus the status fields, must be present for a
# read to count. A real payload carries all of them (checked live 9 Nov 2026);
# a partial body means the portal dropped part of the response.
REQUIRED_RUNTIME_FIELDS = ("soc", "vBat", "ppv", "pToGrid", "pToUser",
                           "consumptionPower", "statusText")

STATE_FILE = os.environ.get(
    "LUXPOWER_SYNC_STATE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), ".luxpower_sync_state.json"))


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


def runtime_is_usable(data):
    """(usable, reason) for a getInverterRuntime response body.

    Rejects, in order: a non-dict body, `success: false`, a payload missing any
    published field, non-numeric SoC, an out-of-range SoC, and the all-zero
    placeholder (SoC 0 with 0.0 V) that an empty read produces. A genuinely flat
    battery still reports a pack voltage, so 0 V is evidence of no measurement
    rather than of an empty battery.
    """
    if not isinstance(data, dict):
        return False, "no_payload"
    if not data.get("success"):
        return False, "api_failure"
    missing = [field for field in REQUIRED_RUNTIME_FIELDS if field not in data]
    if missing:
        return False, "missing:" + ",".join(missing)
    try:
        soc = float(data["soc"])
        vbat = float(data["vBat"] or 0)
    except (TypeError, ValueError):
        return False, "unparseable"
    if soc < 0 or soc > 100:
        return False, "soc_out_of_range"
    if soc == 0 and vbat == 0:
        return False, "all_zero"
    return True, "ok"


def load_state(path=None):
    path = path or STATE_FILE
    try:
        with open(path) as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state, path=None):
    path = path or STATE_FILE
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".luxpower_sync_state.", dir=directory)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def next_state(state, usable, reason, now_iso, soc=None):
    """Advance the rejection counter.

    Returns (state, event). event is None (silent), ("alert", n) the first time
    the counter reaches REJECT_ALERT_AFTER in one episode, or ("recovered", n)
    once when a usable read follows a rejected streak that had alerted.
    """
    state = dict(state or {})
    if usable:
        streak = int(state.get("consecutive_rejections") or 0)
        alerted = bool(state.get("alert_sent"))
        state.update({
            "consecutive_rejections": 0,
            "alert_sent": False,
            "last_reason": "",
            "last_good_at": now_iso,
        })
        if soc is not None:
            state["last_good_soc"] = soc
        return state, (("recovered", streak) if (alerted and streak) else None)
    streak = int(state.get("consecutive_rejections") or 0) + 1
    state["consecutive_rejections"] = streak
    state["last_reason"] = reason
    state["last_rejected_at"] = now_iso
    if streak >= REJECT_ALERT_AFTER and not state.get("alert_sent"):
        state["alert_sent"] = True
        return state, ("alert", streak)
    return state, None


def format_event(event):
    """One line of stdout for an event, or '' when there is nothing to report."""
    if not event:
        return ""
    kind, streak = event
    if kind == "alert":
        return (f"⚠️ LuxPower HA sync: {streak} consecutive empty reads rejected "
                f"(no data written; HA sensors hold the last good value).")
    return (f"✅ LuxPower HA sync recovered after {streak} rejected read(s); "
            f"sensors updating again.")


def _fetch_runtime_http():
    """Login and return the raw getInverterRuntime body."""
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    # 1. Login to LuxPower Portal
    login_body = urllib.parse.urlencode({"account": USERNAME, "password": PASSWORD}).encode()
    login_req = urllib.request.Request(LOGIN_URL, data=login_body, method="POST",
                                       headers={"User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"})
    with opener.open(login_req, timeout=15) as resp:
        resp.read()

    # 2. Fetch Runtime Telemetry
    return post_lux(opener, RUNTIME_API, {"serialNum": INVERTER_SN})


def sync_luxpower(state_path=None, now=None, fetch=None):
    """Poll once and mirror telemetry into HA.

    Returns (ok, event) where ok is False only for a hard failure (no HA token,
    login/HTTP error). A rejected read is a successful run with nothing to write.
    `fetch` is an injection seam for tests (defaults to the real portal call).
    """
    ha_cfg = get_ha_config()
    if not ha_cfg['token']:
        print("ERROR: Missing HA_TOKEN in /opt/data/.homeassistant.env", file=sys.stderr)
        return False, None

    data = fetch() if fetch is not None else _fetch_runtime_http()

    usable, reason = runtime_is_usable(data)
    stamp = (now or datetime.datetime.now(datetime.timezone.utc)).isoformat(timespec="seconds")
    state = load_state(state_path)
    state, event = next_state(state, usable, reason, stamp,
                              soc=data.get("soc") if usable else None)
    save_state(state, state_path)

    if not usable:
        # Nothing is published: HA keeps the last good value (P-58).
        sys.stderr.write(f"LuxPower read rejected ({reason}); nothing written to HA.\n")
        return True, event

    # 3. Map & Push to Home Assistant
    sensors = [
        ("sensor.luxpower_battery_soc", data.get("soc"), {
            "friendly_name": "LuxPower Battery SOC",
            "unit_of_measurement": "%",
            "device_class": "battery",
            "state_class": "measurement",
            "icon": "mdi:battery-high"
        }),
        ("sensor.luxpower_solar_power", data.get("ppv"), {
            "friendly_name": "LuxPower Solar Generation",
            "unit_of_measurement": "W",
            "device_class": "power",
            "state_class": "measurement",
            "icon": "mdi:solar-power"
        }),
        ("sensor.luxpower_grid_export", data.get("pToGrid"), {
            "friendly_name": "LuxPower Grid Export Power",
            "unit_of_measurement": "W",
            "device_class": "power",
            "state_class": "measurement",
            "icon": "mdi:transmission-tower-export"
        }),
        ("sensor.luxpower_grid_import", data.get("pToUser"), {
            "friendly_name": "LuxPower Grid Import Power",
            "unit_of_measurement": "W",
            "device_class": "power",
            "state_class": "measurement",
            "icon": "mdi:transmission-tower-import"
        }),
        ("sensor.luxpower_battery_voltage", (data.get("vBat") or 0) / 10.0, {
            "friendly_name": "LuxPower Battery Voltage",
            "unit_of_measurement": "V",
            "device_class": "voltage",
            "state_class": "measurement",
            "icon": "mdi:sine-wave"
        }),
        ("sensor.luxpower_home_consumption", data.get("consumptionPower"), {
            "friendly_name": "LuxPower Home Load Consumption",
            "unit_of_measurement": "W",
            "device_class": "power",
            "state_class": "measurement",
            "icon": "mdi:home-lightning"
        }),
        ("sensor.luxpower_inverter_status", data.get("statusText"), {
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

    return success_count == len(sensors), event


def run_cli(fetch=None):
    """CLI entry point: silent on success, one line per alert/recovery, 1 on hard failure."""
    ok, event = sync_luxpower(fetch=fetch)
    if event:
        print(format_event(event))
    if ok:
        # Silent on success: this job runs every 2 minutes with Telegram delivery,
        # so a per-run confirmation line is a message every 2 minutes. Only the
        # once-per-episode alert/recovery lines above are worth sending.
        return 0
    print("LuxPower telemetry sync completed with errors.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(run_cli())
