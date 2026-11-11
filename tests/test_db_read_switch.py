#!/usr/bin/env python3
"""A/B tests for the P-64 reader switch: SQLite must return what the CSV returned.

Every reader listed here is exercised twice against the same data - once with the
flat files (the deployed default) and once with LUXPOWER_READ=sqlite - and the
results must be identical. This is the gate before step 4 stops the CSV writes.

Run: /opt/hermes/.venv/bin/python3 tests/test_db_read_switch.py
"""
import datetime
import os
import sys
import tempfile

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS)
import luxpower_common as lpc  # noqa: E402
import luxpower_db as ldb  # noqa: E402
import luxpower_optimizer as opt  # noqa: E402
import luxpower_optimizer_trial_log as tl  # noqa: E402
import luxpower_trial_heartbeat as hb  # noqa: E402
import luxpower_ha_sync as sync  # noqa: E402
import luxpower_watch as watch  # noqa: E402

PASSED, FAILED, SKIPPED = 0, 0, 0
LIVE = os.environ.get("LUXPOWER_LIVE", "/opt/data/scripts")
LOGS = os.path.join(LIVE, "logs")


def check(label, cond, extra=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"-> PASS: {label}")
    else:
        FAILED += 1
        print(f"-> FAIL: {label} {extra}")


def skip(label, why):
    global SKIPPED
    SKIPPED += 1
    print(f"-> SKIP: {label} ({why})")


def canon(value):
    """Compare like with like: numbers numerically, everything else as text."""
    if isinstance(value, dict):
        return {k: canon(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple, set)):
        return [canon(v) for v in value]
    if value is None:
        return None
    text = str(value).strip()
    if text == "":
        return None
    try:
        return round(float(text), 6)
    except ValueError:
        return text


class mode:
    def __init__(self, store):
        self.store = store

    def __enter__(self):
        self.old = os.environ.get("LUXPOWER_READ")
        os.environ["LUXPOWER_READ"] = self.store
        return self

    def __exit__(self, *exc):
        if self.old is None:
            os.environ.pop("LUXPOWER_READ", None)
        else:
            os.environ["LUXPOWER_READ"] = self.old


def both(fn, *args, **kwargs):
    with mode("csv"):
        a = fn(*args, **kwargs)
    with mode("sqlite"):
        b = fn(*args, **kwargs)
    return canon(a), canon(b)


