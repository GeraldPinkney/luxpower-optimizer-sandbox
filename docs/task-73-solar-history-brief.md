# TASK-73 / issue #100 — persist solar forecast + yield history

> **State: paused 2026-11-17 before any code was written.** Owner decision: park this and re-sequence
> higher-priority optimiser work first. Nothing in the repo was changed; no branch carries partial
> work; the two target tables are still empty. This document is the implementation brief, kept here
> so it cannot rot in a scratch directory. It is complete enough to hand to an implementer (Hermes or
> `agy`) as-is.
>
> **Owner decisions already taken (do not re-ask):**
> 1. Before 2026-11-09 only per-plane raw curves exist. Backfill per-plane raw + EW-group raw only,
>    and leave `calibrated`/`open-meteo` absent for that window rather than reconstructing a
>    calibration that was never captured.
> 2. Actual yield: `ha_lts` (recorder, hourly, back to 2026-09-21) is the sole source for days older
>    than the 10-day `/api/history` window; `ha_history` is preferred wherever both cover an hour.
> 3. Implementation is delegated to `agy`, with Hermes verifying and landing.
>
> **Verified inputs (measured 2026-11-17, re-measure rather than trust if much time has passed):**
> both tables exist in schema v4 with 0 rows; `forecast_live_shadow_capture` 10 rows from
> 2026-11-09; `forecast_planes_capture` 86 rows / 28 days from 2026-10-21; recorder
> `sensor.luxpower_solar_power` hourly means reproduce `forecast_planes_scores.actual_kwh` for all 27
> scored days with max |diff| 0.008 kWh.

You are implementing one card in the LuxPower optimizer repo. Read this whole brief before
editing. The spec below is complete; where it says "do not", the reason is in the repo's history
and it is not a preference.

## Repo and gate

- Repo: `/opt/data/scripts` (worktree you were given). Package under `src/luxpower/`, tests in
  `tests/`, cron shims in `bin/`, human/ops tools in `tools/`.
- Test interpreter: `/opt/data/venvs/luxpower-tests/bin/python`. Run from the worktree:
  `pytest -q tests`.
- House style: stdlib only (`websockets` is already a dependency). No new packages. Comments
  explain *why*, not what. Wide lines are fine; no line-wrapping for width's sake.
- **The planner golden fixture must stay byte-identical.** Do not run
  `tests/test_planner_golden.py --update`, do not touch `tests/fixtures/planner_golden.json`, and
  do not change anything under `src/luxpower/optimizer.py`. Prove it: `git status` clean for that
  file and `pytest -q tests/test_planner_golden.py` green after your change.

## What exists (measured today, not assumed)

The two target tables exist in `docs/db/schema_v2.sql` (store schema v4) and are **empty**:

```sql
CREATE TABLE IF NOT EXISTS solar_forecast_history (
    forecast_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    generated_at  TEXT NOT NULL,
    operating_day TEXT NOT NULL CHECK (operating_day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    target_ts     TEXT NOT NULL,              -- full UTC stamp: the curve spans 02:00->01:59
    plane_group   TEXT NOT NULL,
    model_source  TEXT NOT NULL,
    model_version TEXT,
    parser_version TEXT,
    curve_kind    TEXT NOT NULL DEFAULT 'calibrated'
                  CHECK (curve_kind IN ('raw', 'calibrated')),
    forecast_kwh  REAL NOT NULL,
    UNIQUE (generated_at, operating_day, target_ts, plane_group, model_source, curve_kind)
);
CREATE TABLE IF NOT EXISTS solar_yield_history (
    timestamp   TEXT NOT NULL,
    sample_source TEXT NOT NULL DEFAULT 'ha_history',
    operating_day TEXT NOT NULL,
    inverter_sn TEXT NOT NULL DEFAULT '2232005016',
    yield_kwh   REAL NOT NULL,
    held_sample_seconds INTEGER DEFAULT 0,
    is_held     INTEGER CHECK (is_held IN (0, 1)),
    data_quality TEXT,
    PRIMARY KEY (timestamp, sample_source)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_yield_day ON solar_yield_history (operating_day, timestamp);
```

Hourly forecast curves currently live only in the phase-2 capture rows, which are readable through
`luxpower.db.phase2_rows('forecast_live_shadow_capture')` and
`luxpower.db.phase2_rows('forecast_planes_capture')`.

