# Test conversion history (TASK-37 to TASK-44)

Historical record: how each legacy standalone suite became a pytest case
between TASK-37 and TASK-44, and the real leaks the conversion exposed. It
describes work that is finished, not current practice - `README.md` holds the
gate, `AGENTS.md` the contract. Kept because the reasoning behind each split
still explains why the suites are shaped as they are.

The close-out numbers below (392 passed / 1 failed, both trees byte-identical)
record a one-off comparison, not a routine: run the suite in a worktree, never in
the deployment checkout that cron executes.

Converted so far: `test_ha_sync_guard`, `test_portal_credentials`,
`test_ha_primitives` (TASK-39) and the watchdog + heartbeat family (TASK-40) -
`test_luxpower_watch`, `test_faulted_quarantine`, and `test_trial_heartbeat` split
three ways by concern: core alert lifecycle and `main()` persistence,
`test_trial_heartbeat_passes` for the operating-day `pass_missing` state machine, and
`test_trial_heartbeat_fault` for the derived known-fault window. These run as
ordinary pytest cases; the shared scenario harness is `tests/heartbeat_harness.py`,
because each case owns its tmp tree instead of inheriting the state the previous
case wrote.

Optimizer core (TASK-41): `test_luxpower_optimizer` (the twelve numbered blocks, with
cases 3 and 4 marked `live` because they exercise the real pipeline - `-m "not live"`
runs the rest offline), `test_luxpower_optimizer_trial_log`, `test_history_csv_schema`,
`test_stage1_gate_parser`, and `test_planner_golden`, whose seven scenarios are now
seven cases against an untouched fixture (`python3 tests/test_planner_golden.py
--update` still re-captures it, manually). Converting the optimizer suite also
stopped it writing real backups into `/opt/data/scripts/backups` - `BACKUP_DIR` is
sandboxed to `tmp_path` now, which is where the 250-odd accumulated files came from.

The store family (TASK-42): `test_db_mirror` and `test_phase2_forecast_store`
(the migration suite went with its tool in TASK-60). These used to seed
themselves from the live tree, so on a clean checkout they skipped and their case count
depended on production data. They now run against `tests/fixtures/store_sample` - a
frozen, reviewed slice of real artifacts plus four deliberately constructed rows (see
that directory's README for provenance and for which rows are load-bearing). One case
keeps a live view: `test_the_live_tree_still_imports_cleanly` is marked `liveseed`, reads
`LUXPOWER_LIVE` read-only, skips when there is no deployment tree, and is deselected by
`-m "not live and not liveseed"`.

The forecast family (TASK-43): `test_forecast_plane_probe` and
`test_forecast_daily_review` were already written as test functions and only needed
`tmp_path` and their runners removed. `test_shadow_forecast`,
`test_forecast_group_filter` and `test_luxpower_optimizer_forecast` were `check()`
runners and are now ordinary cases. `test_forecast_live_shadow` was one 483-line
unittest module covering three concerns, and is split accordingly:
`test_forecast_live_shadow_capture` (the operating window, the incumbent curve, the
Open-Meteo request, the measured actuals), `..._fit` (which days may train the candidate
and the curve it produces) and `..._score` (pairing both forecasts to one measured curve,
the comparison summary, the idempotent run). Two things in that family were not doing
what they claimed: `test_luxpower_optimizer_forecast` put `/opt/data/scripts` on
`sys.path`, so in a worktree it verified the deployment module rather than the checkout,
and the group-filter check labelled "the live group config resolves" re-read the runner's
own temp config, so it would have passed with the deployed config missing. The first now
imports from the checkout; the second is a `liveseed` case that reads the deployment file
by path and skips without one.

The board and platform family (TASK-44): `test_repo_boundary`, `test_atomic_write_json` and
`test_p64_catchup`. The board's own suites (`test_kanban`, `test_board_render`) left with the
board in TASK-59. Three things changed beyond the mechanics:

- **The board of record is no longer in this repo.** `board/` was a stale copy (62 cards
  against 78) and `test_board_render` was asserting that a stale copy was
  self-consistent. The board then left entirely in TASK-59: it is its own repository,
  `GeraldPinkney/scripts-board` (archived 17 Nov 2026 — the board is now GitHub Project #4
  `OptimusPrime`), and this repo no longer carries the renderer or its tests.
- **`test_p64_catchup` no longer writes to the live tree.** It used to append a byte to
  the live `logs/luxpower_optimizer_trial.csv`, bump its mtime and rewrite the live
  baseline, restoring in a `finally` — a crash there left the live trial CSV modified.
  The frozen-file cases now run on a tmp root with its own `logs/` and baseline, and the
  parity cases run on the `store_sample` fixture. The healthy-store verdict stays a
  `liveseed` monitor and is expected to be red while P-62 keeps the jobs paused.
- **`test_repo_boundary` has tests of its own.** It is still a gate script (`check()` and
  `main()` unchanged, the shim and manual runs still call it), but each error class is
  now pinned by a case on a synthetic repo. Writing them found that the `JOB_DRIFT`
  branch is unreachable: a file whose job runs it is reachable, so it never reaches the
  classification loop.

## The conversion scaffolding is gone (TASK-37 close-out)

`tests/test_legacy_shim.py`, the `LEGACY_SUITES` list, `collect_ignore`, the `CONVERTED`
registry and the autouse `isolated_state_paths` redirect have all been deleted.

What replaced the redirect is an **opt-in** fixture, `isolated_state`, and six files
declare that they need it with `pytestmark = pytest.mark.usefixtures("isolated_state")`:
`test_luxpower_watch`, `test_db_mirror`, `test_luxpower_optimizer_trial_log`,
`test_trial_heartbeat`, `test_forecast_daily_review` and `test_luxpower_optimizer`. The
dependency is now visible per file instead of global.

That distinction is the whole point of the close-out. Deleting the autouse fixture and
running in a worktree still passed - and running in the **deployment** tree failed 15
cases, because the production code resolves these paths at call time from the repo root:
a real `.luxpower_alert_mute.json`, a real store, real logs. The redirect had been hiding that ambient dependency, not
preventing a write. Two smaller leaks surfaced the same way:
`test_ha_sync_guard.test_stdout_contract` calls `run_cli()`, which takes no state path and
resolves `sync.STATE_FILE` at call time, so it wrote `.luxpower_sync_state.json` into the
repo root; it now monkeypatches that constant to `tmp_path`.

The proof is now both trees: `pytest -q` in a worktree and in the deployment tree both
give 392 passed / 1 failed (the real P-62 store verdict), and the deployment tree's state
files, logs, store row counts and backups directory are byte-identical across the run.
