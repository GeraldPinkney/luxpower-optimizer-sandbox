# store_sample — controlled, representative data for the store suites

The P-64 store tests (`test_db_mirror`, `test_db_read_switch`,
`test_migrate_csv_to_sqlite`, `test_phase2_forecast_store`) used to seed themselves from
the live tree (`LUXPOWER_LIVE`, default `/opt/data/scripts`). That made the case count a
function of production data, made a clean checkout skip everything, and left the A/B
comparison racing the cron that writes those same files. They now run against this
fixture: same real shapes, fixed content, no live tree needed.

## Provenance

Derived on 12 Nov 2026 from the deployment tree at `/opt/data/scripts` (Gerald's own
inverter, SN 2232005016). No credentials are in here; every file is CSV or JSON state.

| file | how it was taken |
| --- | --- |
| `logs/luxpower_optimizer_history.csv` | all 38 live rows verbatim, plus 2 constructed rows (below) |
| `logs/luxpower_optimizer_trial.csv` | all 5 live rows verbatim, plus 2 constructed rows (below) |
| `logs/luxpower_write_audit.log` | all 18 live lines verbatim, unmodified |
| `.virtual_battery_state.json`, `.luxpower_sync_state.json`, `.luxpower_heartbeat_state.json`, `.luxpower_alert_mute.json` | verbatim from the live tree |
| `logs/forecast_planes_capture.csv`, `logs/forecast_planes_scores.csv` | header + newest 8 and 12 rows (the full files are 68 and 191 rows; only volume was dropped) |
| `logs/forecast_alt_scores.csv`, `forecast_live_shadow_capture.csv`, `forecast_live_shadow_score.csv`, `luxpower_shadow_capture.csv`, `luxpower_shadow_score.csv` | whole files, verbatim |

Everything else about the rows is untouched: column order, blank-vs-zero, the JSON
payload columns, the CRLF line endings, the `utf-8-sig` BOM on the phase-2 files.

## The four constructed rows, and why

The live files did not contain every shape the code distinguishes, so the sample would
have been "realistic" and still blind to the paths that matter:

| row | shape it adds | what it exercises |
| --- | --- | --- |
| history `2026-10-19T01:00:47` PASS_1 | `forecast_parser_version=3`, `feasible=False`, `status=INFEASIBLE_FORECAST_DRY_RUN` | the infeasible fail-safe path under the current parser; the live history has no v3 row at all |
| history `2026-10-19T14:30:52` PASS_2 | v3, `soc_drift_percent=13.0`, `calibration_event=True`, `status=CALIBRATED_DRY_RUN_SUCCESS` | the evening calibration event and the drift column under v3 |
| trial `2026-10-18` | `data_quality=MEASURED`, `floor_breach=True`, `forecast_ok=False`, populated `export_err_pct` | a genuine floor breach and a forecast miss being reported as such |
| trial `2026-10-19` | `data_quality=FAULTED`, `soc_liveness=FROZEN`, W000 comms-fault note | the P-39 quarantine: `stage1_gate` must exclude it, not score it |

Consequences worth knowing: `write_audit` must keep **exactly one** row whose
`extra_json` contains `changed` (an assertion counts it), and `optimizer_history` must
keep a repeated `(operating_day, execution_pass)` pair (an assertion requires one), so
the audit lines and the duplicate pass rows are load-bearing.

## What it is for

- Parity is exact: `import_all` + `parity` over this directory returns zero problems and
  zero missing keys (13 sources: 6 phase-1, 7 phase-2 tables).
- The csv-vs-sqlite A/B runs over the same rows on both sides, with no cron writing
  underneath it.
- The v2→v3 upgrade, the drifted-header refusal, the foreign-key/CHECK constraints and
  the importer's "reported, never silently dropped" behaviour all get real input.

## Rules

- Do not edit a row to make a test pass. Find out whether the test or the code is wrong.
- A new shape needs a new row **and** a line in the table above saying what it pins.
- Regenerating from live is a manual act (there is no generator script on purpose: it
  would need its own boundary classification and a live tree to run). If the schema
  changes, re-derive with the same selection: all phase-1 rows, newest N of the two large
  phase-2 files, whole small files, then re-add the constructed rows above.
