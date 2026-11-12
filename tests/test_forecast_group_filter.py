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


# --- fallbacks --------------------------------------------------------------------

def test_a_missing_config_falls_back_to_legacy(groups, entries, fetch, tmp_path, monkeypatch):
    fetch(entries)
    missing = str(tmp_path / "nope.json")
    assert opt.load_forecast_group(path=missing) is None, \
        "a missing group config falls back to legacy (None)"
    monkeypatch.setattr(opt, "FORECAST_GROUPS_JSON", missing)
    h2, d2 = opt.get_hourly_solar_forecast({}, day=DAY, return_detail=True)
    assert d2.get("group") == "legacy_all" and d2["entries"]["SOUTH"]["used"], \
        f"legacy fallback uses every entry (no phantom exclusion) {d2.get('group')}"
    # legacy: (1.2+1.2+12) per hour x 6 h = 86.4 kWh
    assert abs(sum(h2.values()) - 86.4) < 1e-6, \
        f"legacy fallback sums all entries unscaled {sum(h2.values())}"


def test_unreadable_and_incomplete_configs_fall_back(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("not json{", encoding="utf-8")
    assert opt.load_forecast_group(path=str(bad)) is None, \
        "an unreadable group config falls back to legacy (None)"
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"south": {"entries": ["SOUTH"]}}), encoding="utf-8")
    assert opt.load_forecast_group(path=str(empty)) is None, \
        "a config without the EW group falls back to legacy (None)"


# --- the deployed config, deliberately --------------------------------------------

@pytest.mark.liveseed
def test_the_deployed_group_config_resolves():
    live = os.environ.get("LUXPOWER_LIVE", "/opt/data/scripts")
    path = os.path.join(live, "logs", "forecast_plane_groups.json")
    if not os.path.exists(path):
        pytest.skip(f"no deployed group config at {path}")
    real = opt.load_forecast_group(path=path)
    assert real is not None, "the live group config resolves"
    assert (real[0] == "EW" and len(real[1]["entries"]) == 2
            and real[1]["forecast_scale"] == 1.25 and real[1]["cap_w"] == 3600), \
        f"live group is EW with 2 entries and scale 1.25 {real[1]}"
