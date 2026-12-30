"""Offline unit tests for Stage 2 snapshot, read-back verify & auto-revert drill (TASK-72).

All tests run 100% offline against an in-memory mock inverter state, recorded
fixtures in ``tests/fixtures/``, and ``stage2_executor`` / ``stage2_interlocks``.
"""

from __future__ import annotations

import copy
import datetime
import json
import pathlib
import urllib.parse
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from luxpower import stage2_executor as s2
from luxpower import stage2_interlocks as s2i
from luxpower import stage2_rollback as s2r
from luxpower import wmanage_readonly as wmr

LONDON = ZoneInfo("Europe/London")
REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
FIXTURES_DIR = pathlib.Path(__file__).resolve().parent / "fixtures"
MODULE_PATH = REPO_ROOT / "src" / "luxpower" / "stage2_rollback.py"

# Midday winter London time: outside 02:00-05:00 AC charge & 16:00-19:00 forced discharge.
SAFE_NOW = datetime.datetime(2026, 11, 16, 11, 25, tzinfo=LONDON)


def load_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def fresh_plan(
    scenario_name: str = "pass1_dry_run_typical",
    *,
    now: datetime.datetime = SAFE_NOW,
    age_minutes: float = 10.0,
) -> dict[str, Any]:
    golden = load_fixture("planner_golden.json")
    plan = copy.deepcopy(golden[scenario_name]["plan"])
    generated_at = (now - datetime.timedelta(minutes=age_minutes)).astimezone(datetime.UTC)
    now_london = now.astimezone(LONDON)
    op_day = (
        now_london.date() if now_london.hour >= 2 else (now_london - datetime.timedelta(days=1)).date()
    ).isoformat()
    plan["generated_at"] = generated_at.isoformat()
    plan["operating_day"] = op_day
    return plan


class MockInverter:
    """In-memory inverter state supporting volatile clock ticks, fault injection, and history."""

    def __init__(
        self,
        initial_state: dict[str, Any],
        *,
        tick_volatile_on_read: bool = False,
        fail_on_write_index: int | None = None,
        mutate_before_fail: bool = True,
        ignore_writes: bool = False,
        corrupt_param_on_write: tuple[str, Any] | None = None,
        collateral_on_write: tuple[str, Any] | None = None,
        ignore_revert_for: set[str] | None = None,
    ) -> None:
        self.state = copy.deepcopy(initial_state)
        self.tick_volatile_on_read = tick_volatile_on_read
        self.fail_on_write_index = fail_on_write_index
        self.mutate_before_fail = mutate_before_fail
        self.ignore_writes = ignore_writes
        self.corrupt_param_on_write = corrupt_param_on_write
        self.collateral_on_write = collateral_on_write
        self.ignore_revert_for = set(ignore_revert_for or ())
        self.read_count = 0
        self.write_calls: list[tuple[str, Any]] = []
        self._revert_phase = False

    def read(self) -> dict[str, Any]:
        self.read_count += 1
        if self.tick_volatile_on_read:
            sec = 10 + self.read_count
            self.state["HOLD_TIME"] = f"2026-11-16 11:25:{sec:02d}"
            self.state["inverterRuntimeDeviceTime"] = f"2026-11-16 11:24:{sec:02d}"
            self.state["valueFrame"] = f"{self.read_count:04x}" + "00" * 30
        return copy.deepcopy(self.state)

    def write(self, param: str, value: Any) -> None:
        self.write_calls.append((param, value))
        call_index = len(self.write_calls)

        if self.fail_on_write_index is not None and call_index == self.fail_on_write_index:
            if self.mutate_before_fail:
                self.state[param] = value
            raise RuntimeError(f"simulated mid-write failure on {param} (call #{call_index})")

        if self.ignore_writes and call_index == 1:
            return

        if param in self.ignore_revert_for and any(p == param for p, _ in self.write_calls[:-1]):
            return

        if (
            self.corrupt_param_on_write is not None
            and param == self.corrupt_param_on_write[0]
            and len([p for p, _ in self.write_calls if p == param]) == 1
        ):
            self.state[param] = self.corrupt_param_on_write[1]
            if self.collateral_on_write is not None and call_index == 1:
                col_key, col_val = self.collateral_on_write
                self.state[col_key] = col_val
            return

        self.state[param] = value
        if self.collateral_on_write is not None and call_index == 1:
            col_key, col_val = self.collateral_on_write
            self.state[col_key] = col_val


