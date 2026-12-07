#!/usr/bin/env python3
"""Shared primitives for the LuxPower optimizer suite.

Single source of truth for the pieces the planner
(`optimizer.py`) and the trial harness
(`trial_log.py`) must agree on: Home Assistant access,
time-weighted energy integration, tariff tiers and the operating-day window.
Duplicated copies of these drifted apart once already.
"""

import contextlib
import datetime
import errno
import json
import math
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from typing import Any
from zoneinfo import ZoneInfo

from luxpower import config as _cfg
from luxpower import db as _ldb

fcntl: Any
try:
    import fcntl as _fcntl
except ImportError:
    fcntl = None
else:
    fcntl = _fcntl

msvcrt: Any
try:
    import msvcrt as _msvcrt
except ImportError:
    msvcrt = None
else:
    msvcrt = _msvcrt

HA_ENV_FILE = _cfg.DEFAULT_HA_ENV_FILE
DAV_ENV_FILE = _cfg.DEFAULT_DAV_ENV_FILE
REPO_ROOT = _cfg.REPO_ROOT


def code_version(repo_dir=None):
    """Short commit of the code that produced the row (R7: every row names its code)."""
    sha = _cfg.git_sha()
    if sha:
        return sha
    target = repo_dir or REPO_ROOT
    try:
        out = subprocess.run(["git", "-C", target, "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=10)
        if out.returncode != 0:
            return "unknown"
        return out.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"

# --- structured run log (TASK-32) -------------------------------------------------
#
# Cron scripts are silent on success, so a healthy run leaves no local evidence:
# the only trace is the scheduler's own execution row, and a warning survives only
# if that run happened to deliver a message. This is the durable side-channel: one
# JSON object per line, append-only, rotated by size.
#
# Deliberately NOT logging.handlers.RotatingFileHandler: the sync runs every two
# minutes as its own process, and RotatingFileHandler's rename-on-rollover can drop
# a line from a concurrent writer. Writes here take an flock on a sidecar lock file
# and rotate inside it, so concurrent processes cannot interleave or lose a record.
#
# The log is a mirror, never a substitute: a diagnostic that prints to stderr still
# prints, so alert bodies are unchanged, and nothing that is silent on success
# starts printing.
LOG_CANONICAL_DIR = _cfg.DEFAULT_DATA_DIR
LOG_FILENAME = _cfg.DEFAULT_LOG_FILENAME
FORECAST_GROUPS_FILENAME = _cfg.DEFAULT_FORECAST_GROUPS_FILENAME
LOG_FILE_ENV = "LUXPOWER_LOG"           # explicit file (tests, probes)
LOG_LEVEL_ENV = "LUXPOWER_LOG_LEVEL"    # DEBUG/INFO/WARNING/ERROR, default INFO
LOG_MAX_BYTES = 5 * 1024 * 1024         # roll at 5 MB, keep three generations
LOG_BACKUPS = 3
LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")


def data_dir():
    """The runtime logs/state directory, resolved per call so LUXPOWER_DATA_DIR wins."""
    return _cfg.data_dir()


def log_path():
    """The log file, resolved per call so LUXPOWER_DATA_DIR/LUXPOWER_LOG win."""
    return _cfg.log_path()


def forecast_groups_path():
    """The per-plane forecast groups config, resolved per call."""
    return _cfg.forecast_groups_path()


def log_level():
    """The minimum level written; an unknown value falls back to INFO."""
    value = (os.environ.get(LOG_LEVEL_ENV) or "INFO").strip().upper()
    return value if value in LEVELS else "INFO"


def _log_source():
    """The script this process is running, for the `script` field."""
    main = sys.modules.get("__main__")
    path = getattr(main, "__file__", None) or (sys.argv[0] if sys.argv else "")
    name = os.path.basename(path or "")
    return os.path.splitext(name)[0] or "luxpower"


def _rotate_log(path, keep):
    """Generation-shift under the writer's lock: log->.1, .1->.2, oldest dropped."""
    for index in range(keep, 0, -1):
        older = path if index == 1 else f"{path}.{index - 1}"
        if os.path.exists(older):
            os.replace(older, f"{path}.{index}")


@contextlib.contextmanager
def _file_lock(lock_path, timeout=10.0):
    """Exclusive cross-process file lock: POSIX fcntl.flock, Windows msvcrt fallback."""
    if fcntl is not None:
        with open(lock_path, "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
        return
    if msvcrt is not None:
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0)
        fd = os.open(lock_path, flags, 0o666)
        try:
            lock_fh = os.fdopen(fd, "r+b", buffering=0)
        except BaseException:
            os.close(fd)
            raise
        with lock_fh as lock:
            deadline = time.monotonic() + timeout
            while True:
                lock.seek(0)
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EDEADLK) or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.005)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        return
    yield


