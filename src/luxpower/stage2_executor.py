"""Offline Stage 2 plan -> WManage parameter change-set dry-run executor (TASK-70).

Diffs a planner ``plan`` artifact (produced by ``luxpower.optimizer``) against a
read-only inverter parameter snapshot (produced by
``luxpower.wmanage_readonly.WManageReadOnlyClient``) and emits a structured
dry-run ``ChangeSet`` naming every would-be inverter parameter write.

Strictly offline and dry-run only:
- Zero network calls and zero write endpoints.
- Refuses any category outside ``optimizer.WRITE_ALLOWLIST``.
- Enforces ``optimizer.FORCED_DISCHARGE_MIN_SOC_PERCENT`` (25%) before emitting
  any forced-discharge SoC limit.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from luxpower import optimizer as lpo

PASS_1_MORNING = "PASS_1_MORNING"
PASS_2_EVENING = "PASS_2_EVENING"

# Exact mapping from WRITE_ALLOWLIST categories to WManage parameter names
# documented in docs/stage2-control-path.md and optimizer.py.
CATEGORY_PARAMETERS: dict[str, tuple[str, ...]] = {
    "ac_charge_enable": ("FUNC_AC_CHARGE",),
    "ac_charge_window": (
        "HOLD_AC_CHARGE_START_HOUR",
        "HOLD_AC_CHARGE_START_MINUTE",
        "HOLD_AC_CHARGE_END_HOUR",
        "HOLD_AC_CHARGE_END_MINUTE",
    ),
    "ac_charge_soc_limit": ("HOLD_AC_CHARGE_SOC_LIMIT",),
    "forced_discharge_enable": ("FUNC_FORCED_DISCHG_EN",),
    "forced_discharge_soc_limit": ("HOLD_FORCED_DISCHG_SOC_LIMIT",),
    "forced_discharge_window": (
        "HOLD_FORCED_DISCHARGE_START_HOUR",
        "HOLD_FORCED_DISCHARGE_START_MINUTE",
        "HOLD_FORCED_DISCHARGE_END_HOUR",
        "HOLD_FORCED_DISCHARGE_END_MINUTE",
    ),
}

_ALLOWLIST_ORDER: tuple[str, ...] = tuple(lpo.WRITE_ALLOWLIST)
_ALLOWLIST_SET: frozenset[str] = frozenset(_ALLOWLIST_ORDER)

if tuple(CATEGORY_PARAMETERS.keys()) != _ALLOWLIST_ORDER:  # pragma: no cover - module invariant
    raise RuntimeError("CATEGORY_PARAMETERS must match optimizer.WRITE_ALLOWLIST in order")


class Stage2ExecutorError(ValueError):
    """Base error for invalid plan/snapshot inputs or policy refusals."""


class AllowlistViolationError(Stage2ExecutorError):
    """Raised when a plan or target references a category outside WRITE_ALLOWLIST."""


class SafetyPolicyError(Stage2ExecutorError):
    """Raised when a commanded target violates an operational safety floor."""


class MissingParameterError(Stage2ExecutorError):
    """Raised when a required inverter parameter is absent from the snapshot."""


@dataclass(frozen=True)
class ParameterChange:
    """One evaluated WManage parameter diff entry."""

    param: str
    current_value: Any
    target_value: Any
    category: str
    changed: bool

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable dictionary representation."""
        return {
            "param": self.param,
            "current_value": self.current_value,
            "target_value": self.target_value,
            "category": self.category,
            "changed": self.changed,
        }


@dataclass(frozen=True)
class ChangeSet:
    """Structured dry-run change-set produced from a plan and snapshot."""

    dry_run: bool
    mode: str
    operating_day: str | None
    inverter_sn: str | None
    changes: list[ParameterChange] = field(default_factory=list)
    unchanged: list[ParameterChange] = field(default_factory=list)
    noop: bool = True
    summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable dictionary representation."""
        return {
            "dry_run": self.dry_run,
            "mode": self.mode,
            "operating_day": self.operating_day,
            "inverter_sn": self.inverter_sn,
            "noop": self.noop,
            "changes": [c.to_dict() for c in self.changes],
            "unchanged": [u.to_dict() for u in self.unchanged],
            "summary": dict(self.summary),
        }


def _unwrap_snapshot(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Return a flat parameter mapping from a WManage snapshot without mutating it."""
    if not isinstance(snapshot, Mapping):
        raise Stage2ExecutorError(f"snapshot must be a mapping, got {type(snapshot).__name__}")
    if snapshot.get("success") is False:
        raise Stage2ExecutorError("snapshot indicates a failed WManage read (success=false)")
    nested = snapshot.get("params")
    if isinstance(nested, Mapping):
        merged = {k: v for k, v in snapshot.items() if k != "params"}
        merged.update(nested)
        return merged
    return dict(snapshot)


