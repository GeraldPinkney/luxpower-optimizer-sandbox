"""TDD suite for Issue #5: centralized env-driven config, LUXPOWER_GIT_SHA, and cleanup."""

from __future__ import annotations

import ast
import json
import os
import pathlib

import pytest

from luxpower import charts as gsc
from luxpower import common as lpc
from luxpower import db as ldb
from luxpower import forecast_daily_review as fdr
from luxpower import forecast_live_shadow as fls
from luxpower import ha, ha_sync, watch
from luxpower import optimizer as lpo
from luxpower import solar_page as sp
from luxpower import trial_log as tl

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]

_ALL_ENV_VARS = (
    "LUXPOWER_DATA_DIR",
    "LUXPOWER_CONFIG_DIR",
    "LUXPOWER_SECRETS_DIR",
    "LUXPOWER_DB",
    "LUXPOWER_LOG",
    "LUXPOWER_PLAN_FILE",
    "LUXPOWER_VIRTUAL_STATE_FILE",
    "LUXPOWER_BACKUP_DIR",
    "LUXPOWER_DASHBOARD_HTML",
    "LUXPOWER_SOLAR_PAGE",
    "LUXPOWER_SOLAR_PUBLISH_STATE",
    "FORECAST_GROUPS_FILE",
    "LUXPOWER_SCHEDULE_FILE",
    "LUXPOWER_JOBS_OVERRIDE_FILE",
    "LUXPOWER_LOCKS_DIR",
    "LUXPOWER_ALERTS_FILE",
    "LUXPOWER_STATUS_FILE",
    "LUXPOWER_HA_NOTIFY_SERVICE",
    "LUXPOWER_ALERT_WEBHOOK_URL",
    "LUXPOWER_STATUS_HOST",
    "LUXPOWER_STATUS_PORT",
    "HA_ENV_FILE",
    "LUXPOWER_ENV_FILE",
    "DAV_ENV_FILE",
    "KIOSK_ENV_FILE",
    "KIOSK_SSH_KEY",
    "LUXPOWER_GIT_SHA",
)


@pytest.fixture
def clean_env(monkeypatch):
    for var in _ALL_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


def test_legacy_defaults_when_env_unset(clean_env):
    from luxpower import config as cfg

    assert cfg.data_dir() == "/opt/data/scripts/logs"
    assert cfg.db_path() == os.path.join(str(REPO_ROOT), "logs", "luxpower.db")
    assert cfg.log_path() == os.path.join("/opt/data/scripts/logs", "luxpower.log")
    assert cfg.plan_file() == "/opt/data/scripts/logs/luxpower_optimizer_plan.json"
    assert cfg.virtual_state_file() == "/opt/data/scripts/.virtual_battery_state.json"
    assert cfg.backup_dir() == "/opt/data/scripts/backups"
    assert cfg.dashboard_html_path() == "/opt/data/scripts/logs/luxpower_dashboard.html"
    assert cfg.solar_page_path() == "/opt/data/scripts/logs/solar_kiosk.html"
    assert cfg.solar_publish_state_path() == os.path.join(
        "/opt/data/scripts/logs", "solar_publish_state.json"
    )
    assert cfg.forecast_groups_path() == os.path.join(
        "/opt/data/scripts/logs", "forecast_plane_groups.json"
    )
    assert cfg.schedule_file() == os.path.join(str(REPO_ROOT), "config", "schedule.json")
    assert cfg.jobs_override_file() == os.path.join("/opt/data/scripts/logs", "jobs_override.json")
    assert cfg.locks_dir() == os.path.join("/opt/data/scripts/logs", "locks")
    assert cfg.alerts_path() == os.path.join("/opt/data/scripts/logs", "alerts.jsonl")
    assert cfg.status_path() == os.path.join("/opt/data/scripts/logs", "status.json")
    assert cfg.status_host() == "127.0.0.1"
    assert cfg.status_port() == 8080
    assert cfg.ha_env_file() == "/opt/data/.homeassistant.env"
    assert cfg.luxpower_env_file() == "/opt/data/.luxpower.env"
    assert cfg.dav_env_file() == "/opt/data/.nextcloud_dav.env"
    assert cfg.kiosk_env_file() == "/opt/data/.kitchen_display.env"
    assert cfg.kiosk_ssh_key() == "/opt/data/home/.ssh/id_ed25519"


