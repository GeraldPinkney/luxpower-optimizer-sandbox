# Stage 2 — Control Path Capability Assessment (TASK-13)

> **Current boundary:** this document preserves an Oct 2026
> investigation and proofs, not permission to operate or a current equipment
> snapshot. The original recommendations and blockers below are retained as
> historical evidence and may be superseded. No production Stage 2 executor is
> deployed. The current planner names six intended write categories, but that
> list is not an enforcement mechanism for the manual probe tools. The Stage 1
> gate is advisory (requiring `FORECAST_PARSER_VERSION = 3` and
> `GRADING_VERSION = 3`, never an automatic write interlock). Check live
> telemetry and GitHub Project #4 (`OptimusPrime`) for current outage/pause
> status; no writes or restarts without specific owner approval. See
> [outage lifecycle](outage-lifecycle.md).

## Current policy and evidence summary

The code's six intended categories are `ac_charge_enable`, `ac_charge_window`,
`ac_charge_soc_limit`, `forced_discharge_enable`,
`forced_discharge_soc_limit` and `forced_discharge_window`. The last is reserved
in the code comments: the existing forced-discharge window is not to be moved
for now. A future executor must refuse out-of-list writes; no such general
executor or universal enforcement is established here. The model's 20% reserve
and 25% commanded minimum are software policies, not evidence of a hardware
interlock. A recorded historical inverter cutoff was 10%.

Cloud is the historically tested path, not evidence that future writes will
succeed or are authorised. The local dongle is a fallback requiring verification;
HACS was not selected as the primary execution path. Historical supervised
proofs took snapshots, wrote selected parameters, checked read-back and restored
values. A result in `logs/` is a gitignored local record; the task board preserves
references to past evidence. The cloud response is not a substitute for actual
read-back. **Do not repeat a proof without specific owner approval** and a fresh
safety assessment; an outage does not by itself make a write inert.

## Historical investigation and decisions

Read-only investigation, 17 Oct 2026. No inverter was contacted and nothing was written.

**Question:** how can the optimizer's plan be executed on the inverter, changing only
`ac_charge_enable` and `ac_charge_window`?

**Answer:** the local dongle interface (TCP/8000, LuxPower proprietary framing) is the only path
that is independent, documented, and under our control. The cloud API is write-capable but shares
an account and is undocumented for writes. The HACS integration is a wrapper around the same local
dongle path and adds a dependency inside Home Assistant.

---

## What existed in Home Assistant on 17 Oct 2026 (historical probe)

| Check | Result |
| :--- | :--- |
| `luxpower` config entry | **none** |
| LuxPower custom component | **none** (device manufacturers list has no integration) |
| Services matching charge / export / inverter / modbus | **none** |
| LuxPower device present | `LuxPower Inverter` (Hybrid Solar Inverter), identifiers `[["mqtt","luxpower_inverter_2232005016"]]` |
| What that device is | the MQTT bridge published by our own `src/luxpower/ha_sync.py` — **telemetry only, no control** |

Conclusion at the time: there was no working control path in HA. This observation
is historical and does not describe integrations installed since the probe.

---

## Candidate 1 — Local dongle, TCP/8000 (initial recommendation; superseded)

*(Note: historical section kept in original chronological order — the 17 Oct cloud update below superseded this candidate.)*

The inverter's WiFi dongle listens on **TCP port 8000** on the LAN. It is *not* standard Modbus TCP:
it is a LuxPower framing envelope wrapping a modified Modbus RTU frame.

**Wire format** (from the documented protocol, cross-checked against two implementations):

```
LuxPower TCP envelope:
  prefix(2)=A1 1A | protocol(u16 LE) | frame_length(u16 LE) | reserved(1)=01 |
  tcp_function(1) | dongle_serial(10) | data_length(u16 LE) | data_frame(N) | crc16(u16 LE)

  frame_length = total_len - 6
  data_length  = len(data_frame) + 2
  crc16        = standard Modbus CRC (poly 0xA001, init 0xFFFF) over data_frame, little-endian

inner data frame:
  action(1) | device_function(1) | inverter_serial(10) | register(u16 LE) | value
```

