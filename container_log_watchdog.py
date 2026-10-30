#!/usr/bin/env python3
"""Container stdout-capture watchdog (P-53).

CrowdSec's docker logs froze on 12 Oct and survived every `docker restart`,
because a restart reuses the same json-file log path; only a force-recreate
gave the container a fresh LogPath (P-50). Nothing caught it for 17 days, so
this checks that every watched container's *last log line* is recent.

Behaviour, matching the trial-heartbeat policy:
  * silent on success (no stdout, exit 0) - the cron delivers empty stdout as
    nothing
  * one ALERT per condition, announces recovery on the next run, and re-alerts
    if the same condition recurs after recovery
  * container missing / not running is its own condition, distinct from a
    frozen capture
  * a container with NO log lines at all is not a fault - some containers are
    legitimately quiet; watching them would be a permanent false alarm

Only `docker logs` and `docker inspect` are run, read-only. No container state
is changed.
"""

import datetime
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(HERE, ".container_log_watchdog_state.json")

# Containers whose logs should always flow. crowdsec is the one that froze;
# nginx-proxy-manager is the other always-on service with live traffic.
DEFAULT_WATCHED = ["crowdsec", "nginx-proxy-manager"]
STALE_AFTER_MINUTES = 15.0


class WatchdogError(Exception):
    pass


def load_state(path=STATE_PATH):
    if not os.path.exists(path):
        return {}
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def docker(args, run=subprocess.run):
    """Thin seam over docker CLI so tests can substitute a fake."""
    res = run(["docker"] + args, capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        raise WatchdogError(f"docker {' '.join(args)}: {res.stderr.strip() or res.returncode}")
    return res.stdout


def list_running(run=subprocess.run):
    out = docker(["ps", "--format", "{{.Names}}"], run=run)
    return {line.strip() for line in out.splitlines() if line.strip()}


def last_log_line_ts(name, run=subprocess.run):
    """(datetime|None, raw_last_line) - None when the capture has no lines."""
    out = docker(["logs", "--timestamps", "--tail", "1", name], run=run)
    line = out.strip().splitlines()[-1] if out.strip() else ""
    if not line:
        return None, ""
    stamp = line.split(" ", 1)[0]
    return _parse_rfc3339(stamp), line.split(" ", 1)[1] if " " in line else ""


def _parse_rfc3339(stamp):
    try:
        return datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None


def check(watched=DEFAULT_WATCHED, stale_after=STALE_AFTER_MINUTES,
          now=None, run=subprocess.run):
    """Evaluate every watched container. Returns a list of condition dicts."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    running = list_running(run=run)
    conditions = []
    for name in watched:
        if name not in running:
            conditions.append({"container": name, "kind": "not_running"})
            continue
        try:
            ts, raw = last_log_line_ts(name, run=run)
        except WatchdogError as e:
            conditions.append({"container": name, "kind": "unreadable", "detail": str(e)})
            continue
        if ts is None:
            if raw:
                # A non-empty capture whose stamp will not parse is a format
                # change, and silently reading it as "quiet" would hide it.
                conditions.append({"container": name, "kind": "unreadable_stamp",
                                   "last_line": raw[-120:]})
            else:
                # No log lines at all: quiet container, not a fault (see doc).
                conditions.append({"container": name, "kind": "no_lines", "age": None})
            continue
        age_min = (now - ts).total_seconds() / 60.0
        if age_min > stale_after:
            conditions.append({"container": name, "kind": "frozen", "age": round(age_min, 1),
                               "last_line": raw[-120:]})
    return conditions


def run_watchdog(watched=DEFAULT_WATCHED, stale_after=STALE_AFTER_MINUTES,
                 now=None, state_path=STATE_PATH, run=subprocess.run, out=sys.stdout):
    """Main entry: evaluate, diff against state, print/report. Returns exit code."""
    try:
        conditions = check(watched, stale_after, now=now, run=run)
    except WatchdogError as e:
        print(f"CONTAINER LOG WATCHDOG FAILED: {e}", file=out)
        return 2
    state = load_state(state_path)
    prev = state.get("alerted", {})
    fresh = {c["container"]: c for c in conditions if c["kind"] not in ("no_lines",)}

    alerts, recoveries = [], []
    for c in fresh.values():
        if c["container"] not in prev:
            alerts.append(c)
        elif prev[c["container"]]["kind"] != c["kind"]:
            # condition changed while still unhealthy: re-alert under the new kind
            alerts.append(c)
    for name in prev:
        if name not in fresh:
            recoveries.append(name)

    for c in alerts:
        age = f", last line {c['age']} min old" if c.get("age") is not None else ""
        print(f"CONTAINER LOG ALERT: {c['container']} {c['kind']}{age}"
              + (f" - {c['last_line']}" if c.get("last_line") else ""), file=out)
    for name in recoveries:
        print(f"CONTAINER LOG RECOVERED: {name} capture flowing again", file=out)

    if alerts or recoveries or prev != {c["container"]: c for c in fresh.values()}:
        state["alerted"] = {c["container"]: {"kind": c["kind"]} for c in fresh.values()}
        save_state(state_path, state)
    return 0


def main(argv):
    args = set(argv)
    watched = DEFAULT_WATCHED
    if "--watched" in args:
        watched = argv[argv.index("--watched") + 1].split(",")
    return run_watchdog(watched=watched)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
