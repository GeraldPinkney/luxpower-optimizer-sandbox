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

