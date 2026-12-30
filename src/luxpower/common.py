#!/usr/bin/env python3
"""Shared primitives for the LuxPower optimizer suite.

Single source of truth for the pieces the planner
(`optimizer.py`) and the trial harness
(`trial_log.py`) must agree on: Home Assistant access,
time-weighted energy integration, tariff tiers and the operating-day window.
Duplicated copies of these drifted apart once already.

Structured JSONL logging now lives in `luxpower.logging` and Home Assistant
REST/history/MQTT primitives live in `luxpower.ha`; public names are
re-exported here for backward compatibility.
"""

import contextlib
import datetime
import json
import math
import os
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from collections.abc import Mapping
from zoneinfo import ZoneInfo

from luxpower import config as _cfg
from luxpower import db as _ldb
from luxpower import ha as _ha
from luxpower import logging as _lplog

# Backward-compatible re-exports from luxpower.logging
fcntl = _lplog.fcntl
msvcrt = _lplog.msvcrt
LOG_CANONICAL_DIR = _lplog.LOG_CANONICAL_DIR
LOG_FILENAME = _lplog.LOG_FILENAME
LOG_FILE_ENV = _lplog.LOG_FILE_ENV
LOG_LEVEL_ENV = _lplog.LOG_LEVEL_ENV
LOG_MAX_BYTES = _lplog.LOG_MAX_BYTES
LOG_BACKUPS = _lplog.LOG_BACKUPS
LEVELS = _lplog.LEVELS
log_path = _lplog.log_path
log_level = _lplog.log_level
_log_source = _lplog._log_source
_rotate_log = _lplog._rotate_log
_file_lock = _lplog._file_lock
log_event = _lplog.log_event

HA_ENV_FILE = _cfg.DEFAULT_HA_ENV_FILE
DAV_ENV_FILE = _cfg.DEFAULT_DAV_ENV_FILE
REPO_ROOT = _cfg.REPO_ROOT
FORECAST_GROUPS_FILENAME = _cfg.DEFAULT_FORECAST_GROUPS_FILENAME


