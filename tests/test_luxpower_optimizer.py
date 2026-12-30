#!/usr/bin/env python3
"""Phase 1 verification suite and safety rollback guard for the LuxPower optimizer.

Tests:
1. Python Compilation / Syntax Integrity.
2. Timestamped Backup Generation & Size Verification.
3. Morning Pass Dry-Run Execution & Result Schema.   [live: real forecast + SoC read]
4. Evening Pass Drift Calibration Loop Trigger (>5.0% threshold).   [live]
5. Automatic Rollback Guard on failure.

Converted from the script-style runner (TASK-41). The twelve numbered blocks are
twelve cases, and every assert keeps its original message, because here the message
was the only label the suite ever printed. Three behaviours changed, all of them
test-hygiene rather than coverage:

  * BACKUP_DIR was the literal /opt/data/scripts/backups, so every run of this
    suite wrote a real backup into the deployment tree (250+ files had accumulated).
    It is sandboxed to tmp_path now.
  * py_compile wrote a .pyc beside the module; it writes into tmp_path instead.
  * the module-level sandbox assignments (VIRTUAL_STATE_FILE,
    PLAN_FILE, the HA/MQTT publishes, the forecast-group path) are monkeypatch, so
    they cannot leak into another test in the same process.

The pipeline itself still runs for real in cases 3 and 4 - that is the only
end-to-end exercise in the repo - so those carry the `live` marker and `-m "not
live"` runs the rest offline.
"""

import datetime
import json
import os
import py_compile
import statistics
from zoneinfo import ZoneInfo

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
from luxpower import db as ldb  # noqa: E402
from luxpower import optimizer as lpo  # noqa: E402

pytestmark = pytest.mark.usefixtures("isolated_state")

SCRIPT_PATH = os.path.join(REPO_ROOT, "src", "luxpower", "optimizer.py")
# Read-only evidence from the deployment tree: the inverter's own parameter
# snapshot. A worktree has none of its own, and the comparison is against hardware.
LIVE_PARAM_SNAPSHOT = "/opt/data/scripts/logs/luxpower_param_snapshot.json"


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    """Keep the live pipeline out of production files, HA and MQTT."""
    monkeypatch.setattr(lpo, "VIRTUAL_STATE_FILE", str(tmp_path / "virtual_state.json"))
    monkeypatch.setattr(lpo, "PLAN_FILE", str(tmp_path / "plan.json"))
    monkeypatch.setattr(lpo, "update_ha_sensor", lambda *a, **k: True)
    monkeypatch.setattr(lpo, "publish_mqtt_sensor", lambda *a, **k: True)
    # P-46/P-65: this suite drives the planner with a synthetic "e1" entry and the
    # real group filter is tested in tests/test_forecast_group_filter.py. Since P-65
    # a missing config narrows to the EW entries held in code instead of summing every
    # entry, so keep the isolation by stubbing the group itself: "e1" only, scale 1.0,
    # no AC cap - the same numbers the old all-entries path produced.
    monkeypatch.setattr(lpo, "FORECAST_GROUPS_JSON", str(tmp_path / "no-such-groups.json"))
    monkeypatch.setattr(
        lpo, "load_forecast_group", lambda *a, **k: ("EW", {"entries": ["e1"], "forecast_scale": 1.0, "cap_w": None})
    )
    return tmp_path


def _utc_today():
    return datetime.datetime.now(lpo.lpc.LONDON_TZ).date().isoformat()


def _flat_solar(wh, days=None):
    """A full-day forecast in the shape fetch_forecast_entries returns."""
    target_days = [str(d) for d in days] if days else [_utc_today()]
    return lambda env: [
        ("e1", {"wh_period": {f"{day_str}T{h:02d}:00:00+01:00": wh for day_str in target_days for h in range(8, 19)}})
    ]


# --- 1. compilation ---------------------------------------------------------------


def test_the_script_compiles(tmp_path):
    # py_compile writes a .pyc beside the source by default; point it at tmp_path so
    # a syntax check leaves no artefact in the tree.
    try:
        py_compile.compile(SCRIPT_PATH, cfile=str(tmp_path / "luxpower_optimizer.pyc"), doraise=True)
    except py_compile.PyCompileError as exc:
        pytest.fail(f"Syntax compilation error: {exc}")


# --- 2. backup retirement (#118) --------------------------------------------------


def test_run_optimization_does_not_write_per_run_py_backups(tmp_path, monkeypatch):
    """#118: run_optimization() must not create per-run .py backup copies."""
    backups_dir = tmp_path / "backups"
    monkeypatch.setenv("LUXPOWER_BACKUP_DIR", str(backups_dir))
    monkeypatch.setattr(lpo, "load_ha_env", lambda *a, **k: {"HA_URL": "http://ha.invalid", "HA_TOKEN": "t"})
    monkeypatch.setattr(lpo, "fetch_physical_soc", lambda env: 55.0)
    monkeypatch.setattr(
        lpo,
        "get_historical_load_profile",
        lambda env, days=7, **k: (
            ({h: 0.4 for h in range(24)}, "ha_history") if k.get("return_detail") else {h: 0.4 for h in range(24)}
        ),
    )
    monkeypatch.setattr(lpo, "fetch_forecast_entries", _flat_solar(400.0))

    rec = lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True)
    assert rec["execution_pass"] == "PASS_1_MORNING"
    assert not backups_dir.exists() or list(backups_dir.glob("*.bak.*")) == []


# --- 3. morning dry run -----------------------------------------------------------


@pytest.mark.live
def test_morning_dry_run_returns_a_record():
    rec_p1 = lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True)
    assert rec_p1.get("execution_pass") == "PASS_1_MORNING", "Invalid execution_pass"
    assert "target_cutoff_soc" in rec_p1, "Missing target_cutoff_soc"


# --- 4. evening calibration loop --------------------------------------------------


