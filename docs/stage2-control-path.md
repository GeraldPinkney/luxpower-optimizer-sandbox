# Stage 2 — Control Path Capability Assessment (TASK-13)

Read-only investigation, 17 Oct 2026. No inverter was contacted and nothing was written.

**Question:** how can the optimizer's plan be executed on the inverter, changing only
`ac_charge_enable` and `ac_charge_window`?

**Answer:** the local dongle interface (TCP/8000, LuxPower proprietary framing) is the only path
that is independent, documented, and under our control. The cloud API is write-capable but shares
an account and is undocumented for writes. The HACS integration is a wrapper around the same local
dongle path and adds a dependency inside Home Assistant.

---

## What exists in Home Assistant today (probed)

| Check | Result |
| :--- | :--- |
| `luxpower` config entry | **none** |
| LuxPower custom component | **none** (device manufacturers list has no integration) |
| Services matching charge / export / inverter / modbus | **none** |
| LuxPower device present | `LuxPower Inverter` (Hybrid Solar Inverter), identifiers `[["mqtt","luxpower_inverter_2232005016"]]` |
| What that device is | the MQTT bridge published by our own `luxpower_ha_sync.py` — **telemetry only, no control** |

Conclusion: there is no working control path in HA today. Anything that assumes HA can command the
inverter is wrong until an integration is installed or we drive the dongle ourselves.

---

## Candidate 1 — Local dongle, TCP/8000 (recommended)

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

## Candidate 2 — Cloud WManage API (viable fallback)

Evidence: `joyfulhouse/pylxpweb` states **"Control Operations: Read and write inverter parameters,
enable quick charge, set SOC limits"** against the LuxPower web monitoring API, and lists
`https://eu.luxpowertek.com` as the European endpoint — the same host our `luxpower_watch.py` already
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

## Recommendation

1. **Primary: local dongle TCP/8000**, stdlib implementation, register map taken from the official
   specification and cross-checked against `ant0nkr`'s constants and `luxmodbus`.
2. **Fallback: cloud WManage API**, used only if the dongle path fails S2.3's read-only verification.
3. **Reference only: the HACS integration** for register semantics and automation patterns.
4. Both paths get **read-back verification**, and where possible a **second, independent** view
   (cloud/app) that the write actually applied.

## Blockers before any write code can be written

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
