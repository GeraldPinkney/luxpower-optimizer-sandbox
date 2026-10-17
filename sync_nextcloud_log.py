#!/usr/bin/env python3
"""
Syncs /var/nextcloud/data/nextcloud.log from bensonnextcloud (192.168.178.166)
into /data/logs/nextcloud.log in nginx-proxy-manager container for CrowdSec.
Runs silently on success; outputs to stderr on error.
"""
import subprocess
import sys

def main():
    cmd = (
        'ssh -o BatchMode=yes -o ConnectTimeout=10 hermes@192.168.178.166 '
        '"sudo cat /var/nextcloud/data/nextcloud.log" | '
        'docker exec -i nginx-proxy-manager tee /data/logs/nextcloud.log > /dev/null'
    )
    res = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    if res.returncode != 0:
        sys.stderr.write(f"Error syncing nextcloud.log: {res.stderr}\n")
        sys.exit(1)

if __name__ == "__main__":
    main()
