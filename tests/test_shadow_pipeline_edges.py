"""Offline error/absence branches: a failed source must not become a valid forecast."""
import datetime as dt
import importlib.util
import io
import json
from pathlib import Path
from urllib.parse import parse_qs

import pytest

import forecast_live_shadow as shadow
import luxpower_watch as watch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("plane_probe_edges", ROOT / "tools/forecast_plane_probe.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)
DAY = dt.date(2026, 11, 8)


@pytest.mark.parametrize("bad", [-1, float("nan"), float("inf"), None, "bad"])
def test_invalid_radiation_never_becomes_a_forecast(bad):
    data = {"hourly": {"time": [(s + dt.timedelta(hours=1)).isoformat()
                                for s in shadow.operating_slots(DAY)],
                       "shortwave_radiation": [100.0] * 24}}
    data["hourly"]["shortwave_radiation"][3] = bad
    with pytest.raises(ValueError, match="invalid Open-Meteo"):
        shadow.parse_openmeteo(data, DAY)


@pytest.mark.parametrize("field,value", [("cap_w", 0), ("forecast_scale", -1), ("entries", [])])
def test_invalid_live_group_cannot_size_a_candidate(monkeypatch, field, value):
    group = dict(cap_w=3600, forecast_scale=1, entries=["east", "west"])
    group[field] = value
    monkeypatch.setattr(shadow.opt, "load_forecast_group", lambda **kw: ("EW", group))
    with pytest.raises(RuntimeError, match="invalid"):
        shadow.live_forecast_group()


def test_duplicate_plane_responses_are_refused(monkeypatch):
    monkeypatch.setattr(shadow, "live_forecast_group", lambda: ("EW", {"entries": ["east"]}))
    with pytest.raises(RuntimeError, match="duplicate"):
        shadow.fetch_forecast_solar_curve({}, DAY, entries_fn=lambda env: [("east", {}), ("east", {})])


@pytest.mark.parametrize("captures,scores", [([], []), ([], [{"operating_day": DAY.isoformat()}])])
def test_missing_or_already_scored_capture_never_fetches_history(captures, scores):
    def forbidden(*a):
        pytest.fail("no history read should occur")
    assert shadow.score_day(DAY, {}, captures=captures, scores=scores,
                            history_fn=forbidden, dry_run=True) is None


class JsonResponse(io.BytesIO):
    def __init__(self, value):
        super().__init__(json.dumps(value).encode())


class EventPortal:
    def __init__(self, pages):
        self.pages = iter(pages)
        self.requests = []

    def open(self, req, timeout):
        self.requests.append((req, timeout))
        return JsonResponse(next(self.pages))


def test_event_pagination_preserves_rows_and_posts_incrementing_pages():
    portal = EventPortal([{"success": True, "rows": [{"event": "W000"}], "total": 2},
                          {"success": True, "rows": [{"event": "W005"}], "total": 2}])
    assert watch.fetch_events(portal) == [{"event": "W000"}, {"event": "W005"}]
    assert [parse_qs(req.data.decode())["page"] for req, _ in portal.requests] == [["1"], ["2"]]
    assert all(req.get_method() == "POST" and timeout == watch.TIMEOUT
               for req, timeout in portal.requests)


def test_failed_portal_page_is_not_an_empty_event_list():
    with pytest.raises(RuntimeError, match="success=false"):
        watch.fetch_events(EventPortal([{"success": False, "rows": []}]))


def test_empty_portal_page_terminates_even_with_stale_total():
    portal = EventPortal([{"success": True, "rows": [], "total": 100}])
    assert watch.fetch_events(portal) == []
    assert len(portal.requests) == 1


@pytest.mark.parametrize("subentries", [True, False])
def test_plane_diagnostics_accepts_both_ha_shapes(monkeypatch, subentries):
    plane = {"azimuth": 90, "declination": 35, "modules_power": 1800}
    entry = {"options": {"damping_morning": 0.2, "inverter_size": 3600}}
    entry.update({"subentries": [{"data": plane}]} if subentries else {"data": plane})
    monkeypatch.setattr(probe, "_entries", lambda env: [("east", {})])
    monkeypatch.setattr(probe.urllib.request, "urlopen",
                        lambda req, timeout: JsonResponse({"data": {"entry": entry}}))
    result = probe.entry_planes({"HA_URL": "http://fake.invalid/", "HA_TOKEN": "test"})["east"]
    assert result == dict(plane, damping_morning=0.2, damping_evening=0.0, inverter_size=3600)


def test_unavailable_diagnostics_is_explicit_not_an_invented_plane(monkeypatch):
    monkeypatch.setattr(probe, "_entries", lambda env: [("east", {})])
    def down(*a, **kw):
        raise OSError("diagnostics unavailable")
    monkeypatch.setattr(probe.urllib.request, "urlopen", down)
    result = probe.entry_planes({"HA_URL": "http://fake.invalid", "HA_TOKEN": "test"})
    assert result == {"east": {"error": "diagnostics unavailable"}}


def test_probe_group_files_missing_invalid_and_both_supported_shapes(tmp_path):
    path = tmp_path / "groups.json"
    assert probe.load_groups(path) == {}
    path.write_text("not json")
    assert probe.load_groups(path) == {}
    path.write_text(json.dumps({"EW": ["east", "west"],
                                "scaled": {"entries": ["south"], "scales": [1, 2], "cap_w": 3600},
                                "ignored": 42}))
    assert probe.load_groups(path) == {
        "EW": {"entries": ["east", "west"], "scales": [1.0], "cap_w": None},
        "scaled": {"entries": ["south"], "scales": [1, 2], "cap_w": 3600}}
