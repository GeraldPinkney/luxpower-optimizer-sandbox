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

P-55: transient portal failures (HTTP 502 on getInverterRuntime, DNS failures,
login timeouts) are retried in-tick - three attempts, 0.5 s then 1.5 s backoff,
and a 75 s wall-clock deadline so a slow portal cannot overrun the next tick. Only
an exhausted ladder counts as a failed cycle, so a 502 burst no longer costs a
stale SoC reading. Credential errors (401/403) are not retried.
"""

import datetime
import json
import math
import os
import sqlite3
import sys
import time
import urllib.error

from luxpower import alerts as _alerts
from luxpower import common as lpc
from luxpower import config as _cfg
from luxpower import db as ldb
from luxpower import ha as _ha
from luxpower.clients import portal as _portal

SCHEMA_DRIFT_ALERT_JOB_ID = "ha_sync_schema_drift"

HA_ENV_FILE = _cfg.DEFAULT_HA_ENV_FILE

LOGIN_URL = _portal.DEFAULT_LOGIN_URL
RUNTIME_API = _portal.DEFAULT_RUNTIME_API
INFO_API = _portal.DEFAULT_INFO_API


def portal_credentials():
    """Portal login, resolved at call time from the configured portal env file (mode 600).

    Import must not need credentials: tools and tests import this module, and a
    missing file should cost one clear cron line, not an import traceback.
    """
    return _portal.load_portal_credentials()


INVERTER_SN = os.environ.get("LUX_SERIAL", _cfg.DEFAULT_INVERTER_SERIAL)

UA = _portal.DEFAULT_USER_AGENT

# Consecutive rejected reads before one notice is emitted (2-min job: ~6 minutes).
REJECT_ALERT_AFTER = int(os.environ.get("LUXPOWER_SYNC_ALERT_AFTER", "3"))

# P-55: bounded retry for transient portal failures. The job ticks every 2 minutes,
# so the whole attempt ladder has to finish well inside a tick: three attempts with
# sub-2s backoff, and a wall-clock deadline that abandons the ladder rather than
# overrunning the next tick.
RETRY_ATTEMPTS = int(os.environ.get("LUXPOWER_SYNC_ATTEMPTS", "3"))
RETRY_BACKOFF_S = (0.5, 1.5)
RETRY_DEADLINE_S = float(os.environ.get("LUXPOWER_SYNC_RETRY_DEADLINE", "75"))
PORTAL_CALL_TIMEOUT_S = 15.0
HA_PUBLISH_TIMEOUT_S = 10.0


def _pass_deadline_s() -> float:
    """Resolve overall ha_sync pass deadline (s), defaulting to RETRY_DEADLINE_S (75 s)."""
    raw = os.environ.get("LUXPOWER_SYNC_DEADLINE_S")
    if raw is not None and raw.strip():
        return float(raw)
    return float(RETRY_DEADLINE_S)


# Portal failures seen in the wild: HTTP 502 on getInverterRuntime (8 in one 24 h,
# seven of them in a 2 h 36 m burst on 9 Nov), DNS resolution failures, read
# timeouts on login. Those are worth retrying. A 401/403 is a credential problem
# and a 400 is a malformed request - retrying either just burns the tick.
TRANSIENT_HTTP_CODES = frozenset({408, 425, 429, 500, 502, 503, 504, 522, 524})

# Every field this module publishes, plus the status fields, must be present for a
# read to count. A real payload carries all of them (checked live 9 Nov 2026);
# a partial body means the portal dropped part of the response.
REQUIRED_RUNTIME_FIELDS = ("soc", "vBat", "ppv", "pToGrid", "pToUser", "consumptionPower", "statusText")

STATE_FILE = os.environ.get(
    "LUXPOWER_SYNC_STATE",
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), ".luxpower_sync_state.json"
    ),
)


def get_ha_config(ha_env_file=None):
    path = _cfg.ha_env_file(ha_env_file, module_value=HA_ENV_FILE)
    env = _ha.load_ha_env(path)
    return {
        "url": env.get("HA_URL") or _ha.DEFAULT_HA_URL,
        "token": env.get("HA_TOKEN") or "",
    }


def post_lux(opener, url, data, *, timeout=PORTAL_CALL_TIMEOUT_S):
    return _portal.post_json(opener, url, data, timeout=timeout, user_agent=UA)


# Shared with luxpower_optimizer.py and generate_solar_charts.py (luxpower.ha).
# ha_endpoint() accepts this module's {'url','token'} shape as well as HA_URL/HA_TOKEN.
publish_mqtt_sensor = _ha.publish_mqtt_sensor
update_ha_sensor = _ha.update_ha_sensor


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
    if not math.isfinite(soc) or soc < 0 or soc > 100:
        return False, "soc_out_of_range"
    if soc == 0 and vbat == 0:
        return False, "all_zero"
    return True, "ok"


class FetchFailed(Exception):
    """A read that could not be completed after the bounded retry ladder.

    Carries the human-readable reason (e.g. ``transport:HTTP 502``) and how many
    attempts were made, so the state file and the alert say what actually failed
    instead of just "the sync broke".
    """

    def __init__(self, reason, attempts):
        super().__init__(reason)
        self.reason = reason
        self.attempts = attempts


def _describe(exc):
    """Short, greppable reason for a failed transport attempt."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"transport:HTTP {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, TimeoutError):
            return "transport:timeout"
        if reason is not None:
            return f"transport:{type(reason).__name__}"
        return "transport:URLError"
    if isinstance(exc, json.JSONDecodeError):
        return "transport:non-json"
    return f"transport:{type(exc).__name__}"


