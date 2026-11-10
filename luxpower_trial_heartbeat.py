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
  2. pass rows  - an expected pass's history row missing for the day. An
                  alerted miss is re-checked against the CSV for one further
                  operating day; only a row that actually appears clears it. A
                  miss that ages out unverified is reported once as unresolved -
                  never announced as "recovered"
  3. SoC        - battery SoC absent from HA or unchanged for > STALE_HOURS
  4. fault      - a muted-but-active inverter fault (e.g. W000), reported as
                  context rather than as a separate alert

Each condition alerts once and then stays quiet until it clears and recurs, so a
week-long outage is one message plus a recovery note, not 168 of them. The one
asymmetry is deliberate: pass_missing is cleared only by a row that actually
appears in the history CSV; a miss that ages out unverified is reported once as
unresolved instead of being announced as recovered.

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
# The trial day rolls over at 02:00 local, not at midnight: Pass 1 for a day
# starts at 02:00, so a 00:30 run is still looking at the previous day.
DAY_START = datetime.time(2, 0)
# How many further operating days an alerted miss is re-checked against the
# history CSV. One day is enough for a late or re-run pass to write its row,
# which is the only thing that may clear the alert.
MISS_RECHECK_DAYS = 1
# State keys that carry pass_missing evidence rather than a bare alert stamp.
# They are bookkeeping, not conditions, so the generic recovery sweep ignores
# them.
META_KEYS = ("pass_missing_rows", "pass_missing_earlier")


def operating_day(now):
    """The trial day `now` belongs to. Rolls over at DAY_START, not midnight."""
    if now.time() >= DAY_START:
        return now.date()
    return now.date() - datetime.timedelta(days=1)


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
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            if not {"timestamp", "execution_pass"}.issubset(reader.fieldnames or []):
                return seen, "history CSV missing required columns"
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
    except (OSError, UnicodeError, csv.Error) as exc:
        return set(), f"history CSV unreadable: {type(exc).__name__}"
    # A legacy-width row read under a migrated header still yields a timestamp,
    # so the pass check works even before the schema repair is applied.
    return seen, None


def due_at(day, after, now):
    """`after` o'clock on `day`, in `now`'s timezone when `now` has one."""
    due = datetime.datetime.combine(day, after)
    if now.tzinfo is not None:
        due = due.replace(tzinfo=now.tzinfo)
    return due


def missing_passes(day, now, passes):
    """(day, pass name, due time) rows `day` should have logged by `now`.

    Due-ness compares against the pass's scheduled timestamp *on `day`*, not
    against today's wall clock. Between midnight and 02:00 the operating day is
    still yesterday, and 00:30 is after yesterday's 17:00 deadline even though
    "00:30 >= 17:00" is false. The time-of-day compare that shipped first
    cleared a real miss at 00:05 on 10 Nov (pass_missing false recovery).
    """
    out = []
    for name, after in EXPECTED_PASSES:
        if now >= due_at(day, after, now) and name not in passes:
            out.append((day, name, after))
    return out


def _rows_from_state(raw):
    out = {}
    if not isinstance(raw, dict):
        return out
    for key, names in raw.items():
        try:
            d = datetime.date.fromisoformat(str(key))
        except ValueError:
            continue
        keep = sorted({str(n).strip() for n in (names or []) if str(n).strip()})
        if keep:
            out[d] = keep
    return out


