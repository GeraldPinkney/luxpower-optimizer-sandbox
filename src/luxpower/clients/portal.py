"""Shared read-only LuxPower WManage portal authentication & JSON client (stdlib only).

Used by ``ha_sync.py``, ``watch.py``, and (for low-level cookie-opener/form-request
construction) ``wmanage_readonly.py``. Strictly read-only: contains zero inverter
write or control endpoints.
"""

from __future__ import annotations

import http.cookiejar
import json
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

from luxpower import common as lpc

DEFAULT_LOGIN_URL = "https://eu.luxpowertek.com/WManage/web/login"
DEFAULT_RUNTIME_API = "https://server.luxpowertek.com/WManage/api/inverter/getInverterRuntime"
DEFAULT_INFO_API = "https://server.luxpowertek.com/WManage/api/inverter/getInverterInfo"
DEFAULT_EVENT_API = "https://server.luxpowertek.com/WManage/api/analyze/event/list"
DEFAULT_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"
DEFAULT_TIMEOUT_S = 15.0
DEFAULT_EVENT_TIMEOUT_S = 30.0
DEFAULT_EVENT_PAGE_SIZE = 50


def load_portal_credentials(env_file: str | None = None) -> tuple[str, str]:
    """Resolve LuxPower portal ``(username, password)`` at call time via ``luxpower.common``."""
    env = lpc.load_portal_env(path=env_file)
    return env["LUX_USER"], env["LUX_PASS"]


def build_opener() -> urllib.request.OpenerDirector:
    """Create a cookie-backed urllib opener for a single LuxPower portal session."""
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def build_form_request(
    url: str,
    data: Mapping[str, Any],
    *,
    user_agent: str = DEFAULT_USER_AGENT,
) -> urllib.request.Request:
    """Build a form-encoded POST request with consistent headers."""
    body = urllib.parse.urlencode(data).encode("utf-8")
    return urllib.request.Request(  # noqa: S310  # http/https URL from config or fixed endpoint
        url,
        data=body,
        method="POST",
        headers={
            "User-Agent": user_agent,
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )


def post_form(
    opener: Any,
    url: str,
    data: Mapping[str, Any],
    *,
    timeout: float = DEFAULT_TIMEOUT_S,
    user_agent: str = DEFAULT_USER_AGENT,
) -> Any:
    """POST form-encoded data and return the raw context-managed response handle."""
    req = build_form_request(url, data, user_agent=user_agent)
    return opener.open(req, timeout=timeout)


def post_json(
    opener: Any,
    url: str,
    data: Mapping[str, Any],
    *,
    timeout: float = DEFAULT_TIMEOUT_S,
    user_agent: str = DEFAULT_USER_AGENT,
) -> Any:
    """POST form-encoded data, deterministically close the response, and decode UTF-8 JSON."""
    with post_form(opener, url, data, timeout=timeout, user_agent=user_agent) as resp:
        return json.loads(resp.read().decode("utf-8"))


def login_web(
    opener: Any,
    username: str,
    password: str,
    *,
    login_url: str = DEFAULT_LOGIN_URL,
    timeout: float = DEFAULT_TIMEOUT_S,
    user_agent: str = DEFAULT_USER_AGENT,
) -> None:
    """Authenticate an opener against the LuxPower web login endpoint."""
    with post_form(
        opener,
        login_url,
        {"account": username, "password": password},
        timeout=timeout,
        user_agent=user_agent,
    ) as resp:
        resp.read()


class PortalClient:
    """Context-managed read-only LuxPower web portal session."""

    def __init__(
        self,
        *,
        username: str | None = None,
        password: str | None = None,
        env_file: str | None = None,
        login_url: str = DEFAULT_LOGIN_URL,
        runtime_api: str = DEFAULT_RUNTIME_API,
        event_api: str = DEFAULT_EVENT_API,
        timeout: float = DEFAULT_TIMEOUT_S,
        user_agent: str = DEFAULT_USER_AGENT,
        opener_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._username = username
        self._password = password
        self._env_file = env_file
        self.login_url = login_url
        self.runtime_api = runtime_api
        self.event_api = event_api
        self.timeout = float(timeout)
        self.user_agent = user_agent
        self._opener_factory = opener_factory or build_opener
        self._opener: Any = None

    def __enter__(self) -> PortalClient:
        return self

    def __exit__(self, *_exc_info: Any) -> None:
        self.close()

    def close(self) -> None:
        """Drop session opener reference."""
        self._opener = None

    @property
    def opener(self) -> Any:
        if self._opener is None:
            raise RuntimeError("PortalClient is not logged in; call login() first")
        return self._opener

    def login(self) -> None:
        """Open a fresh cookie session and authenticate with the web login endpoint."""
        if self._username is not None and self._password is not None:
            user, password = self._username, self._password
        else:
            user, password = load_portal_credentials(env_file=self._env_file)
        opener = self._opener_factory()
        login_web(
            opener,
            user,
            password,
            login_url=self.login_url,
            timeout=self.timeout,
            user_agent=self.user_agent,
        )
        self._opener = opener

    def post_json(
        self,
        url: str,
        data: Mapping[str, Any],
        *,
        timeout: float | None = None,
    ) -> Any:
        """POST form data on the authenticated session and decode the JSON response."""
        return post_json(
            self.opener,
            url,
            data,
            timeout=self.timeout if timeout is None else timeout,
            user_agent=self.user_agent,
        )

    def fetch_runtime(self, serial_num: str, *, runtime_api: str | None = None) -> Any:
        """Fetch raw ``getInverterRuntime`` payload for ``serial_num``."""
        return self.post_json(runtime_api or self.runtime_api, {"serialNum": serial_num})

    def fetch_events(
        self,
        *,
        event_api: str | None = None,
        page_size: int = DEFAULT_EVENT_PAGE_SIZE,
        max_pages: int = 50,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        """Paginate the read-only portal event list until all rows are retrieved."""
        events: list[dict[str, Any]] = []
        page = 1
        target_url = event_api or self.event_api
        while True:
            if page > max_pages:
                raise RuntimeError(f"event API pagination exceeded max_pages={max_pages}")
            payload = self.post_json(
                target_url,
                {"page": page, "rows": page_size},
                timeout=timeout,
            )
            if not payload.get("success"):
                detail = str(payload.get("msg") or payload.get("message") or "success=false")
                raise RuntimeError(f"event API success=false: {detail[:200]}")
            rows = payload.get("rows") or []
            events.extend(rows)
            total = int(payload.get("total", len(events)))
            if len(events) >= total or not rows:
                return events
            page += 1