class _FakeHttpResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def close(self) -> None:
        pass

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()


class _FakeOpener:
    def __init__(self, inverter: MockInverter) -> None:
        self._inverter = inverter

    def open(self, req: Any, timeout: float | None = None) -> _FakeHttpResponse:
        del timeout
        raw_body = req.data.decode("utf-8") if req.data else ""
        form = {k: v[0] for k, v in urllib.parse.parse_qs(raw_body).items()}
        if req.full_url.endswith("/WManage/api/login"):
            return _FakeHttpResponse(load_fixture("wmanage_login_cluster.json"))
        if req.full_url.endswith("/WManage/web/maintain/remoteRead/read"):
            if int(form.get("startRegister", "0")) == 0:
                return _FakeHttpResponse(self._inverter.read())
            return _FakeHttpResponse(load_fixture("wmanage_remote_read_127_127.json"))
        if req.full_url.endswith("/WManage/api/analyze/event/list"):
            return _FakeHttpResponse({"success": True, "total": 0, "rows": []})
        raise AssertionError(f"unexpected URL in offline test: {req.full_url}")


# --- 1. Clean drill ---------------------------------------------------------------


def test_clean_drill_apply_readback_revert_and_verify():
    initial = load_fixture("wmanage_remote_read_0_127.json")
    inverter = MockInverter(initial)
    plan = fresh_plan("pass1_dry_run_typical")
    cs = s2.build_change_set(plan, initial)

    report = s2r.run_rollback_drill(
        inverter.read,
        cs,
        plan=plan,
        writer=inverter.write,
        active_events=[],
        now=SAFE_NOW,
        auto_revert=True,
    )

    assert report.aborted is False
    assert report.interlock_result is not None
    assert report.interlock_result.allowed is True
    assert report.writes_attempted == ["HOLD_AC_CHARGE_START_MINUTE", "HOLD_AC_CHARGE_SOC_LIMIT"]
    assert report.revert_attempted == ["HOLD_AC_CHARGE_SOC_LIMIT", "HOLD_AC_CHARGE_START_MINUTE"]
    assert report.post_write_diff == {}
    assert report.reverted is True
    assert report.post_revert_diff == {}
    assert report.verified_clean is True
    assert report.error is None
    assert report.revert_error is None
    assert inverter.write_calls == [
        ("HOLD_AC_CHARGE_START_MINUTE", "05"),
        ("HOLD_AC_CHARGE_SOC_LIMIT", 46),
        ("HOLD_AC_CHARGE_SOC_LIMIT", 100),
        ("HOLD_AC_CHARGE_START_MINUTE", "00"),
    ]
    assert inverter.state == initial
    # Report must serialise cleanly to JSON.
    encoded = json.dumps(report.to_dict())
    assert json.loads(encoded)["verified_clean"] is True


def test_clean_drill_multi_parameter_and_wmanage_readonly_client_integration():
    initial = load_fixture("wmanage_remote_read_0_127.json")
    initial["FUNC_FORCED_DISCHG_EN"] = False
    initial["HOLD_FORCED_DISCHG_SOC_LIMIT"] = 70
    initial["HOLD_FORCED_DISCHARGE_START_HOUR"] = "17"
    initial["HOLD_FORCED_DISCHARGE_END_MINUTE"] = "30"
    inverter = MockInverter(initial, tick_volatile_on_read=True)

    plan = fresh_plan("pass2_dry_run_calibration_event")
    plan["exportable_surplus_kwh"] = 3.2
    plan["export_worthwhile"] = True
    plan["forced_discharge_reserve_soc"] = 60.0
    cs = s2.build_change_set(plan, initial)

    with wmr.WManageReadOnlyClient(
        username="u",
        password="p",
        inverter_sn="2232005016",
        opener_factory=lambda: _FakeOpener(inverter),
    ) as client:
        # Omit active_events to exercise WManageReadOnlyClient.active_events() path.
        report = s2r.run_rollback_drill(
            client,
            cs,
            plan=plan,
            writer=inverter.write,
            now=SAFE_NOW,
            auto_revert=True,
        )

    assert report.verified_clean is True
    assert report.reverted is True
    assert report.post_write_diff == {}
    assert report.post_revert_diff == {}
    assert report.writes_attempted == [
        "FUNC_FORCED_DISCHG_EN",
        "HOLD_FORCED_DISCHG_SOC_LIMIT",
        "HOLD_FORCED_DISCHARGE_START_HOUR",
        "HOLD_FORCED_DISCHARGE_END_MINUTE",
    ]
    assert report.revert_attempted == list(reversed(report.writes_attempted))
    for key in (
        "FUNC_FORCED_DISCHG_EN",
        "HOLD_FORCED_DISCHG_SOC_LIMIT",
        "HOLD_FORCED_DISCHARGE_START_HOUR",
        "HOLD_FORCED_DISCHARGE_END_MINUTE",
    ):
        assert inverter.state[key] == initial[key]