def log_event(level, event, **detail):
    """Append one JSON line: ts (UTC, Z), level, script, event, then `detail`.

    Silent about its own failures: a diagnostic that cannot be written must not
    take down the job it is describing. Returns True when the record was written.
    """
    level = (level or "INFO").strip().upper()
    if level not in LEVELS or LEVELS.index(level) < LEVELS.index(log_level()):
        return False
    record = {"ts": datetime.datetime.now(datetime.UTC)
                    .isoformat(timespec="seconds").replace("+00:00", "Z"),
              "level": level, "script": _log_source(), "event": event}
    record.update({k: v for k, v in detail.items() if v is not None})
    try:
        data = (json.dumps(record, default=str, ensure_ascii=False) + "\n").encode("utf-8")
    except (TypeError, ValueError):
        return False
    path = log_path()
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with _file_lock(path + ".lock"):
            size = os.path.getsize(path) if os.path.exists(path) else 0
            if size and size + len(data) > LOG_MAX_BYTES:
                _rotate_log(path, LOG_BACKUPS)
            with open(path, "ab") as stream:
                stream.write(data)
        return True
    except OSError:
        return False

# Octopus Flux tariffs (p/kWh) from price-change-summary.pdf.
FLUX_SCHEDULE = {
    "PRE_OCT_19_2026": {
        "import_offpeak_p": 14.608,
        "export_peak_p": 29.005,
        "import_peak_p": 34.076,
    },
    "POST_OCT_19_2026": {
        "import_offpeak_p": 16.088,
        "export_peak_p": 30.164,
        "import_peak_p": 37.203,
    },
}
TARIFF_CHANGE_DATE = datetime.date(2026, 10, 19)

LONDON_TZ = ZoneInfo("Europe/London")
DAY_START_HOUR = 2          # operating day D runs 02:00 D -> 02:00 D+1
PEAK_WINDOW = (16, 19)      # evening export window
OFFPEAK_WINDOW = (2, 5)     # morning grid-charge window
DEFAULT_SAFETY_FLOOR_PERCENT = 20.0

MAX_SAMPLE_GAP_S = 900      # longer constant stretches are flagged as held-by-assumption

# Forecast parser version stamped on every history and trial row (P-57).
# Single source of truth: the planner writes this stamp and the Stage 1 exit gate
# reads it, so both must come from here. The gate hardcoded "2" while the planner
# had moved on to v3, which meant no row could ever satisfy it. Version 3 is the
# EW-plane-group forecast (P-46); v1/v2 rows came from the double-counting parser
# and are neither calibration nor gate data.
FORECAST_PARSER_VERSION = 3


def is_current_forecast_parser(value) -> bool:
    """True when *value* is the stamp the current planner writes ("3" or "3.0")."""
    text = str(value if value is not None else "").strip()
    return text in (str(FORECAST_PARSER_VERSION), f"{FORECAST_PARSER_VERSION}.0")


LUX_ENV_FILE = _cfg.DEFAULT_LUX_ENV_FILE


class CredentialError(RuntimeError):
    """A required credential is missing. The message names keys, never values."""


def _read_env_file(path):
    values = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                values[k.strip()] = v.strip()
    return values


