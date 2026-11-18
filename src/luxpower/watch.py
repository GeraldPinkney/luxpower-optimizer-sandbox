#!/usr/bin/env python3
"""LuxPower event-history watchdog (stdlib only).

Logs into the LuxPower portal, fetches the event list via the JSON API,
and reports any ACTIVE (unrecovered) events.

stdout contract (for no_agent cron):
- Reportable active events -> prints a ⚠️ block, one bullet per event
- Nothing to report        -> prints nothing (silent)
- Muted event cleared      -> prints a single ✅ recovery line, and the mute is dropped
- Check failure            -> prints "CHECK_FAILED <reason>", exit 1

Muting: `LUXPOWER_ALERT_MUTE` (or .luxpower_alert_mute.json beside this file) holds
{"muted": [{"key": "W000|Communication failure with battery", "muted_at": "..."}]}.
A muted event stays silent for as long as it is active; the first run that finds it
gone emits the recovery notice and rewrites the file, so the notice fires exactly once.
Keys are "<event code>|<eventText>", so one event can be muted without silencing others.

`portal_active_events()` is the shared portal read: the trial heartbeat derives its
known-fault (expected-outage) suppression from the same call rather than from a
dated marker file, so "the fault is open" has one definition.

Read-only: never acknowledges or modifies anything on the portal.
"""

import http.cookiejar
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

from luxpower import common as lpc  # noqa: E402  (TASK-32: run log)

CHROME = "/opt/data/workspace/pw/browsers/chromium_headless_shell-1234/chrome-linux/headless_shell"
CHROME_PROFILE = "/opt/data/workspace/pw/profile"
EVENT_PAGE = "https://server.luxpowertek.com/WManage/web/analyze/event"

LOGIN_URL = "https://eu.luxpowertek.com/WManage/web/login"
EVENT_API = "https://server.luxpowertek.com/WManage/api/analyze/event/list"
def portal_credentials(env_file=None):
    """Portal login from /opt/data/.luxpower.env (mode 600), resolved at call time.

    Imported lazily so this module keeps working as a standalone script with no
    luxpower_common import of its own.
    """
    from luxpower import common as lpc
    env = lpc.load_portal_env(path=env_file)
    return env["LUX_USER"], env["LUX_PASS"]
TIMEOUT = 30
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) HeadlessChrome/151.0 Safari/537.36")

MUTE_FILE = os.environ.get(
    "LUXPOWER_ALERT_MUTE",
    os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), ".luxpower_alert_mute.json"))


def event_key(e):
    """Stable identity for an event: code + text, so muting is per-event-type."""
    return f"{e.get('event', '')}|{e.get('eventText', '')}".strip("|")


def load_mutes():
    """The mute list, from the store (TASK-55: there is no mute file)."""
    from luxpower import db as _ldb
    return _ldb.mutes()


def save_mutes(mutes):
    """Persist the mute list to the store.

    TASK-54: the JSON file is no longer written, so the `path` argument is gone with
    it. Imported lazily because this module deliberately has no luxpower_common
    dependency; `write` raises if the store does not take the row.
    """
    from luxpower import db as _ldb
    _ldb.write("mute", mutes)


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
                "code": str(e.get("event") or "").strip(),
                "key": event_key(e),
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


def fetch_events_via_portal():
    """Log in and return the raw portal event list. Read-only; raises on failure."""
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    user, password = portal_credentials()
    with post(opener, LOGIN_URL, {"account": user, "password": password}) as resp:
        resp.read()
    return fetch_events(opener)


def portal_active_events(fetch=None):
    """Active (unrecovered) portal events, as the one shared portal read.

    Both this watchdog and the trial heartbeat's known-fault derivation go
    through here, so there is exactly one definition of "active" (status OPEN or
    an empty renormalTime) and one place that knows how to log in. Read-only:
    never acknowledges or modifies anything on the portal. Raises on failure;
    callers decide whether that is a CHECK_FAILED line or a lost suppression.
    """
    return active_events((fetch or fetch_events_via_portal)())


def main(portal_env_file=None):
    try:
        portal_credentials() if portal_env_file is None else portal_credentials(env_file=portal_env_file)
    except Exception as exc:  # noqa: BLE001 - CredentialError or an unreadable file
        print(f"CHECK_FAILED {exc}")
        lpc.log_event("ERROR", "watch_check_failed", stage="credentials", error=str(exc))
        return 1
    try:
        active = portal_active_events()
    except Exception as exc:  # noqa: BLE001
        print(f"CHECK_FAILED {exc}")
        lpc.log_event("ERROR", "watch_check_failed", stage="portal_events", error=str(exc))
        return 1
    mutes = load_mutes()
    active_keys = {e["key"] for e in active}

    # A mute whose event is no longer active has recovered: announce it once, then drop the mute.
    recovered = [m for m in mutes if m["key"] not in active_keys]
    still_muted = [m for m in mutes if m["key"] in active_keys]
    lines = []
    if recovered:
        save_mutes(still_muted)
        for m in recovered:
            code, _, text = m["key"].partition("|")
            lines.append(f"✅ LuxPower event recovered: {code} {text} "
                         f"(muted {m.get('muted_at', 'unknown')}) — alerting live again.")

    muted_keys = {m["key"] for m in still_muted}
    reportable = [e for e in active if e["key"] not in muted_keys]
    if reportable:
        lines.append(f"⚠️ ACTIVE LuxPower event(s) — {len(reportable)} unrecovered:")
        for e in reportable:
            lines.append(f"• [{e['level']}] {e['message']} | started {e['start']} | device {e['serialNum']} ({e['plant']})")
    if lines:
        print("\n".join(lines))
    # TASK-32: the run record, including the quiet runs - a paused job and a healthy
    # silent one look identical from the outside, and this is what tells them apart.
    lpc.log_event("INFO" if not lines else "WARNING", "watch_run",
                  active=len(active), reportable=len(reportable),
                  muted=len(still_muted), recovered=len(recovered),
                  alert='\n'.join(lines) or None)
    return 0