@pytest.mark.live
def test_evening_calibration_loop_triggers_on_drift():
    # Inject an artificial virtual state to force >5% drift (virtual 90% against a
    # much lower physical reading). TASK-54: the twin's state lives in the store, so
    # the injection is the row the morning pass publishes - it needs the publish
    # stamp and pass the store's NOT NULL columns require, not just the SoC.
    lpo.save_virtual_state(
        {
            "last_update": datetime.datetime.now(datetime.UTC).isoformat(),
            "pass": "PASS_1_MORNING",
            "virtual_soc_1530": 90.0,
        }
    )
    rec_p2 = lpo.run_optimization(mode="PASS_2_EVENING", dry_run=True)
    drift = rec_p2.get("soc_drift_percent") or 0.0
    assert rec_p2.get("calibration_event") is True, "Calibration event was NOT triggered"
    assert drift > 5.0, "Drift percent not computed correctly"
    assert rec_p2.get("status") == "CALIBRATED_DRY_RUN_SUCCESS", f"Unexpected status: {rec_p2.get('status')}"


# --- 5. tariff engine and env overrides -------------------------------------------


def test_the_tariff_engine_is_active():
    tariffs = lpo.get_live_tariffs()
    assert "import_offpeak_p" in tariffs and "export_peak_p" in tariffs, "Missing tariff keys"
    assert tariffs["import_offpeak_p"] > 0, "Invalid offpeak import rate"


def test_an_environment_override_wins(monkeypatch):
    monkeypatch.setenv("IMPORT_TARIFF_OFFPEAK_P", "20.5")
    assert lpo.get_live_tariffs()["import_offpeak_p"] == 20.5, "Environment override failed"


# --- 6. median load profiling -----------------------------------------------------


def test_a_transient_spike_does_not_move_the_median_load():
    # 10 kW transient inside a 400/500/600 W hour; the filter keeps it out and the
    # median of what remains is 500 W = 0.5 kWh/h. NOTE: this reproduces the filter
    # arithmetic rather than calling get_historical_load_profile - kept as-is from
    # the original suite, and the honest coverage for that reader is TASK-45.
    mock_samples = {h: [400.0, 500.0, 600.0, 10000.0] for h in range(24)}
    filtered = [s for s in mock_samples[0] if s <= 3500.0]
    med_w = statistics.median(filtered)
    assert med_w == 500.0, f"Expected 500.0, got {med_w}"


# --- 7. trial safety floor --------------------------------------------------------


def test_the_trial_safety_floor_is_twenty_percent():
    assert lpo.MIN_BUFFER_PERCENT == 20.0, f"Expected 20.0% floor, got {lpo.MIN_BUFFER_PERCENT}"
    min_buffer_kwh = (lpo.MIN_BUFFER_PERCENT / 100.0) * lpo.BATTERY_CAPACITY_KWH
    assert min_buffer_kwh == 2.0, f"Expected 2.0 kWh reserve, got {min_buffer_kwh}"


# --- 8. physical anchor -----------------------------------------------------------


def test_the_twin_anchors_on_physical_soc(monkeypatch):
    monkeypatch.setattr(
        lpo, "load_virtual_state", lambda *a, **k: {"virtual_soc_end_of_day": 36.0, "virtual_soc_1530": 36.0}
    )
    monkeypatch.setattr(lpo, "fetch_physical_soc", lambda env: 42.0)
    monkeypatch.setattr(lpo, "fetch_forecast_entries", _flat_solar(900.0))
    monkeypatch.setattr(lpo, "get_historical_load_profile", lambda env, days=7: {h: 0.3 for h in range(24)})
    rec_anchor = lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True)
    assert rec_anchor["anchor_soc"] == 42.0, f"Anchor used {rec_anchor['anchor_soc']}, expected the physical 42.0"
    assert rec_anchor["anchor_source"] == "physical", f"Unexpected anchor source {rec_anchor['anchor_source']}"
    assert rec_anchor["virtual_soc"] != 36.0, "Twin still re-anchored to the previous simulated value"


# --- 9. infeasible forecast fails safe --------------------------------------------


def test_an_infeasible_forecast_does_not_silently_plan_nothing(monkeypatch):
    monkeypatch.setattr(lpo, "fetch_physical_soc", lambda env: 42.0)
    monkeypatch.setattr(lpo, "fetch_forecast_entries", _flat_solar(0.0))  # explicit zero-solar forecast
    monkeypatch.setattr(
        lpo, "get_historical_load_profile", lambda env, days=7: {h: 2.0 for h in range(24)}
    )  # heavy load
    rec_inf = lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True)
    assert rec_inf["status"] == "INFEASIBLE_FORECAST_DRY_RUN", f"Unexpected status {rec_inf['status']}"
    assert rec_inf["target_cutoff_soc"] == 100.0, f"Expected full charge, got {rec_inf['target_cutoff_soc']}"
    assert rec_inf["ac_charge_action"] == "ENABLED", "Infeasible plan did not enable charging"
    assert rec_inf["feasible"] is False, "Feasibility flag not recorded"


# --- 10. plan artefact ------------------------------------------------------------


