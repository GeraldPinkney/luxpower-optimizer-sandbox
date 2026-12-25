"""Offline Stage 2 interlocks & safety rails (TASK-71).

Validates every planner ``plan`` and ``stage2_executor.ChangeSet`` before any
write could ever be attempted. Strictly offline and read-only: zero network
calls, zero write endpoints, and zero side effects.

Enforced interlocks:
1. Allowlist enforcement (refuses any unapproved parameter, and explicitly
   refuses ``HOLD_AC_CHARGE_START_BATTERY_SOC`` outside the 0-127 read range).
2. Stale plan rejection (missing/invalid ``generated_at``/``timestamp``,
   age > ``max_plan_age_minutes``, or mismatched ``operating_day``).
3. Active fault rejection (refuses if any active portal event such as ``W000``
   or an open/unrecovered event is present, or if event state is missing).
4. 25% forced-discharge floor (refuses any forced-discharge SoC limit below
   ``optimizer.FORCED_DISCHARGE_MIN_SOC_PERCENT``, since hardware EOD is 10%).
5. Window-internal write block (refuses writes when ``now`` in Europe/London
   is inside an active AC charge or forced-discharge window).
"""

from __future__ import annotations

import datetime
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo

from luxpower import common as lpc
from luxpower import optimizer as lpo
from luxpower import planner as _planner
from luxpower import stage2_executor as s2
from luxpower import watch as lpw

LONDON_TZ = ZoneInfo("Europe/London")
DEFAULT_MAX_PLAN_AGE_MINUTES = 120.0
AC_CHARGE_START_OFFSET_MINUTES: int = _planner.AC_CHARGE_START_OFFSET_MINUTES
_GATE_TOKEN = object()
FORCED_DISCHARGE_MIN_SOC_PERCENT = float(lpo.FORCED_DISCHARGE_MIN_SOC_PERCENT)
HARDWARE_EOD_SOC_PERCENT = 10.0

APPROVED_ALLOWLIST_CATEGORIES: tuple[str, ...] = tuple(lpo.WRITE_ALLOWLIST)
_ALLOWLIST_SET: frozenset[str] = frozenset(APPROVED_ALLOWLIST_CATEGORIES)
APPROVED_WRITE_PARAMETERS: frozenset[str] = frozenset(
    param for params in s2.CATEGORY_PARAMETERS.values() for param in params
)
# Outside the 0-127 register read range in docs/stage2-control-path.md, so
# writes cannot be verified by read-back and must always be refused.
FORBIDDEN_PARAMETERS: frozenset[str] = frozenset({
    "HOLD_AC_CHARGE_START_BATTERY_SOC",
})

_AC_WINDOW_PARAMS = (
    "HOLD_AC_CHARGE_START_HOUR",
    "HOLD_AC_CHARGE_START_MINUTE",
    "HOLD_AC_CHARGE_END_HOUR",
    "HOLD_AC_CHARGE_END_MINUTE",
)
_FD_WINDOW_PARAMS = (
    "HOLD_FORCED_DISCHARGE_START_HOUR",
    "HOLD_FORCED_DISCHARGE_START_MINUTE",
    "HOLD_FORCED_DISCHARGE_END_HOUR",
    "HOLD_FORCED_DISCHARGE_END_MINUTE",
)


class InterlockError(s2.Stage2ExecutorError):
    """Raised when one or more Stage 2 safety interlocks refuse a write."""

    def __init__(
        self,
        reasons: Sequence[str],
        *,
        result: InterlockResult | None = None,
    ) -> None:
        self.reasons = list(reasons)
        self.result = result
        detail = "; ".join(self.reasons) if self.reasons else "interlock check failed"
        super().__init__(f"Stage 2 interlock refused write: {detail}")