def test_clean_drill_accepts_mutable_dict_snapshot_and_noop_changeset():
    state = load_fixture("wmanage_remote_read_0_127.json")
    state["HOLD_AC_CHARGE_START_MINUTE"] = "05"
    plan = fresh_plan("pass1_infeasible_low_solar")
    cs = s2.build_change_set(plan, state)
    assert cs.noop is True

    calls: list[tuple[str, Any]] = []
    report = s2r.run_rollback_drill(
        state,
        cs,
        plan=plan,
        writer=lambda k, v: calls.append((k, v)),
        active_events=[],
        now=SAFE_NOW,
    )

    assert calls == []
    assert report.aborted is False
    assert report.reverted is False
    assert report.post_write_diff == {}
    assert report.post_revert_diff == {}
    assert report.verified_clean is True


# --- 2. Volatile-key ignore -------------------------------------------------------


def test_volatile_keys_changing_between_reads_do_not_fail_verification():
    initial = load_fixture("wmanage_remote_read_0_127.json")
    inverter = MockInverter(initial, tick_volatile_on_read=True)
    plan = fresh_plan("pass1_dry_run_typical")
    cs = s2.build_change_set(plan, initial)

    report = s2r.run_rollback_drill(
        inverter.read,
        cs,
        plan=plan,
        writer=inverter.write,
        active_events=[],
        now=SAFE_NOW,
    )

    assert report.verified_clean is True
    assert report.post_write_diff == {}
    assert report.post_revert_diff == {}
    assert report.volatile_ignored == [
        "HOLD_TIME",
        "inverterRuntimeDeviceTime",
        "valueFrame",
    ]
    assert report.pre_snapshot["HOLD_TIME"] != report.post_revert_snapshot["HOLD_TIME"]
    assert report.pre_snapshot["valueFrame"] != report.post_revert_snapshot["valueFrame"]


# --- 3. Read-back mismatch triggers auto-revert -----------------------------------


def test_post_write_mismatch_triggers_auto_revert_even_when_auto_revert_false():
    initial = load_fixture("wmanage_remote_read_0_127.json")
    # Simulate server returning success without propagating the write.
    inverter = MockInverter(initial, ignore_writes=True)
    plan = fresh_plan("pass1_dry_run_typical")
    cs = s2.build_change_set(plan, initial)

    report = s2r.run_rollback_drill(
        inverter.read,
        cs,
        plan=plan,
        writer=inverter.write,
        active_events=[],
        now=SAFE_NOW,
        auto_revert=False,
    )

    assert report.post_write_diff == {
        "HOLD_AC_CHARGE_START_MINUTE": {"expected": "05", "actual": "00"},
    }
    assert report.reverted is True
    assert report.post_revert_diff == {}
    assert report.verified_clean is False
    assert len(inverter.write_calls) == 4
    assert inverter.state == initial


