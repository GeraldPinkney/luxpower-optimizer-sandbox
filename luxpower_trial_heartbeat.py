#!/usr/bin/env python3
"""Trial heartbeat: notice when the optimizer trial is not actually running.

Silent on success (prints nothing, exits 0) - a cron job that speaks only when
something is wrong.

The failure this exists for: the optimizer Pass 1 / Pass 2 / Trial Log jobs were
paused on 18 Oct and the trial then sat idle for 30+ hours without a single
message. The daily review still produced a confident report about a system that
was not running at all. A trial that stops accruing days must say so.

Checks, all read-only:
  1. cron jobs  - any optimizer job that exists but is paused
  2. pass rows  - an expected pass's history row missing for the day
  3. SoC        - battery SoC absent from HA or unchanged for > STALE_HOURS
  4. fault      - a muted-but-active inverter fault (e.g. W000), reported as
                  context rather than as a separate alert

Each condition alerts once and then stays quiet until it clears and recurs, so a
week-long outage is one message plus a recovery note, not 168 of them.

Usage: python3 luxpower_trial_heartbeat.py [--no-state] [--now ISO8601]
"""

import argparse
import csv
import datetime
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import luxpower_common as lpc  # noqa: E402
import luxpower_watch  # noqa: E402
from luxpower_common import load_ha_env  # noqa: E402

# The data this check reads is NOT the code it ships with. Resolving paths from
# __file__ meant that running the same code from a git worktree looked in the
# worktree for logs/ and cron/jobs.json and reported "history CSV missing" -
# a false alarm caused by the check itself, which is the one thing a monitor
# must never do. The canonical locations are the live tree and the cron store;
# both are overridable for tests and for a future relocation.
CANONICAL_DATA_DIR = "/opt/data/scripts"
CANONICAL_JOBS = "/opt/data/cron/jobs.json"
SOC_ENTITY = "sensor.luxpower_battery_soc"


def resolve_paths(data_dir=None, jobs_file=None):
    """Where the heartbeat reads its inputs from. Never derived from __file__."""
    d = data_dir or os.environ.get("LUXPOWER_DATA_DIR") or CANONICAL_DATA_DIR
    return {
        "data_dir": d,
        "history": os.path.join(d, "logs", "luxpower_optimizer_history.csv"),
        "state": os.path.join(d, ".luxpower_heartbeat_state.json"),
        "mute": (os.environ.get("LUXPOWER_ALERT_MUTE")
                 or os.path.join(d, ".luxpower_alert_mute.json")),
        "outage": os.path.join(d, ".luxpower_known_outage.json"),
        "jobs": jobs_file or os.environ.get("LUXPOWER_CRON_JOBS") or CANONICAL_JOBS,
    }


# Conditions that are the *expected* state during a known, scheduled outage.
OUTAGE_SUPPRESSED = ("jobs_paused", "soc_stale", "pass_missing")

STALE_HOURS = 2.0
# When each pass should already have written a row, as local time.
EXPECTED_PASSES = (("PASS_1_MORNING", datetime.time(4, 0)),
                   ("PASS_2_EVENING", datetime.time(17, 0)))


def load_state(path):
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


