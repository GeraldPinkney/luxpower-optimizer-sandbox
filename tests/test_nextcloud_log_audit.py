#!/usr/bin/env python3
"""Tests for nextcloud_log_audit.py (stdlib unittest, no network)."""

import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "nextcloud_log_audit.py")
spec = importlib.util.spec_from_file_location("ncla", SCRIPT)
assert spec and spec.loader
ncla = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ncla)

NOW = datetime.now(timezone.utc)


def entry(level, app, message, when=None, remote=None, user=None):
    e = {
        "level": level,
        "app": app,
        "message": message,
        "time": (when or NOW).isoformat(),
    }
    if remote:
        e["remoteAddr"] = remote
    if user:
        e["user"] = user
    return json.dumps(e)


def write_log(entries):
    fd, path = tempfile.mkstemp(suffix=".log")
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join(entries) + "\n")
    return path


class AuditTests(unittest.TestCase):
    def test_benign_scanner_noise_is_bucketed_not_flagged(self):
        path = write_log([entry(3, "core", "The requested uri(/.env) cannot be processed by the script '/nextcloud/index.php')")])
        res = ncla.audit(0, 4, from_file=path)
        os.unlink(path)
        self.assertEqual(res["benign"]["scanner-probe-404"], 1)
        self.assertEqual(res["groups"], [])

    def test_backup_window_db_error_filtered(self):
        t = NOW.replace(hour=1, minute=2, second=0, microsecond=0)
        path = write_log([entry(3, "core", "Failed to connect to the database: SQLSTATE[HY000] [2002] No such file or directory", when=t)])
        res = ncla.audit(0, 4, from_file=path)
        os.unlink(path)
        self.assertEqual(sum(res["backup_window"].values()), 1)
        self.assertEqual(res["groups"], [])

    def test_same_db_error_outside_backup_window_flagged(self):
        t = NOW.replace(hour=7, minute=30, second=0, microsecond=0)
        path = write_log([entry(3, "core", "Failed to connect to the database: SQLSTATE[HY000] [2002] No such file or directory", when=t)])
        res = ncla.audit(0, 4, from_file=path)
        os.unlink(path)
        self.assertEqual(len(res["groups"]), 1)
        self.assertIn("MariaDB unreachable OUTSIDE", ncla.suggested_fix(res["groups"][0]))

    def test_old_entries_skipped(self):
        old = NOW - timedelta(days=10)
        path = write_log([entry(3, "core", "Old failure", when=old)])
        res = ncla.audit(0, 4, from_file=path)
        os.unlink(path)
        self.assertEqual(res["parsed_lines"], 0)
        self.assertEqual(res["skipped_old"], 1)

    def test_grouping_collapses_variable_url_and_ids(self):
        e1 = entry(3, "richdocuments", "Failed to fetch capabilities: cURL error 28: Connection timed out after 5002 milliseconds (see https://curl.se/libcurl/c/libcurl-errors.html) for https://nc.example/apps/x/proxy.php?req=/hosting/capabilities")
        e2 = entry(3, "richdocuments", "Failed to fetch capabilities: cURL error 28: Connection timed out after 5002 milliseconds (see https://curl.se/libcurl/c/libcurl-errors.html) for https://nc.example/apps/x/proxy.php?req=/hosting/discovery")
        path = write_log([e1, e2])
        res = ncla.audit(0, 4, from_file=path)
        os.unlink(path)
        self.assertEqual(len(res["groups"]), 1)
        self.assertEqual(res["groups"][0]["count"], 2)
        self.assertEqual(res["groups"][0]["severity"], "ERROR")

    def test_fatal_and_counts_and_sources(self):
        e1 = entry(4, "cron", "Job blew up", remote="203.0.113.9")
        e2 = entry(4, "cron", "Job blew up", remote="203.0.113.9")
        e3 = entry(2, "dav", "Array to string conversion at /x.php#12")
        path = write_log([e1, e2, e3])
        res = ncla.audit(0, 4, from_file=path)
        os.unlink(path)
        by_sev = {g["severity"]: g for g in res["groups"]}
        self.assertEqual(by_sev["FATAL"]["count"], 2)
        self.assertEqual(by_sev["FATAL"]["sources"]["203.0.113.9"], 2)
        self.assertEqual(by_sev["WARN"]["count"], 1)

    def test_report_marks_attention_required(self):
        path = write_log([entry(3, "core", "Something broke")])
        res = ncla.audit(0, 4, from_file=path)
        os.unlink(path)
        report = ncla.generate_report(res, 5)
        self.assertIn("STATUS: ATTENTION REQUIRED", report)
        self.assertIn("FIX:", report)

    def test_report_all_clear_status(self):
        path = write_log([entry(3, "core", "The requested uri(/.env) cannot be processed by the script '/nextcloud/index.php')")])
        res = ncla.audit(0, 4, from_file=path)
        os.unlink(path)
        self.assertIn("STATUS: HEALTHY", ncla.generate_report(res, 5))

    def test_main_json_and_exit_codes(self):
        path = write_log([entry(3, "core", "Something broke")])
        buf = io.StringIO()
        argv = sys.argv
        try:
            sys.argv = ["nextcloud_log_audit.py", "--from-file", path, "--days", "4", "--json"]
            with redirect_stdout(buf):
                rc = ncla.main()
        finally:
            sys.argv = argv
        os.unlink(path)
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["groups"][0]["count"], 1)

    def test_fetch_failure_exits_nonzero(self):
        argv = sys.argv
        try:
            sys.argv = ["nextcloud_log_audit.py", "--from-file", "/nonexistent/log", "--days", "4"]
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = ncla.main()
        finally:
            sys.argv = argv
        self.assertEqual(rc, 1)
        self.assertIn("CRITICAL", buf.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
