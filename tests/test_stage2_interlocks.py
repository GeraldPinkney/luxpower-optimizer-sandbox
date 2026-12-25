"""Offline unit tests for Stage 2 interlocks & safety rails (TASK-71).

All tests run 100% offline using ``tests/fixtures/planner_golden.json``,
``tests/fixtures/wmanage_event_list.json``, ``tests/fixtures/wmanage_remote_read_*.json``,
and ``stage2_executor.py`` change-sets.
"""

from __future__ import annotations

import copy
import datetime
import json
import pathlib
from zoneinfo import ZoneInfo

import pytest

from luxpower import db as ldb
from luxpower import optimizer as lpo
from luxpower import stage2_executor as s2
from luxpower import stage2_interlocks as s2i
from luxpower import watch as lpw

LONDON = ZoneInfo("Europe/London")
REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
FIXTURES_DIR = pathlib.Path(__file__).resolve().parent / "fixtures"
MODULE_PATH = REPO_ROOT / "src" / "luxpower" / "stage2_interlocks.py"

# Midday winter London time: outside 02:00-05:00 AC charge & 16:00-19:00 forced discharge.
SAFE_NOW = datetime.datetime(2026, 11, 16, 11, 25, tzinfo=LONDON)


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def fresh_plan(
    scenario_name: str = "pass1_dry_run_typical",
    *,
    now: datetime.datetime = SAFE_NOW,
    age_minutes: float = 10.0,
) -> dict:
    golden = load_fixture("planner_golden.json")
    plan = copy.deepcopy(golden[scenario_name]["plan"])
    generated_at = (now - datetime.timedelta(minutes=age_minutes)).astimezone(datetime.UTC)
    now_london = now.astimezone(LONDON)
    op_day = (
        now_london.date()
        if now_london.hour >= 2
        else (now_london - datetime.timedelta(days=1)).date()
    ).isoformat()
    plan["generated_at"] = generated_at.isoformat()
    plan["operating_day"] = op_day
    return plan


def closed_only_events() -> dict:
    events = load_fixture("wmanage_event_list.json")
    return {
        "success": True,
        "total": 1,
        "rows": [row for row in events["rows"] if row.get("status") == "CLOSE"],
    }


# --- Happy path / full golden integration -----------------------------------------

def test_valid_pass1_and_pass2_plans_and_changesets_pass_all_interlocks():
    snapshot = load_fixture("wmanage_remote_read_0_127.json")

    p1 = fresh_plan("pass1_dry_run_typical")
    cs1 = s2.build_change_set(p1, snapshot)
    res1 = s2i.check_interlocks(p1, cs1, active_events=closed_only_events(), now=SAFE_NOW, snapshot=snapshot)
    assert res1.allowed is True
    assert res1.reasons == []
    assert all(res1.checks.values())

    p2 = fresh_plan("pass2_execute")
    p2["exportable_surplus_kwh"] = 2.4
    p2["forced_discharge_reserve_soc"] = 55.0
    cs2 = s2.build_change_set(p2, snapshot)
    res2 = s2i.check_interlocks(p2, cs2, active_events=[], now=SAFE_NOW, snapshot=snapshot)
    assert res2.allowed is True
    assert res2.reasons == []

    # Dict representation from dry_run_plan() is accepted as well.
    res2_dict = s2i.enforce_interlocks(p2, cs2.to_dict(), active_events=[], now=SAFE_NOW, snapshot=snapshot)
    assert res2_dict.allowed is True


def test_all_golden_scenarios_pass_when_stamped_fresh_and_outside_windows():
    golden = load_fixture("planner_golden.json")
    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    snapshot.update(load_fixture("wmanage_remote_read_127_127.json"))

    for name in golden:
        plan = fresh_plan(name)
        cs = s2.build_change_set(plan, snapshot)
        res = s2i.check_interlocks(plan, cs, active_events=[], now=SAFE_NOW, snapshot=snapshot)
        assert res.allowed is True, f"{name}: {res.reasons}"


# --- Interlock 1: Allowlist enforcement -------------------------------------------

def test_allowlist_explicitly_refuses_hold_ac_charge_start_battery_soc():
    plan = fresh_plan("pass1_dry_run_typical")
    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    cs = s2.build_change_set(plan, snapshot)

    tampered = s2.ChangeSet(
        dry_run=True,
        mode=cs.mode,
        operating_day=cs.operating_day,
        inverter_sn=cs.inverter_sn,
        changes=[
            *cs.changes,
            s2.ParameterChange(
                param="HOLD_AC_CHARGE_START_BATTERY_SOC",
                current_value=0,
                target_value=20,
                category="ac_charge_soc_limit",
                changed=True,
            ),
        ],
        unchanged=cs.unchanged,
        noop=False,
    )

    res = s2i.check_interlocks(plan, tampered, active_events=[], now=SAFE_NOW, snapshot=snapshot)
    assert res.allowed is False
    assert res.checks["allowlist"] is False
    assert any("HOLD_AC_CHARGE_START_BATTERY_SOC" in r and "0-127" in r for r in res.reasons)


