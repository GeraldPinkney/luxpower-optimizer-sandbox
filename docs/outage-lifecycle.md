# Battery outage, monitoring and return-to-service boundaries

This is an operational description, not permission to resume a trial or change
inverter settings. The authoritative task card is P-42 in `board/tasks.csv`; its historical
runbook prose is in `PLANS.md`. A licensed
installer must handle physical work. Current equipment state must be verified,
not inferred from this document or an expired maintenance date.

## Snapshot: 7 Nov 2026

The last daily review reported W000 open after the replacement-bank relapse.
The Pass 1, Pass 2 and trial-log jobs are paused, as requested during the fault;
the event watcher is also paused and is a monitoring gap. The known-outage
window ended 31 Oct and has expired. The monitoring record is not proof that a
fault has cleared; check current portal events, HA history and cron state.

**Do not treat an expired outage marker as a recovery or authorisation to run.**
The optimizer jobs and any Stage 2 writes stay blocked by owner policy until
Gerald approves return to service after the physical/BMS and liveness checks.

## Known-outage marker and heartbeat

`/opt/data/scripts/.luxpower_known_outage.json` is a local, gitignored runtime
file. `luxpower_trial_heartbeat.py` uses its `until` date and optional `reason`
and `suppresses` fields. Use an ISO date (`YYYY-MM-DD`); `until` is inclusive in
the heartbeat, so 31 Oct expires on 1 Nov. `started` may be recorded for context
but is not used by the heartbeat. The daily review's outage-day count is based
on the last valid operating day, not the marker's `started` field.

By default the marker suppresses `jobs_paused`, `soc_stale` and `pass_missing`
through the end date. A nonempty `suppresses` list **replaces** the defaults;
the implementation does not validate it against a safe allowlist. Do not add
unreadable/error conditions to it. If the marker is missing, unreadable, malformed,
or has a non-ISO `until`, it is treated as absent without a specific parse alert;
suppression is not active. The heartbeat can still report other conditions.

After expiry, suppression stops and `outage_expired` is reported along with any
other active conditions. Alerts are normally once per condition, followed by a
recovery notice when a condition clears; quiet output does **not** mean all
conditions are healthy. The code records state locally and its hourly check
reads live HA data and the cron store. Its missing-pass deadlines are 04:00 and
17:00, later than the scheduled 02:00 and 15:30 passes. An unreadable HA SoC or
history is not the same as a healthy reading. Fault context comes from the
watcher-maintained mute file, not a fresh portal query; while the watcher is
paused that context can be stale or empty even if a fault is active.

The marker is **not a technical interlock**: it does not prevent execution of
passes, manual probes, or inverter writes. Likewise, alert muting is not a
control gate. Clearing or changing the marker can change alerts; it does not
restore the battery. Plan the alert and job-state transition with the owner rather
than silently clearing it or resuming cron. The paused event watcher cannot
notify of a new or recovered event while paused.

## Trial and Stage 1 gate

A trial operating day is 02:00 local to 02:00 the next day. The harness tags a
frozen or missing SoC `FAULTED`; such rows are excluded by `stage1_gate()`.
Blank legacy `data_quality` defaults to `MEASURED`, so provenance must still be
checked. The gate selects the last four **qualifying** rows, which need not be
consecutive, and tests whether each absolute 15:30 SoC error is at most five
percentage points. It is a report, not an enforced write interlock.

**Known blocker:** `stage1_gate()` currently accepts parser `2`/`2.0` only;
`luxpower_optimizer.py` stamps new forecasts as version `3`. A v3 row cannot
count, while an otherwise qualifying v2 row can. Fix and regression-test this
separately before resuming the trial or relying on a gate result. A passing
number without a healthy battery, valid data and explicit approval is not a
write authorisation. Shadow rows live in separate files and do not count.

## Return to service: owner decision, not automatic recovery

P-42 records the proposed sequence: installer verifies the bank and connections;
confirm BMS permissions, plausible telemetry, reported module count and closed
faults; then establish 24 hours of SoC liveness before evaluating a day. A closed
alarm alone is insufficient. Confirm current deployment and the gate defect,
monitoring coverage and history schema. No fault-period days may be fabricated or
backfilled as valid trial measurements. Do not change the marker, unpause jobs,
run a calibration, or perform a live write on the strength of this document;
obtain explicit approval for the actual return-to-service plan.

## Inverter writes and past proofs

`WRITE_ALLOWLIST` in the planner names six approved *categories* for a future
executor; writing the list into a plan does not enforce it. No production
executor or automatic gate/owner-approval enforcement was found in this checkout.
Some tools under `tools/` can call the cloud write endpoints directly. Prior
supervised, owner-approved proofs and read-backs are historical evidence, not
blanket approval to repeat them. Do not assume that a setting is harmless merely
because a battery fault or outage is present. For any proposed proof, obtain
specific owner approval, assess current state and effects, snapshot, verify
read-back and revert, and stop on uncertainty. Cloud responses alone are not
proof of propagation or restoration. Local `logs/` audit files are gitignored;
preserve durable evidence separately. See [control-path evidence](stage2-control-path.md).