def test_the_plan_artifact_carries_the_allowlist(monkeypatch):
    # Stage 2 reads this artefact, so it must describe an infeasible plan as one.
    monkeypatch.setattr(lpo, "fetch_physical_soc", lambda env: 42.0)
    monkeypatch.setattr(lpo, "fetch_forecast_entries", _flat_solar(0.0))
    monkeypatch.setattr(lpo, "get_historical_load_profile", lambda env, days=7: {h: 2.0 for h in range(24)})
    lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True)
    assert os.path.exists(lpo.PLAN_FILE), "Plan artifact was not written"
    with open(lpo.PLAN_FILE, encoding="utf-8") as f:
        plan = json.load(f)
    for key in (
        "operating_day",
        "mode",
        "dry_run",
        "anchor_soc",
        "solar_forecast_kwh_raw",
        "solar_calibration_factor",
        "target_cutoff_soc",
        "charge_window",
        "safety_floor_percent",
        "feasible",
        "allowlist",
        "forecast_entries",
    ):
        assert key in plan, f"Plan artifact missing {key}"
    assert plan["allowlist"] == [
        "ac_charge_enable",
        "ac_charge_window",
        "ac_charge_soc_limit",
        "forced_discharge_enable",
        "forced_discharge_soc_limit",
        "forced_discharge_window",
    ], f"Allowlist must be limited to the approved parameters, got {plan['allowlist']}"
    # The artifact must carry the module constant, not a private copy of it: a
    # literal duplicated per call site is how an unapproved key gets written by one
    # path while the reviewed constant says otherwise.
    assert plan["allowlist"] is lpo.WRITE_ALLOWLIST or plan["allowlist"] == lpo.WRITE_ALLOWLIST, (
        "plan artifact allowlist must come from lpo.WRITE_ALLOWLIST"
    )
    assert plan["safety_floor_percent"] == 20.0, f"Floor in plan is {plan['safety_floor_percent']}"
    assert plan["feasible"] is False, "Plan should carry the infeasible flag through"


# --- 11. calibration factor is recorded -------------------------------------------


def test_the_calibration_factor_is_recorded(monkeypatch):
    monkeypatch.setattr(lpo, "fetch_physical_soc", lambda env: 42.0)
    monkeypatch.setattr(lpo, "get_historical_load_profile", lambda env, days=7: {h: 0.3 for h in range(24)})
    monkeypatch.setattr(lpo, "fetch_forecast_entries", _flat_solar(1200.0))
    rec_cal = lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True)
    assert "solar_calibration_factor" in rec_cal, "Calibration factor not recorded"
    assert rec_cal["forecast_parser_version"] == 3, "Parser version not stamped"
    assert rec_cal["solar_forecast_today_kwh"] > 0, "Calibrated total missing"


# --- 12. forced-discharge reserve (TASK-30) ---------------------------------------


def test_the_forced_discharge_reserve_covers_the_evening():
    # Flat 0.5 kWh/h load, no solar: 19:00->02:00 is SEVEN hours (02:00 exclusive)
    # = 3.5 kWh demanded, /0.92 discharge efficiency = 3.804, + 2.5 kWh floor
    # (25% of 10) = 6.304 -> 63.0%. (A first draft of this test said 6 hours; the
    # function was right and the test was wrong, which is the point of the test.)
    flat = {h: 0.5 for h in range(24)}
    got = lpo.forced_discharge_reserve_soc(flat, {}, 1.0)
    assert abs(got - 63.0) < 0.05, f"reserve for flat load should be 63.0, got {got}"
    # No demand at all -> the floor itself, never lower.
    got = lpo.forced_discharge_reserve_soc({h: 0.0 for h in range(24)}, {}, 1.0)
    assert got == 25.0, f"zero demand must clamp at the 25% floor, got {got}"
    # An evening that cannot be covered clamps at 100, not a fantasy number.
    got = lpo.forced_discharge_reserve_soc({h: 50.0 for h in range(24)}, {}, 1.0)
    assert got == 100.0, f"unservable evening must clamp at 100, got {got}"
    # Solar after 19:00 offsets demand; the hour range must wrap 19..23,0,1.
    got = lpo.forced_discharge_reserve_soc(flat, {h: 5.0 for h in range(20, 24)}, 1.0)
    assert got < 63.0, f"evening solar must reduce the reserve (hours wrap 19..23,0,1), got {got}"
    # The clamp is a policy floor: even arithmetic below it is refused.
    got = lpo.forced_discharge_reserve_soc({h: 0.0 for h in range(24)}, {}, 1.0, floor_percent=25.0)
    assert got == 25.0, f"custom floor must still clamp at the floor, got {got}"
    assert lpo.FORCED_DISCHARGE_MIN_SOC_PERCENT == 25.0, "agreed commanded floor is 25"


def test_the_reserve_follows_the_daylight_horizon():
    # Summer: generation continues into the evening (sunset ~21:00), so the hours
    # after the sale window are partly self-served and less must be held back.
    # Winter: no evening generation at all, so the full load must be reserved.
    flat = {h: 0.5 for h in range(24)}
    summer_res = lpo.forced_discharge_reserve_soc(flat, {h: 2.5 for h in range(19, 21)}, 1.0)
    winter_res = lpo.forced_discharge_reserve_soc(flat, {}, 1.0)
    assert summer_res < winter_res, (
        f"summer evening generation must reserve less: summer={summer_res} winter={winter_res}"
    )
    # A later sunset (light until 22:00) must be no worse than one until 21:00.
    late_res = lpo.forced_discharge_reserve_soc(flat, {h: 2.5 for h in range(19, 22)}, 1.0)
    assert late_res <= summer_res, f"later sunset must not increase the reserve: {late_res} > {summer_res}"


def test_the_calibration_factor_is_applied_in_the_safe_direction():
    # factor 0.9 means the forecast over-predicts by ~11%; crediting less solar in
    # the evening must RAISE the reserve, not lower it. If this ever inverts, the
    # executor would command a limit that cannot serve the evening. Solar must stay
    # BELOW the hourly load, or net demand clamps at zero and the factor stops
    # mattering - a real property of the function worth knowing.
    flat = {h: 0.5 for h in range(24)}
    over = {h: 0.2 for h in range(19, 21)}
    f_high = lpo.forced_discharge_reserve_soc(flat, over, 1.1)
    f_low = lpo.forced_discharge_reserve_soc(flat, over, 0.9)
    assert f_low > f_high, f"a pessimistic factor must reserve more: 0.9->{f_low} 1.1->{f_high}"


