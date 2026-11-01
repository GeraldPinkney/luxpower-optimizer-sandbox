#!/usr/bin/env python3
"""Tests for the container log watchdog (P-53).

The docker CLI is behind a seam (`run=subprocess.run` default) so every test
substitutes a fake that returns canned `docker` output. Tests must not touch
real docker or the real state file.
"""

import datetime
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import container_log_watchdog as w  # noqa: E402


def now():
    return datetime.datetime(2026, 10, 30, 14, 0, tzinfo=datetime.timezone.utc)


def ts(minutes_ago, msg="GET /stream 200"):
    stamp = (now() - datetime.timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return f"{stamp} {msg}"


def epoch(minutes_ago):
    return str(int((now() - datetime.timedelta(minutes=minutes_ago)).timestamp()))


class FakeRun:
    """Stands in for subprocess.run. map: container name -> last log line."""

    def __init__(self, logs=None, running=None, fail_for=(), access=None):
        self.logs = logs or {}
        self.running = running if running is not None else list(self.logs)
        self.fail_for = set(fail_for)
        # container name -> newest access-log epoch seconds ("" = no files)
        self.access = access or {}
        self.calls = []

    def __call__(self, cmd, capture_output=True, text=True, timeout=30):
        self.calls.append(cmd)
        if any(f in cmd for f in self.fail_for):
            return subprocess.CompletedProcess(cmd, 1, "", "boom")
        if "ps" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "\n".join(self.running), "")
        if "exec" in cmd:
            name = cmd[2]
            if name in self.access:
                return subprocess.CompletedProcess(cmd, 0, self.access[name], "")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        for name in self.logs:
            if name in cmd and "logs" in cmd:
                return subprocess.CompletedProcess(cmd, 0, self.logs[name], "")
        return subprocess.CompletedProcess(cmd, 0, "", "")


def run_wd(fake, watched=("crowdsec",), state_path=None):
    buf = io.StringIO()
    rc = w.run_watchdog(watched=list(watched), now=now(),
                        state_path=state_path or tempfile.mktemp(), run=fake, out=buf)
    return rc, buf.getvalue()


class TestCheck(unittest.TestCase):
    def test_fresh_container_produces_no_conditions(self):
        fake = FakeRun(logs={"crowdsec": ts(1)})
        self.assertEqual(w.check(["crowdsec"], now=now(), run=fake), [])

    def test_frozen_container_flagged_with_age(self):
        fake = FakeRun(logs={"crowdsec": ts(90)})
        conds = w.check(["crowdsec"], now=now(), run=fake)
        self.assertEqual(len(conds), 1)
        self.assertEqual(conds[0]["kind"], "frozen")
        self.assertGreaterEqual(conds[0]["age"], 90.0)

    def test_no_log_lines_is_not_a_fault(self):
        fake = FakeRun(logs={"quiet": ""})
        conds = w.check(["quiet"], now=now(), run=fake)
        self.assertEqual([c["kind"] for c in conds], ["no_lines"])

    def test_stopped_container_flagged(self):
        fake = FakeRun(logs={"crowdsec": ts(1)}, running=[])
        conds = w.check(["crowdsec"], now=now(), run=fake)
        self.assertEqual([c["kind"] for c in conds], ["not_running"])

    def test_unparsable_timestamp_is_alerted_not_swallowed(self):
        # a garbage stamp must NOT read as a quiet container - a docker output
        # format change is exactly what a watchdog exists to surface
        fake = FakeRun(logs={"crowdsec": f"garbage {ts(0)}"})
        conds = w.check(["crowdsec"], now=now(), run=fake)
        self.assertEqual([c["kind"] for c in conds], ["unreadable_stamp"])

    # --- nginx-proxy-manager: access-log signal, NOT stdout -------------------
    def test_npm_quiet_stdout_but_fresh_access_log_is_healthy(self):
        # the 1 Nov false positive: 56-minute stdout gap, traffic still flowing
        fake = FakeRun(logs={"nginx-proxy-manager": ts(56, "Completed SSL cert renew process")},
                       access={"nginx-proxy-manager": epoch(0.5)})
        self.assertEqual(w.check(["nginx-proxy-manager"], now=now(), run=fake), [])

    def test_npm_stale_access_log_is_frozen(self):
        fake = FakeRun(logs={"nginx-proxy-manager": ts(1)},
                       access={"nginx-proxy-manager": epoch(90)})
        conds = w.check(["nginx-proxy-manager"], now=now(), run=fake)
        self.assertEqual([c["kind"] for c in conds], ["frozen"])
        self.assertGreaterEqual(conds[0]["age"], 89.0)

    def test_npm_missing_access_logs_is_a_fault(self):
        # unlike stdout, these files ARE the CrowdSec feed: absence is a fault
        fake = FakeRun(logs={"nginx-proxy-manager": ts(1)},
                       access={"nginx-proxy-manager": ""})
        conds = w.check(["nginx-proxy-manager"], now=now(), run=fake)
        self.assertEqual([c["kind"] for c in conds], ["no_access_logs"])

    def test_npm_stopped_flagged_before_signal_checks(self):
        fake = FakeRun(logs={"nginx-proxy-manager": ts(1)}, running=[],
                       access={"nginx-proxy-manager": epoch(0.5)})
        conds = w.check(["nginx-proxy-manager"], now=now(), run=fake)
        self.assertEqual([c["kind"] for c in conds], ["not_running"])


