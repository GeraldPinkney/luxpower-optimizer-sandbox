# Delegated Code Review (agy) — Commit 4cda51e

### Code Review: Commit `4cda51e`

#### P1 (Bug / Data-Corruption)

- **`src/luxpower/post_analysis.py:159-160` & `src/luxpower/post_analysis.py:180-181`** — **Violates "Fail loud, never fabricate" by defaulting missing expectations/measurements to `0.0` or `expected_soc`.**
  - **What is wrong**:
    1. Lines 159–160: `expected_solar = tl.fnum(p1, "solar_forecast_today_kwh", 0.0)` and `expected_soc = tl.fnum(p1, "expected_soc_1530", 0.0)`. When `p1` is missing (`None`) or `expected_soc_1530` is `NULL` (pre-v4 history rows), this fabricates a `0.0` kWh solar forecast and `0.0%` expected SoC instead of `None` (contrast with `trial_log.py:316-317`, which leaves them `None`).
    2. Lines 180–181: `if actual_soc is None: actual_soc = expected_soc`. When HA has no SoC sample at or before 15:30, setting `actual_soc = expected_soc` fabricates a `0.0` pt SoC delta (`delta_soc_pct = 0.0`), disguising a sensor/history outage as a perfect 15:30 prediction.
  - **Concrete fix**: Pass `default=None` to `tl.fnum(p1, ...)` for `expected_solar` and `expected_soc` (and `expected_gbp = None` when neither `p1` nor `p2` has `estimated_savings_gbp`), and remove the `if actual_soc is None: actual_soc = expected_soc` fallback so `compute_metrics` naturally yields `delta_soc_pct = None`.

- **`src/luxpower/charts.py:345` & `src/luxpower/charts.py:459`** — **`live_data` fallback in `load_comparison_history` stamps today's live HA series onto yesterday's operating day.**
  - **What is wrong**: `today_str = (today or lpc.default_operating_day()).isoformat()`. `lpc.default_operating_day()` returns `operating_day_for(now) - 1 day` (the most recently *completed* operating day, i.e. yesterday). When `generate_html_dashboard` calls `load_comparison_history(live_data=data)` without `today=`, `live_data` (which `fetch_data()` queried from `00:00 UTC` *today*) is written into *yesterday's* bucket whenever yesterday lacks rows in `solar_yield_history` or `solar_forecast_history`.
  - **Concrete fix**: Default `today` in `load_comparison_history` to `lpc.operating_day_for()` (the current operating day) instead of `lpc.default_operating_day()`.

- **`src/luxpower/post_analysis.py:137-145`** — **DST transition bug in `day_end`, `solar_end`, and `offpeak_end` window bounds.**
  - **What is wrong**: Adding `datetime.timedelta(days=1)` to a `ZoneInfo("Europe/London")` aware datetime in Python performs wall-clock arithmetic in the *original* offset without re-evaluating the timezone fold/offset unless converted or combined. Across a spring-forward (23h day) or autumn-back (25h day) boundary, `day_start + datetime.timedelta(days=1)` and `solar_start + datetime.timedelta(days=1)` produce the wrong UTC instant when `.astimezone(timezone.utc)` is called inside `fetch_history`.
  - **Concrete fix**: Construct end boundaries using `datetime.datetime.combine(day + datetime.timedelta(days=1), datetime.time(...), tzinfo=local_tz)` or `lpc.window_bounds(...)`.

- **`src/luxpower/optimizer.py:311-312`** — **Recency window in `get_historical_load_profile` slices `vals[:recent_days]` instead of filtering by calendar date (`day_offset <= recent_days`).**
  - **What is wrong**: `per_hour[h]` only appends when `len(in_window) >= 2`. If any of the last 7 days had sparse/missing HA history for hour `h`, `vals[:recent_days]` pulls older days (from `day_offset > 7`) into the "recent 7 days" median.
  - **Concrete fix**: Track `recent_vals` explicitly when `day_offset <= recent_days` and `baseline_vals` across all `1..days`, then take `lpc.median(recent_vals)` and `lpc.median(baseline_vals)`.

---

#### P2 (Robustness / Edge-Case)

- **`src/luxpower/charts.py:303-316` & `src/luxpower/charts.py:332-340`** — **Autumn DST fold overwrites/Verification of `+=` across 25-hour day vs 24-element hourly array in `load_comparison_history`.**
  - **What is wrong**:
    1. On the autumn DST fallback day, `01:00 BST` and `01:00 GMT` both map to `_local_hour_for_ts(ts) == 1`, so `entry["actual"][1] += val` sums two hours of energy into one hourly slot (and on spring-forward, hour 1 stays `0.0` even if `has_actual` is True, skewing `ew_mae_w`/`om_mae_w` if it occurred in `6..20`).
    2. For `data_quality` (lines 339–340): `if qual in ("FAULTED", "HELD"): entry["data_quality"] = qual`. Because `best_y` is iterated in arbitrary order, a later `"HELD"` row can overwrite an earlier `"FAULTED"` status on the same day.
  - **Concrete fix**: Give `"FAULTED"` strict precedence over `"HELD"` (e.g., only set `"HELD"` if `entry["data_quality"] != "FAULTED"`).