`forecast_live_shadow_capture` columns:
`captured_at, operating_day, model_version, forecast_parser_version, code_version,
forecast_group_name, forecast_group_scale, forecast_group_cap_w, forecast_group_entries_json,
v3_calibration_factor, v3_calibration_days, v3_calibration_source, ghi_kwh_m2, k_used, fit_days,
ghi_curve_json, openmeteo_pv_curve_json, forecast_solar_raw_curve_json,
forecast_solar_curve_json, notes`

- The three curve columns are JSON objects keyed by **full UTC ISO timestamps**
  (`{"2026-11-09T02:00:00+00:00": 0.31, ...}`), values in **kWh**. Use the keys as `target_ts`
  unchanged; do not re-bucket them.
- `forecast_group_name` is `EW`; `forecast_group_entries_json` lists the member entry ids.
- `model_version` on this table belongs to the Open-Meteo model (`openmeteo-live-v2`).
- 10 rows exist, `operating_day` 2026-11-09 → 2026-11-18.

`forecast_planes_capture` columns:
`captured_at, operating_day, entry_id, label, azimuth, declination, modules_power, damping_morning,
damping_evening, inverter_size, forecast_kwh, hours, hourly_wh_json`

- `hourly_wh_json` is a JSON object keyed by **local London wall-clock hour numbers as strings**
  (`{"7": 0.0, "8": 24.0, ...}`), values in **Wh**. This is the hour-bucketing hazard: 08:00
  London is 07:00Z under BST and 08:00Z under GMT, so the hour number alone does not identify a
  UTC instant.
- 86 rows, 28 operating days, 2026-10-21 → 2026-11-17, 3 entry ids per day from 2026-10-22
  (`01M33W72VYB0GG6ZG729VB8KQ7` south baseline, `01M5F9K2EB0JZNVT7YCVQAZV0M` and
  `01M5F9K4DDRXFCVGXQK06D3G5B` = the `EW` group), 5 entries on 2026-10-21.

Measured actuals (this is the provenance that makes the yield side provable):
`recorder/statistics_during_period` for `sensor.luxpower_solar_power`, `period="hour"`,
`types=["mean"]`, 1,371 rows back to 2026-09-21. Summing `mean/1000` per operating day reproduces
`forecast_planes_scores.actual_kwh` for all 27 scored days (2026-10-21 → 2026-11-16) with a
maximum absolute difference of **0.008 kWh**. Your implementation must reproduce that.

## Rules you must honour

1. **One operating day.** `luxpower.common.operating_day_for(ts)` is the only 02:00–02:00
   Europe/London rule (P-70). Never re-derive it. Consequence: local hours 00:00 and 01:00 on date
   D belong to operating day D+1's window, so for those two hours you must not copy the capture
   row's `operating_day` — derive it from `target_ts` with `operating_day_for`.
2. **UTC slot enumerations come from `luxpower.forecast_live_shadow.operating_slots(day)`** (24 UTC
   hour-start instants for the London operating day). Do not write a second slot generator.
3. **Reuse `luxpower.forecast_plane_probe.hourly_kwh(samples, start, end)`** for time-weighted
   integration; its docstring already records why UTC samples must be bucketed in local time.
4. **The store write contract is `luxpower.db.write()`/`db.mirror()`: a write that does not land
   raises.** Do not wrap your DB writes in try/except that swallows sqlite errors.
5. Tests are offline: no live DB, no HA, no network. Use the `isolated_state` fixture (it pins
   `LUXPOWER_DB` at a tmp store) and pass injected fetchers.

## Deliverable 1 — `src/luxpower/solar_history.py` (new library module)

Row builders are pure functions (dict in → list of dicts out); persistence is separate so it can
be tested against a tmp store.

```
local_hour_to_utc(day: date, hour: int) -> datetime      # London wall clock -> aware UTC
rows_from_plane_capture(record: dict) -> list[dict]       # solar_forecast_history rows
rows_from_live_shadow(record: dict) -> list[dict]         # solar_forecast_history rows
group_plane_rows(plane_rows, entries, group_name) -> list[dict]   # sum per target_ts -> group raw
forecast_rows_with_derived_day(rows) -> list[dict]        # (re)stamp operating_day from target_ts
yield_rows_from_lts(rows) -> list[dict]                   # statistics rows -> solar_yield_history
fetch_statistics_hourly(env, entity, start, end) -> list[dict]   # HA websocket, injectable in tests
persist_forecast_rows(rows) -> int
persist_yield_rows(rows) -> int
persist_plane_capture(rows, group_name="EW") -> int       # per-plane raw + EW group raw
persist_live_shadow_capture(record) -> int                # raw + calibrated + open-meteo
persist_yield_for_day(day, source="auto", fetch_fn=None) -> int
```