@dataclass(frozen=True)
class InterlockResult:
    """Structured outcome of evaluating all Stage 2 safety interlocks."""

    allowed: bool
    reasons: list[str] = field(default_factory=list)
    checked_at: str = ""
    operating_day: str | None = None
    checks: dict[str, bool] = field(default_factory=dict)
    _issued_token: object = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable dictionary representation."""
        return {
            "allowed": self.allowed,
            "reasons": list(self.reasons),
            "checked_at": self.checked_at,
            "operating_day": self.operating_day,
            "checks": dict(self.checks),
        }


def _resolve_now(now: datetime.datetime | str | None) -> datetime.datetime:
    """Normalise ``now`` into a timezone-aware ``Europe/London`` datetime."""
    if now is None:
        return datetime.datetime.now(LONDON_TZ)
    if isinstance(now, datetime.datetime):
        dt = now if now.tzinfo is not None else now.replace(tzinfo=LONDON_TZ)
        return dt.astimezone(LONDON_TZ)
    if isinstance(now, str):
        text = now.strip()
        if not text:
            raise ValueError("now cannot be blank")
        normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        dt = datetime.datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=LONDON_TZ)
        return dt.astimezone(LONDON_TZ)
    raise ValueError(f"now must be datetime, ISO str, or None, got {type(now).__name__}")


def _parse_iso_timestamp(raw: Any) -> datetime.datetime | None:
    """Parse an ISO-8601 timestamp, defaulting naive stamps to UTC."""
    if isinstance(raw, datetime.datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=datetime.UTC)
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=datetime.UTC)


def _operating_day_for(now_london: datetime.datetime) -> str:
    """Return the 02:00-02:00 Europe/London operating day ISO date string."""
    return lpc.operating_day_for(now_london).isoformat()


def _is_truthy(value: Any) -> bool:
    """Interpret WManage boolean or string/int flags consistently."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on")
    return False


def _extract_changeset(
    changeset: s2.ChangeSet | Mapping[str, Any],
) -> tuple[list[s2.ParameterChange], str | None]:
    """Extract parameter entries and operating_day from a ChangeSet or dict."""
    if isinstance(changeset, s2.ChangeSet):
        return list(changeset.changes) + list(changeset.unchanged), changeset.operating_day
    if not isinstance(changeset, Mapping):
        raise InterlockError(
            [f"changeset must be a ChangeSet or mapping, got {type(changeset).__name__}"]
        )

    entries: list[s2.ParameterChange] = []
    for bucket, default_changed in (("changes", True), ("unchanged", False)):
        raw_list = changeset.get(bucket, [])
        if raw_list is None:
            continue
        if not isinstance(raw_list, (list, tuple)):
            raise InterlockError([f"changeset.{bucket} must be a sequence"])
        for item in raw_list:
            if isinstance(item, s2.ParameterChange):
                entries.append(item)
                continue
            if not isinstance(item, Mapping):
                raise InterlockError(
                    [f"changeset.{bucket} items must be mappings, got {type(item).__name__}"]
                )
            if "param" not in item:
                raise InterlockError([f"changeset.{bucket} item missing 'param'"])
            entries.append(
                s2.ParameterChange(
                    param=str(item["param"]),
                    current_value=item.get("current_value"),
                    target_value=item.get("target_value"),
                    category=str(item.get("category") or ""),
                    changed=bool(item.get("changed", default_changed)),
                )
            )
    op_day = changeset.get("operating_day")
    return entries, str(op_day) if op_day is not None else None


