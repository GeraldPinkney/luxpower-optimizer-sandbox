"""TASK-36: portal credentials come from the 0600 env file, never from source.

The tests that matter here are the negative ones: a missing file must fail loudly
and name the keys (so the 2-minute job alerts once instead of counting 401s), the
message must never contain the value, and no script may regain a literal default.

Converted from the script-style runner (TASK-39); labels kept verbatim as assertion
messages. Nothing here touches the network or deployment state: the sync is stubbed
where the credential gate is under test, and the live-file cases skip when the file
is absent.
"""
import io
import os
import pathlib
import re
from contextlib import redirect_stderr, redirect_stdout

import pytest

from luxpower import common as lpc
from luxpower import ha_sync as sync
from luxpower import watch as watch

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRET = "s3cret-value-xyz"

LITERAL_RE = re.compile(
    r"""os\.environ\.get\(\s*["']LUX_(?:USER|PASS)["']\s*,\s*["'][^"']+["']\s*\)""")


def write_env(path, body, mode=0o600):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as fh:
        fh.write(body)
    os.chmod(path, mode)
    return str(path)


def _boom(**_kwargs):
    raise lpc.CredentialError(
        "credential file not found: /x/.luxpower.env (expected LUX_USER and LUX_PASS)")


def test_loader_reads_the_file(tmp_path):
    good = write_env(tmp_path / "good.env", f"LUX_USER=tester\nLUX_PASS={SECRET}\n")
    assert lpc.load_portal_env(good) == {"LUX_USER": "tester", "LUX_PASS": SECRET}, \
        "a 0600 file is read"


def test_environment_wins_over_the_file(tmp_path, monkeypatch):
    good = write_env(tmp_path / "good.env", f"LUX_USER=tester\nLUX_PASS={SECRET}\n")
    monkeypatch.setenv("LUX_PASS", "from-env")
    assert lpc.load_portal_env(good)["LUX_PASS"] == "from-env", \
        "a real environment variable wins over the file"


def test_missing_file_raises_and_names_the_keys(tmp_path):
    missing = str(tmp_path / "absent.env")
    with pytest.raises(lpc.CredentialError) as excinfo:
        lpc.load_portal_env(missing)
    assert isinstance(excinfo.value, lpc.CredentialError), "a missing file raises CredentialError"
    text = str(excinfo.value)
    assert missing in text and "LUX_USER" in text and "LUX_PASS" in text, \
        f"the message names the file and both keys {text}"


def test_partial_file_names_the_missing_key(tmp_path):
    partial = write_env(tmp_path / "partial.env", "LUX_USER=tester\n")
    with pytest.raises(lpc.CredentialError) as excinfo:
        lpc.load_portal_env(partial)
    message = str(excinfo.value)
    assert "LUX_PASS" in message and "LUX_USER" not in message.split("missing")[-1], \
        f"a partial file raises naming the missing key {message}"


def test_world_readable_file_is_called_out(tmp_path):
    loose = write_env(tmp_path / "loose.env", f"LUX_USER=tester\nLUX_PASS={SECRET}\n", mode=0o644)
    buf = io.StringIO()
    with redirect_stderr(buf):
        lpc.load_portal_env(loose)
    assert "600" in buf.getvalue(), f"a world-readable file is called out {buf.getvalue()}"
    source = pathlib.Path(SCRIPTS, "src", "luxpower", "common.py").read_text(encoding="utf-8")
    assert SECRET not in buf.getvalue() and SECRET not in source, \
        "no message ever contains the value"


@pytest.mark.parametrize("rel", ["src/luxpower/ha_sync.py", "src/luxpower/watch.py",
                                 "tools/probe_write_path.py", "tools/test_write_propagation.py"])
def test_no_credential_literal_remains(rel):
    src = pathlib.Path(SCRIPTS, rel).read_text(encoding="utf-8")
    literal = LITERAL_RE.search(src)
    assert literal is None, f"{rel}: no credential literal remains {literal.group(0) if literal else ''}"


@pytest.mark.parametrize("rel", ["tools/probe_write_path.py", "tools/test_write_propagation.py"])
def test_tools_no_longer_scrape_the_secret(rel):
    src = pathlib.Path(SCRIPTS, rel).read_text(encoding="utf-8")
    assert "literal(" not in src and "LUX_WATCH" not in src, \
        f"{rel}: no longer scrapes the secret out of another file"


def test_portal_credentials_reads_the_loader(monkeypatch):
    monkeypatch.setattr(lpc, "load_portal_env", lambda **kw: {"LUX_USER": "u", "LUX_PASS": "p"})
    assert sync.portal_credentials() == ("u", "p"), "portal_credentials reads the loader"


def test_a_fake_fetch_does_not_need_credentials(monkeypatch):
    monkeypatch.setattr(lpc, "load_portal_env", _boom)
    # Stub the sync itself: this asserts the credential gate, and running the real path
    # would record a rejection into state (it did once, before TASK-38 isolated state).
    monkeypatch.setattr(sync, "sync_luxpower", lambda **kw: (True, None, {}))
    assert sync.run_cli(fetch=lambda: {}) == 0, "a fake fetch does not need credentials"


def test_missing_env_file_fails_the_sync_before_any_portal_call(monkeypatch):
    monkeypatch.setattr(lpc, "load_portal_env", _boom)
    err = io.StringIO()
    with redirect_stderr(err):
        rc = sync.run_cli(fetch=None)
    assert rc == 2, f"a missing env file fails the sync with exit 2, before any portal call {rc}"
    assert ".luxpower.env" in err.getvalue() and len(err.getvalue().strip().splitlines()) == 1, \
        f"that failure names the file on one line {err.getvalue()}"


def test_watchdog_reports_a_credential_fault(monkeypatch):
    monkeypatch.setattr(watch, "portal_credentials", _boom)
    out = io.StringIO()
    with redirect_stdout(out):
        rc = watch.main()
    assert rc == 1 and out.getvalue().startswith("CHECK_FAILED"), \
        f"the watchdog reports a credential fault as CHECK_FAILED and exits 1 {out.getvalue()[:80]}"


def test_live_env_file_permissions():
    real = lpc.LUX_ENV_FILE
    if not os.path.exists(real):
        pytest.skip("live env file not present in this environment")
    mode = os.stat(real).st_mode & 0o777
    assert mode == 0o600, f"the live env file is mode 600 {oct(mode)}"


def test_live_env_file_holds_both_keys():
    real = lpc.LUX_ENV_FILE
    if not os.path.exists(real):
        pytest.skip("live env file not present in this environment")
    live = lpc.load_portal_env(real, required=False)
    assert bool(live.get("LUX_USER")) and bool(live.get("LUX_PASS")), \
        "the live env file holds both keys"
