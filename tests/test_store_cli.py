"""The `python luxpower_db.py migrate|version` entry point and the schema it produces.

Since TASK-60 retired the one-off ETL tools this is the only production path to
`ensure_schema`, and it is what moved the live store from v3 to v4. It had no test: the
contract that matters is what it does to a store at each version, what it refuses, and that a
refusal leaves the store exactly as it found it.
"""
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from luxpower import db as ldb

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLI = os.path.join(ROOT, "src", "luxpower", "db.py")


def _run(*args, cwd=ROOT):
    """Run the CLI in a subprocess, as cron and a human would."""
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=os.path.join(ROOT, "src"))
    return subprocess.run([sys.executable, CLI, *args], capture_output=True, text=True,
                          cwd=cwd, env=env, timeout=120)


def _store_at(tmp_path, version, name="luxpower.db"):
    """A store brought up to `version` by the code itself, never by hand-written SQL."""
    path = str(tmp_path / name)
    con = ldb.connect(path)
    try:
        if version == ldb.SCHEMA_VERSION:
            ldb.ensure_schema(con)
        elif version >= 2:
            con.executescript(Path(ldb.SCHEMA_PATH).read_text(encoding="utf-8"))
            if version >= 3:
                con.executescript(Path(ldb.PHASE2_SCHEMA_PATH).read_text(encoding="utf-8"))
            if version >= 4:
                ldb.migrate_v4(con)
            if version >= 5:
                ldb.migrate_v5(con)
            if version >= 6:
                ldb.migrate_v6(con)
            if version >= 7:
                ldb.migrate_v7(con)
            if version < 4:
                assert "expected_soc_1530" not in {
                    r[1] for r in con.execute("pragma table_info(optimizer_history)")}
        if version < ldb.SCHEMA_VERSION:
            con.execute(f"pragma user_version = {version}")
            con.commit()
    finally:
        con.close()
    return path


def _ro_uri(path: str) -> str:
    return f"{Path(os.path.abspath(path)).as_uri()}?mode=ro"


def _connect_inspect(path: str, *, readonly: bool = True) -> sqlite3.Connection:
    if readonly:
        return sqlite3.connect(_ro_uri(path), uri=True, timeout=30.0)
    return ldb.connect(path)


def _wait_for_wal_recovery(
    path: str,
    *,
    max_attempts: int = 20,
    delay_s: float = 0.05,
    connect_fn=None,
    sleep_fn=time.sleep,
) -> int:
    """Retry transient post-kill WAL recovery errors on Windows (`disk I/O error`).

    After `TerminateProcess` on Windows, OS/filter handles on `-wal`/`-shm` can
    linger briefly and cause an immediate read-write open to raise
    `sqlite3.OperationalError: disk I/O error` before SQLite can recover the WAL.
    """
    opener = ldb.connect if connect_fn is None else connect_fn
    attempts = max(1, int(max_attempts))
    for attempt in range(1, attempts + 1):
        con = None
        try:
            con = opener(path)
            return int(con.execute("pragma user_version").fetchone()[0])
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            transient = "disk i/o error" in msg or "database is locked" in msg
            if not transient or attempt == attempts:
                raise
            sleep_fn(delay_s)
        finally:
            if con is not None:
                con.close()
    raise AssertionError("unreachable")


def _version(path, *, readonly: bool = True):
    con = _connect_inspect(path, readonly=readonly)
    try:
        return con.execute("pragma user_version").fetchone()[0]
    finally:
        con.close()


def _view_columns(path, view="v_optimizer_history_csv", *, readonly: bool = True):
    con = _connect_inspect(path, readonly=readonly)
    try:
        return [r[1] for r in con.execute(f"pragma table_info({view})")]
    finally:
        con.close()


def test_version_prints_the_header(tmp_path):
    path = _store_at(tmp_path, ldb.SCHEMA_VERSION)
    res = _run("version", "--db", path)
    assert res.returncode == 0, res.stderr
    assert f"schema v{ldb.SCHEMA_VERSION}" in res.stdout
    assert os.path.basename(path) in res.stdout


def test_migrate_brings_a_v2_store_forward(tmp_path):
    path = _store_at(tmp_path, 2)
    assert _version(path) == 2
    res = _run("migrate", "--db", path)
    assert res.returncode == 0, res.stderr
    assert _version(path) == ldb.SCHEMA_VERSION
    assert "expected_soc_1530" in _view_columns(path)


def test_migrate_brings_a_v3_store_forward(tmp_path):
    path = _store_at(tmp_path, 3)
    res = _run("migrate", "--db", path)
    assert res.returncode == 0, res.stderr
    assert _version(path) == ldb.SCHEMA_VERSION