def load_portal_env(path=None, required=True):
    """LuxPower portal credentials: real environment first, then the 0600 env file.

    `load_ha_env` tolerates a missing file and returns empty strings, which is fine
    for an optional integration but not for a login: an empty password produces a
    portal rejection that looks like a credential fault. Here a missing key raises
    with the file and the key names, so the caller can fail loudly once rather than
    counting silent 401s. The file's mode is checked too - a group- or
    world-readable credential file is a finding, not a warning to bury.
    """
    path = _cfg.luxpower_env_file(path, module_value=LUX_ENV_FILE)
    values = {"LUX_USER": "", "LUX_PASS": ""}
    if os.path.exists(path):
        try:
            values.update(_read_env_file(path))
        except OSError as exc:
            if required:
                raise CredentialError(f"cannot read {path}: {type(exc).__name__}") from None
        try:
            mode = os.stat(path).st_mode & 0o777
            if mode & 0o077:
                print(f"WARNING: {path} is mode {mode:o}; expected 600", file=sys.stderr)
                log_event("WARNING", "secret_file_mode", path=path, mode=oct(mode))
        except OSError:
            pass
    elif required:
        raise CredentialError(f"credential file not found: {path} (expected LUX_USER and LUX_PASS)")
    for key in ("LUX_USER", "LUX_PASS"):
        env_value = os.environ.get(key)
        if env_value:
            values[key] = env_value
    missing = [k for k, v in values.items() if not v]
    if missing and required:
        raise CredentialError(f"{path} is missing {', '.join(missing)}")
    return values


def load_ha_env(path=None):
    """Read HA_URL / HA_TOKEN from the env file (never logged)."""
    resolved = _cfg.ha_env_file(module_value=HA_ENV_FILE) if path is None else path
    env = {"HA_URL": "", "HA_TOKEN": ""}
    try:
        with open(resolved) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip()
    except OSError:
        pass
    return env


def publish_nextcloud_file(remote_rel_path, content, content_type="text/html; charset=utf-8",
                           dav_env_file=None) -> bool:
    """PUT *content* to Nextcloud WebDAV at *remote_rel_path*. Returns True on HTTP 2xx."""
    resolved_dav = _cfg.dav_env_file(module_value=DAV_ENV_FILE) if dav_env_file is None else dav_env_file
    dav_env = {}
    if resolved_dav and os.path.exists(resolved_dav):
        with open(resolved_dav) as f:
            for line in f:
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    dav_env[k.strip()] = v.strip().strip("\"'\t ")

    user = dav_env.get("NEXTCLOUD_USER")
    pw = dav_env.get("NEXTCLOUD_APP_PASSWORD")
    base = dav_env.get("NEXTCLOUD_WEBDAV_URL")
    if not (user and pw and base):
        return False
    rel_path = remote_rel_path.lstrip("/")
    remote_url = f"{base.rstrip('/')}/{rel_path}"
    payload = content.encode("utf-8") if isinstance(content, str) else content
    try:
        password_mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        password_mgr.add_password(None, remote_url, user, pw)
        handler = urllib.request.HTTPBasicAuthHandler(password_mgr)
        opener = urllib.request.build_opener(handler)
        req = urllib.request.Request(
            remote_url,
            data=payload,
            headers={"Content-Type": content_type},
            method="PUT",
        )
        with opener.open(req, timeout=15) as res:
            if res.status in (200, 201, 204):
                print(f"✅ Nextcloud WebDAV Sync Successful: {rel_path}")
                log_event("INFO", "nextcloud_published", target=rel_path, bytes=len(payload))
                return True
    except Exception as e:
        print(f"Warning: Nextcloud WebDAV auto-upload failed ({e})", file=sys.stderr)
        log_event("ERROR", "nextcloud_publish_failed", target=rel_path, error=str(e))
    return False


def ha_get(env, path, timeout=25):
    req = urllib.request.Request(
        f"{env['HA_URL'].rstrip('/')}{path}",
        headers={"Authorization": "Bearer " + env["HA_TOKEN"]},
    )
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return json.loads(res.read().decode())


def fetch_history(env, entity, start, end):
    """[(datetime_utc, float)] for entity in [start, end)."""
    q = urllib.parse.urlencode({
        "filter_entity_id": entity,
        "end_time": end.astimezone(datetime.UTC).isoformat(),
        "minimal_response": "",
    })
    start_iso = start.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    data = ha_get(env, f"/api/history/period/{start_iso}?{q}")
    out = []
    if isinstance(data, list):
        for series in data:
            for entry in series:
                raw = entry.get("state")
                ts_raw = entry.get("last_updated") or entry.get("last_changed")
                if raw in (None, "", "unknown", "unavailable") or not ts_raw:
                    continue
                try:
                    ts = datetime.datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                    out.append((ts.astimezone(datetime.UTC), float(raw)))
                except (ValueError, TypeError):
                    continue
    out.sort(key=lambda x: x[0])
    return out