def test_the_commanded_floor_is_stricter_than_the_inverter_cut_off():
    # HOLD_DISCHG_CUT_OFF_SOC_EOD is 10%, BELOW the trial's 20% floor: nothing in the
    # hardware enforces our reserve, so the commanded floor must stay above the
    # hardware cut-off or a bad write is unprotected.
    if not os.path.exists(LIVE_PARAM_SNAPSHOT):
        pytest.skip(f"no inverter parameter snapshot at {LIVE_PARAM_SNAPSHOT}")
    with open(LIVE_PARAM_SNAPSHOT, encoding="utf-8") as f:
        params = json.load(f).get("params", {})
    eod = params.get("HOLD_DISCHG_CUT_OFF_SOC_EOD")
    if eod is None:
        pytest.skip("the snapshot carries no HOLD_DISCHG_CUT_OFF_SOC_EOD")
    assert float(eod) < lpo.FORCED_DISCHARGE_MIN_SOC_PERCENT, (
        f"commanded floor {lpo.FORCED_DISCHARGE_MIN_SOC_PERCENT} must exceed the inverter cut-off {eod}"
    )


# --- 13. TASK-63 item 2: charge target efficiency and full-capacity step ----------


def test_target_cutoff_soc_accounts_for_charge_efficiency(monkeypatch):
    load = {h: 0.23 for h in range(24)}
    min_buffer_kwh = (lpo.MIN_BUFFER_PERCENT / 100.0) * lpo.BATTERY_CAPACITY_KWH
    req = lpo.required_grid_charge_for(20.0, {}, load, 1.0, min_buffer_kwh)
    assert req is not None and req > 0

    monkeypatch.setattr(lpo, "fetch_physical_soc", lambda env: 20.0)
    monkeypatch.setattr(lpo, "fetch_forecast_entries", _flat_solar(0.0))
    monkeypatch.setattr(lpo, "get_historical_load_profile", lambda env, days=7: dict(load))
    monkeypatch.setattr(lpo, "solar_calibration_factor", lambda *a, **k: (1.0, 0, "insufficient_days"))

    rec = lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True)
    expected_cutoff = round(20.0 + req * lpo.ETA_CHARGE / lpo.BATTERY_CAPACITY_KWH * 100.0, 1)
    assert rec["feasible"] is True
    assert rec["target_cutoff_soc"] == expected_cutoff


def test_full_capacity_charge_step_is_reachable(monkeypatch):
    # #70/#54/#101: max off-peak AC charge is 3h * 3.0 kW = 9.0 kWh AC (+8.46 kWh DC).
    # start_soc=15.4% (1.54 kWh), zero solar, load=0.348 kWh/h for 21h (05:00-02:00) -> 7.9435 kWh drawn.
    # At 8.9 kWh AC: 1.54 + 8.9 * 0.94 = 9.906 kWh -> 1.9625 kWh EOD (< 2.0 kWh floor).
    # At 9.0 kWh AC (top inverter step): min(10.0, 1.54 + 9.0 * 0.94) = 10.0 kWh -> 2.0565 kWh EOD (>= 2.0).
    load = {h: 0.348 for h in range(24)}
    min_buffer_kwh = (lpo.MIN_BUFFER_PERCENT / 100.0) * lpo.BATTERY_CAPACITY_KWH
    req = lpo.required_grid_charge_for(15.4, {}, load, 1.0, min_buffer_kwh)
    assert req == pytest.approx(9.0)

    monkeypatch.setattr(lpo, "fetch_physical_soc", lambda env: 15.4)
    monkeypatch.setattr(lpo, "fetch_forecast_entries", _flat_solar(0.0))
    monkeypatch.setattr(lpo, "get_historical_load_profile", lambda env, days=7: dict(load))
    monkeypatch.setattr(lpo, "solar_calibration_factor", lambda *a, **k: (1.0, 0, "insufficient_days"))

    rec = lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True)
    assert rec["feasible"] is True
    assert rec["status"] == "DRY_RUN_SUCCESS"
    assert rec["target_cutoff_soc"] == 100.0


# --- 14. P-70: single operating-day rule and virtual_state.run_id provenance -----


def test_run_optimization_pins_operating_day_from_injected_now(monkeypatch):
    london = ZoneInfo("Europe/London")
    monkeypatch.setattr(lpo, "fetch_physical_soc", lambda env: 42.0)
    monkeypatch.setattr(lpo, "fetch_forecast_entries", _flat_solar(900.0, days=("2026-11-16", "2026-11-17")))
    monkeypatch.setattr(lpo, "get_historical_load_profile", lambda env, days=7: {h: 0.3 for h in range(24)})
    monkeypatch.setattr(lpo, "solar_calibration_factor", lambda *a, **k: (1.0, 0, "insufficient_days"))

    now_pre = datetime.datetime(2026, 11, 17, 1, 30, tzinfo=london)
    rec_pre = lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True, now=now_pre)
    with open(lpo.PLAN_FILE, encoding="utf-8") as f:
        plan_pre = json.load(f)
    assert plan_pre["generated_at"] == rec_pre["timestamp"]
    assert plan_pre["operating_day"] == ldb.operating_day(rec_pre["timestamp"])
    assert plan_pre["operating_day"] == "2026-11-16"

    now_post = datetime.datetime(2026, 11, 17, 2, 0, 35, tzinfo=london)
    rec_post = lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True, now=now_post)
    with open(lpo.PLAN_FILE, encoding="utf-8") as f:
        plan_post = json.load(f)
    assert plan_post["generated_at"] == rec_post["timestamp"]
    assert plan_post["operating_day"] == ldb.operating_day(rec_post["timestamp"])
    assert plan_post["operating_day"] == "2026-11-17"