def _validate_allowlist(plan: Mapping[str, Any]) -> set[str]:
    """Validate and return the effective allowlist categories for this plan."""
    raw = plan.get("allowlist")
    if raw is None:
        return set(_ALLOWLIST_ORDER)
    if not isinstance(raw, (list, tuple, set, frozenset)):
        raise AllowlistViolationError(
            f"plan allowlist must be a sequence, got {type(raw).__name__}"
        )
    disallowed = [cat for cat in raw if cat not in _ALLOWLIST_SET]
    if disallowed:
        raise AllowlistViolationError(
            f"plan allowlist contains unapproved categories: {disallowed}"
        )
    return set(raw)


def _parse_hhmm(value: Any, *, field_name: str) -> tuple[str, str]:
    """Parse ``'HH:MM'`` into zero-padded ``('HH', 'MM')`` strings."""
    if not isinstance(value, str) or ":" not in value:
        raise Stage2ExecutorError(f"{field_name} must be 'HH:MM', got {value!r}")
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise Stage2ExecutorError(f"{field_name} must be 'HH:MM', got {value!r}")
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError as exc:
        raise Stage2ExecutorError(f"{field_name} has non-numeric time {value!r}") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise Stage2ExecutorError(f"{field_name} out of range: {value!r}")
    return f"{hour:02d}", f"{minute:02d}"


def _parse_window(window: Any, *, field_name: str) -> tuple[str, str, str, str]:
    """Parse ``{'start': 'HH:MM', 'end': 'HH:MM'}`` into 4 WManage time fields."""
    if not isinstance(window, Mapping):
        raise Stage2ExecutorError(f"{field_name} must be a mapping, got {type(window).__name__}")
    sh, sm = _parse_hhmm(window.get("start"), field_name=f"{field_name}.start")
    eh, em = _parse_hhmm(window.get("end"), field_name=f"{field_name}.end")
    return sh, sm, eh, em


def _coerce_soc_percent(
    value: Any,
    *,
    field_name: str,
    minimum: float,
    maximum: float = 100.0,
) -> int:
    """Validate and round a percentage target into a WManage integer SoC limit."""
    if isinstance(value, bool) or value is None:
        raise Stage2ExecutorError(f"{field_name} must be numeric, got {value!r}")
    try:
        numeric = float(value)
    except (TypeError, ValueError) as exc:
        raise Stage2ExecutorError(f"{field_name} must be numeric, got {value!r}") from exc
    if not math.isfinite(numeric):
        raise Stage2ExecutorError(f"{field_name} must be finite, got {value!r}")
    if numeric < minimum:
        raise SafetyPolicyError(
            f"refusing {field_name}={numeric}% below safety floor {minimum}%"
        )
    if numeric > maximum:
        raise Stage2ExecutorError(
            f"{field_name}={numeric}% exceeds maximum {maximum}%"
        )
    rounded = int(round(numeric))
    if rounded < minimum:
        raise SafetyPolicyError(
            f"refusing rounded {field_name}={rounded}% below safety floor {minimum}%"
        )
    return rounded


def _values_equal(param: str, current: Any, target: Any) -> bool:
    """Compare snapshot value against target value using WManage field semantics."""
    if isinstance(target, bool):
        if isinstance(current, bool):
            return current is target
        if isinstance(current, (int, float)) and not isinstance(current, bool) and current in (0, 1):
            return bool(current) is target
        if isinstance(current, str):
            norm = current.strip().lower()
            if norm in ("true", "1"):
                return target is True
            if norm in ("false", "0"):
                return target is False
        return False

    if param.endswith("_HOUR") or param.endswith("_MINUTE"):
        try:
            return f"{int(current):02d}" == str(target)
        except (TypeError, ValueError):
            return str(current) == str(target)

    if isinstance(target, int):
        if isinstance(current, bool):
            return False
        try:
            return float(current) == float(target)
        except (TypeError, ValueError):
            return False

    return current == target