def test_container_dir_env_vars_eliminate_all_opt_data_paths(clean_env, tmp_path, monkeypatch):
    from luxpower import config as cfg

    data = tmp_path / "data"
    config_dir = tmp_path / "config"
    secrets = tmp_path / "secrets"
    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(data))
    monkeypatch.setenv("LUXPOWER_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("LUXPOWER_SECRETS_DIR", str(secrets))

    resolved = {
        "data_dir": cfg.data_dir(),
        "db_path": cfg.db_path(),
        "log_path": cfg.log_path(),
        "plan_file": cfg.plan_file(),
        "virtual_state_file": cfg.virtual_state_file(),
        "backup_dir": cfg.backup_dir(),
        "dashboard_html_path": cfg.dashboard_html_path(),
        "solar_page_path": cfg.solar_page_path(),
        "solar_publish_state_path": cfg.solar_publish_state_path(),
        "forecast_groups_path": cfg.forecast_groups_path(),
        "jobs_override_file": cfg.jobs_override_file(),
        "locks_dir": cfg.locks_dir(),
        "alerts_path": cfg.alerts_path(),
        "status_path": cfg.status_path(),
        "ha_env_file": cfg.ha_env_file(),
        "luxpower_env_file": cfg.luxpower_env_file(),
        "dav_env_file": cfg.dav_env_file(),
        "kiosk_env_file": cfg.kiosk_env_file(),
        "kiosk_ssh_key": cfg.kiosk_ssh_key(),
    }

    for name, value in resolved.items():
        assert pathlib.Path(value).is_relative_to(tmp_path), (
            f"{name} escaped container dirs ({tmp_path}): {value}"
        )

    assert resolved["data_dir"] == str(data)
    assert resolved["db_path"] == os.path.join(str(data), "luxpower.db")
    assert resolved["log_path"] == os.path.join(str(data), "luxpower.log")
    assert resolved["plan_file"] == os.path.join(str(data), "luxpower_optimizer_plan.json")
    assert resolved["virtual_state_file"] == os.path.join(str(data), ".virtual_battery_state.json")
    assert resolved["backup_dir"] == os.path.join(str(data), "backups")
    assert resolved["dashboard_html_path"] == os.path.join(str(data), "luxpower_dashboard.html")
    assert resolved["solar_page_path"] == os.path.join(str(data), "solar_kiosk.html")
    assert resolved["solar_publish_state_path"] == os.path.join(str(data), "solar_publish_state.json")
    assert resolved["forecast_groups_path"] == os.path.join(str(config_dir), "forecast_plane_groups.json")
    assert resolved["jobs_override_file"] == os.path.join(str(config_dir), "jobs_override.json")
    assert resolved["locks_dir"] == os.path.join(str(data), "locks")
    assert resolved["alerts_path"] == os.path.join(str(data), "alerts.jsonl")
    assert resolved["status_path"] == os.path.join(str(data), "status.json")
    assert resolved["ha_env_file"] == os.path.join(str(secrets), ".homeassistant.env")
    assert resolved["luxpower_env_file"] == os.path.join(str(secrets), ".luxpower.env")
    assert resolved["dav_env_file"] == os.path.join(str(secrets), ".nextcloud_dav.env")
    assert resolved["kiosk_env_file"] == os.path.join(str(secrets), ".kitchen_display.env")
    assert resolved["kiosk_ssh_key"] == os.path.join(str(secrets), "id_ed25519")

    # schedule_file() is a tracked repo asset (not container-dir-overridden) and honors LUXPOWER_SCHEDULE_FILE
    assert cfg.schedule_file() == os.path.join(str(REPO_ROOT), "config", "schedule.json")
    custom_sched = str(config_dir / "custom_schedule.json")
    monkeypatch.setenv("LUXPOWER_SCHEDULE_FILE", custom_sched)
    assert cfg.schedule_file() == custom_sched


def test_container_dir_resolution_tolerates_opt_data_checkout_and_basetemp(clean_env, tmp_path, monkeypatch):
    """Issue #36: checkouts/basetemps under /opt/data must not false-fail config tests."""
    from luxpower import config as cfg

    fake_opt_root = tmp_path / "opt" / "data" / "run"
    data = fake_opt_root / "data"
    config_dir = fake_opt_root / "config"
    secrets = fake_opt_root / "secrets"
    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(data))
    monkeypatch.setenv("LUXPOWER_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("LUXPOWER_SECRETS_DIR", str(secrets))
    monkeypatch.setattr(cfg, "DEFAULT_SCHEDULE_FILE", "/opt/data/scripts/config/schedule.json")

    assert pathlib.Path(cfg.db_path()).is_relative_to(data)
    assert pathlib.Path(cfg.jobs_override_file()).is_relative_to(config_dir)
    assert pathlib.Path(cfg.ha_env_file()).is_relative_to(secrets)
    assert cfg.schedule_file() == "/opt/data/scripts/config/schedule.json"


def test_five_tier_precedence_explicit_env_module_dir_default(clean_env, tmp_path, monkeypatch):
    from luxpower import config as cfg

    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    secrets_dir = tmp_path / "secrets"
    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(data_dir))
    monkeypatch.setenv("LUXPOWER_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("LUXPOWER_SECRETS_DIR", str(secrets_dir))

    # Tier 4 (dir env) beats tier 5 (default)
    assert cfg.ha_env_file() == os.path.join(str(secrets_dir), ".homeassistant.env")
    # Tier 3 (monkeypatched module attr) beats tier 4 (dir env)
    patched = str(tmp_path / "patched.env")
    assert cfg.ha_env_file(module_value=patched) == patched
    # Tier 2 (specific env var) beats tier 3 (monkeypatched module attr)
    specific = str(tmp_path / "specific.env")
    monkeypatch.setenv("HA_ENV_FILE", specific)
    assert cfg.ha_env_file(module_value=patched) == specific
    # Tier 1 (explicit arg) beats tier 2 (specific env var)
    explicit = str(tmp_path / "explicit.env")
    assert cfg.ha_env_file(explicit, module_value=patched) == explicit

    # Forecast groups precedence: FORECAST_GROUPS_FILE > LUXPOWER_CONFIG_DIR > LUXPOWER_DATA_DIR
    monkeypatch.delenv("LUXPOWER_CONFIG_DIR", raising=False)
    assert cfg.forecast_groups_path() == os.path.join(str(data_dir), "forecast_plane_groups.json")
    monkeypatch.setenv("LUXPOWER_CONFIG_DIR", str(config_dir))
    assert cfg.forecast_groups_path() == os.path.join(str(config_dir), "forecast_plane_groups.json")
    explicit_groups = str(tmp_path / "custom_groups.json")
    monkeypatch.setenv("FORECAST_GROUPS_FILE", explicit_groups)
    assert cfg.forecast_groups_path() == explicit_groups


def test_modules_route_paths_into_tmp_path_when_dir_envs_set(clean_env, tmp_path, monkeypatch):
    data = tmp_path / "data"
    config_dir = tmp_path / "config"
    secrets = tmp_path / "secrets"
    data.mkdir()
    config_dir.mkdir()
    secrets.mkdir()

    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(data))
    monkeypatch.setenv("LUXPOWER_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("LUXPOWER_SECRETS_DIR", str(secrets))

    # Secrets: HA, LuxPower portal, Kiosk
    (secrets / ".homeassistant.env").write_text(
        "HA_URL=http://ha.local\nHA_TOKEN=tok-123\n", encoding="utf-8"
    )
    (secrets / ".luxpower.env").write_text(
        "LUX_USER=user1\nLUX_PASS=pass1\n", encoding="utf-8"
    )
    (secrets / ".kitchen_display.env").write_text(
        "KIOSK_SSH_HOST=pi@10.0.0.5\n", encoding="utf-8"
    )

    assert ha.load_env() == {"HA_URL": "http://ha.local", "HA_TOKEN": "tok-123"}
    assert lpc.load_ha_env() == {"HA_URL": "http://ha.local", "HA_TOKEN": "tok-123"}
    assert lpo.load_ha_env() == {"HA_URL": "http://ha.local", "HA_TOKEN": "tok-123"}
    assert tl.load_ha_env() == {"HA_URL": "http://ha.local", "HA_TOKEN": "tok-123"}
    assert ha_sync.get_ha_config() == {"url": "http://ha.local", "token": "tok-123"}
    assert gsc.load_ha_env() == {"HA_URL": "http://ha.local", "HA_TOKEN": "tok-123"}
    assert lpc.load_portal_env() == {"LUX_USER": "user1", "LUX_PASS": "pass1"}
    kiosk = sp.load_kiosk_env()
    assert kiosk["KIOSK_SSH_HOST"] == "pi@10.0.0.5"
    assert kiosk["KIOSK_SSH_KEY"] == os.path.join(str(secrets), "id_ed25519")

    # Config: forecast groups used by both optimizer and forecast_live_shadow
    groups_file = config_dir / "forecast_plane_groups.json"
    groups_file.write_text(
        json.dumps({"EW": {"entries": ["e1", "w1"], "forecast_scale": 1.25, "cap_w": 3600}}),
        encoding="utf-8",
    )
    assert lpo.load_forecast_group()[0] == "EW"
    assert lpo.load_forecast_group()[1]["entries"] == ["e1", "w1"]
    assert fls.live_forecast_group()[0] == "EW"

    # Data: DB, plan, backup, dashboard HTML, solar page
    assert ldb.db_path() == os.path.join(str(data), "luxpower.db")
    assert gsc.dashboard_html_path() == os.path.join(str(data), "luxpower_dashboard.html")
    written_plan = lpo.write_plan_artifact({"mode": "TEST"})
    assert written_plan == os.path.join(str(data), "luxpower_optimizer_plan.json")
    assert pathlib.Path(written_plan).is_file()

    from luxpower import config as _cfg

    assert _cfg.backup_dir() == os.path.join(str(data), "backups")
    assert not hasattr(lpo, "create_timestamped_backup")

    sp.render_solar_page({"solar_forecast": {12: 1.0}, "actual_solar": {12: 0.5}})
    assert (data / "solar_kiosk.html").is_file()

    # forecast_daily_review uses config-resolved HA_ENV_FILE
    seen_envs = []
    fdr.actual_kwh(
        __import__("datetime").date(2026, 11, 15),
        history_fn=lambda env, _ent, _s, _e: (seen_envs.append(env), [])[1],
    )
    assert seen_envs == [{"HA_URL": "http://ha.local", "HA_TOKEN": "tok-123"}]


def test_code_version_prefers_luxpower_git_sha_even_outside_git_repo(clean_env, tmp_path, monkeypatch):
    # Outside a git repo with no LUXPOWER_GIT_SHA -> "unknown"
    assert lpc.code_version(repo_dir=str(tmp_path)) == "unknown"

    # Whitespace-only LUXPOWER_GIT_SHA falls back rather than stamping blank strings
    monkeypatch.setenv("LUXPOWER_GIT_SHA", "   ")
    assert lpc.code_version(repo_dir=str(tmp_path)) == "unknown"

    # Non-empty LUXPOWER_GIT_SHA wins without invoking git
    monkeypatch.setenv("LUXPOWER_GIT_SHA", "  a1b2c3d  ")
    monkeypatch.setattr(
        lpc.subprocess,
        "run",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("git must not be called")),
    )
    assert lpc.code_version(repo_dir=str(tmp_path)) == "a1b2c3d"


