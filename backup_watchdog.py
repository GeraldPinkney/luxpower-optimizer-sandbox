#!/usr/bin/env python3
"""Backup watchdog - silent when all healthy, prints an alert when not.

Checks two independent backup pipelines:

1. dockerpi host backup: local status file /opt/data/backups/last_run.txt.
2. bensonnextcloud nightly filesystem mirror: reads
   /var/log/system_backup_status.txt over SSH (key auth, BatchMode). That host's
   system_backup.sh writes "<timestamp>|STATE|detail" on every run and exits
   non-zero on failure.

Alerts on: status file missing or unreadable, FAILED, RUNNING for more than 4
hours, or last success older than 26 hours (daily job missed).

stdout contract: silent = OK; prints message = alert; exit 1 = check itself broken.
"""
import os
import subprocess
import sys
import time

STATUS_FILE = "/opt/data/backups/last_run.txt"
NC_HOST = os.environ.get("NC_SSH_HOST", "bensonnextcloud")
NC_STATUS_FILE = os.environ.get("NC_BACKUP_STATUS_FILE", "/var/log/system_backup_status.txt")
NC_SSH_KEY = os.environ.get("NC_SSH_KEY", os.path.expanduser("~/.ssh/id_ed25519"))
MAX_AGE_HOURS = 26      # daily job should run every 24h; 26 gives slack
MAX_RUNNING_HOURS = 4   # RUNNING state older than this = hung

ALERT_LABELS = {
    "local": "dockerpi backup",
    "nextcloud": "bensonnextcloud filesystem mirror",
}


def evaluate(pipeline, raw):
    """Turn a 'timestamp|STATE|detail' line into an alert string, or None if OK."""
    label = ALERT_LABELS.get(pipeline, pipeline)
    raw = (raw or "").strip()
    if not raw:
        return f"ALERT: {label}: status file is empty."
    try:
        parts = raw.split("|", 2)
        ts_str, status = parts[0], parts[1]
        detail = parts[2] if len(parts) > 2 else ""
        ts = time.mktime(time.strptime(ts_str, "%Y-%m-%d %H:%M:%S"))
        age_h = (time.time() - ts) / 3600.0
    except Exception as e:
        return f"ALERT: {label}: could not parse status line {raw[:80]!r}: {e}"

    if status == "FAILED":
        return f"ALERT: {label}: BACKUP FAILED at {ts_str}: {detail}"
    if status == "RUNNING" and age_h > MAX_RUNNING_HOURS:
        return f"ALERT: {label}: BACKUP HUNG - started {ts_str}, still RUNNING after {age_h:.1f}h."
    if status == "SUCCESS" and age_h > MAX_AGE_HOURS:
        return (
            f"ALERT: {label}: BACKUP MISSED - last success {ts_str} "
            f"({age_h:.1f}h ago, expected <{MAX_AGE_HOURS}h)."
        )
    return None


def check_local():
    label = ALERT_LABELS["local"]
    if not os.path.exists(STATUS_FILE):
        return [f"ALERT: {label}: no status file at {STATUS_FILE}."]
    try:
        with open(STATUS_FILE) as fh:
            raw = fh.read()
    except Exception as e:
        return [f"ALERT: {label}: could not read {STATUS_FILE}: {e}"]
    alert = evaluate("local", raw)
    return [alert] if alert else []


def check_nextcloud():
    """Read the mirror's status file from bensonnextcloud over SSH."""
    cmd = [
        "ssh", "-4",
        "-i", NC_SSH_KEY,
        "-o", "IdentitiesOnly=yes",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=15",
        NC_HOST,
        f"sudo cat {NC_STATUS_FILE}",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    except Exception as e:
        return [f"ALERT: {ALERT_LABELS['nextcloud']}: status check failed ({e})."]
    if proc.returncode != 0:
        # Unreadable status = cannot verify the mirror ran; worth surfacing.
        return [
            f"ALERT: {ALERT_LABELS['nextcloud']}: cannot read {NC_STATUS_FILE} "
            f"on {NC_HOST} (ssh rc={proc.returncode}: {proc.stderr.strip()[:150]})."
        ]
    alert = evaluate("nextcloud", proc.stdout)
    return [alert] if alert else []


def main():
    for alert in check_local() + check_nextcloud():
        print(alert)
    return 0


if __name__ == "__main__":
    sys.exit(main())