@pytest.mark.parametrize(
    "bad_param,bad_cat",
    [
        ("HOLD_AC_CHARGE_POWER_CMD", "ac_charge_soc_limit"),
        ("HOLD_DISCHG_CUT_OFF_SOC_EOD", "forced_discharge_soc_limit"),
        ("FUNC_FEED_IN_GRID_EN", "grid_export_enable"),
    ],
)
def test_allowlist_refuses_unapproved_parameters(bad_param, bad_cat):
    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    plan = fresh_plan("pass1_dry_run_typical")
    bad_cs = {
        "dry_run": True,
        "mode": "PASS_1_MORNING",
        "operating_day": plan["operating_day"],
        "changes": [
            {
                "param": bad_param,
                "current_value": 100,
                "target_value": 50,
                "category": bad_cat,
                "changed": True,
            }
        ],
        "unchanged": [],
    }

    res = s2i.check_interlocks(plan, bad_cs, active_events=[], now=SAFE_NOW, snapshot=snapshot)
    assert res.allowed is False
    assert res.checks["allowlist"] is False
    assert any(bad_param in r for r in res.reasons)


def test_allowlist_refuses_unapproved_category_in_plan_and_restricted_override():
    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    plan = fresh_plan("pass1_dry_run_typical")
    cs = s2.build_change_set(plan, snapshot)

    plan_extra = copy.deepcopy(plan)
    plan_extra["allowlist"] = [*plan_extra["allowlist"], "grid_export_power"]
    res_extra = s2i.check_interlocks(plan_extra, cs, active_events=[], now=SAFE_NOW, snapshot=snapshot)
    assert res_extra.allowed is False
    assert res_extra.checks["allowlist"] is False
    assert any("grid_export_power" in r for r in res_extra.reasons)

    plan_restricted = copy.deepcopy(plan)
    plan_restricted["allowlist"] = ["ac_charge_enable", "ac_charge_window"]
    res_restricted = s2i.check_interlocks(
        plan_restricted, cs, active_events=[], now=SAFE_NOW, snapshot=snapshot
    )
    assert res_restricted.allowed is False
    assert res_restricted.checks["allowlist"] is False
    assert any("HOLD_AC_CHARGE_SOC_LIMIT" in r for r in res_restricted.reasons)


# --- Interlock 2: Stale plan rejection --------------------------------------------

def test_stale_plan_passes_at_max_age_boundary_and_supports_timestamp_key():
    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    plan = fresh_plan("pass1_dry_run_typical", age_minutes=120.0)
    cs = s2.build_change_set(plan, snapshot)

    res_exact = s2i.check_interlocks(plan, cs, active_events=[], now=SAFE_NOW, snapshot=snapshot)
    assert res_exact.allowed is True

    # Fallback to 'timestamp' when 'generated_at' is absent.
    plan_ts = copy.deepcopy(plan)
    plan_ts["timestamp"] = plan_ts.pop("generated_at")
    res_ts = s2i.check_interlocks(plan_ts, cs, active_events=[], now=SAFE_NOW, snapshot=snapshot)
    assert res_ts.allowed is True


def test_stale_plan_refuses_aged_plan_and_custom_max_age():
    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    plan_old = fresh_plan("pass1_dry_run_typical", age_minutes=121.0)
    cs = s2.build_change_set(plan_old, snapshot)

    res = s2i.check_interlocks(plan_old, cs, active_events=[], now=SAFE_NOW, snapshot=snapshot)
    assert res.allowed is False
    assert res.checks["plan_freshness"] is False
    assert any("stale plan" in r and "121.0 min" in r for r in res.reasons)

    plan_45m = fresh_plan("pass1_dry_run_typical", age_minutes=45.0)
    res_custom = s2i.check_interlocks(
        plan_45m, cs, active_events=[], now=SAFE_NOW, max_plan_age_minutes=30, snapshot=snapshot
    )
    assert res_custom.allowed is False
    assert res_custom.checks["plan_freshness"] is False


def test_stale_plan_refuses_missing_timestamp_placeholder_and_wrong_operating_day():
    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    golden = load_fixture("planner_golden.json")

    # Raw golden plan still has '<variable>' placeholders -> must be rejected.
    raw_plan = golden["pass1_dry_run_typical"]["plan"]
    raw_cs = s2.build_change_set(raw_plan, snapshot)
    res_raw = s2i.check_interlocks(raw_plan, raw_cs, active_events=[], now=SAFE_NOW, snapshot=snapshot)
    assert res_raw.allowed is False
    assert res_raw.checks["plan_freshness"] is False

    # Missing both generated_at and timestamp.
    plan_no_ts = fresh_plan("pass1_dry_run_typical")
    plan_no_ts.pop("generated_at")
    cs_no_ts = s2.build_change_set(plan_no_ts, snapshot)
    res_no_ts = s2i.check_interlocks(plan_no_ts, cs_no_ts, active_events=[], now=SAFE_NOW, snapshot=snapshot)
    assert res_no_ts.allowed is False
    assert any("missing generated_at/timestamp" in r for r in res_no_ts.reasons)

    # Wrong operating_day.
    plan_wrong_day = fresh_plan("pass1_dry_run_typical")
    plan_wrong_day["operating_day"] = "2026-11-15"
    cs_wrong_day = s2.build_change_set(plan_wrong_day, snapshot)
    res_day = s2i.check_interlocks(plan_wrong_day, cs_wrong_day, active_events=[], now=SAFE_NOW, snapshot=snapshot)
    assert res_day.allowed is False
    assert res_day.checks["plan_freshness"] is False
    assert any("operating_day" in r for r in res_day.reasons)