def _earlier_from_state(raw):
    if not isinstance(raw, dict):
        return {}
    try:
        count = int(raw.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    if count <= 0:
        return {}
    return {"count": count,
            "first": str(raw.get("first") or ""),
            "last": str(raw.get("last") or ""),
            "names": sorted({str(n) for n in (raw.get("names") or []) if str(n)})}


def tracked_misses(state, now, hist_path):
    """(rows, earlier): dated alerted misses still waiting for row evidence.

    `rows` maps a date to the pass names that were alerted missing there and
    still have no row - the only misses a later run can re-check. `earlier` is a
    bounded {count, first, last, names} summary of misses that aged out of the
    recheck window without evidence.

    State written by the first version of this check carried only the
    "pass_missing" timestamp. That alert is reconstructed from the CSV (the
    passes that were due at the stamp and still have no row), so an upgrade
    neither replays it nor forgets it; if the stamp is unreadable the miss is
    kept as an unverified summary rather than silently dropped.
    """
    rows = _rows_from_state(state.get("pass_missing_rows"))
    earlier = _earlier_from_state(state.get("pass_missing_earlier"))
    stamp = state.get("pass_missing")
    if not stamp or rows or earlier:
        return rows, earlier
    try:
        alerted_at = datetime.datetime.fromisoformat(str(stamp))
    except ValueError:
        earlier = {"count": 1, "first": "", "last": "", "names": []}
        return rows, earlier
    if alerted_at.tzinfo is None and now.tzinfo is not None:
        alerted_at = alerted_at.replace(tzinfo=now.tzinfo)
    alerted_day = operating_day(alerted_at)
    passes, err = read_passes(alerted_day, hist_path)
    if err:
        # No CSV to reason from: treat the old alert as unverified, not resolved.
        earlier = {"count": 1, "first": str(alerted_day), "last": str(alerted_day),
                   "names": []}
        return rows, earlier
    names = [name for name, after in EXPECTED_PASSES
             if alerted_at >= due_at(alerted_day, after, alerted_at) and name not in passes]
    if names:
        rows[alerted_day] = names
    return rows, earlier


def review_misses(rows, earlier, day, passes_today, now, hist_path):
    """Fold fresh evidence and today's misses into the tracked rows.

    Returns (rows, earlier, current). A tracked row that now exists in the CSV
    is genuine evidence of recovery and is dropped; a row that is missing today
    is recorded, so the alert carries a date a later run can check; and anything
    older than MISS_RECHECK_DAYS is counted into `earlier` unverified - never
    treated as cleared.
    """
    current = missing_passes(day, now, passes_today)
    cur_names = sorted({name for _, name, _ in current})

    for d in sorted(list(rows)):
        if d == day:
            present = set(passes_today)
        else:
            present, err = read_passes(d, hist_path)
            if err:
                continue                       # cannot verify: keep the miss
        keep = [n for n in rows[d] if n not in present]
        if keep:
            rows[d] = keep
        else:
            del rows[d]

    if cur_names:
        rows[day] = sorted(set(rows.get(day) or []) | set(cur_names))

    for d in sorted(rows):
        if (day - d).days <= MISS_RECHECK_DAYS:
            continue
        names = rows.pop(d)
        earlier["count"] = earlier.get("count", 0) + len(names)
        first = str(d) if not earlier.get("first") else min(str(d), earlier["first"])
        last = str(d) if not earlier.get("last") else max(str(d), earlier["last"])
        earlier["first"], earlier["last"] = first, last
        earlier["names"] = sorted(set(earlier.get("names") or []) | set(names))
    return rows, earlier, current


def unresolved_notice(earlier):
    """One-shot, truthful report for alerted misses that were never verified.

    This is what replaced "recovered - pass_missing" when a carried miss ages
    out: a clear current check is not evidence that a row which never appeared
    was written.
    """
    names = ", ".join(earlier.get("names") or []) or "at least one pass row"
    span = earlier.get("first") or "an earlier date"
    if earlier.get("last") and earlier["last"] != span:
        span = f"{span} to {earlier['last']}"
    return [
        f"TRIAL HEARTBEAT [pass_missing_unresolved]: earlier missing pass "
        f"records need verification ({names}; {span})",
        "no pass row is missing for the current operating day, so the current "
        "check is clear - but the earlier row(s) are not verified since "
        "their recheck window ended",
        "not a recovery: the earlier alert is closed unresolved",
    ]


def miss_line(day, name):
    """One human line for a missing pass row."""
    after = dict(EXPECTED_PASSES).get(name)
    clock = after.strftime("%H:%M") if after else "?"
    return f"{name} has no row for {day} (expected after {clock})"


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

    state = load_state(paths["state"])
    day = operating_day(now)
    rows, earlier = {}, {}
    passes_today, current = set(), []
    hist_err = None
    # Anything the outage window is meant to explain leaves no alert history at
    # all: the pass rows are still detected (a surprise must stay visible) but
    # nothing about them is carried in state while the window is in force.
    pass_suppressed = ("pass_missing" in suppressed
                       and not (outage and now.date() > outage["until"]))
    if pass_suppressed:
        state.pop("pass_missing", None)
        for key in META_KEYS:
            state.pop(key, None)
        passes_today, hist_err = read_passes(day, paths["history"])
        if not hist_err:
            current = missing_passes(day, now, passes_today)
    else:
        rows, earlier = tracked_misses(state, now, paths["history"])
        passes_today, hist_err = read_passes(day, paths["history"])
        if not hist_err:
            rows, earlier, current = review_misses(
                rows, earlier, day, passes_today, now, paths["history"])

    if hist_err:
        # never suppressed: a missing data path is a surprise even mid-outage
        conditions.append(("history_unreadable", [
            hist_err, f"data dir in use: {paths['data_dir']}"]))
    elif rows:
        msgs = [miss_line(d, name) for d in sorted(rows) for name in rows[d]]
        if not current:
            msgs.append("no pass row is missing for the current operating day, but "
                        "the row(s) above were not verified and are still absent")
        conditions.append(("pass_missing", msgs))
    elif current:
        conditions.append(("pass_missing", [miss_line(d, name) for d, name, _ in current]))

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
        if key in META_KEYS or key == "pass_missing":
            continue            # handled below: needs row evidence, not absence
        if key not in active:
            lines.append(f"TRIAL HEARTBEAT: recovered - {key}")
            del state[key]

    # --- pass_missing: only a row that appears clears it ---------------------
    if not pass_suppressed:
        for key in META_KEYS:
            state.pop(key, None)
        if rows:
            state["pass_missing_rows"] = {str(d): list(rows[d]) for d in sorted(rows)}
            if earlier:
                state["pass_missing_earlier"] = earlier
            state.setdefault("pass_missing", now.isoformat(timespec="seconds"))
        elif hist_err and state.get("pass_missing"):
            # The CSV cannot be read, so nothing about the open alert can be
            # verified: keep it carried rather than calling it recovered.
            state["pass_missing_earlier"] = earlier or {
                "count": 1, "first": "", "last": "", "names": []}
        elif earlier:
            if passes_today:
                lines.extend(unresolved_notice(earlier))
                state.pop("pass_missing", None)
            else:
                # Still not logging: this is not a clear check, so the aged-out
                # summary waits instead of becoming a message a day.
                state["pass_missing_earlier"] = earlier
        elif state.pop("pass_missing", None):
            lines.append("TRIAL HEARTBEAT: recovered - pass_missing")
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
    before = None
    if args.no_state:
        paths["state"] = os.devnull
    else:
        before = load_state(paths["state"])
    lines, _, state = check(now=now, paths=paths)
    # Save when the state changed, not only when something was printed: a run
    # that is silent because the alert was already delivered still has to
    # persist the dated miss evidence the next run will re-check.
    if not args.no_state and state != before:
        save_state(paths["state"], state)
    if lines:
        print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