@pytest.mark.parametrize("start_version", [2, 3, 4, 5, 6, 7])
def test_migrate_full_chain_to_v8_preserves_rows_and_frozen_views(tmp_path, start_version):
    path = _store_at(tmp_path, start_version, name=f"from_v{start_version}.db")
    con = ldb.connect(path)
    try:
        con.execute(
            "insert into optimizer_history "
            "(timestamp, execution_pass, operating_day, bank_epoch, physical_soc) "
            "values ('2026-11-10T02:00:00+00:00', 'PASS_1_MORNING', '2026-11-10', 'unassigned', 62.5)"
        )
        con.execute(
            "insert into trial_log (operating_day, bank_epoch, data_quality, expected_export_kwh) "
            "values ('2026-11-10', 'unassigned', 'MEASURED', 3.5)"
        )
        con.commit()
    finally:
        con.close()

    res = _run("migrate", "--db", path)
    assert res.returncode == 0, res.stderr
    assert _version(path) == ldb.SCHEMA_VERSION

    # Frozen published view column counts must remain exact
    assert len(_view_columns(path, "v_trial_csv")) == 26
    assert len(_view_columns(path, "v_optimizer_history_csv")) == 21
    grading_cols = _view_columns(path, "v_trial_grading")
    assert "expected_bill_delta_gbp" in grading_cols
    assert "bill_delta_gbp" in grading_cols
    assert "grading_version" in grading_cols

    # Existing rows preserved across upgrade; pre-v7 trial rows default to grading_version = 1
    ro = _connect_inspect(path, readonly=True)
    try:
        hist = ro.execute(
            "select physical_soc, load_profile_source, expected_bill_delta_gbp from optimizer_history"
        ).fetchall()
        assert hist == [(62.5, None, None)]
        trial = ro.execute(
            "select data_quality, expected_export_kwh, grading_version, bill_delta_gbp from trial_log"
        ).fetchall()
        expected_gv = 1 if start_version < 7 else None
        assert trial == [("MEASURED", 3.5, expected_gv, None)]
    finally:
        ro.close()

    # Re-running migrate is strictly idempotent
    res2 = _run("migrate", "--db", path)
    assert res2.returncode == 0, res2.stderr
    assert _version(path) == ldb.SCHEMA_VERSION


def test_migrate_on_a_current_store_is_a_no_op(tmp_path):
    path = _store_at(tmp_path, ldb.SCHEMA_VERSION)
    before = _view_columns(path)
    res = _run("migrate", "--db", path)
    assert res.returncode == 0, res.stderr
    assert _version(path) == ldb.SCHEMA_VERSION
    assert _view_columns(path) == before
    assert "expected v" in res.stdout


def test_migrate_refuses_a_store_from_the_future(tmp_path):
    """A v5 store must not be relabelled v4 and have its view overwritten."""
    path = _store_at(tmp_path, ldb.SCHEMA_VERSION)
    con = ldb.connect(path)
    try:
        con.execute("pragma user_version = 99")
        con.commit()
    finally:
        con.close()
    before = _view_columns(path)
    res = _run("migrate", "--db", path)
    assert res.returncode != 0
    assert "99" in (res.stderr + res.stdout)
    assert _version(path) == 99, "a refused migration must not move the header"
    assert _view_columns(path) == before, "a refused migration must not touch the view"


def test_a_missing_store_is_refused_unless_create_is_passed(tmp_path):
    path = str(tmp_path / "absent.db")
    res = _run("migrate", "--db", path)
    assert res.returncode == 2
    assert "no store at" in res.stderr and "--create" in res.stderr
    assert not os.path.exists(path), "a refusal must not leave an empty store behind"


def test_create_makes_a_current_store(tmp_path):
    path = str(tmp_path / "fresh.db")
    res = _run("migrate", "--db", path, "--create")
    assert res.returncode == 0, res.stderr
    assert _version(path) == ldb.SCHEMA_VERSION
    assert "expected_soc_1530" in _view_columns(path)


def test_the_second_migrate_is_idempotent(tmp_path):
    path = _store_at(tmp_path, 3)
    assert _run("migrate", "--db", path).returncode == 0
    first = _view_columns(path)
    res = _run("migrate", "--db", path)
    assert res.returncode == 0
    assert _version(path) == ldb.SCHEMA_VERSION
    assert _view_columns(path) == first


def test_a_held_write_lock_fails_loudly_and_changes_nothing(tmp_path):
    """A writer holding the store must produce an error, not a half-migrated store."""
    path = _store_at(tmp_path, 3)
    holder = ldb.connect(path)
    try:
        holder.execute("begin exclusive")
        res = _run("migrate", "--db", path)
        assert res.returncode != 0
        assert "lock" in (res.stderr + res.stdout).lower()
        assert _version(path) == 3, "a locked-out migration must not move the header"
    finally:
        holder.execute("rollback")
        holder.close()


def test_ensure_schema_never_lowers_the_stamp(tmp_path):
    path = _store_at(tmp_path, ldb.SCHEMA_VERSION)
    con = ldb.connect(path)
    try:
        ldb.ensure_schema(con)
        assert ldb.schema_version(con) == ldb.SCHEMA_VERSION
        ldb.ensure_schema(con)
        assert ldb.schema_version(con) == ldb.SCHEMA_VERSION
    finally:
        con.close()


