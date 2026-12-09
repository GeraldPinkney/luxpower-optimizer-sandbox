"""TDD suite for Issue #8: container entrypoint supervisor, DB fail-loud gate, and Docker/compose/CI contracts."""

from __future__ import annotations

import os
import pathlib
import re
import signal
import sqlite3
import subprocess
import sys
import time

from luxpower import db as ldb

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _make_v5_db(db_file: pathlib.Path) -> None:
    con = sqlite3.connect(db_file)
    try:
        con.executescript(pathlib.Path(ldb.SCHEMA_PATH).read_text(encoding="utf-8"))
        con.executescript(pathlib.Path(ldb.PHASE2_SCHEMA_PATH).read_text(encoding="utf-8"))
        ldb.migrate_v4(con)
        ldb.migrate_v5(con)
        con.executescript(pathlib.Path(ldb.SCHEMA_V5_PATH).read_text(encoding="utf-8"))
        con.execute("PRAGMA user_version = 5")
        con.commit()
    finally:
        con.close()


# --------------------------------------------------------------------------- DB readiness gate


def test_check_db_ready_fails_loud_on_missing_old_corrupt_dir_empty_or_newer_db(tmp_path):
    from luxpower import entrypoint as ep

    # 1. Absent DB -> fail loud without creating the file
    absent = tmp_path / "absent.db"
    ok, msg = ep.check_db_ready(str(absent))
    assert ok is False
    assert "missing" in msg.lower()
    assert not absent.exists(), "check_db_ready must never auto-create luxpower.db"

    # 2. Directory path -> fail loud clearly
    dir_path = tmp_path / "a_dir"
    dir_path.mkdir()
    ok_dir, msg_dir = ep.check_db_ready(str(dir_path))
    assert ok_dir is False
    assert "directory" in msg_dir.lower()

    # 3. 0-byte empty file -> user_version 0 -> fail loud
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    ok_empty, msg_empty = ep.check_db_ready(str(empty))
    assert ok_empty is False
    assert "v0" in msg_empty

    # 4. Unmigrated v5 DB -> fail loud without auto-migrating
    v5_db = tmp_path / "v5.db"
    _make_v5_db(v5_db)
    ok_v5, msg_v5 = ep.check_db_ready(str(v5_db))
    assert ok_v5 is False
    assert "v5" in msg_v5 and f"v{ldb.SCHEMA_VERSION}" in msg_v5
    con = sqlite3.connect(v5_db)
    try:
        assert ldb.schema_version(con) == 5, "check_db_ready must never auto-migrate"
    finally:
        con.close()

    # 5. Newer schema (v99) -> fail loud without claiming migration is needed
    newer_db = tmp_path / "v99.db"
    con = ldb.connect(str(newer_db))
    try:
        ldb.ensure_schema(con)
        con.execute("PRAGMA user_version = 99")
        con.commit()
    finally:
        con.close()
    ok_new, msg_new = ep.check_db_ready(str(newer_db))
    assert ok_new is False
    assert "newer" in msg_new.lower() and "v99" in msg_new

    # 6. Corrupt / non-SQLite file -> fail loud
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"definitely not sqlite3 bytes")
    ok_bad, msg_bad = ep.check_db_ready(str(corrupt))
    assert ok_bad is False
    assert msg_bad

    # 7. Current v6 DB -> ready (and works through a symlink on POSIX)
    v6_db = tmp_path / "v6.db"
    con = ldb.connect(str(v6_db))
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()
    ok_v6, msg_v6 = ep.check_db_ready(str(v6_db))
    assert ok_v6 is True
    assert f"v{ldb.SCHEMA_VERSION}" in msg_v6
    if sys.platform != "win32":
        link = tmp_path / "link_v6.db"
        os.symlink(v6_db, link)
        assert ep.check_db_ready(str(link))[0] is True


# --------------------------------------------------------------------------- Subcommands & safety


