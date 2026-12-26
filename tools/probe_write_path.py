#!/usr/bin/env python3
"""S2.7 first action: prove whether the cloud write path works for this account.

Answers one question - can our `VIEWER` account modify the inverter through the
cloud API - using the lowest-impact write available.

What it writes: `HOLD_AC_CHARGE_SOC_LIMIT`, set to the value it already holds,
so the delivered configuration is unchanged. That parameter is only consulted
during the AC charge window (02:00-05:00 on this inverter), so a probe run
outside those hours cannot alter behaviour even if the value did move.

Why read-back is mandatory: the reference client's docstring records that a
malformed write body is "rejected as a no-op" by the server, i.e. a write can
report success and change nothing. A success response alone proves nothing here,
so the probe re-reads the parameter afterwards and reports what it actually
found.

Audit: every attempt appends one JSON line to the live tree's
logs/luxpower_write_audit.log, so the first write this system ever made is
recorded whether it succeeded, was refused, or errored.

Usage:
    /opt/hermes/.venv/bin/python3 tools/probe_write_path.py          # dry report only
    /opt/hermes/.venv/bin/python3 tools/probe_write_path.py --execute
"""
import datetime
import http.cookiejar
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
from luxpower import common as lpc  # noqa: E402
from luxpower import wmanage_readonly as wm  # noqa: E402

AUDIT_LOG = "/opt/data/scripts/logs/luxpower_write_audit.log"
WRITE_PARAM = "HOLD_AC_CHARGE_SOC_LIMIT"
BASE_EU = "https://eu.luxpowertek.com"
BASE_CLUSTER = "https://server.luxpowertek.com"


def load_inverter_credentials():
    """Portal credentials from the 0600 env file (TASK-36).

    Used, never printed, never logged. This used to regex the literal out of
    luxpower_watch.py's source, which meant the secret could not be removed from
    the source without silently breaking the tool.
    """
    try:
        env = lpc.load_portal_env()
    except lpc.CredentialError as exc:
        raise SystemExit(f"REFUSING: {exc}") from None
    return env["LUX_USER"], env["LUX_PASS"]


def session(user, password, base):
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    body = urllib.parse.urlencode({"account": user, "password": password}).encode()
    req = urllib.request.Request(f"{base}/WManage/api/login", data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    raw = op.open(req, timeout=30).read().decode()
    return op, json.loads(raw), cj


def read_params(op, base, inverter_sn, start=0, count=127):
    body = urllib.parse.urlencode({
        "inverterSn": inverter_sn,
        "startRegister": start,
        "pointNumber": count,
        "autoRetry": "true",
    }).encode()
    req = urllib.request.Request(f"{base}/WManage/web/maintain/remoteRead/read", data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    raw = op.open(req, timeout=45).read().decode()
    return json.loads(raw)


def write_param(op, base, inverter_sn, param, value):
    body = urllib.parse.urlencode({
        "inverterSn": inverter_sn,
        "holdParam": param,
        "valueText": str(value),
        "clientType": "WEB",
        "remoteSetType": "NORMAL",
    }).encode()
    req = urllib.request.Request(f"{base}/WManage/web/maintain/remoteSet/write", data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        raw = op.open(req, timeout=45).read().decode()
        return {"http": 200, "body": raw}
    except urllib.error.HTTPError as e:
        return {"http": e.code, "body": e.read().decode(errors="replace")}


def audit(record):
    os.makedirs(os.path.dirname(AUDIT_LOG), exist_ok=True)
    record["at"] = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    with open(AUDIT_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, sort_keys=True) + "\n")


def charge_param_map(params):
    """Pull the AC-charge-related parameters out of a read response.

    The response is a flat {PARAM_NAME: value} object (plus a `valueFrame` blob
    carrying the raw register frame), so this is a key filter - not the parallel
    paramName/valueText arrays a first reading of the API doc suggests.
    """
    want = ("CHARGE", "SOC", "BATTERY_SOC", "DISCHG", "DISCHARGE", "FEED_IN", "FUNC_AC", "BIT_AC")
    return {k: v for k, v in params.items()
            if any(w in k for w in want) and not isinstance(v, (dict, list))}


def main():
    execute = "--execute" in sys.argv
    user, password = load_inverter_credentials()
    print(f"probe: {WRITE_PARAM} written back at its current value, parameter={WRITE_PARAM}")
    print(f"mode: {'EXECUTE (a write request will be sent)' if execute else 'REPORT ONLY (no write)'}")

    op, login, _ = session(user, password, BASE_EU)
    inverter_sn = None
    for plant in login.get("plants", []):
        for inv in plant.get("inverters", []):
            inverter_sn = inv["serialNum"]
    cluster_raw = login.get("reloginClusterUrl") or ""
    cluster_host = wm.extract_cluster_base(cluster_raw) if cluster_raw else BASE_CLUSTER
    print(f"inverter {inverter_sn}; cluster host {cluster_host}")

    # the cluster host needs its own session before plant data is served
    op, _, _ = session(user, password, cluster_host)

    before = charge_param_map(read_params(op, cluster_host, inverter_sn))
    current = before.get(WRITE_PARAM)
    print(f"\ncurrent {WRITE_PARAM} = {current}")
    print(f"current BIT_AC_CHARGE_TYPE = {before.get('BIT_AC_CHARGE_TYPE')} "
          f"(0 = by time); window "
          f"{before.get('HOLD_AC_CHARGE_START_HOUR')}:{before.get('HOLD_AC_CHARGE_START_MINUTE')}"
          f"-{before.get('HOLD_AC_CHARGE_END_HOUR')}:{before.get('HOLD_AC_CHARGE_END_MINUTE')}")
    if current is None:
        print("FAIL: could not read the target parameter - refusing to write blindly")
        return 1

    if not execute:
        print("\nREPORT ONLY. Re-run with --execute to send the write.")
        return 0

    resp = write_param(op, cluster_host, inverter_sn, WRITE_PARAM, current)
    try:
        parsed = json.loads(resp["body"])
    except ValueError:
        parsed = {"unparsed": resp["body"][:400]}

    ok_flag = parsed.get("success")
    print(f"\nwrite response: HTTP {resp['http']} success={ok_flag}")
    for k in ("message", "msg", "code", "info"):
        if parsed.get(k) not in (None, ""):
            print(f"  {k}: {parsed[k]}")
    if ok_flag is None and "unparsed" in parsed:
        print(f"  raw: {parsed['unparsed']}")

    after = charge_param_map(read_params(op, cluster_host, inverter_sn))
    now = after.get(WRITE_PARAM)
    print(f"read-back {WRITE_PARAM} = {now}")

    audit({
        "action": "probe_write_path",
        "parameter": WRITE_PARAM,
        "value_written": current,
        "before": current,
        "after": now,
        "http": resp["http"],
        "success_flag": ok_flag,
        "response": parsed,
        "inverter_sn": inverter_sn,
    })

    if resp["http"] == 200 and ok_flag:
        print("\nRESULT: the portal accepted the write call. NOTE: the value was unchanged "
              "by design, so this does NOT yet prove the value propagates - see the "
              "follow-up change-and-revert test.")
        return 0
    print("\nRESULT: the write call did NOT succeed - see the response above and the audit log.")
    return 2


if __name__ == "__main__":
    sys.exit(main())