def test_operating_day_uses_0200_london_boundary():
    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    at_0130 = datetime.datetime(2026, 11, 16, 1, 30, tzinfo=LONDON)
    plan_prev_op_day = fresh_plan("pass1_dry_run_typical", now=at_0130, age_minutes=15.0)
    assert plan_prev_op_day["operating_day"] == "2026-11-15"
    cs = s2.build_change_set(plan_prev_op_day, snapshot)

    res_ok = s2i.check_interlocks(plan_prev_op_day, cs, active_events=[], now=at_0130, snapshot=snapshot)
    assert res_ok.allowed is True

    plan_calendar_day = copy.deepcopy(plan_prev_op_day)
    plan_calendar_day["operating_day"] = "2026-11-16"
    cs_bad = s2.build_change_set(plan_calendar_day, snapshot)
    res_bad = s2i.check_interlocks(plan_calendar_day, cs_bad, active_events=[], now=at_0130, snapshot=snapshot)
    assert res_bad.allowed is False
    assert res_bad.checks["plan_freshness"] is False


def test_planner_0130_run_plan_matches_store_and_passes_interlock(isolated_state, tmp_path, monkeypatch):
    monkeypatch.setattr(lpo, "PLAN_FILE", str(tmp_path / "plan.json"))
    monkeypatch.setattr(lpo, "FORECAST_GROUPS_JSON", str(tmp_path / "no-groups.json"))
    monkeypatch.setattr(lpo, "load_forecast_group", lambda *a, **k: ("EW", {
        "entries": ["e1"], "forecast_scale": 1.0, "cap_w": None}))
    monkeypatch.setattr(lpo, "load_ha_env", lambda *a, **k: {"HA_URL": "http://ha.invalid", "HA_TOKEN": "t"})
    monkeypatch.setattr(lpo, "fetch_physical_soc", lambda env: 42.0)
    monkeypatch.setattr(lpo, "get_historical_load_profile", lambda env, days=7: {h: 0.35 for h in range(24)})
    monkeypatch.setattr(lpo, "fetch_forecast_entries", lambda env: [("e1", {
        "wh_period": {f"2026-11-16T{h:02d}:00:00+00:00": 900.0 for h in range(9, 16)}})])
    monkeypatch.setattr(lpo, "solar_calibration_factor", lambda *a, **k: (1.0, 0, "insufficient_days"))
    monkeypatch.setattr(lpo, "update_ha_sensor", lambda *a, **k: True)
    monkeypatch.setattr(lpo, "publish_mqtt_sensor", lambda *a, **k: True)

    run_at = datetime.datetime(2026, 11, 17, 1, 30, tzinfo=LONDON)
    check_at = datetime.datetime(2026, 11, 17, 1, 45, tzinfo=LONDON)
    lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True, now=run_at)
    plan = json.loads(pathlib.Path(lpo.PLAN_FILE).read_text(encoding="utf-8"))

    assert plan["operating_day"] == ldb.operating_day(plan["generated_at"]) == "2026-11-16"

    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    cs = s2.build_change_set(plan, snapshot)
    res = s2i.check_interlocks(plan, cs, active_events=[], now=check_at, snapshot=snapshot)
    assert res.allowed is True, res.reasons
    assert res.checks["plan_freshness"] is True
    assert not any("stale plan: operating_day" in r for r in res.reasons)

    for wrong_day in ("2026-11-17", "2026-11-15"):
        plan_off = copy.deepcopy(plan)
        plan_off["operating_day"] = wrong_day
        cs_off = s2.build_change_set(plan_off, snapshot)
        res_off = s2i.check_interlocks(plan_off, cs_off, active_events=[], now=check_at, snapshot=snapshot)
        assert res_off.allowed is False
        assert res_off.checks["plan_freshness"] is False
        assert any("stale plan: operating_day" in r for r in res_off.reasons)


# --- Interlock 3: Active fault rejection ------------------------------------------

def test_active_fault_rejects_wmanage_event_list_fixture_and_normalized_events():
    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    plan = fresh_plan("pass1_dry_run_typical")
    cs = s2.build_change_set(plan, snapshot)
    event_payload = load_fixture("wmanage_event_list.json")

    # Raw wmanage_event_list.json contains OPEN W000 and unrecovered W005.
    res_raw = s2i.check_interlocks(plan, cs, active_events=event_payload, now=SAFE_NOW, snapshot=snapshot)
    assert res_raw.allowed is False
    assert res_raw.checks["active_faults"] is False
    assert any("W000" in r and "W005" in r for r in res_raw.reasons)

    # Normalized watch.active_events() list is also rejected.
    normalized = lpw.active_events(event_payload["rows"])
    res_norm = s2i.check_interlocks(plan, cs, active_events=normalized, now=SAFE_NOW, snapshot=snapshot)
    assert res_norm.allowed is False
    assert res_norm.checks["active_faults"] is False
    assert any("W000" in r for r in res_norm.reasons)

    # Only the CLOSE event (W004) passes.
    res_closed = s2i.check_interlocks(
        plan, cs, active_events=closed_only_events(), now=SAFE_NOW, snapshot=snapshot
    )
    assert res_closed.allowed is True
    assert res_closed.checks["active_faults"] is True


def test_active_fault_fails_closed_when_events_omitted_or_failed():
    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    plan = fresh_plan("pass1_dry_run_typical")
    cs = s2.build_change_set(plan, snapshot)

    res_none = s2i.check_interlocks(plan, cs, active_events=None, now=SAFE_NOW, snapshot=snapshot)
    assert res_none.allowed is False
    assert res_none.checks["active_faults"] is False

    res_fail = s2i.check_interlocks(plan, cs, active_events={"success": False}, now=SAFE_NOW, snapshot=snapshot)
    assert res_fail.allowed is False
    assert res_fail.checks["active_faults"] is False


# --- Interlock 4: 25% forced-discharge floor --------------------------------------

