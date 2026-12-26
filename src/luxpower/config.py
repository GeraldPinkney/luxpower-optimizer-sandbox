"""Centralized, stdlib-only environment-driven path resolution (Phase 1 / #5).

Provides uniform runtime, config, and secrets path resolution so standalone
Docker deployments can redirect all state with three directory env vars
(`LUXPOWER_DATA_DIR`, `LUXPOWER_CONFIG_DIR`, `LUXPOWER_SECRETS_DIR`) while
preserving 100% backward compatibility with the legacy `/opt/data/scripts`
deployment and existing test monkeypatches.

Resolution precedence (highest to lowest):
  1. Explicit function argument (`path=...`)
  2. Specific file/dir env var (`LUXPOWER_DB`, `HA_ENV_FILE`, etc.)
  3. Monkeypatched module-level constant (`module_value != default`)
  4. Base directory env var (`LUXPOWER_DATA_DIR` / `LUXPOWER_CONFIG_DIR` /
     `LUXPOWER_SECRETS_DIR`)
  5. Legacy `/opt/data/...` (or `<repo>/logs/luxpower.db`) default

Keep this module strictly stdlib-only (no `luxpower.*` imports) so every
module in `src/luxpower/` can import it without circular dependencies.
"""

from __future__ import annotations

import math
import os

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Legacy host defaults (used only when no override env var is set).
DEFAULT_DATA_DIR = "/opt/data/scripts/logs"
DEFAULT_DB_FILE = os.path.join(REPO_ROOT, "logs", "luxpower.db")
DEFAULT_LOG_FILENAME = "luxpower.log"
DEFAULT_LOG_FILE = os.path.join(DEFAULT_DATA_DIR, DEFAULT_LOG_FILENAME)
DEFAULT_PLAN_FILE = "/opt/data/scripts/logs/luxpower_optimizer_plan.json"
DEFAULT_VIRTUAL_STATE_FILE = "/opt/data/scripts/.virtual_battery_state.json"
DEFAULT_BACKUP_DIR = "/opt/data/scripts/backups"
DEFAULT_DASHBOARD_HTML = "/opt/data/scripts/logs/luxpower_dashboard.html"
DEFAULT_SOLAR_PAGE_FILE = "/opt/data/scripts/logs/solar_kiosk.html"
DEFAULT_SOLAR_PUBLISH_STATE_FILENAME = "solar_publish_state.json"
DEFAULT_SOLAR_PUBLISH_STATE_FILE = os.path.join(
    DEFAULT_DATA_DIR, DEFAULT_SOLAR_PUBLISH_STATE_FILENAME
)
DEFAULT_FORECAST_GROUPS_FILENAME = "forecast_plane_groups.json"
DEFAULT_FORECAST_GROUPS_FILE = os.path.join(
    DEFAULT_DATA_DIR, DEFAULT_FORECAST_GROUPS_FILENAME
)
DEFAULT_SCHEDULE_FILE = os.path.join(REPO_ROOT, "config", "schedule.json")
DEFAULT_JOBS_OVERRIDE_FILENAME = "jobs_override.json"
DEFAULT_JOBS_OVERRIDE_FILE = os.path.join(
    DEFAULT_DATA_DIR, DEFAULT_JOBS_OVERRIDE_FILENAME
)
DEFAULT_LOCKS_DIR = os.path.join(DEFAULT_DATA_DIR, "locks")
DEFAULT_ALERTS_FILENAME = "alerts.jsonl"
DEFAULT_ALERTS_FILE = os.path.join(DEFAULT_DATA_DIR, DEFAULT_ALERTS_FILENAME)
DEFAULT_STATUS_FILENAME = "status.json"
DEFAULT_STATUS_FILE = os.path.join(DEFAULT_DATA_DIR, DEFAULT_STATUS_FILENAME)
DEFAULT_INVERTER_SERIAL = "2232005016"
DEFAULT_HA_URL = "http://192.168.178.84"
DEFAULT_KIOSK_SSH_HOST = "hermes@192.168.178.56"
DEFAULT_ALERT_STATE_FILENAME = "alert_state.json"
DEFAULT_ALERT_STATE_FILE = os.path.join(DEFAULT_DATA_DIR, DEFAULT_ALERT_STATE_FILENAME)
DEFAULT_ALERT_COOLDOWN_S = 6.0 * 3600.0

