"""Unit tests for the read-only LuxPower WManage client and recorded fixtures.

All tests run 100% offline against mocked HTTP openers and sanitized JSON
fixtures in ``tests/fixtures/``.
"""

from __future__ import annotations

import io
import json
import pathlib
import urllib.error
import urllib.parse
import urllib.request

import pytest

from luxpower import common as lpc
from luxpower import watch as lpw
from luxpower import wmanage_readonly as wm

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
FIXTURES_DIR = pathlib.Path(__file__).resolve().parent / "fixtures"
MODULE_PATH = REPO_ROOT / "src" / "luxpower" / "wmanage_readonly.py"


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


class FakeResponse:
    """Minimal context-managed HTTP response stub tracking close()."""

    def __init__(self, body: bytes | str, status: int = 200) -> None:
        self._body = body.encode("utf-8") if isinstance(body, str) else body
        self.status = status
        self.closed = False

    def read(self) -> bytes:
        return self._body

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


class FakeOpener:
    """Recorded-call opener backed by a handler ``(url, form_dict, timeout) -> outcome``."""

    def __init__(self, handler, opener_index: int, calls: list[dict]) -> None:
        self._handler = handler
        self._opener_index = opener_index
        self._calls = calls

    def open(self, req: urllib.request.Request, timeout: float | None = None):
        raw_body = req.data.decode("utf-8") if req.data else ""
        form = {
            k: v[0] if len(v) == 1 else v for k, v in urllib.parse.parse_qs(raw_body, keep_blank_values=True).items()
        }
        self._calls.append(
            {
                "opener_index": self._opener_index,
                "url": req.full_url,
                "method": req.get_method(),
                "headers": dict(req.header_items()),
                "form": form,
                "timeout": timeout,
            }
        )
        outcome = self._handler(req.full_url, form, timeout, self._opener_index)
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, FakeResponse):
            return outcome
        if isinstance(outcome, (dict, list)):
            return FakeResponse(json.dumps(outcome))
        return FakeResponse(outcome)


def make_opener_factory(handler):
    """Return ``(factory, calls)`` for injecting into ``WManageReadOnlyClient``."""
    calls: list[dict] = []
    counter = {"n": 0}

    def factory() -> FakeOpener:
        counter["n"] += 1
        return FakeOpener(handler, counter["n"], calls)

    return factory, calls


def make_http_error(url: str, code: int, body: str = "") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url=url,
        code=code,
        msg=f"HTTP {code}",
        hdrs=None,
        fp=io.BytesIO(body.encode("utf-8")),
    )


# --- Fixture contract tests ------------------------------------------------------


def test_recorded_fixtures_cover_required_fields():
    login_eu = load_fixture("wmanage_login_eu.json")
    login_cluster = load_fixture("wmanage_login_cluster.json")
    read_0 = load_fixture("wmanage_remote_read_0_127.json")
    read_127 = load_fixture("wmanage_remote_read_127_127.json")
    events = load_fixture("wmanage_event_list.json")

    assert login_eu["success"] is True
    assert login_eu["needReloginCluster"] is True
    assert "server.luxpowertek.com" in login_eu["reloginClusterUrl"]
    assert login_cluster["success"] is True
    assert login_cluster["needReloginCluster"] is False

    required_read_0_keys = {
        "FUNC_AC_CHARGE",
        "BIT_AC_CHARGE_TYPE",
        "HOLD_AC_CHARGE_POWER_CMD",
        "HOLD_AC_CHARGE_SOC_LIMIT",
        "HOLD_AC_CHARGE_START_HOUR",
        "HOLD_AC_CHARGE_START_MINUTE",
        "HOLD_AC_CHARGE_END_HOUR",
        "HOLD_AC_CHARGE_END_MINUTE",
        "HOLD_DISCHG_CUT_OFF_SOC_EOD",
        "FUNC_FORCED_DISCHG_EN",
        "HOLD_FORCED_DISCHG_SOC_LIMIT",
        "HOLD_FORCED_DISCHARGE_START_HOUR",
        "HOLD_FORCED_DISCHARGE_START_MINUTE",
        "HOLD_FORCED_DISCHARGE_END_HOUR",
        "HOLD_FORCED_DISCHARGE_END_MINUTE",
        "HOLD_TIME",
        "inverterRuntimeDeviceTime",
        "valueFrame",
    }
    assert required_read_0_keys.issubset(read_0.keys())
    assert "HOLD_AC_CHARGE_START_BATTERY_SOC" in read_127
    assert "valueFrame" in read_127

    statuses = {row["status"] for row in events["rows"]}
    assert "OPEN" in statuses and "CLOSE" in statuses


