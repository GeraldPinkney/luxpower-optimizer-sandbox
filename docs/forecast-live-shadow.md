# P-60: live Open-Meteo forecast shadow

This is a **read-only comparison**, not a planner change. The daily 09:00
`luxpower_shadow_forecast.py` job continues its existing work and then captures
a live Open-Meteo forecast and the incumbent Forecast.Solar v3 curve for the
next operating day, 02:00–02:00 Europe/London. It scores a captured day only
after that window has closed. The optimizer, parser version and inverter
settings are unchanged, and these `SHADOW` records are not Stage 1 trial rows.

## Method

- Open-Meteo's live forecast API supplies hourly shortwave radiation; it is
  independent of the Home Assistant Open-Meteo integration. Coordinates come
  from `HOME_LAT`/`HOME_LON`, or the HA core location if those are unset. Its
  timestamps label the **end** of the preceding hour and are shifted to the slot
  start.
- The candidate productivity factor is the median of actual PV kWh divided by
  forecast radiation kWh/m² for the last ten **prior valid** operating days.
  Fewer than five valid days means warm-up and no candidate prediction. Only
  rows bearing the current model version are eligible, duplicate days are
  excluded, and the captured curve is not refitted after the day is observed.
- Candidate hourly energy is radiation × factor, limited by the current live
  Forecast.Solar plane-group AC cap. A missing/invalid cap is an error, not an
  assumed inverter capacity.
- Forecast.Solar uses the current live EW group configuration and the deployed
  v3 parser, including its scale and cap, then the planner's current trial-log
  calibration factor. The raw curve and the factor are also retained separately.
  Missing hourly values default to zero as in the planner; an entirely missing
  group or forecast is an error, not a fallback to all entries. On UK clock
  change days the legacy local-hour parser cannot represent both repeated hours,
  so that incumbent curve is unavailable rather than guessed.
- Actuals come from Home Assistant's `sensor.luxpower_solar_power` history.
  Recorder rows occur on changes, so a valid value is held until the next change;
  an explicit unknown or unavailable event stops the hold until recovery. A valid
  training day needs complete hourly coverage and nontrivial radiation and PV
  energy. The maximum hold is recorded: a long constant value by itself cannot
  prove whether a source was genuinely stable or silently frozen, so inspect
  source health before trusting evidence or promoting a model. Invalid days do
  not train the factor or enter the paired summary.
- The daily report compares absolute daily-energy error and hourly power MAE on
  up to seven days for which *both* frozen forecasts and complete actuals are
  available. A single GHI multiplier does not represent east/west plane geometry;
  hourly MAE is a diagnostic of that limitation as well as weather error. Check
  for PV curtailment and source health before interpreting any miss. Scores can
  differ from the older retrospective Open-Meteo results in the P-41 report;
  those are not evidence of live forecast performance.

Records are append-only in the store of record: `forecast_live_shadow_capture`
and `forecast_live_shadow_score` in `logs/luxpower.db`. Rows carry the
parser/model version and code revision. The capture stores the actual hourly
curves and fit used, not just totals. No existing shadow or trial row is
rewritten, and no CSV is written or read (TASK-54/55).

## Operational checks and decision

Run `bin/shadow_forecast.py --no-write` from a worktree, or from
`/opt/data/scripts` if you intend the live store reads, to check live access
without appending records. Inspect the two tables and the 09:00 shadow job
report for warm-up, missing data and paired days. An API or configuration failure
emits `LIVE SHADOW FAILED` rather than substituting a forecast; it does not mark
the existing shadow job as failed.

Collect 7–10 **paired candidate days after warm-up** before considering a switch;
this takes more than 7–10 calendar days from startup. Assess daily bias, absolute
error, worst misses and hourly timing on the same days. Any planner switch needs
separate review and approval, an intentional parser-version bump and golden
fixture review. P-57 remains a separate task; its gate compatibility must be
resolved before any parser switch. If the new comparison needs to be stopped,
revert its integration without pausing the shared 09:00 job's existing shadow
monitoring.
