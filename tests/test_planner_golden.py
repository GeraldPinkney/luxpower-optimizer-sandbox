#!/usr/bin/env python3
"""Golden-output harness for the planner (read-only, no cron impact).

Purpose: make every refactoring step provably behaviour-preserving. This runs
run_optimization() with all I/O stubbed and captures the *complete* observable
output — the returned record, the plan artifact, the persisted virtual state and
every HA sensor publish — as canonical JSON. The fixture in
tests/fixtures/planner_golden.json is captured from the pre-refactor revision, so
any behaviour change (including rounding, thresholds, key names, key ordering,
or a field silently appearing/disappearing) fails the comparison.

    /opt/data/venvs/luxpower-tests/bin/python -m pytest tests/test_planner_golden.py
    python3 tests/test_planner_golden.py --update   # re-capture the fixture (manual)

Normalised fields: timestamp/generated_at/last_update/code_version vary per run, so their
values are replaced by a placeholder. Everything else is compared exactly.

Converted to pytest (TASK-41). The comparison and the fixture are untouched: the
stubbing harness and the normaliser are the same code, and the seven scenarios are
now seven cases so a failure names the day. One real defect fixed on the way: the
old harness stubbed the planner with plain module assignments (`lpo.x = lambda`),
which outlive the run - under a single pytest process that would have left the
planner stubbed for every later test in the session. Those are monkeypatch now.
"""

import contextlib
import datetime
import io
import json
import os
import sys

import pytest

# Import the code under test from THIS checkout, not from /opt/data/scripts: in a
# git worktree the live tree holds a different revision, and importing it would
# silently verify the wrong code (and make this harness useless for refactors).
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# pytest supplies src/ through `pythonpath = ["src"]` in pyproject.toml; a direct
# `python3 tests/test_planner_golden.py --update` does not, and would otherwise
# fail on `from luxpower import ...` before it can re-capture anything.
if os.path.join(REPO_ROOT, "src") not in sys.path:
    sys.path.insert(0, os.path.join(REPO_ROOT, "src"))
from luxpower import optimizer as lpo  # noqa: E402

FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "planner_golden.json")

NORMALISE_KEYS = {"timestamp", "generated_at", "last_update", "code_version"}

HA_ENV = {"HA_URL": "http://ha.invalid:8123", "HA_TOKEN": "test-token"}
TARIFFS = {
    "import_offpeak_p": 14.608,
    "import_day_p": 24.337,
    "import_peak_p": 34.08,
    "export_offpeak_p": 4.744,
    "export_day_p": 10.078,
    "export_peak_p": 29.005,
}
UNPROFITABLE_TARIFFS = {
    "import_offpeak_p": 16.088,
    "import_day_p": 26.645,
    "import_peak_p": 37.203,
    "export_offpeak_p": 4.696,
    "export_day_p": 11.060,
    "export_peak_p": 15.0,
}

# A deterministic day: modest morning sun, strong midday, no evening sun.
SOLAR = {h: 0.0 for h in range(24)}
for h, v in {8: 0.4, 9: 1.1, 10: 1.8, 11: 2.4, 12: 2.6, 13: 2.3, 14: 1.7, 15: 0.9, 16: 0.3}.items():
    SOLAR[h] = v

# Modest solar day that neither saturates at 100% nor clamps at 0% before 15:30 (#120 / #98).
SOLAR_MID = {h: 0.0 for h in range(24)}
for h, v in {9: 0.4, 10: 0.6, 11: 0.8, 12: 0.9, 13: 0.8, 14: 0.6, 15: 0.8}.items():
    SOLAR_MID[h] = v

LOAD = {h: 0.35 for h in range(24)}
for h, v in {2: 0.4, 6: 0.7, 7: 0.9, 8: 0.8, 17: 1.2, 18: 1.6, 19: 1.4, 20: 1.0, 21: 0.8}.items():
    LOAD[h] = v

