#!/usr/bin/env python3
import subprocess
import json
import datetime
import sys
import argparse
from collections import Counter

SSH_HOST = "192.168.178.166"
SSH_USER = "hermes"
SSH_KEY = "/opt/data/home/.ssh/id_ed25519"
LOG_PATH = "/var/nextcloud/data/nextcloud.log"

# Known benign/expected patterns to filter out of "issues to worry about"
NOISE_PATTERNS = [
    "Request does not pass strict cookie check",
    "Created new `updater.secret`",
    "cannot be processed by the script '/nextcloud/index.php'",  # Scanner 404s
]

def is_expected_backup_window(time_str):
    """
    Check if a log entry occurs during the daily 01:00-01:05 UTC backup window
    when MariaDB/Apache are temporarily stopped by system_backup.sh.
    """
    try:
        dt = datetime.datetime.fromisoformat(time_str)
        if dt.hour == 1 and dt.minute <= 5:
            return True
    except Exception:
        pass
    return False

def analyze_logs(days=3.5, since=None):
    if since:
        cutoff = since
    else:
        cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).isoformat()
    
    cmd = [
        "ssh", "-4", "-i", SSH_KEY,
        "-o", "StrictHostKeyChecking=no",
        "-o", "BatchMode=yes",
        f"{SSH_USER}@{SSH_HOST}",
        f"sudo cat {LOG_PATH}"
    ]
    
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            return {"error": f"SSH/Command failed: {proc.stderr}"}
    except Exception as e:
        return {"error": f"Failed to execute log fetch: {e}"}

    total_entries = 0
    errors_and_fatals = []
    warnings = []
    scanners_404 = Counter()
    backup_window_events = 0

    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith('{'):
            continue
        try:
            data = json.loads(line)
        except Exception:
            continue

        time_str = data.get("time", "")
        if time_str < cutoff:
            continue

        total_entries += 1
        level = data.get("level", 0)
        msg = data.get("message", "")
        app = data.get("app", "core")

        # Ignore known noise
        if any(pat in msg for pat in NOISE_PATTERNS):
            if "cannot be processed by the script" in msg:
                scanners_404[msg[:80]] += 1
            continue

        # Check if DB error during backup window
        if is_expected_backup_window(time_str) and ("Failed to connect to the database" in msg or "MySQL server has gone away" in msg):
            backup_window_events += 1
            continue

        if level >= 3: # Error (3) or Fatal (4)
            errors_and_fatals.append({
                "time": time_str,
                "level": "FATAL" if level >= 4 else "ERROR",
                "app": app,
                "message": msg,
                "data": data.get("data", {}),
                "exception": data.get("exception", "")
            })
        elif level == 2: # Warning
            warnings.append({
                "time": time_str,
                "app": app,
                "message": msg
            })

    return {
        "cutoff": cutoff,
        "total_entries": total_entries,
        "backup_window_events": backup_window_events,
        "scanner_404_count": sum(scanners_404.values()),
        "errors_and_fatals": errors_and_fatals,
        "warnings": warnings
    }

def generate_report(result):
    if "error" in result:
        return f"CRITICAL: Unable to fetch Nextcloud logs.\nReason: {result['error']}"

    errors = result["errors_and_fatals"]
    warnings = result["warnings"]
    
    report_lines = []
    report_lines.append("=== Nextcloud Log Health Review ===")
    report_lines.append(f"Cutoff Timestamp: {result['cutoff']}")
    report_lines.append(f"Total log entries processed: {result['total_entries']}")
    report_lines.append(f"Filtered scheduled backup DB restarts: {result['backup_window_events']}")
    report_lines.append(f"Filtered external scanner/probe 404s: {result['scanner_404_count']}")
    report_lines.append("-" * 60)

    if not errors and not warnings:
        report_lines.append("STATUS: ALL CLEAR - No critical errors or unexpected warnings found.")
        return "\n".join(report_lines)

    if not errors:
        report_lines.append("STATUS: HEALTHY (0 Critical Errors)")
    else:
        report_lines.append(f"STATUS: ATTENTION REQUIRED ({len(errors)} error(s) detected)\n")
        
        grouped_errors = Counter()
        examples = {}
        for err in errors:
            key = f"[{err['app']}] {err['message'][:120]}"
            grouped_errors[key] += 1
            if key not in examples:
                examples[key] = err

        report_lines.append("=== Critical Errors Summary ===")
        for key, count in grouped_errors.most_common():
            ex = examples[key]
            report_lines.append(f"• Count: {count}x")
            report_lines.append(f"  App: {ex['app']}")
            report_lines.append(f"  Last Seen: {ex['time']}")
            report_lines.append(f"  Message: {ex['message']}")
            
            # Actionable fix suggestions
            if "Deadlock found when trying to get lock" in ex["message"] or "DbalException" in ex["message"]:
                report_lines.append("  SUGGESTED FIX: Database deadlock detected. Verify Redis is configured for memcache.locking and run `occ db:add-missing-indices`.")
            elif "AppAPI" in ex["app"] or "Could not connect to Docker daemon" in ex["message"]:
                report_lines.append("  SUGGESTED FIX: AppAPI app trying to communicate with disabled ExApps daemon. Disable via `occ app:disable app_api` and clean orphaned cron jobs in oc_jobs.")
            elif "Failed to connect to the database" in ex["message"]:
                report_lines.append("  SUGGESTED FIX: MariaDB daemon unavailable outside scheduled backup window. Check `systemctl status mariadb`.")
            else:
                report_lines.append("  SUGGESTED FIX: Inspect full trace in /var/nextcloud/data/nextcloud.log for details.")
            report_lines.append("")

    if warnings:
        report_lines.append(f"=== Warnings ({len(warnings)}) ===")
        grouped_warns = Counter(f"[{w['app']}] {w['message'][:100]}" for w in warnings)
        for key, count in grouped_warns.most_common(5):
            report_lines.append(f"• {count}x {key}")

    return "\n".join(report_lines)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Nextcloud Log Health Reviewer")
    parser.add_argument("--days", type=float, default=3.5, help="Number of days to look back")
    parser.add_argument("--since", type=str, default=None, help="ISO timestamp cutoff string (e.g. 2026-09-28T18:00:00)")
    args = parser.parse_args()

    res = analyze_logs(days=args.days, since=args.since)
    print(generate_report(res))
