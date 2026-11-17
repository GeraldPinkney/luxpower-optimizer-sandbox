#!/usr/bin/env python3
"""Persistent hourly solar forecast curves and measured PV yield history (TASK-73 / #100).

Row builders are pure functions (dict in -> list[dict] out); store writes delegate to
luxpower.db.write() so any store failure raises loudly instead of half-filling.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import math

from luxpower import common as lpc
from luxpower import db as ldb
from luxpower import forecast_live_shadow as live_shadow
from luxpower import forecast_plane_probe as probe
from luxpower import optimizer as opt

SOLAR_POWER_ENTITY = probe.SOLAR_POWER_ENTITY
_ORIG_FETCH_HISTORY = lpc.fetch_history
_BATCH_CLUSTER_SECONDS = 300


def _parse_utc(raw) -> dt.datetime | None:
    """Parse an ISO timestamp or epoch seconds/milliseconds into aware UTC datetime."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        if not math.isfinite(raw):
            return None
        seconds = raw / 1000.0 if abs(raw) > 1e11 else float(raw)
        return dt.datetime.fromtimestamp(seconds, tz=dt.timezone.utc)
    if isinstance(raw, dt.datetime):
        return (raw if raw.tzinfo is not None else raw.replace(tzinfo=dt.timezone.utc)).astimezone(dt.timezone.utc)
    text = str(raw).strip()
    if not text:
        return None
    try:
        num = float(text)
        if math.isfinite(num):
            seconds = num / 1000.0 if abs(num) > 1e11 else num
            return dt.datetime.fromtimestamp(seconds, tz=dt.timezone.utc)
    except ValueError:
        pass
    parsed = ldb.parse_ts(text)
    return parsed.astimezone(dt.timezone.utc) if parsed is not None else None


def _require_utc(raw, field: str) -> dt.datetime:
    ts = _parse_utc(raw)
    if ts is None:
        raise ValueError(f"invalid {field} timestamp: {raw!r}")
    return ts


def local_hour_to_utc(day: dt.date, hour: int) -> dt.datetime:
    """Convert a Europe/London wall-clock (day, hour) to an aware UTC datetime."""
    if isinstance(day, str):
        day = dt.date.fromisoformat(day)
    h = int(hour)
    if not 0 <= h <= 23:
        raise ValueError(f"hour out of range 0..23: {hour!r}")
    local = dt.datetime.combine(day, dt.time(h, 0), tzinfo=lpc.LONDON_TZ)
    return local.astimezone(dt.timezone.utc)


def rows_from_plane_capture(record: dict) -> list[dict]:
    """Expand one forecast_planes_capture row into raw solar_forecast_history rows."""
    generated_at = record["captured_at"]
    day = dt.date.fromisoformat(record["operating_day"])
    raw_hourly = record.get("hourly_wh_json")
    if isinstance(raw_hourly, dict):
        hourly = raw_hourly
    else:
        hourly = json.loads(raw_hourly or "{}")
    if not isinstance(hourly, dict):
        raise ValueError("hourly_wh_json must decode to a JSON object")

    rows = []
    for hour_key, wh_val in sorted(hourly.items(), key=lambda kv: int(kv[0])):
        if wh_val is None or (isinstance(wh_val, str) and not wh_val.strip()):
            continue
        wh = float(wh_val)
        if not math.isfinite(wh):
            raise ValueError(f"non-finite Wh value at hour {hour_key!r}: {wh_val!r}")
        target_dt = local_hour_to_utc(day, int(hour_key))
        rows.append({
            "generated_at": generated_at,
            "operating_day": lpc.operating_day_for(target_dt).isoformat(),
            "target_ts": target_dt.astimezone(dt.timezone.utc).isoformat(),
            "plane_group": record["entry_id"],
            "model_source": "forecast.solar",
            "model_version": None,
            "parser_version": None,
            "curve_kind": "raw",
            "forecast_kwh": round(wh / 1000.0, 6),
        })
    return rows