def _desired_targets_pass1(
    plan: Mapping[str, Any],
    allowed: set[str],
) -> list[tuple[str, str, Any]]:
    """Compute desired ``(category, param, target_value)`` entries for Pass 1."""
    anchor_soc = plan.get("anchor_soc")
    target_soc = plan.get("target_cutoff_soc")
    if isinstance(anchor_soc, bool) or anchor_soc is None:
        raise Stage2ExecutorError(f"PASS_1_MORNING requires numeric anchor_soc, got {anchor_soc!r}")
    if isinstance(target_soc, bool) or target_soc is None:
        raise Stage2ExecutorError(
            f"PASS_1_MORNING requires numeric target_cutoff_soc, got {target_soc!r}"
        )
    try:
        anchor_f = float(anchor_soc)
        target_f = float(target_soc)
    except (TypeError, ValueError) as exc:
        raise Stage2ExecutorError("PASS_1_MORNING anchor_soc/target_cutoff_soc must be numeric") from exc

    charge_window = plan.get("charge_window")
    ac_enable = bool(charge_window is not None and target_f > anchor_f)

    targets: list[tuple[str, str, Any]] = []
    if "ac_charge_enable" in allowed:
        targets.append(("ac_charge_enable", "FUNC_AC_CHARGE", ac_enable))

    if ac_enable:
        if "ac_charge_window" in allowed:
            sh, sm, eh, em = _parse_window(charge_window, field_name="charge_window")
            targets.extend([
                ("ac_charge_window", "HOLD_AC_CHARGE_START_HOUR", sh),
                ("ac_charge_window", "HOLD_AC_CHARGE_START_MINUTE", sm),
                ("ac_charge_window", "HOLD_AC_CHARGE_END_HOUR", eh),
                ("ac_charge_window", "HOLD_AC_CHARGE_END_MINUTE", em),
            ])
        if "ac_charge_soc_limit" in allowed:
            soc_limit = _coerce_soc_percent(
                target_f,
                field_name="target_cutoff_soc",
                minimum=0.0,
                maximum=100.0,
            )
            targets.append(("ac_charge_soc_limit", "HOLD_AC_CHARGE_SOC_LIMIT", soc_limit))

    return targets


def _desired_targets_pass2(
    plan: Mapping[str, Any],
    allowed: set[str],
) -> list[tuple[str, str, Any]]:
    """Compute desired ``(category, param, target_value)`` entries for Pass 2."""
    export_window = plan.get("export_window")
    raw_surplus = plan.get("exportable_surplus_kwh")
    if raw_surplus is None:
        surplus_kwh = 0.0
    elif isinstance(raw_surplus, bool):
        raise Stage2ExecutorError(f"exportable_surplus_kwh must be numeric, got {raw_surplus!r}")
    else:
        try:
            surplus_kwh = float(raw_surplus)
        except (TypeError, ValueError) as exc:
            raise Stage2ExecutorError(
                f"exportable_surplus_kwh must be numeric, got {raw_surplus!r}"
            ) from exc

    if "export_worthwhile" in plan:
        raw_worthwhile = plan["export_worthwhile"]
        if not isinstance(raw_worthwhile, bool):
            raise Stage2ExecutorError(
                f"export_worthwhile must be boolean, got {raw_worthwhile!r}"
            )
        export_worthwhile: bool = raw_worthwhile
    else:
        # Backward compatibility for legacy plan artifacts without export_worthwhile (#69).
        export_worthwhile = True

    fd_enable = bool(
        export_worthwhile
        and export_window is not None
        and surplus_kwh > lpo.MIN_EXPORTABLE_KWH
    )

    targets: list[tuple[str, str, Any]] = []
    if "forced_discharge_enable" in allowed:
        targets.append(("forced_discharge_enable", "FUNC_FORCED_DISCHG_EN", fd_enable))

    if fd_enable:
        if "forced_discharge_soc_limit" in allowed:
            reserve_soc = plan.get("forced_discharge_reserve_soc")
            soc_limit = _coerce_soc_percent(
                reserve_soc,
                field_name="forced_discharge_reserve_soc",
                minimum=lpo.FORCED_DISCHARGE_MIN_SOC_PERCENT,
                maximum=100.0,
            )
            targets.append(("forced_discharge_soc_limit", "HOLD_FORCED_DISCHG_SOC_LIMIT", soc_limit))
        if "forced_discharge_window" in allowed:
            sh, sm, eh, em = _parse_window(export_window, field_name="export_window")
            targets.extend([
                ("forced_discharge_window", "HOLD_FORCED_DISCHARGE_START_HOUR", sh),
                ("forced_discharge_window", "HOLD_FORCED_DISCHARGE_START_MINUTE", sm),
                ("forced_discharge_window", "HOLD_FORCED_DISCHARGE_END_HOUR", eh),
                ("forced_discharge_window", "HOLD_FORCED_DISCHARGE_END_MINUTE", em),
            ])

    return targets