def _check_allowlist(
    plan: Mapping[str, Any],
    entries: Sequence[s2.ParameterChange],
) -> list[str]:
    """Enforce the Stage 2 write allowlist on plan categories and ChangeSet targets."""
    reasons: list[str] = []
    plan_allowed: set[str] | None = set(_ALLOWLIST_SET)

    raw_allowlist = plan.get("allowlist")
    if raw_allowlist is not None:
        if not isinstance(raw_allowlist, (list, tuple, set, frozenset)):
            reasons.append(
                f"allowlist violation: plan allowlist must be a sequence, got {type(raw_allowlist).__name__}"
            )
            plan_allowed = None
        else:
            disallowed: list[Any] = []
            plan_allowed_set: set[str] = set()
            for cat in raw_allowlist:
                try:
                    in_set = cat in _ALLOWLIST_SET
                except TypeError:
                    in_set = False
                if in_set:
                    plan_allowed_set.add(cat)
                else:
                    disallowed.append(cat)
            if disallowed:
                reasons.append(
                    f"allowlist violation: plan allowlist contains unapproved categories: {disallowed}"
                )
            plan_allowed = plan_allowed_set

    for entry in entries:
        param = entry.param
        category = entry.category
        if param in FORBIDDEN_PARAMETERS:
            reasons.append(
                f"allowlist violation: parameter {param!r} is explicitly refused "
                f"(outside the 0-127 read range and unverifiable)"
            )
            continue
        if param not in APPROVED_WRITE_PARAMETERS:
            reasons.append(
                f"allowlist violation: parameter {param!r} is not in the approved Stage 2 allowlist"
            )
            continue
        if category not in _ALLOWLIST_SET or param not in s2.CATEGORY_PARAMETERS.get(category, ()):
            reasons.append(
                f"allowlist violation: parameter {param!r} does not match approved category {category!r}"
            )
            continue
        if plan_allowed is not None and category not in plan_allowed:
            reasons.append(
                f"allowlist violation: parameter {param!r} (category {category!r}) "
                f"is not permitted by plan allowlist"
            )

    return reasons


def _check_plan_freshness(
    plan: Mapping[str, Any],
    changeset_operating_day: str | None,
    now_london: datetime.datetime,
    max_plan_age_minutes: float,
) -> list[str]:
    """Reject plans with missing/invalid/stale timestamps or wrong operating_day."""
    reasons: list[str] = []

    raw_ts = plan.get("generated_at")
    ts_field = "generated_at"
    if raw_ts is None or (isinstance(raw_ts, str) and not raw_ts.strip()):
        raw_ts = plan.get("timestamp")
        ts_field = "timestamp"

    if raw_ts is None or (isinstance(raw_ts, str) and not raw_ts.strip()):
        reasons.append("stale plan: missing generated_at/timestamp")
    else:
        plan_ts = _parse_iso_timestamp(raw_ts)
        if plan_ts is None:
            reasons.append(f"stale plan: invalid {ts_field} {raw_ts!r}")
        else:
            now_utc = now_london.astimezone(datetime.UTC)
            plan_utc = plan_ts.astimezone(datetime.UTC)
            age_minutes = (now_utc - plan_utc).total_seconds() / 60.0
            if age_minutes > max_plan_age_minutes:
                reasons.append(
                    f"stale plan: {ts_field} is {age_minutes:.1f} min old "
                    f"(max {max_plan_age_minutes:.1f} min)"
                )
            elif age_minutes < -5.0:
                reasons.append(
                    f"stale plan: {ts_field} is {-age_minutes:.1f} min in the future"
                )

    expected_day = _operating_day_for(now_london)
    raw_day = plan.get("operating_day")
    if raw_day is None or (isinstance(raw_day, str) and not raw_day.strip()):
        reasons.append("stale plan: missing operating_day")
    else:
        plan_day: str | None = None
        if isinstance(raw_day, datetime.date) and not isinstance(raw_day, datetime.datetime):
            plan_day = raw_day.isoformat()
        elif isinstance(raw_day, str):
            try:
                plan_day = datetime.date.fromisoformat(raw_day.strip()).isoformat()
            except ValueError:
                plan_day = None
        if plan_day is None:
            reasons.append(f"stale plan: invalid operating_day {raw_day!r}")
        else:
            if plan_day != expected_day:
                reasons.append(
                    f"stale plan: operating_day {plan_day!r} does not match "
                    f"current operating_day {expected_day!r}"
                )
            if (
                changeset_operating_day is not None
                and changeset_operating_day.strip()
                and changeset_operating_day.strip() != plan_day
            ):
                reasons.append(
                    f"stale plan: changeset operating_day {changeset_operating_day!r} "
                    f"does not match plan operating_day {plan_day!r}"
                )

    return reasons


