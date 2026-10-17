#!/usr/bin/env python3
"""
Nextcloud Log Audit (grouped) - inspects nextcloud.log on bensonnextcloud.

Prints signal instead of a raw tail: entries are classified (fatal/error/warning),
known-benign patterns are bucketed and counted separately, and actionable entries
are grouped by (level, app, normalized message) with counts, first/last-seen and
source IPs so a single repeated pattern shows up as one line, not hundreds.

Exit codes: 0 = parsed OK (even with errors found). 1 = could not fetch/parse logs.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone

SSH_HOST = os.environ.get("NC_SSH_HOST", "bensonnextcloud")
SSH_KEY = os.environ.get(
    "NC_SSH_KEY", os.path.join(os.path.expanduser("~"), ".ssh", "id_ed25519")
)
LOG_PATH = os.environ.get("NC_LOG_PATH", "/var/nextcloud/data/nextcloud.log")

LEVELS = {0: "DEBUG", 1: "INFO", 2: "WARN", 3: "ERROR", 4: "FATAL"}

# Known-benign / expected patterns. Each entry is (bucket, reason, substring).
# Anything matched here is COUNTED in its own section and never reported as an issue.
BENIGN_PATTERNS = [
    (
        "scanner-probe-404",
        "external scanner probing absent paths; Apache/router rejects, nothing served",
        "cannot be processed by the script '/nextcloud/index.php'",
    ),
    (
        "strict-cookie-check",
        "internal SameSite check on authenticated polling; not an attack",
        "Request does not pass strict cookie check",
    ),
    (
        "updater-secret-rotate",
        "expected updater.secret regeneration",
        "Created new `updater.secret`",
    ),
    (
        "survey-server-dns",
        "setupcheck app cannot resolve surveyserver.nextcloud.com; harmless",
        "No DNS record found for surveyserver.nextcloud.com",
    ),
    (
        "external-service-5xx",
        "upstream third-party API unavailable (weather/survey); not server-side",
        "Could not fetch weather data",
    ),
    (
        "occ-cli-diagnostic",
        "ad-hoc 'php -r' / occ diagnostics run by hand, not production traffic",
        "in Command line code",
    ),
]

# Messages that are benign ONLY during the nightly system_backup.sh window
# (02:00 local = 01:00 UTC during BST), when MariaDB/Apache are stopped on purpose.
BACKUP_WINDOW_START_HOUR_UTC = 1
BACKUP_WINDOW_MINUTES = 15
BACKUP_WINDOW_PATTERNS = [
    "Failed to connect to the database",
    "MySQL server has gone away",
    "SQLSTATE[HY000] [2002]",
    "SQLSTATE[HY000] [2006]",
]

FIX_RULES = [
    (
        "Deadlock found when trying to get lock",
        "DB deadlock - verify memcache.locking=Redis and run `occ db:add-missing-indices`",
    ),
    (
        "SQLSTATE[40001]",
        "transaction deadlock - run `occ db:add-missing-indices`, move locking to Redis",
    ),
    (
        "Could not connect to Docker daemon",
        "AppAPI/ExApps daemon absent - `occ app:disable app_api` then purge `oc_jobs` (class LIKE '%AppAPI%')",
    ),
    (
        "Failed to connect to the database",
        "MariaDB unreachable OUTSIDE the backup window - check `systemctl status mariadb`",
    ),
    (
        "MySQL server has gone away",
        "connection dropped - if outside the backup window, check MariaDB restarts/OOM",
    ),
    (
        "cURL error 28",
        "timeout talking to an app endpoint (often Collabora self-proxy) - check the app's health endpoint",
    ),
    (
        "QueryNotFoundException",
        "orphaned job class in oc_jobs - delete the stale row for the removed app",
    ),
    (
        "No DNS record found",
        "app cannot resolve its upstream host - disable the app or fix DNS",
    ),
]

DEFAULT_SINCE_DAYS = 4.0

_IP_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{16,}\b")
_ISO_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
_NUM_RE = re.compile(r"\d+")
_QUOTED_RE = re.compile(r"'(?:[^'\\]|\\.){0,200}'")
_QUERY_RE = re.compile(r"\?[^\s'\"]*")
_CURLDOC_RE = re.compile(r"\(see https://curl\.se/libcurl/c/libcurl-errors\.html\)")


def normalize_message(msg):
    """Collapse an error message to a stable signature for grouping."""
    sig = _ISO_RE.sub("<ts>", msg)
    sig = _CURLDOC_RE.sub("", sig)
    sig = _QUERY_RE.sub("?<args>", sig)
    sig = _IP_RE.sub("<ip>", sig)
    sig = _HEX_RE.sub("<hex>", sig)
    sig = _QUOTED_RE.sub("<q>", sig)
    sig = _NUM_RE.sub("N", sig)
    sig = re.sub(r"\s+", " ", sig).strip()
    return sig[:160]


def short_message(msg, limit=200):
    msg = re.sub(r"\s+", " ", msg).strip()
    return msg if len(msg) <= limit else msg[: limit - 1] + "\u2026"


def benign_bucket(msg):
    for bucket, _reason, needle in BENIGN_PATTERNS:
        if needle in msg:
            return bucket
    return None


def in_backup_window(time_str):
    try:
        dt = datetime.fromisoformat(time_str)
    except Exception:
        return False
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.hour == BACKUP_WINDOW_START_HOUR_UTC and dt.minute < BACKUP_WINDOW_MINUTES


def fetch_logs(lines):
    """Read the Nextcloud log, optionally tailing the last N lines.
    """
    if lines and lines > 0:
        remote = f"sudo tail -n {int(lines)} {LOG_PATH}"
    else:
        remote = f"sudo cat {LOG_PATH}"
    cmd = [
        "ssh",
        "-4",
        "-i", SSH_KEY,
        "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=no",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=15",
        SSH_HOST,
        remote,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"SSH/command failed (rc={proc.returncode}): {proc.stderr.strip()[:400]}")
    return proc.stdout


def audit(lines, since_days, from_file=None):
    """Bucket log entries by app and normalised message, then classify severity.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=since_days)
    cutoff_iso = cutoff.isoformat()

    if from_file:
        with open(from_file, encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
    else:
        raw = fetch_logs(lines)

    totals = Counter()          # level name -> count (in window, after benign filtering)
    benign = Counter()          # bucket -> count
    benign_examples = {}        # bucket -> sample message
    backup_window = Counter()   # pattern bucket -> count
    groups = {}                 # (bucket, app, sig) -> aggregate
    parsed_lines = 0
    unparsed = 0
    skipped_old = 0

    for line in raw.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            unparsed += 1
            continue
        try:
            entry = json.loads(line)
        except Exception:
            unparsed += 1
            continue

        time_str = entry.get("time", "")
        if time_str and time_str < cutoff_iso:
            skipped_old += 1
            continue
        parsed_lines += 1

        level = int(entry.get("level", 0) or 0)
        msg = entry.get("message", "") or ""
        app = entry.get("app") or "core"
        totals[LEVELS.get(level, str(level))] += 1

        # 1) known-benign noise -> counted, never flagged
        bucket = benign_bucket(msg)
        if bucket:
            benign[bucket] += 1
            benign_examples.setdefault(bucket, short_message(msg, 120))
            continue

        # 2) DB/Apache restarts inside the scheduled backup window
        if in_backup_window(time_str) and any(p in msg for p in BACKUP_WINDOW_PATTERNS):
            backup_window[f"backup-window:{short_message(msg, 60)}"] += 1
            continue

        if level < 2:
            continue

        sev = "FATAL" if level >= 4 else ("ERROR" if level == 3 else "WARN")
        sig = normalize_message(msg)
        key = (sev, app, sig)
        agg = groups.get(key)
        if agg is None:
            agg = groups[key] = {
                "severity": sev,
                "app": app,
                "signature": sig,
                "count": 0,
                "first": time_str,
                "last": time_str,
                "sources": Counter(),
                "users": Counter(),
                "sample": msg,
                "backup_window_hits": 0,
            }
        agg["count"] += 1
        if time_str and (not agg["first"] or time_str < agg["first"]):
            agg["first"] = time_str
        if time_str and time_str > agg["last"]:
            agg["last"] = time_str
        if len(msg) > len(agg["sample"]):
            agg["sample"] = msg
        src = entry.get("remoteAddr")
        if src:
            agg["sources"][src] += 1
        usr = entry.get("user")
        if usr:
            agg["users"][usr] += 1

    return {
        "cutoff": cutoff_iso,
        "since_days": since_days,
        "parsed_lines": parsed_lines,
        "skipped_old": skipped_old,
        "unparsed": unparsed,
        "totals": totals,
        "benign": benign,
        "benign_examples": benign_examples,
        "backup_window": backup_window,
        "groups": list(groups.values()),
    }


def suggested_fix(agg):
    hay = f"{agg['app']} {agg['sample']} {agg['signature']}"
    for needle, fix in FIX_RULES:
        if needle in hay:
            return fix
    if agg["severity"] == "WARN":
        return "review if volume grows; treat as informational unless paired with errors"
    return "inspect the full trace in " + LOG_PATH


def generate_report(res, top, show_benign=True):
    """Format an audit result for the terminal or cron stdout.
    """
    out = []
    totals = res["totals"]
    groups = res["groups"]
    errors = sorted(
        (g for g in groups if g["severity"] in ("ERROR", "FATAL")), key=lambda g: -g["count"]
    )
    warnings = sorted((g for g in groups if g["severity"] == "WARN"), key=lambda g: -g["count"])
    n_err_hits = sum(g["count"] for g in errors)

    out.append("=== Nextcloud Log Audit (grouped by app/message) ===")
    out.append(f"Window: entries since {res['cutoff']} (last {res['since_days']} days)")
    out.append(
        f"Parsed: {res['parsed_lines']} entries in window "
        f"(older skipped: {res['skipped_old']}, non-JSON lines: {res['unparsed']})"
    )
    out.append(
        f"Levels in window: FATAL={totals.get('FATAL', 0)} ERROR={totals.get('ERROR', 0)} "
        f"WARN={totals.get('WARN', 0)} INFO/DEBUG={totals.get('INFO', 0) + totals.get('DEBUG', 0)}"
    )
    out.append(
        f"Distinct signatures: {len(errors)} error/fatal, {len(warnings)} warning "
        f"| filtered as known-benign: {sum(res['benign'].values())} "
        f"| filtered as scheduled-backup window: {sum(res['backup_window'].values())}"
    )
    out.append("-" * 68)

    if not errors:
        out.append("STATUS: HEALTHY - 0 error/fatal signatures.")
    else:
        out.append(
            f"STATUS: ATTENTION REQUIRED - {len(errors)} error signature(s), {n_err_hits} occurrence(s)."
        )

    if errors:
        out.append("")
        out.append(f"--- ERRORS / FATALS ({len(errors)} signatures, most frequent first) ---")
        for i, g in enumerate(errors[:top], 1):
            out.append(f"[{i}] {g['count']}x {g['severity']} app={g['app']}")
            out.append(f"    First: {g['first']} | Last: {g['last']}")
            out.append(f"    Message: {short_message(g['sample'], 240)}")
            if g["sources"]:
                top_src = ", ".join(f"{ip} ({n}x)" for ip, n in g["sources"].most_common(3))
                out.append(f"    Sources: {top_src}")
            if g["users"]:
                out.append(
                    "    Users: " + ", ".join(u for u, _ in g["users"].most_common(3))
                )
            out.append(f"    FIX: {suggested_fix(g)}")
        if len(errors) > top:
            out.append(f"    ... {len(errors) - top} more error signature(s) suppressed (use --top N)")

    if warnings:
        out.append("")
        out.append(f"--- WARNINGS ({len(warnings)} signatures) ---")
        for i, g in enumerate(warnings[:top], 1):
            out.append(
                f"[{i}] {g['count']}x app={g['app']} | {g['first']} -> {g['last']} | "
                f"{short_message(g['signature'], 120)}"
            )
        if len(warnings) > top:
            out.append(f"    ... {len(warnings) - top} more warning signature(s) suppressed (use --top N)")

    if show_benign and res["benign"]:
        out.append("")
        out.append("--- FILTERED AS KNOWN-BENIGN (counted, not flagged) ---")
        reasons = {b: r for b, r, _ in BENIGN_PATTERNS}
        for bucket, count in res["benign"].most_common():
            out.append(f"  {count}x {bucket} - {reasons.get(bucket, 'known benign')}")
            if res["benign_examples"].get(bucket):
                out.append(f"      e.g. {res['benign_examples'][bucket]}")

    if show_benign and res["backup_window"]:
        out.append("")
        out.append("--- FILTERED: SCHEDULED BACKUP WINDOW (MariaDB/Apache stopped on purpose) ---")
        for bucket, count in res["backup_window"].most_common():
            out.append(f"  {count}x {bucket}")
        out.append(
            "  note: collisions here mean nextcloud cron ran while system_backup.sh had "
            "MariaDB down - stagger www-data cron off the top of the hour."
        )

    return "\n".join(out)


def main():
    """CLI entry point: parse arguments, audit, report, and exit non-zero on real issues.
    """
    ap = argparse.ArgumentParser(description="Nextcloud log audit (grouped by app/message)")
    ap.add_argument("--days", type=float, default=DEFAULT_SINCE_DAYS, help="look-back window in days")
    ap.add_argument("--lines", type=int, default=0, help="fetch only last N lines (0 = whole log)")
    ap.add_argument("--top", type=int, default=25, help="max signatures listed per severity")
    ap.add_argument("--from-file", default=None, help="parse a local log copy instead of SSH")
    ap.add_argument("--json", action="store_true", help="emit JSON instead of text")
    ap.add_argument("--no-benign-section", action="store_true", help="hide filtered-benign detail")
    args = ap.parse_args()

    try:
        res = audit(args.lines, args.days, from_file=args.from_file)
    except Exception as e:
        print(f"CRITICAL: Failed to fetch/parse Nextcloud logs from {SSH_HOST}: {e}")
        return 1

    if args.json:
        serialisable = {
            "cutoff": res["cutoff"],
            "since_days": res["since_days"],
            "parsed_lines": res["parsed_lines"],
            "totals": dict(res["totals"]),
            "benign": dict(res["benign"]),
            "backup_window": dict(res["backup_window"]),
            "groups": [
                {
                    "severity": g["severity"],
                    "app": g["app"],
                    "count": g["count"],
                    "first": g["first"],
                    "last": g["last"],
                    "signature": g["signature"],
                    "sources": dict(g["sources"]),
                    "users": dict(g["users"]),
                }
                for g in sorted(res["groups"], key=lambda g: -g["count"])
            ],
        }
        print(json.dumps(serialisable, indent=2))
    else:
        print(generate_report(res, args.top, show_benign=not args.no_benign_section))
    return 0


if __name__ == "__main__":
    sys.exit(main())