def test_forced_discharge_floor_allows_25_and_refuses_below_25():
    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    plan_25 = fresh_plan("pass2_execute")
    plan_25["exportable_surplus_kwh"] = 2.0
    plan_25["forced_discharge_reserve_soc"] = lpo.FORCED_DISCHARGE_MIN_SOC_PERCENT
    cs_25 = s2.build_change_set(plan_25, snapshot)

    res_25 = s2i.check_interlocks(plan_25, cs_25, active_events=[], now=SAFE_NOW, snapshot=snapshot)
    assert res_25.allowed is True
    assert res_25.checks["forced_discharge_floor"] is True

    # Hand-crafted ChangeSet attempting 24% or hardware EOD 10% must be refused.
    for low_soc in (24, 10):
        plan_low = copy.deepcopy(plan_25)
        plan_low["forced_discharge_reserve_soc"] = float(low_soc)
        cs_low = {
            "dry_run": True,
            "mode": "PASS_2_EVENING",
            "operating_day": plan_low["operating_day"],
            "changes": [
                {
                    "param": "HOLD_FORCED_DISCHG_SOC_LIMIT",
                    "current_value": 70,
                    "target_value": low_soc,
                    "category": "forced_discharge_soc_limit",
                    "changed": True,
                }
            ],
            "unchanged": [],
        }
        res_low = s2i.check_interlocks(plan_low, cs_low, active_events=[], now=SAFE_NOW, snapshot=snapshot)
        assert res_low.allowed is False
        assert res_low.checks["forced_discharge_floor"] is False
        assert any("25%" in r and "10%" in r for r in res_low.reasons)


# --- Interlock 5: Window-internal write block -------------------------------------

@pytest.mark.parametrize(
    "when,expected_allowed",
    [
        (datetime.datetime(2026, 11, 16, 1, 59, tzinfo=LONDON), True),
        (datetime.datetime(2026, 11, 16, 2, 0, tzinfo=LONDON), False),
        (datetime.datetime(2026, 11, 16, 3, 30, tzinfo=LONDON), False),
        (datetime.datetime(2026, 11, 16, 4, 59, tzinfo=LONDON), False),
        (datetime.datetime(2026, 11, 16, 5, 0, tzinfo=LONDON), True),
        (datetime.datetime(2026, 11, 16, 15, 59, tzinfo=LONDON), True),
        (datetime.datetime(2026, 11, 16, 16, 0, tzinfo=LONDON), False),
        (datetime.datetime(2026, 11, 16, 17, 30, tzinfo=LONDON), False),
        (datetime.datetime(2026, 11, 16, 18, 59, tzinfo=LONDON), False),
        (datetime.datetime(2026, 11, 16, 19, 0, tzinfo=LONDON), True),
    ],
)
def test_window_block_enforces_ac_charge_and_forced_discharge_boundaries(when, expected_allowed):
    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    plan = fresh_plan("pass1_dry_run_typical", now=when, age_minutes=5.0)
    cs = s2.build_change_set(plan, snapshot)

    res = s2i.check_interlocks(plan, cs, active_events=[], now=when, snapshot=snapshot)
    assert res.allowed is expected_allowed
    assert res.checks["window_block"] is expected_allowed


def test_window_block_converts_utc_to_europe_london_during_bst():
    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    # 15:30 UTC on 1 July is 16:30 BST (inside 16:00-19:00 forced-discharge window).
    bst_utc = datetime.datetime(2026, 7, 1, 15, 30, tzinfo=datetime.UTC)
    plan = fresh_plan("pass2_execute", now=bst_utc, age_minutes=5.0)
    plan["exportable_surplus_kwh"] = 2.0
    plan["forced_discharge_reserve_soc"] = 50.0
    cs = s2.build_change_set(plan, snapshot)

    res = s2i.check_interlocks(plan, cs, active_events=[], now=bst_utc, snapshot=snapshot)
    assert res.allowed is False
    assert res.checks["window_block"] is False
    assert any("forced-discharge window 16:00-19:00" in r for r in res.reasons)


def test_window_block_honors_custom_plan_and_snapshot_windows():
    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    when = datetime.datetime(2026, 11, 16, 10, 30, tzinfo=LONDON)
    plan = fresh_plan("pass1_dry_run_typical", now=when, age_minutes=5.0)
    plan["charge_window"] = {"start": "10:00", "end": "12:00"}
    cs = s2.build_change_set(plan, snapshot)

    res_plan_win = s2i.check_interlocks(plan, cs, active_events=[], now=when, snapshot=snapshot)
    assert res_plan_win.allowed is False
    assert res_plan_win.checks["window_block"] is False
    assert any("10:00-12:00" in r for r in res_plan_win.reasons)

    # Snapshot with disabled FUNC_AC_CHARGE at 10:00-12:00 does NOT block 10:30 when plan is 02:00-05:00.
    plan_std = fresh_plan("pass1_dry_run_typical", now=when, age_minutes=5.0)
    snap_custom = copy.deepcopy(snapshot)
    snap_custom["FUNC_AC_CHARGE"] = False
    snap_custom["HOLD_AC_CHARGE_START_HOUR"] = "10"
    snap_custom["HOLD_AC_CHARGE_END_HOUR"] = "12"
    cs_std = s2.build_change_set(plan_std, snapshot)
    res_disabled_snap = s2i.check_interlocks(
        plan_std, cs_std, active_events=[], now=when, snapshot=snap_custom
    )
    assert res_disabled_snap.allowed is True

    # Enabling FUNC_AC_CHARGE on that snapshot window DOES block 10:30.
    snap_custom["FUNC_AC_CHARGE"] = True
    res_enabled_snap = s2i.check_interlocks(
        plan_std, cs_std, active_events=[], now=when, snapshot=snap_custom
    )
    assert res_enabled_snap.allowed is False
    assert res_enabled_snap.checks["window_block"] is False