def rows_from_live_shadow(record: dict) -> list[dict]:
    """Expand one forecast_live_shadow_capture row into solar_forecast_history rows.

    Persists Forecast.Solar raw, Forecast.Solar calibrated, and Open-Meteo PV curves.
    Never persists ghi_curve_json (GHI irradiance is not a PV forecast).
    """
    generated_at = record["captured_at"]
    plane_group = record["forecast_group_name"]
    raw_pv = record.get("forecast_parser_version")
    parser_ver = None if raw_pv in (None, "") else str(raw_pv)
    raw_mv = record.get("model_version")
    model_ver = None if raw_mv in (None, "") else str(raw_mv)

    specs = (
        ("forecast_solar_raw_curve_json", "forecast.solar", "raw", None, parser_ver),
        ("forecast_solar_curve_json", "forecast.solar", "calibrated", None, parser_ver),
        ("openmeteo_pv_curve_json", "open-meteo", "raw", model_ver, None),
    )
    rows = []
    for field, model_source, curve_kind, m_ver, p_ver in specs:
        raw_curve = record.get(field)
        if raw_curve in (None, "", {}):
            continue
        curve = raw_curve if isinstance(raw_curve, dict) else json.loads(raw_curve)
        if not isinstance(curve, dict):
            raise ValueError(f"{field} must decode to a JSON object")
        if not curve:
            continue
        for ts_key, kwh_val in sorted(curve.items()):
            if kwh_val is None or (isinstance(kwh_val, str) and not kwh_val.strip()):
                continue
            kwh = float(kwh_val)
            if not math.isfinite(kwh):
                raise ValueError(f"non-finite kWh value in {field} at {ts_key!r}: {kwh_val!r}")
            ts_dt = _require_utc(ts_key, "target_ts")
            rows.append({
                "generated_at": generated_at,
                "operating_day": lpc.operating_day_for(ts_dt).isoformat(),
                "target_ts": ts_key,
                "plane_group": plane_group,
                "model_source": model_source,
                "model_version": m_ver,
                "parser_version": p_ver,
                "curve_kind": curve_kind,
                "forecast_kwh": round(kwh, 6),
            })
    return rows


def group_plane_rows(plane_rows: list[dict], entries, group_name: str) -> list[dict]:
    """Sum member per-plane raw rows per target_ts into a group raw curve.

    Capture runs stamp each entry separately so timestamps within one run can differ by
    a few seconds; clustering nearby generated_at stamps keeps one consistent
    generated_at per capture batch while leaving distinct runs separate.
    """
    entry_set = set(entries or ())
    if not entry_set:
        return []
    matching = [r for r in plane_rows if r.get("plane_group") in entry_set]
    if not matching:
        return []

    matching_sorted = sorted(
        matching,
        key=lambda r: (_parse_utc(r["generated_at"]) or dt.datetime.min.replace(tzinfo=dt.timezone.utc),
                       r["generated_at"]),
    )
    clusters: list[list[dict]] = []
    anchor_dt: dt.datetime | None = None
    for row in matching_sorted:
        gen_dt = _parse_utc(row["generated_at"])
        if not clusters or gen_dt is None or anchor_dt is None or (gen_dt - anchor_dt).total_seconds() > _BATCH_CLUSTER_SECONDS:
            clusters.append([row])
            anchor_dt = gen_dt
        else:
            clusters[-1].append(row)

    grouped = []
    for batch in clusters:
        batch_generated_at = max(
            (r["generated_at"] for r in batch),
            key=lambda g: (_parse_utc(g) or dt.datetime.min.replace(tzinfo=dt.timezone.utc), g),
        )
        # Keep only the latest row per (member_plane, target_ts) inside the batch.
        per_member_ts: dict[tuple[str, str], dict] = {}
        for row in batch:
            key = (row["plane_group"], row["target_ts"])
            prev = per_member_ts.get(key)
            if prev is None or (_parse_utc(row["generated_at"]) or dt.datetime.min.replace(tzinfo=dt.timezone.utc)) >= (
                _parse_utc(prev["generated_at"]) or dt.datetime.min.replace(tzinfo=dt.timezone.utc)
            ):
                per_member_ts[key] = row

        sums: dict[str, float] = {}
        sample_row: dict[str, dict] = {}
        for (_member, target_ts), row in per_member_ts.items():
            sums[target_ts] = sums.get(target_ts, 0.0) + float(row["forecast_kwh"])
            sample_row.setdefault(target_ts, row)

        for target_ts in sorted(sums):
            ts_dt = _require_utc(target_ts, "target_ts")
            tmpl = sample_row[target_ts]
            grouped.append({
                "generated_at": batch_generated_at,
                "operating_day": lpc.operating_day_for(ts_dt).isoformat(),
                "target_ts": target_ts,
                "plane_group": group_name,
                "model_source": tmpl.get("model_source", "forecast.solar"),
                "model_version": tmpl.get("model_version"),
                "parser_version": tmpl.get("parser_version"),
                "curve_kind": tmpl.get("curve_kind", "raw"),
                "forecast_kwh": round(sums[target_ts], 6),
            })
    return grouped


