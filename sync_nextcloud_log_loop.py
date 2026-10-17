#!/usr/bin/env python3
import subprocess
import time

def sync():
    cmd = 'ssh -o BatchMode=yes -o ConnectTimeout=10 hermes@192.168.178.166 "sudo cat /var/nextcloud/data/nextcloud.log" | docker exec -i nginx-proxy-manager tee /data/logs/nextcloud.log > /dev/null'
    subprocess.run(cmd, shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

if __name__ == "__main__":
    while True:
        try:
            sync()
        except Exception:
            pass
        time.sleep(120)