The inner frame carrying a **value** is the write form; read requests carry a register and a count.
Read/write request builders and a bounds-checked value encoder exist in `totaldebug/luxmodbus`
(dependency-free, HA-free) and in `hoang-rio/lux-web-viewer`, which explicitly "can read and write
inverter registers over the Modbus protocol through the existing dongle connection".

**Registers relevant to the approved allowlist** (official LuxPower hold-register map):

| Item | Register | Notes |
| :--- | :--- | :--- |
| AC charge enable | `H_FUNCTION_ENABLE_1 = 21`, **bit 7** `ACChargeEn` | **packed bitfield** |
| AC charge mode | `H_SYSTEM_ENABLE_2 = 120`, **bits 1-3** `ACChargeType` (0=disabled, 1=by time), **bit 0** `HalfHourACChrStartEn` | **packed bitfield** |
| Charge window | `H_AC_CHARGE_START_TIME = 68`, `H_AC_CHARGE_END_TIME = 69` | hour and minute packed into one register; period variants at 70-73 |
| Target SoC | `H_AC_CHARGE_SOC_LIMIT = 67` | **not on the approved allowlist — see gap below** |
| Charge power | `H_AC_CHARGE_POWER_CMD = 66` | not on the approved allowlist |
| End-of-discharge SOC | `H_EOD_SOC = 105` | not on the approved allowlist |

**Why register 21 is the riskiest thing in this project.** It is one 16-bit word holding, among
others: EPS/off-grid enable (bit 0), anti-islanding enable (bit 4), neutral detection (bit 5),
**AC charge enable (bit 7)**, standby/power-on (bit 9), forced discharge enable (bit 10), GFCI (bit 13)
and **grid export enable (bit 15)**. A naive write of "the" value could disable grid export or put
the inverter in standby. Any write to 21 or 120 must therefore be a read-modify-write that asserts
*target bit changed* and *every other bit identical*, verified by read-back.

**Advantages:** no cloud, no shared account, no third-party HA dependency, lowest latency (relevant
inside a 3-hour off-peak window), works if the internet is down, register semantics publicly
documented.

**Requirements, not yet satisfied:**
1. **Dongle IP address on the LAN** — not discoverable from this container (`/proc/net/arp` only
   shows the Docker network, 172.20.x). Needs the router's client list, the LuxPower app, or Gerald.
2. **Dongle serial (10 bytes)** — required by the envelope. Obtainable from the cloud device list or
   the app; the inverter serial is already known (`2232005016`).
3. **Firmware/register-map confirmation** — read the two registers and confirm the decoded values
   match what the inverter/app currently shows, before any write.
4. **Server-mode behaviour** — the dongle can be configured into different reporting modes; if it is
   already claimed by the cloud or the app, the local socket may need the dongle in "SERVER" mode.
   To be verified in S2.3, read-only.

**Implementation choice:** implement the framing in the standard library (sockets + CRC16, ~150 lines)
and take register meanings from the official map, validating against captured packet bytes stored as
test fixtures. `luxmodbus` is worth using as a *reference and cross-check*, not as a runtime
dependency (it is a 1-star, recently created library; the framing is small enough to own).

---

## UPDATE 17 Oct 2026 — cloud read access verified against the live inverter, and it is now the
### recommended primary path

A read-only probe against the live account (no writes) settles several open questions and corrects an
error in the sections below.

**The error, corrected.** The register table further down mixes two different numbering systems. The
local dongle exposes **Modbus hold registers** (reg 21 = packed function-enable bitfield, reg 67 = AC
charge SOC limit, regs 68/69 = charge window). The **cloud API does not use register numbers at all**
- it uses named parameters, and its parameter IDs are unrelated to the local register numbers. The
published "parameter ID 21 = System Charge SOC Limit" is a cloud parameter ID and has nothing to do
with Modbus reg 21. This matters because the two paths must not be cross-referenced: a write built from
the wrong table would set an entirely different setting.

