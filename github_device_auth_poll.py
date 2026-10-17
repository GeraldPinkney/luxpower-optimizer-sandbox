#!/usr/bin/env python3
import json, time, urllib.request, os, sys

device_code = sys.argv[1] if len(sys.argv) > 1 else ""
interval = int(sys.argv[2]) if len(sys.argv) > 2 else 5

if not device_code:
    print("Error: Missing device_code", file=sys.stderr)
    sys.exit(1)

url = "https://github.com/login/oauth/access_token"
client_id = "178c6fc778ccc68e1d6a"

while True:
    time.sleep(interval)
    payload = json.dumps({
        "client_id": client_id,
        "device_code": device_code,
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code"
    }).encode("utf-8")

    req = urllib.request.Request(url, data=payload, headers={
        "Accept": "application/json",
        "Content-Type": "application/json"
    })

    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            data = json.loads(res.read().decode())
            if "access_token" in data:
                token = data["access_token"]
                
                # Fetch user login
                user_req = urllib.request.Request("https://api.github.com/user", headers={
                    "Authorization": f"token {token}",
                    "User-Agent": "hermes-agent"
                })
                user_login = "user"
                try:
                    with urllib.request.urlopen(user_req, timeout=10) as ures:
                        udata = json.loads(ures.read().decode())
                        user_login = udata.get("login", "user")
                except Exception as ue:
                    print(f"Warning: could not fetch user login: {ue}", file=sys.stderr)

                # Store token in ~/.config/gh/hosts.yml and /opt/data/.env
                gh_dir = os.path.expanduser("~/.config/gh")
                os.makedirs(gh_dir, exist_ok=True)
                hosts_path = os.path.join(gh_dir, "hosts.yml")
                with open(hosts_path, "w") as f:
                    f.write(f"github.com:\n    users:\n        {user_login}:\n            oauth_token: {token}\n    git_protocol: https\n    oauth_token: {token}\n    user: {user_login}\n")
                os.chmod(hosts_path, 0o600)

                env_path = "/opt/data/.env"
                env_lines = []
                if os.path.exists(env_path):
                    with open(env_path) as ef:
                        env_lines = [l for l in ef if not l.startswith("GITHUB_TOKEN=")]
                env_lines.append(f"GITHUB_TOKEN={token}\n")
                with open(env_path, "w") as ef:
                    ef.writelines(env_lines)

                print(f"SUCCESS: GitHub Auth complete for user '{user_login}'")
                sys.exit(0)

            error = data.get("error", "")
            if error == "authorization_pending":
                continue
            elif error == "slow_down":
                interval += 5
            elif error in ("expired_token", "access_denied"):
                print(f"Failed: {error}", file=sys.stderr)
                sys.exit(1)
            else:
                print(f"Unexpected response: {data}", file=sys.stderr)
    except Exception as e:
        print(f"Polling exception: {e}", file=sys.stderr)
