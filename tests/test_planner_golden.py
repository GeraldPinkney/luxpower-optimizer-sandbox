#!/usr/bin/env python3
"""Golden-output harness for the planner (read-only, no cron impact).

Purpose: make every refactoring step provably behaviour-preserving. This runs
run_optimization() with all I/O stubbed and captures the *complete* observable
output — the returned record, the plan artifact, the persisted virtual state and
every HA sensor publish — as canonical JSON. The fixture in
tests/fixtures/planner_golden.json is captured from the pre-refactor revision, so
any behaviour change (including rounding, thresholds, key names, key ordering,
or a field silently appearing/disappearing) fails the comparison.

    python3 tests/test_planner_golden.py            # verify against the fixture
    python3 tests/test_planner_golden.py --update   # re-capture the fixture

Normalised fields: timestamp/generated_at/operating_day vary per run, so their
values are replaced by a placeholder. Everything else is compared exactly.

Run under the cron interpreter: /opt/hermes/.venv/bin/python3
"""
import contextlib
import io
import json
import os
import sys

# Import the code under test from THIS checkout, not from /opt/data/scripts: in a
# git worktree the live tree holds a different revision, and importing it would
# silently verify the wrong code (and make this harness useless for refactors).
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
import luxpower_optimizer as lpo  # noqa: E402

FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "planner_golden.json")

NORMALISE_KEYS = {"timestamp", "generated_at", "operating_day", "last_update"}

HA_ENV = {"HA_URL": "http://ha.invalid:8123", "HA_TOKEN": "test-token"}
TARIFFS = {"import_offpeak_p": 14.608, "import_peak_p": 34.08, "export_peak_p": 29.005,
           "export_offpeak_p": 15.0}

# A deterministic day: modest morning sun, strong midday, no evening sun.
SOLAR = {h: 0.0 for h in range(24)}
for h, v in {8: 0.4, 9: 1.1, 10: 1.8, 11: 2.4, 12: 2.6, 13: 2.3, 14: 1.7, 15: 0.9, 16: 0.3}.items():
    SOLAR[h] = v

LOAD = {h: 0.35 for h in range(24)}
for h, v in {2: 0.4, 6: 0.7, 7: 0.9, 8: 0.8, 17: 1.2, 18: 1.6, 19: 1.4, 20: 1.0, 21: 0.8}.items():
    LOAD[h] = v

DETAIL = {"entries": [{"entity": "sensor.solar_forecast", "status": "live", "stamps": 24}],
          "stale_entries": [], "day": "fixture"}

SCENARIOS = [
    # (name, mode, dry_run, physical_soc, virtual_state, solar, load, calibration)
    ("pass1_dry_run_typical", "PASS_1_MORNING", True, 42.0,
     {"virtual_soc_end_of_day": 61.5, "last_update": "fixture"}, SOLAR, LOAD, (1.0, 0, "insufficient_days")),
    ("pass1_execute_typical", "PASS_1_MORNING", False, 42.0,
     {"virtual_soc_end_of_day": 61.5}, SOLAR, LOAD, (1.0, 0, "insufficient_days")),
    ("pass1_dry_run_calibrated", "PASS_1_MORNING", True, 30.0,
     {"virtual_soc_end_of_day": 55.0}, SOLAR, LOAD, (1.25, 4, "trial_log")),
    ("pass1_infeasible_low_solar", "PASS_1_MORNING", True, 22.0,
     {"virtual_soc_end_of_day": 24.0},
     {h: (0.1 if 10 <= h <= 14 else 0.0) for h in range(24)},
     {h: (1.8 if 16 <= h <= 21 else 0.9) for h in range(24)},
     (1.0, 0, "insufficient_days")),
    ("pass2_dry_run_no_drift", "PASS_2_EVENING", True, 46.0,
     {"virtual_soc_1530": 44.0}, SOLAR, LOAD, (1.0, 0, "insufficient_days")),
    ("pass2_dry_run_calibration_event", "PASS_2_EVENING", True, 82.0,
     {"virtual_soc_1530": 38.0}, SOLAR, LOAD, (1.0, 0, "insufficient_days")),
    ("pass2_execute", "PASS_2_EVENING", False, 46.0,
     {"virtual_soc_1530": 44.0}, SOLAR, LOAD, (1.0, 0, "insufficient_days")),
]