**Cloud read access works.** `POST /WManage/web/maintain/remoteRead/read` with
`inverterSn`/`startRegister`/`pointNumber`/`autoRetry` returned **191 parameters** for inverter
`2232005016`. Two things were needed to get there:

1. **The cluster host.** Login against `eu.luxpowertek.com` succeeds but returns
   `needReloginCluster: true` with `reloginClusterUrl` pointing at `server.luxpowertek.com`. Plant data
   is served by the cluster host; the regional host returns HTTP 400 for data endpoints. Sessions must
   be re-established against the cluster.
2. **Correct body shape.** The pylxpweb API document is written from the EG4 side and its documented
   bodies (`serialNum` + `paramIds`) are rejected with HTTP 400. The working shape is
   `inverterSn` + `startRegister` + `pointNumber` + `autoRetry`. The endpoint exists either way - 400
   rather than 404 is the tell.

**Write endpoints are documented and mapped, in the library's working implementation**
(`pylxpweb/endpoints/control.py`, verified against EU LuxPower):

| Need | Call |
| :--- | :--- |
| AC charge enable/disable | `POST /WManage/web/maintain/remoteSet/functionControl` (or the bit parameter route) |
| Charge window | `POST /WManage/web/maintain/remoteSet/write` with `HOLD_AC_CHARGE_{START,END}_{HOUR,MINUTE}` |
| Charge mode | `POST /WManage/web/maintain/remoteSet/bitParamControl` with `BIT_AC_CHARGE_TYPE` |
| Target SoC | `POST /WManage/web/maintain/remoteSet/write` with `HOLD_AC_CHARGE_SOC_LIMIT` |
| Time-based schedules | `POST /WManage/web/maintain/remoteSet/writeTime` |

**The cloud path therefore covers the entire approved allowlist**, using **named parameters instead of
packed bitfields**. That removes the single largest risk in the local path - the read-modify-write of
Modbus reg 21, whose bit 15 is grid export enable. On the cloud path there is no bitfield to corrupt.

**Current state of the inverter, read from the cloud (17 Oct 04:13 local):**

| Parameter | Value | Meaning |
| :--- | :--- | :--- |
| `FUNC_AC_CHARGE` | `True` | AC charge already enabled |
| `BIT_AC_CHARGE_TYPE` | `0` | charge by time |
| `HOLD_AC_CHARGE_START_HOUR` / `_MINUTE` | `02` / `00` | window start |
| `HOLD_AC_CHARGE_END_HOUR` / `_MINUTE` | `05` / `00` | window end |
| `HOLD_AC_CHARGE_SOC_LIMIT` | `100` | charges to full |
| `HOLD_AC_CHARGE_POWER_CMD` | `100` | 100% charge power |
| `HOLD_DISCHG_CUT_OFF_SOC_EOD` | `10` | **inverter's own discharge floor is 10%** |
| `FUNC_FORCED_DISCHG_EN` | `True` | forced discharge **already active** |
| `HOLD_FORCED_DISCHARGE_START_HOUR` / `END_HOUR` | `16` / `19` | 16:00-19:00, `SOC_LIMIT` 70 |
| `FUNC_FEED_IN_GRID_EN` | `True` | export allowed, `FEED_IN_GRID_POWER_PERCENT` 100 |
| `HOLD_TIME` vs `inverterRuntimeDeviceTime` | 04:13 vs 04:09 | device clock matches local wall clock |

**Three consequences for the trial design:**

1. **The charge window is already 02:00-05:00**, exactly what the planner assumes. So "enable + window"
   as the *only* allowlisted levers would mean the executor has almost nothing to change on day one -
   the schedule already matches. The lever that actually modulates behaviour is
   `HOLD_AC_CHARGE_SOC_LIMIT` (currently 100, i.e. charge to full every night). **Without reg 67's cloud
   equivalent on the allowlist, the trial cannot test the strategy.** This strengthens the case for
   extending the allowlist by exactly one named parameter.