# --- Error raising, aggregation, and offline invariants ---------------------------

def test_enforce_interlocks_raises_interlock_error_with_all_reasons():
    golden = load_fixture("planner_golden.json")
    event_payload = load_fixture("wmanage_event_list.json")

    bad_now = datetime.datetime(2026, 11, 16, 17, 0, tzinfo=LONDON)
    bad_plan = copy.deepcopy(golden["pass2_execute"]["plan"])  # <variable> stamps
    bad_plan["forced_discharge_reserve_soc"] = 10.0
    bad_cs = {
        "dry_run": True,
        "mode": "PASS_2_EVENING",
        "operating_day": "2026-11-16",
        "changes": [
            {
                "param": "HOLD_AC_CHARGE_START_BATTERY_SOC",
                "current_value": 0,
                "target_value": 10,
                "category": "ac_charge_soc_limit",
                "changed": True,
            },
            {
                "param": "HOLD_FORCED_DISCHG_SOC_LIMIT",
                "current_value": 70,
                "target_value": 10,
                "category": "forced_discharge_soc_limit",
                "changed": True,
            },
        ],
        "unchanged": [],
    }

    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    with pytest.raises(s2i.InterlockError) as exc_info:
        s2i.enforce_interlocks(bad_plan, bad_cs, active_events=event_payload, now=bad_now, snapshot=snapshot)

    err = exc_info.value
    assert err.result is not None
    assert err.result.allowed is False
    assert all(passed is False for passed in err.result.checks.values())
    assert len(err.reasons) >= 5
    assert "HOLD_AC_CHARGE_START_BATTERY_SOC" in str(err)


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


# --- Hardened branch & error-path coverage (#17) ---------------------------------

def test_resolve_now_and_parse_iso_timestamp_edge_cases():
    now_default = s2i._resolve_now(None)
    assert now_default.tzinfo is not None

    naive = datetime.datetime(2026, 11, 16, 12, 0, 0)
    assert s2i._resolve_now(naive).hour == 12
    assert s2i._resolve_now("2026-11-16T12:00:00Z").tzinfo is not None
    assert s2i._resolve_now("2026-11-16T12:00:00").hour == 12

    with pytest.raises(ValueError, match="now cannot be blank"):
        s2i._resolve_now("   ")
    with pytest.raises(ValueError, match="now must be datetime"):
        s2i._resolve_now(12345)  # type: ignore[arg-type]

    assert s2i._parse_iso_timestamp(naive) == naive.replace(tzinfo=datetime.UTC)
    assert s2i._parse_iso_timestamp(123) is None
    assert s2i._parse_iso_timestamp("   ") is None
    assert s2i._parse_iso_timestamp("not-a-ts") is None


def test_is_truthy_and_extract_changeset_validation():
    assert s2i._is_truthy(1) is True
    assert s2i._is_truthy(0) is False
    assert s2i._is_truthy("yes") is True
    assert s2i._is_truthy("off") is False
    assert s2i._is_truthy(None) is False

    with pytest.raises(s2i.InterlockError, match="changeset must be"):
        s2i._extract_changeset("bad")  # type: ignore[arg-type]

    entries, op = s2i._extract_changeset({"changes": None, "unchanged": None, "operating_day": "2026-11-16"})
    assert entries == [] and op == "2026-11-16"

    with pytest.raises(s2i.InterlockError, match="must be a sequence"):
        s2i._extract_changeset({"changes": "bad"})
    with pytest.raises(s2i.InterlockError, match="items must be mappings"):
        s2i._extract_changeset({"changes": [99]})
    with pytest.raises(s2i.InterlockError, match="missing 'param'"):
        s2i._extract_changeset({"changes": [{"target_value": 1}]})

    pc = s2.ParameterChange(
        param="FUNC_AC_CHARGE",
        current_value=False,
        target_value=True,
        category="ac_charge_enable",
        changed=True,
    )
    parsed, op2 = s2i._extract_changeset({"changes": [pc], "unchanged": [{"param": "FUNC_AC_CHARGE"}]})
    assert len(parsed) == 2 and op2 is None


def test_allowlist_and_freshness_edge_branches():
    # Plan allowlist non-sequence + mismatched param category
    entry_bad_cat = s2.ParameterChange(
        param="FUNC_AC_CHARGE",
        current_value=False,
        target_value=True,
        category="ac_charge_soc_limit",
        changed=True,
    )
    reasons = s2i._check_allowlist({"allowlist": "bad"}, [entry_bad_cat])
    assert any("must be a sequence" in r for r in reasons)
    assert any("does not match approved category" in r for r in reasons)

    # Freshness: future timestamp, missing operating_day, date object operating_day, invalid operating_day
    future_plan = {
        "generated_at": (SAFE_NOW + datetime.timedelta(minutes=15)).isoformat(),
        "operating_day": datetime.date(2026, 11, 16),
    }
    r_future = s2i._check_plan_freshness(future_plan, None, SAFE_NOW, 30.0)
    assert any("in the future" in r for r in r_future)

    r_missing_day = s2i._check_plan_freshness({"generated_at": SAFE_NOW.isoformat()}, None, SAFE_NOW, 30.0)
    assert any("missing operating_day" in r for r in r_missing_day)

    r_bad_day = s2i._check_plan_freshness(
        {"generated_at": SAFE_NOW.isoformat(), "operating_day": "not-a-date"},
        None,
        SAFE_NOW,
        30.0,
    )
    assert any("invalid operating_day" in r for r in r_bad_day)

    r_int_day = s2i._check_plan_freshness(
        {"generated_at": SAFE_NOW.isoformat(), "operating_day": 20261116},
        None,
        SAFE_NOW,
        30.0,
    )
    assert any("invalid operating_day" in r for r in r_int_day)


