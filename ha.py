#!/usr/bin/env python3
import os, sys, json, urllib.request, urllib.error

def load_env():
    env = {}
    env_file = os.environ.get("HA_ENV_FILE", "/opt/data/.homeassistant.env")
    if os.path.exists(env_file):
        with open(env_file) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    k, v = line.split('=', 1)
                    k = k.strip()
                    v = v.strip()
                    if len(v) >= 2 and v.startswith('"') and v.endswith('"'):
                        v = v[1:-1]
                    env[k] = v
    return env

def ha_request(endpoint, method='GET', data=None):
    env = load_env()
    base_url = env.get('HA_URL', 'http://192.168.178.84').rstrip('/')
    token = env.get('HA_TOKEN', '')
    url = f"{base_url}/api/{endpoint.lstrip('/')}"
    
    headers = {
        'Authorization': f'Bearer {token}',
        'Content-Type': 'application/json'
    }
    
    payload = json.dumps(data).encode('utf-8') if data else None
    req = urllib.request.Request(url, data=payload, headers=headers, method=method)
    
    with urllib.request.urlopen(req, timeout=10) as res:
        return json.loads(res.read().decode('utf-8'))

def main(argv=None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    
    if len(argv) < 1:
        print("Usage: ha.py [ping | states | state <entity_id> | service <domain> <service> [json_payload]]")
        return 1
        
    cmd = argv[0].lower()
    
    try:
        if cmd == 'ping':
            res = ha_request('/')
            print(res.get('message', 'Connected'))
        elif cmd == 'states':
            states = ha_request('/states')
            for s in states:
                print(f"{s['entity_id']}: {s['state']} (updated: {s.get('last_updated', '')})")
        elif cmd == 'state':
            if len(argv) < 2:
                print("Usage: ha.py state <entity_id>")
                return 1
            s = ha_request(f"/states/{argv[1]}")
            print(json.dumps(s, indent=2))
        elif cmd == 'service':
            if len(argv) < 3:
                print("Usage: ha.py service <domain> <service> [json_payload]")
                return 1
            domain, service = argv[1], argv[2]
            try:
                payload = json.loads(argv[3]) if len(argv) > 3 else {}
            except json.JSONDecodeError as e:
                print(f"Error parsing JSON payload: {e}", file=sys.stderr)
                return 1
                
            res = ha_request(f"/services/{domain}/{service}", method='POST', data=payload)
            print(json.dumps(res, indent=2))
        else:
            print("Unknown command:", cmd)
    except urllib.error.HTTPError as e:
        print(f"HTTP Error {e.code}: {e.reason}", file=sys.stderr)
        return 1
        
    return 0

if __name__ == '__main__':
    sys.exit(main())