def integrate_kwh(samples, start, end):
    """Zero-order-hold integrate a W sensor over [start, end) -> (kWh, held_seconds).

    The HA recorder only stores a row when a state *changes*, so a long gap means
    the value held constant, not that data is missing. The last known value is
    therefore carried forward and the held duration is reported for audit.
    """
    total_wh = 0.0
    held_s = 0.0
    if not samples:
        return 0.0, (end - start).total_seconds()
    prev = None
    for ts, val in samples:
        if prev is not None:
            dt = (ts - prev[0]).total_seconds()
            if dt > MAX_SAMPLE_GAP_S:
                held_s += dt
            total_wh += prev[1] * dt / 3600.0
        prev = (ts, val)
    if prev is not None:
        tail = (end - prev[0]).total_seconds()
        if tail > 0:
            if tail > MAX_SAMPLE_GAP_S:
                held_s += tail
            total_wh += prev[1] * tail / 3600.0
    return round(total_wh / 1000.0, 3), round(held_s, 1)


def value_at(samples, when):
    """Last value at or before `when` (None if nothing precedes it)."""
    hit = None
    for ts, val in samples:
        if ts <= when:
            hit = val
        else:
            break
    return hit


def min_value_between(samples, start, end):
    vals = [v for ts, v in samples if start <= ts <= end]
    return min(vals) if vals else None


def local_hour(ts_iso):
    """Hour-of-day in the timestamp's own offset (Forecast.Solar stamps local)."""
    return datetime.datetime.fromisoformat(ts_iso).hour


def local_date(ts_iso):
    return datetime.datetime.fromisoformat(ts_iso).date()


def tariff_for(day):
    key = "POST_OCT_19_2026" if day >= TARIFF_CHANGE_DATE else "PRE_OCT_19_2026"
    return FLUX_SCHEDULE[key]


def operating_day_for(now=None) -> datetime.date:
    """The 02:00-02:00 Europe/London operating day containing `now`."""
    if now is None:
        local = datetime.datetime.now(LONDON_TZ)
    elif isinstance(now, datetime.datetime):
        if now.tzinfo is None or now.utcoffset() is None:
            local = now.replace(tzinfo=LONDON_TZ)
        else:
            local = now.astimezone(LONDON_TZ)
    else:
        raise TypeError(f"now must be datetime or None, got {type(now).__name__}")
    if local.hour >= DAY_START_HOUR:
        return local.date()
    return local.date() - datetime.timedelta(days=1)


def default_operating_day(now=None):
    """Most recently *completed* operating day (02:00 -> 02:00)."""
    return operating_day_for(now) - datetime.timedelta(days=1)


def window_bounds(day, start_hour, end_hour, tz=None):
    """(start, end) datetimes for an hour window.

    Handles both wrap cases: end_hour 24 means midnight the next day, and an end
    at or before the start means the window crosses midnight.
    """
    tz = tz or datetime.datetime.now().astimezone().tzinfo
    start = datetime.datetime.combine(day, datetime.time(start_hour, 0), tzinfo=tz)
    end_day = day
    if end_hour >= 24:
        end_hour -= 24
        end_day = day + datetime.timedelta(days=1)
    elif end_hour <= start_hour:
        end_day = day + datetime.timedelta(days=1)
    end = datetime.datetime.combine(end_day, datetime.time(end_hour, 0), tzinfo=tz)
    return start, end


def median(values):
    """Median without pulling in statistics for callers that avoid the import."""
    vals = sorted(v for v in values if v is not None and not math.isnan(v))
    if not vals:
        return None
    mid = len(vals) // 2
    if len(vals) % 2:
        return vals[mid]
    return (vals[mid - 1] + vals[mid]) / 2.0

# ---------------------------------------------------------------------------
# Home Assistant publishing primitives.
#
# These lived as near-verbatim copies in luxpower_optimizer.py,
# luxpower_ha_sync.py and generate_solar_charts.py - the MQTT copies differed by
# twelve lines, mostly parameter naming. One implementation, one place to fix.
# Callers pass either shape of config dict; both are accepted so that the two
# existing call sites keep working unchanged.
# ---------------------------------------------------------------------------

