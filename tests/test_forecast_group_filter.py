#!/usr/bin/env python3
"""Tests for the P-46 EW-group forecast filter (parser version 3).

No network: the HA entry fetch is injected.

Converted to pytest (TASK-43). The assertions are unchanged, and the module constants the
old runner swapped by hand (FORECAST_GROUPS_JSON, fetch_forecast_entries) are
monkeypatched, so a case cannot leave the planner pointed at a temp config.

One check was not doing what its label said, and the conversion fixes it rather than
carrying it over: "the live group config resolves" ran *after* the runner had pointed
FORECAST_GROUPS_JSON at its own temp groups.json, so it re-read the fixture and asserted
the fixture's own values. It would have passed with the deployed config missing or wrong.
It is now a `liveseed` case that reads the deployment file by path and skips when there is
no deployment tree.
"""

import datetime
import json
import os
import sys

import pytest

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS)
import luxpower_optimizer as opt  # noqa: E402

DAY = datetime.date(2026, 10, 20)


def fake_fetch(responses):
    """A fetch_forecast_entries seam returning per-entry hourly wh_period dicts."""
    def fetch(ha_env):
        return list(responses.items())
    return fetch


def hourly_resp(kwh_by_hour):
    return {"wh_period": {f"2026-10-20T{h:02d}:00:00+00:00": round(v * 1000)
                          for h, v in kwh_by_hour.items()},
            "watts": {}}


@pytest.fixture
def groups(tmp_path, monkeypatch):
    """A group config with an EW pair and a legacy south entry, wired into the planner."""
    path = tmp_path / "groups.json"
    path.write_text(json.dumps({
        "EW": {"entries": ["EW_EAST", "EW_WEST"], "scales": [1.0, 1.25],
               "forecast_scale": 1.25, "cap_w": 3600},
        "south": {"entries": ["SOUTH"], "scales": [1.0], "cap_w": 3600}}), encoding="utf-8")
    monkeypatch.setattr(opt, "FORECAST_GROUPS_JSON", str(path))
    return str(path)


@pytest.fixture
def entries():
    """1.2 kWh per hour per EW plane, 12 kWh/h on the legacy south model."""
    resp = {h: 1.2 for h in range(10, 16)}
    return {"EW_EAST": hourly_resp(resp), "EW_WEST": hourly_resp(resp),
            "SOUTH": hourly_resp({h: 12.0 for h in range(10, 16)})}


@pytest.fixture
def fetch(monkeypatch):
    def install(responses):
        monkeypatch.setattr(opt, "fetch_forecast_entries", fake_fetch(responses))
    return install


# --- filter + scale + cap ---------------------------------------------------------

def test_the_group_filter_excludes_legacy_and_scales(groups, entries, fetch):
    fetch(entries)
    hourly, detail = opt.get_hourly_solar_forecast({}, day=DAY, return_detail=True)
    assert not detail["entries"]["SOUTH"]["used"], "legacy south entry is excluded"
    assert detail["entries"]["EW_EAST"]["used"] and detail["entries"]["EW_WEST"]["used"], \
        "both EW entries are used"
    assert detail["group"] == "EW", f"detail names the group {detail.get('group')}"
    assert detail.get("scale") == 1.25, f"detail records the scale {detail.get('scale')}"
    # (1.2 + 1.2) kWh/h x 1.25 = 3.0 kWh/h, under the 3.6 kWh cap
    assert all(abs(hourly[h] - 3.0) < 1e-9 for h in range(10, 16)), \
        f"forecast is the EW sum scaled by 1.25 {hourly}"
    assert sorted(hourly) == list(range(10, 16)), "no other hours present"
    assert opt.FORECAST_PARSER_VERSION == 3, "parser version bumped to 3"


def test_an_hour_over_the_ac_ceiling_is_capped(groups, fetch):
    fetch({"EW_EAST": hourly_resp({12: 9.0}), "EW_WEST": hourly_resp({12: 9.0})})
    hourly_cap = opt.get_hourly_solar_forecast({}, day=DAY)
    # 18 kWh x1.25 = 22.5 -> capped at 3.6 kWh (3600 W AC ceiling)
    assert hourly_cap.get(12) == 3.6, \
        f"an hour over the AC ceiling is capped at 3.6 kWh {hourly_cap.get(12)}"


# --- fallbacks: P-65, a broken config must never widen the plane set ---------------

@pytest.fixture
def code_fallback(monkeypatch):
    """The EW pair this suite uses, held in code as the P-65 fallback group."""
    monkeypatch.setattr(opt, "FORECAST_FALLBACK_GROUP", ("EW", {
        "entries": ["EW_EAST", "EW_WEST"], "forecast_scale": 1.0, "cap_w": 3600}))


def test_a_missing_config_narrows_to_the_code_ew_group(code_fallback, entries, fetch,
                                                       tmp_path, monkeypatch):
    fetch(entries)
    missing = str(tmp_path / "nope.json")
    name, spec = opt.load_forecast_group(path=missing)
    assert name == "EW" and spec.get("fallback") is True, \
        f"a missing group config resolves to the code EW group {spec}"
    assert spec["entries"] == ["EW_EAST", "EW_WEST"], \
        f"the fallback names only the EW planes {spec['entries']}"
    assert spec["forecast_scale"] == 1.0, \
        "the fallback under-forecasts at 1.0 rather than carrying the fitted 1.25"
    monkeypatch.setattr(opt, "FORECAST_GROUPS_JSON", missing)
    h2, d2 = opt.get_hourly_solar_forecast({}, day=DAY, return_detail=True)
    assert d2.get("group_source") == "code_fallback", \
        f"the detail dict says the group came from code {d2.get('group_source')}"
    assert not d2["entries"]["SOUTH"]["used"], \
        f"the south baseline never contributes on any fallback path {d2['entries']}"
    # (1.2 + 1.2) kWh/h x 6 h x 1.0 = 14.4 kWh - not the 86.4 the old all-entries
    # legacy path produced by adding the 12 kWh/h south model to both planes.
    assert abs(sum(h2.values()) - 14.4) < 1e-6, \
        f"the fallback sums the EW planes only, unscaled {sum(h2.values())}"
    assert d2["scale"] == 1.0, f"the recorded scale is the conservative one {d2['scale']}"


