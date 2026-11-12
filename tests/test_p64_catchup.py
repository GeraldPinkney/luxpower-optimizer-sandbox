#!/usr/bin/env python3
"""Tests for the P-64 close-out check: it must pass on a healthy store and bite on a
stale, frozen-broken or corrupted one.

Converted to pytest (TASK-44). The assertions are unchanged, and one hazard is gone:
the old runner tested the frozen-file guard by appending a byte to the **live**
`logs/luxpower_optimizer_trial.csv`, bumping its mtime and rewriting the live baseline,
restoring in a `finally`. A crash between those steps left the live trial CSV with an
extra newline and a rewritten baseline - a test that could corrupt the thing it monitors.
Those cases now run against a tmp root with its own `logs/` and baseline.

The three cases that genuinely need the deployment - the healthy-store verdict, the
stale-day report and the missing-job report - are marked `liveseed` and skip without a
store. The healthy-store case is expected to be **red** while P-62 keeps the optimizer
jobs paused: that is the check working, not a regression.
"""
import datetime as dt
import importlib.util
import json
import os
import sys

import pytest

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS)
# Pin the checkout's store module before any load(): verify_daily_catchup inserts its
# own P64_ROOT at sys.path[0] and then imports luxpower_db, so with the liveseed cases
# (P64_ROOT=/opt/data/scripts) a run of this file alone would otherwise import and test
# the *deployment* copy. Importing it here puts the checkout's copy in sys.modules first.
import luxpower_db  # noqa: E402,F401

LIVE = os.environ.get("LUXPOWER_LIVE", "/opt/data/scripts")
LIVE_DB = os.path.join(LIVE, "logs", "luxpower.db")
needs_store = pytest.mark.skipif(not os.path.exists(LIVE_DB),
                                 reason=f"no live store at {LIVE_DB}")


def load(monkeypatch, root=LIVE, db=LIVE_DB):
    """Import tools/verify_daily_catchup.py with its paths pointed at `root`/`db`."""
    monkeypatch.setenv("P64_ROOT", root)
    monkeypatch.setenv("P64_DB", db)
    monkeypatch.setenv("LUXPOWER_LIVE", root)
    spec = importlib.util.spec_from_file_location(
        "verify_daily_catchup", os.path.join(SCRIPTS, "tools", "verify_daily_catchup.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- the deployment: the real store and the real scheduler ------------------------

@pytest.mark.liveseed
@needs_store
def test_a_healthy_live_store_passes_every_check(monkeypatch):
    m = load(monkeypatch)
    now = dt.datetime.now(m.TZ)
    problems = []
    m.check_freshness(now, problems)
    m.check_jobs(now, problems)
    m.check_frozen(problems, [])
    m.check_parity(problems)
    assert not problems, problems[:2]


@pytest.mark.liveseed
@needs_store
def test_a_day_without_runs_is_reported(monkeypatch):
    m = load(monkeypatch)
    later = dt.datetime.now(m.TZ) + dt.timedelta(days=1)
    stale = []
    m.check_freshness(later, stale)
    assert len(stale) >= 5, len(stale)


@pytest.mark.liveseed
@needs_store
def test_missing_runs_for_the_three_daily_jobs_are_reported(monkeypatch):
    m = load(monkeypatch)
    later = dt.datetime.now(m.TZ) + dt.timedelta(days=1)
    jobs = []
    m.check_jobs(later, jobs)
    assert len(jobs) >= 3, jobs


# --- the frozen-file guard, on a tmp root -----------------------------------------

@pytest.fixture
def frozen(monkeypatch, tmp_path):
    """A tmp root with every frozen file and no baseline yet."""
    root = tmp_path / "root"
    (root / "logs").mkdir(parents=True)
    m = load(monkeypatch, root=str(root), db=str(root / "logs" / "luxpower.db"))
    for rel in m.FROZEN:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("a,b\n1,2\n", encoding="utf-8")
    return m, root


def test_a_first_run_records_a_baseline_instead_of_alarming(frozen):
    m, _ = frozen
    problems, written = [], []
    m.check_frozen(problems, written)
    assert problems == [], problems
    assert written == [m.BASELINE], written
    assert json.loads(open(m.BASELINE).read())["format"] == 2


def test_a_touched_flat_file_is_not_an_alarm(frozen):
    m, root = frozen
    m.check_frozen([], [])                       # record the baseline
    victim = root / "logs" / "luxpower_optimizer_trial.csv"
    stat = os.stat(victim)
    os.utime(victim, (stat.st_atime, stat.st_mtime + 120))
    touched = []
    m.check_frozen(touched, [])
    assert not touched, touched[:1]


def test_a_rewritten_flat_file_is_caught(frozen):
    m, root = frozen
    m.check_frozen([], [])                       # record the baseline
    with open(root / "logs" / "luxpower_optimizer_trial.csv", "ab") as fh:
        fh.write(b"\n")
    rewritten = []
    m.check_frozen(rewritten, [])
    assert any("content changed" in p for p in rewritten), rewritten[:1]


# --- parity, on the controlled sample store ---------------------------------------

@pytest.fixture
def sample_parity(seeded_sample_db, store_sample, monkeypatch):
    """The sample store imported into a tmp DB, with the checker pointed at it."""
    con, _ = seeded_sample_db
    db_path = con.execute("pragma database_list").fetchone()[2]
    return load(monkeypatch, root=store_sample, db=db_path), con


def test_a_rewritten_history_row_is_caught(sample_parity):
    m, con = sample_parity
    con.execute("update optimizer_history set estimated_savings_gbp = 999.5 "
                "where rowid = (select min(rowid) from optimizer_history)")
    con.commit()
    bad = []
    m.check_parity(bad)
    assert any("optimizer_history" in p for p in bad), bad[:1]


def test_a_live_state_row_moving_on_is_not_counted(sample_parity):
    m, con = sample_parity
    con.execute("update optimizer_history set estimated_savings_gbp = 999.5 "
                "where rowid = (select min(rowid) from optimizer_history)")
    con.commit()
    bad = []
    m.check_parity(bad)
    assert not any(p.startswith(("sync_state", "heartbeat_alert_state")) for p in bad), bad[:3]


# --- a missing store --------------------------------------------------------------

def test_a_missing_store_is_reported_not_raised(monkeypatch, tmp_path):
    m = load(monkeypatch, root=str(tmp_path), db=str(tmp_path / "absent.db"))
    missing = []
    m.check_freshness(dt.datetime.now(m.TZ), missing)
    assert any("no store" in p for p in missing), missing