LOAD_LIGHT = {h: 0.30 for h in range(24)}

DETAIL = {
    "entries": [{"entity": "sensor.solar_forecast", "status": "live", "stamps": 24}],
    "stale_entries": [],
    "day": "fixture",
}

FIXED_NOW = datetime.datetime(2026, 11, 17, 2, 0, 35, tzinfo=datetime.UTC)
PASS2_NOW = datetime.datetime(2026, 11, 17, 15, 30, 5, tzinfo=datetime.UTC)
PRE_0200_NOW = datetime.datetime(2026, 11, 17, 1, 30, 0, tzinfo=datetime.UTC)
SAME_DAY_TWIN_UPDATE = FIXED_NOW.isoformat()

SCENARIOS = [
    # (name, mode, dry_run, physical_soc, virtual_state, solar, load, calibration, now, tariffs)
    (
        "pass1_dry_run_typical",
        "PASS_1_MORNING",
        True,
        42.0,
        {"virtual_soc_end_of_day": 61.5, "last_update": "fixture"},
        SOLAR,
        LOAD,
        (1.0, 0, "insufficient_days"),
        FIXED_NOW,
        TARIFFS,
    ),
    (
        "pass1_pre_0200_boundary",
        "PASS_1_MORNING",
        True,
        42.0,
        {"virtual_soc_end_of_day": 61.5, "last_update": "fixture"},
        SOLAR,
        LOAD,
        (1.0, 0, "insufficient_days"),
        PRE_0200_NOW,
        TARIFFS,
    ),
    (
        "pass1_execute_typical",
        "PASS_1_MORNING",
        False,
        42.0,
        {"virtual_soc_end_of_day": 61.5},
        SOLAR,
        LOAD,
        (1.0, 0, "insufficient_days"),
        FIXED_NOW,
        TARIFFS,
    ),
    (
        "pass1_dry_run_calibrated",
        "PASS_1_MORNING",
        True,
        30.0,
        {"virtual_soc_end_of_day": 55.0},
        SOLAR,
        LOAD,
        (1.25, 4, "trial_log"),
        FIXED_NOW,
        TARIFFS,
    ),
    (
        "pass1_infeasible_low_solar",
        "PASS_1_MORNING",
        True,
        22.0,
        {"virtual_soc_end_of_day": 24.0},
        {h: (0.1 if 10 <= h <= 14 else 0.0) for h in range(24)},
        {h: (1.8 if 16 <= h <= 21 else 0.9) for h in range(24)},
        (1.0, 0, "insufficient_days"),
        FIXED_NOW,
        TARIFFS,
    ),
    # #120: Non-saturating, non-clamping PASS_1 day (pins #98 half-weight hour 15 and #54).
    (
        "pass1_non_saturating_1530",
        "PASS_1_MORNING",
        True,
        35.0,
        {"virtual_soc_end_of_day": 35.0},
        SOLAR_MID,
        LOAD_LIGHT,
        (1.0, 0, "insufficient_days"),
        FIXED_NOW,
        TARIFFS,
    ),
    # #120: Low-SoC PASS_1 day (start_soc < 15%, pins #70 3 kW AC charge cap).
    (
        "pass1_low_soc_power_cap",
        "PASS_1_MORNING",
        True,
        5.0,
        {"virtual_soc_end_of_day": 10.0},
        {h: 0.0 for h in range(24)},
        {h: 0.34 for h in range(24)},
        (1.0, 0, "insufficient_days"),
        FIXED_NOW,
        TARIFFS,
    ),
    (
        "pass2_dry_run_no_drift",
        "PASS_2_EVENING",
        True,
        46.0,
        {"virtual_soc_1530": 44.0, "last_update": SAME_DAY_TWIN_UPDATE},
        SOLAR,
        LOAD,
        (1.0, 0, "insufficient_days"),
        FIXED_NOW,
        TARIFFS,
    ),
    (
        "pass2_dry_run_calibration_event",
        "PASS_2_EVENING",
        True,
        82.0,
        {"virtual_soc_1530": 38.0, "last_update": SAME_DAY_TWIN_UPDATE},
        SOLAR,
        LOAD,
        (1.0, 0, "insufficient_days"),
        FIXED_NOW,
        TARIFFS,
    ),
    (
        "pass2_execute",
        "PASS_2_EVENING",
        False,
        46.0,
        {"virtual_soc_1530": 44.0, "last_update": SAME_DAY_TWIN_UPDATE},
        SOLAR,
        LOAD,
        (1.0, 0, "insufficient_days"),
        FIXED_NOW,
        TARIFFS,
    ),
    # #120: Profitable PASS_2 export day (pins #68 stateful twin, #69 export_worthwhile, #73 feasible).
    (
        "pass2_profitable_export",
        "PASS_2_EVENING",
        True,
        92.0,
        {"virtual_soc_1530": 90.0, "last_update": SAME_DAY_TWIN_UPDATE},
        SOLAR,
        LOAD_LIGHT,
        (1.0, 0, "insufficient_days"),
        PASS2_NOW,
        TARIFFS,
    ),
    # #120: Unprofitable PASS_2 surplus day (pins #69 export_worthwhile=False, #72 unprofitable tariff, #68 no export draw).
    (
        "pass2_unprofitable_surplus",
        "PASS_2_EVENING",
        True,
        92.0,
        {"virtual_soc_1530": 90.0, "last_update": SAME_DAY_TWIN_UPDATE},
        SOLAR,
        LOAD_LIGHT,
        (1.0, 0, "insufficient_days"),
        PASS2_NOW,
        UNPROFITABLE_TARIFFS,
    ),
]