# --- Login and cluster relogin ---------------------------------------------------


def test_login_follows_cluster_relogin_with_fresh_session():
    login_eu = load_fixture("wmanage_login_eu.json")
    login_cluster = load_fixture("wmanage_login_cluster.json")
    read_0 = load_fixture("wmanage_remote_read_0_127.json")

    def handler(url, form, timeout, _idx):
        if url == "https://eu.luxpowertek.com/WManage/api/login":
            return login_eu
        if url == "https://server.luxpowertek.com/WManage/api/login":
            return login_cluster
        if url == "https://server.luxpowertek.com/WManage/web/maintain/remoteRead/read":
            return read_0
        raise AssertionError(f"unexpected URL {url}")

    factory, calls = make_opener_factory(handler)
    with wm.WManageReadOnlyClient(
        username="demo_viewer",
        password="super-secret-password",
        opener_factory=factory,
    ) as client:
        info = client.login()
        assert client.is_authenticated is True
        assert client.cluster_relogged is True
        assert client.active_base_url == "https://server.luxpowertek.com"
        assert client.inverter_serials == ["2232005016"]
        assert info["role"] == "VIEWER"
        assert "super-secret-password" not in repr(client)

        params = client.read_parameters()
        assert params["HOLD_AC_CHARGE_SOC_LIMIT"] == 100

    assert client.is_authenticated is False
    # EU login used opener #1; cluster relogin & subsequent read used opener #2.
    assert [c["opener_index"] for c in calls] == [1, 2, 2]
    assert calls[0]["url"] == "https://eu.luxpowertek.com/WManage/api/login"
    assert calls[1]["url"] == "https://server.luxpowertek.com/WManage/api/login"
    assert calls[2]["url"] == "https://server.luxpowertek.com/WManage/web/maintain/remoteRead/read"
    assert all(c["timeout"] is not None and c["timeout"] > 0 for c in calls)


def test_login_without_cluster_relogin_uses_single_request(monkeypatch):
    login_cluster = load_fixture("wmanage_login_cluster.json")
    monkeypatch.setenv("LUX_BASE_URL", "https://server.luxpowertek.com/")

    factory, calls = make_opener_factory(lambda *_a: login_cluster)
    client = wm.WManageReadOnlyClient(
        username="demo_viewer",
        password="pw",
        opener_factory=factory,
    )
    client.login()

    assert client.base_url == "https://server.luxpowertek.com"
    assert client.active_base_url == "https://server.luxpowertek.com"
    assert client.cluster_relogged is False
    assert len(calls) == 1


def test_explicit_base_url_overrides_env_var(monkeypatch):
    monkeypatch.setenv("LUX_BASE_URL", "https://env.example.invalid")
    client = wm.WManageReadOnlyClient(base_url="https://custom.example.test/")
    assert client.base_url == "https://custom.example.test"


def test_cluster_relogin_missing_url_raises_protocol_error():
    bad = {"success": True, "needReloginCluster": True, "reloginClusterUrl": ""}
    factory, _ = make_opener_factory(lambda *_a: bad)
    client = wm.WManageReadOnlyClient(username="u", password="p", opener_factory=factory)
    with pytest.raises(wm.WManageProtocolError, match="reloginClusterUrl"):
        client.login()


def test_cluster_relogin_loop_back_to_same_host_raises_protocol_error():
    bad = {
        "success": True,
        "needReloginCluster": True,
        "reloginClusterUrl": "https://eu.luxpowertek.com/WManage/api/login",
    }
    factory, _ = make_opener_factory(lambda *_a: bad)
    client = wm.WManageReadOnlyClient(username="u", password="p", opener_factory=factory)
    with pytest.raises(wm.WManageProtocolError, match="current host"):
        client.login()


