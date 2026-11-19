# Battery outage, monitoring and return-to-service boundaries

This is an operational description, not permission to resume a trial or change
inverter settings. The authoritative task card is `[P-42]`, issue #91 in
`GeraldPinkney/luxpower-optimizer` (on GitHub Project #4 `OptimusPrime`); the runbook prose is
the embedded P-42 card spec in that issue body. A licensed
installer must handle physical work. Current equipment state must be verified,
not inferred from this document or an expired maintenance date.

## Snapshot: 19 Nov 2026

W000 is still open: the portal reports an active, unrecovered event, with the
last recorded cycles on 11 Nov. No day has qualified for the Stage 1 gate
since the fault began, and the monitoring record is not proof that a fault has
cleared - check current portal events, HA history and cron state.

The read-only readers were resumed on 17 Nov (Pass 1 02:00, Pass 2 15:30,
trial log 08:00, HA sync every 2 m) and the hourly heartbeat resumed on
19 Nov 08:13, so the system is measuring again. The active-event watcher was
disabled on 11 Nov 18:15 by owner decision and stays down: that is a known
monitoring gap, because the heartbeat notices a run that stops, not a new
portal event.

The SoC/voltage pair is not credible: SoC has read 20.0 % since the W000 event
on 18 Nov 11:19 while the pack reports 52.4 V (P-63). The HANCHU bank is
accepted for whole-unit replacement under warranty; the installer is away
until 28 Nov and no date is booked (P-62).

**Changed 10 Nov 2026:** the event watcher was re-enabled with W000 muted
(P-61) and the heartbeat's window is now derived from portal state (P-59)
rather than a dated marker; the watcher was then disabled again on 11 Nov, so
P-61's suppression is not running at this snapshot. The fault itself is unchanged:
W000 open since 1 Nov 13:18:23 with an empty `renormalTime`, and no day has
qualified for the Stage 1 gate since 17 Oct.

**Do not treat an expired outage marker as a recovery or authorisation to run.**
The optimizer jobs and any Stage 2 writes stay blocked by owner policy until
Gerald approves return to service after the physical/BMS and liveness checks.

## Known-fault window and heartbeat

The heartbeat no longer reads a dated marker file. `luxpower_trial_heartbeat.py` derives the
window from the portal itself: while an active event with code `W000` (battery BMS communication
failure) is unrecovered, the conditions the fault makes *expected* — `jobs_paused`, `soc_stale`
and `pass_missing` — are suppressed, and no alert history is carried for them. The window closes
when the portal stops reporting W000 as active; the run that observes the transition prints one
"known fault cleared" line carrying the event's start time. There is no `until` date to extend, so
a fault that outlives any particular day stays suppressed for the same reason and clears itself.

Matching is on the event code alone, not on the `code|text` mute key used for alert muting, so a
portal text rewrite cannot switch suppression off. Other fault codes never suppress anything:
they are reported by `luxpower_watch.py`, and any active event is named as context on a heartbeat
alert. The portal read is the one shared with the watcher
(`luxpower_watch.portal_active_events()`), so "the fault is open" has a single definition.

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
carries the overlap hours and contributing portal event IDs.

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