SCENARIO_BY_NAME = {s[0]: s for s in SCENARIOS}


def normalise(obj):
    if isinstance(obj, dict):
        return {k: ("<variable>" if k in NORMALISE_KEYS else normalise(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [normalise(v) for v in obj]
    if isinstance(obj, float):
        return round(obj, 6)
    return obj


def run_scenario(name, monkeypatch):
    """Run the planner with every side effect stubbed; return the full observable output."""
    _, mode, dry_run, physical_soc, virtual_state, solar, load, calibration, now, tariffs = SCENARIO_BY_NAME[name]
    captured = {"saved_state": None, "csv_rows": [], "plans": [], "ha_publishes": []}

    monkeypatch.setattr(lpo, "load_ha_env", lambda *a, **k: dict(HA_ENV))
    monkeypatch.setattr(lpo, "fetch_physical_soc", lambda *a, **k: physical_soc)
    monkeypatch.setattr(lpo, "load_virtual_state", lambda *a, **k: json.loads(json.dumps(virtual_state)))
    monkeypatch.setattr(lpo, "get_live_tariffs", lambda *a, **k: dict(tariffs))
    monkeypatch.setattr(
        lpo,
        "get_historical_load_profile",
        lambda *a, **k: (dict(load), "ha_history") if k.get("return_detail") else dict(load),
    )
    monkeypatch.setattr(lpo, "get_hourly_solar_forecast", lambda *a, **k: (dict(solar), json.loads(json.dumps(DETAIL))))
    monkeypatch.setattr(lpo, "solar_calibration_factor", lambda *a, **k: calibration)
    monkeypatch.setattr(lpo, "save_virtual_state", lambda state: captured.__setitem__("saved_state", state))
    monkeypatch.setattr(lpo, "log_execution_csv", lambda row: captured["csv_rows"].append(row))
    monkeypatch.setattr(lpo, "write_plan_artifact", lambda plan: captured["plans"].append(plan))
    monkeypatch.setattr(
        lpo,
        "update_ha_sensor",
        lambda env, ent, val, attrs=None: captured["ha_publishes"].append(
            {"entity": ent, "state": val, "attrs": attrs}
        ),
    )

    buf_err = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(buf_err):
        record = lpo.run_optimization(mode=mode, dry_run=dry_run, now=now)

    return normalise(
        {
            "record": record,
            "plan": captured["plans"][-1] if captured["plans"] else None,
            "plan_count": len(captured["plans"]),
            "csv_rows": captured["csv_rows"],
            "saved_state": captured["saved_state"],
            "ha_publishes": captured["ha_publishes"],
            "stderr_markers": sorted(
                {ln.split(":")[0].strip() for ln in buf_err.getvalue().splitlines() if ln.strip()}
            ),
        }
    )


def load_golden():
    if not os.path.exists(FIXTURE):
        pytest.fail(f"no fixture at {FIXTURE} - run with --update first")
    with open(FIXTURE, encoding="utf-8") as f:
        return json.load(f)


def describe_differences(expected, result):
    """The old runner's per-key report, as one assertion message."""
    if not isinstance(expected, dict) or not isinstance(result, dict):
        return "scenario is no longer an object"
    lines = []
    for key in sorted(set(expected) | set(result)):
        gold, now = expected.get(key), result.get(key)
        if gold == now:
            continue
        if key == "record" and isinstance(gold, dict) and isinstance(now, dict):
            for record_key in sorted(set(gold) | set(now)):
                if gold.get(record_key) != now.get(record_key):
                    lines.append(f"record.{record_key}: golden={gold.get(record_key)!r} now={now.get(record_key)!r}")
        else:
            lines.append(f"{key}: golden={str(gold)[:120]!r} now={str(now)[:120]!r}")
    return "\n".join(lines) or "outputs differ"


class _SetattrOnly:
    """setattr-only stand-in so --update can reuse run_scenario outside pytest."""

    @staticmethod
    def setattr(target, name, value):
        setattr(target, name, value)


def update_fixture():
    """Re-capture the fixture. Manual only: never reachable from a test run."""
    results = {s[0]: run_scenario(s[0], _SetattrOnly()) for s in SCENARIOS}
    os.makedirs(os.path.dirname(FIXTURE), exist_ok=True)
    with open(FIXTURE, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2, sort_keys=True)
    print(f"GOLDEN UPDATED: {len(results)} scenarios -> {FIXTURE}")
    return 0


_NAMES = sorted(set(SCENARIO_BY_NAME) | set(load_golden())) if os.path.exists(FIXTURE) else ["<missing fixture>"]


@pytest.mark.parametrize("name", _NAMES)
def test_scenario_is_behaviour_identical(name, monkeypatch):
    if name == "<missing fixture>":
        pytest.fail(f"no fixture at {FIXTURE} - run with --update first")
    if name not in SCENARIO_BY_NAME:
        pytest.fail(f"{name}: missing from this run")
    golden = load_golden()
    if name not in golden:
        pytest.fail(f"{name}: no golden entry - run with --update to capture it")
    result = run_scenario(name, monkeypatch)
    assert result == golden[name], f"{name}: differs in output\n{describe_differences(golden[name], result)}"


def test_the_fixture_covers_every_scenario():
    # A scenario added to the table but never captured is a hole in the gate: the
    # parametrisation above would fail on it, and this says which side is missing.
    golden = load_golden()
    assert set(golden) <= set(SCENARIO_BY_NAME), "golden scenarios missing from this run: " + ", ".join(
        sorted(set(golden) - set(SCENARIO_BY_NAME))
    )
    assert set(SCENARIO_BY_NAME) <= set(golden), "scenarios with no golden entry: " + ", ".join(
        sorted(set(SCENARIO_BY_NAME) - set(golden))
    )


if __name__ == "__main__":
    if "--update" in sys.argv:
        sys.exit(update_fixture())
    print(__doc__)
    print(
        "Run the comparison with pytest: "
        "/opt/data/venvs/luxpower-tests/bin/python -m pytest tests/test_planner_golden.py"
    )
    sys.exit(0)
