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
  4. fault      - the live portal event list. The known fault (W000 comms
                  failure) is what makes a paused job, a frozen SoC and a missing
                  pass *expected*: while it is open those conditions are
                  suppressed, and the fault is named as context on any alert.
                  There is no dated marker file - the portal state is the window.

Each condition alerts once and then stays quiet until it clears and recurs, so a
week-long outage is one message plus a recovery note, not 168 of them. The one
asymmetry is deliberate: pass_missing is cleared only by a row that actually
appears in the history CSV; a miss that ages out unverified is reported once as
unresolved instead of being announced as recovered.

A suppression that rests on a portal read must degrade toward alerting: while the
last successful read is younger than FAULT_STATE_HOURS it is reused, so a portal
blip does not flap the alerts off and on; past that the suppression stops and
fault_state_unreadable is reported once. Because the window opens and closes with
the fault, an outage that outlives any particular date stays suppressed for the
right reason and clears itself when the fault clears.

Usage: python3 luxpower_trial_heartbeat.py [--no-state] [--offline] [--now ISO8601]
"""

import argparse
import datetime
import json
import os
import sys
import urllib.request

from luxpower import common as lpc  # noqa: E402
from luxpower import config as _cfg  # noqa: E402
from luxpower import db as ldb  # noqa: E402
from luxpower import job_runner as _jr  # noqa: E402
from luxpower import watch as luxpower_watch  # noqa: E402
from luxpower.common import load_ha_env  # noqa: E402
from luxpower.fault_window import KNOWN_FAULT_CODES  # noqa: E402

# The data this check reads is NOT the code it ships with. Resolving paths from
# __file__ meant that running the same code from a git worktree looked in the
# worktree for logs/ and reported "history CSV missing" - a false alarm caused
# by the check itself, which is the one thing a monitor must never do.
CANONICAL_JOBS = _cfg.DEFAULT_SCHEDULE_FILE
SOC_ENTITY = "sensor.luxpower_battery_soc"
BMS_COMMS_ENTITY = "sensor.luxpower_battery_comms"


def resolve_paths(data_dir=None, jobs_file=None, override_file=None):
    """Where the heartbeat reads its inputs from."""
    d = data_dir or _cfg.data_dir()
    resolved_jobs = (
        jobs_file
        or os.environ.get("LUXPOWER_SCHEDULE_FILE")
        or os.environ.get("LUXPOWER_CRON_JOBS")
        or _cfg.schedule_file()
    )
    return {
        "data_dir": d,
        "db": _cfg.db_path(),
        "jobs": resolved_jobs,
        "override": override_file or _cfg.jobs_override_file(),
    }


# Conditions that are the *expected* state while the known fault is open.
OUTAGE_SUPPRESSED = ("jobs_paused", "soc_stale", "pass_missing")
# How long a last successful portal read may stand in for a failed one. Three
# hourly runs: one blip is tolerated, a real portal outage surfaces within a
# morning, and silence never rests on an unverifiable reading.
FAULT_STATE_HOURS = 3.0
# State keys that are bookkeeping rather than alert conditions: they must not be
# swept as "recovered" when they disappear from the condition list.
STATE_ONLY_KEYS = ("pass_missing", "known_fault")

STALE_HOURS = 2.0
# When each pass should already have written a row, as local time.
EXPECTED_PASSES = (("PASS_1_MORNING", datetime.time(4, 0)), ("PASS_2_EVENING", datetime.time(17, 0)))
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


def _as_london(when: datetime.datetime) -> datetime.datetime:
    """Convert aware datetimes to Europe/London; treat naive test clocks as Europe/London."""
    if when.tzinfo is None or when.utcoffset() is None:
        return when.replace(tzinfo=lpc.LONDON_TZ)
    return when.astimezone(lpc.LONDON_TZ)


def operating_day(now):
    """The trial day `now` belongs to. Rolls over at DAY_START (02:00 London), not midnight."""
    return lpc.operating_day_for(now)


def load_state():
    """The heartbeat state, from the store (TASK-55: there is no state file)."""
    try:
        return lpc.db_heartbeat_state() or {}
    except Exception as exc:  # noqa: BLE001  # boundary fallback/logging
        print(f"Warning: heartbeat state unreadable ({exc})", file=sys.stderr)
        lpc.log_event("WARNING", "heartbeat_state_unreadable", error=str(exc))
        return {}


def save_state(state):
    """Persist the heartbeat state to the store.

    The store is the only writer, and the write is a whole-set replace: `check()` drops a
    key with `del state[key]` when a condition recovers, so the absence has to land too.
    `db_mirror_heartbeat` raises if the write does not land.
    """
    lpc.db_mirror_heartbeat(state)


def _passes_from_rows(rows, day):
    seen = set()
    for row in rows:
        ts = (row.get("timestamp") or "").strip()
        if not ts:
            continue
        try:
            when = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            continue
        if lpc.operating_day_for(when) == day:
            seen.add((row.get("execution_pass") or "").strip())
    return seen


def read_passes(day):
    """Set of execution_pass values logged for the operating day `day`.

    Reads the store the rest of the system is reading: once P-64's switch points at
    SQLite, the frozen CSV would otherwise look like "Pass 1 never ran" every day.
    """
    try:
        return _passes_from_rows(lpc.db_history_rows(), day), None
    except Exception as exc:  # noqa: BLE001  # boundary fallback/logging
        return set(), f"history store unreadable: {type(exc).__name__}"


def due_at(day, after, now=None):
    """`after` o'clock on `day` in Europe/London."""
    return datetime.datetime.combine(day, after, tzinfo=lpc.LONDON_TZ)


