"""Pure portal fault-window overlap calculation (P-71).

No I/O and no imports from other luxpower modules so callers (trial_log,
trial_heartbeat) can share one definition without import cycles.
"""
from __future__ import annotations

import datetime

KNOWN_FAULT_CODES = ("W000",)
FAULT_DAY_HOURS = 1.0


def _parse_local_dt(raw, tzinfo=None):
    """Parse a portal naive local timestamp, aligning tzinfo when provided."""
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
        return dt.replace(tzinfo=tzinfo)
    if tzinfo is None and dt.tzinfo is not None:
        return dt.replace(tzinfo=None)
    return dt


def _event_id(event) -> str:
    for key in ("id", "recordId", "eventId"):
        val = event.get(key)
        if val is not None:
            text = str(val).strip()
            if text:
                return text
    return ""


def _contributing_overlaps(events, start, end):
    """Return list of (hours, ev_start, event_id, code) for matching events."""
    if not events or end <= start:
        return []
    tz = start.tzinfo if start.tzinfo is not None else end.tzinfo
    out = []
    for event in events:
        if not isinstance(event, dict):
            continue
        code = str(event.get("event") or "").strip()
        if code not in KNOWN_FAULT_CODES:
            continue
        ev_start = _parse_local_dt(event.get("startTime"), tzinfo=tz)
        if ev_start is None:
            continue
        renorm_raw = event.get("renormalTime")
        if renorm_raw is None or (isinstance(renorm_raw, str) and renorm_raw.strip() in ("", "_")):
            ev_end = end
        else:
            ev_end = _parse_local_dt(renorm_raw, tzinfo=tz)
            if ev_end is None:
                continue
        if ev_end <= ev_start:
            continue
        lo = max(ev_start, start)
        hi = min(ev_end, end)
        if hi <= lo:
            continue
        hours = (hi - lo).total_seconds() / 3600.0
        out.append((hours, ev_start, _event_id(event), code))
    return out


def overlap_hours(events, start, end) -> float:
    """Total hours that known-fault events overlap [start, end)."""
    return sum(hours for hours, _, _, _ in _contributing_overlaps(events, start, end))


def faulted_day(events, start, end) -> tuple[bool, str]:
    """Return (faulted, note) when known-fault overlap meets FAULT_DAY_HOURS."""
    contribs = _contributing_overlaps(events, start, end)
    total_hours = sum(hours for hours, _, _, _ in contribs)
    if total_hours < FAULT_DAY_HOURS:
        return False, ""
    ordered = sorted(contribs, key=lambda item: (item[1], item[2]))
    codes = list(dict.fromkeys(code for _, _, _, code in ordered))
    ids = list(dict.fromkeys(eid for _, _, eid, _ in ordered if eid))
    code_label = "/".join(codes)
    if ids:
        id_label = ", ".join(f"#{eid}" for eid in ids)
        return True, f"{code_label} {total_hours:.1f}h in day ({id_label})"
    return True, f"{code_label} {total_hours:.1f}h in day"
