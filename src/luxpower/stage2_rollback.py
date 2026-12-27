"""Offline Stage 2 snapshot, read-back verify & auto-revert drill (TASK-72).

Runs a ``try ... finally`` transactional write-and-revert drill against an
injected/abstracted ``writer`` callback and a read-only snapshot source
(``WManageReadOnlyClient``, snapshot callable, or snapshot mapping):

1. Capture a pre-write parameter snapshot.
2. Enforce Stage 2 safety interlocks (``stage2_interlocks.check_interlocks``),
   aborting before any write if any check refuses.
3. Apply each planned ``ChangeSet`` mutation via ``writer``.
4. Read back the post-write snapshot and diff against expected state, ignoring
   non-byte-stable volatile keys (``HOLD_TIME``, ``inverterRuntimeDeviceTime``,
   ``valueFrame``).
5. In ``finally:``, unconditionally auto-revert attempted writes (in drill mode
   ``auto_revert=True``, or whenever a write error or read-back mismatch
   occurred), read back again, and verify the inverter state matches the
   pre-write snapshot (ignoring volatile keys).

Strictly offline: zero network transport and zero hardcoded live write URLs.
"""

from __future__ import annotations

import contextlib
import copy
import datetime
import os
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from luxpower import common as lpc
from luxpower import stage2_executor as s2
from luxpower import stage2_interlocks as s2i
from luxpower import wmanage_readonly as wmr

VOLATILE_KEYS: frozenset[str] = wmr.VOLATILE_PARAM_FIELDS
_MISSING = object()


class Stage2RollbackError(s2.Stage2ExecutorError):
    """Raised on invalid drill configuration or unrecoverable pre-write inputs."""