def test_login_rejected_raises_auth_error_without_leaking_secret():
    secret = "do-not-leak-me-999"
    factory, _ = make_opener_factory(lambda *_a: {"success": False, "msg": "bad credentials"})
    client = wm.WManageReadOnlyClient(username="u", password=secret, opener_factory=factory)
    with pytest.raises(wm.WManageAuthError, match="bad credentials") as exc_info:
        client.login()
    assert secret not in str(exc_info.value)


# --- Parameter reading -----------------------------------------------------------


def test_read_parameter_blocks_merges_0_127_and_127_plus():
    login_cluster = load_fixture("wmanage_login_cluster.json")
    read_0 = load_fixture("wmanage_remote_read_0_127.json")
    read_127 = load_fixture("wmanage_remote_read_127_127.json")

    def handler(url, form, _timeout, _idx):
        if url.endswith("/WManage/api/login"):
            return login_cluster
        if form["startRegister"] == "0":
            return read_0
        if form["startRegister"] == "127":
            return read_127
        raise AssertionError(f"unexpected startRegister {form}")

    factory, calls = make_opener_factory(handler)
    client = wm.WManageReadOnlyClient(
        base_url="https://server.luxpowertek.com",
        username="u",
        password="p",
        opener_factory=factory,
    )
    # Also verifies auto-login on first read call.
    merged = client.read_parameter_blocks(auto_retry=False)

    assert merged["FUNC_AC_CHARGE"] is True
    assert merged["HOLD_AC_CHARGE_START_HOUR"] == "02"
    assert merged["HOLD_DISCHG_CUT_OFF_SOC_EOD"] == 10
    assert merged["FUNC_FORCED_DISCHG_EN"] is True
    assert merged["HOLD_FORCED_DISCHG_SOC_LIMIT"] == 70
    assert merged["HOLD_FORCED_DISCHARGE_START_HOUR"] == "16"
    assert merged["HOLD_AC_CHARGE_START_BATTERY_SOC"] == 0
    assert merged["HOLD_TIME"] == "2026-10-17 04:13:13"
    assert "inverterRuntimeDeviceTime" in merged
    assert "valueFrame" in merged

    read_calls = [c for c in calls if c["url"].endswith(wm.REMOTE_READ_PATH)]
    assert len(read_calls) == 2
    assert read_calls[0]["form"] == {
        "inverterSn": "2232005016",
        "startRegister": "0",
        "pointNumber": "127",
        "autoRetry": "false",
    }
    assert read_calls[1]["form"] == {
        "inverterSn": "2232005016",
        "startRegister": "127",
        "pointNumber": "127",
        "autoRetry": "false",
    }


def test_read_parameters_unwraps_nested_params_and_checks_multi_inverter_guard():
    multi_login = {
        "success": True,
        "needReloginCluster": False,
        "plants": [
            {"inverters": [{"serialNum": "1111111111"}, {"serialNum": "2222222222"}]},
        ],
    }

    def handler(url, _form, _timeout, _idx):
        if url.endswith("/WManage/api/login"):
            return multi_login
        return {"success": True, "params": {"HOLD_AC_CHARGE_SOC_LIMIT": 85}}

    factory, calls = make_opener_factory(handler)
    client = wm.WManageReadOnlyClient(
        base_url="https://server.luxpowertek.com",
        username="u",
        password="p",
        opener_factory=factory,
    )
    client.login()

    with pytest.raises(wm.WManageError, match="multiple inverters"):
        client.read_parameters()

    params = client.read_parameters("2222222222")
    assert params["HOLD_AC_CHARGE_SOC_LIMIT"] == 85
    assert calls[-1]["form"]["inverterSn"] == "2222222222"