def test_normalize_active_events_and_duplicate_labels():
    assert s2i._normalize_active_events({"rows": "not-a-list"})[1]
    assert s2i._normalize_active_events({"foo": "bar"})[1]
    assert s2i._normalize_active_events("bad-string")[1]
    assert s2i._normalize_active_events([123])[1]

    # Single active event dict with 'code' (without 'rows') and CLOSED status filtering
    active, errs = s2i._normalize_active_events({"code": "W000", "status": "OPEN", "message": "BMS fault"})
    assert not errs and len(active) == 1

    closed, errs2 = s2i._normalize_active_events([{"code": "W000", "status": "CLOSE"}])
    assert not errs2 and closed == []

    # Duplicate labels collapse cleanly in _check_active_faults
    dup_reasons = s2i._check_active_faults([
        {"code": "W000", "status": "OPEN", "message": "BMS fault"},
        {"code": "W000", "status": "OPEN", "message": "BMS fault"},
    ])
    assert dup_reasons == ["active portal fault/event(s) present: BMS fault"]


def test_forced_discharge_floor_and_window_parsing_helpers():
    bad_entries = [
        s2.ParameterChange(
            param="HOLD_FORCED_DISCHG_SOC_LIMIT",
            current_value=70,
            target_value=None,
            category="forced_discharge_soc_limit",
            changed=True,
        ),
        s2.ParameterChange(
            param="HOLD_FORCED_DISCHG_SOC_LIMIT",
            current_value=70,
            target_value="abc",
            category="forced_discharge_soc_limit",
            changed=True,
        ),
        s2.ParameterChange(
            param="HOLD_FORCED_DISCHG_SOC_LIMIT",
            current_value=70,
            target_value=120.0,
            category="forced_discharge_soc_limit",
            changed=True,
        ),
    ]
    reasons = s2i._check_forced_discharge_floor({"forced_discharge_reserve_soc": None}, bad_entries)
    assert any("must be numeric, got None" in r for r in reasons)
    assert any("must be numeric, got 'abc'" in r for r in reasons)
    assert any("exceeds 100%" in r for r in reasons)

    # Window parser edge cases
    for bad in (123, "0200", "02:00:00", "xx:yy", "25:00", "12:99"):
        assert s2i._parse_hhmm_minutes(bad) is None
    assert s2i._parse_hour_minute_pair(True, 0) is None
    assert s2i._parse_hour_minute_pair(None, 0) is None
    assert s2i._parse_hour_minute_pair("xx", "00") is None
    assert s2i._parse_hour_minute_pair(25, 0) is None
    assert s2i._window_from_mapping("not-a-map") is None
    assert s2i._window_from_mapping({"start": "bad", "end": "05:00"}) is None
    assert s2i._window_from_param_map({}, ("A", "B", "C", "D")) is None
    assert s2i._is_in_window(100, 100, 100) is False
    # Midnight-wrapping window 22:00 -> 02:00
    assert s2i._is_in_window(23 * 60, 22 * 60, 2 * 60) is True
    assert s2i._is_in_window(1 * 60, 22 * 60, 2 * 60) is True
    assert s2i._is_in_window(12 * 60, 22 * 60, 2 * 60) is False

    # Invalid charge_window / export_window in plan
    win_reasons = s2i._check_window_block(
        {"charge_window": {"start": "bad", "end": "05:00"}, "export_window": "bad"},
        [],
        SAFE_NOW,
        None,
    )
    assert any("invalid plan charge_window" in r for r in win_reasons)
    assert any("invalid plan export_window" in r for r in win_reasons)


def test_check_interlocks_argument_validation():
    with pytest.raises(s2i.InterlockError, match="plan must be a mapping"):
        s2i.check_interlocks("bad", {}, active_events=[], now=SAFE_NOW)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="max_plan_age_minutes must be numeric"):
        s2i.check_interlocks({}, {}, active_events=[], now=SAFE_NOW, max_plan_age_minutes=True)

    with pytest.raises(ValueError, match="max_plan_age_minutes must be >= 0"):
        s2i.check_interlocks({}, {}, active_events=[], now=SAFE_NOW, max_plan_age_minutes=-1)


# --- #65 & #52: Mandatory fail-closed snapshot & effective 25% FD floor -----------

def test_window_block_fails_closed_when_snapshot_omitted_or_invalid():
    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    plan = fresh_plan("pass1_dry_run_typical")
    cs = s2.build_change_set(plan, snapshot)

    res_none = s2i.check_interlocks(plan, cs, active_events=[], now=SAFE_NOW, snapshot=None)
    assert res_none.allowed is False
    assert res_none.checks["window_block"] is False
    assert any("no snapshot supplied" in r for r in res_none.reasons)

    res_fail = s2i.check_interlocks(plan, cs, active_events=[], now=SAFE_NOW, snapshot={"success": False})
    assert res_fail.allowed is False
    assert res_fail.checks["window_block"] is False
    assert any("snapshot" in r.lower() for r in res_fail.reasons)

    res_bad_type = s2i.check_interlocks(
        plan, cs, active_events=[], now=SAFE_NOW, snapshot="not-a-mapping"  # type: ignore[arg-type]
    )
    assert res_bad_type.allowed is False
    assert res_bad_type.checks["window_block"] is False
    assert any("snapshot" in r.lower() for r in res_bad_type.reasons)


