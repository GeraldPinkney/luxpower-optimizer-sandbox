"""Shared atomic SSH HTML publisher for the kitchen display Pi (stdlib only).

Streams a full HTML document over a single ``ssh`` invocation to a ``.tmp`` file
and atomically renames it into place so Chromium never observes a partial write.
Supports explicit ``known_hosts`` pinning for read-only Docker containers while
preserving legacy ``StrictHostKeyChecking=accept-new`` when unpinned.
"""

from __future__ import annotations

import os
import posixpath
import shlex
import subprocess
import sys
from typing import Any

from luxpower import config as _cfg
from luxpower import logging as _lplog

DEFAULT_KIOSK_SSH_HOST = _cfg.DEFAULT_KIOSK_SSH_HOST
DEFAULT_KIOSK_SSH_KEY = _cfg.DEFAULT_KIOSK_SSH_KEY
DEFAULT_KIOSK_REMOTE_PATH = ".local/share/kitchen-display/solar.html"
DEFAULT_KIOSK_PERF_REMOTE_PATH = ".local/share/kitchen-display/performance.html"
DEFAULT_CONNECT_TIMEOUT_S = 10
DEFAULT_SSH_TIMEOUT_S = 30


def load_kiosk_env(
    kiosk_env_file: str | None = None,
    *,
    env_module_value: str | None = None,
    key_module_value: str | None = None,
) -> dict[str, Any]:
    """Load kiosk SSH settings: defaults -> KIOSK_ENV_FILE -> os.environ."""
    values: dict[str, Any] = {
        "KIOSK_SSH_HOST": DEFAULT_KIOSK_SSH_HOST,
        "KIOSK_SSH_KEY": _cfg.kiosk_ssh_key(
            module_value=DEFAULT_KIOSK_SSH_KEY if key_module_value is None else key_module_value
        ),
        "KIOSK_REMOTE_PATH": DEFAULT_KIOSK_REMOTE_PATH,
        "KIOSK_PERF_REMOTE_PATH": DEFAULT_KIOSK_PERF_REMOTE_PATH,
        "KIOSK_KNOWN_HOSTS": None,
    }
    env_path = _cfg.kiosk_env_file(
        kiosk_env_file,
        module_value=_cfg.DEFAULT_KIOSK_ENV_FILE if env_module_value is None else env_module_value,
    )
    env_file_known_hosts: str | None = None
    if env_path and os.path.exists(env_path):
        try:
            with open(env_path, encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip("\"'")
                        if k == "KIOSK_KNOWN_HOSTS" and v:
                            env_file_known_hosts = v
                        elif k in values and v:
                            values[k] = v
        except OSError as exc:
            _lplog.log_event("WARNING", "kiosk_env_read_failed", path=env_path, error=str(exc))
    for key in ("KIOSK_SSH_HOST", "KIOSK_SSH_KEY", "KIOSK_REMOTE_PATH", "KIOSK_PERF_REMOTE_PATH"):
        env_val = os.environ.get(key)
        if env_val:
            values[key] = env_val
    values["KIOSK_KNOWN_HOSTS"] = _cfg.kiosk_known_hosts(env_file_value=env_file_known_hosts)
    return values


def _validate_ssh_host(host: str) -> str:
    """Validate an SSH destination (`host` or `user@host`), rejecting option injection (#110)."""
    if not isinstance(host, str) or not host or host != host.strip():
        raise ValueError(f"invalid ssh host: {host!r}")
    if host.startswith("-") or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in host):
        raise ValueError(f"invalid ssh host: {host!r}")
    if "@" in host:
        user, hostname = host.rsplit("@", 1)
        if not user or not hostname or user.startswith("-") or hostname.startswith("-"):
            raise ValueError(f"invalid ssh host: {host!r}")
    return host