def build_change_set(
    plan: Mapping[str, Any],
    snapshot: Mapping[str, Any],
) -> ChangeSet:
    """Diff a planner ``plan`` artifact against a WManage parameter ``snapshot``.

    Returns a ``ChangeSet`` with ``dry_run=True``, ``changes`` containing only
    parameters whose target differs from the snapshot, and ``unchanged`` listing
    evaluated parameters that already match.
    """
    if not isinstance(plan, Mapping):
        raise Stage2ExecutorError(f"plan must be a mapping, got {type(plan).__name__}")

    params = _unwrap_snapshot(snapshot)
    allowed = _validate_allowlist(plan)
    mode = plan.get("mode")

    if mode == PASS_1_MORNING:
        desired = _desired_targets_pass1(plan, allowed)
    elif mode == PASS_2_EVENING:
        desired = _desired_targets_pass2(plan, allowed)
    else:
        raise Stage2ExecutorError(f"unsupported plan mode: {mode!r}")

    changes: list[ParameterChange] = []
    unchanged: list[ParameterChange] = []

    for category, param, target_value in desired:
        if category not in _ALLOWLIST_SET or param not in CATEGORY_PARAMETERS.get(category, ()):
            raise AllowlistViolationError(
                f"refusing unallowlisted target {category!r} -> {param!r}"
            )
        if param not in params or params[param] is None:
            raise MissingParameterError(
                f"required parameter {param!r} (category {category!r}) missing from snapshot"
            )
        current_value = params[param]
        is_changed = not _values_equal(param, current_value, target_value)
        entry = ParameterChange(
            param=param,
            current_value=current_value,
            target_value=target_value,
            category=category,
            changed=is_changed,
        )
        if is_changed:
            changes.append(entry)
        else:
            unchanged.append(entry)

    noop = len(changes) == 0
    categories_changed = sorted({c.category for c in changes}, key=_ALLOWLIST_ORDER.index)
    summary = {
        "noop": noop,
        "changed_count": len(changes),
        "unchanged_count": len(unchanged),
        "evaluated_count": len(changes) + len(unchanged),
        "categories_changed": categories_changed,
        "message": (
            "no-op: all evaluated inverter parameters already match target"
            if noop
            else f"{len(changes)} parameter write(s) planned across {', '.join(categories_changed)}"
        ),
    }

    inverter_sn_raw = params.get("serialNum")
    inverter_sn = str(inverter_sn_raw).strip() if inverter_sn_raw else None
    operating_day_raw = plan.get("operating_day")
    operating_day = str(operating_day_raw) if operating_day_raw is not None else None

    return ChangeSet(
        dry_run=True,
        mode=mode,
        operating_day=operating_day,
        inverter_sn=inverter_sn,
        changes=changes,
        unchanged=unchanged,
        noop=noop,
        summary=summary,
    )


def dry_run_plan(
    plan: Mapping[str, Any],
    snapshot: Mapping[str, Any],
) -> dict[str, Any]:
    """Convenience wrapper returning ``build_change_set(plan, snapshot).to_dict()``."""
    return build_change_set(plan, snapshot).to_dict()