def forecast_rows_with_derived_day(rows: list[dict]) -> list[dict]:
    """Return copies of forecast rows with operating_day derived from target_ts."""
    out = []
    for row in rows:
        ts_dt = _require_utc(row["target_ts"], "target_ts")
        out.append(dict(row, operating_day=lpc.operating_day_for(ts_dt).isoformat()))
    return out


def yield_rows_from_lts(rows: list[dict]) -> list[dict]:
    """Convert HA recorder/statistics_during_period hourly rows to solar_yield_history dicts."""
    out = []
    for row in rows or ():
        start_dt = _require_utc(row.get("start"), "start")
        mean = row.get("mean")
        if mean is None or (isinstance(mean, str) and not mean.strip()):
            continue
        mean_watts = float(mean)
        if not math.isfinite(mean_watts):
            raise ValueError(f"non-finite statistics mean at {row.get('start')!r}: {mean!r}")
        end_dt = _parse_utc(row.get("end")) if row.get("end") is not None else None
        coverage_s = int(round((end_dt - start_dt).total_seconds())) if end_dt is not None else 3600
        out.append({
            "timestamp": start_dt.astimezone(dt.timezone.utc).isoformat(),
            "sample_source": "ha_lts",
            "operating_day": lpc.operating_day_for(start_dt).isoformat(),
            "inverter_sn": lpc.INVERTER_SERIAL,
            "yield_kwh": round(mean_watts / 1000.0, 6),
            "held_sample_seconds": coverage_s,
            "is_held": None,
            "data_quality": "ha_lts",
        })
    return out


async def _fetch_statistics_hourly_async(env: dict, entity: str, start: dt.datetime,
                                         end: dt.datetime, timeout: float = 30.0) -> list[dict]:
    import websockets

    ws_url = (
        env["HA_URL"].replace("http://", "ws://").replace("https://", "wss://").rstrip("/")
        + "/api/websocket"
    )
    async with websockets.connect(ws_url) as ws:
        await ws.recv()
        await ws.send(json.dumps({"type": "auth", "access_token": env["HA_TOKEN"]}))
        auth_res = json.loads(await ws.recv())
        if auth_res.get("type") != "auth_ok":
            raise RuntimeError("WebSocket Auth Failed")

        msg_id = 1
        await ws.send(json.dumps({
            "id": msg_id,
            "type": "recorder/statistics_during_period",
            "start_time": start.astimezone(dt.timezone.utc).isoformat(),
            "end_time": end.astimezone(dt.timezone.utc).isoformat(),
            "statistic_ids": [entity],
            "period": "hour",
            "types": ["mean"],
        }))
        while True:
            res = json.loads(await ws.recv())
            if res.get("id") == msg_id:
                if not res.get("success", True):
                    raise RuntimeError(f"HA statistics query failed: {res.get('error')}")
                result = res.get("result") or {}
                return list(result.get(entity) or [])


def fetch_statistics_hourly(env: dict, entity: str, start: dt.datetime, end: dt.datetime,
                            timeout: float = 30.0) -> list[dict]:
    """Fetch hourly LTS mean rows from Home Assistant via WebSocket (injectable in tests)."""
    if not env or not env.get("HA_URL") or not env.get("HA_TOKEN"):
        raise RuntimeError("HA_URL/HA_TOKEN not configured; cannot fetch statistics")

    async def _run():
        return await asyncio.wait_for(
            _fetch_statistics_hourly_async(env, entity, start, end, timeout=timeout),
            timeout=timeout,
        )

    return asyncio.run(_run())


