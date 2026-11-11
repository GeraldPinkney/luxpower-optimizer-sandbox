#!/usr/bin/env python3
"""TASK-36: portal credentials come from the 0600 env file, never from source.

The tests that matter here are the negative ones: a missing file must fail loudly
and name the keys (so the 2-minute job alerts once instead of counting 401s), the
message must never contain the value, and no script may regain a literal default.

Run: /opt/hermes/.venv/bin/python3 tests/test_portal_credentials.py
"""
import os
import re
import stat
import sys
import tempfile
from unittest import mock

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS)
import luxpower_common as lpc  # noqa: E402
import luxpower_ha_sync as sync  # noqa: E402
import luxpower_watch as watch  # noqa: E402

PASSED = FAILED = SKIPPED = 0
SECRET = "s3cret-value-xyz"


def check(label, cond, extra=None):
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


def write_env(path, body, mode=0o600):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as fh:
        fh.write(body)
    os.chmod(path, mode)
    return path


def main():
    tmp = tempfile.mkdtemp()
    good = write_env(os.path.join(tmp, "good.env"),
                     f"LUX_USER=tester\nLUX_PASS={SECRET}\n")
    env = lpc.load_portal_env(good)
    check("a 0600 file is read", env == {"LUX_USER": "tester", "LUX_PASS": SECRET})

    with mock.patch.dict(os.environ, {"LUX_PASS": "from-env"}):
        check("a real environment variable wins over the file",
              lpc.load_portal_env(good)["LUX_PASS"] == "from-env")

    missing = os.path.join(tmp, "absent.env")
    try:
        lpc.load_portal_env(missing)
        check("a missing file raises CredentialError", False)
    except lpc.CredentialError as exc:
        text = str(exc)
        check("a missing file raises CredentialError", True)
        check("the message names the file and both keys",
              missing in text and "LUX_USER" in text and "LUX_PASS" in text, text)

    partial = write_env(os.path.join(tmp, "partial.env"), "LUX_USER=tester\n")
    try:
        lpc.load_portal_env(partial)
        check("a partial file raises naming the missing key", False)
    except lpc.CredentialError as exc:
        check("a partial file raises naming the missing key",
              "LUX_PASS" in str(exc) and "LUX_USER" not in str(exc).split("missing")[-1],
              str(exc))

    loose = write_env(os.path.join(tmp, "loose.env"),
                      f"LUX_USER=tester\nLUX_PASS={SECRET}\n", mode=0o644)
    import io
    from contextlib import redirect_stderr
    buf = io.StringIO()
    with redirect_stderr(buf):
        lpc.load_portal_env(loose)
    check("a world-readable file is called out", "600" in buf.getvalue(), buf.getvalue())

    check("no message ever contains the value",
          SECRET not in str(buf.getvalue()) and SECRET not in str(
              open(os.path.join(SCRIPTS, "luxpower_common.py")).read()))

    # --- the four call sites -------------------------------------------------
    for rel in ("luxpower_ha_sync.py", "luxpower_watch.py",
                "tools/probe_write_path.py", "tools/test_write_propagation.py"):
        src = open(os.path.join(SCRIPTS, rel), encoding="utf-8").read()
        literal = re.search(r'os\.environ\.get\(\s*["\']LUX_(?:USER|PASS)["\']\s*,\s*["\'][^"\']+["\']\s*\)', src)
        check(f"{rel}: no credential literal remains", literal is None,
              literal.group(0) if literal else "")
    for rel in ("tools/probe_write_path.py", "tools/test_write_propagation.py"):
        src = open(os.path.join(SCRIPTS, rel), encoding="utf-8").read()
        check(f"{rel}: no longer scrapes the secret out of another file",
              "literal(" not in src and "LUX_WATCH" not in src)

    # --- sync behaviour ------------------------------------------------------
    with mock.patch.object(lpc, "load_portal_env", return_value={"LUX_USER": "u", "LUX_PASS": "p"}):
        check("portal_credentials reads the loader", sync.portal_credentials() == ("u", "p"))

    def boom(**_kwargs):
        raise lpc.CredentialError("credential file not found: /x/.luxpower.env (expected LUX_USER and LUX_PASS)")

    with mock.patch.object(lpc, "load_portal_env", boom):
        import io as _io
        from contextlib import redirect_stderr
        # Stub the sync itself: this suite asserts the credential gate, and running
        # the real path would record a rejection into live state (it did, once).
        with mock.patch.object(sync, "sync_luxpower", return_value=(True, None, {})):
            rc = sync.run_cli(fetch=lambda: {})
        check("a fake fetch does not need credentials", rc == 0, rc)
        err2 = _io.StringIO()
        with redirect_stderr(err2):
            rc2 = sync.run_cli(fetch=None)
        check("a missing env file fails the sync with exit 2, before any portal call",
              rc2 == 2, rc2)
        check("that failure names the file on one line",
              ".luxpower.env" in err2.getvalue() and len(err2.getvalue().strip().splitlines()) == 1,
              err2.getvalue())

    with mock.patch.object(watch, "portal_credentials", boom):
        import io as _io3
        from contextlib import redirect_stdout
        out = _io3.StringIO()
        with redirect_stdout(out):
            rc = watch.main()
        check("the watchdog reports a credential fault as CHECK_FAILED and exits 1",
              rc == 1 and out.getvalue().startswith("CHECK_FAILED"), out.getvalue()[:80])

    # --- the real file -------------------------------------------------------
    real = lpc.LUX_ENV_FILE
    if os.path.exists(real):
        mode = os.stat(real).st_mode & 0o777
        check("the live env file is mode 600", mode == 0o600, oct(mode))
        live = lpc.load_portal_env(real, required=False)
        check("the live env file holds both keys",
              bool(live.get("LUX_USER")) and bool(live.get("LUX_PASS")))
    else:
        skip("live env file", "not present in this environment")

    print()
    if FAILED:
        print(f"=== {FAILED} FAILED, {PASSED} passed, {SKIPPED} skipped ===")
        return 1
    print(f"=== ALL {PASSED} CREDENTIAL TESTS PASSED ({SKIPPED} skipped) ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