def test_forced_discharge_floor_checks_effective_device_limit_when_limit_not_in_entries():
    """#52: FUNC_FORCED_DISCHG_EN=True without HOLD_FORCED_DISCHG_SOC_LIMIT write checks snapshot."""
    base_snap = load_fixture("wmanage_remote_read_0_127.json")
    plan = fresh_plan("pass2_execute")
    plan["exportable_surplus_kwh"] = 2.0
    plan["forced_discharge_reserve_soc"] = 30.0
    # Allowlist permits enabling FD without writing HOLD_FORCED_DISCHG_SOC_LIMIT.
    plan["allowlist"] = ["forced_discharge_enable", "forced_discharge_window"]
    cs_enable_only = {
        "dry_run": True,
        "mode": "PASS_2_EVENING",
        "operating_day": plan["operating_day"],
        "changes": [
            {
                "param": "FUNC_FORCED_DISCHG_EN",
                "current_value": False,
                "target_value": True,
                "category": "forced_discharge_enable",
                "changed": True,
            }
        ],
        "unchanged": [],
    }

    # 1. Snapshot has HOLD_FORCED_DISCHG_SOC_LIMIT=10 (< 25%) -> refused even though plan reserve is 30%.
    snap_low = copy.deepcopy(base_snap)
    snap_low["FUNC_FORCED_DISCHG_EN"] = False
    snap_low["HOLD_FORCED_DISCHG_SOC_LIMIT"] = 10
    res_low = s2i.check_interlocks(plan, cs_enable_only, active_events=[], now=SAFE_NOW, snapshot=snap_low)
    assert res_low.allowed is False
    assert res_low.checks["forced_discharge_floor"] is False
    assert any("HOLD_FORCED_DISCHG_SOC_LIMIT" in r and "25%" in r for r in res_low.reasons)

    # 2. Snapshot omits HOLD_FORCED_DISCHG_SOC_LIMIT (only has EOD=10) -> fail closed.
    snap_missing = copy.deepcopy(snap_low)
    snap_missing.pop("HOLD_FORCED_DISCHG_SOC_LIMIT")
    assert snap_missing["HOLD_DISCHG_CUT_OFF_SOC_EOD"] == 10
    res_missing = s2i.check_interlocks(plan, cs_enable_only, active_events=[], now=SAFE_NOW, snapshot=snap_missing)
    assert res_missing.allowed is False
    assert res_missing.checks["forced_discharge_floor"] is False
    assert any("HOLD_FORCED_DISCHG_SOC_LIMIT" in r for r in res_missing.reasons)

    # 3. Snapshot has HOLD_FORCED_DISCHG_SOC_LIMIT=25 -> allowed.
    snap_ok = copy.deepcopy(snap_low)
    snap_ok["HOLD_FORCED_DISCHG_SOC_LIMIT"] = 25
    res_ok = s2i.check_interlocks(plan, cs_enable_only, active_events=[], now=SAFE_NOW, snapshot=snap_ok)
    assert res_ok.allowed is True, res_ok.reasons
    assert res_ok.checks["forced_discharge_floor"] is True

    # 4. Snapshot omitted (None) while enabling FD without limit entry -> both window & floor fail closed.
    res_no_snap = s2i.check_interlocks(plan, cs_enable_only, active_events=[], now=SAFE_NOW, snapshot=None)
    assert res_no_snap.allowed is False
    assert res_no_snap.checks["window_block"] is False
    assert res_no_snap.checks["forced_discharge_floor"] is False


def test_forced_discharge_floor_checks_active_snapshot_fd_and_allows_when_disabled():
    """#52: active snapshot FUNC_FORCED_DISCHG_EN=True requires >=25% unless disabled by entries."""
    base_snap = load_fixture("wmanage_remote_read_0_127.json")
    plan_p1 = fresh_plan("pass1_dry_run_typical")
    cs_p1 = s2.build_change_set(plan_p1, base_snap)

    # Snapshot has FD already active with unsafe 15% limit, and Pass 1 does not disable FD -> refused.
    snap_active_low = copy.deepcopy(base_snap)
    snap_active_low["FUNC_FORCED_DISCHG_EN"] = True
    snap_active_low["HOLD_FORCED_DISCHG_SOC_LIMIT"] = 15
    res_active_low = s2i.check_interlocks(
        plan_p1, cs_p1, active_events=[], now=SAFE_NOW, snapshot=snap_active_low
    )
    assert res_active_low.allowed is False
    assert res_active_low.checks["forced_discharge_floor"] is False

    # When snapshot has FD disabled, low/missing HOLD_FORCED_DISCHG_SOC_LIMIT does not falsely block Pass 1.
    snap_off_low = copy.deepcopy(snap_active_low)
    snap_off_low["FUNC_FORCED_DISCHG_EN"] = False
    res_off_low = s2i.check_interlocks(
        plan_p1, cs_p1, active_events=[], now=SAFE_NOW, snapshot=snap_off_low
    )
    assert res_off_low.allowed is True, res_off_low.reasons

    # When entries explicitly disable FD (FUNC_FORCED_DISCHG_EN=False), snapshot FD=True + 15% is allowed.
    plan_p2_disable = fresh_plan("pass2_execute")
    plan_p2_disable["allowlist"] = ["forced_discharge_enable"]
    plan_p2_disable.pop("forced_discharge_reserve_soc", None)
    cs_disable = {
        "dry_run": True,
        "mode": "PASS_2_EVENING",
        "operating_day": plan_p2_disable["operating_day"],
        "changes": [
            {
                "param": "FUNC_FORCED_DISCHG_EN",
                "current_value": True,
                "target_value": False,
                "category": "forced_discharge_enable",
                "changed": True,
            }
        ],
        "unchanged": [],
    }
    res_disable = s2i.check_interlocks(
        plan_p2_disable, cs_disable, active_events=[], now=SAFE_NOW, snapshot=snap_active_low
    )
    assert res_disable.allowed is True, res_disable.reasons