DEFAULT_HA_ENV_FILE = "/opt/data/.homeassistant.env"
DEFAULT_LUX_ENV_FILE = "/opt/data/.luxpower.env"
DEFAULT_DAV_ENV_FILE = "/opt/data/.nextcloud_dav.env"
DEFAULT_KIOSK_ENV_FILE = "/opt/data/.kitchen_display.env"
DEFAULT_KIOSK_SSH_KEY = "/opt/data/home/.ssh/id_ed25519"
DEFAULT_KIOSK_KNOWN_HOSTS_FILENAME = "known_hosts"


def _env(name: str) -> str | None:
    value = os.environ.get(name)
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _resolve(
    explicit: str | None,
    env_var: str | None,
    module_value: str | None,
    default: str,
    dir_envs: tuple[str, ...],
    filename: str,
) -> str:
    if explicit:
        return explicit
    if env_var:
        from_env = _env(env_var)
        if from_env:
            return from_env
    if module_value is not None:
        is_default = (
            bool(module_value)
            and os.path.normpath(os.fspath(module_value)) == os.path.normpath(default)
        )
        if not is_default:
            return module_value
    for dir_env in dir_envs:
        base = _env(dir_env)
        if base:
            return os.path.join(base, filename)
    return default


def data_dir() -> str:
    """Runtime data/logs directory (`LUXPOWER_DATA_DIR` or legacy logs dir)."""
    return _env("LUXPOWER_DATA_DIR") or DEFAULT_DATA_DIR


def db_path(path: str | None = None, *, module_value: str | None = None) -> str:
    """SQLite store path (`LUXPOWER_DB` > `LUXPOWER_DATA_DIR/luxpower.db` > repo default)."""
    return _resolve(
        path,
        "LUXPOWER_DB",
        module_value,
        DEFAULT_DB_FILE,
        ("LUXPOWER_DATA_DIR",),
        "luxpower.db",
    )


def log_path(path: str | None = None) -> str:
    """Structured JSONL run log (`LUXPOWER_LOG` > `LUXPOWER_DATA_DIR/luxpower.log` > default)."""
    return _resolve(
        path,
        "LUXPOWER_LOG",
        None,
        DEFAULT_LOG_FILE,
        ("LUXPOWER_DATA_DIR",),
        DEFAULT_LOG_FILENAME,
    )


def plan_file(path: str | None = None, *, module_value: str | None = None) -> str:
    """Machine-readable optimizer plan JSON path."""
    return _resolve(
        path,
        "LUXPOWER_PLAN_FILE",
        module_value,
        DEFAULT_PLAN_FILE,
        ("LUXPOWER_DATA_DIR",),
        "luxpower_optimizer_plan.json",
    )


def virtual_state_file(path: str | None = None, *, module_value: str | None = None) -> str:
    """Legacy virtual battery state JSON path."""
    return _resolve(
        path,
        "LUXPOWER_VIRTUAL_STATE_FILE",
        module_value,
        DEFAULT_VIRTUAL_STATE_FILE,
        ("LUXPOWER_DATA_DIR",),
        ".virtual_battery_state.json",
    )


def backup_dir(path: str | None = None, *, module_value: str | None = None) -> str:
    """Directory for timestamped optimizer backups."""
    return _resolve(
        path,
        "LUXPOWER_BACKUP_DIR",
        module_value,
        DEFAULT_BACKUP_DIR,
        ("LUXPOWER_DATA_DIR",),
        "backups",
    )


def dashboard_html_path(path: str | None = None, *, module_value: str | None = None) -> str:
    """Rendered dark-theme HTML dashboard path."""
    return _resolve(
        path,
        "LUXPOWER_DASHBOARD_HTML",
        module_value,
        DEFAULT_DASHBOARD_HTML,
        ("LUXPOWER_DATA_DIR",),
        "luxpower_dashboard.html",
    )


def solar_page_path(path: str | None = None, *, module_value: str | None = None) -> str:
    """Rendered kitchen-display solar HTML path."""
    return _resolve(
        path,
        "LUXPOWER_SOLAR_PAGE",
        module_value,
        DEFAULT_SOLAR_PAGE_FILE,
        ("LUXPOWER_DATA_DIR",),
        "solar_kiosk.html",
    )


def solar_publish_state_path(path: str | None = None) -> str:
    """Kitchen-display publish alert-state JSON path."""
    return _resolve(
        path,
        "LUXPOWER_SOLAR_PUBLISH_STATE",
        None,
        DEFAULT_SOLAR_PUBLISH_STATE_FILE,
        ("LUXPOWER_DATA_DIR",),
        DEFAULT_SOLAR_PUBLISH_STATE_FILENAME,
    )


