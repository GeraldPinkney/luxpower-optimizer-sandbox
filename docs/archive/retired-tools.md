# Retired tools

One-off migration and repair tools, removed on 12 Nov 2026 (TASK-60). The code is in
git history; this file is the record of what each did and when it was last needed, so
nobody re-derives the tool from a stale card instead of reading the commit.

| tool | what it did | last needed | why it is gone |
| :--- | :--- | :--- | :--- |
| `tools/migrate_csv_to_sqlite.py` (148) | P-64 phase-1 ETL: imported the history, trial, audit and state CSVs into `logs/luxpower.db`, reconciling row counts both ways. | 11 Nov 2026 (`38aa396`) | The store became the only store (TASK-54/55, `03d870a`); there is no flat-file input left to import. |
| `tools/verify_db_parity.py` (83) | Compared the store with the frozen flat-file archive: exact for append-only tables, tolerant of mutable state that moved on after the switch. | 12 Nov 2026 (`03d870a`) | Its rule is a test now (`test_p64_catchup` parity cases over `tests/fixtures/store_sample`), not a manual gate. |
| `tools/repair_optimizer_history_schema.py` (152) | Rewrote history rows of 12/14/20 columns to the current header, refusing an unknown width instead of guessing. | 19 Oct 2026 (`5257fdc`) | The flat history file is frozen at one width; the store carries the schema now. |
| `tools/repair_trial_csv_schema.py` (129) | Same repair for the trial CSV, 24 -> 26 columns, with a timestamped backup and a readable header afterwards. | 21 Oct 2026 (`85aad9f`) | Same reason: the trial CSV is an unread archive at a single width. |
| `tools/repair_trial_log_from_csv.py` (160) | Re-imported `trial_log` rows from the trial CSV and dropped rows the CSV did not have (the shifted 10-16/10-17 import and a phantom 10-12 row). | 12 Nov 2026 (`03c6455`, TASK-57) | The repair is recorded in the store and the CSV is no longer read. |

## Not retired, so nobody deletes them by association

- `tools/verify_daily_catchup.py` - a live gate (job `05bb3fc9f833`, currently disabled),
  not a one-off. It stays.
- `tools/probe_write_path.py`, `tools/test_write_propagation.py`,
  `tools/test_forced_discharge_write.py` - the S2.7 write-path probes and their
  change-and-revert drill. Deferred to TASK-16 (Stage 2 build), which still needs them:
  `docs/stage2-control-path.md` names the forced-discharge probe as the run mechanism,
  and the decisive change-and-revert test recorded there has not been performed.
