#!/bin/bash
# Daily store-freshness gate (P-64): silent on success, prints the problems and exits 1 on failure.
# Scheduled 09:40, after the 09:20 forecast review whose run it checks (P-72 item 4).
cd /opt/data/scripts || exit 1
out=$(/opt/hermes/.venv/bin/python3 bin/verify_daily_catchup.py 2>&1)
status=$?
if [ "$status" -ne 0 ]; then
    printf '%s\n' "$out"
fi
exit "$status"
