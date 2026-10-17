#!/usr/bin/env python3
"""
Container Update Watchdog Script for Gerald's Homelab
---------------------------------------------------
Checks running Docker containers against remote Docker Hub/OCI registries
by comparing local RepoDigests with remote Manifest Index Digests.

Design & Behavior:
  - Stdlib-only Python 3.13 (no external dependencies required)
  - Non-destructive: performs network checks without pulling images or restarting containers
  - Silent-on-success / alert-on-update by default (customizable via flags)
  - Saves last known state to prevent repeated notifications for the same update

Usage:
  python3 container_update_check.py          # Silent if all up-to-date; prints alert if updates found
  python3 container_update_check.py --check  # Prints detailed status table for all containers
  python3 container_update_check.py --json   # Outputs status as JSON
"""

import sys
import json
import os
import argparse
import subprocess
import urllib.request
import urllib.error

STATE_FILE = "/opt/data/scripts/.container_updates_state.json"

def get_running_containers():
    """Returns list of dicts for all running containers."""
    cmd = ["docker", "ps", "--format", "{{json .}}"]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        sys.stderr.write(f"Error running docker ps: {res.stderr}\n")
        sys.exit(1)
    
    containers = []
    for line in res.stdout.strip().split("\n"):
        if line.strip():
            try:
                containers.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return containers

def get_local_image_digest(image_name):
    """Returns the RepoDigest for a locally stored image."""
    cmd = ["docker", "image", "inspect", image_name]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        return None
    try:
        data = json.loads(res.stdout)[0]
        digests = data.get("RepoDigests", [])
        if digests:
            full_digest = digests[0]
            if "@" in full_digest:
                return full_digest.split("@")[1]
            return full_digest
    except (json.JSONDecodeError, IndexError, KeyError):
        pass
    return None

def parse_image_name(image_str):
    """Parses 'repo/name:tag' into (repo, tag). Defaults tag to 'latest'."""
    if ":" in image_str:
        repo, tag = image_str.rsplit(":", 1)
    else:
        repo, tag = image_str, "latest"
    
    # Handle official library images (e.g. 'redis' -> 'library/redis')
    if "/" not in repo:
        repo = f"library/{repo}"
    
    return repo, tag

def get_remote_manifest_digest(repo, tag):
    """Queries Docker Registry v2 API for the remote Docker-Content-Digest header."""
    token_url = f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repo}:pull"
    req = urllib.request.Request(token_url)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            token_data = json.loads(resp.read().decode("utf-8"))
            token = token_data.get("token")
    except urllib.error.HTTPError as e:
        if e.code in (401, 404):
            return None, "SKIPPED_LOCAL_BUILD"
        return None, f"HTTP Error {e.code}: {e.reason}"
    except Exception as e:
        return None, f"Registry error: {e}"

    if not token:
        return None, "Failed to retrieve auth token"

    manifest_url = f"https://registry-1.docker.io/v2/{repo}/manifests/{tag}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.index.v1+json"
    }
    req = urllib.request.Request(manifest_url, headers=headers, method="HEAD")
    
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            digest = resp.headers.get("Docker-Content-Digest")
            if digest:
                return digest, None
            return None, "Missing Docker-Content-Digest header"
    except urllib.error.HTTPError as e:
        if e.code in (401, 404):
            return None, "SKIPPED_LOCAL_BUILD"
        return None, f"HTTP Error {e.code}: {e.reason}"
    except Exception as e:
        return None, f"Registry request error: {e}"

def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def save_state(state):
    try:
        with open(STATE_FILE, "w") as f:
            json.dump(state, f, indent=2)
    except Exception as e:
        sys.stderr.write(f"Warning: Failed to save state file: {e}\n")

def check_updates():
    containers = get_running_containers()
    results = []

    for c in containers:
        c_name = c.get("Names", "unknown")
        c_image = c.get("Image", "")
        
        local_digest = get_local_image_digest(c_image)
        if not local_digest:
            results.append({
                "container": c_name,
                "image": c_image,
                "status": "SKIPPED_LOCAL_BUILD",
                "local_digest": None,
                "remote_digest": None,
                "error": "No remote repository digest (locally built image)"
            })
            continue
        
        repo, tag = parse_image_name(c_image)
        remote_digest, error = get_remote_manifest_digest(repo, tag)
        
        if error == "SKIPPED_LOCAL_BUILD":
            results.append({
                "container": c_name,
                "image": c_image,
                "status": "SKIPPED_LOCAL_BUILD",
                "local_digest": local_digest,
                "remote_digest": None,
                "error": "Image not found on remote registry (local image)"
            })
        elif error:
            results.append({
                "container": c_name,
                "image": c_image,
                "status": "CHECK_ERROR",
                "local_digest": local_digest,
                "remote_digest": None,
                "error": error
            })
        elif local_digest == remote_digest:
            results.append({
                "container": c_name,
                "image": c_image,
                "status": "UP_TO_DATE",
                "local_digest": local_digest,
                "remote_digest": remote_digest,
                "error": None
            })
        else:
            results.append({
                "container": c_name,
                "image": c_image,
                "status": "UPDATE_AVAILABLE",
                "local_digest": local_digest,
                "remote_digest": remote_digest,
                "error": None
            })

    return results

def main():
    parser = argparse.ArgumentParser(description="Container Update Watchdog")
    parser.add_argument("--check", action="store_true", help="Print full status table for all containers")
    parser.add_argument("--json", action="store_true", help="Output results in JSON format")
    args = parser.parse_args()

    results = check_updates()
    updates_available = [r for r in results if r["status"] == "UPDATE_AVAILABLE"]
    
    if args.json:
        print(json.dumps(results, indent=2))
        return

    if args.check:
        print("=== Container Update Watchdog Status ===")
        print(f"{'CONTAINER':<22} | {'IMAGE':<32} | {'STATUS':<20}")
        print("-" * 80)
        for r in results:
            print(f"{r['container']:<22} | {r['image']:<32} | {r['status']:<20}")
        
        if updates_available:
            print("\n--- Details on Available Updates ---")
            for u in updates_available:
                print(f"Container:     {u['container']}")
                print(f"Image:         {u['image']}")
                print(f"Local Digest:  {u['local_digest']}")
                print(f"Remote Digest: {u['remote_digest']}")
                print("-" * 50)
        return

    state = load_state()
    new_updates = []

    for u in updates_available:
        c_name = u["container"]
        remote_digest = u["remote_digest"]
        if state.get(c_name) != remote_digest:
            new_updates.append(u)
            state[c_name] = remote_digest

    if new_updates:
        print("[ALERT] New Docker container updates available:")
        for u in new_updates:
            print(f"  - Container: {u['container']} ({u['image']})")
            print(f"    Current Digest: {u['local_digest'][:19]}...")
            print(f"    Latest Digest:  {u['remote_digest'][:19]}...")
        save_state(state)

if __name__ == "__main__":
    main()