2. **The inverter already runs its own peak-window strategy**: forced discharge 16:00-19:00 down to 70%.
   The planner's Pass 2 export logic duplicates that intent without knowing it exists. Either the trial
   must account for it, or the two must be reconciled - otherwise the optimiser will be scoring itself
   on a behaviour the inverter was already performing independently.
3. **The real discharge floor is 10%, not 20%.** Our 20% is a *policy* figure the optimiser plans
   against; nothing in the inverter enforces it. A bad live plan would discharge to 10% before the
   inverter objects. For the trial this is the single most important safety fact found today.

**Dongle serial obtained** (for the local path, if ever needed): `datalogSn = BA12232354` (10 bytes,
exactly what the framing requires), alongside inverter SN `2232005016`, plant `23681`, model
`LXP 3.6K`, `allowExport2Grid: true`, `batParallelNum: 3`, firmware 32 / slave 36.

**Candidate dongle LAN address: `192.168.178.59`.** Found by probing TCP/8000 (the dongle's documented
local interface) across `192.168.178.0/24`: `.59` was the only host with the port open, and the hit
survived a confirming 3-second re-probe.

Method caveat, recorded because it affects how much weight to put on this: **LAN sweeps from the
Hermes container produce false negatives.** The container sits behind Docker NAT and its ARP cache
holds only the gateway, so first-contact resolution to a new host regularly outlasts a short probe
timeout. A control host known to be reachable (the Home Assistant box at `.84`, which answers directly
on every attempt) was missed by the same sweeps that found `.59`, at 0.4s, 0.6s, 0.7s and 2.0s
timeouts alike. So a **positive** result is meaningful and a **negative** one is not: `.59` may not be
the only port-8000 host. Confirming it needs either the Fritz!Box host list or a read-only handshake
against the dongle using exact framing constants - deliberately not attempted here, because the
action and device_function bytes distinguish a read from a **write**, and a wrong guess could be
interpreted as a register write.

**Account caveat:** the login response reports `role: VIEWER`. Writes may be refused on a viewer role
regardless of the endpoints being correct. The read above worked; the write path must be proven with a
single supervised no-op-equivalent write before any trial, and that is now the first thing S2.7 must do.

## Candidate 2 — Cloud WManage API (viable fallback)

Evidence: `joyfulhouse/pylxpweb` states **"Control Operations: Read and write inverter parameters,
enable quick charge, set SOC limits"** against the LuxPower web monitoring API, and lists
`https://eu.luxpowertek.com` as the European endpoint — the same host our `bin/watch.py` (`src/luxpower/watch.py`) already
authenticates against read-only (`/WManage/web/login`, `/WManage/api/analyze/event/list`).

So cloud writes are real, not hypothetical. Against it:

- The account is **shared with the phone app**; concurrent-session and rate-limit behaviour is
  undocumented, and a silently expired session is exactly the failure mode that turns a scheduled
  write into a no-op.
- No published endpoint contract — we would be reverse-engineering, or adopting `pylxpweb`
  (aiohttp + pydantic, async) as a dependency.
- Adds an internet dependency inside the 02:00-05:00 window.

**Verdict:** kept as the fallback if the local dongle cannot be reached or proves unsupported, and as
a useful cross-check during S2.3 (the cloud reports the *effective* schedule, which is independent
evidence that a local write actually applied).

---

## Candidate 3 — HACS `ant0nkr/luxpower-ha-integration` (reference, not primary)

Connects **directly to the dongle over Modbus TCP** (config: `host`, `port 8000`, `dongle_serial`,
`inverter_serial`, `poll_interval`, `rated_power`, `entity_prefix`), exposes hold registers including
the AC-charge set, and ships automation blueprints for off-peak charge windows. Our probe confirms it
is **not installed**.

Against it as the primary path: it is someone else's abstraction inside HA, which we would be
debugging blind inside the 3-hour window; it duplicates a control loop we already have (the planner);
and it makes the executor depend on HA being up, healthy and integrated correctly.

**Verdict:** rejected as primary. Its register constants file is a **valuable reference** (it is the
source of the register table above) and worth cross-checking our map against.

