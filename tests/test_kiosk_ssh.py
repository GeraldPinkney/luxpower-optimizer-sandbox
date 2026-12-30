"""Unit tests for the shared atomic kiosk SSH HTML publisher (Issue #11)."""

from __future__ import annotations

import json
import subprocess
import types

import pytest

from luxpower import logging as lp_log
from luxpower import post_analysis as pa
from luxpower import solar_page as sp
from luxpower.clients import kiosk_ssh

PAGE = "<!DOCTYPE html>\n<html><body>kiosk</body></html>\n"


@pytest.fixture(autouse=True)
def isolated_kiosk(tmp_path, monkeypatch):
    """Keep kiosk SSH tests isolated from live env vars and logs."""
    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LUXPOWER_LOG", str(tmp_path / "luxpower.log"))
    monkeypatch.delenv("LUXPOWER_SECRETS_DIR", raising=False)
    for var in (
        "KIOSK_ENV_FILE",
        "KIOSK_SSH_HOST",
        "KIOSK_SSH_KEY",
        "KIOSK_REMOTE_PATH",
        "KIOSK_PERF_REMOTE_PATH",
        "KIOSK_KNOWN_HOSTS",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(sp, "KIOSK_ENV_FILE", str(tmp_path / "absent.env"))
    return tmp_path


def _read_log_events(tmp_path):
    log_file = tmp_path / "luxpower.log"
    if not log_file.exists():
        return []
    return [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_build_ssh_command_legacy_unpinned_uses_accept_new():
    argv = kiosk_ssh.build_ssh_command(
        "hermes@192.168.178.56",
        "/secrets/id_ed25519",
        ".local/share/kitchen-display/solar.html",
    )
    assert argv[0] == "ssh"
    assert "-i" in argv and "/secrets/id_ed25519" in argv
    assert "BatchMode=yes" in argv
    assert "StrictHostKeyChecking=accept-new" in argv
    assert not any(arg.startswith("UserKnownHostsFile=") for arg in argv)
    assert argv[-2] == "hermes@192.168.178.56"
    remote = argv[-1]
    assert "mkdir -p" in remote and "cat > " in remote and "mv " in remote


def test_build_ssh_command_with_known_hosts_pins_strictly():
    argv = kiosk_ssh.build_ssh_command(
        "hermes@192.168.178.56",
        "/secrets/id_ed25519",
        ".local/share/kitchen-display/solar.html",
        known_hosts="/secrets/known_hosts",
    )
    assert "StrictHostKeyChecking=yes" in argv
    assert "StrictHostKeyChecking=accept-new" not in argv
    assert "UserKnownHostsFile=/secrets/known_hosts" in argv
    assert "GlobalKnownHostsFile=none" in argv
    assert "UpdateHostKeys=no" in argv
    assert "BatchMode=yes" in argv


def test_load_kiosk_env_detects_secrets_dir_known_hosts_only_when_present(tmp_path, monkeypatch):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    monkeypatch.setenv("LUXPOWER_SECRETS_DIR", str(secrets))

    # Absent known_hosts -> stays None (legacy accept-new)
    cfg = kiosk_ssh.load_kiosk_env(str(tmp_path / "absent.env"))
    assert cfg["KIOSK_KNOWN_HOSTS"] is None

    # Present known_hosts -> auto-detected
    kh = secrets / "known_hosts"
    kh.write_text("192.168.178.56 ssh-ed25519 AAAA\n", encoding="utf-8")
    cfg_present = kiosk_ssh.load_kiosk_env(str(tmp_path / "absent.env"))
    assert cfg_present["KIOSK_KNOWN_HOSTS"] == str(kh)

    # Explicit empty env var disables pinning
    monkeypatch.setenv("KIOSK_KNOWN_HOSTS", "")
    cfg_disabled = kiosk_ssh.load_kiosk_env(str(tmp_path / "absent.env"))
    assert cfg_disabled["KIOSK_KNOWN_HOSTS"] == str(kh)  # empty string in os.environ falls through

    # Explicit KIOSK_KNOWN_HOSTS in env overrides secrets dir
    custom_kh = tmp_path / "custom_known_hosts"
    custom_kh.write_text("192.168.178.56 ssh-ed25519 AAAA\n", encoding="utf-8")
    monkeypatch.setenv("KIOSK_KNOWN_HOSTS", str(custom_kh))
    cfg_override = kiosk_ssh.load_kiosk_env(str(tmp_path / "absent.env"))
    assert cfg_override["KIOSK_KNOWN_HOSTS"] == str(custom_kh)


def test_publish_html_fails_closed_when_configured_known_hosts_is_missing(tmp_path, monkeypatch, capsys):
    key = tmp_path / "id_ed25519"
    key.write_text("PRIVATE KEY\n", encoding="utf-8")
    missing_kh = str(tmp_path / "missing_known_hosts")

    called = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: called.append((a, k)))

    ok = kiosk_ssh.publish_html(
        PAGE,
        host="hermes@192.168.178.56",
        key=str(key),
        remote_path=".local/share/kitchen-display/solar.html",
        known_hosts=missing_kh,
        success_event="solar_page_published",
        failure_event="solar_page_publish_failed",
        warn_stderr_prefix="Warning: solar page publish failed",
    )

    assert ok is False
    assert called == [], "missing configured known_hosts must fail closed before spawning ssh"
    assert "known_hosts" in capsys.readouterr().err
    events = _read_log_events(tmp_path)
    assert any(e["event"] == "solar_page_publish_failed" for e in events)


def test_post_analysis_publish_performance_page_uses_shared_publisher(tmp_path, monkeypatch):
    key = tmp_path / "id_ed25519"
    key.write_text("PRIVATE KEY\n", encoding="utf-8")
    kh = tmp_path / "known_hosts"
    kh.write_text("192.168.178.56 ssh-ed25519 AAAA\n", encoding="utf-8")

    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)

    ok = pa.publish_performance_page(
        PAGE,
        env={
            "KIOSK_SSH_HOST": "pi@10.0.0.5",
            "KIOSK_SSH_KEY": str(key),
            "KIOSK_PERF_REMOTE_PATH": ".local/share/kitchen-display/performance.html",
            "KIOSK_KNOWN_HOSTS": str(kh),
        },
    )
    assert ok is True
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert "StrictHostKeyChecking=yes" in argv
    assert f"UserKnownHostsFile={kh}" in argv
    assert argv[-2] == "pi@10.0.0.5"
    assert "performance.html.tmp" in argv[-1]
    assert kwargs["input"] == PAGE.encode("utf-8")
    events = _read_log_events(tmp_path)
    assert any(e["event"] == "performance_page_published" for e in events)