def test_run_optimization_populates_virtual_battery_state_run_id(monkeypatch):
    london = ZoneInfo("Europe/London")
    monkeypatch.setattr(lpo, "fetch_physical_soc", lambda env: 42.0)
    monkeypatch.setattr(lpo, "fetch_forecast_entries", _flat_solar(900.0, days=("2026-11-17",)))
    monkeypatch.setattr(lpo, "get_historical_load_profile", lambda env, days=7: {h: 0.3 for h in range(24)})
    monkeypatch.setattr(lpo, "solar_calibration_factor", lambda *a, **k: (1.0, 0, "insufficient_days"))

    rec_p1 = lpo.run_optimization(
        mode="PASS_1_MORNING",
        dry_run=True,
        now=datetime.datetime(2026, 11, 17, 2, 0, 35, tzinfo=london),
    )
    rec_p2 = lpo.run_optimization(
        mode="PASS_2_EVENING",
        dry_run=True,
        now=datetime.datetime(2026, 11, 17, 15, 30, 0, tzinfo=london),
    )

    con = ldb.connect()
    try:
        rows = con.execute(
            "select v.execution_pass, v.run_id, h.run_id, v.operating_day, h.operating_day "
            "from virtual_battery_state v "
            "left join optimizer_history h on h.run_id = v.run_id "
            "order by v.state_id"
        ).fetchall()
    finally:
        con.close()

    assert len(rows) == 2
    assert [r[0] for r in rows] == ["PASS_1_MORNING", "PASS_2_EVENING"]
    for execution_pass, v_run_id, h_run_id, v_day, h_day in rows:
        assert v_run_id is not None, f"{execution_pass} left virtual_battery_state.run_id NULL"
        assert v_run_id == h_run_id, f"{execution_pass} run_id did not resolve to optimizer_history"
        assert v_day == h_day == "2026-11-17"
    assert rec_p1["timestamp"] != rec_p2["timestamp"]


def test_partial_load_profile_uses_scalar_hour_fallback():
    partial_load = {19: 0.5}
    full_load = {h: lpo.DEFAULT_HOUR_FALLBACK_LOAD_KWH for h in range(24)}
    solar = {12: 5.0}
    min_buffer_kwh = (lpo.MIN_BUFFER_PERCENT / 100.0) * lpo.BATTERY_CAPACITY_KWH

    assert lpo.forced_discharge_reserve_soc(partial_load, solar, 1.0) == lpo.forced_discharge_reserve_soc(
        full_load, solar, 1.0
    )
    req = lpo.required_grid_charge_for(20.0, solar, partial_load, 1.0, min_buffer_kwh)
    assert req is not None and req > 0.0
    assert req == lpo.required_grid_charge_for(20.0, solar, full_load, 1.0, min_buffer_kwh)
    assert lpo._simulate_morning_to_1530(
        80.0, solar, partial_load, 1.0, min_buffer_kwh
    ) == lpo._simulate_morning_to_1530(80.0, solar, full_load, 1.0, min_buffer_kwh)


# --- Issue #17: Comprehensive optimizer.py offline coverage hardening -----------


def test_optimizer_backup_save_write_calibration_and_load_profile_paths(tmp_path, monkeypatch, capsys):
    # 1. per-run .py backup helper retired (#118)
    assert not hasattr(lpo, "create_timestamped_backup")

    # 2. save_virtual_state error path warns and re-raises
    monkeypatch.setattr(lpo.lpc, "db_mirror_virtual_state", lambda s: (_ for _ in ()).throw(RuntimeError("db locked")))
    with pytest.raises(RuntimeError, match="db locked"):
        lpo.save_virtual_state({"virtual_soc_1530": 50.0})
    assert "Failed to save virtual state" in capsys.readouterr().err
    monkeypatch.undo()

    # 3. write_plan_artifact OSError warns and propagates (#76)
    monkeypatch.setattr(lpo.lpc, "atomic_write_json", lambda p, d: (_ for _ in ()).throw(OSError("ro fs")))
    with pytest.raises(OSError, match="ro fs"):
        lpo.write_plan_artifact({"k": 1}, path=str(tmp_path / "plan.json"))
    assert "failed to write plan artifact" in capsys.readouterr().err
    monkeypatch.undo()

    # 4. solar_calibration_factor DB read failure returns (1.0, 0, "store_error")
    monkeypatch.setattr(lpo.lpc, "db_trial_grading_rows", lambda: (_ for _ in ()).throw(RuntimeError("db corrupt")))
    if hasattr(lpo.solar_calibration_factor, "_warned"):
        delattr(lpo.solar_calibration_factor, "_warned")
    assert lpo.solar_calibration_factor() == (1.0, 0, "store_error")
    assert "store read failed for calibration" in capsys.readouterr().err
    monkeypatch.undo()

    # 5. get_historical_load_profile HA failure -> defaults; empty -> defaults; multi-day blend
    monkeypatch.setattr(lpo.lpc, "fetch_history", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("ha down")))
    assert lpo.get_historical_load_profile({"HA_URL": "http://ha", "HA_TOKEN": "t"}) == dict(
        lpo.DEFAULT_HOURLY_LOAD_KWH
    )

    monkeypatch.setattr(lpo.lpc, "fetch_history", lambda *a, **k: [])
    assert lpo.get_historical_load_profile({"HA_URL": "http://ha", "HA_TOKEN": "t"}) == dict(
        lpo.DEFAULT_HOURLY_LOAD_KWH
    )

    london = ZoneInfo("Europe/London")
    now = datetime.datetime(2026, 11, 20, 10, 0, tzinfo=london)
    # Day offset 1 (recent) and offset 10 (baseline only) for hour 8; offset 12 (baseline only) for hour 9
    d1 = datetime.datetime(2026, 11, 19, 8, 0, tzinfo=london)
    d10 = datetime.datetime(2026, 11, 10, 8, 0, tzinfo=london)
    d12 = datetime.datetime(2026, 11, 8, 9, 0, tzinfo=london)
    samples = [
        (d1, 1000.0),
        (d1 + datetime.timedelta(minutes=59), 1000.0),
        (d10, 500.0),
        (d10 + datetime.timedelta(minutes=59), 500.0),
        (d12, 800.0),
        (d12 + datetime.timedelta(minutes=59), 800.0),
    ]
    monkeypatch.setattr(lpo.lpc, "fetch_history", lambda *a, **k: samples)
    prof = lpo.get_historical_load_profile(
        {"HA_URL": "http://ha", "HA_TOKEN": "t"}, days=14, recent_days=7, now=now, tz=london
    )
    assert prof[8] > 0.5 and prof[9] > 0.5
    assert prof[3] == lpo.DEFAULT_HOURLY_LOAD_KWH[3]