def main():
    if not os.path.exists(os.path.join(LOGS, "luxpower_optimizer_history.csv")):
        skip("reader A/B", "no live artifacts")
        print(f"=== 0 passed, 0 failed, {SKIPPED} skipped ===")
        return 0

    tmp = tempfile.mkdtemp()
    # Pin the flat-file paths to the live tree: a worktree has its own (test-written)
    # dot-state files, and comparing those against a DB seeded from /opt/data/scripts
    # would compare two different systems.
    os.environ["LUXPOWER_SYNC_STATE"] = os.path.join(LIVE, ".luxpower_sync_state.json")
    watch.MUTE_FILE = os.path.join(LIVE, ".luxpower_alert_mute.json")
    sync.STATE_FILE = os.path.join(LIVE, ".luxpower_sync_state.json")
    db = os.path.join(tmp, "luxpower.db")
    con = ldb.connect(db)
    ldb.ensure_schema(con)
    ldb.import_all(con, LIVE, LOGS, "unassigned")
    con.commit()
    con.close()
    os.environ["LUXPOWER_DB"] = db

    # 1. the Stage 1 gate: the number that decides whether the trial advances
    a, b = both(tl.stage1_gate)
    check("stage1_gate identical from CSV and SQLite", a == b, f"csv={a} sqlite={b}")

    # 2. per-day trial readers
    days = sorted({r["operating_day"] for r in ldb.trial_rows()})
    for day in days[:6]:
        d = datetime.date.fromisoformat(day)
        a, b = both(tl.read_logged_row, d)
        check(f"read_logged_row {day} identical", a == b)
        a, b = both(tl.already_logged, d)
        check(f"already_logged {day} identical", a == b)
    for day in sorted({r["timestamp"][:10] for r in ldb.history_rows()})[:6]:
        d = datetime.date.fromisoformat(day)
        a, b = both(tl.read_expectations, d)
        check(f"read_expectations {day} identical", a == b)
        a, b = both(hb.read_passes, d, os.path.join(LOGS, "luxpower_optimizer_history.csv"))
        check(f"heartbeat read_passes {day} identical", a == b)

    # 3. planning inputs: calibration factor and the digital twin
    a, b = both(opt.solar_calibration_factor)
    check("solar_calibration_factor identical", a == b, f"csv={a} sqlite={b}")
    a, b = both(opt.load_virtual_state)
    check("load_virtual_state identical", a == b, f"csv={a} sqlite={b}")

    # 3b. phase 2: every forecast/shadow artifact reads the same either way
    import forecast_live_shadow as fls
    import luxpower_shadow_forecast as lsf
    for table, spec in ldb.PHASE2.items():
        with mode("csv"):
            src = list(__import__("csv").DictReader(
                open(os.path.join(LOGS, spec["file"]), newline="", encoding="utf-8-sig")))
        with mode("sqlite"):
            got = ldb.phase2_rows(table)
        check(f"{table}: SQLite row count matches the CSV", len(src) == len(got),
              f"{len(src)} vs {len(got)}")
        sample = spec["key"][0]
        a = sorted(r[sample] for r in src)
        b = sorted(r[sample] for r in got)
        check(f"{table}: same keys in both stores", a == b)

    # 4. state machines. Re-import first: the live cron keeps writing the flat
    #    files, so a DB seeded minutes ago is legitimately behind them.
    con = ldb.connect(db)
    ldb.import_all(con, LIVE, LOGS, "unassigned")
    con.commit()
    con.close()
    a, b = both(sync.load_state)
    check("sync load_state identical", a == b, f"csv={a} sqlite={b}")
    a, b = both(hb.load_state, os.path.join(LIVE, ".luxpower_heartbeat_state.json"))
    check("heartbeat load_state identical", a == b, f"csv={a} sqlite={b}")
    a, b = both(watch.load_mutes)
    check("watch load_mutes identical", a == b, f"csv={a} sqlite={b}")

    # 5. the switch is a real switch: in sqlite mode a missing CSV must not matter.
    #    Done by pointing the module at a non-existent path, never by moving the
    #    live file (cron reads it).
    old_hist = tl.OPT_HISTORY_CSV
    tl.OPT_HISTORY_CSV = os.path.join(tmp, "absent-history.csv")
    try:
        with mode("sqlite"):
            rows = ldb.history_rows()
            gate = tl.stage1_gate()
            expectations = tl.read_expectations(datetime.date.fromisoformat(days[-1]))
            passes, err = hb.read_passes(datetime.date.fromisoformat(days[-1]), tl.OPT_HISTORY_CSV)
        check("sqlite mode serves history with no CSV present", len(rows) > 0, len(rows))
        check("the gate still computes with no CSV present", isinstance(gate, tuple))
        check("read_expectations works with no CSV present", isinstance(expectations, tuple))
        check("heartbeat read_passes serves from SQLite with no CSV present",
              bool(passes) and err is None, f"{passes} err={err}")
        with mode("csv"):
            csv_gate = tl.stage1_gate()
        check("csv mode degrades to an empty gate, not an exception", isinstance(csv_gate, tuple))
    finally:
        tl.OPT_HISTORY_CSV = old_hist

    print()
    if FAILED:
        print(f"=== {FAILED} FAILED, {PASSED} passed, {SKIPPED} skipped ===")
        return 1
    print(f"=== ALL {PASSED} READ-SWITCH TESTS PASSED ({SKIPPED} skipped) ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