def missing_passes(day, now, passes):
    """(day, pass name, due time) rows `day` should have logged by `now`.

    Due-ness compares against the pass's scheduled timestamp *on `day`*, not
    against today's wall clock. Between midnight and 02:00 the operating day is
    still yesterday, and 00:30 is after yesterday's 17:00 deadline even though
    "00:30 >= 17:00" is false. The time-of-day compare that shipped first
    cleared a real miss at 00:05 on 10 Nov (pass_missing false recovery).
    """
    now_london = _as_london(now)
    out = []
    for name, after in EXPECTED_PASSES:
        if now_london >= due_at(day, after, now_london) and name not in passes:
            out.append((day, name, after))
    return out


def _rows_from_state(raw):
    out: dict[datetime.date, list[str]] = {}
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
    return {
        "count": count,
        "first": str(raw.get("first") or ""),
        "last": str(raw.get("last") or ""),
        "names": sorted({str(n) for n in (raw.get("names") or []) if str(n)}),
    }


def tracked_misses(state, now):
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
        alerted_at = _as_london(datetime.datetime.fromisoformat(str(stamp).replace("Z", "+00:00")))
    except ValueError:
        earlier = {"count": 1, "first": "", "last": "", "names": []}
        return rows, earlier
    alerted_day = operating_day(alerted_at)
    passes, err = read_passes(alerted_day)
    if err:
        # No CSV to reason from: treat the old alert as unverified, not resolved.
        earlier = {"count": 1, "first": str(alerted_day), "last": str(alerted_day), "names": []}
        return rows, earlier
    names = [
        name
        for name, after in EXPECTED_PASSES
        if alerted_at >= due_at(alerted_day, after, alerted_at) and name not in passes
    ]
    if names:
        rows[alerted_day] = names
    return rows, earlier


def review_misses(rows, earlier, day, passes_today, now):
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
            present, err = read_passes(d)
            if err:
                continue  # cannot verify: keep the miss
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
        f"TRIAL HEARTBEAT [pass_missing_unresolved]: earlier missing pass records need verification ({names}; {span})",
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