def test_collateral_change_during_write_is_detected_and_marked_unclean_if_not_reverted():
    initial = load_fixture("wmanage_remote_read_0_127.json")
    inverter = MockInverter(
        initial,
        corrupt_param_on_write=("HOLD_AC_CHARGE_SOC_LIMIT", 61),
        collateral_on_write=("FUNC_FEED_IN_GRID_EN", False),
    )
    plan = fresh_plan("pass1_dry_run_typical")
    cs = s2.build_change_set(plan, initial)

    report = s2r.run_rollback_drill(
        inverter.read,
        cs,
        plan=plan,
        writer=inverter.write,
        active_events=[],
        now=SAFE_NOW,
        auto_revert=True,
    )

    assert report.post_write_diff == {
        "FUNC_FEED_IN_GRID_EN": {"expected": True, "actual": False},
        "HOLD_AC_CHARGE_SOC_LIMIT": {"expected": 46, "actual": 61},
    }
    assert report.reverted is False
    # Collateral key was not part of changeset revert targets, so post_revert_diff catches it.
    assert report.post_revert_diff == {"FUNC_FEED_IN_GRID_EN": {"expected": True, "actual": False}}
    assert report.verified_clean is False


def test_dirty_post_revert_state_marks_verified_clean_false():
    initial = load_fixture("wmanage_remote_read_0_127.json")
    inverter = MockInverter(initial, ignore_revert_for={"HOLD_AC_CHARGE_SOC_LIMIT"})
    plan = fresh_plan("pass1_dry_run_typical")
    cs = s2.build_change_set(plan, initial)

    report = s2r.run_rollback_drill(
        inverter.read,
        cs,
        plan=plan,
        writer=inverter.write,
        active_events=[],
        now=SAFE_NOW,
        auto_revert=True,
    )

    assert report.post_write_diff == {}
    assert report.reverted is False
    assert report.post_revert_diff == {"HOLD_AC_CHARGE_SOC_LIMIT": {"expected": 100, "actual": 46}}
    assert report.verified_clean is False


# --- 4. Exception mid-write triggers finally auto-revert --------------------------


def test_exception_mid_write_triggers_finally_auto_revert_and_restores_state():
    initial = load_fixture("wmanage_remote_read_0_127.json")
    initial["FUNC_AC_CHARGE"] = False
    initial["HOLD_AC_CHARGE_START_HOUR"] = "01"
    # Fail on 2nd write after mutating HOLD_AC_CHARGE_START_HOUR in flight.
    inverter = MockInverter(initial, fail_on_write_index=2, mutate_before_fail=True)

    plan = fresh_plan("pass1_dry_run_typical")
    cs = s2.build_change_set(plan, initial)
    assert len(cs.changes) == 4

    report = s2r.run_rollback_drill(
        inverter.read,
        cs,
        plan=plan,
        writer=inverter.write,
        active_events=[],
        now=SAFE_NOW,
        auto_revert=False,  # Even with auto_revert=False, exception triggers finally revert.
    )

    assert report.reverted is True
    assert report.writes_attempted == ["FUNC_AC_CHARGE", "HOLD_AC_CHARGE_START_HOUR"]
    assert report.revert_attempted == ["HOLD_AC_CHARGE_START_HOUR", "FUNC_AC_CHARGE"]
    assert report.post_revert_diff == {}
    assert report.verified_clean is False
    assert report.error is not None and "simulated mid-write failure" in report.error
    assert inverter.state == initial


def test_exception_mid_write_with_raise_on_error_still_reverts_first():
    initial = load_fixture("wmanage_remote_read_0_127.json")
    initial["FUNC_AC_CHARGE"] = False
    inverter = MockInverter(initial, fail_on_write_index=2, mutate_before_fail=True)
    plan = fresh_plan("pass1_dry_run_typical")
    cs = s2.build_change_set(plan, initial)

    with pytest.raises(RuntimeError, match="simulated mid-write failure"):
        s2r.run_rollback_drill(
            inverter.read,
            cs,
            plan=plan,
            writer=inverter.write,
            active_events=[],
            now=SAFE_NOW,
            raise_on_error=True,
        )

    assert inverter.state == initial
    assert len(inverter.write_calls) == 4


# --- 5. Interlock failure aborts before writer is ever called ---------------------