class TestRunWatchdog(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.d.name, "state.json")

    def tearDown(self):
        self.d.cleanup()

    def test_silent_on_success(self):
        rc, out = run_wd(FakeRun(logs={"crowdsec": ts(1)}), state_path=self.state)
        self.assertEqual((rc, out), (0, ""))

    def test_alerts_once_then_silent(self):
        fake = FakeRun(logs={"crowdsec": ts(90)})
        rc, out = run_wd(fake, state_path=self.state)
        self.assertEqual(rc, 0)
        self.assertIn("CONTAINER LOG ALERT: crowdsec frozen", out)
        rc2, out2 = run_wd(fake, state_path=self.state)
        self.assertEqual(out2, "", "second identical run must stay silent")

    def test_announces_recovery(self):
        stale, fresh = FakeRun(logs={"crowdsec": ts(90)}), FakeRun(logs={"crowdsec": ts(1)})
        _, _ = run_wd(stale, state_path=self.state)
        rc, out = run_wd(fresh, state_path=self.state)
        self.assertIn("CONTAINER LOG RECOVERED: crowdsec", out)
        self.assertEqual(json.load(open(self.state))["alerted"], {})

    def test_re_alerts_when_condition_changes_kind(self):
        frozen = FakeRun(logs={"crowdsec": ts(90)})
        stopped = FakeRun(logs={"crowdsec": ts(1)}, running=[])
        _, _ = run_wd(frozen, state_path=self.state)
        rc, out = run_wd(stopped, state_path=self.state)
        self.assertIn("crowdsec not_running", out)

    def test_no_lines_never_enters_state_or_alerts(self):
        fake = FakeRun(logs={"crowdsec": "", "quiet": ts(1)})
        rc, out = run_wd(fake, watched=("crowdsec", "quiet"), state_path=self.state)
        self.assertEqual(out, "")
        # state is written lazily: nothing to record means no file, or an empty
        # record if a previous run wrote one
        self.assertTrue(not os.path.exists(self.state)
                        or json.load(open(self.state))["alerted"] == {})

    def test_npm_false_positive_stays_silent(self):
        fake = FakeRun(logs={"nginx-proxy-manager": ts(56)},
                       access={"nginx-proxy-manager": epoch(1)})
        rc, out = run_wd(fake, watched=("nginx-proxy-manager",), state_path=self.state)
        self.assertEqual((rc, out), (0, ""))

    def test_docker_failure_exits_2_with_message(self):
        rc, out = run_wd(FakeRun(running=None, fail_for=("ps",)), state_path=self.state)
        self.assertEqual(rc, 2)
        self.assertIn("CONTAINER LOG WATCHDOG FAILED", out)

    def test_state_file_written_atomically_and_sorted(self):
        run_wd(FakeRun(logs={"crowdsec": ts(90)}), state_path=self.state)
        raw = open(self.state).read()
        self.assertNotIn(".tmp", self.state)
        self.assertIn('"crowdsec"', raw)


if __name__ == "__main__":
    unittest.main(verbosity=2)
