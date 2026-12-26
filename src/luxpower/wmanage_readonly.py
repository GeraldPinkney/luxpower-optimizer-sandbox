"""Read-only LuxPower WManage cloud client (stdlib only).

Authenticates against ``LUX_BASE_URL`` (default ``https://eu.luxpowertek.com``),
follows ``needReloginCluster`` / ``reloginClusterUrl`` onto the regional cluster
host (for example ``https://server.luxpowertek.com``), reads inverter hold-register
parameter blocks via ``POST /WManage/web/maintain/remoteRead/read``, and reads
portal events via ``POST /WManage/api/analyze/event/list``.

Strictly read-only: no parameter-mutation or device-control endpoints exist in
this module.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from typing import Any

from luxpower import common as lpc
from luxpower import watch as lpw
from luxpower.clients import portal as _portal

DEFAULT_BASE_URL = "https://eu.luxpowertek.com"
BASE_URL_ENV = "LUX_BASE_URL"
DEFAULT_TIMEOUT_S = 30.0
DEFAULT_READ_TIMEOUT_S = 45.0
DEFAULT_REGISTER_BLOCKS: tuple[tuple[int, int], ...] = ((0, 127), (127, 127))
DEFAULT_EVENT_PAGE_SIZE = 50
DEFAULT_USER_AGENT = _portal.DEFAULT_USER_AGENT

LOGIN_API_PATH = "/WManage/api/login"
REMOTE_READ_PATH = "/WManage/web/maintain/remoteRead/read"
EVENT_LIST_PATH = "/WManage/api/analyze/event/list"

VOLATILE_PARAM_FIELDS = frozenset({
    "valueFrame",
    "HOLD_TIME",
    "inverterRuntimeDeviceTime",
})
_READ_METADATA_KEYS = frozenset({"success", "serialNum", "msg", "message"})


class WManageError(RuntimeError):
    """Base exception for read-only WManage client failures."""


class WManageAuthError(WManageError):
    """Authentication failure or HTTP 401/403 from WManage."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class WManageHTTPError(WManageError):
    """Non-2xx HTTP status returned by WManage."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        url: str,
        body_snippet: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.url = url
        self.body_snippet = body_snippet


class WManageTransportError(WManageError):
    """Network, DNS, socket, or timeout failure talking to WManage."""


class WManageProtocolError(WManageError):
    """Malformed JSON or unexpected response structure from WManage."""


class WManageApiError(WManageError):
    """Valid JSON response carrying ``success: false``."""

    def __init__(self, message: str, *, payload: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.payload = payload


def resolve_base_url(base_url: str | None = None) -> str:
    """Resolve and validate the WManage base URL (explicit arg > LUX_BASE_URL > default)."""
    raw = (base_url if base_url is not None else os.environ.get(BASE_URL_ENV) or DEFAULT_BASE_URL).strip()
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"invalid WManage base URL: {raw!r}")
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme}://{parsed.netloc}{path}"


_ALLOWED_CLUSTER_DOMAIN = "luxpowertek.com"
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def extract_cluster_base(
    relogin_url: str,
    *,
    fallback_scheme: str = "https",
    allow_http_loopback: bool = False,
) -> str:
    """Extract and validate ``scheme://host[:port]`` from ``reloginClusterUrl``.

    Enforces HTTPS (except optional loopback HTTP for tests), rejects embedded
    userinfo credentials, and restricts hosts to ``luxpowertek.com`` or its
    subdomains so login credentials can never be forwarded to an untrusted host.
    """
    raw = (relogin_url or "").strip()
    if not raw:
        raise WManageProtocolError("reloginClusterUrl is empty")
    candidate = raw if "://" in raw else f"{fallback_scheme}://{raw}"
    parsed = urllib.parse.urlsplit(candidate)
    if not parsed.netloc:
        raise WManageProtocolError(f"invalid reloginClusterUrl: {relogin_url!r}")
    if parsed.username is not None or parsed.password is not None:
        raise WManageProtocolError(f"reloginClusterUrl must not embed credentials: {relogin_url!r}")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise WManageProtocolError(f"invalid port in reloginClusterUrl: {relogin_url!r}") from exc

    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").rstrip(".").lower()
    if not host:
        raise WManageProtocolError(f"invalid host in reloginClusterUrl: {relogin_url!r}")

    is_loopback = host in _LOOPBACK_HOSTS
    if scheme != "https" and not (scheme == "http" and allow_http_loopback and is_loopback):
        raise WManageProtocolError(
            f"reloginClusterUrl must use https scheme, got {parsed.scheme!r}: {relogin_url!r}"
        )
    if not (
        host == _ALLOWED_CLUSTER_DOMAIN
        or host.endswith(f".{_ALLOWED_CLUSTER_DOMAIN}")
        or (allow_http_loopback and is_loopback)
    ):
        raise WManageProtocolError(
            f"reloginClusterUrl host {host!r} is outside allowed domain {_ALLOWED_CLUSTER_DOMAIN}"
        )
    return f"{scheme}://{parsed.netloc}"


_extract_cluster_base = extract_cluster_base


def _default_opener_factory() -> urllib.request.OpenerDirector:
    """Create a cookie-backed urllib opener for a single WManage host session."""
    return _portal.build_opener()


def extract_inverter_serials(login_payload: dict[str, Any] | None) -> list[str]:
    """Return deduplicated inverter serial numbers in order from a login response."""
    if not isinstance(login_payload, dict):
        return []
    plants = login_payload.get("plants")
    if not isinstance(plants, list):
        return []
    seen: set[str] = set()
    serials: list[str] = []
    for plant in plants:
        if not isinstance(plant, dict):
            continue
        inverters = plant.get("inverters")
        if not isinstance(inverters, list):
            continue
        for inv in inverters:
            if not isinstance(inv, dict):
                continue
            sn = str(inv.get("serialNum") or "").strip()
            if sn and sn not in seen:
                seen.add(sn)
                serials.append(sn)
    return serials


class WManageReadOnlyClient:
    """Read-only HTTP session client for the LuxPower WManage cloud API."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        username: str | None = None,
        password: str | None = None,
        inverter_sn: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_S,
        read_timeout: float = DEFAULT_READ_TIMEOUT_S,
        opener_factory: Callable[[], Any] | None = None,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self.base_url = resolve_base_url(base_url)
        self.active_base_url = self.base_url
        self._username = username
        self._password = password
        self.inverter_sn = str(inverter_sn).strip() if inverter_sn else None
        self.timeout = float(timeout)
        self.read_timeout = float(read_timeout)
        if self.timeout <= 0 or self.read_timeout <= 0:
            raise ValueError("timeouts must be positive")
        self._opener_factory = opener_factory or _default_opener_factory
        self._user_agent = user_agent
        self._opener: Any = None
        self._login_info: dict[str, Any] | None = None
        self._cluster_relogged = False
        self._authenticated = False

    def __repr__(self) -> str:
        return (
            f"<WManageReadOnlyClient base_url={self.active_base_url!r} "
            f"authenticated={self._authenticated}>"
        )

    def __enter__(self) -> WManageReadOnlyClient:
        return self

    def __exit__(self, *_exc_info: Any) -> None:
        self.close()

    def close(self) -> None:
        """Drop session state and opener references."""
        self._opener = None
        self._authenticated = False

    @property
    def is_authenticated(self) -> bool:
        """True when a login session is active."""
        return self._authenticated

    @property
    def cluster_relogged(self) -> bool:
        """True when login followed ``needReloginCluster`` onto a cluster host."""
        return self._cluster_relogged

    @property
    def login_info(self) -> dict[str, Any] | None:
        """Shallow copy of the last login payload, or None before login."""
        return dict(self._login_info) if self._login_info is not None else None

    @property
    def inverter_serials(self) -> list[str]:
        """Inverter serial numbers discovered during login."""
        return extract_inverter_serials(self._login_info)

    def _resolve_credentials(self) -> tuple[str, str]:
        if self._username is None and self._password is None:
            env = lpc.load_portal_env()
            return env["LUX_USER"], env["LUX_PASS"]
        user = (self._username or "").strip()
        pw = self._password or ""
        if not user or not pw:
            raise lpc.CredentialError(
                "incomplete credentials passed to WManageReadOnlyClient "
                "(expected both username and password)"
            )
        return user, pw

    def _post_form(
        self,
        url: str,
        data: dict[str, Any],
        *,
        timeout: float,
    ) -> dict[str, Any]:
        if self._opener is None:
            raise WManageTransportError("no active HTTP opener; call login() first")
        req = _portal.build_form_request(url, data, user_agent=self._user_agent)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                raw_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
            finally:
                exc.close()
            if exc.code in (401, 403):
                raise WManageAuthError(
                    f"WManage returned HTTP {exc.code} for {url}",
                    status_code=exc.code,
                ) from None
            raise WManageHTTPError(
                f"WManage returned HTTP {exc.code} for {url}",
                status_code=exc.code,
                url=url,
                body_snippet=err_body,
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise WManageTransportError(f"transport error calling {url}: {exc}") from exc

        try:
            text = raw_bytes.decode("utf-8")
            payload = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WManageProtocolError(f"malformed JSON response from {url}: {exc}") from exc
        if not isinstance(payload, dict):
            raise WManageProtocolError(
                f"expected JSON object from {url}, got {type(payload).__name__}"
            )
        return payload

    def login(self) -> dict[str, Any]:
        """Authenticate against ``base_url`` and follow cluster relogin when requested."""
        user, password = self._resolve_credentials()
        self._authenticated = False
        self._cluster_relogged = False
        self.active_base_url = self.base_url
        self._opener = self._opener_factory()

        login_url = f"{self.base_url}{LOGIN_API_PATH}"
        payload = self._post_form(
            login_url,
            {"account": user, "password": password},
            timeout=self.timeout,
        )
        if payload.get("success") is False:
            detail = payload.get("msg") or payload.get("message") or "success=false"
            raise WManageAuthError(f"WManage login rejected: {detail}")
        if payload.get("success") is not True:
            raise WManageProtocolError(
                f"WManage login returned non-True success flag: {payload.get('success')!r}"
            )

        final_payload = payload
        if payload.get("needReloginCluster"):
            relogin_raw = str(payload.get("reloginClusterUrl") or "").strip()
            if not relogin_raw:
                raise WManageProtocolError(
                    "login returned needReloginCluster=true without reloginClusterUrl"
                )
            fallback_scheme = urllib.parse.urlsplit(self.base_url).scheme or "https"
            cluster_base = _extract_cluster_base(relogin_raw, fallback_scheme=fallback_scheme)
            if cluster_base == self.base_url:
                raise WManageProtocolError(
                    f"cluster relogin points back to current host {cluster_base}"
                )

            # Cluster hosts require their own session cookie jar before serving reads.
            self._opener = self._opener_factory()
            self.active_base_url = cluster_base
            cluster_payload = self._post_form(
                f"{cluster_base}{LOGIN_API_PATH}",
                {"account": user, "password": password},
                timeout=self.timeout,
            )
            if cluster_payload.get("success") is False:
                detail = cluster_payload.get("msg") or cluster_payload.get("message") or "success=false"
                raise WManageAuthError(f"WManage cluster relogin rejected: {detail}")
            if cluster_payload.get("success") is not True:
                raise WManageProtocolError(
                    f"WManage cluster relogin returned non-True success flag: {cluster_payload.get('success')!r}"
                )
            if cluster_payload.get("needReloginCluster"):
                raise WManageProtocolError(
                    f"unexpected nested needReloginCluster from cluster host {cluster_base}"
                )

            if cluster_payload.get("plants"):
                final_payload = {**payload, **cluster_payload}
            else:
                final_payload = {**cluster_payload, "plants": payload.get("plants", [])}
            self._cluster_relogged = True

        self._login_info = final_payload
        self._authenticated = True
        if self.inverter_sn is None:
            serials = extract_inverter_serials(final_payload)
            if len(serials) == 1:
                self.inverter_sn = serials[0]
        return dict(final_payload)

    def _ensure_authenticated(self) -> None:
        if not self._authenticated or self._opener is None:
            self.login()

    def _resolve_inverter_sn(self, inverter_sn: str | None) -> str:
        if inverter_sn is not None:
            sn = str(inverter_sn).strip()
            if not sn:
                raise ValueError("inverter_sn cannot be blank")
            return sn
        if self.inverter_sn:
            return self.inverter_sn
        serials = self.inverter_serials
        if len(serials) == 1:
            return serials[0]
        if len(serials) > 1:
            raise WManageError(
                f"multiple inverters on account ({serials}); specify inverter_sn explicitly"
            )
        raise WManageError("no inverter_sn provided and none discovered during login")

    def read_parameters(
        self,
        inverter_sn: str | None = None,
        *,
        start_register: int = 0,
        point_number: int = 127,
        auto_retry: bool = True,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Read one hold-register block via ``POST /WManage/web/maintain/remoteRead/read``."""
        if int(start_register) < 0:
            raise ValueError(f"start_register must be >= 0, got {start_register}")
        if int(point_number) <= 0:
            raise ValueError(f"point_number must be > 0, got {point_number}")

        self._ensure_authenticated()
        sn = self._resolve_inverter_sn(inverter_sn)
        effective_timeout = self.read_timeout if timeout is None else float(timeout)
        url = f"{self.active_base_url}{REMOTE_READ_PATH}"
        payload = self._post_form(
            url,
            {
                "inverterSn": sn,
                "startRegister": int(start_register),
                "pointNumber": int(point_number),
                "autoRetry": "true" if auto_retry else "false",
            },
            timeout=effective_timeout,
        )
        if payload.get("success") is False:
            detail = payload.get("msg") or payload.get("message") or "success=false"
            raise WManageApiError(
                f"remoteRead/read failed for {sn} [{start_register}+{point_number}]: {detail}",
                payload=payload,
            )
        if payload.get("success") is not True:
            raise WManageProtocolError(
                f"remoteRead/read returned non-True success flag for {sn} "
                f"[{start_register}+{point_number}]: {payload.get('success')!r}"
            )

        if isinstance(payload.get("params"), dict):
            result = {k: v for k, v in payload.items() if k != "params"}
            result.update(payload["params"])
        else:
            result = payload
        if not (set(result.keys()) - _READ_METADATA_KEYS):
            raise WManageProtocolError(
                f"remoteRead/read returned no parameter keys for {sn} [{start_register}+{point_number}]"
            )
        return result

    def read_parameter_blocks(
        self,
        inverter_sn: str | None = None,
        *,
        blocks: Sequence[tuple[int, int]] = DEFAULT_REGISTER_BLOCKS,
        auto_retry: bool = True,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Read multiple register blocks (e.g. 0-127 and 127+) and merge into one snapshot."""
        block_list = list(blocks)
        if not block_list:
            raise ValueError("blocks must not be empty")
        merged: dict[str, Any] = {}
        for start_register, point_number in block_list:
            part = self.read_parameters(
                inverter_sn,
                start_register=start_register,
                point_number=point_number,
                auto_retry=auto_retry,
                timeout=timeout,
            )
            merged.update(part)
        return merged

    def list_events(
        self,
        *,
        page_size: int = DEFAULT_EVENT_PAGE_SIZE,
        max_pages: int = 50,
        serial_num: str | None = None,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch all pages of raw portal events via ``POST /WManage/api/analyze/event/list``."""
        if int(page_size) <= 0:
            raise ValueError(f"page_size must be > 0, got {page_size}")

        self._ensure_authenticated()
        effective_timeout = self.read_timeout if timeout is None else float(timeout)
        url = f"{self.active_base_url}{EVENT_LIST_PATH}"
        events: list[dict[str, Any]] = []
        page = 1
        while True:
            if page > max_pages:
                raise WManageProtocolError(
                    f"event/list pagination exceeded max_pages={max_pages}"
                )
            payload = self._post_form(
                url,
                {"page": page, "rows": int(page_size)},
                timeout=effective_timeout,
            )
            if not payload.get("success"):
                detail = payload.get("msg") or payload.get("message") or "success=false"
                raise WManageApiError(f"event/list failed: {detail}", payload=payload)
            rows = payload.get("rows")
            if rows is None:
                rows = []
            if not isinstance(rows, list):
                raise WManageProtocolError(
                    f"event/list expected 'rows' list, got {type(rows).__name__}"
                )
            for row in rows:
                if not isinstance(row, dict):
                    raise WManageProtocolError(
                        f"event/list row must be an object, got {type(row).__name__}"
                    )
            events.extend(rows)
            raw_total = payload.get("total", len(events))
            try:
                total = int(raw_total)
            except (TypeError, ValueError) as exc:
                raise WManageProtocolError(
                    f"event/list returned invalid total: {raw_total!r}"
                ) from exc
            if len(events) >= total or not rows:
                break
            page += 1

        if serial_num is not None:
            target_sn = str(serial_num).strip()
            return [e for e in events if str(e.get("serialNum") or "").strip() == target_sn]
        return events

    def active_events(
        self,
        *,
        page_size: int = DEFAULT_EVENT_PAGE_SIZE,
        serial_num: str | None = None,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        """Return active (unrecovered) portal events aligned with ``watch.active_events()``."""
        raw = self.list_events(page_size=page_size, serial_num=serial_num, timeout=timeout)
        return lpw.active_events(raw)
