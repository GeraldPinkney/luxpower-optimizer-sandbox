"""Unit tests for the shared read-only LuxPower portal client (Issue #11)."""

from __future__ import annotations

import io
import json
import os
import pathlib
from urllib.parse import parse_qs

import pytest

from luxpower.clients import portal

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


class _ClosingBytesResponse(io.BytesIO):
    """Context-managed response that tracks deterministic close() calls."""

    def __init__(self, payload: dict | list | bytes) -> None:
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        super().__init__(raw)
        self.closed_via_ctx = False

    def __enter__(self) -> _ClosingBytesResponse:
        return self

    def __exit__(self, *args: object) -> bool:
        self.closed_via_ctx = True
        self.close()
        return False


class _RecordingOpener:
    """Fake urllib opener recording requests and serving scripted responses."""

    def __init__(self, responses: list[_ClosingBytesResponse]) -> None:
        self.responses = list(responses)
        self._iter = iter(self.responses)
        self.calls: list[tuple[object, float]] = []

    def open(self, req: object, timeout: float) -> _ClosingBytesResponse:
        self.calls.append((req, timeout))
        return next(self._iter)


def test_build_form_request_encodes_post_and_headers():
    req = portal.build_form_request(
        "https://example.test/WManage/api/test",
        {"serialNum": "2232005016", "page": 1},
        user_agent="CustomUA/1.0",
    )
    assert req.full_url == "https://example.test/WManage/api/test"
    assert req.get_method() == "POST"
    assert req.get_header("User-agent") == "CustomUA/1.0"
    assert req.get_header("Content-type") == "application/x-www-form-urlencoded"
    assert parse_qs(req.data.decode("utf-8")) == {"serialNum": ["2232005016"], "page": ["1"]}


def test_build_opener_installs_cookie_processor():
    opener = portal.build_opener()
    handler_names = [type(h).__name__ for h in opener.handlers]
    assert "HTTPCookieProcessor" in handler_names


def test_post_json_closes_response_and_decodes_utf8():
    resp = _ClosingBytesResponse({"success": True, "soc": 64})
    opener = _RecordingOpener([resp])

    payload = portal.post_json(
        opener,
        portal.DEFAULT_RUNTIME_API,
        {"serialNum": "2232005016"},
        timeout=12.0,
    )

    assert payload == {"success": True, "soc": 64}
    assert resp.closed_via_ctx is True
    assert resp.closed is True
    assert len(opener.calls) == 1
    req, timeout = opener.calls[0]
    assert timeout == 12.0
    assert req.full_url == portal.DEFAULT_RUNTIME_API


def test_login_web_posts_credentials_and_closes_response():
    resp = _ClosingBytesResponse(b"<html>ok</html>")
    opener = _RecordingOpener([resp])

    portal.login_web(opener, "user@example.test", "s3cr3t", timeout=9.0)

    assert resp.closed_via_ctx is True
    assert len(opener.calls) == 1
    req, timeout = opener.calls[0]
    assert req.full_url == portal.DEFAULT_LOGIN_URL
    assert timeout == 9.0
    assert parse_qs(req.data.decode("utf-8")) == {
        "account": ["user@example.test"],
        "password": ["s3cr3t"],
    }


def test_portal_client_fetch_runtime_logs_in_and_fetches():
    login_resp = _ClosingBytesResponse(b"ok")
    runtime_resp = _ClosingBytesResponse({"success": True, "soc": 55})
    opener = _RecordingOpener([login_resp, runtime_resp])

    with portal.PortalClient(
        username="u",
        password="p",
        opener_factory=lambda: opener,
        timeout=15.0,
    ) as client:
        client.login()
        data = client.fetch_runtime("2232005016")

    assert data == {"success": True, "soc": 55}
    assert login_resp.closed_via_ctx and runtime_resp.closed_via_ctx
    assert [req.full_url for req, _ in opener.calls] == [
        portal.DEFAULT_LOGIN_URL,
        portal.DEFAULT_RUNTIME_API,
    ]


def test_portal_client_fetch_events_paginates_and_fails_on_success_false():
    page1 = _ClosingBytesResponse({"success": True, "rows": [{"event": "W000"}], "total": 2})
    page2 = _ClosingBytesResponse({"success": True, "rows": [{"event": "W005"}], "total": 2})
    opener = _RecordingOpener([_ClosingBytesResponse(b"ok"), page1, page2])

    with portal.PortalClient(username="u", password="p", opener_factory=lambda: opener) as client:
        client.login()
        rows = client.fetch_events()

    assert rows == [{"event": "W000"}, {"event": "W005"}]
    assert page1.closed_via_ctx and page2.closed_via_ctx

    bad_opener = _RecordingOpener(
        [_ClosingBytesResponse(b"ok"), _ClosingBytesResponse({"success": False, "rows": []})]
    )
    with portal.PortalClient(username="u", password="p", opener_factory=lambda: bad_opener) as client:
        client.login()
        with pytest.raises(RuntimeError, match="success=false"):
            client.fetch_events()


def test_load_portal_credentials_reads_explicit_env_file(tmp_path, monkeypatch):
    env_file = tmp_path / ".luxpower.env"
    env_file.write_text("LUX_USER=portal_u\nLUX_PASS=portal_p\n", encoding="utf-8")
    os.chmod(env_file, 0o600)
    monkeypatch.delenv("LUX_USER", raising=False)
    monkeypatch.delenv("LUX_PASS", raising=False)

    assert portal.load_portal_credentials(env_file=str(env_file)) == ("portal_u", "portal_p")


def test_portal_client_is_strictly_read_only():
    src = (REPO_ROOT / "src" / "luxpower" / "clients" / "portal.py").read_text(encoding="utf-8")
    for forbidden in ("remoteSet", "write/hold", "WRITE_ALLOWLIST", "stage2_"):
        assert forbidden not in src, f"read-only portal client must never contain {forbidden!r}"


def test_list_events_caps_pagination_and_sanitizes_api_error():
    """#183: infinite pagination must raise and success=false must not dump raw payload secrets."""
    class _DynamicOpener:
        def __init__(self, handler):
            self._handler = handler

        def open(self, req, timeout=None):
            raw_data = req.data.decode("utf-8") if getattr(req, "data", None) else ""
            params = {k: v[0] for k, v in parse_qs(raw_data).items()}
            return _ClosingBytesResponse(self._handler(req.full_url, params, timeout=timeout))

    def infinite_handler(url, payload, timeout=None):
        if "login" in url:
            return {"success": True}
        return {"success": True, "rows": [{"id": payload.get("page")}], "total": 999999}

    with portal.PortalClient(
        username="u",
        password="p",
        opener_factory=lambda: _DynamicOpener(infinite_handler),
    ) as client:
        client.login()
        with pytest.raises(RuntimeError, match="max_pages"):
            client.fetch_events(page_size=1, max_pages=3)

    def secret_err_handler(url, payload, timeout=None):
        if "login" in url:
            return {"success": True}
        return {"success": False, "msg": "bad request", "token": "SUPER_SECRET_VALUE"}

    with portal.PortalClient(
        username="u",
        password="p",
        opener_factory=lambda: _DynamicOpener(secret_err_handler),
    ) as client2:
        client2.login()
        with pytest.raises(RuntimeError) as exc_info:
            client2.fetch_events()
        assert "SUPER_SECRET_VALUE" not in str(exc_info.value)