INVERTER_SERIAL = "2232005016"
DEVICE_IDENTIFIER = f"luxpower_inverter_{INVERTER_SERIAL}"
DEVICE_NAME = "LuxPower Inverter"
DEVICE_MANUFACTURER = "LuxPowerTek"
DEVICE_MODEL = "Hybrid Solar Inverter"


def ha_endpoint(ha_config):
    """(base_url, token) from either {'HA_URL','HA_TOKEN'} or {'url','token'}."""
    base_url = (ha_config.get("HA_URL") or ha_config.get("url") or "").rstrip("/")
    token = ha_config.get("HA_TOKEN") or ha_config.get("token") or ""
    return base_url, token


def publish_mqtt_sensor(ha_config, object_id, state_val, config_attrs):
    """Publish one sensor to HA over MQTT: discovery config first, then live state."""
    base_url, token = ha_endpoint(ha_config)
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    unique_id = f"{object_id}_{INVERTER_SERIAL}"
    disc_topic = f"homeassistant/sensor/{object_id}/config"
    state_topic = f"homeassistant/sensor/{object_id}/state"

    disc_payload = {
        "topic": disc_topic,
        "payload": json.dumps({
            "name": config_attrs.get("friendly_name", object_id),
            "unique_id": unique_id,
            "state_topic": state_topic,
            "unit_of_measurement": config_attrs.get("unit_of_measurement"),
            "device_class": config_attrs.get("device_class"),
            "state_class": config_attrs.get("state_class"),
            "icon": config_attrs.get("icon"),
            "device": {
                "identifiers": [DEVICE_IDENTIFIER],
                "name": DEVICE_NAME,
                "manufacturer": DEVICE_MANUFACTURER,
                "model": DEVICE_MODEL,
                "serial_number": INVERTER_SERIAL,
            },
        }),
        "retain": True,
    }
    err = _post_mqtt(base_url, headers, disc_payload)
    if err is not None:
        print(f"Warning: Failed MQTT discovery for {object_id}: {err}", file=sys.stderr)
        log_event("WARNING", "mqtt_discovery_failed", object_id=object_id, error=str(err))

    state_payload = {"topic": state_topic, "payload": str(state_val), "retain": True}
    err = _post_mqtt(base_url, headers, state_payload)
    if err is not None:
        print(f"Warning: Failed MQTT state publish for {object_id}: {err}", file=sys.stderr)
        log_event("WARNING", "mqtt_publish_failed", object_id=object_id, error=str(err))


def _post_mqtt(base_url, headers, payload):
    """POST one MQTT publish payload. Returns None on success, else the exception."""
    try:
        req = urllib.request.Request(f"{base_url}/api/services/mqtt/publish",
                                     data=json.dumps(payload).encode(),
                                     headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=10):
            return None
    except Exception as e:
        return e