def forecast_groups_path(path: str | None = None, *, module_value: str | None = None) -> str:
    """Per-plane Forecast.Solar groups config (`FORECAST_GROUPS_FILE` > `CONFIG_DIR` > `DATA_DIR`)."""
    return _resolve(
        path,
        "FORECAST_GROUPS_FILE",
        module_value,
        DEFAULT_FORECAST_GROUPS_FILE,
        ("LUXPOWER_CONFIG_DIR", "LUXPOWER_DATA_DIR"),
        DEFAULT_FORECAST_GROUPS_FILENAME,
    )


def schedule_file(path: str | None = None, *, module_value: str | None = None) -> str:
    """Tracked solar schedule manifest (`LUXPOWER_SCHEDULE_FILE` > repo `config/schedule.json`)."""
    return _resolve(
        path,
        "LUXPOWER_SCHEDULE_FILE",
        module_value,
        DEFAULT_SCHEDULE_FILE,
        (),
        "schedule.json",
    )


def jobs_override_file(path: str | None = None, *, module_value: str | None = None) -> str:
    """Operator pause override (`LUXPOWER_JOBS_OVERRIDE_FILE` > `CONFIG_DIR` > `DATA_DIR`)."""
    return _resolve(
        path,
        "LUXPOWER_JOBS_OVERRIDE_FILE",
        module_value,
        DEFAULT_JOBS_OVERRIDE_FILE,
        ("LUXPOWER_CONFIG_DIR", "LUXPOWER_DATA_DIR"),
        DEFAULT_JOBS_OVERRIDE_FILENAME,
    )


def locks_dir(path: str | None = None) -> str:
    """Directory for per-job non-blocking locks (`LUXPOWER_LOCKS_DIR` > `DATA_DIR/locks`)."""
    return _resolve(
        path,
        "LUXPOWER_LOCKS_DIR",
        None,
        DEFAULT_LOCKS_DIR,
        ("LUXPOWER_DATA_DIR",),
        "locks",
    )


def alerts_path(path: str | None = None) -> str:
    """Append-only alerts JSONL feed (`LUXPOWER_ALERTS_FILE` > `DATA_DIR/alerts.jsonl`)."""
    return _resolve(
        path,
        "LUXPOWER_ALERTS_FILE",
        None,
        DEFAULT_ALERTS_FILE,
        ("LUXPOWER_DATA_DIR",),
        DEFAULT_ALERTS_FILENAME,
    )


def status_path(path: str | None = None) -> str:
    """Atomic operational snapshot (`LUXPOWER_STATUS_FILE` > `DATA_DIR/status.json`)."""
    return _resolve(
        path,
        "LUXPOWER_STATUS_FILE",
        None,
        DEFAULT_STATUS_FILE,
        ("LUXPOWER_DATA_DIR",),
        DEFAULT_STATUS_FILENAME,
    )


def alert_state_path(path: str | None = None) -> str:
    """Atomic per-job alert dedupe state (`LUXPOWER_ALERT_STATE_FILE` > `DATA_DIR/alert_state.json`)."""
    return _resolve(
        path,
        "LUXPOWER_ALERT_STATE_FILE",
        None,
        DEFAULT_ALERT_STATE_FILE,
        ("LUXPOWER_DATA_DIR",),
        DEFAULT_ALERT_STATE_FILENAME,
    )


def alert_cooldown_seconds() -> float:
    """Push-alert dedupe cooldown in seconds (`LUXPOWER_ALERT_COOLDOWN_S`, default 6h)."""
    raw = _env("LUXPOWER_ALERT_COOLDOWN_S")
    if not raw:
        return DEFAULT_ALERT_COOLDOWN_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_ALERT_COOLDOWN_S
    if not math.isfinite(value) or value < 0:
        return DEFAULT_ALERT_COOLDOWN_S
    return value


def ha_notify_service() -> str | None:
    """Optional Home Assistant notify target (`LUXPOWER_HA_NOTIFY_SERVICE`)."""
    return _env("LUXPOWER_HA_NOTIFY_SERVICE")


def alert_webhook_url() -> str | None:
    """Optional out-of-band alert webhook URL (`LUXPOWER_ALERT_WEBHOOK_URL`)."""
    return _env("LUXPOWER_ALERT_WEBHOOK_URL")