def paused_optimizer_jobs(path, override_path=None):
    """Names of optimizer/trial jobs that exist in the schedule but are paused."""
    if not os.path.exists(path):
        return [], f"schedule jobs file not found at {path}"
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        return [], f"cannot read {path}: {exc}"

    # Standalone schedule.json manifest: merge with host-mounted jobs_override.json
    if isinstance(data, dict) and "timezone" in data and isinstance(data.get("jobs"), list):
        try:
            jobs = _jr.effective_jobs(schedule_path=path, override_path=override_path)
        except (OSError, ValueError) as exc:
            return [], f"cannot read schedule/override: {exc}"
        out = []
        for job in jobs:
            name = str(job.get("name") or job.get("id") or "")
            is_trial_job = job.get("tier") == 4 or "optimizer" in name.lower() or "trial log" in name.lower()
            if not is_trial_job:
                continue
            if not job.get("enabled", True) or job.get("state") == "paused":
                out.append(name)
        return out, None

    # Explicit legacy jobs.json dict/list (used by existing unit harnesses)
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
    """(value, hours_since_last_report, error).

    Prefers HA 2024.4+ `last_reported` over `last_changed`/`last_updated` so a
    healthy battery sitting on a 100% or reserve-floor plateau does not age out (#81).
    """
    base = (env.get("HA_URL") or "").rstrip("/")
    token = env.get("HA_TOKEN")
    if not base or not token:
        return None, None, "HA_URL/HA_TOKEN not configured"
    req = urllib.request.Request(  # noqa: S310  # http/https URL from config or fixed endpoint
        f"{base}/api/states/{entity}",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as res:  # noqa: S310  # http/https URL from config or fixed endpoint
            payload = json.loads(res.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - reported, not raised
        return None, None, f"cannot read {entity}: {exc}"
    last = payload.get("last_reported") or payload.get("last_changed") or payload.get("last_updated")
    age = None
    if last:
        try:
            dt = datetime.datetime.fromisoformat(last.replace("Z", "+00:00"))
            if dt.tzinfo is None or dt.utcoffset() is None:
                dt = dt.replace(tzinfo=datetime.UTC)
            age = (datetime.datetime.now(datetime.UTC) - dt.astimezone(datetime.UTC)).total_seconds() / 3600.0
        except (ValueError, TypeError):
            age = None
    try:
        value = float(payload.get("state"))
    except (TypeError, ValueError):
        value = None
    return value, age, None


def sync_age_hours(now, db_path=None):
    """Hours since `sync_state.last_good_at` in SQLite, or None if unavailable (#81)."""
    try:
        sync = ldb.sync_state(path=db_path) or {}
    except Exception:  # noqa: BLE001 - falls back to HA timestamp
        return None
    raw = sync.get("last_good_at")
    if not raw:
        return None
    last_dt = ldb.parse_ts(str(raw))
    if last_dt is None:
        return None
    now_utc = _as_london(now).astimezone(datetime.UTC)
    return max(0.0, (now_utc - last_dt).total_seconds() / 3600.0)


def bms_held_state(env, *, db_path=None, day=None):
    """Return (is_held, reason) from `soc_history.is_held` and HA `battery_comms` (#81)."""
    try:
        rows = ldb.soc_history_rows(operating_day=day, path=db_path)
    except Exception:  # noqa: BLE001 - best-effort check
        rows = []
    if rows:
        latest = rows[-1]
        qual = str(latest.get("data_quality") or "").strip().upper()
        if latest.get("is_held") == 1 or qual == "BMS_DOWN":
            return True, "latest soc_history sample is marked held (BMS comms down)"

    base = (env.get("HA_URL") or "").rstrip("/") if isinstance(env, dict) else ""
    token = env.get("HA_TOKEN") if isinstance(env, dict) else None
    if base and token:
        req = urllib.request.Request(  # noqa: S310  # http/https URL from config or fixed endpoint
            f"{base}/api/states/{BMS_COMMS_ENTITY}",
            headers={"Authorization": f"Bearer {token}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as res:  # noqa: S310  # http/https URL from config or fixed endpoint
                payload = json.loads(res.read().decode("utf-8"))
        except Exception:  # noqa: BLE001 - optional HA sensor
            payload = None
        if isinstance(payload, dict):
            state_txt = str(payload.get("state") or "").strip().lower()
            if state_txt == "failed":
                return True, f"{BMS_COMMS_ENTITY} reports 'failed' (BMS comms failure)"
    return False, None


def fault_state_from_events(active, now):
    """The known-fault decision derived from the portal's active event list.

    Reads the shape luxpower_watch.active_events() actually produces: `code` is the
    event code, `key` the code|text mute key. The fallback keeps a hand-built dict
    (or an older producer) working instead of silently reporting "no fault".
    """
    stamp = now.isoformat(timespec="seconds")
    for e in active or []:
        code = str(e.get("code") or "").strip()
        if not code:
            code = str(e.get("key") or "").split("|", 1)[0].strip()
        if code in KNOWN_FAULT_CODES:
            return {
                "open": True,
                "code": code,
                "message": str(e.get("message") or "").strip(),
                "start": str(e.get("start") or "").strip(),
                "observed_at": stamp,
            }
    return {"open": False, "code": "", "message": "", "start": "", "observed_at": stamp}


def read_fault_state(reader, now):
    """(state, events, error). state and events are None when the portal was unreadable."""
    try:
        events = reader()
    except Exception as exc:  # noqa: BLE001 - reported, not raised
        return None, None, f"cannot read portal events: {type(exc).__name__}: {exc}"
    if events is None:
        return None, None, "portal event read returned nothing"
    return fault_state_from_events(events, now), list(events), None


def cached_fault(state, now):
    """The last successful observation, while it is still fresh enough to trust.

    A transient portal failure mid-fault must not flap the suppression off and on:
    the same frozen SoC would alert and then announce a bogus recovery. Past
    FAULT_STATE_HOURS the cache is discarded and normal alerting resumes, because
    silence must never rest on a reading nobody can verify.
    """
    raw = state.get("known_fault")
    if not isinstance(raw, dict):
        return None
    try:
        seen = _as_london(datetime.datetime.fromisoformat(str(raw.get("observed_at") or "").replace("Z", "+00:00")))
    except ValueError:
        return None
    age = (_as_london(now).astimezone(datetime.UTC) - seen.astimezone(datetime.UTC)).total_seconds() / 3600.0
    if age < 0 or age > FAULT_STATE_HOURS:
        return None
    return raw


def fault_context(active):
    """Clean-text context lines for the events the portal reports as active."""
    out = []
    for e in active or []:
        message = str(e.get("message") or e.get("key") or "").strip()
        start = str(e.get("start") or "").strip() or "unknown start"
        out.append(f"active fault: {message} (since {start})")
    return out


def cleared_notice(previous):
    """One line for the open -> closed transition, with the evidence for it."""
    code = previous.get("code") or "known fault"
    start = previous.get("start") or "unknown start"
    return (
        "TRIAL HEARTBEAT: known fault cleared - "
        f"{code} since {start} is no longer active on the portal, "
        "normal alerting resumed"
    )


def check(
    now=None,
    env=None,
    paths=None,
    soc_reader=None,
    data_dir=None,
    jobs_file=None,
    fault_reader=None,
    use_state=True,
    bms_reader=None,
):
    """Return (alert_lines, conditions, state). The SoC and portal reads hit the network."""
    now = _as_london(now) if now is not None else datetime.datetime.now(lpc.LONDON_TZ)
    env = env if env is not None else load_ha_env()
    paths = paths or resolve_paths(data_dir, jobs_file)
    conditions = []

    state = load_state() if use_state else {}
    previous = state.get("known_fault") if isinstance(state.get("known_fault"), dict) else None

    # The known-fault window is derived from the portal, not from a dated marker:
    # it opens and closes with the fault, so an outage that outlives any particular
    # date needs no re-declaration. A failed read may reuse the last fresh
    # observation for FAULT_STATE_HOURS; past that, suppression stops and the
    # failure is reported rather than being allowed to keep the alerts quiet.
    fresh, faults_live, fault_err = read_fault_state(fault_reader or luxpower_watch.portal_active_events, now)
    fault = fresh if fresh is not None else cached_fault(state, now)
    if fresh is not None:
        state["known_fault"] = fresh
    outage_open = bool(fault and fault.get("open"))
    suppressed = set(OUTAGE_SUPPRESSED) if outage_open else set()
    if fault_err and fault is None:
        conditions.append(
            (
                "fault_state_unreadable",
                [
                    fault_err,
                    "suppression is not applied: a portal read that cannot be verified must not "
                    "silence the expected-state alerts",
                ],
            )
        )

    lines = []
    # The transition is only claimable from a fresh read - a failed one proves nothing.
    if fresh is not None and previous and previous.get("open") and not outage_open:
        lines.append(cleared_notice(previous))

    paused, job_err = paused_optimizer_jobs(paths["jobs"], override_path=paths.get("override"))
    if job_err:
        conditions.append(("jobs_unreadable", [job_err]))
    elif paused:
        conditions.append(
            (
                "jobs_paused",
                [
                    "paused optimizer job(s): " + ", ".join(paused),
                    "the trial is not accruing days while these are paused",
                ],
            )
        )

    day = operating_day(now)
    rows, earlier = {}, {}
    passes_today, current = set(), []
    hist_err = None
    # Anything the known fault explains leaves no alert history at all: the pass
    # rows are still detected (a surprise must stay visible) but nothing about them
    # is carried in state while the fault is open.
    pass_suppressed = "pass_missing" in suppressed
    if pass_suppressed:
        state.pop("pass_missing", None)
        for key in META_KEYS:
            state.pop(key, None)
        passes_today, hist_err = read_passes(day)
        if not hist_err:
            current = missing_passes(day, now, passes_today)
    else:
        rows, earlier = tracked_misses(state, now)
        passes_today, hist_err = read_passes(day)
        if not hist_err:
            rows, earlier, current = review_misses(rows, earlier, day, passes_today, now)

    if hist_err:
        # never suppressed: a missing data path is a surprise even mid-outage
        conditions.append(("history_unreadable", [hist_err, f"data dir in use: {paths['data_dir']}"]))
    elif rows:
        msgs = [miss_line(d, name) for d in sorted(rows) for name in rows[d]]
        if not current:
            msgs.append(
                "no pass row is missing for the current operating day, but "
                "the row(s) above were not verified and are still absent"
            )
        conditions.append(("pass_missing", msgs))
    elif current:
        conditions.append(("pass_missing", [miss_line(d, name) for d, name, _ in current]))

    value, ha_age, soc_err = (soc_reader or soc_state)(env)
    sync_age = sync_age_hours(now, db_path=paths.get("db"))
    age = sync_age if sync_age is not None else ha_age
    bms_held, bms_reason = (
        bms_reader(env, db_path=paths.get("db"), day=day)
        if bms_reader is not None
        else bms_held_state(env, db_path=paths.get("db"), day=day)
    )
    if soc_err:
        conditions.append(("soc_unreadable", [soc_err]))
    elif value is None:
        conditions.append(("soc_unreadable", [f"{SOC_ENTITY} has no numeric state"]))
    elif age is not None and age > STALE_HOURS:
        conditions.append(
            (
                "soc_stale",
                [
                    f"sync telemetry stale for {age:.1f}h (currently {value:.0f}%, alert threshold {STALE_HOURS:.0f}h)",
                    "no fresh telemetry poll has landed; check ha_sync or the portal/HA link",
                ],
            )
        )
    elif bms_held:
        conditions.append(
            (
                "soc_stale",
                [
                    f"battery SoC is held / BMS comms failed (currently {value:.0f}%): {bms_reason}",
                    "sync telemetry is polling, but the BMS link is reporting held/frozen SoC",
                ],
            )
        )

    faults = fault_context(faults_live)

    for key, msgs in conditions:
        expected = key in suppressed
        if expected:
            state.pop(key, None)  # expected while the fault is open: keep no alert history
            continue
        if state.get(key):
            continue  # already alerted
        state[key] = now.isoformat(timespec="seconds")
        lines.append(f"TRIAL HEARTBEAT [{key}]: " + msgs[0])
        lines.extend("  " + m for m in msgs[1:])
        if faults:
            lines.extend("  [" + c + "]" for c in faults)
    active_keys = {k for k, _ in conditions if k not in suppressed}
    for key in list(state.keys()):
        if key in META_KEYS or key in STATE_ONLY_KEYS:
            continue  # handled below: needs row evidence, not absence
        if key not in active_keys:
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
            state["pass_missing_earlier"] = earlier or {"count": 1, "first": "", "last": "", "names": []}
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


def offline_fault_reader():
    """Stand-in for the portal read when --offline is passed (tests, no network)."""
    raise RuntimeError("offline mode: portal read skipped")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-state", action="store_true", help="report without reading/writing state")
    ap.add_argument(
        "--offline", action="store_true", help="skip the portal read; known-fault state is unavailable (testing)"
    )
    ap.add_argument("--now", help="ISO timestamp to evaluate against (testing)")
    ap.add_argument("--data-dir", help=f"data root (default {_cfg.DEFAULT_DATA_DIR})")
    ap.add_argument("--jobs-file", help=f"schedule manifest (default {CANONICAL_JOBS})")
    ap.add_argument("--override-file", help="jobs_override.json path (optional)")
    args = ap.parse_args([] if argv is None else argv)

    now = datetime.datetime.fromisoformat(args.now) if args.now else None
    paths = resolve_paths(args.data_dir, args.jobs_file, args.override_file)
    before = None if args.no_state else load_state()
    lines, _, state = check(
        now=now, paths=paths, fault_reader=offline_fault_reader if args.offline else None, use_state=not args.no_state
    )
    # Save when the state changed, not only when something was printed: a run
    # that is silent because the alert was already delivered still has to
    # persist the dated miss evidence the next run will re-check.
    if not args.no_state and state != before:
        save_state(state)
    if lines:
        print("\n".join(lines))
    lpc.log_event("WARNING" if lines else "INFO", "heartbeat_run", alerts=len(lines) or None)
    return 0