def persist_forecast_rows(rows: list[dict], path: str | None = None) -> int:
    """Persist forecast rows in one store transaction; raises on failure."""
    rows = list(rows or ())
    if not rows:
        return 0
    ldb.write("solar_forecast", rows, path=path)
    return len(rows)


def persist_yield_rows(rows: list[dict], path: str | None = None) -> int:
    """Persist yield rows in one store transaction; raises on failure."""
    rows = list(rows or ())
    if not rows:
        return 0
    ldb.write("solar_yield", rows, path=path)
    return len(rows)


def _resolve_group_entries(group_name: str) -> list[str]:
    groups = probe.load_groups()
    if group_name in groups:
        return list(groups[group_name].get("entries") or [])
    if group_name == opt.FORECAST_GROUP_NAME:
        return list(opt.FORECAST_FALLBACK_GROUP[1].get("entries") or [])
    return []


def persist_plane_capture(rows: list[dict], group_name: str = "EW",
                          entries=None, path: str | None = None) -> int:
    """Persist per-plane raw curves plus the summed group raw curve."""
    rows = list(rows or ())
    if not rows:
        return 0
    plane_rows: list[dict] = []
    for record in rows:
        plane_rows.extend(rows_from_plane_capture(record))
    group_entries = _resolve_group_entries(group_name) if entries is None else list(entries)
    group_rows = group_plane_rows(plane_rows, group_entries, group_name) if group_entries else []
    return persist_forecast_rows(plane_rows + group_rows, path=path)


def persist_live_shadow_capture(record: dict, path: str | None = None) -> int:
    """Persist raw, calibrated, and open-meteo curves from one live shadow capture row."""
    if not record:
        return 0
    return persist_forecast_rows(rows_from_live_shadow(record), path=path)


def _history_slot_stats(samples, slots: list[dt.datetime], start: dt.datetime,
                        end: dt.datetime, now_utc: dt.datetime) -> tuple[dict, dict, dict]:
    """Compute per-slot coverage, held seconds, and UTC-hour energy for DST disambiguation."""
    covered = {slot: 0.0 for slot in slots}
    held = {slot: 0.0 for slot in slots}
    slot_energy = {slot: 0.0 for slot in slots}
    eff_end = min(end, now_utc)
    pts = sorted(
        (_require_utc(ts, "sample_ts"), float(val))
        for ts, val in samples
        if val is not None
    )
    if not pts or eff_end <= start:
        return covered, held, slot_energy

    def _record_interval(t0: dt.datetime, t1: dt.datetime, watts: float) -> None:
        span = (t1 - t0).total_seconds()
        lo = max(t0, start)
        hi = min(t1, eff_end)
        if hi <= lo:
            return
        is_long_hold = span > lpc.MAX_SAMPLE_GAP_S
        for slot in slots:
            slot_end = slot + dt.timedelta(hours=1)
            seg_lo = max(lo, slot)
            seg_hi = min(hi, slot_end)
            if seg_hi > seg_lo:
                sec = (seg_hi - seg_lo).total_seconds()
                covered[slot] += sec
                if is_long_hold:
                    held[slot] += sec
                slot_energy[slot] += watts / 1000.0 * (sec / 3600.0)

    for i in range(len(pts) - 1):
        _record_interval(pts[i][0], pts[i + 1][0], pts[i][1])
    _record_interval(pts[-1][0], eff_end, pts[-1][1])
    return covered, held, slot_energy


