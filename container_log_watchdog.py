#!/usr/bin/env python3
"""Container log-capture watchdog (P-53).

CrowdSec's docker logs froze on 12 Oct and survived every `docker restart`,
because a restart reuses the same json-file log path; only a force-recreate
gave the container a fresh LogPath (P-50). Nothing caught it for 17 days, so
this checks that every watched container's log signal is recent.

The signal must match what actually matters for each container, because a
quiet stdout is not the same thing as a dead pipeline:

  * `crowdsec` - judged on its *stdout* capture. It writes continuously
    (bouncer pulls every ~10 s), so a 15-minute silence means the capture froze.
  * `nginx-proxy-manager` - judged on its *access logs*. NPM's stdout only gets
    one hourly SSL-renewal line, so a 56-minute quiet stdout is normal; that
    false positive fired on 1 Nov. Its access logs are the signal that actually
    feeds CrowdSec, and Uptime-Kuma's 60-second probes keep them moving.

Behaviour, matching the trial-heartbeat policy:
  * silent on success (no stdout, exit 0) - the cron delivers empty stdout as
    nothing
  * one ALERT per condition, announces recovery on the next run, and re-alerts
    if the same condition recurs after recovery
  * container missing / not running is its own condition, distinct from a
    frozen capture
  * a stdout-signal container with NO log lines at all is not a fault - some
    containers are legitimately quiet; watching them would be a permanent
    false alarm. An access-log-signal container with no access logs IS a fault,
    because those files are the security feed.

Only `docker logs`, `docker inspect` and a read-only `docker exec ... stat`
are run. No container state is changed.
"""

import datetime
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(HERE, ".container_log_watchdog_state.json")

STDOUT_STALE_MINUTES = 15.0
ACCESS_LOG_STALE_MINUTES = 30.0
ACCESS_LOG_GLOB = "/data/logs/proxy-host-*_access.log"

# Per-container signal policy. Unknown containers fall back to stdout.
WATCH = {
    "crowdsec": {"signal": "stdout", "stale_minutes": STDOUT_STALE_MINUTES},
    "nginx-proxy-manager": {"signal": "access_log", "stale_minutes": ACCESS_LOG_STALE_MINUTES},
}
DEFAULT_WATCHED = list(WATCH)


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


def _parse_rfc3339(stamp):
    try:
        return datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None


def last_log_line_ts(name, run=subprocess.run):
    """(datetime|None, raw_last_line) - None when the capture has no lines."""
    out = docker(["logs", "--timestamps", "--tail", "1", name], run=run)
    line = out.strip().splitlines()[-1] if out.strip() else ""
    if not line:
        return None, ""
    stamp = line.split(" ", 1)[0]
    return _parse_rfc3339(stamp), line.split(" ", 1)[1] if " " in line else ""


def last_access_log_ts(name, run=subprocess.run):
    """Newest access-log mtime for the container, or None when no files match."""
    out = docker(["exec", name, "sh", "-c",
                  f'stat -c "%Y" {ACCESS_LOG_GLOB} 2>/dev/null | sort -n | tail -1'],
                 run=run)
    raw = out.strip()
    if not raw:
        return None
    try:
        newest = float(raw.splitlines()[-1])
    except ValueError:
        return None
    return datetime.datetime.fromtimestamp(newest, datetime.timezone.utc)


def policy_for(name):
    return WATCH.get(name, {"signal": "stdout", "stale_minutes": STDOUT_STALE_MINUTES})


def _stdout_condition(name, limit, now, run):
    """Condition dict for a stdout-signal container, or None when healthy."""
    try:
        ts, raw = last_log_line_ts(name, run=run)
    except WatchdogError as e:
        return {"container": name, "kind": "unreadable", "detail": str(e)}
    if ts is None:
        if raw:
            # A non-empty capture whose stamp will not parse is a format
            # change, and silently reading it as "quiet" would hide it.
            return {"container": name, "kind": "unreadable_stamp",
                    "last_line": raw[-120:]}
        # No log lines at all: quiet container, not a fault (see doc).
        return {"container": name, "kind": "no_lines", "age": None}
    age_min = (now - ts).total_seconds() / 60.0
    if age_min > limit:
        return {"container": name, "kind": "frozen", "age": round(age_min, 1),
                "last_line": raw[-120:]}
    return None


def _access_log_condition(name, limit, now, run):
    """Condition dict for an access-log-signal container, or None when healthy."""
    try:
        ts = last_access_log_ts(name, run=run)
    except WatchdogError as e:
        return {"container": name, "kind": "unreadable", "detail": str(e)}
    if ts is None:
        # For NPM these files are the CrowdSec feed; their absence is a fault.
        return {"container": name, "kind": "no_access_logs"}
    age_min = (now - ts).total_seconds() / 60.0
    if age_min > limit:
        return {"container": name, "kind": "frozen", "age": round(age_min, 1),
                "last_line": "newest access-log write"}
    return None


def check(watched=None, stale_after=None, now=None, run=subprocess.run):
    """Evaluate every watched container. Returns a list of condition dicts.

    `stale_after`, when given, overrides the per-container policy threshold for
    every container in this call (kept for callers/tests that want one number).
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    watched = DEFAULT_WATCHED if watched is None else watched
    running = list_running(run=run)
    conditions = []
    for name in watched:
        if name not in running:
            conditions.append({"container": name, "kind": "not_running"})
            continue
        policy = policy_for(name)
        limit = stale_after if stale_after is not None else policy["stale_minutes"]
        if policy["signal"] == "access_log":
            cond = _access_log_condition(name, limit, now, run)
        else:
            cond = _stdout_condition(name, limit, now, run)
        if cond is not None:
            conditions.append(cond)
    return conditions


def run_watchdog(watched=None, stale_after=None,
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
        print(f"CONTAINER LOG RECOVERED: {name} log signal flowing again", file=out)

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