Field mapping, exactly:

- per-plane rows: `generated_at=record["captured_at"]`, `operating_day=operating_day_for(target_ts)`,
  `target_ts=local_hour_to_utc(date.fromisoformat(record["operating_day"]), hour)` in
  `.astimezone(timezone.utc).isoformat()`, `plane_group=record["entry_id"]`,
  `model_source="forecast.solar"`, `model_version=None`, `parser_version=None`,
  `curve_kind="raw"`, `forecast_kwh=wh/1000.0` rounded to 6 dp. Skip hours with no value; keep
  explicit zeros (they are real zero-sun hours).
- group rows: same identity fields but `plane_group=group_name`; for each `target_ts` sum the kWh
  of the member planes that have that key. Do not invent a value for a timestamp no member covers.
- live-shadow rows, all with `operating_day=operating_day_for(target_ts)`,
  `generated_at=record["captured_at"]`, `plane_group=record["forecast_group_name"]`:
  - `forecast_solar_raw_curve_json` → `model_source="forecast.solar"`, `curve_kind="raw"`,
    `parser_version=record["forecast_parser_version"]`, `model_version=None`;
  - `forecast_solar_curve_json` → same but `curve_kind="calibrated"`;
  - `openmeteo_pv_curve_json` → `model_source="open-meteo"`, `curve_kind="raw"`,
    `model_version=record["model_version"]`, `parser_version=None`.
  An empty `{}` curve contributes no rows (it is a missing capture, not a zero forecast).
  Do **not** persist `ghi_curve_json` — GHI is not a PV forecast and #101 does not ask for it.
- `persist_*` use one transaction per call with
  `INSERT INTO ... ON CONFLICT(<unique cols>) DO UPDATE SET forecast_kwh=excluded.forecast_kwh`
  (forecast) and `... DO UPDATE SET yield_kwh=excluded.yield_kwh,
  held_sample_seconds=excluded.held_sample_seconds, data_quality=excluded.data_quality` (yield),
  so a re-run is idempotent and self-healing. Return the number of rows written.
- yield rows: `timestamp` = the UTC hour start of the statistics period;
  `sample_source="ha_lts"`; `operating_day=operating_day_for(timestamp)`;
  `yield_kwh=round(mean_watts/1000.0, 6)`; `held_sample_seconds=3600+` seconds actually covered
  by the period (from `start`/`end` when present, else 3600); `is_held=None` (LTS cannot say
  whether the sample was held); `data_quality="ha_lts"`.
  `source="auto"` means: `ha_history` (via `forecast_plane_probe.hourly_kwh` on
  `common.fetch_history`) for any hour it covers, `ha_lts` for the rest — never both for the same
  `timestamp`, and never double-count a day. `sample_source="ha_history"` rows use
  `data_quality="ha_history"` and `is_held` computed (1 when the hour was covered only by a held
  sample, else 0).

`fetch_statistics_hourly` uses the same websocket handshake as `optimizer._forecast_entries`
(auth → `recorder/statistics_during_period`), returns the raw list of
`{"start","end","mean",...}` dicts, and must take `env` as its first argument so tests inject.
Import `websockets` lazily inside the function so a test run never opens a socket.

## Deliverable 2 — wire the live writers

Call the persist functions from the pipelines where the capture rows are produced, so a normal cron
run fills the tables:

- `src/luxpower/forecast_plane_probe.py`: `capture()` → `persist_plane_capture(rows)` for the rows
  it returns (group `EW`, entries from `load_groups()`); `score_day()` →
  `persist_yield_for_day(day)`.
- `src/luxpower/shadow_forecast.py`: `capture()` → `persist_live_shadow_capture(row)`;
  `score_pending()` → `persist_yield_for_day(day)` for each scored day.

Persisting must respect `dry_run` in both modules: when the caller passes `dry_run=True`, write
nothing to the new tables either.

A store failure now fails the run (rule 4). That is intended: a silent half-fill is the outcome this
card cannot accept. Do not catch it.

## Deliverable 3 — `tools/backfill_solar_history.py` (new cli_tool)

- `--from`, `--to` (default: earliest capture day → yesterday, London), `--apply` (default is a
  dry run), `--db` (default `LUXPOWER_DB`/`logs/luxpower.db`), `--forecast/--yield/--both`
  (default both).