def _rows_from_history_samples(samples, slots: list[dt.datetime],
                               start: dt.datetime, end: dt.datetime) -> dict[str, dict]:
    """Integrate HA state-change samples per London hour via forecast_plane_probe.hourly_kwh."""
    if not samples:
        return {}
    by_hour = probe.hourly_kwh(samples, start, end, tz=lpc.LONDON_TZ)
    if not by_hour:
        return {}
    now_utc = dt.datetime.now(dt.timezone.utc)
    covered, held, slot_energy = _history_slot_stats(samples, slots, start, end, now_utc)
    is_25h_dst = len(slots) == 25

    out: dict[str, dict] = {}
    for slot in slots:
        cov_s = covered[slot]
        if cov_s <= 0:
            continue
        local_h = slot.astimezone(lpc.LONDON_TZ).hour
        if local_h not in by_hour:
            continue
        # Autumn DST fallback repeats 01:00 local; split the two UTC hours individually
        # so the combined 2-hour bucket in by_hour[1] is never duplicated.
        kwh = slot_energy[slot] if (is_25h_dst and local_h == 1) else by_hour[local_h]
        held_s = int(round(held[slot]))
        is_held = 1 if held[slot] >= cov_s - 1e-6 else 0
        ts_iso = slot.astimezone(dt.timezone.utc).isoformat()
        out[ts_iso] = {
            "timestamp": ts_iso,
            "sample_source": "ha_history",
            "operating_day": lpc.operating_day_for(slot).isoformat(),
            "inverter_sn": lpc.INVERTER_SERIAL,
            "yield_kwh": round(float(kwh), 6),
            "held_sample_seconds": held_s,
            "is_held": is_held,
            "data_quality": "ha_history",
        }
    return out


def yield_rows_for_day(day: dt.date, source: str = "auto", fetch_fn=None, *,
                       history_fn=None, env: dict | None = None, samples=None) -> list[dict]:
    """Build hourly solar_yield_history rows for `day` without writing to the store."""
    if source not in ("auto", "ha_history", "ha_lts"):
        raise ValueError(f"invalid yield source: {source!r}")

    slots = live_shadow.operating_slots(day)
    slot_stamps = [s.astimezone(dt.timezone.utc).isoformat() for s in slots]
    slot_set = set(slot_stamps)
    start = slots[0]
    end = slots[-1] + dt.timedelta(hours=1)

    has_injected = (
        samples is not None
        or history_fn is not None
        or fetch_fn is not None
        or lpc.fetch_history is not _ORIG_FETCH_HISTORY
    )
    resolved_env = env if env is not None else ({} if has_injected else lpc.load_ha_env())
    has_ha = bool(resolved_env.get("HA_URL") and resolved_env.get("HA_TOKEN"))

    by_ts: dict[str, dict] = {}
    if source in ("auto", "ha_history"):
        if samples is not None:
            ha_samples = list(samples)
        elif history_fn is not None:
            ha_samples = history_fn(resolved_env, SOLAR_POWER_ENTITY, start, end)
        elif lpc.fetch_history is not _ORIG_FETCH_HISTORY or has_ha:
            ha_samples = lpc.fetch_history(resolved_env, SOLAR_POWER_ENTITY, start, end)
        elif source == "auto" and fetch_fn is not None:
            ha_samples = []
        else:
            raise RuntimeError("HA_URL/HA_TOKEN not configured; cannot fetch solar history")
        by_ts = _rows_from_history_samples(ha_samples, slots, start, end)

    missing_slots = [ts for ts in slot_stamps if ts not in by_ts]
    if source == "ha_lts" or (source == "auto" and missing_slots):
        stats_fn = fetch_fn or fetch_statistics_hourly
        raw_stats = stats_fn(resolved_env, SOLAR_POWER_ENTITY, start, end)
        for row in yield_rows_from_lts(raw_stats):
            ts = row["timestamp"]
            if ts in slot_set and ts not in by_ts:
                by_ts[ts] = row

    return [by_ts[ts] for ts in slot_stamps if ts in by_ts]


def persist_yield_for_day(day: dt.date, source: str = "auto", fetch_fn=None, *,
                          history_fn=None, env: dict | None = None,
                          samples=None, path: str | None = None) -> int:
    """Resolve and persist hourly PV yield for `day` (`ha_history` preferred over `ha_lts`)."""
    rows = yield_rows_for_day(
        day,
        source=source,
        fetch_fn=fetch_fn,
        history_fn=history_fn,
        env=env,
        samples=samples,
    )
    return persist_yield_rows(rows, path=path)