def read_passes(day, path):
    """Set of execution_pass values logged for the operating day `day`."""
    seen = set()
    if not os.path.exists(path):
        return seen, "history CSV missing"
    with open(path, newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            ts = (row.get("timestamp") or "").strip()
            if not ts:
                continue
            try:
                when = datetime.datetime.fromisoformat(ts)
            except ValueError:
                continue
            if when.date() == day:
                seen.add((row.get("execution_pass") or "").strip())
    # A legacy-width row read under a migrated header still yields a timestamp,
    # so the pass check works even before the schema repair is applied.
    return seen, None


def missing_passes(day, now, passes):
    """Passes that should have logged a row by `now` but did not."""
    out = []
    for name, after in EXPECTED_PASSES:
        if now.time() >= after and name not in passes:
            out.append(f"{name} has no row for {day} (expected after {after.strftime('%H:%M')})")
    return out


def paused_optimizer_jobs(path):
    """Names of optimizer cron jobs that exist but are paused."""
    if not os.path.exists(path):
        return [], f"cron jobs file not found at {path}"
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        return [], f"cannot read {path}: {exc}"
    jobs = data.get("jobs", data) if isinstance(data, dict) else data
    out = []
    if isinstance(jobs, dict):
        jobs = list(jobs.values())
    for job in jobs or []:
        if not isinstance(job, dict):
            continue
        name = str(job.get("name") or job.get("id") or "")
        if "optimizer" not in name.lower() and "trial log" not in name.lower():
            continue
        if job.get("enabled") is False or job.get("paused") is True or job.get("status") == "paused":
            out.append(name)
    return out, None


def soc_state(env, entity=SOC_ENTITY):
    """(value, hours_since_last_change, error)."""
    base = (env.get("HA_URL") or "").rstrip("/")
    token = env.get("HA_TOKEN")
    if not base or not token:
        return None, None, "HA_URL/HA_TOKEN not configured"
    req = urllib.request.Request(f"{base}/api/states/{entity}",
                                 headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as res:
            payload = json.loads(res.read().decode("utf-8"))
    except Exception as exc:                          # noqa: BLE001 - reported, not raised
        return None, None, f"cannot read {entity}: {exc}"
    last = payload.get("last_changed") or payload.get("last_updated")
    age = None
    if last:
        try:
            age = (datetime.datetime.now(datetime.timezone.utc)
                   - datetime.datetime.fromisoformat(last.replace("Z", "+00:00"))
                   ).total_seconds() / 3600.0
        except ValueError:
            age = None
    try:
        value = float(payload.get("state"))
    except (TypeError, ValueError):
        value = None
    return value, age, None


def active_faults(path):
    """Fault keys the watcher is currently suppressing (i.e. still active).

    Delegates to luxpower_watch.load_mutes so there is exactly one parser for the
    mute file. Re-implementing it here produced a context line containing a raw
    Python dict, because the on-disk shape is a list of {key, muted_at} rows and
    not a {key: bool} map.
    """
    return [m["key"] for m in luxpower_watch.load_mutes(path)]


def known_outage(path):
    """The scheduled-outage window, if one is declared. None when absent/expired-only."""
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("until"):
        return None
    try:
        until = datetime.datetime.fromisoformat(str(data["until"])).date()
    except ValueError:
        return None
    return {"reason": data.get("reason", "scheduled outage"),
            "until": until,
            "suppresses": tuple(data.get("suppresses") or OUTAGE_SUPPRESSED)}


def check(now=None, env=None, paths=None, soc_reader=None, data_dir=None, jobs_file=None):
    """Return (alert_lines, conditions, state). Only the SoC read touches the network."""
    now = now or datetime.datetime.now()
    env = env if env is not None else load_ha_env()
    paths = paths or resolve_paths(data_dir, jobs_file)
    conditions = []

    outage = known_outage(paths["outage"])
    suppressed = set(outage["suppresses"]) if outage else set()

    paused, job_err = paused_optimizer_jobs(paths["jobs"])
    if job_err:
        conditions.append(("jobs_unreadable", [job_err]))
    elif paused:
        conditions.append(("jobs_paused", [
            "paused optimizer job(s): " + ", ".join(paused),
            "the trial is not accruing days while these are paused"]))

    day = now.date() if now.time() >= datetime.time(2, 0) else (now.date() - datetime.timedelta(days=1))
    passes, hist_err = read_passes(day, paths["history"])
    if hist_err:
        # never suppressed: a missing data path is a surprise even mid-outage
        conditions.append(("history_unreadable", [
            hist_err, f"data dir in use: {paths['data_dir']}"]))
    else:
        missing = missing_passes(day, now, passes)
        if missing:
            conditions.append(("pass_missing", missing))

    value, age, soc_err = (soc_reader or soc_state)(env)
    if soc_err:
        conditions.append(("soc_unreadable", [soc_err]))
    elif value is None:
        conditions.append(("soc_unreadable", [f"{SOC_ENTITY} has no numeric state"]))
    elif age is not None and age > STALE_HOURS:
        conditions.append(("soc_stale", [
            f"battery SoC has not changed for {age:.1f}h "
            f"(currently {value:.0f}%, alert threshold {STALE_HOURS:.0f}h)",
            "a live battery moves; a frozen reading means the BMS link or the sync is dead"]))

    # A scheduled outage that should have ended: the reason to expect silence is
    # gone, so say so rather than continuing to suppress.
    if outage and now.date() > outage["until"]:
        conditions.append(("outage_expired", [
            f"known outage window ended {outage['until']} ({outage['reason']}) - "
            f"expected resumption has not been confirmed, so normal alerting resumes",
        ]))

    faults = active_faults(paths["mute"])
    context = [f"active suppressed fault: {f}" for f in faults]

    state = load_state(paths["state"])
    lines = []
    for key, msgs in conditions:
        expected = key in suppressed and not (outage and now.date() > outage["until"])
        if expected:
            state.pop(key, None)      # expected during the outage: keep no alert history
            continue
        if state.get(key):
            continue                                   # already alerted
        state[key] = now.isoformat(timespec="seconds")
        lines.append(f"TRIAL HEARTBEAT [{key}]: " + msgs[0])
        lines.extend("  " + m for m in msgs[1:])
        if context:
            lines.extend("  [" + c + "]" for c in context)
    active = {k for k, _ in conditions if k not in suppressed or (outage and now.date() > outage["until"])}
    for key in list(state.keys()):
        if key not in active:
            lines.append(f"TRIAL HEARTBEAT: recovered - {key}")
            del state[key]
    return lines, conditions, state


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-state", action="store_true", help="report without reading/writing state")
    ap.add_argument("--now", help="ISO timestamp to evaluate against (testing)")
    ap.add_argument("--data-dir", help=f"data root (default {CANONICAL_DATA_DIR})")
    ap.add_argument("--jobs-file", help=f"cron job store (default {CANONICAL_JOBS})")
    args = ap.parse_args(argv)

    now = datetime.datetime.fromisoformat(args.now) if args.now else None
    paths = resolve_paths(args.data_dir, args.jobs_file)
    if args.no_state:
        paths["state"] = os.devnull
    lines, _, state = check(now=now, paths=paths)
    if lines and not args.no_state:
        save_state(paths["state"], state)
    if lines:
        print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
