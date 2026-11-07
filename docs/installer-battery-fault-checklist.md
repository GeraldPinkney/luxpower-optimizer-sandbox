# Battery / inverter fault — on-site checklist

> **Historical handoff: 18–19 Oct 2026.** The measurements, equipment and W000
> episode below are a snapshot of the original bank, not verified current values
> after the replacement and relapses. Obtain a fresh portal/HA reading and check
> the installed bank before sharing it. Only a qualified installer should work
> on the electrical equipment. The [outage lifecycle](outage-lifecycle.md) sets
> out the current documentation and owner-approval boundary.

The historical handoff below records observations made at the time and quotations
from the manufacturer's documentation. It is not evidence of present state.

## The system

| Item | Value |
|---|---|
| Inverter | LuxPower LXP 3.6K, serial `2232005016`, plant `23681` |
| Battery bank | 3 × HANCHU ESS `HOME-ESS-LV-3.2K` (LFP, 51.2 V, 63 Ah, 3.2 kWh each) |
| Bank nominal | 9.6 kWh (reported capacity 176 Ah) |
| Battery manufacture | 11-Nov-2024 |
| Battery wiring | Inverter ↔ **primary battery over CAN**; batteries ↔ batteries over **RS485** |
| Battery DIP (primary) | `6:ON`, `1-5:OFF` — the factory default and the setting HANCHU lists for LuxPower |
| Battery DIP (subordinates) | address bits `#1`–`#4`, with `#5` and `#6` OFF (unit 02 = `#1` ON; unit 03 = `#1`+`#2` ON) |

## The symptom

- Active inverter event: **`W000 — Communication failure with battery`**, opened
  **18 Oct 2026 04:33:27**, open at the time of this handoff (12th occurrence since July; previous ones self-cleared
  in 1.3–4.0 h).
- Inverter runtime: `warningCode 1`, `faultCode 0` (no power-stage fault), SoC frozen at **71 %**,
  battery voltage 54.0 V, `pCharge 0`, `pDisCharge 0`, `batPower 0`,
  **`bmsCharge false`, `bmsDischarge false`, `maxChgCurr 0 A`**, `tBat 0 °C`.
- Solar and house load still report normally — the inverter is running solar-only with no
  usable BMS link, so **the battery neither charges nor discharges and there is no battery
  backup**.
- Portal battery detail returns `totalNumber 0` / empty module list — the inverter cannot see
  any battery module.

## What to check, in this order

Work through it in order; each step removes one cause of the "external communication error"
that HANCHU's manual lists for this exact symptom.

1. **The inverter ↔ battery CAN link.** Confirm the cable runs from the inverter's battery/CAN
   port to the **CAN port of the primary battery** — not RS485, not a subordinate unit. HANCHU:
   *"the connection between the inverter and the battery must be connected to the CAN
   communication port of the battery, otherwise communication cannot be performed."* Reseat
   both ends; check for a partially-seated RJ45, a pin pushed back, or a cable that has been
   swapped with an RS485 lead.
2. **Every unit's indicators.** `RUN` green (running), `ALM` red (fault). A bank where one
   module is dark or alarming while the others run is the fault, not the inverter.
3. **Every unit's DIP switches** against the table above. A bank that has had a module replaced
   or added is the usual source of a duplicate or missing address.
4. **The RS485 chain between modules** — cables and port assignment, primary as master.
5. **Battery power state.** HANCHU's only documented reset on the battery is a **2-second long
   press of the power switch**. If a module appears off, that is the wake.
6. **Power cycle, in the documented order** — power **on**: primary first (`01`), then
   subordinates; power **off**: AC/battery breakers off first, *then* the power switch. The
   inverter manual is explicit: do not disconnect the battery, PV or AC input under load.
7. If everything above checks out, the remaining candidates are the battery BMS itself or the
   inverter's comms board — both warranty items.

## Do not

- Do not change the inverter's battery type away from lithium to make it charge without the BMS.
  That removes the cell-level protection on a 9.6 kWh LFP bank.
- Do not enable battery calibration while W000 is open. Calibration is an inverter-side periodic
  full charge that **depends on the BMS link**, and HANCHU's manuals document no battery-side
  calibration mode at all.
- Do not disconnect the battery, PV or AC input under load.

## Questions for the manufacturers

**HANCHU ESS** (support case recommended — the bank is 11 months old, and there are 12 recorded
W000 events since July):

1. For `HOME-ESS-LV-3.2K` × 3 in parallel with an LXP 3.6K: is `6:ON` the correct primary DIP
   setting for the LuxPower protocol, and are the subordinate addresses as listed above?
2. The bank reports `maxChgCurr 0 A` and `tBat 0 °C` to the inverter while W000 is open — is
   that the documented behaviour of a BMS whose CAN link has dropped, or evidence of a BMS fault?
3. Please supply the **RS485/CAN protocol document** for this model. Neither the user manual nor
   the quick install guide publishes a register map, so a local diagnosis is impossible without it.

**LuxPower** (their manual's W000 guidance is "check the cable, check the battery brand, then
contact us"):

1. Confirm the correct `battery brand`/lithium type code for HANCHU on this firmware, and whether
   a dongle firmware update is implicated in repeated W000s.
2. Is a remote inverter restart safe and supported on this unit, and would it be expected to
   clear a W000 that has been open 30+ hours?

## Evidence to attach

- Portal event export (W000 open 18 Oct 04:33, 12 prior occurrences with durations).
- Home Assistant history for `sensor.luxpower_battery_soc` (flat from 18 Oct 04:07 while
  `sensor.luxpower_solar_power` and `sensor.luxpower_home_consumption` keep updating).
- `logs/luxpower_param_snapshot.json` (inverter parameter snapshot; lithium type code `6`).