def test_read_parameters_api_failure_raises_api_error():
    login_cluster = load_fixture("wmanage_login_cluster.json")

    def handler(url, _form, _timeout, _idx):
        if url.endswith("/WManage/api/login"):
            return login_cluster
        return {"success": False, "msg": "inverter offline"}

    factory, _ = make_opener_factory(handler)
    client = wm.WManageReadOnlyClient(
        base_url="https://server.luxpowertek.com",
        username="u",
        password="p",
        opener_factory=factory,
    )
    with pytest.raises(wm.WManageApiError, match="inverter offline"):
        client.read_parameters()


# --- Event list & active events --------------------------------------------------


def test_event_list_pagination_and_active_events_alignment():
    login_cluster = load_fixture("wmanage_login_cluster.json")
    events_fixture = load_fixture("wmanage_event_list.json")
    all_rows = list(events_fixture["rows"])
    all_rows.append(
        {
            "event": "W009",
            "eventText": "Other inverter notice",
            "status": "OPEN",
            "renormalTime": "",
            "startTime": "2026-11-10 09:00:00",
            "eventTypeText": "Notice",
            "plantName": "Home",
            "serialNum": "9999999999",
        }
    )

    def handler(url, form, _timeout, _idx):
        if url.endswith("/WManage/api/login"):
            return login_cluster
        page = int(form["page"])
        rows_per_page = int(form["rows"])
        start = (page - 1) * rows_per_page
        return {
            "success": True,
            "total": len(all_rows),
            "rows": all_rows[start : start + rows_per_page],
        }

    factory, calls = make_opener_factory(handler)
    client = wm.WManageReadOnlyClient(
        base_url="https://server.luxpowertek.com",
        username="u",
        password="p",
        opener_factory=factory,
    )

    listed = client.list_events(page_size=2)
    assert len(listed) == 4
    event_calls = [c for c in calls if c["url"].endswith(wm.EVENT_LIST_PATH)]
    assert [c["form"] for c in event_calls] == [
        {"page": "1", "rows": "2"},
        {"page": "2", "rows": "2"},
    ]

    active_all = client.active_events(page_size=2)
    assert active_all == lpw.active_events(all_rows)
    assert [e["code"] for e in active_all] == ["W000", "W005", "W009"]

    active_filtered = client.active_events(page_size=2, serial_num="2232005016")
    assert [e["code"] for e in active_filtered] == ["W000", "W005"]


def test_event_list_error_and_malformed_payloads():
    login_cluster = load_fixture("wmanage_login_cluster.json")

    def make_client(event_payload):
        def handler(url, _form, _timeout, _idx):
            if url.endswith("/WManage/api/login"):
                return login_cluster
            return event_payload

        factory, _ = make_opener_factory(handler)
        return wm.WManageReadOnlyClient(
            base_url="https://server.luxpowertek.com",
            username="u",
            password="p",
            opener_factory=factory,
        )

    with pytest.raises(wm.WManageApiError, match="event query denied"):
        make_client({"success": False, "msg": "event query denied"}).list_events()

    with pytest.raises(wm.WManageProtocolError, match="rows"):
        make_client({"success": True, "total": 1, "rows": "bad"}).list_events()

    with pytest.raises(wm.WManageProtocolError, match="total"):
        make_client({"success": True, "total": "not-an-int", "rows": []}).list_events()


def test_parameter_and_url_validation():
    with pytest.raises(ValueError, match="base URL"):
        wm.WManageReadOnlyClient(base_url="ftp://bad.example.com")

    with pytest.raises(ValueError, match="timeouts"):
        wm.WManageReadOnlyClient(timeout=0)

    client = wm.WManageReadOnlyClient(username="u", password="p")
    with pytest.raises(ValueError, match="start_register"):
        client.read_parameters("2232005016", start_register=-1)
    with pytest.raises(ValueError, match="point_number"):
        client.read_parameters("2232005016", point_number=0)
    with pytest.raises(ValueError, match="blocks"):
        client.read_parameter_blocks("2232005016", blocks=[])
    with pytest.raises(ValueError, match="page_size"):
        client.list_events(page_size=0)


# --- Error handling --------------------------------------------------------------