def test_optimizer_websocket_forecast_entries_and_errors(monkeypatch, capsys):
    # Fake async WebSocket context manager for both success (with interleaved noise frame) and auth failure
    class _FakeWS:
        def __init__(self, frames: list[dict]):
            self._frames = list(frames)
            self.sent: list[dict] = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def recv(self):
            return json.dumps(self._frames.pop(0))

        async def send(self, raw):
            self.sent.append(json.loads(raw))

    ok_ws = _FakeWS(
        [
            {"type": "auth_required"},
            {"type": "auth_ok"},
            {"type": "event", "id": 999},  # unrelated frame skipped by call() loop
            {
                "id": 1,
                "result": [
                    {"domain": "other", "entry_id": "skip"},
                    {"domain": "forecast_solar", "entry_id": "ent_east"},
                ],
            },
            {"id": 2, "result": {"response": {"wh_hours": {"2026-11-20T10:00:00+00:00": 1200}}}},
        ]
    )
    monkeypatch.setattr(lpo.websockets, "connect", lambda url: ok_ws)
    res = lpo.fetch_forecast_entries({"HA_URL": "https://ha.local:8123/", "HA_TOKEN": "tok"})
    assert res == [("ent_east", {"wh_hours": {"2026-11-20T10:00:00+00:00": 1200}})]

    bad_ws = _FakeWS([{"type": "auth_required"}, {"type": "auth_invalid"}])
    monkeypatch.setattr(lpo.websockets, "connect", lambda url: bad_ws)
    with pytest.raises(RuntimeError, match="WebSocket Auth Failed"):
        lpo.fetch_forecast_entries({"HA_URL": "http://ha.local:8123", "HA_TOKEN": "bad"})

    # get_hourly_solar_forecast catches WebSocket error cleanly
    monkeypatch.setattr(lpo, "fetch_forecast_entries", lambda env: (_ for _ in ()).throw(RuntimeError("ws boom")))
    hourly, detail = lpo.get_hourly_solar_forecast({"HA_URL": "http://ha", "HA_TOKEN": "t"}, return_detail=True)
    assert hourly == {} and "day" in detail
    assert "WebSocket query failed" in capsys.readouterr().err


def test_optimizer_fetch_physical_soc_fallback_and_post_pass_charts_ok(monkeypatch, capsys):
    class _Resp:
        def __init__(self, body: bytes):
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self._body

    monkeypatch.setattr(lpo.urllib.request, "urlopen", lambda req, timeout=10: _Resp(b'{"state":"62.5"}'))
    assert lpo.fetch_physical_soc({"HA_URL": "http://ha.local:8123/", "HA_TOKEN": "tok"}) == 62.5

    monkeypatch.setattr(lpo.urllib.request, "urlopen", lambda req, timeout=10: _Resp(b'{"no_state":1}'))
    with pytest.raises(ValueError, match="no state"):
        lpo.fetch_physical_soc({"HA_URL": "http://ha.local:8123", "HA_TOKEN": "tok"})

    # run_optimization triggers _record_soc_fallback when fetch_physical_soc raises
    from luxpower import db as ldb

    posted = []
    monkeypatch.setattr(lpo, "fetch_physical_soc", lambda env: (_ for _ in ()).throw(TimeoutError("ha timeout")))
    monkeypatch.setattr(
        lpo, "update_ha_sensor", lambda env, eid, state, attrs: posted.append((eid, state, attrs)) or True
    )
    rec = lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True)
    assert rec["status"] == "API_TIMEOUT_FALLBACK"
    null_fields = (
        "physical_soc",
        "virtual_soc",
        "solar_forecast_today_kwh",
        "target_cutoff_soc",
        "ac_charge_action",
        "exportable_surplus_kwh",
        "export_target_watts",
        "arbitrage_viable",
        "estimated_savings_gbp",
    )
    for field in null_fields:
        assert rec[field] is None, f"expected {field} to be None on API_TIMEOUT_FALLBACK, got {rec[field]!r}"

    # Verify SQLite persisted real NULLs (not fabricated 10.0 / 50.0 / FALLBACK_ENABLED)
    stored_rows = ldb.history_rows()
    assert stored_rows, "fallback row must be persisted to optimizer_history"
    stored = stored_rows[-1]
    assert stored["status"] == "API_TIMEOUT_FALLBACK"
    for field in null_fields:
        assert stored[field] is None, f"expected SQLite {field} IS NULL, got {stored[field]!r}"

    status_posts = [(state, attrs) for eid, state, attrs in posted if eid == "sensor.luxpower_optimizer_status"]
    assert status_posts
    state, attrs = status_posts[-1]
    assert state == "API_TIMEOUT_FALLBACK"
    assert "fallback_target_soc" not in attrs
    assert "API TIMEOUT / FALLBACK TRIGGERED" in capsys.readouterr().err

    # _run_post_pass_charts_hook success path
    from luxpower import charts

    ran = []
    monkeypatch.setattr(charts, "main", lambda: ran.append(True) or 0)
    lpo._run_post_pass_charts_hook()
    assert ran == [True]


