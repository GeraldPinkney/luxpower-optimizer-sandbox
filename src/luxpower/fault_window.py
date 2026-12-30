"""Pure portal fault-window overlap calculation (P-71).

No I/O and no imports from other luxpower modules so callers (trial_log,
trial_heartbeat) can share one definition without import cycles.
"""

from __future__ import annotations

import datetime
from zoneinfo import ZoneInfo

KNOWN_FAULT_CODES = ("W000",)
FAULT_DAY_HOURS = 1.0
LONDON_TZ = ZoneInfo("Europe/London")


def _as_aware(dt: datetime.datetime, tzinfo: datetime.tzinfo) -> datetime.datetime:
    """Attach `tzinfo` to naive datetimes (fold=0); preserve existing tzinfo."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tzinfo, fold=0)
    return dt


def _parse_local_dt(raw, tzinfo=LONDON_TZ):
    """Parse a portal timestamp; naive portal stamps default to `tzinfo` (fold=0)."""
    if raw is None or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if tzinfo is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=tzinfo, fold=0)
    if tzinfo is None and dt.tzinfo is not None:
        return dt.replace(tzinfo=None)
    return dt


def _is_ambiguous_local(dt: datetime.datetime) -> bool:
    """True when `dt` falls in a repeated DST fallback hour (fold=0 and fold=1 offsets differ)."""
    if dt.tzinfo is None:
        return False
    return dt.replace(fold=0).utcoffset() != dt.replace(fold=1).utcoffset()


def _event_id(event) -> str:
    for key in ("id", "recordId", "eventId"):
        val = event.get(key)
        if val is not None:
            text = str(val).strip()
            if text:
                return text
    return ""


def _contributing_overlaps(events, start, end):
    """Return list of (hours, ev_start_utc, event_id, code) for matching events.

    Naive window bounds and naive portal timestamps default to Europe/London
    (fold=0). If a naive `renormalTime` lands in an ambiguous autumn fallback
    hour with `ev_end <= ev_start`, fold=1 is tried so events spanning the
    02:00 BST -> 01:00 GMT rollback are measured accurately. All comparisons and
    elapsed-time subtractions run in UTC to avoid PEP 495 wall-clock drift.
    """
    if not events:
        return []
    start_utc = _as_aware(start, LONDON_TZ).astimezone(datetime.UTC)
    end_utc = _as_aware(end, LONDON_TZ).astimezone(datetime.UTC)
    if end_utc <= start_utc:
        return []
    out = []
    for event in events:
        if not isinstance(event, dict):
            continue
        code = str(event.get("event") or "").strip()
        if code not in KNOWN_FAULT_CODES:
            continue
        ev_start = _parse_local_dt(event.get("startTime"), tzinfo=LONDON_TZ)
        if ev_start is None:
            continue
        ev_start_utc = ev_start.astimezone(datetime.UTC)
        renorm_raw = event.get("renormalTime")
        if renorm_raw is None or (isinstance(renorm_raw, str) and renorm_raw.strip() in ("", "_")):
            ev_end_utc = end_utc
        else:
            ev_end = _parse_local_dt(renorm_raw, tzinfo=LONDON_TZ)
            if ev_end is None:
                continue
            ev_end_utc = ev_end.astimezone(datetime.UTC)
            if ev_end_utc <= ev_start_utc and _is_ambiguous_local(ev_end):
                cand = ev_end.replace(fold=1).astimezone(datetime.UTC)
                if cand > ev_start_utc:
                    ev_end_utc = cand
        if ev_end_utc <= ev_start_utc:
            continue
        lo = max(ev_start_utc, start_utc)
        hi = min(ev_end_utc, end_utc)
        if hi <= lo:
            continue
        out.append((lo, hi, ev_start_utc, _event_id(event), code))
    return out


def _merged_overlap_hours(contribs) -> float:
    """Return total union duration in hours across possibly overlapping (lo, hi) intervals."""
    if not contribs:
        return 0.0
    intervals = sorted((lo, hi) for lo, hi, _, _, _ in contribs)
    cur_lo, cur_hi = intervals[0]
    total_s = 0.0
    for lo, hi in intervals[1:]:
        if lo <= cur_hi:
            if hi > cur_hi:
                cur_hi = hi
        else:
            total_s += (cur_hi - cur_lo).total_seconds()
            cur_lo, cur_hi = lo, hi
    total_s += (cur_hi - cur_lo).total_seconds()
    return total_s / 3600.0


def overlap_hours(events, start, end) -> float:
    """Total union hours that known-fault events overlap [start, end)."""
    return _merged_overlap_hours(_contributing_overlaps(events, start, end))


def faulted_day(events, start, end) -> tuple[bool, str]:
    """Return (faulted, note) when known-fault overlap meets FAULT_DAY_HOURS."""
    contribs = _contributing_overlaps(events, start, end)
    total_hours = _merged_overlap_hours(contribs)
    if total_hours < FAULT_DAY_HOURS:
        return False, ""
    ordered = sorted(contribs, key=lambda item: (item[2], item[3]))
    codes = list(dict.fromkeys(code for _, _, _, _, code in ordered))
    ids = list(dict.fromkeys(eid for _, _, _, eid, _ in ordered if eid))
    code_label = "/".join(codes)
    if ids:
        id_label = ", ".join(f"#{eid}" for eid in ids)
        return True, f"{code_label} {total_hours:.1f}h in day ({id_label})"
    return True, f"{code_label} {total_hours:.1f}h in day"