@pytest.mark.parametrize("status_code", [400, 502])
def test_http_400_and_502_raise_http_error(status_code):
    login_cluster = load_fixture("wmanage_login_cluster.json")
    responses: list[FakeResponse] = []

    def handler(url, _form, _timeout, _idx):
        if url.endswith("/WManage/api/login"):
            resp = FakeResponse(json.dumps(login_cluster))
            responses.append(resp)
            return resp
        raise make_http_error(url, status_code, f"upstream error {status_code}")

    factory, _ = make_opener_factory(handler)
    client = wm.WManageReadOnlyClient(
        base_url="https://server.luxpowertek.com",
        username="u",
        password="p",
        opener_factory=factory,
    )
    with pytest.raises(wm.WManageHTTPError) as exc_info:
        client.read_parameters()
    assert exc_info.value.status_code == status_code
    assert f"upstream error {status_code}" in exc_info.value.body_snippet
    assert all(r.closed for r in responses)


@pytest.mark.parametrize("status_code", [401, 403])
def test_http_401_and_403_raise_auth_error(status_code):
    factory, _ = make_opener_factory(lambda url, *_a: make_http_error(url, status_code, "denied"))
    client = wm.WManageReadOnlyClient(username="u", password="p", opener_factory=factory)
    with pytest.raises(wm.WManageAuthError) as exc_info:
        client.login()
    assert exc_info.value.status_code == status_code


@pytest.mark.parametrize("exc", [urllib.error.URLError("dns failure"), TimeoutError("timed out")])
def test_transport_and_timeout_errors_raise_transport_error(exc):
    def handler(*_a):
        raise exc

    factory, _ = make_opener_factory(handler)
    client = wm.WManageReadOnlyClient(username="u", password="p", opener_factory=factory)
    with pytest.raises(wm.WManageTransportError):
        client.login()


@pytest.mark.parametrize("bad_body", [b"<html>not json</html>", b'["not","an","object"]', b"\xff\xfe"])
def test_malformed_json_and_non_object_raise_protocol_error(bad_body):
    factory, _ = make_opener_factory(lambda *_a: FakeResponse(bad_body))
    client = wm.WManageReadOnlyClient(username="u", password="p", opener_factory=factory)
    with pytest.raises(wm.WManageProtocolError):
        client.login()


def test_missing_credentials_raises_before_any_network_call(tmp_path, monkeypatch):
    missing_env = str(tmp_path / "missing.luxpower.env")
    monkeypatch.setattr(lpc, "LUX_ENV_FILE", missing_env)
    monkeypatch.delenv("LUX_USER", raising=False)
    monkeypatch.delenv("LUX_PASS", raising=False)

    factory, calls = make_opener_factory(lambda *_a: pytest.fail("network must not be called"))
    client = wm.WManageReadOnlyClient(opener_factory=factory)

    with pytest.raises(lpc.CredentialError) as exc_info:
        client.login()
    assert "LUX_USER" in str(exc_info.value) and "LUX_PASS" in str(exc_info.value)
    assert calls == []


def test_incomplete_explicit_credentials_raises_before_network_call():
    factory, calls = make_opener_factory(lambda *_a: pytest.fail("network must not be called"))
    client = wm.WManageReadOnlyClient(username="only-user", password=None, opener_factory=factory)
    with pytest.raises(lpc.CredentialError):
        client.login()
    assert calls == []


# --- Read-only invariants --------------------------------------------------------


def test_no_write_endpoints_or_write_methods_exist():
    source = MODULE_PATH.read_text(encoding="utf-8")
    assert "remoteSet" not in source
    assert "functionControl" not in source
    assert "bitParamControl" not in source
    assert "writeTime" not in source

    public_methods = {
        name for name, member in vars(wm.WManageReadOnlyClient).items() if not name.startswith("_") and callable(member)
    }
    assert public_methods == {
        "login",
        "close",
        "read_parameters",
        "read_parameter_blocks",
        "list_events",
        "active_events",
    }

    forbidden_prefixes = ("write", "set", "update", "control", "delete", "modify", "remote_set")
    for attr in dir(wm.WManageReadOnlyClient):
        assert not attr.lower().startswith(forbidden_prefixes), f"unexpected write-like attr: {attr}"