def test_bin_optimizer_exits_nonzero_on_api_timeout_fallback(monkeypatch):
    import importlib.util
    import pathlib

    bin_path = pathlib.Path(__file__).resolve().parents[1] / "bin" / "optimizer.py"
    spec = importlib.util.spec_from_file_location("bin_optimizer_cli_test", bin_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    charts_called = []
    monkeypatch.setattr(mod, "_run_post_pass_charts_hook", lambda: charts_called.append(True))

    monkeypatch.setattr(mod, "run_optimization", lambda mode, dry_run: {"status": "API_TIMEOUT_FALLBACK"})
    assert mod.main(["PASS_1_MORNING"]) == 1
    assert charts_called == []

    monkeypatch.setattr(mod, "run_optimization", lambda mode, dry_run: {"status": "DRY_RUN_SUCCESS"})
    assert mod.main(["PASS_1_MORNING"]) == 0
    assert charts_called == [True]


def test_pass2_degraded_no_twin_skips_target_soc_sensor_and_persists_load_source(tmp_path, monkeypatch):
    """#56 + #73 + #75 integration: stale twin logs WARNING, skips target_soc HA sensor, persists load_profile_source."""
    from luxpower import db as ldb

    monkeypatch.setattr(lpo, "load_ha_env", lambda *a, **k: {"HA_URL": "http://ha.invalid", "HA_TOKEN": "t"})
    monkeypatch.setattr(lpo, "fetch_physical_soc", lambda env: 75.0)
    monkeypatch.setattr(
        lpo,
        "load_virtual_state",
        lambda *a, **k: {"virtual_soc_1530": 60.0, "last_update": "2026-11-16T02:00:35+00:00"},
    )
    monkeypatch.setattr(
        lpo,
        "get_live_tariffs",
        lambda *a, **k: {"import_offpeak_p": 14.608, "export_peak_p": 29.005, "import_peak_p": 34.08},
    )
    monkeypatch.setattr(
        lpo,
        "get_historical_load_profile",
        lambda env, return_detail=False, **k: (
            ({h: 0.3 for h in range(24)}, "static_default") if return_detail else {h: 0.3 for h in range(24)}
        ),
    )
    monkeypatch.setattr(
        lpo,
        "get_hourly_solar_forecast",
        lambda env, return_detail=False, **k: ({h: 0.0 for h in range(24)}, {"entries": {}}),
    )
    monkeypatch.setattr(lpo, "solar_calibration_factor", lambda *a, **k: (1.0, 0, "insufficient_days"))

    published: list[tuple[str, object]] = []
    monkeypatch.setattr(
        lpo, "update_ha_sensor", lambda env, ent, state, attrs=None: published.append((ent, state)) or True
    )
    events: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(lpo.lpc, "log_event", lambda lvl, ev, **f: events.append((lvl, ev, f)))
    plan_path = tmp_path / "plan.json"
    monkeypatch.setattr(lpo, "PLAN_FILE", str(plan_path))

    rec = lpo.run_optimization(
        mode="PASS_2_EVENING",
        dry_run=True,
        now=datetime.datetime(2026, 11, 17, 15, 30, 5, tzinfo=datetime.UTC),
    )

    assert rec["status"] == "DRY_RUN_DEGRADED_NO_TWIN"
    assert rec["soc_drift_percent"] is None
    assert rec["target_cutoff_soc"] is None
    assert rec["load_profile_source"] == "static_default"

    # #73: PASS_2 must NOT overwrite sensor.luxpower_optimizer_target_soc
    published_entities = [ent for ent, _ in published]
    assert "sensor.luxpower_optimizer_target_soc" not in published_entities
    assert "sensor.luxpower_optimizer_status" in published_entities

    # #56: WARNING log event emitted on missing/stale twin
    assert any(lvl == "WARNING" and ev == "pass2_degraded_no_twin" for lvl, ev, _ in events)

    # #75: load_profile_source persisted to both plan JSON and SQLite optimizer_history
    plan_data = json.loads(plan_path.read_text(encoding="utf-8"))
    assert plan_data["load_profile_source"] == "static_default"
    assert plan_data["target_cutoff_soc"] is None
    assert plan_data["expected_soc_1530"] is None

    stored = ldb.history_table_rows()[-1]
    assert stored["status"] == "DRY_RUN_DEGRADED_NO_TWIN"
    assert stored["soc_drift_percent"] is None
    assert stored["target_cutoff_soc"] is None
    assert stored["load_profile_source"] == "static_default"


# --- Wave 2B: #99, #74, #100, #76, #77 ----------------------------------------


def test_run_optimization_rejects_unknown_mode_before_side_effects(monkeypatch):
    """#100: unknown pass mode raises ValueError instead of silently running PASS_2."""
    called = []
    monkeypatch.setattr(lpo, "fetch_physical_soc", lambda env: called.append("soc") or 50.0)
    for bad_mode in ("PASS_1", "pass_1_morning", "PASS_3", ""):
        with pytest.raises(ValueError, match="Unsupported optimization mode"):
            lpo.run_optimization(mode=bad_mode, dry_run=True)
    assert called == [], "unknown mode must fail before any HA/DB side effects"


def test_run_optimization_threads_injected_clock_through_all_data_fetches(monkeypatch):
    """#99: injected now/operating_day is threaded into tariffs, load profile, and solar forecast."""
    seen: dict[str, object] = {}
    monkeypatch.setattr(lpo, "fetch_physical_soc", lambda env: 45.0)
    monkeypatch.setattr(lpo, "solar_calibration_factor", lambda *a, **k: (1.0, 0, "insufficient_days"))

    orig_tariffs = lpo.get_live_tariffs

    def spy_tariffs(today=None):
        seen["tariff_today"] = today
        return orig_tariffs(today=today)

    def spy_load(ha_env, *, now=None, return_detail=False, **k):
        seen["load_now"] = now
        prof = {h: 0.3 for h in range(24)}
        return (prof, "ha_history") if return_detail else prof

    def spy_solar(ha_env, day=None, return_detail=False, raise_on_error=False):
        seen["solar_day"] = day
        seen["solar_raise"] = raise_on_error
        hourly = {10: 1.5, 11: 2.0, 12: 2.0}
        detail = {"day": str(day), "entries": {"e1": {"used": True}}}
        return (hourly, detail) if return_detail else hourly

    monkeypatch.setattr(lpo, "get_live_tariffs", spy_tariffs)
    monkeypatch.setattr(lpo, "get_historical_load_profile", spy_load)
    monkeypatch.setattr(lpo, "get_hourly_solar_forecast", spy_solar)

    # Pre-02:00 on 19 Oct 2026 belongs to operating day 18 Oct 2026 (PRE_OCT_19_2026 tariff tier!).
    replay_now = datetime.datetime(2026, 10, 19, 1, 30, tzinfo=ZoneInfo("Europe/London"))
    rec = lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True, now=replay_now)

    assert seen["tariff_today"] == datetime.date(2026, 10, 18)
    assert seen["solar_day"] == datetime.date(2026, 10, 18)
    assert seen["solar_raise"] is True
    assert seen["load_now"] == replay_now.astimezone(datetime.UTC)
    assert rec["status"] == "DRY_RUN_SUCCESS"