- **`src/luxpower/post_analysis.py:280-283`** — **`_render_gbp_svg` clamps negative `expected_gbp` / `realized_gbp` bars below the bottom axis.**
  - **What is wrong**: `mid_y = top + plot_h * 0.65` (so `bottom - mid_y = 0.35 * plot_h`), while `scale = (plot_h * 0.55) / max_val`. When `real_v` is negative and its magnitude is the day's `max_val`, `rh = 0.55 * plot_h`, so a bar starting at `ry = mid_y` extends `0.20 * plot_h` *past* `bottom` (`195`), colliding with the x-axis date and `FAULTED`/ratio labels at `bottom + 18` and `bottom + 34`.
  - **Concrete fix**: Either set `scale = (plot_h * 0.33) / max_val` when any value is negative (or center `mid_y = top + plot_h * 0.5` with `scale = (plot_h * 0.44) / max_val` as in `_render_delta_svg`).

- **`src/luxpower/post_analysis.py:459`** — **`render_performance_page` does not convert aware non-London `now` datetimes to `LONDON_TZ`.**
  - **What is wrong**: Line 459 uses `now_dt = now if now.tzinfo else now.replace(tzinfo=lpc.LONDON_TZ)` instead of `now.astimezone(lpc.LONDON_TZ)` (unlike `compute_rolling_24h_usage` at line 369). Passing a UTC-aware `now` stamps the header in UTC rather than `Europe/London`.
  - **Concrete fix**: Change line 459 to `now_dt = now.astimezone(lpc.LONDON_TZ) if now.tzinfo else now.replace(tzinfo=lpc.LONDON_TZ)`.

- **`src/luxpower/db.py:1181-1187` & `src/luxpower/db.py:1190-1195`** — **`upsert_post_analysis` bypasses schema version checks and auto-creates tables outside `migrate`.**
  - **What is wrong**: `db.py`'s design contract (lines 19–20) states: *"The mirror never creates the database. A missing or unmigrated DB is a deployment state, not a licence to write a half-schema."* `upsert_post_analysis` calls `connect(db_path)` and `_ensure_post_analysis_table(con)` directly without checking `schema_version(con) >= MIN_SCHEMA_VERSION` (whereas `post_analysis_rows` goes through `_query`, which checks `MIN_SCHEMA_VERSION`, and the DDL already lives in `docs/db/schema_v4.sql:44-60`).
  - **Concrete fix**: Check `schema_version(con)` in `upsert_post_analysis` (or route `post_analysis` through `_MIRRORS`/`ldb.write`) and rely on `ensure_schema` / `schema_v4.sql` rather than ad-hoc runtime `CREATE TABLE IF NOT EXISTS` on every read and write.

- **`src/luxpower/optimizer.py:941`** — **`run_optimization` does not pass `now` or `LONDON_TZ` to `get_historical_load_profile`.**
  - **What is wrong**: `run_optimization` resolves `now = _resolve_run_now(now)` on line 931, but calls `get_historical_load_profile(ha_env)` with `now=None, tz=None` on line 941, falling back to `datetime.datetime.now(datetime.timezone.utc)` and host-local timezone (`datetime.datetime.now().astimezone().tzinfo`) instead of the injected `now` and `lpc.LONDON_TZ`.
  - **Concrete fix**: Pass `now=now, tz=lpc.LONDON_TZ` on line 941 (and default `local_tz = tz or lpc.LONDON_TZ` at `src/luxpower/optimizer.py:284`).

---

#### P3 (Style / Maintainability / Repo Hygiene)

- **`src/luxpower/post_analysis.py:147-157`** — **Duplicate expectation-selection logic from `trial_log.py`.**
  - **What is wrong**: Lines 147–157 re-implement `tl.read_expectations(day)` line-for-line (calling private helpers `tl._parse_row_timestamp_utc` and `tl._select_pass_row`).
  - **Concrete fix**: Factor `read_expectations(day, db_path=None)` in `trial_log.py` to accept an optional `db_path` (or `rows`) and call it from `post_analysis.evaluate_day`.