def test_interlock_failure_aborts_before_writer_is_ever_called():
    initial = load_fixture("wmanage_remote_read_0_127.json")
    inverter = MockInverter(initial)
    plan = fresh_plan("pass1_dry_run_typical")
    cs = s2.build_change_set(plan, initial)
    fault_events = load_fixture("wmanage_event_list.json")

    report = s2r.run_rollback_drill(
        inverter.read,
        cs,
        plan=plan,
        writer=inverter.write,
        active_events=fault_events,
        now=SAFE_NOW,
    )

    assert report.aborted is True
    assert report.reverted is False
    assert report.verified_clean is False
    assert report.writes_attempted == []
    assert report.interlock_result is not None
    assert report.interlock_result.allowed is False
    assert report.interlock_result.checks["active_faults"] is False
    assert inverter.write_calls == []
    assert inverter.state == initial


def test_window_block_and_raise_on_interlock_abort_before_writer():
    initial = load_fixture("wmanage_remote_read_0_127.json")
    inverter = MockInverter(initial)
    during_ac_window = datetime.datetime(2026, 11, 16, 2, 30, tzinfo=LONDON)
    plan = fresh_plan("pass1_dry_run_typical", now=during_ac_window, age_minutes=5.0)
    cs = s2.build_change_set(plan, initial)

    with pytest.raises(s2i.InterlockError, match="window-internal write blocked"):
        s2r.run_rollback_drill(
            inverter.read,
            cs,
            plan=plan,
            writer=inverter.write,
            active_events=[],
            now=during_ac_window,
            raise_on_interlock=True,
        )

    assert inverter.write_calls == []


# --- 6. Offline / no-write-URL module invariant -----------------------------------


def test_module_contains_no_write_endpoints_or_network_clients():
    source = MODULE_PATH.read_text(encoding="utf-8")
    for forbidden in (
        "remoteSet",
        "functionControl",
        "bitParamControl",
        "writeTime",
        "urllib",
        "http.client",
        "socket",
        "websockets",
    ):
        assert forbidden not in source, f"unexpected token {forbidden!r} in {MODULE_PATH}"


# --- 7. Hardened edge-case & error-path coverage (#17) ---------------------------


def test_read_snapshot_read_parameters_fallback_and_invalid_source():
    class _LegacyClient:
        def read_parameters(self, sn):
            return {"success": True, "serialNum": sn or "SN1", "FUNC_AC_CHARGE": True}

    snap = s2r._read_snapshot(_LegacyClient(), inverter_sn="SN99")
    assert snap["serialNum"] == "SN99"
    assert snap["FUNC_AC_CHARGE"] is True

    with pytest.raises(s2r.Stage2RollbackError, match="snapshot_source must be"):
        s2r._read_snapshot(12345)  # type: ignore[arg-type]


def test_extract_changes_mapping_validation_and_parsing():
    with pytest.raises(s2r.Stage2RollbackError, match="changeset must be"):
        s2r._extract_changes("not-a-mapping")  # type: ignore[arg-type]

    changes, sn = s2r._extract_changes({"changes": None, "inverter_sn": "  SN-7  "})
    assert changes == []
    assert sn == "SN-7"

    with pytest.raises(s2r.Stage2RollbackError, match="changeset.changes must be a sequence"):
        s2r._extract_changes({"changes": "bad"})

    with pytest.raises(s2r.Stage2RollbackError, match="items must be mappings"):
        s2r._extract_changes({"changes": [123]})

    with pytest.raises(s2r.Stage2RollbackError, match="missing 'param'"):
        s2r._extract_changes({"changes": [{"target_value": 50}]})

    pc = s2.ParameterChange(
        param="HOLD_AC_CHARGE_SOC_LIMIT",
        current_value=50,
        target_value=60,
        category="ac_charge_soc_limit",
        changed=True,
    )
    parsed, sn2 = s2r._extract_changes(
        {
            "changes": [
                pc,
                {
                    "param": "FUNC_AC_CHARGE",
                    "current_value": False,
                    "target_value": True,
                    "category": "ac_charge_enable",
                    "changed": True,
                },
            ],
            "inverter_sn": "",
        }
    )
    assert len(parsed) == 2
    assert parsed[0] is pc
    assert parsed[1].param == "FUNC_AC_CHARGE"
    assert sn2 is None