def _normalize_active_events(
    active_events: Iterable[Mapping[str, Any]] | Mapping[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Normalise raw WManage payloads or ``watch.active_events()`` lists."""
    if active_events is None:
        return [], [
            "active fault check: active_events must be provided "
            "(pass [] when portal reports no active events)"
        ]

    if isinstance(active_events, Mapping):
        if active_events.get("success") is False:
            return [], ["active fault check: portal event payload indicates failed read (success=false)"]
        if "rows" in active_events:
            rows = active_events.get("rows")
            if not isinstance(rows, (list, tuple)):
                return [], ["active fault check: malformed event payload ('rows' must be a sequence)"]
            items: Sequence[Any] = rows
        elif "event" in active_events or "code" in active_events:
            items = [active_events]
        else:
            return [], ["active fault check: malformed event payload mapping (expected 'rows')"]
    elif isinstance(active_events, (str, bytes)) or not isinstance(active_events, Iterable):
        return [], [
            f"active fault check: active_events must be an iterable or event-list mapping, "
            f"got {type(active_events).__name__}"
        ]
    else:
        items = list(active_events)

    raw_rows: list[Mapping[str, Any]] = []
    normalized_active: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            return [], [
                f"active fault check: event entry must be a mapping, got {type(item).__name__}"
            ]
        # Normalized items from watch.active_events() carry 'code' and lack raw 'event'.
        if "code" in item and "event" not in item:
            status = str(item.get("status") or "").strip().upper()
            if status != "CLOSE":
                normalized_active.append(dict(item))
        else:
            raw_rows.append(item)

    if raw_rows:
        normalized_active.extend(lpw.active_events(raw_rows))

    return normalized_active, []


def _check_active_faults(
    active_events: Iterable[Mapping[str, Any]] | Mapping[str, Any] | None,
) -> list[str]:
    """Refuse writes when any active portal fault/event is present."""
    active, errors = _normalize_active_events(active_events)
    if errors:
        return errors
    if not active:
        return []

    labels: list[str] = []
    for evt in active:
        label = (
            str(evt.get("message") or "").strip()
            or str(evt.get("code") or "").strip()
            or str(evt.get("key") or "").strip()
            or "unknown event"
        )
        if label not in labels:
            labels.append(label)
    return [f"active portal fault/event(s) present: {', '.join(labels)}"]


def _resolve_snapshot(
    snapshot: Mapping[str, Any] | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Unwrap a WManage device snapshot once, failing closed on missing or invalid payloads."""
    if snapshot is None:
        return None, "window check: no snapshot supplied"
    try:
        return s2._unwrap_snapshot(snapshot), None
    except (s2.Stage2ExecutorError, TypeError, ValueError) as exc:
        return None, f"window check: invalid snapshot ({exc})"


def _check_forced_discharge_floor(
    plan: Mapping[str, Any],
    entries: Sequence[s2.ParameterChange],
    snapshot_params: Mapping[str, Any] | None = None,
) -> list[str]:
    """Enforce the 25% forced-discharge SoC floor (hardware EOD is 10%).

    Validates explicit ``HOLD_FORCED_DISCHG_SOC_LIMIT`` entries, any plan
    ``forced_discharge_reserve_soc``, and — whenever forced discharge is enabled
    by ``entries`` or remains enabled in ``snapshot_params`` without an explicit
    ``HOLD_FORCED_DISCHG_SOC_LIMIT`` write — the device's effective
    ``HOLD_FORCED_DISCHG_SOC_LIMIT`` from ``snapshot_params`` (failing closed if
    absent or if the snapshot is unavailable).
    """
    reasons: list[str] = []
    floor = FORCED_DISCHARGE_MIN_SOC_PERCENT

    def _validate_soc(label: str, raw_val: Any) -> None:
        if isinstance(raw_val, bool) or raw_val is None:
            reasons.append(f"safety floor violation: {label} must be numeric, got {raw_val!r}")
            return
        try:
            numeric = float(raw_val)
        except (TypeError, ValueError):
            reasons.append(f"safety floor violation: {label} must be numeric, got {raw_val!r}")
            return
        if not math.isfinite(numeric):
            reasons.append(f"safety floor violation: {label} must be finite, got {raw_val!r}")
            return
        if numeric < floor:
            reasons.append(
                f"safety floor violation: {label}={numeric:g}% is below the {floor:g}% "
                f"forced-discharge floor (hardware EOD is {HARDWARE_EOD_SOC_PERCENT:g}%)"
            )
        elif numeric > 100.0:
            reasons.append(
                f"safety floor violation: {label}={numeric:g}% exceeds 100%"
            )

    entry_limit_present = False
    for entry in entries:
        if entry.param == "HOLD_FORCED_DISCHG_SOC_LIMIT" or entry.category == "forced_discharge_soc_limit":
            _validate_soc(entry.param, entry.target_value)
            if entry.param == "HOLD_FORCED_DISCHG_SOC_LIMIT":
                entry_limit_present = True

    if "forced_discharge_reserve_soc" in plan and plan.get("forced_discharge_reserve_soc") is not None:
        _validate_soc("plan.forced_discharge_reserve_soc", plan.get("forced_discharge_reserve_soc"))

    target_params = {entry.param: entry.target_value for entry in entries}
    if "FUNC_FORCED_DISCHG_EN" in target_params:
        fd_enabled = _is_truthy(target_params["FUNC_FORCED_DISCHG_EN"])
    else:
        fd_enabled = bool(
            snapshot_params is not None and _is_truthy(snapshot_params.get("FUNC_FORCED_DISCHG_EN"))
        )

    if fd_enabled and not entry_limit_present:
        if snapshot_params is None:
            reasons.append(
                "safety floor violation: forced discharge enabled without "
                "HOLD_FORCED_DISCHG_SOC_LIMIT entry and no valid snapshot"
            )
        elif (
            "HOLD_FORCED_DISCHG_SOC_LIMIT" not in snapshot_params
            or snapshot_params.get("HOLD_FORCED_DISCHG_SOC_LIMIT") is None
        ):
            reasons.append(
                "safety floor violation: effective HOLD_FORCED_DISCHG_SOC_LIMIT "
                "missing from both changeset and snapshot"
            )
        else:
            _validate_soc(
                "snapshot.HOLD_FORCED_DISCHG_SOC_LIMIT",
                snapshot_params["HOLD_FORCED_DISCHG_SOC_LIMIT"],
            )

    return reasons


def _parse_hhmm_minutes(raw: Any) -> int | None:
    """Parse ``'HH:MM'`` into minutes since midnight ``[0, 1440)``."""
    if not isinstance(raw, str) or ":" not in raw:
        return None
    parts = raw.strip().split(":")
    if len(parts) != 2:
        return None
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def _parse_hour_minute_pair(hour_raw: Any, min_raw: Any) -> int | None:
    """Parse WManage hour/minute parameter values into minutes since midnight."""
    if isinstance(hour_raw, bool) or isinstance(min_raw, bool):
        return None
    if hour_raw is None or min_raw is None:
        return None
    try:
        hour = int(hour_raw)
        minute = int(min_raw)
    except (TypeError, ValueError):
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def _format_window(start_min: int, end_min: int) -> str:
    return (
        f"{start_min // 60:02d}:{start_min % 60:02d}-"
        f"{end_min // 60:02d}:{end_min % 60:02d}"
    )


def _window_from_mapping(window: Any) -> tuple[int, int] | None:
    if not isinstance(window, Mapping):
        return None
    start_min = _parse_hhmm_minutes(window.get("start"))
    end_min = _parse_hhmm_minutes(window.get("end"))
    if start_min is None or end_min is None:
        return None
    return start_min, end_min


def _window_from_param_map(
    param_map: Mapping[str, Any],
    param_names: tuple[str, str, str, str],
) -> tuple[int, int] | None:
    sh, sm, eh, em = param_names
    start_min = _parse_hour_minute_pair(param_map.get(sh), param_map.get(sm))
    end_min = _parse_hour_minute_pair(param_map.get(eh), param_map.get(em))
    if start_min is None or end_min is None:
        return None
    return start_min, end_min


def _is_in_window(now_minutes: int, start_min: int, end_min: int) -> bool:
    """True when ``now_minutes`` is in ``[start_min, end_min)`` (supports midnight wrap)."""
    if start_min == end_min:
        return False
    if start_min < end_min:
        return start_min <= now_minutes < end_min
    return now_minutes >= start_min or now_minutes < end_min


def _add_unique_window(
    windows: list[tuple[int, int]],
    candidate: tuple[int, int] | None,
) -> None:
    if candidate is not None and candidate[0] != candidate[1] and candidate not in windows:
        windows.append(candidate)


def _check_window_block(
    plan: Mapping[str, Any],
    entries: Sequence[s2.ParameterChange],
    now_london: datetime.datetime,
    snapshot: Mapping[str, Any] | None,
    *,
    snapshot_params: Mapping[str, Any] | None = None,
    snapshot_error: str | None = None,
) -> list[str]:
    """Refuse writes when ``now_london`` falls inside an active AC charge or forced-discharge window."""
    reasons: list[str] = []
    if snapshot_params is None and snapshot_error is None:
        snapshot_params, snapshot_error = _resolve_snapshot(snapshot)
    if snapshot_error is not None:
        reasons.append(snapshot_error)
    params = dict(snapshot_params) if snapshot_params is not None else {}
    target_params = {entry.param: entry.target_value for entry in entries}

    ac_windows: list[tuple[int, int]] = []
    _add_unique_window(
        ac_windows,
        (lpc.OFFPEAK_WINDOW[0] * 60 + AC_CHARGE_START_OFFSET_MINUTES, lpc.OFFPEAK_WINDOW[1] * 60),
    )
    raw_charge_win = plan.get("charge_window")
    if raw_charge_win is not None:
        parsed_charge = _window_from_mapping(raw_charge_win)
        if parsed_charge is None:
            reasons.append(f"window check: invalid plan charge_window {raw_charge_win!r}")
        else:
            _add_unique_window(ac_windows, parsed_charge)
    if any(p in target_params for p in _AC_WINDOW_PARAMS) or _is_truthy(
        target_params.get("FUNC_AC_CHARGE")
    ):
        _add_unique_window(
            ac_windows,
            _window_from_param_map({**params, **target_params}, _AC_WINDOW_PARAMS),
        )
    if params and _is_truthy(params.get("FUNC_AC_CHARGE")):
        _add_unique_window(ac_windows, _window_from_param_map(params, _AC_WINDOW_PARAMS))

    fd_windows: list[tuple[int, int]] = []
    _add_unique_window(fd_windows, (lpc.PEAK_WINDOW[0] * 60, lpc.PEAK_WINDOW[1] * 60))
    raw_export_win = plan.get("export_window")
    if raw_export_win is not None:
        parsed_export = _window_from_mapping(raw_export_win)
        if parsed_export is None:
            reasons.append(f"window check: invalid plan export_window {raw_export_win!r}")
        else:
            _add_unique_window(fd_windows, parsed_export)
    if any(p in target_params for p in _FD_WINDOW_PARAMS) or _is_truthy(
        target_params.get("FUNC_FORCED_DISCHG_EN")
    ):
        _add_unique_window(
            fd_windows,
            _window_from_param_map({**params, **target_params}, _FD_WINDOW_PARAMS),
        )
    if params and _is_truthy(params.get("FUNC_FORCED_DISCHG_EN")):
        _add_unique_window(fd_windows, _window_from_param_map(params, _FD_WINDOW_PARAMS))

    now_minutes = now_london.hour * 60 + now_london.minute
    now_label = now_london.strftime("%H:%M %Z")

    for start_min, end_min in ac_windows:
        if _is_in_window(now_minutes, start_min, end_min):
            reasons.append(
                f"window-internal write blocked at {now_label}: "
                f"inside active AC charge window {_format_window(start_min, end_min)}"
            )
            break

    for start_min, end_min in fd_windows:
        if _is_in_window(now_minutes, start_min, end_min):
            reasons.append(
                f"window-internal write blocked at {now_label}: "
                f"inside active forced-discharge window {_format_window(start_min, end_min)}"
            )
            break

    return reasons


def check_interlocks(
    plan: Mapping[str, Any],
    changeset: s2.ChangeSet | Mapping[str, Any],
    active_events: Iterable[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    now: datetime.datetime | str | None = None,
    *,
    max_plan_age_minutes: float = DEFAULT_MAX_PLAN_AGE_MINUTES,
    snapshot: Mapping[str, Any] | None = None,
    raise_on_failure: bool = False,
) -> InterlockResult:
    """Validate all Stage 2 safety interlocks for ``plan`` and ``changeset``.

    Returns an ``InterlockResult`` with ``allowed=True`` only when every interlock
    passes. When ``raise_on_failure=True`` and any interlock fails, raises
    ``InterlockError`` carrying the structured result and all refusal reasons.
    """
    if not isinstance(plan, Mapping):
        raise InterlockError([f"plan must be a mapping, got {type(plan).__name__}"])
    if isinstance(max_plan_age_minutes, bool) or not isinstance(max_plan_age_minutes, (int, float)):
        raise ValueError(f"max_plan_age_minutes must be numeric, got {max_plan_age_minutes!r}")
    max_age = float(max_plan_age_minutes)
    if max_age < 0:
        raise ValueError(f"max_plan_age_minutes must be >= 0, got {max_age}")

    now_london = _resolve_now(now)
    entries, changeset_operating_day = _extract_changeset(changeset)
    snapshot_params, snapshot_error = _resolve_snapshot(snapshot)

    allowlist_reasons = _check_allowlist(plan, entries)
    freshness_reasons = _check_plan_freshness(plan, changeset_operating_day, now_london, max_age)
    fault_reasons = _check_active_faults(active_events)
    floor_reasons = _check_forced_discharge_floor(plan, entries, snapshot_params=snapshot_params)
    window_reasons = _check_window_block(
        plan,
        entries,
        now_london,
        snapshot,
        snapshot_params=snapshot_params,
        snapshot_error=snapshot_error,
    )

    reasons = [
        *allowlist_reasons,
        *freshness_reasons,
        *fault_reasons,
        *floor_reasons,
        *window_reasons,
    ]
    checks = {
        "allowlist": len(allowlist_reasons) == 0,
        "plan_freshness": len(freshness_reasons) == 0,
        "active_faults": len(fault_reasons) == 0,
        "forced_discharge_floor": len(floor_reasons) == 0,
        "window_block": len(window_reasons) == 0,
    }
    result = InterlockResult(
        allowed=len(reasons) == 0,
        reasons=reasons,
        checked_at=now_london.isoformat(),
        operating_day=_operating_day_for(now_london),
        checks=checks,
        _issued_token=_GATE_TOKEN,
    )
    if raise_on_failure and not result.allowed:
        raise InterlockError(result.reasons, result=result)
    return result


@dataclass(frozen=True)
class ApprovedChangeSet:
    """Immutable write-boundary token issued exclusively by ``enforce_interlocks`` (#102).

    Carries the validated changes and passing ``InterlockResult``, and cannot be
    forged outside ``stage2_interlocks`` without the private ``_GATE_TOKEN`` sentinel.
    """

    changeset: s2.ChangeSet | Mapping[str, Any]
    interlock_result: InterlockResult
    changes: tuple[s2.ParameterChange, ...]
    inverter_sn: str | None
    _token: object = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._token is not _GATE_TOKEN:
            raise InterlockError(
                ["ApprovedChangeSet can only be issued by stage2_interlocks.enforce_interlocks"]
            )
        if not self.interlock_result.allowed:
            raise InterlockError(
                ["ApprovedChangeSet requires a passing InterlockResult"],
                result=self.interlock_result,
            )

    def is_valid_token(self) -> bool:
        """True iff this token was issued by ``stage2_interlocks`` with a passing result."""
        return self._token is _GATE_TOKEN and self.interlock_result.allowed

    @property
    def allowed(self) -> bool:
        return self.interlock_result.allowed

    @property
    def reasons(self) -> list[str]:
        return self.interlock_result.reasons

    @property
    def checks(self) -> dict[str, bool]:
        return self.interlock_result.checks

    @property
    def checked_at(self) -> str:
        return self.interlock_result.checked_at

    @property
    def operating_day(self) -> str | None:
        return self.interlock_result.operating_day


def issue_approved_change_set(
    changeset: s2.ChangeSet | Mapping[str, Any],
    interlock_result: InterlockResult,
) -> ApprovedChangeSet:
    """Wrap a validated ``changeset`` and passing ``InterlockResult`` into an ``ApprovedChangeSet``."""
    if not isinstance(interlock_result, InterlockResult) or not interlock_result.allowed:
        reasons = interlock_result.reasons if isinstance(interlock_result, InterlockResult) else [
            "missing passing InterlockResult"
        ]
        raise InterlockError(
            reasons,
            result=interlock_result if isinstance(interlock_result, InterlockResult) else None,
        )
    if interlock_result._issued_token is not _GATE_TOKEN:
        raise InterlockError(
            ["InterlockResult must come from stage2_interlocks.check_interlocks"],
            result=interlock_result,
        )
    entries, _ = _extract_changeset(changeset)
    mutations = tuple(
        changeset.changes
        if isinstance(changeset, s2.ChangeSet)
        else [e for e in entries if e.changed]
    )
    inv_sn = (
        changeset.inverter_sn
        if isinstance(changeset, s2.ChangeSet)
        else (str(changeset.get("inverter_sn")).strip() if changeset.get("inverter_sn") else None)
    )
    return ApprovedChangeSet(
        changeset=changeset,
        interlock_result=interlock_result,
        changes=mutations,
        inverter_sn=inv_sn,
        _token=_GATE_TOKEN,
    )


def enforce_interlocks(
    plan: Mapping[str, Any],
    changeset: s2.ChangeSet | Mapping[str, Any],
    active_events: Iterable[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    now: datetime.datetime | str | None = None,
    *,
    max_plan_age_minutes: float = DEFAULT_MAX_PLAN_AGE_MINUTES,
    snapshot: Mapping[str, Any] | None = None,
) -> ApprovedChangeSet:
    """Run ``check_interlocks(..., raise_on_failure=True)`` and issue an ``ApprovedChangeSet`` token (#102)."""
    result = check_interlocks(
        plan,
        changeset,
        active_events=active_events,
        now=now,
        max_plan_age_minutes=max_plan_age_minutes,
        snapshot=snapshot,
        raise_on_failure=True,
    )
    return issue_approved_change_set(changeset, result)