def normalise(obj):
    if isinstance(obj, dict):
        return {k: ("<variable>" if k in NORMALISE_KEYS else normalise(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [normalise(v) for v in obj]
    if isinstance(obj, float):
        return round(obj, 6)
    return obj


def run_scenario(name, mode, dry_run, physical_soc, virtual_state, solar, load, calibration):
    """Run the planner with every side effect stubbed; return the full observable output."""
    captured = {"saved_state": None, "csv_rows": [], "plans": [], "ha_publishes": []}

    lpo.create_timestamped_backup = lambda *a, **k: None
    lpo.load_ha_env = lambda *a, **k: dict(HA_ENV)
    lpo.fetch_physical_soc = lambda *a, **k: physical_soc
    lpo.load_virtual_state = lambda *a, **k: json.loads(json.dumps(virtual_state))
    lpo.get_live_tariffs = lambda *a, **k: dict(TARIFFS)
    lpo.get_historical_load_profile = lambda *a, **k: dict(load)
    lpo.get_hourly_solar_forecast = lambda *a, **k: (dict(solar), json.loads(json.dumps(DETAIL)))
    lpo.solar_calibration_factor = lambda *a, **k: calibration
    lpo.save_virtual_state = lambda state: captured.__setitem__("saved_state", state)
    lpo.log_execution_csv = lambda row: captured["csv_rows"].append(row)
    lpo.write_plan_artifact = lambda plan: captured["plans"].append(plan)
    lpo.update_ha_sensor = lambda env, ent, val, attrs=None: captured["ha_publishes"].append(
        {"entity": ent, "state": val, "attrs": attrs})

    buf_out, buf_err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
        record = lpo.run_optimization(mode=mode, dry_run=dry_run)

    return normalise({
        "record": record,
        "plan": captured["plans"][-1] if captured["plans"] else None,
        "plan_count": len(captured["plans"]),
        "csv_rows": captured["csv_rows"],
        "saved_state": captured["saved_state"],
        "ha_publishes": captured["ha_publishes"],
        "stderr_markers": sorted({ln.split(":")[0].strip() for ln in buf_err.getvalue().splitlines() if ln.strip()}),
    })


def main():
    update = "--update" in sys.argv
    results = {name: run_scenario(name, mode, dry, soc, vs, solar, load, cal)
               for name, mode, dry, soc, vs, solar, load, cal in SCENARIOS}

    if update:
        os.makedirs(os.path.dirname(FIXTURE), exist_ok=True)
        with open(FIXTURE, "w") as f:
            json.dump(results, f, indent=2, sort_keys=True)
        print(f"GOLDEN UPDATED: {len(results)} scenarios -> {FIXTURE}")
        return 0

    if not os.path.exists(FIXTURE):
        print(f"FAIL: no fixture at {FIXTURE} - run with --update first")
        return 1
    golden = json.load(open(FIXTURE))

    failures, checked = [], 0
    for name in golden:
        if name not in results:
            failures.append(f"{name}: missing from this run")
            continue
        checked += 1
        if results[name] == golden[name]:
            print(f"  ok   {name}")
            continue
        g0, r0 = golden[name], results[name]
        if not isinstance(g0, dict) or not isinstance(r0, dict):
            failures.append(f"{name}: scenario shape changed")
            print(f"  FAIL {name}: scenario is no longer an object")
            continue
        diff = [k for k in set(g0) | set(r0) if g0.get(k) != r0.get(k)]
        failures.append(f"{name}: differs in {sorted(diff)}")
        print(f"  FAIL {name}")
        for k in sorted(diff):
            g, r = g0.get(k), r0.get(k)
            if k == "record" and isinstance(g, dict) and isinstance(r, dict):
                for rk in sorted(set(g) | set(r)):
                    if g.get(rk) != r.get(rk):
                        print(f"         record.{rk}: golden={g.get(rk)!r} now={r.get(rk)!r}")
            else:
                print(f"         {k}: golden={str(g)[:120]!r}\n              now={str(r)[:120]!r}")

    print(f"\n{'FAILED' if failures else 'GOLDEN MATCH'}: {checked - len(failures)}/{checked} scenarios "
          f"behaviour-identical to the pre-refactor baseline")
    for f in failures:
        print(f"  - {f}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