---

## Capability matrix

| | Local dongle TCP/8000 | Cloud WManage | HACS integration |
| :--- | :--- | :--- | :--- |
| Writes supported | yes (frame carries value) | yes (per pylxpweb) | yes (via dongle) |
| Independent of cloud account | **yes** | no — shared with phone app | yes (dials dongle directly) |
| Works if internet down | **yes** | no | yes |
| New dependency | none (stdlib framing) | pylxpweb or reverse-engineering | HA custom component |
| Register semantics documented | **yes** (official map) | no | yes (constants file) |
| Latency | lowest | internet round-trip | low (but proxied through HA) |
| Extra failure mode | dongle mode / IP discovery | session expiry, rate limits | HA restart / integration health |
| Verifiable independently | local read-back **and** cloud/app cross-check | app only | HA state + app |

## Original recommendation (superseded by the 17 Oct cloud update above)

1. **Primary: local dongle TCP/8000**, stdlib implementation, register map taken from the official
   specification and cross-checked against `ant0nkr`'s constants and `luxmodbus`.
2. **Fallback: cloud WManage API**, used only if the dongle path fails S2.3's read-only verification.
3. **Reference only: the HACS integration** for register semantics and automation patterns.
4. Both paths get **read-back verification**, and where possible a **second, independent** view
   (cloud/app) that the write actually applied.

## Original blockers (historical; see later approvals and proof below)

1. **Dongle IP and dongle serial.** Not obtainable from this container. Needed from the router's
   client list, the LuxPower app, or Gerald.
2. **Allowlist gap — target SoC.** The planner's output is a *target SoC* (e.g. 38%), but the register
   that expresses it, `H_AC_CHARGE_SOC_LIMIT = 67`, is **not** on the approved allowlist, and neither
   is charge power (`66`). "Enable + window" alone charges to whatever SOC limit is already configured
   in the inverter. Two options:
   - **(a)** extend the allowlist by exactly one register, 67, so the executor can set the target SoC;
   - **(b)** keep the allowlist as-is and set the AC-charge SOC limit once, by hand, to a fixed
     ceiling (e.g. 40%), accepting that the executor cannot vary it per day.
   Recommendation: **(a)**, with 67 written only as a pair with the window and enable bits, because
   otherwise the plan's central output is unused and the trial cannot test the actual strategy.
   This needs Gerald's explicit approval before S2.4.
3. **Packed-register hazard acknowledged in code.** Registers 21 and 120 require bit-level
   read-modify-write with all-other-bits-unchanged assertions; register 21 bit 15 is grid export
   enable, so the assertion is not theoretical.


## Initial AC-charge allowlist — approved 17 Oct (historical subset)

At this point the AC-charge list contained three settings; the current planner list
also names three forced-discharge settings (see the current summary above). The
mapping from the approved *intent* to the parameter the
cloud actually exposes is recorded because these names are what a write is addressed by, and getting
one wrong silently changes a different setting:

| approved intent | cloud parameter | current value |
| --- | --- | --- |
| `ac_charge_enable` | `FUNC_AC_CHARGE` | `True` |
| `ac_charge_window` | `HOLD_AC_CHARGE_{START,END}_{HOUR,MINUTE}` | `02:00`–`05:00` |
| `ac_charge_soc_limit` | `HOLD_AC_CHARGE_SOC_LIMIT` | `100` |

`ac_charge_soc_limit` was added at the owner's instruction, and S2.1's own evidence is why: the charge
window is **already** 02:00–05:00, so the first two entries would have changed nothing on day one. The
SOC limit is also the lowest-risk write in the set - it can only affect grid charging overnight, and
cannot discharge the battery under any value.

### Two things the register read revealed that the plan did not anticipate

- **The inverter has three AC charge windows**: `HOLD_AC_CHARGE_START_HOUR` plus `_1` and `_2` variants,
  with the latter two currently parked at `00:00`–`00:00` (unused). A future executor could take a spare
  slot instead of overwriting the existing schedule - strictly safer, and worth considering before the
  window lever is ever used for real.