def test_watch_no_longer_carries_chromium_dead_code():
    assert not hasattr(watch, "CHROME")
    assert not hasattr(watch, "CHROME_PROFILE")
    assert not hasattr(watch, "EVENT_PAGE")
    assert not hasattr(watch, "take_screenshot")


def test_non_solar_shims_are_retired():
    retired = (
        "backup_watchdog.py",
        "container_log_watchdog.py",
        "container_update_check.py",
        "github_device_auth_poll.py",
        "kitchen_panel_watch.py",
        os.path.join("bin", "sync_nextcloud_log.py"),
    )
    for rel in retired:
        assert not (REPO_ROOT / rel).exists(), f"non-solar shim still present: {rel}"


def test_bin_charts_and_charts_main_use_secrets_and_data_dirs(clean_env, tmp_path, monkeypatch):
    data = tmp_path / "data"
    secrets = tmp_path / "secrets"
    data.mkdir()
    secrets.mkdir()
    monkeypatch.setenv("LUXPOWER_DATA_DIR", str(data))
    monkeypatch.setenv("LUXPOWER_SECRETS_DIR", str(secrets))

    seen = {}

    def fake_fetch_data(ha_env_file=None):
        seen["ha_env_file"] = ha_env_file
        return {
            "solar_forecast": {h: 0.0 for h in range(24)},
            "actual_solar": {h: 0.0 for h in range(24)},
            "load_forecast": {h: 0.0 for h in range(24)},
            "actual_usage": {h: 0.0 for h in range(24)},
            "actual_soc": {h: None for h in range(24)},
            "virtual_soc": {},
            "current_hour": 12,
            "comparison": {"days": []},
        }

    def fake_publish(html, remote_path=None, dav_env_file=None):
        seen["dav_env_file"] = dav_env_file
        return True

    monkeypatch.setattr(gsc, "fetch_data", fake_fetch_data)
    monkeypatch.setattr(gsc, "print_cli_ascii_charts", lambda _data: None)
    monkeypatch.setattr(gsc, "publish_dashboard", fake_publish)

    assert gsc.main() == 0
    assert seen["ha_env_file"] == os.path.join(str(secrets), ".homeassistant.env")
    assert seen["dav_env_file"] == os.path.join(str(secrets), ".nextcloud_dav.env")
    assert (data / "luxpower_dashboard.html").is_file()

    # bin/charts.py must delegate to main() without passing legacy /opt/data constants
    bin_source = (REPO_ROOT / "bin" / "charts.py").read_text(encoding="utf-8")
    assert "HA_ENV_FILE" not in bin_source and "DAV_ENV_FILE" not in bin_source