def code_version(repo_dir=None):
    """Short commit of the code that produced the row (R7: every row names its code)."""
    sha = _cfg.git_sha()
    if sha:
        return sha
    target = repo_dir or REPO_ROOT
    try:
        out = subprocess.run(
            ["git", "-C", target, "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if out.returncode != 0:
            return "unknown"
        return out.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def data_dir():
    """The runtime logs/state directory, resolved per call so LUXPOWER_DATA_DIR wins."""
    return _cfg.data_dir()


def forecast_groups_path():
    """The per-plane forecast groups config, resolved per call."""
    return _cfg.forecast_groups_path()


# Octopus Flux tariffs (p/kWh, inc. VAT, GSP _H Southern England — verified via
# Octopus Energy public API products FLUX-IMPORT-23-02-14 & FLUX-EXPORT-23-02-14).
FLUX_SCHEDULE = {
    "PRE_OCT_19_2026": {
        "import_offpeak_p": 14.608,
        "import_day_p": 24.337,
        "import_peak_p": 34.076,
        "export_offpeak_p": 4.744,
        "export_day_p": 10.078,
        "export_peak_p": 29.005,
    },
    "POST_OCT_19_2026": {
        "import_offpeak_p": 16.088,
        "import_day_p": 26.645,
        "import_peak_p": 37.203,
        "export_offpeak_p": 4.696,
        "export_day_p": 11.060,
        "export_peak_p": 30.164,
    },
}
TARIFF_CHANGE_DATE = datetime.date(2026, 10, 19)

LONDON_TZ = ZoneInfo("Europe/London")
DAY_START_HOUR = 2  # operating day D runs 02:00 D -> 02:00 D+1
PEAK_WINDOW = (16, 19)  # evening export window
OFFPEAK_WINDOW = (2, 5)  # morning grid-charge window
DEFAULT_SAFETY_FLOOR_PERCENT = 20.0

MAX_SAMPLE_GAP_S = 900  # longer constant stretches are flagged as held-by-assumption

# Forecast parser version stamped on every history and trial row (P-57).
# Single source of truth: the planner writes this stamp and the Stage 1 exit gate
# reads it, so both must come from here. The gate hardcoded "2" while the planner
# had moved on to v3, which meant no row could ever satisfy it. Version 3 is the
# EW-plane-group forecast (P-46); v1/v2 rows came from the double-counting parser
# and are neither calibration nor gate data.
FORECAST_PARSER_VERSION = 3

# Trial grading version stamped on every trial_log row (#121 / schema v7, #123 / schema v8).
# v1: pre-v7 legacy rows; v2: arbitrage-only grading (#57/#58/#59/#67/#85);
# v3: Option A full operating-day bill-delta cash metric with 6-band Octopus Flux rates (#123).
GRADING_VERSION = 3


def is_current_forecast_parser(value) -> bool:
    """True when *value* is the stamp the current planner writes ("3" or "3.0")."""
    text = str(value if value is not None else "").strip()
    return text in (str(FORECAST_PARSER_VERSION), f"{FORECAST_PARSER_VERSION}.0")


def is_current_grading_version(value) -> bool:
    """True when *value* is the current trial grading ruleset stamp ("3" or "3.0")."""
    text = str(value if value is not None else "").strip()
    return text in (str(GRADING_VERSION), f"{GRADING_VERSION}.0")


LUX_ENV_FILE = _cfg.DEFAULT_LUX_ENV_FILE


class CredentialError(RuntimeError):
    """A required credential is missing. The message names keys, never values."""


def _read_env_file(path):
    values = {}
    with open(path, encoding="utf-8") as f:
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
    """Read HA_URL / HA_TOKEN from the env file (delegated to `luxpower.ha`)."""
    return _ha.load_ha_env(path=path, module_value=HA_ENV_FILE)


def publish_nextcloud_file(
    remote_rel_path,
    content,
    content_type="text/html; charset=utf-8",
    dav_env_file=None,
) -> bool:
    """PUT *content* to Nextcloud WebDAV at *remote_rel_path*. Returns True on HTTP 2xx."""
    resolved_dav = _cfg.dav_env_file(module_value=DAV_ENV_FILE) if dav_env_file is None else dav_env_file
    dav_env = {}
    if resolved_dav and os.path.exists(resolved_dav):
        with open(resolved_dav, encoding="utf-8") as f:
            for line in f:
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    dav_env[k.strip()] = v.strip().strip("\"'\t ")

    user = dav_env.get("NEXTCLOUD_USER")
    pw = dav_env.get("NEXTCLOUD_APP_PASSWORD")
    base = dav_env.get("NEXTCLOUD_WEBDAV_URL")
    if not (user and pw and base):
        return False
    raw_parts = remote_rel_path.lstrip("/").split("/")
    if not remote_rel_path.strip() or any(part in ("", ".", "..") or "\\" in part for part in raw_parts):
        log_event("ERROR", "nextcloud_publish_invalid_path", target=remote_rel_path)
        return False
    encoded_parts = [urllib.parse.quote(part, safe="") for part in raw_parts]
    rel_path = "/".join(encoded_parts)
    remote_url = f"{base.rstrip('/')}/{rel_path}"
    payload = content.encode("utf-8") if isinstance(content, str) else content
    try:
        password_mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        password_mgr.add_password(None, remote_url, user, pw)
        handler = urllib.request.HTTPBasicAuthHandler(password_mgr)
        opener = urllib.request.build_opener(handler)
        req = urllib.request.Request(  # noqa: S310  # http/https URL from config or fixed endpoint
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
    except Exception as e:  # noqa: BLE001  # boundary fallback/logging
        print(f"Warning: Nextcloud WebDAV auto-upload failed ({e})", file=sys.stderr)
        log_event("ERROR", "nextcloud_publish_failed", target=rel_path, error=str(e))
    return False


# Backward-compatible re-exports from luxpower.ha
INVERTER_SERIAL = _ha.INVERTER_SERIAL
DEVICE_IDENTIFIER = _ha.DEVICE_IDENTIFIER
DEVICE_NAME = _ha.DEVICE_NAME
DEVICE_MANUFACTURER = _ha.DEVICE_MANUFACTURER
DEVICE_MODEL = _ha.DEVICE_MODEL
ha_endpoint = _ha.ha_endpoint
ha_get = _ha.ha_get
fetch_history = _ha.fetch_history
_post_mqtt = _ha._post_mqtt
publish_mqtt_sensor = _ha.publish_mqtt_sensor
update_ha_sensor = _ha.update_ha_sensor


def _to_utc(dt: datetime.datetime) -> datetime.datetime:
    """Convert aware datetimes to UTC so PEP 495 ZoneInfo comparisons/subtractions use true instants."""
    if dt.tzinfo is not None and dt.utcoffset() is not None:
        return dt.astimezone(datetime.UTC)
    return dt


def integrate_kwh(samples, start, end):
    """Zero-order-hold integrate a W sensor clipped to [start, end) -> (kWh, held_seconds).

    The HA recorder only stores a row when a state *changes*, so a long gap means
    the value held constant, not that data is missing. The last known value at or
    before `start` is carried forward from `start` without integrating pre-`start`
    time, and intervals extending past `end` are clipped at `end`. Any uncovered
    head gap (`first_ts > start`) longer than `MAX_SAMPLE_GAP_S` is reported in
    `held_seconds` alongside long held stretches inside the window.
    """
    start_k = _to_utc(start)
    end_k = _to_utc(end)
    window_s = (end_k - start_k).total_seconds()
    if window_s <= 0:
        return 0.0, 0.0
    if not samples:
        return 0.0, round(window_s, 1)

    norm = [(_to_utc(ts), val) for ts, val in samples]
    if all(ts >= end_k for ts, _ in norm):
        return 0.0, round(window_s, 1)

    total_wh = 0.0
    held_s = 0.0

    first_ts = norm[0][0]
    if first_ts > start_k:
        head_gap = (first_ts - start_k).total_seconds()
        if head_gap > MAX_SAMPLE_GAP_S:
            held_s += head_gap

    prev = None
    for ts, val in norm:
        if prev is not None:
            lo = max(prev[0], start_k)
            hi = min(ts, end_k)
            if hi > lo:
                dt = (hi - lo).total_seconds()
                if dt > MAX_SAMPLE_GAP_S:
                    held_s += dt
                total_wh += prev[1] * dt / 3600.0
        prev = (ts, val)
    if prev is not None:
        lo = max(prev[0], start_k)
        if end_k > lo:
            tail = (end_k - lo).total_seconds()
            if tail > MAX_SAMPLE_GAP_S:
                held_s += tail
            total_wh += prev[1] * tail / 3600.0
    return round(total_wh / 1000.0, 3), round(held_s, 1)


def value_at(samples, when, max_age=None):
    """Last value at or before `when` (None if nothing precedes it or age exceeds `max_age`)."""
    when_k = _to_utc(when)
    hit_ts = None
    hit_val = None
    for ts, val in samples:
        ts_k = _to_utc(ts)
        if ts_k <= when_k:
            hit_ts = ts_k
            hit_val = val
        else:
            break
    if hit_ts is None:
        return None
    if max_age is not None and (when_k - hit_ts) > max_age:
        return None
    return hit_val


def min_value_between(samples, start, end):
    start_k = _to_utc(start)
    end_k = _to_utc(end)
    vals = [v for ts, v in samples if start_k <= _to_utc(ts) <= end_k]
    return min(vals) if vals else None


def local_hour(ts_iso):
    """Hour-of-day in the timestamp's own offset (Forecast.Solar stamps local)."""
    return datetime.datetime.fromisoformat(ts_iso).hour


def local_date(ts_iso):
    return datetime.datetime.fromisoformat(ts_iso).date()


def tariff_for(day):
    key = "POST_OCT_19_2026" if day >= TARIFF_CHANGE_DATE else "PRE_OCT_19_2026"
    return FLUX_SCHEDULE[key]


def flux_rates_for_hour(hour: int, tariffs: Mapping[str, float]) -> tuple[float, float]:
    """Return `(import_rate_p, export_rate_p)` for local hour `0..23` under Octopus Flux."""
    h = hour % 24
    if OFFPEAK_WINDOW[0] <= h < OFFPEAK_WINDOW[1]:
        return float(tariffs["import_offpeak_p"]), float(tariffs["export_offpeak_p"])
    if PEAK_WINDOW[0] <= h < PEAK_WINDOW[1]:
        return float(tariffs["import_peak_p"]), float(tariffs["export_peak_p"])
    return float(tariffs["import_day_p"]), float(tariffs["export_day_p"])


def compute_operating_day_bill_delta(
    day: datetime.date,
    tariffs: Mapping[str, float],
    *,
    solar_hist,
    cons_hist,
    imp_hist,
    exp_hist,
    tz=None,
) -> tuple[float | None, float | None, float | None]:
    """Option A full operating-day cash metric (`02:00 D -> 02:00 D+1`, #123).

    Computes hourly grid bills across the true UTC span of operating day `day`
    (23h on spring-forward, 24h normal, 25h on fall-back) using each hour's
    local Europe/London Octopus Flux band:
      - `actual_bill_gbp`: observed `grid_import * imp_rate - grid_export * exp_rate`
      - `baseline_bill_gbp`: "no-battery / solar-only" counterfactual where each
        hour imports `max(0, load - solar)` and exports `max(0, solar - load)`
      - `bill_delta_gbp`: `baseline_bill_gbp - actual_bill_gbp` (positive = savings)

    Missing energy series return `None` rather than treating offline sensors as 0 kWh.
    """
    local_tz = tz or LONDON_TZ
    day_start, day_end = window_bounds(day, DAY_START_HOUR, DAY_START_HOUR + 24, tz=local_tz)
    have_actual = bool(imp_hist) and bool(exp_hist)
    have_baseline = bool(solar_hist) and bool(cons_hist)

    actual_p = 0.0
    baseline_p = 0.0
    cur_utc = day_start.astimezone(datetime.UTC)
    end_utc = day_end.astimezone(datetime.UTC)
    step = datetime.timedelta(hours=1)
    while cur_utc < end_utc:
        nxt_utc = min(cur_utc + step, end_utc)
        local_hour_val = cur_utc.astimezone(local_tz).hour
        imp_rate_p, exp_rate_p = flux_rates_for_hour(local_hour_val, tariffs)
        if have_actual:
            imp_kwh, _ = integrate_kwh(imp_hist, cur_utc, nxt_utc)
            exp_kwh, _ = integrate_kwh(exp_hist, cur_utc, nxt_utc)
            actual_p += imp_kwh * imp_rate_p - exp_kwh * exp_rate_p
        if have_baseline:
            sol_kwh, _ = integrate_kwh(solar_hist, cur_utc, nxt_utc)
            load_kwh, _ = integrate_kwh(cons_hist, cur_utc, nxt_utc)
            base_imp_kwh = max(0.0, load_kwh - sol_kwh)
            base_exp_kwh = max(0.0, sol_kwh - load_kwh)
            baseline_p += base_imp_kwh * imp_rate_p - base_exp_kwh * exp_rate_p
        cur_utc = nxt_utc

    actual_gbp = round(actual_p / 100.0, 2) if have_actual else None
    baseline_gbp = round(baseline_p / 100.0, 2) if have_baseline else None
    delta_gbp = round((baseline_p - actual_p) / 100.0, 2) if (have_actual and have_baseline) else None
    return actual_gbp, baseline_gbp, delta_gbp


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
    """(start, end) datetimes for an hour window (default Europe/London).

    Handles both wrap cases: end_hour 24 means midnight the next day, and an end
    at or before the start means the window crosses midnight.
    """
    tz = tz or LONDON_TZ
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


# --------------------------------------------------------------------------
# CSV schema contracts
# --------------------------------------------------------------------------
# Both CSVs this suite writes are append-only, and DictWriter writes using the
# *current* field list. Adding a column to the code therefore does not change a
# header that already exists: the next row goes in with more values than the
# header has, every value past the insertion point reads back under the wrong
# name, and the tail is dropped. That happened to both files.

HISTORY_CSV_SCHEMA_VERSIONS = {
    12: (
        "v1",
        (
            "timestamp",
            "execution_pass",
            "physical_soc",
            "virtual_soc",
            "solar_forecast_today_kwh",
            "target_cutoff_soc",
            "ac_charge_action",
            "exportable_surplus_kwh",
            "export_target_watts",
            "arbitrage_viable",
            "estimated_savings_gbp",
            "status",
        ),
    ),
    14: (
        "v2",
        (
            "timestamp",
            "execution_pass",
            "physical_soc",
            "virtual_soc",
            "solar_forecast_today_kwh",
            "target_cutoff_soc",
            "ac_charge_action",
            "exportable_surplus_kwh",
            "export_target_watts",
            "arbitrage_viable",
            "estimated_savings_gbp",
            "status",
            "soc_drift_percent",
            "calibration_event",
        ),
    ),
    20: (
        "v3",
        (
            "timestamp",
            "execution_pass",
            "physical_soc",
            "virtual_soc",
            "solar_forecast_today_kwh",
            "target_cutoff_soc",
            "ac_charge_action",
            "exportable_surplus_kwh",
            "export_target_watts",
            "arbitrage_viable",
            "estimated_savings_gbp",
            "status",
            "soc_drift_percent",
            "calibration_event",
            "forecast_parser_version",
            "anchor_soc",
            "anchor_source",
            "solar_calibration_factor",
            "calibration_days",
            "feasible",
        ),
    ),
    21: (
        "v4",
        (
            "timestamp",
            "execution_pass",
            "physical_soc",
            "virtual_soc",
            "solar_forecast_today_kwh",
            "target_cutoff_soc",
            "ac_charge_action",
            "exportable_surplus_kwh",
            "export_target_watts",
            "arbitrage_viable",
            "estimated_savings_gbp",
            "status",
            "soc_drift_percent",
            "calibration_event",
            "forecast_parser_version",
            "anchor_soc",
            "anchor_source",
            "solar_calibration_factor",
            "calibration_days",
            "feasible",
            "expected_soc_1530",
        ),
    ),
}

HISTORY_CSV_FIELDS = HISTORY_CSV_SCHEMA_VERSIONS[21][1]


def schema_for_width(width):
    """(version_label, fields) for a row of `width` values, or (None, None)."""
    return HISTORY_CSV_SCHEMA_VERSIONS.get(width, (None, None))


def atomic_write_json(path, obj):
    """Write `obj` to `path` as JSON via a temp file + os.replace, so a crash
    mid-write can never leave a torn/partial JSON artifact behind (TASK-34).

    The temp file lands in the same directory (same filesystem, so the rename
    is atomic) with a unique name to keep concurrent threads/processes apart.
    """
    abs_path = os.path.abspath(path)
    directory = os.path.dirname(abs_path)
    os.makedirs(directory, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=directory,
            prefix=f".{os.path.basename(abs_path)}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp = f.name
            json.dump(obj, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        if tmp is not None:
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


def db_history_table_rows():
    return _ldb.history_table_rows()


def db_trial_rows():
    return _ldb.trial_rows()


def db_trial_grading_rows():
    return _ldb.trial_grading_rows()


def db_trial_table_rows():
    return _ldb.trial_table_rows()


def db_virtual_state():
    return _ldb.virtual_state()


def db_sync_state():
    return _ldb.sync_state()


def db_heartbeat_state():
    return _ldb.heartbeat_state()


def db_mutes():
    return _ldb.mutes()


def db_mirror_history(record):
    """Mirror one history row; the run identity is (timestamp, execution_pass)."""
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


__all__ = [
    "DAV_ENV_FILE",
    "DAY_START_HOUR",
    "DEFAULT_SAFETY_FLOOR_PERCENT",
    "DEVICE_IDENTIFIER",
    "DEVICE_MANUFACTURER",
    "DEVICE_MODEL",
    "DEVICE_NAME",
    "FLUX_SCHEDULE",
    "FORECAST_GROUPS_FILENAME",
    "FORECAST_PARSER_VERSION",
    "GRADING_VERSION",
    "HA_ENV_FILE",
    "HISTORY_CSV_FIELDS",
    "HISTORY_CSV_SCHEMA_VERSIONS",
    "INVERTER_SERIAL",
    "LEVELS",
    "LOG_BACKUPS",
    "LOG_CANONICAL_DIR",
    "LOG_FILENAME",
    "LOG_FILE_ENV",
    "LOG_LEVEL_ENV",
    "LOG_MAX_BYTES",
    "LONDON_TZ",
    "LUX_ENV_FILE",
    "MAX_SAMPLE_GAP_S",
    "OFFPEAK_WINDOW",
    "PEAK_WINDOW",
    "REPO_ROOT",
    "TARIFF_CHANGE_DATE",
    "CredentialError",
    "atomic_write_json",
    "code_version",
    "data_dir",
    "db_heartbeat_state",
    "db_history_rows",
    "db_history_table_rows",
    "db_mirror_audit",
    "db_mirror_heartbeat",
    "db_mirror_history",
    "db_mirror_mute",
    "db_mirror_sync_state",
    "db_mirror_trial",
    "db_mirror_virtual_state",
    "db_mutes",
    "db_sync_state",
    "db_trial_grading_rows",
    "db_trial_rows",
    "db_trial_table_rows",
    "db_virtual_state",
    "default_operating_day",
    "fetch_history",
    "forecast_groups_path",
    "ha_endpoint",
    "ha_get",
    "integrate_kwh",
    "is_current_forecast_parser",
    "is_current_grading_version",
    "load_ha_env",
    "load_portal_env",
    "local_date",
    "local_hour",
    "log_event",
    "log_level",
    "log_path",
    "median",
    "min_value_between",
    "operating_day_for",
    "publish_mqtt_sensor",
    "publish_nextcloud_file",
    "schema_for_width",
    "tariff_for",
    "time",
    "update_ha_sensor",
    "urllib",
    "value_at",
    "window_bounds",
]