- Forecast backfill: for each day in range, read `forecast_planes_capture` rows (per-plane raw +
  EW group raw) and `forecast_live_shadow_capture` rows (raw/calibrated/open-meteo) from the store
  and persist them.
- Yield backfill: `persist_yield_for_day(day, source="auto")` — `ha_history` where it covers,
  `ha_lts` for everything older than the 10-day history window (that is the owner-approved
  precedence; LTS is the sole source before then).
- **Pre-2026-11-09 has no calibrated or Open-Meteo data and must not fake any.** Only per-plane raw
  and EW-group raw exist before that date; the group scale/calibration was first captured on
  2026-11-08 for day 2026-11-09. Leave those curve kinds absent.
- Print one line per day: day, forecast rows written per (plane_group, curve_kind), yield total,
  and the scored `forecast_planes_scores.actual_kwh` for that day with the difference; flag
  `|diff| > 0.05 kWh` as `RECONCILE_MISMATCH`.
- `--apply` must first take a safe backup of the store next to it
  (`logs/luxpower.db.bak.YYYYMMDDTHHMM` via the sqlite backup API, not a file copy — the store is
  WAL) and refuse to run if the DB is not schema v4.

## Deliverable 4 — tests: `tests/test_solar_history.py`

Offline, `pytest` style like `tests/test_forecast_plane_probe.py`, using `isolated_state`:

1. `local_hour_to_utc` — BST day (2026-10-20, 10 → 09:00Z) and GMT day (2026-11-16, 10 → 10:00Z);
   the DST change day 2026-10-25.
2. Hours 0 and 1 map to the *next* operating day (assert via `operating_day_for`, not a literal
   copied from a neighbouring row).
3. `rows_from_plane_capture` on a synthetic record: Wh→kWh, one row per present hour, zeros kept,
   `cross-check len(rows)`.
4. `rows_from_live_shadow`: three curves → raw + calibrated + open-meteo; UTC keys passed through
   verbatim; `{}` yields no rows; `ghi_curve_json` yields no rows.
5. `group_plane_rows`: sums two planes per timestamp; a timestamp present in only one plane sums
   just that one.
6. Idempotency: `persist_forecast_rows` twice → identical row counts; `persist_yield_rows` twice →
   identical counts.
7. Reader: `latest generated_at wins` — persist two generations for one day and assert the reader
   returns the newer curve only. (Add a reader to `db.py`: `forecast_curve(operating_day,
   plane_group=..., model_source=..., curve_kind=...)` and `yield_day(operating_day)` which
   prefers `ha_history` over `ha_lts` when both exist. Follow the existing `db.py` reader style.)
8. `persist_yield_for_day` on injected statistics rows: daily total equals the sum of the hourly
   means to 1e-6, and hours 00–01 land on the next operating day.
9. `yield_rows_from_lts` sets `is_held=None`, `sample_source="ha_lts"`, and 3,600-second coverage.
10. Reconciliation guard: a synthetic day whose yield total differs from the scored actual by
    >0.05 kWh prints/returns `RECONCILE_MISMATCH` (test the flag, not the print).

## Deliverable 5 — bookkeeping

- Add `tests/repo_boundary_allowlist.json` entries in the same commit for
  `src/luxpower/solar_history.py` (role `library`, owner `optimizer`), `tools/backfill_solar_history.py`
  (role `cli_tool`, owner `optimizer`) and `tests/test_solar_history.py` (role `test`, owner
  `optimizer`), each with a one-line `reason`.
- Do not modify `AGENTS.md`, `docs/db/schema_v2.sql` (the tables already exist), the planner, or any
  cron job definition.

## Definition of done (you must run these and report the real output)

```
/opt/data/venvs/luxpower-tests/bin/python tests/test_repo_boundary.py        # must pass
/opt/data/venvs/luxpower-tests/bin/python tests/test_planner_golden.py       # must pass, fixture unchanged
/opt/data/venvs/luxpower-tests/bin/python -m pytest -q tests/test_solar_history.py
/opt/data/venvs/luxpower-tests/bin/python -m pytest -q tests \
    --ignore=tests/test_repo_boundary.py
```

If a pre-existing suite fails for a reason unrelated to your change, say so explicitly with the
failure name and why; do not "fix" an unrelated test to get a green run, and never edit a test's
expectation to match your output unless the brief says the old expectation was wrong.

Report: files changed, the four command outputs (tail only), how many forecast/yield rows a
dry-run backfill would write per day, and anything in this brief you believe is wrong.
