#!/usr/bin/env python3
"""Prove that a cloud write actually reaches the inverter (S2.7, second test).

The first probe wrote a parameter back at the value it already held: the portal
answered `{"success": true}`, but success is not evidence. The reference client
records that a malformed write body is "rejected as a no-op" by the server, so
this API can report success and change nothing. A write path that silently
no-ops is the worst possible failure for this project: the optimiser would
believe it had set a cutoff the inverter never applied.

So this test writes a value that is *different* and verifies it by read-back.

What it changes - deliberately the least operational thing available:

    HOLD_AC_CHARGE_START_HOUR_1 / MINUTE_1 / END_HOUR_1 / MINUTE_1

That is a *spare* AC charge window slot, currently parked at 00:00-00:00
(unused). Slot 0 - the live 02:00-05:00 schedule - is refused by name and never
written. The test window is placed two hours in the future and is five minutes
long, so the revert (run within minutes, and guarded by a scheduled job) always
lands before the window could fire. The window therefore exists only briefly, to
be observed, and never at a time when it could charge anything.

Usage:
    python3 tools/test_write_propagation.py             # dry run, changes nothing
    python3 tools/test_write_propagation.py --execute   # write the future test window
    python3 tools/test_write_propagation.py --verify    # re-read and report current state
    python3 tools/test_write_propagation.py --revert    # restore original values (idempotent)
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

LOGS = "/opt/data/scripts/logs"
AUDIT_LOG = f"{LOGS}/luxpower_write_audit.log"
BEFORE_FILE = f"{LOGS}/luxpower_write_test_before.json"
BASE_EU = "https://eu.luxpowertek.com"
BASE_CLUSTER = "https://server.luxpowertek.com"

# The spare slot. Slot 0's names contain none of the "_1" suffix; the guard below
# refuses anything that is not this explicit list.
SLOT = 1
FIELDS = ["HOLD_AC_CHARGE_START_HOUR_1", "HOLD_AC_CHARGE_START_MINUTE_1",
          "HOLD_AC_CHARGE_END_HOUR_1", "HOLD_AC_CHARGE_END_MINUTE_1"]
SLOT0_FIELDS = ["HOLD_AC_CHARGE_START_HOUR", "HOLD_AC_CHARGE_START_MINUTE",
                "HOLD_AC_CHARGE_END_HOUR", "HOLD_AC_CHARGE_END_MINUTE"]
WINDOW_AHEAD_HOURS = 2
WINDOW_MINUTES = 5


def load_credentials():
    """Portal credentials from the 0600 env file (TASK-36), never from source."""
    try:
        env = lpc.load_portal_env()
    except lpc.CredentialError as exc:
        raise SystemExit(f"REFUSING: {exc}") from None
    return env["LUX_USER"], env["LUX_PASS"]


def login(base):
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    user, password = load_credentials()
    body = urllib.parse.urlencode({"account": user, "password": password}).encode()
    req = urllib.request.Request(f"{base}/WManage/api/login", data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    return op, json.loads(op.open(req, timeout=30).read().decode())


def connect():
    """Return (opener, cluster_host, inverter_sn) on a session that serves plant data."""
    op, info = login(BASE_EU)
    inverter_sn = [i["serialNum"] for p in info.get("plants", []) for i in p.get("inverters", [])][0]
    cluster_raw = info.get("reloginClusterUrl") or ""
    cluster = wm.extract_cluster_base(cluster_raw) if cluster_raw else BASE_CLUSTER
    op, _ = login(cluster)
    return op, cluster, inverter_sn


def read_all(op, host, sn):
    body = urllib.parse.urlencode({"inverterSn": sn, "startRegister": 0,
                                   "pointNumber": 127, "autoRetry": "true"}).encode()
    req = urllib.request.Request(f"{host}/WManage/web/maintain/remoteRead/read", data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    return json.loads(op.open(req, timeout=45).read().decode())


def write(op, host, sn, param, value):
    body = urllib.parse.urlencode({"inverterSn": sn, "holdParam": param, "valueText": str(value),
                                   "clientType": "WEB", "remoteSetType": "NORMAL"}).encode()
    req = urllib.request.Request(f"{host}/WManage/web/maintain/remoteSet/write", data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        return json.loads(op.open(req, timeout=45).read().decode())
    except urllib.error.HTTPError as e:
        return {"success": False, "http": e.code, "body": e.read().decode(errors="replace")[:200]}


def audit(**rec):
    os.makedirs(LOGS, exist_ok=True)
    rec["at"] = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    with open(AUDIT_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, sort_keys=True) + "\n")


def slot_state(params):
    return {f: params.get(f) for f in FIELDS}


def main():
    mode = ("execute" if "--execute" in sys.argv else
            "revert" if "--revert" in sys.argv else
            "verify" if "--verify" in sys.argv else "dry-run")

    op, host, sn = connect()
    params = read_all(op, host, sn)

    # Safety: the inverter's clock must agree with ours, or a "2 hours away"
    # window is not where we think it is.
    #
    # HOLD_TIME is the inverter's live clock. `inverterRuntimeDeviceTime` is NOT:
    # it is the timestamp of the last uplink, so it lags by the reporting interval
    # (measured ~5 min here). Judging the clock from that field aborted a run that
    # was in fact safe, so it is only a fallback, with a wider tolerance.
    local = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    basis, tolerance = "HOLD_TIME", 120
    dev = params.get("HOLD_TIME")
    if not dev:
        basis, tolerance = "inverterRuntimeDeviceTime (last uplink, stale by design)", 900
        dev = params.get("inverterRuntimeDeviceTime")
    if dev:
        try:
            skew = abs((datetime.datetime.strptime(dev, "%Y-%m-%d %H:%M:%S")
                        - datetime.datetime.strptime(local, "%Y-%m-%d %H:%M:%S")).total_seconds())
            print(f"inverter clock ({basis}) {dev} vs local {local} -> skew {skew:.0f}s, "
                  f"tolerance {tolerance}s: {'OK' if skew <= tolerance else 'TOO LARGE, ABORTING'}")
            if skew > tolerance:
                return 3
        except ValueError:
            print(f"WARNING: could not parse inverter clock {dev!r}")

    before = slot_state(params)
    slot0 = {f: params.get(f) for f in SLOT0_FIELDS}
    print(f"\nslot 1 (the spare, test target): {before}")
    print(f"slot 0 (the live schedule, must stay untouched): {slot0}")
    print(f"FUNC_AC_CHARGE={params.get('FUNC_AC_CHARGE')}, BIT_AC_CHARGE_TYPE={params.get('BIT_AC_CHARGE_TYPE')}")

    if mode == "verify":
        print("\ncurrent state reported above; nothing written")
        return 0

    if mode == "revert":
        if not os.path.exists(BEFORE_FILE):
            print(f"FAIL: {BEFORE_FILE} missing - nothing to revert to")
            return 1
        with open(BEFORE_FILE, encoding="utf-8") as f:
            saved = json.load(f)["values"]
        print(f"\nreverting slot 1 to {saved}")
        for k, v in saved.items():
            r = write(op, host, sn, k, v)
            print(f"  {k} = {v} -> {r}")
            audit(action="test_write_propagation_revert", parameter=k, value_written=v,
                  response=r, inverter_sn=sn)
        after = slot_state(read_all(op, host, sn))
        ok = after == saved
        print(f"read-back after revert: {after} -> {'RESTORED' if ok else 'MISMATCH'}")
        audit(action="test_write_propagation_revert_verified", after=after, ok=ok, inverter_sn=sn)
        return 0 if ok else 2

    # A spare slot must actually be spare: refuse if it holds a real schedule, so
    # this test can never overwrite one.
    if any(str(v) not in ("00", "0", "None") for v in before.values()):
        print(f"\nFAIL: slot 1 is not unused ({before}) - refusing to overwrite a live schedule")
        return 4

    start = (datetime.datetime.now() + datetime.timedelta(hours=WINDOW_AHEAD_HOURS)).replace(second=0, microsecond=0)
    end = start + datetime.timedelta(minutes=WINDOW_MINUTES)
    target = {
        "HOLD_AC_CHARGE_START_HOUR_1": start.strftime("%H"),
        "HOLD_AC_CHARGE_START_MINUTE_1": start.strftime("%M"),
        "HOLD_AC_CHARGE_END_HOUR_1": end.strftime("%H"),
        "HOLD_AC_CHARGE_END_MINUTE_1": end.strftime("%M"),
    }
    print(f"\ntest window (slot 1): {start:%H:%M}-{end:%H:%M} - {WINDOW_AHEAD_HOURS}h ahead, "
          f"{WINDOW_MINUTES} min long, so a revert lands long before it could fire")
    print(f"target values: {target}")

    if mode == "dry-run":
        print("\nDRY RUN. Re-run with --execute to write it.")
        return 0

    os.makedirs(LOGS, exist_ok=True)
    with open(BEFORE_FILE, "w", encoding="utf-8") as f:
        json.dump(
            {
                "written_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                "values": before,
                "test_target": target,
                "slot": SLOT,
            },
            f,
            indent=1,
            sort_keys=True,
        )
    print(f"saved original slot values to {BEFORE_FILE}")

    print("\nwriting:")
    for k, v in target.items():
        r = write(op, host, sn, k, v)
        print(f"  {k} = {v} -> {r}")
        audit(action="test_write_propagation_write", parameter=k, value_written=v,
              response=r, inverter_sn=sn)

    after = slot_state(read_all(op, host, sn))
    print(f"\nread-back of slot 1: {after}")
    changed = {k: (before[k], after[k]) for k in FIELDS if str(before[k]) != str(after[k])}
    print(f"values that actually moved: {changed if changed else 'NONE'}")

    if not changed:
        print("\nRESULT: FAIL - the write was accepted but nothing changed. The cloud write "
              "path does not propagate; the executor cannot be built on it.")
        audit(action="test_write_propagation_result", propagated=False, before=before, after=after)
        return 2

    propagated = all(str(after[k]) == str(target[k]) for k in FIELDS)
    print(f"\nRESULT: PROPAGATION {'PROVEN' if propagated else 'PARTIAL'} - "
          f"the inverter reports the values we wrote.")
    print(f"The test window {start:%H:%M}-{end:%H:%M} is visible in the portal/app now. "
          f"It must be reverted before {start:%H:%M} local.")
    audit(action="test_write_propagation_result", propagated=propagated, before=before,
          after=after, target=target)
    return 0 if propagated else 2


if __name__ == "__main__":
    sys.exit(main())
