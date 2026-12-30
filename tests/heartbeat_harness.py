"""Scenario harness for the trial-heartbeat suites (TASK-40).

The legacy suite was one linear script: scenario 8c ran against the state file 8b
had just written, and case 8p reused globals left behind by cases 1-7. That is why
it could only ever fail in the order it was written. A pytest case has to stand
alone, so `HeartbeatHarness` owns one tmp tree per test, writes the history/jobs
inputs the scenarios share, and rebuilds a precondition instead of inheriting it.

Nothing here reads or writes the deployment tree: the store switch is pinned to the
flat files in the tmp tree, `--offline` is appended to every `main()` call, and the
SoC reader is stubbed. The single exception is the 8q check, which hashes the live
heartbeat state file to prove `--no-state` did not touch it - a read, by design.

Keep the labels in the test files byte-identical to the originals: they are the
failure messages and the parity evidence (TASK-37).
"""

import csv
import datetime
import json

from luxpower import trial_heartbeat as hb
from luxpower import watch as w

# The history schema the heartbeat reads: timestamp + execution_pass are the two it
# parses, the rest is the real producer's shape so a schema change is visible here.
HISTORY_FIELDS = [
    "timestamp",
    "execution_pass",
    "physical_soc",
    "virtual_soc",
    "solar_forecast_today_kwh",
    "target_cutoff_soc",
    "ac_charge_action",
    "exportable_surplus_kwh",
    "export_target_watts",
    "arbitrage_viable",
    "estimated_savings_gbp",
    "status",
]

DAY = datetime.date(2026, 10, 19)
DAY1 = DAY + datetime.timedelta(days=1)
DAY2 = DAY + datetime.timedelta(days=2)
NOON = datetime.datetime.combine(DAY, datetime.time(12, 0))
EVENING = datetime.datetime.combine(DAY, datetime.time(18, 0))


PAUSED_JOBS = [
    {"name": "LuxPower Optimizer Simulation - Pass 1 Morning", "enabled": False},
    {"name": "LuxPower active-event alert", "enabled": True},
]
HEALTHY_JOBS = [{"name": "LuxPower Optimizer Simulation - Pass 1 Morning", "enabled": True}]


def at(day, hh, mm=0):
    return datetime.datetime.combine(day, datetime.time(hh, mm))


def pass_row(day, hh, mm, name):
    return {"timestamp": f"{day}T{hh:02d}:{mm:02d}:00+01:00", "execution_pass": name}


def morning(day=DAY):
    return [pass_row(day, 3, 0, "PASS_1_MORNING")]


def evening(day=DAY):
    return pass_row(day, 16, 30, "PASS_2_EVENING")


def both(day=DAY):
    return morning(day) + [evening(day)]


# --- SoC readers: the only live call is the SoC probe, so it is always injected ----


def healthy_soc(env):
    return 55.0, 0.2, None


def stale_soc(env):
    return 71.0, 31.5, None


def broken_soc(env):
    return None, None, "cannot read sensor.luxpower_battery_soc: timed out"


# --- portal fault readers: the known-fault window is derived from these -----------
# Built through luxpower_watch.active_events() on raw portal rows, i.e. the shape
# the real producer emits. Hand-written event dicts are how a field-name mismatch
# ("event" vs "code") passed the first version of these tests while production
# silently reported "no fault".
W000_START = "2026-10-19 09:00:00"


def portal(*rows):
    return w.active_events(list(rows))


def fault_open(*_args, **_kw):
    """The BMS comms failure is active on the portal."""
    return portal(
        {
            "event": "W000",
            "eventText": "Communication failure with battery",
            "status": "OPEN",
            "renormalTime": "",
            "startTime": W000_START,
            "eventTypeText": "Notice",
            "plantName": "Home",
            "serialNum": "2232005016",
        }
    )


def fault_closed(*_args, **_kw):
    """No active events: the fault has cleared."""
    return portal()


def fault_other(*_args, **_kw):
    """A different fault is active - it must not suppress the expected-state alerts."""
    return portal(
        {
            "event": "W004",
            "eventText": "Mains failure",
            "status": "OPEN",
            "renormalTime": "",
            "startTime": "2026-10-19 10:00:00",
            "eventTypeText": "Fault",
            "plantName": "Home",
            "serialNum": "2232005016",
        }
    )


def fault_unreadable(*_args, **_kw):
    """The portal cannot be read this run."""
    raise RuntimeError("portal unreachable")


class HeartbeatHarness:
    """One tmp tree, plus the writers and the run helper the scenarios share."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp_path = tmp_path
        self.data = tmp_path / "data"
        (self.data / "logs").mkdir(parents=True, exist_ok=True)
        self.jobs = tmp_path / "jobs.json"
        self.history = self.data / "logs" / "luxpower_optimizer_history.csv"
        self.paths = hb.resolve_paths(data_dir=str(self.data), jobs_file=str(self.jobs))
        # TASK-54: the store is the only writer, so the harness owns one. It is a test
        # input now, not a switch consulted inside the readers - a case that never
        # points LUXPOWER_DB at a tmp file would write the deployment store.
        from luxpower import db as ldb

        self.db = str(tmp_path / "harness.db")
        con = ldb.connect(self.db)
        ldb.ensure_schema(con)
        con.close()
        monkeypatch.setenv("LUXPOWER_DB", self.db)
        # main() resolves the SoC probe from the module global; stub it so no case
        # depends on a live Home Assistant.
        monkeypatch.setattr(hb, "soc_state", healthy_soc)

    # --- inputs ---------------------------------------------------------------
    def write_history(self, rows):
        with open(self.history, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=HISTORY_FIELDS)
            writer.writeheader()
            for row in rows:
                writer.writerow(row)

    def write_jobs(self, jobs):
        with open(self.jobs, "w", encoding="utf-8") as f:
            json.dump({"jobs": jobs}, f)

    # --- state ----------------------------------------------------------------
    # The heartbeat state lives in the store since TASK-54; there is no state file to
    # read, write or remove, so these go through the same functions the module uses.
    def reset_state(self):
        from luxpower import db as ldb

        con = ldb.connect(self.db)
        try:
            con.execute("delete from heartbeat_alert_state")
            con.commit()
        finally:
            con.close()
        return {}

    def read_state(self):
        from luxpower import db as ldb

        return ldb.heartbeat_state() or {}

    def write_state(self, state):
        hb.save_state(state)

    def save_state(self, state):
        hb.save_state(state)

    # --- running --------------------------------------------------------------
    def run(self, now, soc=healthy_soc, fault=fault_closed):
        """hb.check() against this tree, with no network and no live store."""
        paths = hb.resolve_paths(data_dir=str(self.data), jobs_file=str(self.jobs))
        return hb.check(now=now, env={}, paths=paths, soc_reader=soc, fault_reader=fault)

    def run_main(self, argv):
        """hb.main() offline; the caller reads stdout with capsys."""
        return hb.main(list(argv) + ["--offline"])

    def argv(self, now):
        return ["--now", now.isoformat(), "--data-dir", str(self.data), "--jobs-file", str(self.jobs)]