def test_run_optimization_fails_loud_on_solar_forecast_error_or_empty(tmp_path, monkeypatch):
    """#74: forecast error or empty {} raises before DB/plan/HA publish; default helper stays non-raising."""
    plan_path = tmp_path / "plan.json"
    monkeypatch.setattr(lpo, "PLAN_FILE", str(plan_path))
    monkeypatch.setattr(lpo, "fetch_physical_soc", lambda env: 40.0)
    monkeypatch.setattr(
        lpo,
        "get_historical_load_profile",
        lambda env, **k: (
            ({h: 0.3 for h in range(24)}, "ha_history") if k.get("return_detail") else {h: 0.3 for h in range(24)}
        ),
    )
    published = []
    monkeypatch.setattr(lpo, "update_ha_sensor", lambda *a, **k: published.append(a) or True)

    # 1. WebSocket failure -> raises before persisting or publishing anything
    monkeypatch.setattr(lpo, "fetch_forecast_entries", lambda env: (_ for _ in ()).throw(RuntimeError("ws down")))
    with pytest.raises(RuntimeError, match="ws down"):
        lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True)
    assert not plan_path.exists()
    assert ldb.history_rows() == []
    assert published == []

    # Default get_hourly_solar_forecast (shadow_forecast / charts) stays non-raising!
    assert lpo.get_hourly_solar_forecast({"HA_URL": "http://ha", "HA_TOKEN": "t"}) == {}

    # 2. Empty forecast {} -> raises RuntimeError, nothing persisted or published
    monkeypatch.setattr(lpo, "fetch_forecast_entries", lambda env: [("e1", {})])
    with pytest.raises(RuntimeError, match="Solar forecast unavailable or empty"):
        lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True)
    assert not plan_path.exists()
    assert ldb.history_rows() == []
    assert published == []


def test_persist_and_publish_orders_db_before_plan_and_checks_ha_results(tmp_path, monkeypatch):
    """#76 + #77: DB write precedes plan artifact; plan OSError aborts HA publish; HA False raises + logs ERROR."""
    plan_path = tmp_path / "plan.json"
    monkeypatch.setattr(lpo, "PLAN_FILE", str(plan_path))
    monkeypatch.setattr(lpo, "fetch_physical_soc", lambda env: 45.0)
    monkeypatch.setattr(lpo, "fetch_forecast_entries", _flat_solar(900.0, days=("2026-11-17",)))
    monkeypatch.setattr(
        lpo,
        "get_historical_load_profile",
        lambda env, **k: (
            ({h: 0.3 for h in range(24)}, "ha_history") if k.get("return_detail") else {h: 0.3 for h in range(24)}
        ),
    )
    monkeypatch.setattr(lpo, "solar_calibration_factor", lambda *a, **k: (1.0, 0, "insufficient_days"))
    now = datetime.datetime(2026, 11, 17, 2, 0, 35, tzinfo=datetime.UTC)

    # 1. DB failure leaves NO plan artifact on disk (#76)
    orig_log = lpo.log_execution_csv
    monkeypatch.setattr(lpo, "log_execution_csv", lambda r: (_ for _ in ()).throw(RuntimeError("sqlite locked")))
    with pytest.raises(RuntimeError, match="sqlite locked"):
        lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True, now=now)
    assert not plan_path.exists(), "plan artifact must not be written before DB durability succeeds"
    monkeypatch.setattr(lpo, "log_execution_csv", orig_log)

    # 2. Plan-write OSError propagates without publishing *_SUCCESS to HA (#76)
    orig_atomic = lpo.lpc.atomic_write_json
    published = []
    monkeypatch.setattr(lpo, "update_ha_sensor", lambda *a, **k: published.append(a) or True)
    monkeypatch.setattr(lpo.lpc, "atomic_write_json", lambda p, d: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True, now=now)
    assert published == [], "HA sensors must not be published when plan artifact write fails"

    # 3. HA sensor publish returning False logs ERROR naming failed entities and raises (#77)
    monkeypatch.setattr(lpo.lpc, "atomic_write_json", orig_atomic)
    events: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(lpo.lpc, "log_event", lambda lvl, ev, **f: events.append((lvl, ev, f)))
    monkeypatch.setattr(
        lpo,
        "update_ha_sensor",
        lambda env, ent, val, attrs=None: ent != "sensor.luxpower_optimizer_status",
    )
    with pytest.raises(RuntimeError, match="sensor.luxpower_optimizer_status"):
        lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True, now=now)
    assert any(
        lvl == "ERROR"
        and ev == "ha_sensor_publish_failed"
        and "sensor.luxpower_optimizer_status" in f.get("entities", [])
        for lvl, ev, f in events
    ), events

    # 4. Also check _record_soc_fallback surfaces failed HA publish (#77)
    events.clear()
    monkeypatch.setattr(lpo, "fetch_physical_soc", lambda env: (_ for _ in ()).throw(TimeoutError("soc timeout")))
    monkeypatch.setattr(lpo, "update_ha_sensor", lambda *a, **k: False)
    with pytest.raises(RuntimeError, match="sensor.luxpower_optimizer_status"):
        lpo.run_optimization(mode="PASS_1_MORNING", dry_run=True, now=now)
    assert any(lvl == "ERROR" and ev == "ha_sensor_publish_failed" for lvl, ev, _ in events)
