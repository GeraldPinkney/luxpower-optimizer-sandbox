# 0002 — Fail-Closed East/West Forecast Group Fallback

- **Status:** Accepted
- **Date:** 2026-11-18
- **Related Issue / PR:** #29 (captures P-46 / P-65)

## Context

Home Assistant holds multiple `forecast_solar` config entries covering the same roof:
both the tuned East/West (`EW`) split-plane entries and a legacy single-plane south
baseline entry. Earlier parser versions summed every returned `forecast_solar` entry
whenever `logs/forecast_plane_groups.json` was missing, unreadable, or omitted the
`EW` group — double-counting the roof and over-forecasting solar yield by >2× on
measured days (P-46).

Because `logs/forecast_plane_groups.json` is gitignored runtime configuration, a fresh
worktree, misconfigured mount, or corrupt JSON edit would silently re-trigger that
fail-open over-forecasting defect.

## Decision

1. Forecast parser v3 (`FORECAST_PARSER_VERSION = 3`) sums **only** the entries in
   the configured `EW` plane group, multiplies by `forecast_scale`, and caps each hour
   at `cap_w`.
2. When `logs/forecast_plane_groups.json` is missing, unreadable, or lacks a valid
   `EW` entry list, `optimizer.load_forecast_group()` warns on `stderr` and narrows to
   the in-code `FORECAST_FALLBACK_GROUP` (`EW` entry IDs only, conservative
   `forecast_scale = 1.0`, physical `cap_w = 3600 W`) and stamps
   `group_source: "code_fallback"` in the forecast detail (P-65).
3. If even the in-code fallback entry list is empty or unusable,
   `planner.resolve_forecast_fallback_group()` raises `ForecastGroupConfigError` so
   the job fails loud instead of summing all entries.

## Consequences

- **Positive:** Eliminates silent all-entries double-counting on missing/corrupt
  config; deliberately under-forecasts at `1.0` rather than duplicating a fitted
  calibration multiplier in code where it could diverge silently.
- **Negative / Trade-offs:** A fresh checkout or container without a mounted
  `forecast_plane_groups.json` plans at `EW × 1.0` rather than the deployed fit, so
  its outputs are not directly comparable with a configured deployment run. Entry IDs
  in `FORECAST_FALLBACK_GROUP` must be updated if the Home Assistant `forecast_solar`
  config entries are ever recreated.
- **Rollback / Reversal:** Update `FORECAST_FALLBACK_GROUP` in
  `src/luxpower/planner.py` (with matching unit test updates in
  `tests/test_forecast_group_filter.py`). Never revert to summing all entries.

## Alternatives Considered

- **Fail-open summing all entries:** Rejected — caused >2× solar over-forecasts (P-46)
  and unsafe morning charge under-sizing.
- **Mirroring the fitted scale factor (`1.25`) in code:** Rejected — creates a hidden
  second copy of a tuned runtime parameter that can silently drift from
  `forecast_plane_groups.json`.
- **Hard-failing immediately when `forecast_plane_groups.json` is absent:** Rejected —
  a conservative `EW × 1.0` fallback keeps morning planning operational with an
  explicit stderr warning and detail stamp while failing loud only if no EW entries
  exist at all.