def _is_transient(exc):
    """Retry portal outages, DNS failures and timeouts - not credential errors."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in TRANSIENT_HTTP_CODES
    if isinstance(exc, urllib.error.URLError):
        return True  # DNS failure, refused connection, TLS, socket timeout
    return isinstance(exc, (TimeoutError, ConnectionError, json.JSONDecodeError))


def fetch_with_retry(fetch, attempts=None, deadline_s=None, sleep=time.sleep, monotonic=time.monotonic):
    """Run *fetch* with a bounded retry ladder. Returns (payload, attempts_used).

    Stops early on a non-transient error (401/403/400 - retrying cannot help) and
    when the next backoff would push past *deadline_s*, so a slow portal cannot
    make one tick overrun the next. Raises FetchFailed with the reason and the
    number of attempts actually made.
    """
    attempts = attempts or RETRY_ATTEMPTS
    deadline_s = RETRY_DEADLINE_S if deadline_s is None else deadline_s
    start = monotonic()
    used = 0
    last = None
    for attempt in range(1, attempts + 1):
        used = attempt
        try:
            return fetch(), used
        except Exception as exc:  # noqa: BLE001 - classified below
            last = exc
            if not _is_transient(exc) or attempt == attempts:
                break
            delay = RETRY_BACKOFF_S[min(attempt - 1, len(RETRY_BACKOFF_S) - 1)]
            if monotonic() - start + delay > deadline_s:
                break
            sleep(delay)
    raise FetchFailed(_describe(last), used)


def load_state():
    """The sync state, from the store (TASK-55: there is no state file)."""
    try:
        return lpc.db_sync_state() or {}
    except Exception as exc:  # noqa: BLE001  # boundary fallback/logging
        print(f"Warning: sync state unreadable ({exc})", file=sys.stderr)
        lpc.log_event("WARNING", "sync_state_unreadable", error=str(exc))
        return {}


def save_state(state):
    """Persist the sync state to the store.

    TASK-54: the JSON file is no longer written - the store is the only writer, and
    `db_mirror_sync_state` raises if the write does not land. `load_state` still takes
    a path because the read side keeps the csv/sqlite switch until TASK-55.
    """
    lpc.db_mirror_sync_state(state)


def next_state(state, usable, reason, now_iso, soc=None, attempts=None):
    """Advance the rejection counter.

    Returns (state, event). event is None (silent), ("alert", n) the first time
    the counter reaches REJECT_ALERT_AFTER in one episode, or ("recovered", n)
    once when a usable read follows a rejected streak that had alerted.
    """
    state = dict(state or {})
    if usable:
        streak = int(state.get("consecutive_rejections") or 0)
        alerted = bool(state.get("alert_sent"))
        state.update(
            {
                "consecutive_rejections": 0,
                "alert_sent": False,
                "last_reason": "",
                "last_good_at": now_iso,
            }
        )
        if soc is not None:
            state["last_good_soc"] = soc
        if attempts is not None:
            state["last_attempts"] = attempts
        return state, (("recovered", streak) if (alerted and streak) else None)
    streak = int(state.get("consecutive_rejections") or 0) + 1
    state["consecutive_rejections"] = streak
    state["last_reason"] = reason
    state["last_rejected_at"] = now_iso
    if attempts is not None:
        state["last_attempts"] = attempts
    if streak >= REJECT_ALERT_AFTER and not state.get("alert_sent"):
        state["alert_sent"] = True
        return state, ("alert", streak)
    return state, None


def format_event(event, state=None):
    """One line of stdout for an event, or '' when there is nothing to report."""
    if not event:
        return ""
    kind, streak = event
    reason = (state or {}).get("last_reason") or "unknown"
    if kind == "alert":
        return (
            f"⚠️ LuxPower HA sync: {streak} consecutive reads rejected "
            f"(last: {reason}) — no data written; HA sensors hold the last good value."
        )
    return f"✅ LuxPower HA sync recovered after {streak} rejected read(s); sensors updating again."


def _fetch_runtime_http(*, deadline=None, monotonic=time.monotonic):
    """Login and return the raw getInverterRuntime body, respecting optional pass deadline."""
    opener = _portal.build_opener()
    user, password = portal_credentials()

    def _call_budget(stage: str) -> float:
        if deadline is None:
            return PORTAL_CALL_TIMEOUT_S
        rem = deadline - monotonic()
        if rem <= 0.0:
            raise TimeoutError(f"ha_sync pass deadline exceeded before portal {stage}")
        return min(PORTAL_CALL_TIMEOUT_S, rem)

    _portal.login_web(
        opener,
        user,
        password,
        login_url=LOGIN_URL,
        timeout=_call_budget("login"),
        user_agent=UA,
    )
    return post_lux(
        opener,
        RUNTIME_API,
        {"serialNum": INVERTER_SN},
        timeout=_call_budget("runtime"),
    )


def _call_update_ha_sensor(ha_cfg, entity_id, val, attrs, *, timeout):
    """Invoke update_ha_sensor with timeout, tolerating 4-arg test monkeypatches (#87)."""
    try:
        return update_ha_sensor(ha_cfg, entity_id, val, attrs, timeout=timeout)
    except TypeError as exc:
        if "timeout" not in str(exc):
            raise
        return update_ha_sensor(ha_cfg, entity_id, val, attrs)


_BMS_QUALITY = {
    "failed": (1, "BMS_DOWN"),
    "ok": (0, "OK"),
    "unknown": (None, "UNKNOWN"),
}


def _bms_link(data):
    """Decode BMS communication state from runtime payload `warningCode` bit 0."""
    raw = data.get("warningCode") if isinstance(data, dict) else None
    if raw is None or isinstance(raw, bool):
        return "unknown", ""
    try:
        code = int(float(raw))
    except (TypeError, ValueError, OverflowError):
        return "unknown", ""
    if code & 1:
        return "failed", "battery communication failure (W000)"
    return "ok", ""


def _soc_history_row(data, now=None, bms_state=None):
    """Build one `soc_history` row dict for a usable 2-minute sync sample."""
    when = now or datetime.datetime.now(datetime.UTC)
    if bms_state is None:
        bms_state, _ = _bms_link(data)
    is_held, data_quality = _BMS_QUALITY.get(bms_state, (None, "UNKNOWN"))
    return {
        "timestamp": when.isoformat(timespec="seconds"),
        "sample_source": "ha_sync",
        "operating_day": lpc.operating_day_for(when).isoformat(),
        "inverter_sn": INVERTER_SN,
        "physical_soc": float(data["soc"]),
        "virtual_soc": None,
        "drift_pct": None,
        "calibration_triggered": None,
        "is_held": is_held,
        "fresh_seconds": None,
        "data_quality": data_quality,
    }


def _check_schema_version_drift(now_dt):
    """Verify `pragma user_version == ldb.SCHEMA_VERSION` strictly read-only.

    On mismatch, never auto-migrates and never writes to the mismatched DB: emits
    a file-backed deduplicated alert via `luxpower.alerts` and returns False.
    """
    target = ldb.db_path()
    if not os.path.isfile(target):
        return True
    try:
        con = ldb.connect_readonly(target)
    except sqlite3.Error:
        return True
    try:
        row = con.execute("pragma user_version").fetchone()
        actual_ver = int(row[0]) if row else 0
    except sqlite3.Error:
        return True
    finally:
        con.close()

    expected_ver = ldb.SCHEMA_VERSION
    if actual_ver == expected_ver:
        _alerts.evaluate_job_alert_state(SCHEMA_DRIFT_ALERT_JOB_ID, "ok", now=now_dt)
        return True

    msg = (
        f"database at {target} is schema v{actual_ver}, expected v{expected_ver}; run 'python3 -m luxpower.db migrate'"
    )
    print(f"ERROR: LuxPower schema drift detected: {msg}", file=sys.stderr)
    lpc.log_event(
        "WARNING",
        "schema_version_drift",
        actual_version=actual_ver,
        expected_version=expected_ver,
        db_path=target,
        remediation="python3 -m luxpower.db migrate",
    )
    decision = _alerts.evaluate_job_alert_state(SCHEMA_DRIFT_ALERT_JOB_ID, "failed", now=now_dt)
    if decision.get("action") == "emit":
        _alerts.emit_alert(
            job_id=SCHEMA_DRIFT_ALERT_JOB_ID,
            severity="WARNING",
            message=msg,
            status="schema_version_drift",
            now=now_dt,
            dispatch_push=bool(decision.get("dispatch_push")),
        )
    return False


def sync_luxpower(
    state_path=None,
    now=None,
    fetch=None,
    ha_env_file=None,
    *,
    deadline_s=None,
    monotonic=time.monotonic,
):
    """Poll once and mirror telemetry into HA.

    Returns (ok, event, state) where ok is False only for a hard failure (no HA token,
    schema drift, publish failure, or pass deadline expiry). A rejected read is a
    successful run with nothing to write. `fetch` is an injection seam for tests
    (defaults to the real portal call).
    """
    pass_start = monotonic()
    pass_budget = _pass_deadline_s() if deadline_s is None else float(deadline_s)
    pass_deadline = pass_start + pass_budget

    ha_cfg = get_ha_config() if ha_env_file is None else get_ha_config(ha_env_file=ha_env_file)
    if not ha_cfg["token"]:
        env_path = _cfg.ha_env_file(ha_env_file, module_value=HA_ENV_FILE)
        print(f"ERROR: Missing HA_TOKEN in {env_path}", file=sys.stderr)
        lpc.log_event("ERROR", "ha_token_missing", env_file=env_path)
        return False, None, {}

    now_dt = now or datetime.datetime.now(datetime.UTC)
    if not _check_schema_version_drift(now_dt):
        return False, None, {}

    fetch_fn = (
        fetch if fetch is not None else (lambda: _fetch_runtime_http(deadline=pass_deadline, monotonic=monotonic))
    )
    try:
        data, attempts = fetch_with_retry(
            fetch_fn,
            deadline_s=pass_budget,
            monotonic=monotonic,
        )
        usable, reason = runtime_is_usable(data)
    except FetchFailed as exc:
        # Retry ladder exhausted: treat it exactly like a rejected read - count it,
        # publish nothing, alert only once the streak is real.
        data, attempts, usable, reason = {}, exc.attempts, False, exc.reason

    stamp = now_dt.isoformat(timespec="seconds")
    state = load_state()
    state, event = next_state(state, usable, reason, stamp, soc=data.get("soc") if usable else None, attempts=attempts)
    save_state(state)

    if not usable:
        # Nothing is published: HA keeps the last good value (P-58).
        sys.stderr.write(f"LuxPower read rejected ({reason}) after {attempts} attempt(s); nothing written to HA.\n")
        lpc.log_event(
            "WARNING",
            "read_rejected",
            reason=reason,
            attempts=attempts,
            consecutive_rejections=state.get("consecutive_rejections"),
        )
        return True, event, state

    bms_state, bms_meaning = _bms_link(data)

    # 3. Map & Push to Home Assistant
    sensors = [
        (
            "sensor.luxpower_battery_soc",
            data.get("soc"),
            {
                "friendly_name": "LuxPower Battery SOC",
                "unit_of_measurement": "%",
                "device_class": "battery",
                "state_class": "measurement",
                "icon": "mdi:battery-high",
                "estimate": bms_state == "failed",
            },
        ),
        (
            "sensor.luxpower_solar_power",
            data.get("ppv"),
            {
                "friendly_name": "LuxPower Solar Generation",
                "unit_of_measurement": "W",
                "device_class": "power",
                "state_class": "measurement",
                "icon": "mdi:solar-power",
            },
        ),
        (
            "sensor.luxpower_grid_export",
            data.get("pToGrid"),
            {
                "friendly_name": "LuxPower Grid Export Power",
                "unit_of_measurement": "W",
                "device_class": "power",
                "state_class": "measurement",
                "icon": "mdi:transmission-tower-export",
            },
        ),
        (
            "sensor.luxpower_grid_import",
            data.get("pToUser"),
            {
                "friendly_name": "LuxPower Grid Import Power",
                "unit_of_measurement": "W",
                "device_class": "power",
                "state_class": "measurement",
                "icon": "mdi:transmission-tower-import",
            },
        ),
        (
            "sensor.luxpower_battery_voltage",
            (data.get("vBat") or 0) / 10.0,
            {
                "friendly_name": "LuxPower Battery Voltage",
                "unit_of_measurement": "V",
                "device_class": "voltage",
                "state_class": "measurement",
                "icon": "mdi:sine-wave",
            },
        ),
        (
            "sensor.luxpower_home_consumption",
            data.get("consumptionPower"),
            {
                "friendly_name": "LuxPower Home Load Consumption",
                "unit_of_measurement": "W",
                "device_class": "power",
                "state_class": "measurement",
                "icon": "mdi:home-lightning",
            },
        ),
        (
            "sensor.luxpower_inverter_status",
            data.get("statusText"),
            {
                "friendly_name": "LuxPower Inverter Status",
                "icon": "mdi:solar-panel-large",
                "fault_code": data.get("faultCode", 0),
                "warning_code": data.get("warningCode", 0),
                "fw_code": data.get("fwCode", ""),
                "serial_num": INVERTER_SN,
            },
        ),
        (
            "sensor.luxpower_battery_comms",
            bms_state,
            {
                "friendly_name": "LuxPower Battery Comms",
                "icon": "mdi:battery-heart-variant",
                "warning_code": data.get("warningCode"),
                "fault_code": data.get("faultCode"),
                "battery_color": data.get("batteryColor"),
                "status_text": data.get("statusText"),
                "warning_meaning": bms_meaning,
            },
        ),
    ]

    success_count = 0
    deadline_expired = False
    for entity_id, val, attrs in sensors:
        remaining = pass_deadline - monotonic()
        if remaining <= 0.0:
            deadline_expired = True
            print(
                f"Warning: ha_sync pass deadline expired before publishing {entity_id} "
                f"({success_count}/{len(sensors)} published)",
                file=sys.stderr,
            )
            lpc.log_event(
                "WARNING",
                "sync_pass_deadline_expired",
                published=success_count,
                sensors=len(sensors),
                next_entity=entity_id,
            )
            break
        if _call_update_ha_sensor(
            ha_cfg,
            entity_id,
            val,
            attrs,
            timeout=min(HA_PUBLISH_TIMEOUT_S, remaining),
        ):
            success_count += 1

    soc_history_ok = True
    try:
        ldb.write("soc_history", [_soc_history_row(data, now=now_dt, bms_state=bms_state)])
    except Exception as exc:  # noqa: BLE001  # boundary fallback/logging
        soc_history_ok = False
        print(f"Warning: soc_history write failed ({exc})", file=sys.stderr)
        lpc.log_event("WARNING", "soc_history_write_failed", error=str(exc))

    ok = (not deadline_expired) and (success_count == len(sensors))
    # TASK-32: the run record. Silent on success to the scheduler, but a healthy run
    # still leaves evidence here - the fault on 11 Nov looked identical to a healthy
    # sync from the outside because nothing recorded the values that were published.
    lpc.log_event(
        "INFO",
        "sync_run",
        ok=ok,
        soc=data.get("soc"),
        vbat=(data.get("vBat") or 0) / 10.0,
        ppv=data.get("ppv"),
        status=data.get("statusText"),
        published=success_count,
        sensors=len(sensors),
        attempts=attempts,
        deadline_expired=deadline_expired,
        soc_history_ok=soc_history_ok,
    )
    return ok, event, state


def run_cli(fetch=None, ha_env_file=None):
    """CLI entry point: silent on success, one line per alert/recovery, 1 on hard failure."""
    if fetch is None:
        # Fail once, loudly, before any portal call: an empty password would be
        # read as a rejection and counted toward the alert streak instead.
        try:
            portal_credentials()
        except lpc.CredentialError as exc:
            print(f"LuxPower HA sync: {exc}", file=sys.stderr)
            lpc.log_event("ERROR", "portal_credentials_unusable", error=str(exc))
            return 2
    ok, event, state = sync_luxpower(fetch=fetch, ha_env_file=ha_env_file)
    if event:
        kind, streak = event
        lpc.log_event(
            "WARNING",
            "alert_emitted",
            kind=kind,
            streak=streak,
            reason=state.get("last_reason") or None,
            text=format_event(event, state),
        )
        print(format_event(event, state))
    if ok:
        # Silent on success: this job runs every 2 minutes with Telegram delivery,
        # so a per-run confirmation line is a message every 2 minutes. Only the
        # once-per-episode alert/recovery lines above are worth sending.
        return 0
    print("LuxPower telemetry sync completed with errors.", file=sys.stderr)
    lpc.log_event("ERROR", "sync_completed_with_errors")
    return 1