def build_ssh_command(
    host: str,
    key: str,
    remote_path: str,
    *,
    known_hosts: str | None = None,
    connect_timeout: int = DEFAULT_CONNECT_TIMEOUT_S,
) -> list[str]:
    """Build the single-invocation atomic SSH command argv for streaming HTML."""
    safe_host = _validate_ssh_host(host)
    remote_dir = posixpath.dirname(remote_path) or "."
    tmp_path = f"{remote_path}.tmp"
    remote_cmd = (
        f"mkdir -p {shlex.quote(remote_dir)} "
        f"&& cat > {shlex.quote(tmp_path)} "
        f"&& mv -- {shlex.quote(tmp_path)} {shlex.quote(remote_path)}"
    )
    argv = [
        "ssh",
        "-i",
        key,
        "-o",
        "BatchMode=yes",
    ]
    if known_hosts:
        if any(ch in known_hosts for ch in ('"', "\n", "\r")):
            raise ValueError(f"invalid known_hosts path: {known_hosts!r}")
        known_hosts_opt = f'"{known_hosts}"' if any(ch.isspace() for ch in known_hosts) else known_hosts
        argv.extend(
            [
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                f"UserKnownHostsFile={known_hosts_opt}",
                "-o",
                "GlobalKnownHostsFile=none",
                "-o",
                "UpdateHostKeys=no",
            ]
        )
    else:
        argv.extend(["-o", "StrictHostKeyChecking=accept-new"])
    argv.extend(
        [
            "-o",
            f"ConnectTimeout={connect_timeout}",
            "--",
            safe_host,
            remote_cmd,
        ]
    )
    return argv


def publish_html(
    html: Any,
    *,
    host: str,
    key: str,
    remote_path: str,
    known_hosts: str | None = None,
    success_event: str,
    failure_event: str,
    failure_level: str = "ERROR",
    warn_stderr_prefix: str | None = None,
    connect_timeout: int = DEFAULT_CONNECT_TIMEOUT_S,
    timeout: int = DEFAULT_SSH_TIMEOUT_S,
) -> bool:
    """Atomically stream *html* to *host*:*remote_path* over a single ssh call."""
    if not isinstance(html, str) or not html.startswith("<!DOCTYPE html"):
        return False
    if not key or not os.path.isfile(key):
        detail = f"SSH key not found: {key!r}"
        if warn_stderr_prefix:
            print(f"{warn_stderr_prefix} ({detail})", file=sys.stderr)
        _lplog.log_event(
            failure_level,
            failure_event,
            host=host,
            path=remote_path,
            key=key,
            error=detail,
        )
        return False
    if known_hosts and not os.path.isfile(known_hosts):
        detail = f"configured known_hosts file not found: {known_hosts}"
        if warn_stderr_prefix:
            print(f"{warn_stderr_prefix} ({detail})", file=sys.stderr)
        _lplog.log_event(
            failure_level,
            failure_event,
            host=host,
            path=remote_path,
            known_hosts=known_hosts,
            error=detail,
        )
        return False

    try:
        argv = build_ssh_command(
            host,
            key,
            remote_path,
            known_hosts=known_hosts,
            connect_timeout=connect_timeout,
        )
    except ValueError as exc:
        if warn_stderr_prefix:
            print(f"{warn_stderr_prefix} ({exc})", file=sys.stderr)
        _lplog.log_event(
            failure_level,
            failure_event,
            host=host,
            path=remote_path,
            error=str(exc),
        )
        return False
    payload = html.encode("utf-8")
    try:
        res = subprocess.run(argv, input=payload, capture_output=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as exc:
        if warn_stderr_prefix:
            print(f"{warn_stderr_prefix} ({exc})", file=sys.stderr)
        _lplog.log_event(
            failure_level,
            failure_event,
            host=host,
            path=remote_path,
            error=str(exc),
        )
        return False

    if res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace") if isinstance(res.stderr, bytes) else (res.stderr or "")
        detail = err.strip() or f"exit {res.returncode}"
        if warn_stderr_prefix:
            print(f"{warn_stderr_prefix} ({detail})", file=sys.stderr)
        _lplog.log_event(
            failure_level,
            failure_event,
            host=host,
            path=remote_path,
            returncode=res.returncode,
            error=detail,
        )
        return False

    _lplog.log_event(
        "INFO",
        success_event,
        host=host,
        path=remote_path,
        bytes=len(payload),
    )
    return True