def test_a_killed_migration_can_be_rerun_without_losing_history(tmp_path):
    import queue
    import threading
    path = _store_at(tmp_path, 3)
    con = ldb.connect(path)
    try:
        con.execute("insert into optimizer_history (timestamp, execution_pass, operating_day, bank_epoch, physical_soc) "
                    "values ('2026-11-13T12:00:00+00:00', 'PASS_1', '2026-11-13', 'unassigned', 68)")
        con.commit()
    finally:
        con.close()
    script = '''
import sys
from luxpower import db
con = db.connect(sys.argv[1])
def trace(sql):
    if sql.strip().upper().startswith('CREATE VIEW V_OPTIMIZER_HISTORY_CSV'):
        print('between-drop-and-create', flush=True)
        sys.stdin.readline()
con.set_trace_callback(trace)
db.migrate_v4(con)
'''
    proc = subprocess.Popen([sys.executable, '-c', script, path], cwd=ROOT,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env=dict(os.environ, PYTHONPATH=os.path.join(ROOT, "src")),
                            text=True)
    lines_q: queue.Queue[str] = queue.Queue()

    def _read_marker() -> None:
        assert proc.stdout is not None
        lines_q.put(proc.stdout.readline())

    reader = threading.Thread(target=_read_marker, daemon=True)
    reader.start()
    try:
        try:
            marker = lines_q.get(timeout=15)
        except queue.Empty:
            raise AssertionError('migration never reached interruption point') from None
        reader.join(timeout=5)
        assert marker.strip() == 'between-drop-and-create'
        proc.kill()
        proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=15)
        reader.join(timeout=5)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
    # After TerminateProcess/SIGKILL mid-write, the WAL is hot and requires a
    # read-write open to perform SQLite WAL crash recovery before ?mode=ro reads.
    # Use bounded retry for transient Windows handle-release `disk I/O error` (#191).
    assert _wait_for_wal_recovery(path) == 3
    assert _version(path, readonly=False) == 3
    assert _view_columns(path, readonly=False) == []
    res = _run('migrate', '--db', path)
    assert res.returncode == 0, res.stderr
    assert _version(path) == ldb.SCHEMA_VERSION
    rows = ldb.history_rows(path)
    assert len(rows) == 1 and rows[0]['physical_soc'] == 68
    assert rows[0]['expected_soc_1530'] is None


def test_wait_for_wal_recovery_retries_transient_disk_io_error_and_closes_handles(tmp_path):
    """#191: transient disk I/O error is retried cleanly; non-transient errors fail fast."""
    path = _store_at(tmp_path, 3)
    calls = []
    sleeps = []
    closed = []

    class _FakeCon:
        def __init__(self, fail_exc):
            self._fail_exc = fail_exc

        def execute(self, _sql):
            if self._fail_exc is not None:
                raise self._fail_exc
            return type("_Cur", (), {"fetchone": staticmethod(lambda: (3,))})()

        def close(self):
            closed.append(True)

    def flaky_connect(_p):
        calls.append(1)
        if len(calls) < 3:
            return _FakeCon(sqlite3.OperationalError("disk I/O error"))
        return _FakeCon(None)

    assert _wait_for_wal_recovery(
        path,
        max_attempts=5,
        delay_s=0.01,
        connect_fn=flaky_connect,
        sleep_fn=sleeps.append,
    ) == 3
    assert len(calls) == 3
    assert sleeps == [0.01, 0.01]
    assert len(closed) == 3

    fatal_calls = []

    def fatal_connect(_p):
        fatal_calls.append(1)
        raise sqlite3.OperationalError("database disk image is malformed")

    with pytest.raises(sqlite3.OperationalError, match="malformed"):
        _wait_for_wal_recovery(
            path,
            max_attempts=5,
            delay_s=0.01,
            connect_fn=fatal_connect,
            sleep_fn=sleeps.append,
        )
    assert len(fatal_calls) == 1


def test_the_cli_rejects_an_unknown_action(tmp_path):
    path = _store_at(tmp_path, ldb.SCHEMA_VERSION)
    res = _run("downgrade", "--db", path)
    assert res.returncode != 0
    assert "invalid choice" in res.stderr.lower() or "usage" in res.stderr.lower()


def test_ro_helpers_handle_spaces_and_special_chars_via_rfc_uri(tmp_path):
    special_dir = tmp_path / "dir with space#1"
    special_dir.mkdir()
    path = _store_at(special_dir, ldb.SCHEMA_VERSION)
    assert _version(path) == ldb.SCHEMA_VERSION
    assert "expected_soc_1530" in _view_columns(path)


def test_version_subcommand_opens_store_readonly(tmp_path):
    """#117: `python -m luxpower.db version` must succeed on a read-only database."""
    path = _store_at(tmp_path, ldb.SCHEMA_VERSION)
    # Switch to DELETE journal mode so no -shm/-wal creation is needed on a 0o444 dir/file.
    con = sqlite3.connect(path)
    try:
        con.execute("pragma journal_mode = DELETE")
        con.commit()
    finally:
        con.close()
    os.chmod(path, 0o444)
    try:
        res = _run("version", "--db", path)
        assert res.returncode == 0, res.stderr
        assert f"schema v{ldb.SCHEMA_VERSION}" in res.stdout
    finally:
        os.chmod(path, 0o644)

