#!/usr/bin/env python3
"""Cron shim (job 7ae80a8095ae): delegates to the real sync in nextcloud-tools.

The real implementation lives in /opt/data/nextcloud-tools/sync_nextcloud_log.py
(append-only sync of nextcloud.log into the nginx-proxy-manager container for
CrowdSec, P-48). Keeping one implementation means the offset state file and the
logic cannot drift between copies. See docs/script-inventory.md.
"""
import runpy
import sys

REAL = "/opt/data/nextcloud-tools/sync_nextcloud_log.py"

if __name__ == "__main__":
    sys.argv = [REAL]
    runpy.run_path(REAL, run_name="__main__")