def test_unreadable_and_incomplete_configs_use_the_code_fallback(tmp_path, code_fallback):
    bad = tmp_path / "bad.json"
    bad.write_text("not json{", encoding="utf-8")
    assert opt.load_forecast_group(path=str(bad))[1].get("fallback") is True, \
        "an unreadable group config resolves to the code EW group, not all entries"
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"south": {"entries": ["SOUTH"]}}), encoding="utf-8")
    name, spec = opt.load_forecast_group(path=str(empty))
    assert spec.get("fallback") is True and "SOUTH" not in spec["entries"], \
        "a config without the EW group falls back to the EW planes, never to south"
    listed = tmp_path / "notalist.json"
    listed.write_text(json.dumps(["EW"]), encoding="utf-8")
    assert opt.load_forecast_group(path=str(listed))[1].get("fallback") is True, \
        "a JSON document that is not an object falls back rather than crashing elsewhere"


def test_no_usable_fallback_fails_loud(tmp_path, monkeypatch):
    missing = str(tmp_path / "nope.json")
    monkeypatch.setattr(opt, "FORECAST_GROUPS_JSON", missing)
    for fallback in (None, ("EW", {}), ("EW", {"entries": []}), ("EW", {"entries": [""]})):
        monkeypatch.setattr(opt, "FORECAST_FALLBACK_GROUP", fallback)
        with pytest.raises(opt.ForecastGroupConfigError):
            opt.load_forecast_group(path=missing)
        with pytest.raises(opt.ForecastGroupConfigError):
            opt.get_hourly_solar_forecast({}, day=DAY)
    assert issubclass(opt.ForecastGroupConfigError, RuntimeError), \
        "the failure is an exception, so the job exits non-zero instead of forecasting"


def test_a_config_naming_unknown_entries_is_visible_not_summed(tmp_path, entries, fetch,
                                                              monkeypatch):
    """A readable group whose ids match no live entry yields no forecast, and says why."""
    wild = tmp_path / "wild.json"
    wild.write_text(json.dumps({"EW": {"entries": ["NOT_A_REAL_ENTRY"],
                                       "forecast_scale": 1.0, "cap_w": 3600}}),
                    encoding="utf-8")
    fetch(entries)
    monkeypatch.setattr(opt, "FORECAST_GROUPS_JSON", str(wild))
    hourly, detail = opt.get_hourly_solar_forecast({}, day=DAY, return_detail=True)
    assert hourly == {}, f"no configured entry contributes so there is no forecast {hourly}"
    assert all(not e["used"] for e in detail["entries"].values()), \
        "every live entry is recorded as excluded, so the empty forecast is explainable"
    assert detail["entries"]["SOUTH"]["reason"] == "not in 'EW' group", \
        f"the exclusion names the group {detail['entries']['SOUTH']['reason']}"


# --- the deployed config, deliberately --------------------------------------------

@pytest.mark.liveseed
def test_the_deployed_group_config_resolves():
    live = os.environ.get("LUXPOWER_LIVE", "/opt/data/scripts")
    path = os.path.join(live, "logs", "forecast_plane_groups.json")
    if not os.path.exists(path):
        pytest.skip(f"no deployed group config at {path}")
    real = opt.load_forecast_group(path=path)
    assert real is not None, "the live group config resolves"
    assert "fallback" not in real[1], \
        "the healthy path is the configured group, so the golden fixture is unaffected"
    assert (real[0] == "EW" and len(real[1]["entries"]) == 2
            and real[1]["forecast_scale"] == 1.25 and real[1]["cap_w"] == 3600), \
        f"live group is EW with 2 entries and scale 1.25 {real[1]}"


@pytest.mark.liveseed
def test_the_code_fallback_names_the_deployed_planes():
    """P-65 drift guard: the code fallback cannot quietly become a different roof."""
    live = os.environ.get("LUXPOWER_LIVE", "/opt/data/scripts")
    path = os.path.join(live, "logs", "forecast_plane_groups.json")
    if not os.path.exists(path):
        pytest.skip(f"no deployed group config at {path}")
    with open(path, encoding="utf-8") as f:
        deployed = json.load(f)["EW"]
    name, spec = opt.FORECAST_FALLBACK_GROUP
    assert name == "EW", f"the fallback group is EW {name}"
    assert spec["entries"] == deployed["entries"], \
        f"the fallback must name the deployed EW planes {spec['entries']} vs {deployed['entries']}"
    assert spec["cap_w"] == float(deployed["cap_w"]), \
        f"the fallback keeps the physical AC ceiling {spec['cap_w']} vs {deployed['cap_w']}"
    assert spec["forecast_scale"] == 1.0 and deployed["forecast_scale"] > 1.0, \
        "the fallback is deliberately conservative: 1.0 while the config carries the fit"