def test_entrypoint_rejects_execute_flag_and_delegates_subcommands(monkeypatch):
    from luxpower import entrypoint as ep

    seen: list[list[str]] = []

    def fake_run(argv: list[str]) -> int:
        seen.append(list(argv))
        return 0

    monkeypatch.setattr(ep, "_run_child_once", fake_run)

    # --execute MUST be rejected loudly before any child invocation
    assert ep.main(["run", "luxpower_sim_pass1", "--execute"]) == 2
    assert ep.main(["run", "--execute", "luxpower_sim_pass1"]) == 2
    assert ep.main(["run", "luxpower_sim_pass1", "--execute=true"]) == 2
    # Unsupported flags and bad arity on `run` rejected cleanly
    assert ep.main(["run"]) == 2
    assert ep.main(["run", "--db", "/tmp/x.db", "ha_sync"]) == 2
    assert ep.main(["run", "--schedule", "s.json", "ha_sync"]) == 2
    assert ep.main(["run", "ha_sync", "watch"]) == 2
    assert seen == []

    # Help exits 0 without running any child
    assert ep.main(["--help"]) == 0
    assert ep.main(["run", "--help"]) == 0
    assert seen == []

    # Valid subcommands dispatch to exact targets
    assert ep.main(["migrate"]) == 0
    assert ep.main(["migrate", "--create"]) == 0
    assert ep.main(["preflight", "--json"]) == 0
    assert ep.main(["catchup", "--json"]) == 0
    assert ep.main(["run", "ha_sync"]) == 0
    assert ep.main(["run", "verify_daily_catchup", "--prune"]) == 0

    assert len(seen) == 6
    assert seen[0][:4] == [sys.executable, "-m", "luxpower.db", "migrate"]
    assert seen[1][:5] == [sys.executable, "-m", "luxpower.db", "migrate", "--create"]
    assert seen[2][1].endswith("trial_preflight.py") and seen[2][2:] == ["--json"]
    assert seen[3][1].endswith("verify_daily_catchup.py") and seen[3][2:] == ["--json"]
    assert seen[4][1].endswith("job_runner.py") and seen[4][2:] == ["ha_sync"]
    assert seen[5][1].endswith("job_runner.py") and seen[5][2:] == ["--prune", "verify_daily_catchup"]


def test_serve_fails_loud_when_db_missing(tmp_path, monkeypatch):
    from luxpower import entrypoint as ep

    absent = tmp_path / "missing.db"
    monkeypatch.setenv("LUXPOWER_DB", str(absent))
    rc = ep.main(["serve"])
    assert rc == 2
    assert not absent.exists()


def test_supervisor_tears_down_sibling_on_crash_handles_spawn_error_and_sigterm(tmp_path, monkeypatch):
    from luxpower import entrypoint as ep

    # 0. Signal return-code normalization (POSIX 128 + signum)
    assert ep._normalize_child_crash_code(-9) == 137
    assert ep._normalize_child_crash_code(-15) == 143
    assert ep._normalize_child_crash_code(0) == 1
    assert ep._normalize_child_crash_code(7) == 7

    # 1. If one child crashes (exit 7), supervisor terminates sibling and returns 7
    crash_cmd = [sys.executable, "-c", "import sys, time; time.sleep(0.15); sys.exit(7)"]
    sleep_cmd = [sys.executable, "-c", "import time; time.sleep(30)"]
    t0 = time.monotonic()
    rc = ep.supervise_processes(
        [("crasher", crash_cmd), ("sleeper", sleep_cmd)],
        poll_interval=0.05,
        shutdown_timeout=3.0,
    )
    elapsed = time.monotonic() - t0
    assert rc == 7
    assert elapsed < 5.0, "supervisor must terminate sibling promptly instead of waiting 30s"

    # 2. If a child exits 0 unexpectedly while serving, supervisor still exits non-zero (1)
    early_ok_cmd = [sys.executable, "-c", "import time; time.sleep(0.15)"]
    rc_early = ep.supervise_processes(
        [("early", early_ok_cmd), ("sleeper", sleep_cmd)],
        poll_interval=0.05,
        shutdown_timeout=3.0,
    )
    assert rc_early == 1

    # 3. Spawn failure on second child terminates first child cleanly and returns 2
    t1 = time.monotonic()
    rc_spawn = ep.supervise_processes(
        [("sleeper", sleep_cmd), ("missing", ["/nonexistent/binary/luxpower-xyz-999"])],
        poll_interval=0.05,
        shutdown_timeout=3.0,
    )
    assert rc_spawn == 2
    assert time.monotonic() - t1 < 5.0

    # 4. SIGTERM arriving DURING post-crash sibling teardown must NOT mask crash exit code as 0
    if sys.platform != "win32":
        real_term = ep._terminate_children

        def term_with_late_sigterm(running, *, shutdown_timeout):
            os.kill(os.getpid(), signal.SIGTERM)
            real_term(running, shutdown_timeout=shutdown_timeout)

        monkeypatch.setattr(ep, "_terminate_children", term_with_late_sigterm)
        rc_race = ep.supervise_processes(
            [("crasher", crash_cmd), ("sleeper", sleep_cmd)],
            poll_interval=0.05,
            shutdown_timeout=3.0,
        )
        assert rc_race == 7
        monkeypatch.undo()

        # 5. Clean SIGTERM propagation via subprocess driver invoking supervise_processes
        driver = (
            "import pathlib, sys\n"
            f"sys.path.insert(0, {str(REPO_ROOT / 'src')!r})\n"
            "from luxpower import entrypoint as ep\n"
            f"ready = pathlib.Path({str(tmp_path / 'sup.ready')!r})\n"
            "ready.write_text('ok', encoding='utf-8')\n"
            "sleeper = [sys.executable, '-c', 'import signal, time; "
            "signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(SystemExit(0))); "
            "time.sleep(30)']\n"
            "sys.exit(ep.supervise_processes([('a', sleeper), ('b', sleeper)], poll_interval=0.05, shutdown_timeout=3.0))\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", driver],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 5.0
            while not (tmp_path / "sup.ready").exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert (tmp_path / "sup.ready").exists()
            time.sleep(0.25)
            proc.send_signal(signal.SIGTERM)
            rc_term = proc.wait(timeout=5)
            assert rc_term == 0
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()