def status_host() -> str:
    """Bind host for read-only status HTTP server (`LUXPOWER_STATUS_HOST` or 127.0.0.1)."""
    return _env("LUXPOWER_STATUS_HOST") or "127.0.0.1"


def status_port() -> int:
    """Bind port for read-only status HTTP server (`LUXPOWER_STATUS_PORT` or 8080)."""
    raw = _env("LUXPOWER_STATUS_PORT")
    if not raw:
        return 8080
    try:
        port = int(raw)
    except ValueError as exc:
        raise ValueError(f"LUXPOWER_STATUS_PORT must be an integer between 1 and 65535, got {raw!r}") from exc
    if not (1 <= port <= 65535):
        raise ValueError(f"LUXPOWER_STATUS_PORT must be between 1 and 65535, got {port}")
    return port


def ha_env_file(path: str | None = None, *, module_value: str | None = None) -> str:
    """Home Assistant env file (`HA_ENV_FILE` > `LUXPOWER_SECRETS_DIR/.homeassistant.env`)."""
    return _resolve(
        path,
        "HA_ENV_FILE",
        module_value,
        DEFAULT_HA_ENV_FILE,
        ("LUXPOWER_SECRETS_DIR",),
        ".homeassistant.env",
    )


def luxpower_env_file(path: str | None = None, *, module_value: str | None = None) -> str:
    """LuxPower portal credentials env file (`LUXPOWER_ENV_FILE` > `LUXPOWER_SECRETS_DIR/.luxpower.env`)."""
    return _resolve(
        path,
        "LUXPOWER_ENV_FILE",
        module_value,
        DEFAULT_LUX_ENV_FILE,
        ("LUXPOWER_SECRETS_DIR",),
        ".luxpower.env",
    )


def dav_env_file(path: str | None = None, *, module_value: str | None = None) -> str:
    """Nextcloud WebDAV credentials env file (`DAV_ENV_FILE` > `LUXPOWER_SECRETS_DIR/.nextcloud_dav.env`)."""
    return _resolve(
        path,
        "DAV_ENV_FILE",
        module_value,
        DEFAULT_DAV_ENV_FILE,
        ("LUXPOWER_SECRETS_DIR",),
        ".nextcloud_dav.env",
    )


def kiosk_env_file(path: str | None = None, *, module_value: str | None = None) -> str:
    """Kitchen-display SSH env file (`KIOSK_ENV_FILE` > `LUXPOWER_SECRETS_DIR/.kitchen_display.env`)."""
    return _resolve(
        path,
        "KIOSK_ENV_FILE",
        module_value,
        DEFAULT_KIOSK_ENV_FILE,
        ("LUXPOWER_SECRETS_DIR",),
        ".kitchen_display.env",
    )


def kiosk_ssh_key(path: str | None = None, *, module_value: str | None = None) -> str:
    """Kitchen-display SSH private key (`KIOSK_SSH_KEY` > `LUXPOWER_SECRETS_DIR/id_ed25519`)."""
    return _resolve(
        path,
        "KIOSK_SSH_KEY",
        module_value,
        DEFAULT_KIOSK_SSH_KEY,
        ("LUXPOWER_SECRETS_DIR",),
        "id_ed25519",
    )


def kiosk_known_hosts(
    path: str | None = None,
    *,
    env_file_value: str | None = None,
) -> str | None:
    """Optional pinned SSH known_hosts file for the kitchen display.

    Precedence:
      1. Explicit ``path`` argument (explicit ``""`` disables pinning)
      2. ``KIOSK_KNOWN_HOSTS`` environment variable
      3. ``env_file_value`` loaded from ``.kitchen_display.env``
      4. ``$LUXPOWER_SECRETS_DIR/known_hosts`` if that file exists on disk
      5. ``None`` (legacy host mode using OpenSSH's default known_hosts)
    """
    if path is not None:
        stripped = path.strip()
        return stripped or None
    from_env = _env("KIOSK_KNOWN_HOSTS")
    if from_env:
        return from_env
    if env_file_value:
        stripped = env_file_value.strip()
        if stripped:
            return stripped
    secrets_dir = _env("LUXPOWER_SECRETS_DIR")
    if secrets_dir:
        candidate = os.path.join(secrets_dir, DEFAULT_KIOSK_KNOWN_HOSTS_FILENAME)
        if os.path.isfile(candidate):
            return candidate
    return None


def git_sha() -> str | None:
    """Build-time git SHA override (`LUXPOWER_GIT_SHA`), stripped or None when unset/blank."""
    return _env("LUXPOWER_GIT_SHA")