def update_ha_sensor(ha_config, entity_id, state_val, attributes=None):
    """Set a Home Assistant entity's state and attributes over the REST API.

    Returns True on HTTP 200/201.

    P-56: this used to also re-publish an MQTT discovery config on every call,
    "so a sensor that HA has never seen is created before its state is set". POST
    /api/states/<entity_id> creates the entity on its own, and the extra discovery
    publish made a second, permanently-retained entity set under the device name
    (sensor.luxpower_inverter_luxpower_*) that updated in lockstep with the REST
    one - two live copies of every telemetry sensor. The owner chose the REST set
    as the single source of truth; publish_mqtt_sensor() remains available for a
    caller that genuinely wants a broker-backed entity.
    """
    base_url, token = ha_endpoint(ha_config)
    attrs = attributes or {}

    payload = json.dumps({"state": str(state_val), "attributes": attrs}).encode("utf-8")
    req = urllib.request.Request(f"{base_url}/api/states/{entity_id}", data=payload, method="POST",
                                 headers={"Authorization": f"Bearer {token}",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            return res.status in (200, 201)
    except Exception as e:
        print(f"Failed to update HA entity {entity_id}: {e}", file=sys.stderr)
        log_event("WARNING", "ha_sensor_update_failed", entity_id=entity_id, error=str(e))
        return False


# --------------------------------------------------------------------------
# CSV schema contracts
# --------------------------------------------------------------------------
# Both CSVs this suite writes are append-only, and DictWriter writes using the
# *current* field list. Adding a column to the code therefore does not change a
# header that already exists: the next row goes in with more values than the
# header has, every value past the insertion point reads back under the wrong
# name, and the tail is dropped. That happened to both files.

# Column sets the optimizer history CSV has been written under, in the order they
# were introduced. Row width identifies which one a given row was written with,
# which is the only evidence available - the file has one header, written by the
# first version.
HISTORY_CSV_SCHEMA_VERSIONS = {
    12: ("v1", (
        "timestamp", "execution_pass", "physical_soc", "virtual_soc",
        "solar_forecast_today_kwh", "target_cutoff_soc", "ac_charge_action",
        "exportable_surplus_kwh", "export_target_watts", "arbitrage_viable",
        "estimated_savings_gbp", "status",
    )),
    14: ("v2", (
        "timestamp", "execution_pass", "physical_soc", "virtual_soc",
        "solar_forecast_today_kwh", "target_cutoff_soc", "ac_charge_action",
        "exportable_surplus_kwh", "export_target_watts", "arbitrage_viable",
        "estimated_savings_gbp", "status", "soc_drift_percent", "calibration_event",
    )),
    20: ("v3", (
        "timestamp", "execution_pass", "physical_soc", "virtual_soc",
        "solar_forecast_today_kwh", "target_cutoff_soc", "ac_charge_action",
        "exportable_surplus_kwh", "export_target_watts", "arbitrage_viable",
        "estimated_savings_gbp", "status", "soc_drift_percent", "calibration_event",
        "forecast_parser_version", "anchor_soc", "anchor_source",
        "solar_calibration_factor", "calibration_days", "feasible",
    )),
    21: ("v4", (
        "timestamp", "execution_pass", "physical_soc", "virtual_soc",
        "solar_forecast_today_kwh", "target_cutoff_soc", "ac_charge_action",
        "exportable_surplus_kwh", "export_target_watts", "arbitrage_viable",
        "estimated_savings_gbp", "status", "soc_drift_percent", "calibration_event",
        "forecast_parser_version", "anchor_soc", "anchor_source",
        "solar_calibration_factor", "calibration_days", "feasible",
        "expected_soc_1530",
    )),
}

# Current optimizer history schema. Single source of truth: the writer, the
# readers and the repair tool must all agree, and the Stage 1 gate reads
# forecast_parser_version from this file.
HISTORY_CSV_FIELDS = HISTORY_CSV_SCHEMA_VERSIONS[21][1]


def schema_for_width(width):
    """(version_label, fields) for a row of `width` values, or (None, None)."""
    return HISTORY_CSV_SCHEMA_VERSIONS.get(width, (None, None))


def atomic_write_json(path, obj):
    """Write `obj` to `path` as JSON via a temp file + os.replace, so a crash
    mid-write can never leave a torn/partial JSON artifact behind (TASK-34).

    The temp file lands in the same directory (same filesystem, so the rename
    is atomic) and carries the pid to keep concurrent writers apart.
    """
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    try:
        with open(tmp, "w") as f:
            json.dump(obj, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return path


# --- SQLite store (P-64) ----------------------------------------------------
# The store is the only writer since TASK-54: these helpers write and raise on
# failure, because there is no flat-file copy left to fall back to. The
# implementation and the schema live in luxpower_db / docs/db/schema_v2.sql.

def db_history_rows():
    return _ldb.history_rows()


def db_trial_rows():
    return _ldb.trial_rows()


def db_virtual_state():
    return _ldb.virtual_state()


def db_sync_state():
    return _ldb.sync_state()


def db_heartbeat_state():
    return _ldb.heartbeat_state()


def db_mutes():
    return _ldb.mutes()


def db_mirror_history(record):
    """Mirror one history row; the run identity is (timestamp, execution_pass).

    Raises only when flat-file writes are disabled: while they are on, the CSV
    stays authoritative and a DB problem is a warning.
    """
    return _ldb.write("history", record)


def db_mirror_virtual_state(state):
    return _ldb.write("virtual_state", state)


def db_mirror_trial(row):
    return _ldb.write("trial", row)


def db_mirror_sync_state(state):
    return _ldb.write("sync_state", state)


def db_mirror_heartbeat(state):
    return _ldb.write("heartbeat", state)


def db_mirror_mute(mute):
    return _ldb.write("mute", mute)


def db_mirror_audit(record, raw=None):
    return _ldb.write("audit", record, raw=raw)
