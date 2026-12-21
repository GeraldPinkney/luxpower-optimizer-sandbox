# Battery outage, monitoring and return-to-service boundaries

This is an operational description, not permission to resume a trial or change
inverter settings. The authoritative task card is `[P-42]`, issue #91 in
`GeraldPinkney/luxpower-optimizer` (on GitHub Project #4 `OptimusPrime`); the runbook prose is
the embedded P-42 card spec in that issue body. A licensed
installer must handle physical work. Current equipment state must be verified,
not inferred from this document or an expired maintenance date.

## Live operational state

Point-in-time fault status is **never** tracked in repository prose. Always check live
telemetry and board state before drawing conclusions or changing job state:

- **Portal & store telemetry:** active portal events (`bin/watch.py`), SQLite store
  (`logs/luxpower.db`), structured run log (`logs/luxpower.log`), and the read-only
  HTTP status API (`GET /health`, `/status`, `/preflight`, `/trial` in standalone Docker).
- **Runtime job pauses:** host-mounted `jobs_override.json` (standalone Docker) or
  deployment cron configuration (legacy host).
- **Fault & return-to-service tracking:** GitHub Project #4 (`OptimusPrime`) issues
  `P-62` (battery fault / replacement) and `P-42` (return-to-service runbook).

**Do not treat an expired outage marker or a closed portal alarm as recovery or
authorisation to run.** Optimizer control writes and Stage 2 execution stay blocked by
owner policy until explicit return-to-service sign-off after physical/BMS and liveness
checks.

## Known-fault window and heartbeat

The heartbeat no longer reads a dated marker file. `bin/trial_heartbeat.py` derives the
window from the portal itself: while an active event with code `W000` (battery BMS communication
failure) is unrecovered, the conditions the fault makes *expected* — `jobs_paused`, `soc_stale`
and `pass_missing` — are suppressed, and no alert history is carried for them. The window closes
when the portal stops reporting W000 as active; the run that observes the transition prints one
"known fault cleared" line carrying the event's start time. There is no `until` date to extend, so
a fault that outlives any particular day stays suppressed for the same reason and clears itself.

Matching is on the event code alone, not on the `code|text` mute key used for alert muting, so a
portal text rewrite cannot switch suppression off. Other fault codes never suppress anything:
they are reported by `bin/watch.py`, and any active event is named as context on a heartbeat
alert. The portal read is the one shared with the watcher
(`luxpower.watch.portal_active_events()`), so "the fault is open" has a single definition.

The suppression degrades toward alerting. A failed portal read may reuse the last successful
observation while it is younger than three hours, so a transient blip does not flap the alerts off
and on; past that the suppression stops and `fault_state_unreadable` is reported once, saying that
suppression was not applied. A failed read never claims the fault cleared. An unreadable SoC or
history file is never suppressed.

Older deployments used `/opt/data/scripts/.luxpower_known_outage.json` (a local, gitignored file
with an inclusive `until` date and an optional `suppresses` list). It is no longer read by the
heartbeat; the retired copy is kept as `.luxpower_known_outage.json.retired-20261110` for history.
Do not reintroduce a dated marker: a state-based fault needs a state-based window.

The window is **not a technical interlock**: it does not prevent execution of passes, manual
probes, or inverter writes. Likewise, alert muting is not a control gate. Clearing or changing
either can change alerts; it does not restore the battery. Plan the alert and job-state transition
with the owner rather than silently clearing it or resuming cron. A paused event watcher cannot
notify of a new or recovered event while paused, and then the heartbeat's fault context is missing
too.

For the step-by-step recovery sequence once the fault window closes, follow
the [return-to-service runbook](return-to-service.md).

## Trial and Stage 1 gate

A trial operating day is 02:00 local to 02:00 the next day. The harness tags a
frozen or missing SoC `FAULTED`; such rows are excluded by `stage1_gate()`.
Blank legacy `data_quality` defaults to `MEASURED`, so provenance must still be
checked. The gate selects the last four **qualifying** rows, which need not be
consecutive, and tests whether each absolute 15:30 SoC error is at most five
percentage points. It is a report, not an enforced write interlock.

A known-fault overlap of at least 1 hour (`>= 1.0 h`) over the operating day
also marks the day `FAULTED` even when the SoC sensor moves, and `notes`
carries the overlap hours and contributing portal event IDs. Days also fail
closed as `FAULTED` when any required energy series (`SOLAR`, `CONSUMPTION`,
`EXPORT`, `IMPORT`) is empty, when `home_consumption` is held for `>= 50%` of
the day, when SQLite `soc_history` lacks a fresh `OK` poll near the 15:30
checkpoint, or when a pass only recorded `API_TIMEOUT_FALLBACK` (`#57`, `#58`,
`#85`).

**Parser & grading cohort filter:** `stage1_gate()` accepts only `MEASURED` rows
stamped with **both** the current forecast-parser version
(`is_current_forecast_parser`, `FORECAST_PARSER_VERSION = 3`) and the current
grading ruleset (`is_current_grading_version`, `GRADING_VERSION = 3` for Option A
full bill-delta cash grading, `#121`/`#123`); rows stamped with earlier parser or
grading versions (or blank) are excluded and reported in the gate summary. A
passing number without a healthy battery, valid data and explicit approval is not
a write authorisation. Shadow rows live in separate tables and do not count.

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