# --- Wave 5: #64 (Pass 1 02:00 write slot via 02:05 AC-charge start) & #102 ----

def test_pass1_allowed_at_0200_and_0202_while_0205_and_1600_remain_blocked():
    """#64: AC charge starts at 02:05 so Pass 1 writes cleanly at 02:00/02:02 while [02:05,05:00) & [16:00,19:00) block."""
    from luxpower import common as lpc
    from luxpower import planner as _planner

    # Planner Pass 1 emits charge_window start='02:05', end='05:00' (DAY_START_HOUR remains 2).
    assert _planner.AC_CHARGE_START_OFFSET_MINUTES == 5
    assert lpc.DAY_START_HOUR == 2

    # Inverter already configured for 02:05-05:00 (or AC charge disabled): Pass 1 at 02:00 & 02:02 allowed!
    snap_0205 = load_fixture("wmanage_remote_read_0_127.json")
    snap_0205["HOLD_AC_CHARGE_START_HOUR"] = "02"
    snap_0205["HOLD_AC_CHARGE_START_MINUTE"] = "05"

    for when, expected_allowed in (
        (datetime.datetime(2026, 11, 16, 2, 0, tzinfo=LONDON), True),
        (datetime.datetime(2026, 11, 16, 2, 2, tzinfo=LONDON), True),
        (datetime.datetime(2026, 11, 16, 2, 4, tzinfo=LONDON), True),
        (datetime.datetime(2026, 11, 16, 2, 5, tzinfo=LONDON), False),
        (datetime.datetime(2026, 11, 16, 3, 30, tzinfo=LONDON), False),
        (datetime.datetime(2026, 11, 16, 5, 0, tzinfo=LONDON), True),
        (datetime.datetime(2026, 11, 16, 16, 0, tzinfo=LONDON), False),
    ):
        plan = fresh_plan("pass1_dry_run_typical", now=when, age_minutes=1.0)
        plan["charge_window"] = {"start": "02:05", "end": "05:00"}
        cs = s2.build_change_set(plan, snap_0205)
        res = s2i.check_interlocks(plan, cs, active_events=[], now=when, snapshot=snap_0205)
        assert res.allowed is expected_allowed, f"{when}: {res.reasons}"
        assert res.checks["window_block"] is expected_allowed


def test_enforce_interlocks_issues_immutable_approved_changeset_token():
    """#102: enforce_interlocks returns a frozen ApprovedChangeSet token on allowed=True."""
    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    plan = fresh_plan("pass1_dry_run_typical")
    cs = s2.build_change_set(plan, snapshot)

    approved = s2i.enforce_interlocks(plan, cs, active_events=[], now=SAFE_NOW, snapshot=snapshot)
    assert isinstance(approved, s2i.ApprovedChangeSet)
    assert approved.allowed is True
    assert approved.is_valid_token() is True
    assert approved.changes == tuple(cs.changes)
    with pytest.raises(AttributeError):
        approved.changes = ()  # type: ignore[misc]


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf")])
def test_forced_discharge_floor_rejects_non_finite_soc(bad_val):
    """#166: NaN/inf/-inf must never bypass the 25% forced-discharge floor check."""
    base_snap = load_fixture("wmanage_remote_read_0_127.json")
    plan = fresh_plan("pass2_execute")
    plan["exportable_surplus_kwh"] = 2.0
    plan["forced_discharge_reserve_soc"] = bad_val
    cs = s2.build_change_set(fresh_plan("pass2_execute"), base_snap)
    res = s2i.check_interlocks(plan, cs, active_events=[], now=SAFE_NOW, snapshot=base_snap)
    assert res.allowed is False
    assert res.checks["forced_discharge_floor"] is False
    assert any("finite" in r.lower() for r in res.reasons)


def test_cannot_forge_approved_changeset_from_manual_interlock_result_or_crash_unhashable_allowlist():
    """#169: forged InterlockResult(allowed=True) cannot mint ApprovedChangeSet; unhashable allowlist refuses cleanly."""
    snapshot = load_fixture("wmanage_remote_read_0_127.json")
    plan = fresh_plan("pass1_dry_run_typical")
    cs = s2.build_change_set(plan, snapshot)

    forged = s2i.InterlockResult(
        allowed=True, reasons=[], checked_at=SAFE_NOW.isoformat(), operating_day=plan["operating_day"], checks={}
    )
    with pytest.raises(s2i.InterlockError):
        s2i.issue_approved_change_set(cs, forged)

    bad_plan = copy.deepcopy(plan)
    bad_plan["allowlist"] = [{"bad": "dict"}]
    res = s2i.check_interlocks(bad_plan, cs, active_events=[], now=SAFE_NOW, snapshot=snapshot)
    assert res.allowed is False
    assert res.checks["allowlist"] is False