- **`HOLD_AC_CHARGE_START_BATTERY_SOC` is not in the 0-127 register range** this client reads. The
  reference client writes it (as the pair to the SOC limit) with a silent default of `0` when absent, so
  a write to that parameter could not be read back and verified with the current read call. Only the SOC
  limit is verifiable today; the start-SOC parameter must not be written until it can be.

## S2.7 first action — result (17 Oct, 11:25)

**The write call is accepted: `HTTP 200`, `{"success": true}`, and the `VIEWER` account role did not
block it at the endpoint level.**

What was sent: `POST /WManage/web/maintain/remoteSet/write` with
`{inverterSn, holdParam=HOLD_AC_CHARGE_SOC_LIMIT, valueText=100, clientType=WEB, remoteSetType=NORMAL}` -
the parameter set to the value it already held, so the delivered configuration is unchanged. Run at
11:25, outside the 02:00-05:00 charge window, so the parameter could not have affected behaviour even
had it moved. A full 196-parameter snapshot was taken beforehand
(`logs/luxpower_param_snapshot.json`, the revert source) and the whole 0-127 range was diffed afterwards:
**nothing changed anywhere.**

**What this does *not* prove, and the next test.** The response body is a bare `{"success": true}` - no
task id, no message - and the value was unchanged by design, so acceptance is confirmed but *propagation*
is not. The reference client's own docstring warns that a malformed write body is "rejected as a no-op"
by the server, i.e. this API can report success and change nothing. A success response therefore cannot
be trusted as evidence that a write reached the inverter.

The decisive test is a change-and-revert: write a different value (e.g. `99`), confirm by read-back that
it moved, then restore `100` and confirm again. Ideally aimed at one of the *unused* charge-window slots,
which would prove propagation while touching nothing operational. **Not yet performed — it is a real
value change and needs explicit approval, unlike the same-value probe.**

Audit trail: every attempt appends a JSON line to `logs/luxpower_write_audit.log`, so the first write
this system ever made is recorded with its before/after values and raw response.

## TASK-30 write path — result (21 Oct, 13:51)

`HOLD_FORCED_DISCHG_SOC_LIMIT` is writable by this account and the write **propagates**:
`70 -> 69`, read back `69`, then reverted `-> 70`, read back `70`. Probe:
`tools/test_forced_discharge_write.py` (dry-run by default; `--execute` to run).

Guards it applies, in order: refuse to run inside the 16:00-19:00 forced-discharge window, so the
value cannot affect behaviour while it is briefly changed; refuse to write the enable bit
(`FUNC_FORCED_DISCHG_EN`) or any window field; refuse any value below
`FORCED_DISCHARGE_MIN_SOC_PERCENT` (25); snapshot all 196 parameters first; revert unconditionally in
a `finally` and verify by read-back; diff the register block afterwards, excluding the fields that
are not byte-stable (`HOLD_TIME`, `inverterRuntimeDeviceTime`, and `valueFrame`, which is an opaque
packed copy of the block that embeds the device clock).

Two facts this established that the design must respect:

1. **Propagation is parameter-specific evidence, not API-wide.** The 17 Oct test proved the API
   propagates at all (spare AC-charge window slot); this proves *these* registers do. A parameter can
   still be individually refused, so each new register needs its own proof before it is written live.
2. **The inverter's own end-of-day cut-off is `HOLD_DISCHG_CUT_OFF_SOC_EOD = 10`**, which is *below*
   the trial's 20% floor. Nothing in the hardware enforces the reserve: the 25% command floor is a
   planner guarantee. A bad write is therefore unprotected, which is why the floor is enforced in
   code before the value is ever addressed.

---

## Offline Stage 2 rollback drill (TASK-69–72)

No live Stage 2 write executor is deployed. The offline Stage 2 stack builds and verifies the
control pipeline against recorded snapshots (`tests/fixtures/wmanage_remote_read_*.json`) and
in-memory mock inverter state with zero live writes:

- `src/luxpower/wmanage_readonly.py` (`WManageReadOnlyClient`, `WManageProtocolError`):
  read-only WManage client and `VOLATILE_PARAM_FIELDS`. Strictly requires boolean
  `success is True` and non-metadata payload fields on reads, raising `WManageAuthError`
  / `WManageApiError` on explicit `success=False` and `WManageProtocolError` on missing/
  non-boolean `success` or metadata-only responses (`#92`).
- `src/luxpower/stage2_executor.py` (`build_change_set`, `ChangeSet`): diffs a planner `plan`
  against a snapshot within `optimizer.WRITE_ALLOWLIST` and `FORCED_DISCHARGE_MIN_SOC_PERCENT`.
  For `PASS_1_MORNING`, `charge_window.start` is `"02:05"` (`AC_CHARGE_START_OFFSET_MINUTES = 5`,
  `#64`) so a 02:00 Pass 1 write sits outside the active AC-charge window and avoids window-internal
  interlock collisions. For `PASS_2_EVENING`, `FUNC_FORCED_DISCHG_EN` is gated on
  `plan["export_worthwhile"] is True` (in addition to `exportable_surplus_kwh > MIN_EXPORTABLE_KWH`
  and a valid `export_window`), so unprofitable surplus never enables forced discharge (`#69`).
  `export_target_watts` remains **advisory telemetry only** (logged and published to HA status
  attributes) and is deliberately excluded from `WRITE_ALLOWLIST` until a hardware
  discharge-power register is proved and owner-approved for live Stage 2.
- `src/luxpower/stage2_interlocks.py` (`check_interlocks`, `enforce_interlocks`): enforces
  allowlist, plan freshness, active portal faults, the 25% forced-discharge floor, and
  window-internal write blocks.
- `src/luxpower/stage2_rollback.py` (`run_rollback_drill`, `DrillReport`, `ApprovalToken`,
  `issue_approved_change_set`, `execute_approved_change_set`): provides content-digest-bound
  owner approval tokens (`#93`, recording only mutated `changeset.changes` entries and rejecting
  tampered/mismatched plans) and executes the transactional `try ... finally` drill using a
  read-only snapshot source (`WManageReadOnlyClient`, snapshot callable, or snapshot dict), a
  `ChangeSet`, `stage2_interlocks.check_interlocks`, and an injected `writer(param, value)`
  callback:
  1. Capture `pre_snapshot`.
  2. Run `check_interlocks` and abort before any `writer` call if blocked (`aborted=True`).
  3. Apply each entry in `changeset.changes` via `writer`.
  4. Read back the post-write snapshot and compute `post_write_diff` against expected state
     (target writes plus all unchanged collateral registers).
  5. In `finally:`, unconditionally auto-revert attempted writes in reverse order when
     `auto_revert=True` (drill mode) or on any write exception or non-empty `post_write_diff`,
     then read back and compute `post_revert_diff` against `pre_snapshot`.
  6. Return a structured `DrillReport(pre_snapshot, post_write_diff, reverted, post_revert_diff, verified_clean, ...)`.

### Volatile-key ignore list

The following keys are non-byte-stable between reads of an unchanged inverter (defined in
`wmanage_readonly.VOLATILE_PARAM_FIELDS` and aliased as `stage2_rollback.VOLATILE_KEYS`) and are
excluded from `post_write_diff` and `post_revert_diff` while being recorded in
`DrillReport.volatile_ignored` when seen changing:

- `HOLD_TIME` — inverter hold-register clock timestamp
- `inverterRuntimeDeviceTime` — inverter runtime clock timestamp
- `valueFrame` — opaque packed register block embedding the ticking device clock

### Running the offline drill tests

```bash
uv run pytest -q tests/test_stage2_rollback.py
```

Run the full Stage 2 offline unit suite together with:

```bash
uv run pytest -q \
  tests/test_wmanage_readonly.py \
  tests/test_stage2_executor.py \
  tests/test_stage2_interlocks.py \
  tests/test_stage2_rollback.py
```