def test_build_revert_targets_fallback_and_missing_error():
    pc_fallback = s2.ParameterChange(
        param="HOLD_AC_CHARGE_SOC_LIMIT",
        current_value=45,
        target_value=60,
        category="ac_charge_soc_limit",
        changed=True,
    )
    assert s2r._build_revert_targets({}, [pc_fallback]) == {"HOLD_AC_CHARGE_SOC_LIMIT": 45}

    pc_missing = s2.ParameterChange(
        param="HOLD_AC_CHARGE_SOC_LIMIT",
        current_value=None,
        target_value=60,
        category="ac_charge_soc_limit",
        changed=True,
    )
    with pytest.raises(s2.MissingParameterError, match="cannot determine pre-write revert value"):
        s2r._build_revert_targets({}, [pc_missing])


def test_diff_snapshots_surfaces_unexpected_and_missing_keys():
    diff, volatile = s2r._diff_snapshots(
        {"A": 1, "B": 2},
        {"A": 1, "C": 3},
    )
    assert diff["B"] == {"expected": 2, "actual": None, "reason": "missing_in_actual"}
    assert diff["C"] == {"expected": None, "actual": 3, "reason": "unexpected_key"}
    assert volatile == set()


def test_run_rollback_drill_invalid_callables_and_revert_failures():
    plan = {
        "mode": "PASS_1_MORNING",
        "operating_day": "2026-11-16",
        "generated_at": SAFE_NOW.isoformat(),
        "allowlist": ["ac_charge_soc_limit"],
    }
    snap = {"FUNC_AC_CHARGE": True, "HOLD_AC_CHARGE_SOC_LIMIT": 50}
    cs = s2.ChangeSet(
        dry_run=True,
        mode="PASS_1_MORNING",
        operating_day="2026-11-16",
        inverter_sn="SN1",
        changes=[
            s2.ParameterChange(
                param="HOLD_AC_CHARGE_SOC_LIMIT",
                current_value=50,
                target_value=75,
                category="ac_charge_soc_limit",
                changed=True,
            )
        ],
        unchanged=[],
        noop=False,
        summary={},
    )

    with pytest.raises(s2r.Stage2RollbackError, match="writer must be callable"):
        s2r.run_rollback_drill(snap, cs, plan=plan, writer="nope")  # type: ignore[arg-type]

    with pytest.raises(s2r.Stage2RollbackError, match="interlock_checker must be callable"):
        s2r.run_rollback_drill(
            snap,
            cs,
            plan=plan,
            writer=lambda p, v: None,
            interlock_checker="nope",  # type: ignore[arg-type]
        )

    # Revert write raises AND post-revert read-back raises -> both captured in revert_error
    reads = {"n": 0}

    def flaky_source():
        reads["n"] += 1
        if reads["n"] == 1:
            return dict(snap)
        if reads["n"] == 2:
            return {"FUNC_AC_CHARGE": True, "HOLD_AC_CHARGE_SOC_LIMIT": 75}
        raise RuntimeError("readback offline")

    writes = {"n": 0}

    def flaky_writer(param, val):
        writes["n"] += 1
        if writes["n"] == 2:
            raise RuntimeError("revert transport failed")

    report = s2r.run_rollback_drill(
        flaky_source,
        cs,
        plan=plan,
        writer=flaky_writer,
        active_events=[],
        now=SAFE_NOW,
        auto_revert=True,
    )
    assert report.reverted is False
    assert report.verified_clean is False
    assert report.revert_error is not None
    assert "revert transport failed" in report.revert_error
    assert "read_back: RuntimeError: readback offline" in report.revert_error


# --- Wave 5: #92 (writer response check), #91 (pre-write journal), #102 (gate token) ---