def test_post_analysis_publish_handles_timeout_and_nonzero_exit_quietly(tmp_path, monkeypatch, capsys):
    key = tmp_path / "id_ed25519"
    key.write_text("PRIVATE KEY\n", encoding="utf-8")
    env = {"KIOSK_SSH_HOST": "pi@10.0.0.5", "KIOSK_SSH_KEY": str(key)}

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **k: types.SimpleNamespace(returncode=255, stdout=b"", stderr=b"Permission denied"),
    )
    assert pa.publish_performance_page(PAGE, env=env) is False
    assert capsys.readouterr().err == "", "post_analysis logs failures instead of printing to stderr"

    def boom(argv, **k):
        raise subprocess.TimeoutExpired(argv, 30)

    monkeypatch.setattr(subprocess, "run", boom)
    assert pa.publish_performance_page(PAGE, env=env) is False
    assert capsys.readouterr().err == ""
    events = [e for e in _read_log_events(tmp_path) if e["event"] == "performance_page_publish_failed"]
    assert len(events) == 2
    assert all(e["level"] == "WARNING" for e in events)


def test_stdlib_logging_not_shadowed_by_luxpower_logging():
    import logging as stdlib_logging

    assert hasattr(stdlib_logging, "getLogger")
    assert hasattr(lp_log, "log_event")


# --- Issue #110: validate SSH host and separate options with `--` ---------------


@pytest.mark.parametrize(
    "bad_host",
    [
        "",
        "   ",
        "-oProxyCommand=id",
        "--help",
        "pi@10.0.0.5 extra",
        "pi@10.0.0.5\n",
        "pi@10.0.0.5\x00",
        "pi@-oProxyCommand=id",
        "-user@10.0.0.5",
        "@10.0.0.5",
        "pi@",
    ],
)
def test_build_ssh_command_rejects_unsafe_hosts(bad_host):
    """#110: unsafe hosts (leading -, empty, whitespace, control chars) raise ValueError."""
    with pytest.raises(ValueError, match="invalid ssh host"):
        kiosk_ssh.build_ssh_command(bad_host, "/tmp/id_ed25519", "/var/www/page.html")


@pytest.mark.parametrize(
    "valid_host",
    ["kiosk.local", "pi@10.0.0.5", "[::1]", "pi@[2001:db8::1]", "2001:db8::1"],
)
def test_build_ssh_command_accepts_valid_hosts_and_inserts_double_dash(valid_host):
    """#110: valid hosts are preceded by `--` while preserving argv[-2] == host."""
    argv = kiosk_ssh.build_ssh_command(valid_host, "/tmp/id_ed25519", "/var/www/page.html")
    assert argv[-3] == "--"
    assert argv[-2] == valid_host


def test_publish_html_catches_invalid_host_logs_and_never_runs_ssh(tmp_path, monkeypatch, capsys):
    """#110: publish_html catches ValueError on unsafe host, logs failure_event, returns False."""
    key = tmp_path / "id_ed25519"
    key.write_text("PRIVATE KEY\n", encoding="utf-8")

    def _must_not_run(*_args, **_kwargs):
        raise AssertionError("ssh must never be spawned for an invalid host")

    monkeypatch.setattr(subprocess, "run", _must_not_run)
    ok = kiosk_ssh.publish_html(
        PAGE,
        host="-oProxyCommand=touch /tmp/pwned",
        key=str(key),
        remote_path="/var/www/page.html",
        success_event="kiosk_ok",
        failure_event="kiosk_bad_host",
        warn_stderr_prefix="Warning: kiosk publish failed",
    )
    assert ok is False
    assert "Warning: kiosk publish failed" in capsys.readouterr().err
    events = _read_log_events(tmp_path)
    assert any(e["event"] == "kiosk_bad_host" for e in events)


def test_build_ssh_command_uses_mv_dashdash_and_quotes_known_hosts_spaces():
    """#183: remote mv must use -- and UserKnownHostsFile with spaces must be quoted."""
    argv = kiosk_ssh.build_ssh_command(
        "pi@kiosk.local",
        "/keys/id_ed25519",
        "/var/www/-weird.html",
        known_hosts="/path with spaces/known_hosts",
    )
    assert "mv -- " in argv[-1]
    assert 'UserKnownHostsFile="/path with spaces/known_hosts"' in argv