# --------------------------------------------------------------------------- Packaging & Compose contracts


def test_dockerfile_dockerignore_compose_and_release_ci_safety_contracts():
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
    compose = (REPO_ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8")
    env_example = (REPO_ROOT / "deploy" / ".env.example").read_text(encoding="utf-8")
    release_wf = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")

    # Dockerfile invariants
    assert "python:3.13-slim" in dockerfile
    assert "ca-certificates" in dockerfile
    assert "tzdata" in dockerfile
    assert "openssh-client" in dockerfile
    assert "UpdateHostKeys no" in dockerfile
    assert "supercronic" in dockerfile
    assert "--checksum=sha256:" in dockerfile
    assert "UV_PYTHON_DOWNLOADS=never" in dockerfile
    assert "ARG GIT_SHA" in dockerfile
    assert "LUXPOWER_GIT_SHA" in dockerfile
    assert "TZ=Europe/London" in dockerfile
    assert "PYTHONDONTWRITEBYTECODE=1" in dockerfile
    assert "HEALTHCHECK" in dockerfile
    assert re.search(r"(?m)^USER\s+\S+", dockerfile), "Dockerfile must switch to a non-root USER"
    assert not re.search(r"(?m)^USER\s+(root|0)\b", dockerfile), "Dockerfile USER must not be root"
    assert "--execute" not in dockerfile

    # .dockerignore invariants (including recursive **/ exclusions)
    for excluded in (".git", "**/.env", "**/*.env", "logs", "backups", "tests", "**/__pycache__", "**/*.py[cod]"):
        assert excluded in dockerignore, f".dockerignore must exclude {excluded}"

    # deploy/docker-compose.yml invariants
    assert "read_only: true" in compose
    assert "stop_grace_period:" in compose
    assert "tmpfs:" in compose and "/tmp" in compose
    assert "luxpower-monitor" in compose
    assert ":/data" in compose
    assert ":/config:ro" in compose
    assert ":/secrets:ro" in compose
    assert "LUXPOWER_STATUS_HOST=0.0.0.0" in compose or "LUXPOWER_STATUS_HOST: \"0.0.0.0\"" in compose or "LUXPOWER_STATUS_HOST: 0.0.0.0" in compose
    assert "restart: unless-stopped" in compose
    compose_code = "\n".join(
        ln for ln in compose.splitlines() if not ln.lstrip().startswith("#")
    )
    assert "IMAGE_TAG" in compose_code
    assert ":latest" not in compose_code, "docker-compose.yml must never deploy mutable :latest"
    assert "docker.sock" not in compose_code, "docker-compose.yml must never mount docker.sock"
    assert not re.search(r"(?m)^\s*ports:", compose_code), "status API must not publish LAN host ports:"
    assert "--execute" not in compose_code

    # deploy/.env.example documents pinned IMAGE_TAG and safe defaults
    assert "IMAGE_TAG=" in env_example
    assert "LUXPOWER_BANK_EPOCH=" in env_example
    assert "LUXPOWER_UID=" in env_example
    assert "LUXPOWER_GID=" in env_example

    # .github/workflows/release.yml enforces tests before push and multi-arch GHCR tags
    assert "test_fixture_integrity.py" in release_wf
    assert "test_repo_boundary.py" in release_wf
    assert "ruff check" in release_wf
    assert "mypy" in release_wf
    assert "pytest" in release_wf
    assert "-e EXPECTED_SHA" in release_wf
    assert "linux/amd64,linux/arm64" in release_wf
    assert "ghcr.io" in release_wf
    assert "--read-only" in release_wf
    assert "--execute" not in release_wf


def _find_workflow_block_indentation_errors(text: str, filename: str) -> list[str]:
    """Catch unindented heredoc/script lines inside GitHub Actions `run: |` / `run: >` blocks."""
    errors: list[str] = []
    in_run_block = False
    run_indent = 0
    heredoc_tag: str | None = None
    run_start_re = re.compile(r"^(\s*)run:\s*[|>][-+]?\s*$")
    heredoc_re = re.compile(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?\s*$")

    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not in_run_block:
            m = run_start_re.match(line)
            if m:
                in_run_block = True
                run_indent = len(m.group(1))
                heredoc_tag = None
            continue

        if not stripped:
            continue

        indent = len(line) - len(line.lstrip(" "))
        if heredoc_tag is not None:
            if indent <= run_indent:
                errors.append(
                    f"{filename}:{lineno}: under-indented line inside `{heredoc_tag}` heredoc "
                    f"(indent {indent} <= run: indent {run_indent})"
                )
            if stripped == heredoc_tag:
                heredoc_tag = None
            continue

        if indent <= run_indent:
            # Exiting the YAML block scalar; a column-0 non-comment line that isn't a YAML key is invalid
            if indent == 0 and not stripped.startswith("#") and not re.match(r"^[A-Za-z0-9_-]+\s*:", stripped):
                errors.append(f"{filename}:{lineno}: invalid column-0 line after run: block: {stripped!r}")
            in_run_block = False
            m = run_start_re.match(line)
            if m:
                in_run_block = True
                run_indent = len(m.group(1))
            continue

        hm = heredoc_re.search(line)
        if hm:
            heredoc_tag = hm.group(1)

    if heredoc_tag is not None:
        errors.append(f"{filename}: unclosed heredoc `{heredoc_tag}` inside run: block")
    return errors


def test_docker_gitignore_and_workflow_yaml_hygiene():
    # 1. Dockerfile must never declare global ARG TARGETARCH/TARGETOS before the first FROM
    dockerfile_lines = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()
    for lineno, line in enumerate(dockerfile_lines, start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if re.match(r"(?i)^FROM\s+", stripped):
            break
        assert not re.match(r"(?i)^ARG\s+(TARGETARCH|TARGETOS|TARGETPLATFORM|BUILDPLATFORM)\b", stripped), (
            f"Dockerfile:{lineno} must not shadow predefined BuildKit arg before first FROM: {stripped!r}"
        )

    # 2. .gitignore must ignore deploy/.env while keeping deploy/.env.example tracked
    gitignore_lines = {
        ln.strip() for ln in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    }
    assert "deploy/.env" in gitignore_lines
    assert "!deploy/.env.example" in gitignore_lines

    # 3. GitHub Actions workflows must keep `run: |` heredocs indented deeper than `run:`
    broken_wf = "      - name: bad\n        run: |\n          python3 - <<'PY'\nimport os\nPY\n"
    assert _find_workflow_block_indentation_errors(broken_wf, "<synthetic>")

    workflow_files = sorted((REPO_ROOT / ".github" / "workflows").glob("*.y*ml"))
    assert workflow_files, "expected GitHub Actions workflow files"
    violations: list[str] = []
    for wf in workflow_files:
        rel = wf.relative_to(REPO_ROOT).as_posix()
        violations.extend(_find_workflow_block_indentation_errors(wf.read_text(encoding="utf-8"), rel))
    assert violations == [], "Workflow YAML block-scalar indentation errors:\n" + "\n".join(violations)


# --------------------------------------------------------------------------- Issue #35: SQLite online backup


def test_backup_db_creates_verified_snapshot_and_leaves_v5_source_untouched(tmp_path, monkeypatch):
    import datetime as dt

    import pytest

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    src_db = data_dir / "luxpower.db"
    _make_v5_db(src_db)

    # Keep an active WAL writer open with uncheckpointed committed frames across backup_db()
    writer = sqlite3.connect(src_db)
    try:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("INSERT INTO bank_epoch (epoch, starts_on, notes) VALUES ('old_bank', '2026-01-01', 'seed')")
        writer.commit()

        fixed_now = dt.datetime(2026, 12, 8, 12, 30, 45, tzinfo=dt.UTC)
        monkeypatch.setenv("LUXPOWER_DATA_DIR", str(data_dir))
        monkeypatch.delenv("LUXPOWER_BACKUP_DIR", raising=False)

        # 1. Default destination under <data>/backups/luxpower.db.bak.<ts>
        info = ldb.backup_db(str(src_db), now=fixed_now)
        dest = pathlib.Path(info["path"])
        assert dest == data_dir / "backups" / "luxpower.db.bak.20261208T123045Z"
        assert dest.is_file()
        assert info["bytes"] == dest.stat().st_size > 0
        assert info["user_version"] == 5

        # Verify uncheckpointed WAL row and PRAGMA quick_check landed in the snapshot
        bcon = sqlite3.connect(f"{dest.as_uri()}?mode=ro", uri=True)
        try:
            assert bcon.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            assert bcon.execute("PRAGMA user_version").fetchone()[0] == 5
            rows = bcon.execute("SELECT epoch FROM bank_epoch").fetchall()
            assert {r[0] for r in rows} == {"old_bank", "unassigned"}
        finally:
            bcon.close()

        # Source DB must still be v5 (never auto-migrated)
        scon = sqlite3.connect(f"{src_db.as_uri()}?mode=ro", uri=True)
        try:
            assert scon.execute("PRAGMA user_version").fetchone()[0] == 5
        finally:
            scon.close()

        # 2. Labelled snapshot keeps canonical luxpower.db.bak. prefix
        info_lbl = ldb.backup_db(str(src_db), label="pre-v6", now=fixed_now)
        dest_lbl = pathlib.Path(info_lbl["path"])
        assert dest_lbl == data_dir / "backups" / "luxpower.db.bak.20261208T123045Z-pre-v6"
        assert dest_lbl.is_file()

        # 3. Explicit output_path works and rejects combining with label
        custom_out = tmp_path / "custom" / "snap.db"
        info_out = ldb.backup_db(str(src_db), output_path=str(custom_out), now=fixed_now)
        assert pathlib.Path(info_out["path"]) == custom_out and custom_out.is_file()
        with pytest.raises(ValueError):
            ldb.backup_db(str(src_db), output_path=str(tmp_path / "x.db"), label="pre-v6", now=fixed_now)

        # 4. Same-second collision refuses to silently overwrite an existing snapshot
        with pytest.raises(FileExistsError):
            ldb.backup_db(str(src_db), label="pre-v6", now=fixed_now)

        # 5. Invalid labels rejected (path traversal, spaces, trailing newline, ignored sidecar/tmp suffixes)
        for bad_label in ("../escape", "bad label", "a/b", "", "pre-v6\n", "foo.tmp", "a.tmp.b", "snap-wal"):
            with pytest.raises(ValueError):
                ldb.backup_db(str(src_db), label=bad_label, now=fixed_now)

        # 6. Temp file cleanup exercised when os.replace fails after backup completes
        replace_fail_dir = tmp_path / "replace_fail"

        def _boom_replace(_src: str, _dst: str) -> None:
            raise PermissionError("simulated rename failure")

        monkeypatch.setattr(ldb.os, "replace", _boom_replace)
        with pytest.raises(PermissionError):
            ldb.backup_db(str(src_db), dest_dir=str(replace_fail_dir), now=fixed_now)
        assert replace_fail_dir.is_dir() and list(replace_fail_dir.iterdir()) == []
        monkeypatch.undo()
    finally:
        writer.close()

    # 7. Missing source fails loud without creating the DB
    absent = tmp_path / "missing.db"
    with pytest.raises(FileNotFoundError):
        ldb.backup_db(str(absent), now=dt.datetime(2026, 12, 8, 12, 30, 45, tzinfo=dt.UTC))
    assert not absent.exists()

    # 8. 0-byte source fails loud (never produces a 4096-byte empty v0 backup)
    zero_db = tmp_path / "empty.db"
    zero_db.write_bytes(b"")
    with pytest.raises(sqlite3.DatabaseError, match="empty"):
        ldb.backup_db(str(zero_db), dest_dir=str(tmp_path / "zero_out"))
    assert not (tmp_path / "zero_out").exists()

    # 9. Corrupt source fails loud and leaves zero .tmp.* leftovers
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a sqlite database")
    out_dir = tmp_path / "corrupt_out"
    with pytest.raises(sqlite3.Error):
        ldb.backup_db(str(corrupt), dest_dir=str(out_dir))
    if out_dir.exists():
        assert list(out_dir.iterdir()) == []


def test_entrypoint_backup_subcommand_cli_and_pending_v5_preflight_end_to_end(tmp_path, monkeypatch, capsys):
    from luxpower import entrypoint as ep
    from luxpower import preflight as pf

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    src_db = data_dir / "luxpower.db"
    _make_v5_db(src_db)

    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(data_dir))
    monkeypatch.setenv("LUXPOWER_DB", str(src_db))
    monkeypatch.delenv("LUXPOWER_BACKUP_DIR", raising=False)

    # Help, --execute rejection, and mutually exclusive --label + --output rejection
    assert ep.main(["backup", "--help"]) == 0
    assert "backup" in capsys.readouterr().out.lower()
    assert ep.main(["backup", "--execute"]) == 2
    assert ep.main(["backup", "--label", "pre-v6", "--output", str(tmp_path / "x.db")]) == 2
    capsys.readouterr()

    # Before snapshot: preflight sees pending v5->v6 with no backup -> FAIL
    state_before = pf.collect(
        db_path=str(src_db),
        log_path=str(tmp_path / "absent.log"),
        cron_path=str(REPO_ROOT / "config" / "schedule.json"),
        env={},
    )
    assert state_before["backup_age_h"] is None
    jobs_before = next(c for c in pf.evaluate(state_before, "2026-12-08T12:00:00+00:00").checks if c.key == "jobs")
    assert jobs_before.status == "FAIL"
    assert "snapshot" in jobs_before.detail

    # Run `entrypoint.py backup --label pre-v6`
    rc = ep.main(["backup", "--label", "pre-v6"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "luxpower.db.bak." in out and "pre-v6" in out

    # Immediately after snapshot: preflight finds snapshot in <data>/backups and passes jobs check
    state_after = pf.collect(
        db_path=str(src_db),
        log_path=str(tmp_path / "absent.log"),
        cron_path=str(REPO_ROOT / "config" / "schedule.json"),
        env={},
    )
    assert state_after["backup_age_h"] is not None
    assert state_after["backup_age_h"] < 1.0
    jobs_after = next(c for c in pf.evaluate(state_after, "2026-12-08T12:00:00+00:00").checks if c.key == "jobs")
    assert jobs_after.status == "OK", jobs_after.detail

    # Missing DB via CLI fails loud with exit code 2
    monkeypatch.setenv("LUXPOWER_DB", str(tmp_path / "does_not_exist.db"))
    assert ep.main(["backup"]) == 2
    assert not (tmp_path / "does_not_exist.db").exists()


# --------------------------------------------------------------------------- Issue #38: Graceful drain


def test_entrypoint_shutdown_timeout_and_lock_drain_contract(tmp_path, monkeypatch):
    import pytest

    from luxpower import entrypoint as ep

    # 1. Default shutdown timeout is 45s (< Compose stop_grace_period: 60s) and honors env override
    monkeypatch.delenv("LUXPOWER_SHUTDOWN_TIMEOUT_S", raising=False)
    assert ep.shutdown_timeout_s() == 45.0
    monkeypatch.setenv("LUXPOWER_SHUTDOWN_TIMEOUT_S", "30")
    assert ep.shutdown_timeout_s() == 30.0
    for bad in ("0", "-5", "abc"):
        monkeypatch.setenv("LUXPOWER_SHUTDOWN_TIMEOUT_S", bad)
        with pytest.raises(ValueError, match="LUXPOWER_SHUTDOWN_TIMEOUT_S"):
            ep.shutdown_timeout_s()
        assert ep.main(["serve"]) == 2
    monkeypatch.delenv("LUXPOWER_SHUTDOWN_TIMEOUT_S", raising=False)

    # Compose stop_grace_period and LUXPOWER_SHUTDOWN_TIMEOUT_S passthrough must align
    compose = (REPO_ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8")
    assert "stop_grace_period: 60s" in compose
    assert "LUXPOWER_SHUTDOWN_TIMEOUT_S" in compose

    # 2. wait_for_job_locks() deterministically detects a held lock until released via sentinel file
    locks_dir = tmp_path / "locks"
    locks_dir.mkdir()
    assert ep.wait_for_job_locks(str(locks_dir), timeout=0.5) == []

    ready = tmp_path / "lock.ready"
    release = tmp_path / "lock.release"
    holder = (
        "import pathlib, sys, time\n"
        f"sys.path.insert(0, {str(REPO_ROOT / 'src')!r})\n"
        "from luxpower import job_runner as jr\n"
        f"with jr.try_job_lock({str(locks_dir / 'pass1.lock')!r}) as ok:\n"
        "    assert ok\n"
        f"    pathlib.Path({str(ready)!r}).write_text('locked', encoding='utf-8')\n"
        f"    rel = pathlib.Path({str(release)!r})\n"
        "    deadline = time.monotonic() + 10.0\n"
        "    while not rel.exists() and time.monotonic() < deadline:\n"
        "        time.sleep(0.02)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", holder], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 5.0
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.exists()
        # While sentinel is absent, timeout reports the still-active job lock deterministically
        still_active = ep.wait_for_job_locks(str(locks_dir), timeout=0.06, poll_interval=0.02)
        assert still_active == ["pass1"]
        # Release the holder and confirm wait_for_job_locks returns [] cleanly
        release.write_text("go", encoding="utf-8")
        drained = ep.wait_for_job_locks(str(locks_dir), timeout=5.0, poll_interval=0.02)
        assert drained == []
        proc.wait(timeout=5.0)
    finally:
        release.write_text("go", encoding="utf-8")
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()


# --------------------------------------------------------------------------- Issue #39: Alert delivery visibility


def test_entrypoint_alert_delivery_warning_and_require_gate(tmp_path, monkeypatch, capsys):
    from luxpower import entrypoint as ep

    db_file = tmp_path / "luxpower.db"
    con = ldb.connect(str(db_file))
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()

    fake_sc = tmp_path / "supercronic"
    fake_sc.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_tab = tmp_path / "crontab"
    fake_tab.write_text("*/2 * * * * echo ok\n", encoding="utf-8")
    log_file = tmp_path / "luxpower.log"

    monkeypatch.setenv("LUXPOWER_DB", str(db_file))
    monkeypatch.setenv("LUXPOWER_LOG", str(log_file))
    monkeypatch.setenv("LUXPOWER_SUPERCRONIC_BIN", str(fake_sc))
    monkeypatch.setenv("LUXPOWER_CRONTAB_FILE", str(fake_tab))
    monkeypatch.delenv("LUXPOWER_HA_NOTIFY_SERVICE", raising=False)
    monkeypatch.delenv("LUXPOWER_ALERT_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("LUXPOWER_REQUIRE_ALERT_DELIVERY", raising=False)

    launched: list[list[str]] = []

    def fake_supervise(specs, **_kw):
        launched.append([name for name, _ in specs])
        return 0

    monkeypatch.setattr(ep, "supervise_processes", fake_supervise)

    # 1. Default warn-only mode: starts cleanly (rc=0) but emits loud WARNING to stderr + log
    assert ep.main(["serve"]) == 0
    err1 = capsys.readouterr().err
    assert "warning" in err1.lower()
    assert "LUXPOWER_HA_NOTIFY_SERVICE" in err1 and "LUXPOWER_ALERT_WEBHOOK_URL" in err1
    assert len(launched) == 1
    assert "alert_delivery_unconfigured" in log_file.read_text(encoding="utf-8")

    # 2. Fail-closed mode (LUXPOWER_REQUIRE_ALERT_DELIVERY=1): refuses to start (rc=2) without launching children
    monkeypatch.setenv("LUXPOWER_REQUIRE_ALERT_DELIVERY", "1")
    assert ep.main(["serve"]) == 2
    err2 = capsys.readouterr().err
    assert "LUXPOWER_REQUIRE_ALERT_DELIVERY" in err2 or "alert delivery" in err2.lower()
    assert len(launched) == 1

    # 3. Malformed webhook URL + LUXPOWER_REQUIRE_ALERT_DELIVERY=1 still fails closed without leaking URL
    monkeypatch.setenv("LUXPOWER_ALERT_WEBHOOK_URL", "ftp://secret.invalid/token123")
    assert ep.main(["serve"]) == 2
    err_bad = capsys.readouterr().err
    assert "invalid alert delivery" in err_bad.lower()
    assert "token123" not in err_bad
    assert len(launched) == 1
    monkeypatch.delenv("LUXPOWER_ALERT_WEBHOOK_URL", raising=False)

    # 4. Boolean aliases and invalid value for LUXPOWER_REQUIRE_ALERT_DELIVERY
    for truthy in ("1", "true", "TRUE", "yes", "on"):
        monkeypatch.setenv("LUXPOWER_REQUIRE_ALERT_DELIVERY", truthy)
        assert ep.require_alert_delivery() is True
    for falsy in ("", "0", "false", "FALSE", "no", "off"):
        monkeypatch.setenv("LUXPOWER_REQUIRE_ALERT_DELIVERY", falsy)
        assert ep.require_alert_delivery() is False
    monkeypatch.setenv("LUXPOWER_REQUIRE_ALERT_DELIVERY", "maybe")
    assert ep.main(["serve"]) == 2
    err_bool = capsys.readouterr().err
    assert "LUXPOWER_REQUIRE_ALERT_DELIVERY" in err_bool
    assert len(launched) == 1
    monkeypatch.setenv("LUXPOWER_REQUIRE_ALERT_DELIVERY", "1")

    # 5. With a valid HA notify channel + LUXPOWER_REQUIRE_ALERT_DELIVERY=1: starts cleanly with zero warning
    monkeypatch.setenv("LUXPOWER_HA_NOTIFY_SERVICE", "notify.mobile_app_phone")
    assert ep.main(["serve"]) == 0
    err3 = capsys.readouterr().err
    assert "LUXPOWER_HA_NOTIFY_SERVICE" not in err3
    assert len(launched) == 2

    # 6. Mixed 1 valid + 1 malformed channel under require gate: warns on invalid without leaking, still starts
    monkeypatch.setenv("LUXPOWER_ALERT_WEBHOOK_URL", "ftp://bad_secret/tok999")
    assert ep.main(["serve"]) == 0
    err_mixed = capsys.readouterr().err
    assert "invalid alert delivery" in err_mixed.lower()
    assert "tok999" not in err_mixed
    assert len(launched) == 3

    # 7. Valid webhook-only channel satisfies LUXPOWER_REQUIRE_ALERT_DELIVERY=1 with zero warning
    monkeypatch.delenv("LUXPOWER_HA_NOTIFY_SERVICE", raising=False)
    monkeypatch.setenv("LUXPOWER_ALERT_WEBHOOK_URL", "https://hooks.example.com/ok")
    assert ep.main(["serve"]) == 0
    err_wh = capsys.readouterr().err
    assert err_wh == ""
    assert len(launched) == 4

    # 8. Compose exposes LUXPOWER_REQUIRE_ALERT_DELIVERY and opt-in autoheal label (still zero docker.sock)
    compose = (REPO_ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8")
    assert "LUXPOWER_REQUIRE_ALERT_DELIVERY" in compose
    assert "autoheal=true" in compose
    assert "docker.sock" not in compose


# --- Issue #17: Comprehensive entrypoint coverage hardening ----------------------

def test_entrypoint_run_child_once_and_signal_escalation(monkeypatch, capsys):
    from luxpower import entrypoint as ep

    # _run_child_once happy path + OSError launch failure
    assert ep._run_child_once([sys.executable, "-c", "raise SystemExit(0)"]) == 0
    assert ep._run_child_once(["/nonexistent-binary-luxpower-12345"]) == 2
    assert "failed to launch" in capsys.readouterr().err

    # _signal_process_group fallback to kill() / terminate() when killpg raises OSError
    class _StubProc:
        pid = 999999

        def __init__(self, alive: bool = True) -> None:
            self.alive = alive
            self.terminated = 0
            self.killed = 0
            self.waited = 0

        def poll(self):
            return None if self.alive else 0

        def terminate(self):
            self.terminated += 1

        def kill(self):
            self.killed += 1
            self.alive = False

        def wait(self, timeout=None):
            self.waited += 1
            return 0

    if hasattr(os, "killpg"):
        monkeypatch.setattr(os, "killpg", lambda _pid, _sig: (_ for _ in ()).throw(OSError("no pg")))
    p1 = _StubProc()
    ep._signal_process_group(p1, signal.SIGTERM)
    assert p1.terminated == 1
    ep._signal_process_group(p1, getattr(signal, "SIGKILL", 9))
    assert p1.killed == 1

    # _terminate_children empty list (no-op) + stubborn child escalated through SIGTERM -> SIGKILL
    ep._terminate_children([], shutdown_timeout=0.1)

    stubborn = _StubProc(alive=True)
    ticks = iter([0.0, 1.0, 2.0, 10.0, 20.0])
    monkeypatch.setattr(ep.time, "monotonic", lambda: next(ticks, 30.0))
    monkeypatch.setattr(ep.time, "sleep", lambda _s: None)
    ep._terminate_children([("supercronic", stubborn)], shutdown_timeout=0.1)
    assert stubborn.terminated >= 1
    assert stubborn.killed == 1
    assert stubborn.waited == 1
    err = capsys.readouterr().err
    assert "escalating SIGKILL" in err


def test_entrypoint_supervise_empty_and_active_lock_drain_and_serve_errors(tmp_path, monkeypatch, capsys):
    from luxpower import entrypoint as ep
    from luxpower import job_runner as jr

    assert ep.supervise_processes([]) == 0

    # Active lock drain message when child exits unexpectedly
    class _InstantExitProc:
        pid = 12345

        def poll(self):
            return 3

        def terminate(self):
            pass

        def kill(self):
            pass

        def wait(self, timeout=None):
            return 3

    lock_calls = {"n": 0}

    def _fake_locks(_dir=None):
        lock_calls["n"] += 1
        return ["ha_sync"] if lock_calls["n"] == 1 else []

    monkeypatch.setattr(ep.subprocess, "Popen", lambda *a, **k: _InstantExitProc())
    monkeypatch.setattr(jr, "active_job_locks", _fake_locks)
    rc = ep.supervise_processes([("child", ["echo", "hi"])], poll_interval=0.02, shutdown_timeout=0.5)
    assert rc == 3
    assert "draining active job(s)" in capsys.readouterr().err

    # _cmd_serve argument & missing supercronic / crontab errors + main([]) / help
    assert ep._cmd_serve(["--unexpected"]) == 2
    assert "unexpected arguments" in capsys.readouterr().err

    db_file = tmp_path / "luxpower.db"
    con = ldb.connect(str(db_file))
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()
    monkeypatch.setenv("LUXPOWER_DB", str(db_file))
    monkeypatch.setenv("LUXPOWER_SUPERCRONIC_BIN", str(tmp_path / "no-such-supercronic"))
    assert ep._cmd_serve([]) == 2
    assert "supercronic binary not found" in capsys.readouterr().err

    fake_sc = tmp_path / "supercronic"
    fake_sc.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setenv("LUXPOWER_SUPERCRONIC_BIN", str(fake_sc))
    monkeypatch.setenv("LUXPOWER_CRONTAB_FILE", str(tmp_path / "missing.crontab"))
    assert ep._cmd_serve([]) == 2
    assert "crontab file missing" in capsys.readouterr().err

    assert ep.main(["--help"]) == 0
    assert "usage:" in capsys.readouterr().out.lower()
    assert ep.main(["unknown-subcommand"]) == 2
    assert "unknown command" in capsys.readouterr().err