- **`src/luxpower/charts.py:242`** — **Duplicate `ZoneInfo("Europe/London")` constant.**
  - **What is wrong**: Defines `_LONDON_TZ = ZoneInfo("Europe/London")` even though `from luxpower import common as lpc` is already imported and provides `lpc.LONDON_TZ`.
  - **Concrete fix**: Use `lpc.LONDON_TZ` directly.

- **`tests/repo_boundary_allowlist.json:193` & `tests/repo_boundary_allowlist.json:520-527`** — **Stale reason and inconsistent metadata in boundary allowlist.**
  - **What is wrong**:
    1. Line 193 describes `src/luxpower/post_analysis.py` as `"TASK-5 post-pass analysis metrics, CSV writer and HA performance sensor publisher"`, though CSV writing was removed in favour of SQLite `post_analysis`.
    2. Lines 520–527 classify `tests/test_post_analysis.py` and `tests/test_task76_load_profile.py` with `"owner": "luxpower"` and no `"reason"`, whereas every other test in the file uses `"owner": "optimizer"` with a `"reason"`.
  - **Concrete fix**: Update the `post_analysis.py` reason to mention SQLite/kiosk publishing instead of CSV writer, and align `owner` (`"optimizer"`) and `reason` on the two new test entries.

- **Non-wrapped wide lines (>120 chars)**:
  - [src/luxpower/post_analysis.py](https://github.com/GeraldPinkney/luxpower-optimizer/blob/4cda51e/src/luxpower/post_analysis.py#L287) (153 chars)
  - [src/luxpower/post_analysis.py](https://github.com/GeraldPinkney/luxpower-optimizer/blob/4cda51e/src/luxpower/post_analysis.py#L290) (140 chars)
  - [src/luxpower/post_analysis.py](https://github.com/GeraldPinkney/luxpower-optimizer/blob/4cda51e/src/luxpower/post_analysis.py#L302) (132 chars)
  - [src/luxpower/post_analysis.py](https://github.com/GeraldPinkney/luxpower-optimizer/blob/4cda51e/src/luxpower/post_analysis.py#L349) (133 chars)
  - [src/luxpower/post_analysis.py](https://github.com/GeraldPinkney/luxpower-optimizer/blob/4cda51e/src/luxpower/post_analysis.py#L352) (129 chars)
  - [src/luxpower/post_analysis.py](https://github.com/GeraldPinkney/luxpower-optimizer/blob/4cda51e/src/luxpower/post_analysis.py#L438) (155 chars)
  - [src/luxpower/post_analysis.py](https://github.com/GeraldPinkney/luxpower-optimizer/blob/4cda51e/src/luxpower/post_analysis.py#L441) (141 chars)
  - [src/luxpower/charts.py](https://github.com/GeraldPinkney/luxpower-optimizer/blob/4cda51e/src/luxpower/charts.py#L76) (148 chars)
  - [src/luxpower/charts.py](https://github.com/GeraldPinkney/luxpower-optimizer/blob/4cda51e/src/luxpower/charts.py#L97) (148 chars)
  - [src/luxpower/charts.py](https://github.com/GeraldPinkney/luxpower-optimizer/blob/4cda51e/src/luxpower/charts.py#L118) (138 chars)
  - [src/luxpower/charts.py](https://github.com/GeraldPinkney/luxpower-optimizer/blob/4cda51e/src/luxpower/charts.py#L215) (128 chars)
  - [src/luxpower/charts.py](https://github.com/GeraldPinkney/luxpower-optimizer/blob/4cda51e/src/luxpower/charts.py#L219) (124 chars)
  - [tests/test_task76_load_profile.py](https://github.com/GeraldPinkney/luxpower-optimizer/blob/4cda51e/tests/test_task76_load_profile.py#L51) (128 chars)
  - **Concrete fix**: Wrap these lines to ≤100–120 characters.

---

#### Verification & Boundary Summary
- **Rounding & units**: `delta_solar_kwh`, `delta_load_kwh`, `expected_load_kwh`, and `rolling_24h` kWh buckets round to 3 dp; `delta_soc_pct` rounds to 1 dp; `expected_gbp` and `realized_gbp` round to 2 dp; `realization_ratio` rounds to 4 dp and is `None` when `expected_gbp <= 0` or `data_quality == "FAULTED"`.
- **Boundary & secret hygiene**: No hardcoded credentials or live inverter/HA/Nextcloud writes in tests (`test_post_analysis.py` and `test_task76_load_profile.py` mock `fetch_history`, `update_ha_sensor`, and `charts.main`, and use `tmp_path` SQLite DBs).
- **Not verified**: Runtime execution of `pytest` (command execution is disabled in this read-only review environment: `fork/exec /opt/data/.local/bin/agy: operation not permitted`).