@pytest.mark.parametrize(
    "bad_resp",
    [
        False,
        {"success": False, "http": 500, "msg": "write rejected"},
        {"code": 1001, "msg": "missing success key"},
        {"success": "false"},
        "unexpected-string",
    ],
)
def test_forward_writer_rejection_aborts_writes_and_triggers_revert(bad_resp):
    """#92: rejected forward writer return value aborts subsequent writes, records error, and reverts."""
    initial = load_fixture("wmanage_remote_read_0_127.json")
    initial["FUNC_AC_CHARGE"] = False
    initial["HOLD_AC_CHARGE_START_HOUR"] = "01"
    inverter = MockInverter(initial)
    plan = fresh_plan("pass1_dry_run_typical")
    cs = s2.build_change_set(plan, initial)
    assert len(cs.changes) >= 2

    calls: list[tuple[str, object]] = []

    def rejecting_writer(param, val):
        calls.append((param, val))
        if len(calls) == 1:
            inverter.write(param, val)
            return {"success": True}
        if len(calls) == 2:
            return bad_resp
        inverter.write(param, val)
        return True

    report = s2r.run_rollback_drill(
        inverter.read,
        cs,
        plan=plan,
        writer=rejecting_writer,
        active_events=[],
        now=SAFE_NOW,
        auto_revert=True,
    )
    assert report.error is not None
    assert len(report.writes_attempted) == 2, "must abort remaining forward writes after rejection"
    assert report.revert_attempted == list(reversed(report.writes_attempted))
    assert report.reverted is True
    assert report.verified_clean is False


def test_revert_writer_rejection_records_revert_error_and_marks_unreverted():
    """#92 + #91: rejected revert writer response populates revert_error, reverted=False, verified_clean=False."""
    initial = load_fixture("wmanage_remote_read_0_127.json")
    inverter = MockInverter(initial)
    plan = fresh_plan("pass1_dry_run_typical")
    cs = s2.build_change_set(plan, initial)
    first_param = cs.changes[0].param

    call_n = {"n": 0}

    def revert_rejecting_writer(param, val):
        call_n["n"] += 1
        if call_n["n"] <= len(cs.changes):
            inverter.write(param, val)
            return {"success": True}
        if param == first_param:
            return {"success": False, "msg": "revert denied"}
        inverter.write(param, val)
        return {"success": True}

    report = s2r.run_rollback_drill(
        inverter.read,
        cs,
        plan=plan,
        writer=revert_rejecting_writer,
        active_events=[],
        now=SAFE_NOW,
        auto_revert=True,
    )
    assert report.revert_error is not None and "revert denied" in report.revert_error
    assert report.reverted is False
    assert report.verified_clean is False


def test_prewrite_journal_written_before_write_removed_on_clean_revert_and_retained_on_failure(tmp_path):
    """#91: atomic pre-write journal exists during write, deleted on clean revert, retained on dirty/failed revert."""
    initial = load_fixture("wmanage_remote_read_0_127.json")
    plan = fresh_plan("pass1_dry_run_typical")
    cs = s2.build_change_set(plan, initial)

    # 1. Clean drill: journal exists BEFORE first write and is removed after clean verified revert.
    journal_clean = tmp_path / "clean_journal.json"
    inv_clean = MockInverter(initial)
    saw_journal_before_write: list[dict] = []

    def observing_writer(param, val):
        if not saw_journal_before_write:
            assert journal_clean.is_file(), "journal must be written BEFORE first writer call"
            saw_journal_before_write.append(json.loads(journal_clean.read_text(encoding="utf-8")))
        inv_clean.write(param, val)

    rep_clean = s2r.run_rollback_drill(
        inv_clean.read,
        cs,
        plan=plan,
        writer=observing_writer,
        active_events=[],
        now=SAFE_NOW,
        auto_revert=True,
        journal_path=journal_clean,
    )
    assert rep_clean.reverted is True and rep_clean.verified_clean is True
    assert len(saw_journal_before_write) == 1
    assert saw_journal_before_write[0]["pre_snapshot"]["HOLD_AC_CHARGE_SOC_LIMIT"] == 100
    assert saw_journal_before_write[0]["revert_targets"]
    assert not journal_clean.exists(), "journal must be removed after clean verified revert"

    # 2. Dirty revert: journal MUST be retained on disk for operator recovery.
    journal_dirty = tmp_path / "dirty_journal.json"
    inv_dirty = MockInverter(initial, ignore_revert_for={"HOLD_AC_CHARGE_SOC_LIMIT"})
    rep_dirty = s2r.run_rollback_drill(
        inv_dirty.read,
        cs,
        plan=plan,
        writer=inv_dirty.write,
        active_events=[],
        now=SAFE_NOW,
        auto_revert=True,
        journal_path=journal_dirty,
    )
    assert rep_dirty.reverted is False and rep_dirty.verified_clean is False
    assert journal_dirty.is_file(), "journal must be retained when revert is dirty"
    retained = json.loads(journal_dirty.read_text(encoding="utf-8"))
    assert "pre_snapshot" in retained and "revert_targets" in retained

    # 3. No-op changeset (changes == []): no journal file created.
    journal_noop = tmp_path / "noop_journal.json"
    noop_cs = s2.ChangeSet(
        dry_run=True,
        mode="PASS_1_MORNING",
        operating_day=plan["operating_day"],
        inverter_sn="2232005016",
        changes=[],
        unchanged=[],
        noop=True,
    )
    rep_noop = s2r.run_rollback_drill(
        inv_clean.read,
        noop_cs,
        plan=plan,
        writer=inv_clean.write,
        active_events=[],
        now=SAFE_NOW,
        auto_revert=True,
        journal_path=journal_noop,
    )
    assert rep_noop.verified_clean is True
    assert rep_noop.reverted is False
    assert not journal_noop.exists()


