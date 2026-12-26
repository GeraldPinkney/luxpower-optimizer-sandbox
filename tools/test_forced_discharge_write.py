#!/usr/bin/env python3
"""Prove the forced-discharge registers can be written and read back (TASK-30).

Propagation is already proven for this cloud API: on 17 Oct the spare AC-charge
window slot was written, read back changed, reverted and re-read at its original
value (logs/luxpower_write_audit.log, "propagated": true). What that does NOT
prove is that these particular registers are writable by this account - a
parameter can be individually refused or silently ignored.

So this test moves HOLD_FORCED_DISCHG_SOC_LIMIT by one point and puts it back,
verifying by read-back at every step. It never writes:

  * FUNC_FORCED_DISCHG_EN  - flipping the enable bit is an operational change,
    not a write-path test;
  * the 16:00-19:00 window - refused by name;
  * any value below FORCED_DISCHARGE_MIN_SOC_PERCENT (25%).

Guards, in order:
  1. the local clock must be OUTSIDE the forced-discharge window, so the value
     cannot affect behaviour while it is briefly changed;
  2. a full 127-register snapshot is taken first and diffed afterwards, so any
     collateral change is detected rather than assumed absent;
  3. the revert is unconditional (try/finally) and verified by read-back.

The write is inert while the battery BMS link is down, and outside the window it
is inert anyway: forced discharge only acts during 16:00-19:00.

Usage:
    python3 tools/test_forced_discharge_write.py            # dry run, reads only
    python3 tools/test_forced_discharge_write.py --execute   # move it and put it back
"""
import datetime
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from test_write_propagation import (AUDIT_LOG, LOGS, audit, connect, read_all,  # noqa: E402
                                    write)
from luxpower import optimizer as lpo  # noqa: E402

TARGET = "HOLD_FORCED_DISCHG_SOC_LIMIT"
GUARDED = ["FUNC_FORCED_DISCHG_EN",
           "HOLD_FORCED_DISCHARGE_START_HOUR", "HOLD_FORCED_DISCHARGE_START_MINUTE",
           "HOLD_FORCED_DISCHARGE_END_HOUR", "HOLD_FORCED_DISCHARGE_END_MINUTE"]
SNAPSHOT_FILE = f"{LOGS}/luxpower_forced_discharge_write_snapshot.json"

# Fields that are not byte-stable between two reads of an unchanged inverter, so
# they must not be reported as collateral change:
#   HOLD_TIME / inverterRuntimeDeviceTime - the device clock, which ticks
#   valueFrame                            - an opaque packed copy of the register
#                                           block that embeds that clock
VOLATILE = {"valueFrame", "HOLD_TIME", "inverterRuntimeDeviceTime"}


def in_window(now=None):
    """True while forced discharge could act, in which case refuse to touch it."""
    from zoneinfo import ZoneInfo

    london = ZoneInfo("Europe/London")
    if now is None:
        now = datetime.datetime.now(london)
    elif now.tzinfo is not None:
        now = now.astimezone(london)
    return 16 <= now.hour < 19


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    execute = "--execute" in argv

    if in_window():
        print("REFUSING: local time is inside the 16:00-19:00 forced-discharge window.")
        return 2

    op, host, sn = connect()
    params = read_all(op, host, sn)
    if isinstance(params.get("params"), dict):
        params = params["params"]
    current = params.get(TARGET)
    if current is None:
        print(f"REFUSING: {TARGET} not present in the register read")
        return 3
    limit = int(current)
    target = limit - 1
    print(f"inverter {sn}")
    print(f"{TARGET} = {limit} (commanded floor {lpo.FORCED_DISCHARGE_MIN_SOC_PERCENT}%)")
    for k in GUARDED:
        print(f"  {k} = {params.get(k)} (not written)")
    if target < lpo.FORCED_DISCHARGE_MIN_SOC_PERCENT:
        print(f"REFUSING: {target}% is below the commanded floor "
              f"{lpo.FORCED_DISCHARGE_MIN_SOC_PERCENT}%")
        return 4

    with open(SNAPSHOT_FILE, "w", encoding="utf-8") as f:
        json.dump({"taken_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                   "inverter_sn": sn, "params": params}, f, indent=1)
    print(f"snapshot: {SNAPSHOT_FILE} ({len(params)} parameters)")

    if not execute:
        print(f"\ndry run - would write {TARGET} {limit} -> {target}, re-read, then revert. "
              f"Nothing written.")
        audit(action="test_forced_discharge_write_dry_run", inverter_sn=sn,
              parameter=TARGET, current=limit, would_write=target)
        return 0

    ok = False
    try:
        resp = write(op, host, sn, TARGET, target)
        audit(action="test_forced_discharge_write", inverter_sn=sn, parameter=TARGET,
              value_written=target, response=resp)
        after = read_all(op, host, sn)
        if isinstance(after.get("params"), dict):
            after = after["params"]
        got = after.get(TARGET)
        propagated = str(got) == str(target)
        audit(action="test_forced_discharge_write_result", inverter_sn=sn,
              parameter=TARGET, wrote=target, read_back=got, propagated=propagated)
        print(f"wrote {TARGET}={target} -> read back {got}  "
              f"{'PROPAGATED' if propagated else 'NOT PROPAGATED'}")
        ok = propagated
    finally:
        resp = write(op, host, sn, TARGET, limit)
        audit(action="test_forced_discharge_write_revert", inverter_sn=sn,
              parameter=TARGET, value_written=limit, response=resp)
        back = read_all(op, host, sn)
        if isinstance(back.get("params"), dict):
            back = back["params"]
        restored = str(back.get(TARGET)) == str(limit)
        audit(action="test_forced_discharge_write_revert_verified", inverter_sn=sn,
              parameter=TARGET, expected=limit, read_back=back.get(TARGET), ok=restored)
        print(f"reverted {TARGET}={limit} -> read back {back.get(TARGET)}  "
              f"{'RESTORED' if restored else 'NOT RESTORED - INVESTIGATE'}")

        # collateral check: nothing else may have moved
        changed = {k: (params.get(k), back.get(k)) for k in params
                   if k != TARGET and k not in VOLATILE and params.get(k) != back.get(k)}
        volatile_seen = [k for k in params if k in VOLATILE and params.get(k) != back.get(k)]
        audit(action="test_forced_discharge_write_collateral", inverter_sn=sn,
              changed={k: list(v) for k, v in changed.items()})
        if changed:
            print(f"WARNING: {len(changed)} other parameter(s) changed: {changed}")
        else:
            print("collateral check: no other parameter changed")
        if volatile_seen:
            print(f"known-volatile fields seen changing (expected): {', '.join(sorted(volatile_seen))}")
    print(f"audit log: {AUDIT_LOG}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
