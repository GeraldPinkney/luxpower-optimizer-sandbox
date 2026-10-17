#!/usr/bin/env python3
"""
Nextcloud CalDAV search & query utility for Gerald's calendars.
Uses credentials from /opt/data/.nextcloud_dav.env
"""

import sys
import os
import urllib.request
import base64
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
import zoneinfo

ENV_FILE = "/opt/data/.nextcloud_dav.env"

def get_creds():
    creds = {}
    if not os.path.exists(ENV_FILE):
        raise FileNotFoundError(f"Missing {ENV_FILE}")
    with open(ENV_FILE) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                creds[k] = v
    user = creds.get("NEXTCLOUD_USER", "gerald")
    pw = creds.get("NEXTCLOUD_APP_PASSWORD")
    if not pw:
        raise ValueError("NEXTCLOUD_APP_PASSWORD not found in env file")
    return user, pw

def get_calendars(user, pw):
    url = f"https://nextcloud.pinkneyindustries.com/remote.php/dav/calendars/{user}/"
    auth = base64.b64encode(f"{user}:{pw}".encode()).decode()
    req = urllib.request.Request(url, headers={"Authorization": f"Basic {auth}", "Depth": "1"}, method="PROPFIND")
    cals = []
    with urllib.request.urlopen(req) as resp:
        tree = ET.fromstring(resp.read().decode())
        for elem in tree.iter("{DAV:}href"):
            href = elem.text.strip()
            # href like /remote.php/dav/calendars/gerald/personal/
            parts = [p for p in href.split("/") if p]
            if len(parts) >= 4 and parts[0] == "remote.php" and parts[1] == "dav" and parts[2] == "calendars":
                if len(parts) >= 5:
                    name = parts[4]
                    if name not in ["inbox", "outbox", "trashbin", "contact_birthdays"]:
                        cals.append(name)
    return list(dict.fromkeys(cals))

def query_events(user, pw, cal_name, start_iso=None, end_iso=None, search_term=None):
    url = f"https://nextcloud.pinkneyindustries.com/remote.php/dav/calendars/{user}/{cal_name}/"
    auth = base64.b64encode(f"{user}:{pw}".encode()).decode()

    time_filter = ""
    if start_iso and end_iso:
        time_filter = f'<C:time-range start="{start_iso}" end="{end_iso}"/>'

    body = f'''<?xml version="1.0" encoding="utf-8" ?>
<C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">
    <D:prop>
        <C:calendar-data/>
    </D:prop>
    <C:filter>
        <C:comp-filter name="VCALENDAR">
            <C:comp-filter name="VEVENT">
                {time_filter}
            </C:comp-filter>
        </C:comp-filter>
    </C:filter>
</C:calendar-query>'''

    req = urllib.request.Request(url, data=body.encode(), headers={
        "Authorization": f"Basic {auth}",
        "Depth": "1",
        "Content-Type": "application/xml; charset=utf-8"
    }, method="REPORT")

    events = []
    try:
        with urllib.request.urlopen(req) as resp:
            data = resp.read().decode()
    except Exception as e:
        print(f"Error querying {cal_name}: {e}", file=sys.stderr)
        return events

    raw_events = data.split("BEGIN:VEVENT")
    for chunk in raw_events[1:]:
        chunk = chunk.split("END:VEVENT")[0]
        lines = [l.strip() for l in chunk.split("\n")]
        ev = {}
        for l in lines:
            if ":" in l:
                k, v = l.split(":", 1)
                k_clean = k.split(";")[0]
                ev[k_clean] = v
        if search_term and search_term.lower() not in chunk.lower():
            continue
        if "SUMMARY" in ev:
            events.append(ev)
    return events


import uuid

def create_event(user, pw, cal_name, summary, start_time_iso, end_time_iso, description="", location=""):
    cal_url = f"https://nextcloud.pinkneyindustries.com/remote.php/dav/calendars/{user}/{cal_name}/"
    auth = base64.b64encode(f"{user}:{pw}".encode()).decode()
    uid = str(uuid.uuid4())

    ical_content = f"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Hermes Agent//Nextcloud Calendar 1.0//EN
BEGIN:VEVENT
UID:{uid}
DTSTAMP:{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}
DTSTART:{start_time_iso}
DTEND:{end_time_iso}
SUMMARY:{summary}
DESCRIPTION:{description}
LOCATION:{location}
END:VEVENT
END:VCALENDAR"""

    event_url = f"{cal_url}{uid}.ics"
    req = urllib.request.Request(event_url, data=ical_content.encode(), headers={
        "Authorization": f"Basic {auth}",
        "Content-Type": "text/calendar; charset=utf-8"
    }, method="PUT")

    try:
        with urllib.request.urlopen(req) as resp:
            if resp.status in [200, 201, 204]:
                return {"status": "success", "event_url": event_url, "uid": uid}
            else:
                return {"status": "error", "message": f"HTTP Status {resp.status}"}
    except urllib.error.HTTPError as e:
        return {"status": "error", "message": f"HTTP Error {e.code}: {e.reason}"}
    except Exception as e:
        return {"status": "error", "message": str(e)}

if __name__ == "__main__":
    user, pw = get_creds()
    cals = get_calendars(user, pw)
    print(f"Available calendars for {user}: {cals}")
    
    if len(sys.argv) > 1:
        action = sys.argv[1]
        
        if action == "search" and len(sys.argv) > 2:
            term = sys.argv[2]
            print(f"\nSearching for '{term}':")
            for c in cals:
                found = query_events(user, pw, c, search_term=term)
                for ev in found:
                    print(f"[{c}] {ev.get('DTSTART', '')} -> {ev.get('SUMMARY', '')} ({ev.get('LOCATION', '')})")
        elif action == "add" and len(sys.argv) > 5: # add <calendar> <summary> <start_iso> <end_iso> [description] [location]
            cal_name = sys.argv[2]
            summary = sys.argv[3]
            start_iso = sys.argv[4]
            end_iso = sys.argv[5]
            description = sys.argv[6] if len(sys.argv) > 6 else ""
            location = sys.argv[7] if len(sys.argv) > 7 else ""
            
            if cal_name not in cals:
                print(f"Error: Calendar '{cal_name}' not found.", file=sys.stderr)
                sys.exit(1)
            
            print(f"Adding event to '{cal_name}': {summary} from {start_iso} to {end_iso}...")
            result = create_event(user, pw, cal_name, summary, start_iso, end_iso, description, location)
            print(result)
        else:
            print(f"Usage: {sys.argv[0]} search <term>", file=sys.stderr)
            print(f"       {sys.argv[0]} add <calendar_name> <summary> <start_iso> <end_iso> [description] [location]", file=sys.stderr)
            sys.exit(1)
    else:
        print(f"Usage: {sys.argv[0]} search <term>", file=sys.stderr)
        print(f"       {sys.argv[0]} add <calendar_name> <summary> <start_iso> <end_iso> [description] [location]", file=sys.stderr)
        sys.exit(1)