def test_stage2_write_boundary_refuses_raw_ungated_changeset_and_forged_token():
    """#102: execute_approved_drill rejects raw ChangeSet, dict, or forged ApprovedChangeSet."""
    initial = load_fixture("wmanage_remote_read_0_127.json")
    inv = MockInverter(initial)
    plan = fresh_plan("pass1_dry_run_typical")
    raw_cs = s2.build_change_set(plan, initial)

    # Raw ChangeSet and dict must be refused before any writer call.
    def _must_not_write(*_a):
        raise AssertionError("writer must not be called for ungated ChangeSet")

    with pytest.raises(s2r.Stage2RollbackError, match="ApprovedChangeSet"):
        s2r.execute_approved_drill(
            raw_cs,  # type: ignore[arg-type]
            snapshot_source=inv.read,
            writer=_must_not_write,
            pre_snapshot=initial,
        )
    with pytest.raises(s2r.Stage2RollbackError, match="ApprovedChangeSet"):
        s2r.execute_approved_drill(
            raw_cs.to_dict(),  # type: ignore[arg-type]
            snapshot_source=inv.read,
            writer=_must_not_write,
            pre_snapshot=initial,
        )

    # Forging ApprovedChangeSet directly without private module sentinel must raise InterlockError.
    fake_res = s2i.InterlockResult(
        allowed=True, reasons=[], checked_at=SAFE_NOW.isoformat(), operating_day=plan["operating_day"], checks={}
    )
    with pytest.raises(s2i.InterlockError, match="ApprovedChangeSet"):
        s2i.ApprovedChangeSet(
            changeset=raw_cs,
            interlock_result=fake_res,
            changes=tuple(raw_cs.changes),
            inverter_sn=raw_cs.inverter_sn,
            _token=object(),
        )

    # Genuine token issued by enforce_interlocks succeeds through execute_approved_drill.
    approved = s2i.enforce_interlocks(plan, raw_cs, active_events=[], now=SAFE_NOW, snapshot=initial)
    assert isinstance(approved, s2i.ApprovedChangeSet)
    assert approved.allowed is True
    rep = s2r.execute_approved_drill(
        approved,
        snapshot_source=inv.read,
        writer=inv.write,
        pre_snapshot=initial,
    )
    assert rep.verified_clean is True and rep.reverted is True


def test_rollback_drill_removes_journal_on_clean_auto_revert_false(tmp_path):
    """#169: clean verified write with auto_revert=False must unlink the journal."""
    initial = load_fixture("wmanage_remote_read_0_127.json")
    inv = MockInverter(initial)
    plan = fresh_plan("pass1_dry_run_typical")
    cs = s2.build_change_set(plan, initial)
    journal = tmp_path / "clean_no_revert.json"

    rep = s2r.run_rollback_drill(
        inv.read,
        cs,
        plan=plan,
        writer=inv.write,
        active_events=[],
        now=SAFE_NOW,
        auto_revert=False,
        journal_path=journal,
    )
    assert rep.verified_clean is True
    assert rep.reverted is False
    assert not journal.exists(), "journal should be removed when verified_clean is True"