@dataclass(frozen=True)
class DrillReport:
    """Structured outcome of a Stage 2 snapshot, read-back, and auto-revert drill."""

    pre_snapshot: dict[str, Any]
    post_write_diff: dict[str, dict[str, Any]]
    reverted: bool
    post_revert_diff: dict[str, dict[str, Any]]
    verified_clean: bool
    aborted: bool = False
    interlock_result: s2i.InterlockResult | None = None
    writes_attempted: list[str] = field(default_factory=list)
    revert_attempted: list[str] = field(default_factory=list)
    post_write_snapshot: dict[str, Any] | None = None
    post_revert_snapshot: dict[str, Any] | None = None
    volatile_ignored: list[str] = field(default_factory=list)
    error: str | None = None
    revert_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable dictionary representation."""
        return {
            "pre_snapshot": dict(self.pre_snapshot),
            "post_write_diff": {k: dict(v) for k, v in self.post_write_diff.items()},
            "reverted": self.reverted,
            "post_revert_diff": {k: dict(v) for k, v in self.post_revert_diff.items()},
            "verified_clean": self.verified_clean,
            "aborted": self.aborted,
            "interlock_result": (
                self.interlock_result.to_dict() if self.interlock_result is not None else None
            ),
            "writes_attempted": list(self.writes_attempted),
            "revert_attempted": list(self.revert_attempted),
            "post_write_snapshot": (
                dict(self.post_write_snapshot) if self.post_write_snapshot is not None else None
            ),
            "post_revert_snapshot": (
                dict(self.post_revert_snapshot) if self.post_revert_snapshot is not None else None
            ),
            "volatile_ignored": list(self.volatile_ignored),
            "error": self.error,
            "revert_error": self.revert_error,
        }


def _read_snapshot(
    snapshot_source: wmr.WManageReadOnlyClient | Mapping[str, Any] | Callable[[], Mapping[str, Any]],
    *,
    inverter_sn: str | None = None,
) -> dict[str, Any]:
    """Capture and deep-copy an unwrapped flat snapshot from client, callable, or dict."""
    if callable(snapshot_source):
        raw = snapshot_source()
    elif hasattr(snapshot_source, "read_parameter_blocks") and callable(
        snapshot_source.read_parameter_blocks
    ):
        raw = snapshot_source.read_parameter_blocks(inverter_sn)
    elif hasattr(snapshot_source, "read_parameters") and callable(snapshot_source.read_parameters):
        raw = snapshot_source.read_parameters(inverter_sn)
    elif isinstance(snapshot_source, Mapping):
        raw = snapshot_source
    else:
        raise Stage2RollbackError(
            "snapshot_source must be a WManageReadOnlyClient, callable, or mapping, "
            f"got {type(snapshot_source).__name__}"
        )
    return copy.deepcopy(s2._unwrap_snapshot(raw))


def _extract_changes(
    changeset: s2.ChangeSet | Mapping[str, Any],
) -> tuple[list[s2.ParameterChange], str | None]:
    """Extract ordered write targets and optional inverter_sn from a ChangeSet or mapping."""
    if isinstance(changeset, s2.ChangeSet):
        return list(changeset.changes), changeset.inverter_sn
    if not isinstance(changeset, Mapping):
        raise Stage2RollbackError(
            f"changeset must be a ChangeSet or mapping, got {type(changeset).__name__}"
        )

    raw_changes = changeset.get("changes", [])
    if raw_changes is None:
        raw_changes = []
    if not isinstance(raw_changes, (list, tuple)):
        raise Stage2RollbackError("changeset.changes must be a sequence")

    parsed: list[s2.ParameterChange] = []
    for item in raw_changes:
        if isinstance(item, s2.ParameterChange):
            parsed.append(item)
            continue
        if not isinstance(item, Mapping):
            raise Stage2RollbackError(
                f"changeset.changes items must be mappings, got {type(item).__name__}"
            )
        if "param" not in item:
            raise Stage2RollbackError("changeset.changes item missing 'param'")
        parsed.append(
            s2.ParameterChange(
                param=str(item["param"]),
                current_value=item.get("current_value"),
                target_value=item.get("target_value"),
                category=str(item.get("category") or ""),
                changed=bool(item.get("changed", True)),
            )
        )

    sn_raw = changeset.get("inverter_sn")
    sn = str(sn_raw).strip() if sn_raw else None
    return parsed, sn


def _build_revert_targets(
    pre_snapshot: Mapping[str, Any],
    changes: Sequence[s2.ParameterChange],
) -> dict[str, Any]:
    """Resolve authoritative pre-write values so every attempted write can be reverted."""
    revert_targets: dict[str, Any] = {}
    for change in changes:
        if change.param in pre_snapshot and pre_snapshot[change.param] is not None:
            revert_targets[change.param] = copy.deepcopy(pre_snapshot[change.param])
        elif change.current_value is not None:
            revert_targets[change.param] = copy.deepcopy(change.current_value)
        else:
            raise s2.MissingParameterError(
                f"cannot determine pre-write revert value for {change.param!r}"
            )
    return revert_targets


def _diff_snapshots(
    expected_snapshot: Mapping[str, Any],
    actual_snapshot: Mapping[str, Any],
    *,
    normalized_params: Iterable[str] = (),
    volatile_keys: frozenset[str] = VOLATILE_KEYS,
) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """Diff ``actual_snapshot`` against ``expected_snapshot``, ignoring ``volatile_keys``.

    Parameters named in ``normalized_params`` are compared with WManage field
    semantics (``stage2_executor._values_equal``); all other non-volatile keys
    are compared strictly so collateral type or value shifts are surfaced.
    """
    normalized_set = set(normalized_params)
    diff: dict[str, dict[str, Any]] = {}
    volatile_seen: set[str] = set()

    all_keys = sorted(set(expected_snapshot.keys()) | set(actual_snapshot.keys()))
    for key in all_keys:
        exp_val = expected_snapshot.get(key, _MISSING)
        act_val = actual_snapshot.get(key, _MISSING)

        if key in volatile_keys:
            if exp_val is _MISSING or act_val is _MISSING or exp_val != act_val:
                volatile_seen.add(key)
            continue

        if exp_val is _MISSING:
            diff[key] = {"expected": None, "actual": act_val, "reason": "unexpected_key"}
            continue
        if act_val is _MISSING:
            diff[key] = {"expected": exp_val, "actual": None, "reason": "missing_in_actual"}
            continue

        matches = (
            s2._values_equal(key, act_val, exp_val)
            if key in normalized_set
            else exp_val == act_val
        )
        if not matches:
            diff[key] = {"expected": exp_val, "actual": act_val}

    return diff, volatile_seen


def _validate_writer_response(param: str, response: Any) -> None:
    """Validate the return value of ``writer(param, value)`` (#92).

    Accepts ``None`` (void callbacks), ``True``, or a Mapping with ``success is True``.
    Rejects ``False``, any Mapping with ``success is not True``, or unexpected types.
    """
    if response is None or response is True:
        return
    if isinstance(response, Mapping):
        if response.get("success") is True:
            return
        detail = response.get("msg") or response.get("message") or repr(dict(response))
        raise Stage2RollbackError(f"writer rejected {param}: {detail}")
    raise Stage2RollbackError(f"writer rejected {param}: unexpected response {response!r}")


def execute_approved_drill(
    approved: s2i.ApprovedChangeSet,
    *,
    snapshot_source: wmr.WManageReadOnlyClient | Mapping[str, Any] | Callable[[], Mapping[str, Any]],
    writer: Callable[[str, Any], Any],
    pre_snapshot: Mapping[str, Any] | None = None,
    auto_revert: bool = True,
    inverter_sn: str | None = None,
    volatile_keys: frozenset[str] = VOLATILE_KEYS,
    raise_on_error: bool = False,
    journal_path: str | os.PathLike[str] | None = None,
) -> DrillReport:
    """Execute a write/read-back/auto-revert drill for a gate-issued ``ApprovedChangeSet`` (#102, #92, #91).

    Refuses any raw or ungated ``ChangeSet``/mapping before calling ``writer``.
    """
    if not isinstance(approved, s2i.ApprovedChangeSet) or not approved.is_valid_token():
        raise Stage2RollbackError(
            "Stage 2 write execution requires a gate-issued ApprovedChangeSet from "
            "stage2_interlocks.enforce_interlocks"
        )
    if not callable(writer):
        raise Stage2RollbackError(f"writer must be callable, got {type(writer).__name__}")

    changes = list(approved.changes)
    effective_sn = inverter_sn if inverter_sn is not None else approved.inverter_sn
    base_snapshot = (
        dict(pre_snapshot)
        if pre_snapshot is not None
        else _read_snapshot(snapshot_source, inverter_sn=effective_sn)
    )
    revert_targets = _build_revert_targets(base_snapshot, changes)

    expected_post_write = copy.deepcopy(base_snapshot)
    for change in changes:
        expected_post_write[change.param] = change.target_value
    written_param_names = [change.param for change in changes]

    writes_attempted: list[str] = []
    revert_attempted: list[str] = []
    post_write_snapshot: dict[str, Any] | None = None
    post_revert_snapshot: dict[str, Any] | None = None
    post_write_diff: dict[str, dict[str, Any]] = {}
    post_revert_diff: dict[str, dict[str, Any]] = {}
    volatile_seen: set[str] = set()
    saved_exc: Exception | None = None
    write_error: str | None = None
    revert_errors: list[str] = []
    needs_revert = False
    journal_file = os.fspath(journal_path) if journal_path is not None else None
    journal_written = False

    if journal_file is not None and changes:
        lpc.atomic_write_json(
            journal_file,
            {
                "started_at": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
                "inverter_sn": effective_sn,
                "pre_snapshot": base_snapshot,
                "revert_targets": revert_targets,
                "writes_attempted": [c.param for c in changes],
            },
        )
        journal_written = True

    try:
        for change in changes:
            writes_attempted.append(change.param)
            resp = writer(change.param, change.target_value)
            _validate_writer_response(change.param, resp)

        post_write_snapshot = _read_snapshot(snapshot_source, inverter_sn=effective_sn)
        post_write_diff, post_write_volatile = _diff_snapshots(
            expected_post_write,
            post_write_snapshot,
            normalized_params=written_param_names,
            volatile_keys=volatile_keys,
        )
        volatile_seen |= post_write_volatile
    except Exception as exc:  # noqa: BLE001  # boundary fallback/logging
        saved_exc = exc
        write_error = f"{type(exc).__name__}: {exc}"
    finally:
        needs_revert = bool(writes_attempted) and (
            auto_revert or write_error is not None or bool(post_write_diff)
        )
        if needs_revert:
            for param in reversed(writes_attempted):
                revert_attempted.append(param)
                try:
                    rev_resp = writer(param, revert_targets[param])
                    _validate_writer_response(param, rev_resp)
                except Exception as exc:  # noqa: BLE001  # boundary fallback/logging
                    revert_errors.append(f"{param}: {type(exc).__name__}: {exc}")

            try:
                post_revert_snapshot = _read_snapshot(snapshot_source, inverter_sn=effective_sn)
                post_revert_diff, post_revert_volatile = _diff_snapshots(
                    base_snapshot,
                    post_revert_snapshot,
                    normalized_params=writes_attempted,
                    volatile_keys=volatile_keys,
                )
                volatile_seen |= post_revert_volatile
            except Exception as exc:  # noqa: BLE001  # boundary fallback/logging
                revert_errors.append(f"read_back: {type(exc).__name__}: {exc}")

    reverted = bool(
        needs_revert
        and not revert_errors
        and post_revert_snapshot is not None
        and not post_revert_diff
    )
    revert_error = "; ".join(revert_errors) if revert_errors else None
    verified_clean = (
        write_error is None
        and revert_error is None
        and not post_write_diff
        and (not needs_revert or reverted)
    )
    if journal_written and journal_file is not None and verified_clean:
        with contextlib.suppress(OSError):
            os.unlink(journal_file)

    if saved_exc is not None and raise_on_error:
        raise saved_exc

    return DrillReport(
        pre_snapshot=base_snapshot,
        post_write_diff=post_write_diff,
        reverted=reverted,
        post_revert_diff=post_revert_diff,
        verified_clean=verified_clean,
        aborted=False,
        interlock_result=approved.interlock_result,
        writes_attempted=writes_attempted,
        revert_attempted=revert_attempted,
        post_write_snapshot=post_write_snapshot,
        post_revert_snapshot=post_revert_snapshot,
        volatile_ignored=sorted(volatile_seen),
        error=write_error,
        revert_error=revert_error,
    )


def run_rollback_drill(
    snapshot_source: wmr.WManageReadOnlyClient | Mapping[str, Any] | Callable[[], Mapping[str, Any]],
    changeset: s2.ChangeSet | Mapping[str, Any],
    *,
    plan: Mapping[str, Any],
    writer: Callable[[str, Any], Any],
    active_events: Iterable[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    now: datetime.datetime | str | None = None,
    max_plan_age_minutes: float = s2i.DEFAULT_MAX_PLAN_AGE_MINUTES,
    auto_revert: bool = True,
    interlock_checker: Callable[..., s2i.InterlockResult] = s2i.check_interlocks,
    inverter_sn: str | None = None,
    volatile_keys: frozenset[str] = VOLATILE_KEYS,
    raise_on_interlock: bool = False,
    raise_on_error: bool = False,
    journal_path: str | os.PathLike[str] | None = None,
) -> DrillReport:
    """Execute a transactional Stage 2 write, read-back verify, and auto-revert drill.

    Captures ``pre_snapshot``, runs ``interlock_checker`` (aborting before any
    ``writer`` call if blocked), obtains a gate-issued ``ApprovedChangeSet`` token,
    and delegates execution through ``execute_approved_drill``.
    """
    if not callable(writer):
        raise Stage2RollbackError(f"writer must be callable, got {type(writer).__name__}")
    if not callable(interlock_checker):
        raise Stage2RollbackError(
            f"interlock_checker must be callable, got {type(interlock_checker).__name__}"
        )

    changes, changeset_sn = _extract_changes(changeset)
    effective_sn = inverter_sn if inverter_sn is not None else changeset_sn

    pre_snapshot = _read_snapshot(snapshot_source, inverter_sn=effective_sn)
    # Validate revert targets exist before gating/writing (preserves pre-write failure semantics).
    _build_revert_targets(pre_snapshot, changes)

    resolved_events = active_events
    if (
        resolved_events is None
        and hasattr(snapshot_source, "active_events")
        and callable(snapshot_source.active_events)
    ):
        resolved_events = snapshot_source.active_events(serial_num=effective_sn)

    interlock_res = interlock_checker(
        plan,
        changeset,
        active_events=resolved_events,
        now=now,
        max_plan_age_minutes=max_plan_age_minutes,
        snapshot=pre_snapshot,
    )
    if not interlock_res.allowed:
        if raise_on_interlock:
            raise s2i.InterlockError(interlock_res.reasons, result=interlock_res)
        return DrillReport(
            pre_snapshot=pre_snapshot,
            post_write_diff={},
            reverted=False,
            post_revert_diff={},
            verified_clean=False,
            aborted=True,
            interlock_result=interlock_res,
            error="; ".join(interlock_res.reasons) or "interlock check failed",
        )

    approved = s2i.issue_approved_change_set(changeset, interlock_res)
    return execute_approved_drill(
        approved,
        snapshot_source=snapshot_source,
        writer=writer,
        pre_snapshot=pre_snapshot,
        auto_revert=auto_revert,
        inverter_sn=effective_sn,
        volatile_keys=volatile_keys,
        raise_on_error=raise_on_error,
        journal_path=journal_path,
    )