# --- Issue #93: strict success is True and non-metadata payload checks ----------


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"code": 1001, "msg": "inverter offline"},
        {"success": None, "msg": "null success"},
        {"success": "false", "msg": "string false"},
        {"success": "true", "msg": "string true"},
        {"success": 1, "msg": "int one"},
    ],
)
def test_login_and_read_parameters_reject_missing_or_non_bool_true_success(bad_payload):
    """#93: missing/non-True success raises WManageProtocolError on login, cluster relogin, and read_parameters."""
    # 1. Primary login
    factory_login, _ = make_opener_factory(lambda *_a: bad_payload)
    client_login = wm.WManageReadOnlyClient(username="u", password="p", opener_factory=factory_login)
    with pytest.raises(wm.WManageProtocolError):
        client_login.login()

    # 2. Cluster relogin
    login_eu = load_fixture("wmanage_login_eu.json")
    factory_cluster, _ = make_opener_factory(lambda url, _f, _t, idx: login_eu if idx == 1 else bad_payload)
    client_cluster = wm.WManageReadOnlyClient(username="u", password="p", opener_factory=factory_cluster)
    with pytest.raises(wm.WManageProtocolError):
        client_cluster.login()

    # 3. read_parameters
    login_ok = load_fixture("wmanage_login_cluster.json")
    factory_read, _ = make_opener_factory(lambda url, _f, _t, _i: login_ok if "login" in url else bad_payload)
    client_read = wm.WManageReadOnlyClient(
        username="u", password="p", inverter_sn="2232005016", opener_factory=factory_read
    )
    with pytest.raises(wm.WManageProtocolError):
        client_read.read_parameters()


def test_read_parameters_rejects_metadata_only_payload_while_accepting_flat_fixtures():
    """#93: read_parameters must contain at least one register key beyond metadata."""
    login_ok = load_fixture("wmanage_login_cluster.json")
    meta_only = {"success": True, "serialNum": "2232005016", "msg": "ok"}
    factory_meta, _ = make_opener_factory(lambda url, _f, _t, _i: login_ok if "login" in url else meta_only)
    client_meta = wm.WManageReadOnlyClient(
        username="u", password="p", inverter_sn="2232005016", opener_factory=factory_meta
    )
    with pytest.raises(wm.WManageProtocolError, match="no parameter"):
        client_meta.read_parameters()

    # Flat live fixture (no "params" wrapper key) still succeeds.
    read_0 = load_fixture("wmanage_remote_read_0_127.json")
    assert "params" not in read_0
    factory_flat, _ = make_opener_factory(lambda url, _f, _t, _i: login_ok if "login" in url else read_0)
    client_flat = wm.WManageReadOnlyClient(
        username="u", password="p", inverter_sn="2232005016", opener_factory=factory_flat
    )
    got = client_flat.read_parameters()
    assert got["FUNC_AC_CHARGE"] is True


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://eu.luxpowertek.com/WManage/api/login",
        "https://evil.example/WManage/api/login",
        "https://luxpowertek.com.evil.example/WManage/api/login",
        "https://user:pass@eu.luxpowertek.com/WManage/api/login",
        "ftp://eu.luxpowertek.com/WManage/api/login",
    ],
)
def test_login_rejects_untrusted_relogin_cluster_url(bad_url):
    """#165: reloginClusterUrl must use https and an allowed luxpowertek.com host."""
    login_redirect = {
        "success": True,
        "needReloginCluster": True,
        "reloginClusterUrl": bad_url,
        "plants": [{"inverters": [{"serialNum": "2232005016"}]}],
    }
    calls: list[str] = []

    def handler(url, _f, _t, _i):
        calls.append(url)
        return login_redirect

    factory, _ = make_opener_factory(handler)
    client = wm.WManageReadOnlyClient(username="u", password="p", inverter_sn="2232005016", opener_factory=factory)
    with pytest.raises(wm.WManageProtocolError):
        client.login()
    assert len(calls) == 1, f"credentials must never be POSTed to untrusted host {bad_url!r}"