def test_forecast_plane_probe_load_groups_resolves_config_dir_dynamically(
    clean_env, tmp_path, monkeypatch
):
    from luxpower import forecast_plane_probe as probe

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "forecast_plane_groups.json").write_text(
        json.dumps({"EW": {"entries": ["p1", "p2"], "scales": [1.25], "cap_w": 3600}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("LUXPOWER_CONFIG_DIR", str(config_dir))
    groups = probe.load_groups()
    assert groups["EW"]["entries"] == ["p1", "p2"]
    assert groups["EW"]["cap_w"] == 3600


def test_tier3_comparison_normalizes_separators_and_handles_whitespace_and_empty(
    clean_env, tmp_path, monkeypatch
):
    from luxpower import config as cfg

    config_dir = tmp_path / "config"
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    monkeypatch.setenv("LUXPOWER_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("LUXPOWER_SECRETS_DIR", str(secrets))

    # POSIX literal default passed as module_value must NOT falsely trigger Tier 3 on Windows
    assert cfg.forecast_groups_path(
        module_value="/opt/data/scripts/logs/forecast_plane_groups.json"
    ) == os.path.join(str(config_dir), "forecast_plane_groups.json")

    # Whitespace-only path env var falls through to LUXPOWER_SECRETS_DIR
    monkeypatch.setenv("HA_ENV_FILE", "   ")
    assert cfg.ha_env_file() == os.path.join(str(secrets), ".homeassistant.env")

    # Explicit empty string disables credential reads instead of falling back to secrets dir
    (secrets / ".homeassistant.env").write_text("HA_URL=http://ha\nHA_TOKEN=secret\n", encoding="utf-8")
    assert lpc.load_ha_env("") == {"HA_URL": "", "HA_TOKEN": ""}
    (secrets / ".nextcloud_dav.env").write_text(
        "NEXTCLOUD_USER=u\nNEXTCLOUD_PASS=p\nNEXTCLOUD_DAV_URL=http://invalid\n", encoding="utf-8"
    )
    assert lpc.publish_nextcloud_file("x.html", "<html/>", dav_env_file="") is False


def test_config_module_has_no_luxpower_imports():
    """Keep luxpower.config strictly stdlib-only so no circular imports can form."""
    config_src = (REPO_ROOT / "src" / "luxpower" / "config.py").read_text(encoding="utf-8")
    tree = ast.parse(config_src, filename="src/luxpower/config.py")
    bad_imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "luxpower" or alias.name.startswith("luxpower."):
                    bad_imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level > 0 or mod == "luxpower" or mod.startswith("luxpower."):
                bad_imports.append(f"{'.' * node.level}{mod}")
    assert bad_imports == [], f"luxpower.config must not import luxpower modules: {bad_imports}"


def test_bin_scripts_do_not_forward_path_constants_or_hardcode_opt_data():
    """bin/*.py entry points must stay thin and let luxpower.config resolve paths at runtime."""
    bin_scripts = sorted((REPO_ROOT / "bin").glob("*.py"))
    assert bin_scripts, "expected bin/*.py entry points"
    violations: list[str] = []
    for script in bin_scripts:
        rel = script.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(script.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name.endswith("_ENV_FILE") or alias.name.startswith("DEFAULT_"):
                        violations.append(f"{rel}:{node.lineno}: imports {alias.name}")
            elif isinstance(node, ast.Attribute) and (
                node.attr.endswith("_ENV_FILE") or node.attr.startswith("DEFAULT_")
            ):
                violations.append(f"{rel}:{node.lineno}: references .{node.attr}")
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and "/opt/data" in node.value
            ):
                violations.append(f"{rel}:{node.lineno}: embeds /opt/data literal")
    assert violations == [], "bin/*.py path-resolution violations:\n" + "\n".join(violations)


@pytest.mark.parametrize("raw", ["abc", "0", "-1", "65536", "80800"])
def test_status_port_rejects_invalid_or_out_of_range_values(clean_env, monkeypatch, raw):
    from luxpower import config as cfg

    monkeypatch.setenv("LUXPOWER_STATUS_PORT", raw)
    with pytest.raises(ValueError, match="LUXPOWER_STATUS_PORT"):
        cfg.status_port()


def test_status_port_accepts_valid_ports(clean_env, monkeypatch):
    from luxpower import config as cfg

    assert cfg.status_port() == 8080
    monkeypatch.setenv("LUXPOWER_STATUS_PORT", "1")
    assert cfg.status_port() == 1
    monkeypatch.setenv("LUXPOWER_STATUS_PORT", "65535")
    assert cfg.status_port() == 65535


def _find_raw_sqlite_ro_uris(source: str, filename: str) -> list[str]:
    tree = ast.parse(source, filename=filename)
    docstring_nodes: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                docstring_nodes.add(id(first.value))

    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            literal = "".join(
                part.value for part in node.values if isinstance(part, ast.Constant) and isinstance(part.value, str)
            ).lower()
            if "file:" in literal and "mode=ro" in literal:
                violations.append(f"{filename}:{node.lineno}: raw f-string SQLite RO URI (use Path.as_uri())")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstring_nodes:
            lower = node.value.lower()
            if "file:" in lower and "mode=ro" in lower:
                violations.append(f"{filename}:{node.lineno}: raw string SQLite RO URI (use Path.as_uri())")
    return violations


def test_sqlite_readonly_uris_use_rfc8089_as_uri():
    """All ?mode=ro SQLite URIs must use RFC 8089 Path.as_uri() so Windows paths and spaces work."""
    # Self-check: verify the detector catches a raw f-string URI construction
    bad_sample = 'uri = f"file:' + '{path}?mode=ro"\n'
    assert _find_raw_sqlite_ro_uris(bad_sample, "<synthetic>")

    violations: list[str] = []
    for root_name in ("src", "bin", "tests"):
        for py_file in sorted((REPO_ROOT / root_name).rglob("*.py")):
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            violations.extend(_find_raw_sqlite_ro_uris(py_file.read_text(encoding="utf-8"), rel))
    assert violations == [], "Raw SQLite RO URI violations:\n" + "\n".join(violations)


def test_kiosk_known_hosts_precedence(clean_env, tmp_path, monkeypatch):
    from luxpower import config as cfg

    secrets = tmp_path / "secrets"
    secrets.mkdir()
    monkeypatch.setenv("LUXPOWER_SECRETS_DIR", str(secrets))

    # Absent secrets/known_hosts -> None (legacy unpinned mode)
    assert cfg.kiosk_known_hosts() is None

    # Present secrets/known_hosts -> auto-detected
    auto_kh = secrets / "known_hosts"
    auto_kh.write_text("192.168.178.56 ssh-ed25519 AAAA\n", encoding="utf-8")
    assert cfg.kiosk_known_hosts() == str(auto_kh)

    # env_file_value beats secrets auto-detection
    file_kh = str(tmp_path / "from_env_file.known_hosts")
    assert cfg.kiosk_known_hosts(env_file_value=file_kh) == file_kh

    # KIOSK_KNOWN_HOSTS env var beats env_file_value
    env_kh = str(tmp_path / "from_env_var.known_hosts")
    monkeypatch.setenv("KIOSK_KNOWN_HOSTS", env_kh)
    assert cfg.kiosk_known_hosts(env_file_value=file_kh) == env_kh

    # Explicit path argument wins over everything; explicit "" disables pinning
    explicit_kh = str(tmp_path / "explicit.known_hosts")
    assert cfg.kiosk_known_hosts(explicit_kh, env_file_value=file_kh) == explicit_kh
    assert cfg.kiosk_known_hosts("", env_file_value=file_kh) is None


def test_no_non_config_opt_data_literals_in_src():
    """config.py must be the sole home of runtime /opt/data literals under src/luxpower/."""
    violations: list[str] = []
    for py_file in sorted((REPO_ROOT / "src" / "luxpower").rglob("*.py")):
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        if rel == "src/luxpower/config.py":
            continue
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel)
        docstring_nodes: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
                first = node.body[0]
                if (
                    isinstance(first, ast.Expr)
                    and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)
                ):
                    docstring_nodes.add(id(first.value))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docstring_nodes
                and "/opt/data" in node.value
            ):
                violations.append(f"{rel}:{node.lineno}: {node.value!r}")
    assert violations == [], "Non-config.py /opt/data string literals found:\n" + "\n".join(violations)



