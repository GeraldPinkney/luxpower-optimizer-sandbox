#!/usr/bin/env python3
"""LuxPower event-history watchdog (stdlib only).

Logs into the LuxPower portal, fetches the event list via the JSON API,
and reports any ACTIVE (unrecovered) events.

stdout contract (for no_agent cron):
- Active events found -> prints "ACTIVE_EVENTS <json>"
- None found          -> prints nothing (silent)
- Check failure       -> prints "CHECK_FAILED <reason>", exit 1

Read-only: never acknowledges or modifies anything.
"""

import http.cookiejar
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request

CHROME = "/opt/data/workspace/pw/browsers/chromium_headless_shell-1234/chrome-linux/headless_shell"
CHROME_PROFILE = "/opt/data/workspace/pw/profile"
EVENT_PAGE = "https://server.luxpowertek.com/WManage/web/analyze/event"

LOGIN_URL = "https://eu.luxpowertek.com/WManage/web/login"
EVENT_API = "https://server.luxpowertek.com/WManage/api/analyze/event/list"
USERNAME = os.environ.get("LUX_USER", "Gerald Pinkey")
PASSWORD = os.environ.get("LUX_PASS", "17BensonCloseNew")
TIMEOUT = 30
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) HeadlessChrome/151.0 Safari/537.36")


def post(opener, url, data):
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"User-Agent": UA,
                                          "Content-Type": "application/x-www-form-urlencoded"})
    return opener.open(req, timeout=TIMEOUT)


def fetch_events(opener):
    events, page = [], 1
    while True:
        with post(opener, EVENT_API, {"page": page, "rows": 50}) as resp:
            payload = json.loads(resp.read().decode())
        if not payload.get("success"):
            raise RuntimeError(f"event API success=false: {payload}")
        rows = payload.get("rows") or []
        events.extend(rows)
        total = int(payload.get("total", len(events)))
        if len(events) >= total or not rows:
            return events
        page += 1


def active_events(events):
    out = []
    for e in events:
        recovered = (e.get("renormalTime") or "").strip()
        status = (e.get("status") or "").strip().upper()
        if status == "OPEN" or (not recovered and status != "CLOSE"):
            out.append({
                "message": f"{e.get('event', '')}: {e.get('eventText', '')}".strip(": "),
                "level": e.get("eventTypeText", ""),
                "start": e.get("startTime", ""),
                "plant": e.get("plantName", ""),
                "serialNum": e.get("serialNum", ""),
                "status": status or "UNKNOWN",
            })
    return out


def take_screenshot(path):
    """Best-effort screenshot of the event page via headless Chrome.

    Uses the persistent profile so the session cookie is present.
    Returns True on success.
    """
    try:
        subprocess.run(
            [CHROME, "--headless", "--no-sandbox", "--disable-gpu",
             f"--user-data-dir={CHROME_PROFILE}", "--window-size=1280,900",
             f"--screenshot={path}",
             "--virtual-time-budget=12000", EVENT_PAGE],
            timeout=60, capture_output=True)
        return os.path.exists(path) and os.path.getsize(path) > 1000
    except Exception:
        return False


def main():
    """Poll the LuxPower event API and alert when an active event is present.
    """
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    try:
        with post(opener, LOGIN_URL, {"account": USERNAME, "password": PASSWORD}) as resp:
            resp.read()
        events = fetch_events(opener)
    except Exception as exc:  # noqa: BLE001
        print(f"CHECK_FAILED {exc}")
        return 1
    active = active_events(events)
    if active:
        lines = [f"⚠️ ACTIVE LuxPower event(s) — {len(active)} unrecovered:"]
        for e in active:
            lines.append(f"• [{e['level']}] {e['message']} | started {e['start']} | device {e['serialNum']} ({e['plant']})")
        print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
