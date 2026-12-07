# New Era NE-1000 syringe pumps - `newera.ne1000`

> **Experimental.** Nobody has run this driver against a pump. It was written from the
> manufacturer's manual (NE-1000 Multi-Phaser user manual, publication #1200-01, firmware V3.923,
> 2016) and from open-source drivers whose authors used real pumps. It is tested against byte
> sequences quoted from those sources and against its own emulator, which was written from the same
> manual - so a misreading of the manual can be in both. Work through [Before you trust this
> driver](#before-you-trust-this-driver) with the pump on the bench, a syringe of water and a
> beaker, before you rely on it - and report what you find.

Source: `src/labmux/drivers/newera.py` (driver `Ne1000SyringePump`, emulator `Ne1000Emulator`).
Tests: `tests/test_driver_newera.py`.

## The instrument

The NE-1000 is a single-syringe pump: a stepper motor drives a pusher block along a lead screw, and
the syringe's plunger is clamped to the block. It infuses (pushes) and withdraws (pulls) at a set
rate until a set volume has moved, and it computes rates and volumes from the syringe's inside
diameter, which it has to be told. It cannot sense where the plunger is; it only counts what it has
pumped since its counters were last cleared. It detects a stalled motor and raises an alarm.

The pump runs a stored *pumping program* of up to 41 phases; RUN starts it at phase 1. The same
RS-232 protocol is used by other New Era pumps (NE-300, NE-1002X, NE-1010, ...), but this driver was
written for, and its tests describe, the NE-1000 with firmware V3.923. Treat any other model or
firmware as untested.

In labmux the pump offers the standard `syringe_pumping` capability:

| labmux | what it does |
|---|---|
| `withdraw(volume_ml, flow_rate_ml_min)` | one stroke pulling liquid in; returns the new fill level (`syringe_contents_ml`) and the volume the pump counted (`delivered_ml`) |
| `infuse(volume_ml, flow_rate_ml_min)` | one stroke pushing liquid out; same result |
| `stop_syringe()` | stops the plunger where it is (also what emergency stop and job cancellation do) |
| `syringe_volume_ml` | capacity of the syringe, from the options |
| `syringe_contents_ml` | what the driver has counted since the level was declared; **null while unknown** |
| `declare_syringe_contents(contents_ml)` | device-specific: an operator states what the syringe holds now (moderate risk: needs approval). Changes nothing in the pump; asks it for its counters (`0DIS`) |

`home_syringe` is not offered: the pump has no home sensor.

### What the fill level means, and when it is unknown

The driver counts each stroke with the pump's own dispensed-volume counter, starting from a level
someone declared: `initial_contents_ml` in the options or `declare_syringe_contents`. The option is
used once, by the first connect that succeeds - also when earlier attempts got no answer because
the pump was switched off, but not when one of them found the pump running or in alarm. The count
is **null** - unknown - until a level is declared, and becomes null again

* after any alarm (stall, power loss, ...),
* after any stroke that failed or timed out once RUN had been sent,
* when a stroke finds the pump running: someone has started it at the keypad,
* when the pump no longer reports the syringe diameter of the configuration,
* when the pump's counters no longer read what the driver last read - someone ran the pump from
  its keypad since the last stroke, since the connect or since the level was declared (the
  Start/Stop key runs the program in the pump, which is the last stroke) - and
* after every reconnect, because someone may have used the keypad in between.

The diameter and the counters are checked at the start of every stroke, which is refused before
anything moves if they are not as expected; reading `syringe_contents_ml` itself sends nothing to
the pump.

`declare_syringe_contents` reads the counters (`0DIS`) at the moment of the declaration, so that
whatever the plunger did before is covered by the declared level and whatever it does afterwards is
noticed. If the pump does not answer that query, nothing is declared and the command fails; if it
answers with an alarm, the level is unknown, as after any alarm - declare it again.

A stroke that is refused before RUN - a setting the pump does not take, a stop that arrives while
the stroke is being prepared - leaves the level as it was. A cancelled stroke is counted with what
the pump's counter shows, provided the pump confirmed that it stopped.

While the level is known, a withdraw that does not fit into the free volume and an infuse of more
than the syringe holds are refused before anyone is asked to approve them, and again by the command
itself, so that a script that uses the driver without a lab gets the same refusal. While it is unknown,
strokes are checked against the syringe's capacity only, as the capability says - the plunger can
then run into the end of the syringe, which the pump reports as a stall.

### What the driver cannot see

* **Which syringe is installed.** It knows the diameter and capacity in the configuration, writes
  the diameter to the pump on connect and asks the pump for it before every stroke. A syringe that
  was changed without touching the pump's diameter setting looks the same to it.
* **A rate changed at the keypad during a stroke** (the pump allows that): the stroke just takes
  longer or shorter. Only a stroke that misses its time limit is noticed.
* **A plunger moved without the motor.** With the white drive-nut button pressed the pusher block
  slides freely (that is how a syringe is loaded), and no counter moves. The same goes for
  everything that happened before the device was connected: `initial_contents_ml` is taken as true
  at the moment of the connect. From then on, movement by the motor shows in the pump's counters,
  which the driver compares at the start of every stroke - unless someone also clears the counters
  at the keypad and they read zero before.
* **A program changed at the keypad** (another function in phase 1 or 2), until the stroke that it
  spoils. With another function in phase 1 the pump refuses the stroke's rate or volume (`?NA`)
  before anything moves; with another function in phase 2 it runs on after the volume, and the
  driver stops it at the next poll. Either way the hint says to reconnect, which writes the program
  again.
* **Whether the pump moves liquid or air**, and where its line leads.

## Wiring and line settings

RS-232 through the rear socket labelled **To Computer** (RJ-11). New Era's cable CBL-PC-PUMP-7 goes
to a DB-9 serial port (pin 2 receive, 3 transmit, 5 ground - manual sec. 12.2); a USB-serial
adapter works the same way. Further pumps are daisy-chained from **To Network** to the next pump's
**To Computer**; every pump in the chain must be powered and needs its own address.

Line settings (manual sec. 10.2): 8 data bits, no parity, 1 stop bit, no flow control. Baud rate
300, 1200, 2400, 9600 or 19200, set on the pump (Setup, after the address `Ad:nn`). The driver's
default is 19200, what the manual calls the default communications setting (sec. 8.9); many pumps
in the field run at 9600 - check the display and set `baudrate` if so. Every pump on one line must
use the same baud rate.

The driver declares these settings (`Ne1000SyringePump.transport_defaults`) and labmux applies them
to the device's `transport:` section, so a configuration needs only `type` and `port` - and
`baudrate`, if the pump is not set to 19200. Whatever the section says wins. Through a
serial-to-Ethernet bridge (`type: tcp`) only the terminators and the time-out apply; the line
settings are then those of the bridge.

## Configuration

```yaml
devices:
  pump_1:
    driver: newera.ne1000
    name: Syringe pump, left
    notes: B-D 60 mL plastic syringe. Outlet goes to the reactor inlet.
    transport:
      type: serial
      port: /dev/ttyUSB0
      # baudrate: 9600       # only if the pump's Setup shows it; the driver's default is 19200, 8N1
    options:
      address: 0                  # 'Ad:00' on the pump
      syringe_diameter_mm: 26.59  # B-D 60 mL, manual sec. 12.7
      syringe_volume_ml: 60
      initial_contents_ml: 0      # omit if nobody knows; declare it later
    identity:
      model: NE1000               # from VER; the protocol reports no serial number
    limits:
      infuse: {flow_rate_ml_min: {max: 5}}
```

Options:

| option | default | meaning |
|---|---|---|
| `address` | 0 | pump address 0-99; sent with every command, checked in every reply |
| `syringe_diameter_mm` | required | inside diameter, 0.1-50 mm, at most 4 digits (`26.59`, `4.699`); written to the pump on connect if it differs, and compared with the pump's setting before every stroke |
| `syringe_volume_ml` | required | capacity, at most 140 mL |
| `initial_contents_ml` | unset | fill level at the first connect that succeeds; never used again after that |
| `reply_timeout_s` | 1.0 | wait for each reply (every command answers at once). A stop asks up to three times; the three share nine tenths of the lab's `stop_timeout_s`, so with a silent pump and a long `reply_timeout_s` the later ones wait less, or are not sent (see "Stopping") |
| `poll_interval_s` | 0.5 | status poll during a stroke (at least 0.2 s) |
| `stroke_margin`, `stroke_margin_s` | 0.25, 10 | a stroke may take `volume / rate * (1 + margin) + margin_s` before the driver stops the pump and fails it |
| `time_scale` | 1.0 | simulation only: speed of the emulated pump; ignored with a real pump. Defaults to the lab's `simulation: time_scale` |

The flow-rate range of `withdraw` and `infuse` is narrowed to what the syringe allows: the
cross-section times the pusher block's speed range of 0.004205 cm/hr to 5.1005 cm/min (manual
sec. 12.5; this reproduces the table in sec. 12.7, e.g. 23.35 uL/hr to 28.32 mL/min for a B-D 60 mL
syringe). `volume_ml` is narrowed to the syringe's capacity. Site `limits:` can narrow further.

A rate is sent with four digits. At the two ends of the range, rounding to four digits would leave
it - the fastest rate of a B-D 10 mL syringe is 500.48 mL/hr, which rounds to 500.5 - so there the
driver sends the next number inside the range (`500.4`, the figure in the manual's table). Whether
the pump would take `500.5` is on the checklist.

Several pumps on one line share one transport; give each device its own `address`. The driver holds
the line for each request and its reply. Every reply carries the address of the pump that sent it,
so a reply that another pump on the line sends late - to a request of its own driver, which had
given up waiting - is skipped, and the driver goes on waiting for its own pump's reply for the rest
of the time limit. Only if none comes does the request fail (`communication_error`, "comes from
address n").

## What goes over the wire

Requests are `<address><command><CR>`, always with the address, also when it is 0. Replies are
`<STX><address><status>[<data>]<ETX>` (manual sec. 10.2.2). The driver reads to ETX, takes only a
reply that carries its own pump's address, decodes the status, and checks that the data has the shape the
command can return (nothing, a number, a number with units, a direction, a phase number, the
counters, the version). Numbers are at most 4 digits and a point, at most 3 decimals (sec. 10.2.1);
the driver picks units so that every number it sends is below 1000, and refuses a value it would
have to round by more than 0.5 %.

The replies in the transcripts below are built from the manual's grammar, not recorded. The only
reply in the tests that was captured from a real pump is a counter line from a third-party log,
`10SI0.000W20.00ML` (a pump at address 10).

### Connect

Address 0, B-D 60 mL syringe. Diameter and volume unit are set only when they differ, because
every setting is written to the pump's non-volatile memory.

```text
0          -> 00A?R            reset alarm after power-up: reported once, acknowledged by the reply
0          -> 00S
0VER       -> 00SNE1000V3.923  identity: model NE1000, firmware 3.923
0DIA       -> 00S14.43         differs from the options, so:
0DIA26.59  -> 00S              (also clears the pump's counters)
0DIA       -> 00S26.59
0PHN2      -> 00S              the one-stroke program: phase 2 ...
0FUNSTP    -> 00S              ... is a stop,
0PHN1      -> 00S              phase 1 ...
0FUNRAT    -> 00S              ... is a rate phase, and stays selected
0VOL       -> 00S5.000ML       volume unit: UL for syringes under 1 mL, ML otherwise
0DIS       -> 00SI0.000W0.000ML   the counters as they are now: the first stroke compares them
```

Phase 2 as a stop is what makes the pump stop after one stroke. Without it, a program left in the
pump by someone else would carry on (manual sec. 12.4: "Pump doesn't stop after dispensing a set
volume"). **This overwrites any pumping program stored in the pump.**

The program is written *before* the volume unit is asked for: `RAT` and `VOL` are "applicable only
with Rate Data Functions" (sec. 10.4.1), so on a pump whose selected phase is a stop or a pause even
the query would be refused.

If the unit is not the one the driver uses (the pump picks uL for diameters up to 14 mm, sec. 7.1.1):

```text
0VOL       -> 00S0.000UL
0CLDINF    -> 00S              at the keypad the unit changes only while the counters read zero
0CLDWDR    -> 00S              (sec. 7.1.2); whether VOL ML insists on that is not documented
0VOLML     -> 00S
0VOL       -> 00S0.000ML       read back
```

The counters (`0DIS`) are read after this, as the last exchange of the connect.

A pump with a firmware upgrade is expected to answer `VER` with an `X` after the model
(`NE1000XV3.923`, `NE1000X2V3.923`): that is how NESP-Lib, a driver written against real pumps,
parses it; the manual lists the upgrades (sec. 12.3.8) but gives no example. The driver reports it
as `firmware_upgrade` (`X`, `X2`) next to `model` and `firmware`.

The identity from `VER` is compared with the device's `identity:` in the configuration right
there, before the driver changes anything: on a mismatch the connect fails, and the pump gets no
`STP`, no diameter and no program. If the pump is paused at connect, `0STP` (after `0VER`) cancels
the pause; if it is running, the driver refuses to take it over without asking `VER` (after a power
cut a pump in Power Failure mode restarts its program by itself, manual sec. 8.1). Any alarm other
than the reset alarm makes the connect fail with that alarm. `describe_device` lists all this,
before anyone connects, under `connect_effects`, and `labmux check --connect` shows it before it
asks for confirmation.

The connect runs whenever labmux connects the pump: when the lab starts, when an operator
reconnects it, with `labmux check --connect`, and when an operator resets an emergency stop that
was engaged when the lab started (a lab that starts under an engaged stop connects nothing; the
reset connects what it held back). Each time, the diameter and the program above are written.

### `infuse(5.0, 20.0)`

`withdraw` is the same with `WDR` and status `W`.

```text
0            -> 00S            must be stopped (paused: 0STP first, so RUN cannot resume an old run)
0DIA         -> 00S26.59       still the diameter of the configuration? The keypad can change it
0DIS         -> 00SI0.000W0.000ML   the counters: do they read what the driver read last?
0PHN         -> 00S01          phase 1 selected? Otherwise 0PHN1, and asked again
0CLDINF      -> 00S            clear the infused-volume counter
0RAT         -> 00S600.0MH     what does phase 1 hold? Here: another stroke. Only what differs
0VOL         -> 00S12.50ML     from this stroke is sent, because the pump writes every setting to
0DIR         -> 00SWDR         its non-volatile memory
0DIRINF      -> 00S
0RAT20.00MM  -> 00S            UM, MM, UH or MH: the unit that gives the largest number below 1000
0VOL5.000    -> 00S
0RAT         -> 00S20.00MM     read back after any set; RUN is not sent unless all three match ...
0VOL         -> 00S5.000ML
0DIR         -> 00SINF
0DIS         -> 00SI0.000W0.000ML   ... the counter of the stroke reads zero, and the status is still S
0RUN         -> 00I            the status must be I (W for a withdraw), or S for a stroke already over
0            -> 00I            every poll_interval_s: status ...
0DIS         -> 00II2.500W0.000ML   ... and the counter, reported as job progress
0            -> 00S            stopped: phase 1 delivered its volume, phase 2 stopped the program
0DIS         -> 00SI5.000W0.000ML   the result: 5.000 mL delivered
```

Why the questions at the start, and the one before RUN:

* The pump's counters change only when the motor moves the plunger. If they do not read what the
  driver read last - at the end of the stroke before, after its own stop, at the end of the connect
  or when the level was declared - someone has used the pump meanwhile: the Start/Stop key runs the
  program in the pump, which is the last stroke. The stroke is refused (`interlock`, "someone used
  the pump without the driver") and the fill level becomes unknown. While the level is unknown
  anyway, nothing is compared.
* The stroke is judged by its counter, so RUN is not sent unless that counter reads zero after
  `CLD`; and the status in that last reply shows once more that the pump is still stopped - RUN on a
  pump that someone paused meanwhile would resume whatever was paused.
* `RAT`, `VOL` and `DIR` go to the *selected* phase, while RUN starts phase 1, and "during a Pumping
  Program's operation, the currently selected Phase can change automatically" (sec. 10.4.1).
  Whether the selected phase is 1 again when the program has stopped, the manual does not say; the
  keypad can select any phase too. Settings sent to another phase would read back correctly while
  RUN ran phase 1 with whatever it still held.
* The diameter decides how far the plunger travels for a volume: 50 mL are 90 mm in a B-D 60 mL
  syringe and 306 mm at the 14.43 mm of a B-D 10 mL syringe. The keypad can change it whenever the
  program is not operating (sec. 7.1). If it differs, the stroke is refused (`interlock`) and the
  fill level becomes unknown; a reconnect writes the configured diameter again.
* A volume is sent as a bare number (`0VOL5.000`), which the pump takes in its own volume units,
  and the keypad can change those too (sec. 7.1.2). If the answer to `0VOL` carries the other unit,
  no number is sent and the stroke is refused (`interlock`, "the pump counts volumes in UL"); a
  reconnect sets the units again.

"All data changed from RS-232 is stored in the non-volatile memory" (manual sec. 10.4), and the
manual gives no figure for how many writes that memory takes. The driver therefore asks what phase
1 holds and sends only the settings that differ; a setting counts as held only if it is exactly the
number and unit the driver would send. The same stroke again is just

```text
0CLDINF -> 00S    0RAT -> 00S20.00MM    0VOL -> 00S5.000ML    0DIR -> 00SINF    0DIS -> ...    0RUN -> 00I
```

and a loop that alternates withdraw and infuse with one volume and one rate writes the direction
only. Whether clearing the counter (`CLD`) is a write to that memory is not documented; it is sent
for every stroke. Connect writes the two-phase program every time (four settings). For protocols
with a very large number of *different* strokes, ask the vendor about the memory.

How a stroke is judged: by the counter, not by the status alone. Status `S` with less than the
volume counted is a stroke that someone stopped: it ends with `stopped` (see "Stopping"). A counter *above* the volume - at any poll or at
the end - is a pump that runs past what it was sent (the volume was taken as 0, which means "pump
continuously", sec. 6.7.1; phase 1 still held another stroke; phase 2 no longer stops the program):
the driver stops it at once and fails the job. A read-back of `0.000` is never accepted for a
volume that was sent, and the driver itself never sends a volume of 0: the capability refuses it,
and so does the command when a script calls it directly. A stroke that does not finish in time is
stopped and fails with a time-out.

### Stopping

`stop_syringe()`, cancelling a stroke, the emergency stop and every failed stroke send `0STP`. The
stop counts as confirmed when a reply shows status `S` (stopped) or `P` (paused) with no data, or
with `?NA` (what a pump that is already stopped may answer). Any other answer does not confirm it,
and STP is sent again, up to three times in all:

* an alarm - that reply acknowledged the alarm, STP was taken as not carried out;
* a status that says the pump is moving, `?IGN` ("ignored due to a simultaneous new Phase start") or
  `?COM`;
* no reply from this pump in time (a reply from another pump on the line does not count), or bytes
  that cannot be read.

The reason for repeating: the pump "will not accept any further communications until the current
command has been processed" (sec. 10.2). A stop is often sent right after a request whose reply
never arrived - that is why the stop is being sent - and then the STP can be lost, with the late
reply to the earlier request arriving in its place. Repeating STP does no harm: the first pauses
the program, the second resets it, a third finds the pump stopped.

The attempts share nine tenths of the time the lab gives a stop (`safety.stop_timeout_s`, 10 s by
default). Each STP waits for its reply at most `reply_timeout_s` and at most what is left of that
time. After an unanswered STP the transport first waits for the line to fall silent
(`resync_settle_s`, 0.2 s) before it sends the next one, and that wait is counted as used. Once the
time is used up no further STP is sent, and the stop fails with the last answer it got and "does
not allow another attempt" - reported by the driver rather than cut off by the lab.

After a stroke that went wrong the driver also reads the counter (`0DIS`). That reply carries the
status once more; if it says the pump is moving although a reply had confirmed the stop, the pump
is stopped again.

A pump that was stopped during a stroke is left *paused* (the 'Pumping' LED blinks) until the next
stroke or the next stop resets its program. Pressing Start/Stop at the pump meanwhile resumes the
rest of the stroke.

A stroke that a stop ends never returns a result. Under a lab its job ends as *cancelled* with the
code `stopped` (labmux's `CommandStoppedError`), whether the lab ended it (a `stop_syringe` or a
stop of the device while it ran) or the stroke noticed it first: a status poll that finds the pump
paused, or a pump that is stopped with less than the volume counted (someone pressed Start/Stop at
the keypad). The driver then sends STP and reads the counter as after any failed stroke, and the
error carries the same `details` (below).

A stop that arrives while a stroke is still being prepared - its settings are on their way, RUN is
not - keeps the stroke from starting: the stroke ends with `stopped`, "the pump was told to stop
while the stroke was being prepared. RUN was not sent." Nothing has moved, and the fill level stays
as it was.

A stroke can be refused before RUN - the stroke itself has moved nothing then. Where the level
becomes unknown, it is because of what the driver found, not because of the refusal:

| what the driver found | error | fill level afterwards |
|---|---|---|
| the stroke does not fit the syringe by the driver's count | `interlock` | unchanged |
| the pump is not stopped at the start, or no longer stopped just before RUN: someone runs it | `interlock` | unknown |
| another syringe diameter than the configuration's | `interlock` | unknown |
| other volume units than the ones set at connect | `interlock` | unchanged |
| the counters do not read what the driver read last | `interlock` | unknown |
| a stop arrived while the stroke was being prepared | `stopped` (job cancelled) | unchanged |
| phase 1 cannot be selected; a setting or the cleared counter does not read back as sent | `device_error` | unchanged |
| the pump refuses a setting (`?NA`, `?OOR`, ...) | `device_error` | unchanged |
| the pump answers with an alarm | `device_error` | unknown |
| no reply, or one that cannot be read | `timeout`, `communication_error` | unchanged |

### Errors and alarms

`?` (not recognised), `?NA` (not applicable now), `?OOR` (out of range), `?COM` (bad packet) and
`?IGN` (ignored) become a `device_error` with the code in `details.device_code`. An alarm (`A?R`
reset, `A?S` stall, `A?T` Safe-mode time-out, `A?E` program error, `A?O` phase out of range) is a
`device_error` too and makes the fill level unknown. Its message names the command the alarm came
in answer to and says that this command "is taken as not carried out" - the reading of other
drivers, which the manual does not spell out (see the checklist). The driver never repeats RUN.

When anything goes wrong once RUN has been sent - an alarm, a reply that cannot be read, no reply,
the wrong direction in the reply to RUN, a status the stroke should not have, too much or too
little counted, the time limit, a stop (above), or a fault in the software itself - the driver
sends STP and reads the counter. A fault in the software is then passed on as it is, with the fill level unknown;
everything else fails the job with

| `details.` | |
|---|---|
| `requested_ml` | the volume of the stroke |
| `delivered_ml` | what the pump's counter shows after the stop; null if it could not be read or cannot be trusted |
| `syringe_contents_ml` | always null: the level is unknown after a failed stroke |
| `pump_stopped` | true if the pump confirmed the stop, false if it did not |

Such an error is never `retryable`, also when it is a `timeout` or a `communication_error`: the
same request would pump the whole volume again, on top of what `delivered_ml` shows. The hint of a
`timeout` or `communication_error` then ends with "The stroke had been started: do not repeat it as
it was." A time-out *before* RUN - nothing has moved - stays retryable.

**If the pump did not confirm the stop**, the stroke fails with `outcome_unknown` (labmux's
`OutcomeUnknownError`): its message names both what went wrong with the stroke and what the pump
answered to STP (`details.stroke_error`, `details.stop_error`), and its hint says that the pump may
still be moving and that a person must look at it now. The lab then takes the device out of
service until an operator has reconnected it; its job error says in the lab's words that the pump
may still be acting, and its hint keeps the driver's advice (the Start/Stop key) ahead of the
lab's own.

A reply that does not start with STX, has no ETX within the time limit, cannot be decoded, or has
the wrong shape for its command is a `communication_error`, and so is a reply from another address
that is not followed by the pump's own; nothing more is sent in that request, except the stop
described above. The transport drops stale input before each request, and after an exchange that
was cut short it waits until the line has been silent for `resync_settle_s` (0.2 s) before it
writes again, so a reply that arrives after its exchange gave up is dropped - unless it arrives
later than that, after the next request was sent, in which case the shape check catches it (except
where both replies are status-only) and the queries before RUN confirm the settings.

A pump that does not answer at all gives a `timeout` whose hint lists the causes: power, cable,
baud rate, address - and a pump that was left in Safe mode (see below).

## Not implemented

* **Safe mode** (length + CRC-16 framing and the communications watchdog, manual sec. 10.2.3). It is
  the better choice for unattended use - a dead controller stops the pump - but it needs a heartbeat
  and a reader for unsolicited alarm packets, which the transport layer does not offer yet. What a
  pump in Safe mode does with the driver's Basic-mode packets is not documented: if it answers in
  Safe framing, the driver recognises that and says so; if it stays silent, the connect times out,
  and the hint names Safe mode among the causes (as the manual's troubleshooting section does,
  sec. 12.4). Either way, send the pump `02 08 53 41 46 30 55 43 03` (manual sec. 10.2.2) from a
  terminal program to return it to Basic mode.
* Pumping programs beyond one rate phase, purge (`PUR`), changing the rate during a stroke,
  `RAT C` / `RAT I`, events, TTL I/O, buzzer, keypad lock-out, `*ADR` (address and baud changes), the
  dual / reciprocating modes and the network command burst (whose replies collide by design).
* Raw command passthrough. Every byte the driver sends is built from typed, range-checked numbers.

## The emulator

`Ne1000Emulator` plays the pump in Basic mode: address filter, reset alarm, `DIA` with its unit rule
and counter reset, a pumping program whose phases each hold a rate, a volume and a direction, `PHN`
selecting the phase that `RAT`, `VOL`, `DIR` and `FUN` refer to, `RAT` with the syringe's rate
limits, `RUN` (phase 1), `STP`, `DIS`, `CLD`, `VER`, the `?NA` rules, and dispensing in (scaled)
time - which goes on past the volume unless phase 2 is a stop. It shares no code with the driver's
parser. `simulate: true` runs the real driver against it.

It was written from the same manual as the driver, so it proves little about the pump. Where the
manual and the other sources leave a point open it therefore has a switch, and the driver's tests
run against both settings:

| switch | settings | the open point |
|---|---|---|
| `stop_when_stopped` | `status`, `not_applicable` | STP on a stopped pump answers `00S` or `00S?NA` |
| `large_numbers` | `integer`, `trailing_point` | values of 1000 and more are printed `1500` or `1500.` |
| `address_digits` | 2, 1 | `00S` or `0S` for addresses below 10 |
| `phase_digits` | 2, 1 | the `PHN` query answers `01` or `1` |
| `power_up_alarm` | true, false | the first command after power-up is answered `A?R`, or the alarm was acknowledged before |
| `alarm_data` | false, true | an alarm reply to a query carries the data as well |
| `alarm_blocks_command` | true, false | the command that is answered with an alarm is not carried out, or is |
| `selected_phase_follows_program` | false, true | after a run phase 1 is selected again, or the phase where the program ended |
| `settings_on_any_phase` | false, true | `RAT` and `VOL` on a phase without a rate function answer `?NA`, or are stored |
| `settings_while_paused` | `refused`, `accepted` | a paused program counts as "operating" (sets answer `?NA`), or a set is taken and resets it |
| `units_need_cleared_counters` | false, true | `VOL UL` / `VOL ML` work at any time, or only while both counters read zero |
| `commands_while_busy` | `carried_out_late`, `dropped` | a command sent before the reply to the one before is carried out late, or lost |
| `safe_mode_basic_packets` | `com_error`, `ignored` | a pump in Safe mode answers a Basic packet with `?COM` in Safe framing, or not at all |

Test hooks inject stalls, alarms at a given command, late replies and arbitrary bytes. Not
modelled: `RUN` with a rate of zero answers `?OOR` in the emulator, which is a guess - the driver
never sends it, because a rate must be inside the syringe's range and is read back before RUN.

## Protocol notes

`src/labmux/drivers/newera.py` cites the manual by section and, where the manual is silent, these
notes (`finding F27`, `F28`). They come from the protocol research done before the driver was
written. They rest on the NE-1000 Multi-Phaser user manual (publication #1200-01, firmware
V3.923), on the open-source drivers NESP-Lib (`nesp-lib-py`) and NIST AFL-automation
(`NE1kSyringePump.py`), and on LabMCP's `labmcp-new-era` package.

### F24

**Link, addressing, status and alarms** (manual sec. 8.9, 10.1-10.3). RS-232 8N1, no flow
control, 300 to 19200 baud. The manual calls "Address Mode, Address 0, and 19,200 baud rate" the
default communications setting; NESP-Lib and AFL default to 9600, which many pumps in the field
use. Up to 100 pumps on one line, addresses 0-99; a pump ignores commands for other addresses.
The pump takes no further command until it has answered the current one. Status letters and
alarm types are those of sec. 10.2.2; error data `?`, `?NA`, `?OOR`, `?COM`, `?IGN` (sec. 10.3).
"When an alarm occurs, the alarm must be acknowledged before any data is changed or the pump is
started" - acknowledged by any valid command, whose reply carries the alarm. That the command
which receives the alarm was not carried out is how NESP-Lib and LabMCP read this, not a sentence
of the manual. Every reply seen in drivers and logs has a two-digit address.

### F26

**Commands** (manual sec. 10.4). Every setting changed over RS-232 is stored in non-volatile
memory, except a rate changed while pumping. `DIA` sets the syringe diameter (0.1-50.0 mm), picks
the volume units (up to 14.0 mm uL, above mL) and clears the dispensed-volume counters. `PHN`
and `FUN` program the phases, `RAT`, `VOL`, `DIR` set rate, volume and direction, `RUN` starts
(not while an alarm exists), `STP` pauses a running program and, sent again, resets it to phase
1. `DIS` reports the infused and withdrawn volumes, `CLD` clears one counter. `VER` answers
`NE<model>V<n>.<nnn>`, e.g. `NE1000V3.923`; NESP-Lib also accepts an `X<n>` part after the model.

### F27

**Numbers and example exchanges** (manual sec. 10.2.1, 12.5, 12.7). A number has at most 4 digits
and one point, at most 3 digits after it. The pump prints `0.000` and `20.00` (an AFL log); how
it prints 1000 and more is not documented. Rate limits follow from the syringe: linear speed
0.004205 cm/hr to 5.1005 cm/min times the plunger area, which reproduces the manual's table. The
research's example exchanges (`0RUN` answered `00I`, `0STP` while pumping answered `00P`,
`0DIS` answered `00SI5.000W0.000ML`) are built from the manual's grammar; the one captured from a
pump is a reply from address 10 in an AFL log.

### F28

**Safe defaults and open points.** Read a reply up to ETX (it has no line feed); wait about 1 s
for it (the manual gives no figure; AFL uses 0.5 s); one command at a time; never send RUN again
after a time-out without asking the status first. On connect, query the status twice (the first
reply after power-up may be the reset alarm `A?R`), then `VER` and the settings. Report every
alarm other than the reset alarm instead of clearing it silently. Set `DIA`, then the volume
units, rate, volume and direction, reading each back; program phase 2 as a stop (the manual's
troubleshooting note, sec. 12.4). Poll the status at 5 Hz or slower, and do not re-send
unchanged settings, since every set is written to non-volatile memory. Open: the reply to `STP`
when already stopped (status only or `?NA`), the reply to `RUN` at a zero rate, whether data can
follow an alarm status, the text of values of 1000 and more, whether the reply address always has
two digits, and the factory baud rate.

### F35

**Injection through parameters.** The protocol ends a command with CR and the pump strips spaces
and changes case (`r u n` is `RUN`), so a value that reaches the wire unchecked could carry a
second command. The driver builds every command from checked numbers and fixed words only.

## Before you trust this driver

Record a serial log (for example with `interceptty` or a second adapter on a Y-cable) of a connect, a
withdraw, an infuse and a stop, and compare it with the transcripts above and with
`tests/test_driver_newera.py`. Every point below is an inference - from the manual's grammar, from
other people's code, or from a sentence that can be read two ways - that only a pump can settle.
Check, and report:

Line and framing

- [ ] **Baud rate**: which rate the pump's Setup shows out of the box (the manual implies 19200;
      other drivers default to 9600).
- [ ] **Reply address**: two digits for addresses below 10 (`00S`), as every log so far shows, or
      one (`0S`)? The driver accepts both.
- [ ] **Number formats**: does the pump accept `5.000`, `20.00MM`, `600.0MH`, `60.00UH`, and print
      read-backs (`0RAT`, `0VOL`, `0DIA`) that the driver accepts? It compares rate and volume
      within 0.1 % and the diameter within 0.0005 mm.
- [ ] **Numbers of 1000 and more**: how does the pump print them (`1500`, `1500.`)? The driver never
      sends one and accepts both when reading. What the pump does with a fifth digit is unknown; the
      driver never sends one.
- [ ] **Version**: what does `VER` return, in particular on a pump with a firmware upgrade
      (`NE1000XV...`, `NE1000X2V...`)?

Alarms and errors

- [ ] **Alarm means "not carried out"**: after an alarm reply, was the command really not executed?
      This is how other drivers read the manual; the manual says only that an alarm "must be
      acknowledged before any data is changed or the pump is started". Check with a `DIA` set
      answered by `A?R` after a power cycle, then a `DIA` query. The driver behaves safely under
      both readings (it sends STP after an alarm in answer to RUN, and STP again after an alarm in
      answer to STP), and its error message says "taken as not carried out".
- [ ] **Data after an alarm**: does an alarm reply ever carry data (`00A?R...`)? The driver tolerates
      it.
- [ ] **Power Failure mode**: with 'PF' on in Setup, what does the first status query after a power
      cut answer - the reset alarm and then `I` or `W`? The driver refuses to connect to a running
      pump.
- [ ] **Stall**: block the outlet of a water-filled syringe at a low rate. Is the next status reply
      `A?S`, and is the program paused afterwards? (Do this rarely: stalling wears the drive nut,
      manual sec. 7.8.)

The program and its phases

- [ ] **Program set-up**: do `PHN2`, `FUNSTP`, `PHN1`, `FUNRAT` answer status-only, and does the pump
      then stop after one stroke? Does `FUNRAT` on a phase that already is a rate phase change its
      rate, volume or direction?
- [ ] **Selected phase after a stroke**: what does `0PHN` answer once a stroke has finished - `01`,
      `1`, or `02`, the stop phase where the program ended? After a stroke stopped half way? The
      driver asks before every stroke and sends `PHN1` if needed.
- [ ] **Rate and volume on a phase that is not a rate phase**: after `0PHN2` (the stop), do `0VOL`
      and `0RAT` answer `?NA`? This is why connect writes the program before it asks for the unit.
- [ ] **Settings while paused**: the driver cancels a pause with STP before changing settings. Is a
      paused program "operating" (sets refused with `?NA`), or does a set reset it?
- [ ] **Reply to RUN**: is the status in the reply already `I` / `W` - what the manual's grammar
      suggests; no log of it has been seen - or still `S`? The driver accepts `S` and lets the
      counter decide; it stops the pump on any other status.

Volumes, units and counters

- [ ] **Volume unit**: with a syringe of 14 mm or less and 1 mL or more (B-D 5 mL, 12.06 mm), does
      `0VOLML` switch the unit, also while a counter is not zero, and does the unit stay when the
      diameter is set again later?
- [ ] **Counters**: does `CLD INF` / `CLD WDR` clear the counter for the next stroke (`0DIS` then
      answers `I0.000...`; the driver does not send RUN otherwise), and does `DIS` count the
      stroke's direction only? While pumping, is the reply `00II2.500W0.000ML` (status, then data)?
      Does `VOL ML` / `VOL UL` keep the value of the target volume or convert it?
- [ ] **Counters between strokes**: does `0DIS` answer the same after a stroke as before the next
      one when nobody touches the pump (also after minutes, and after a stopped stroke)? And the
      same at the end of a connect, or at `declare_syringe_contents`, as before the first stroke
      that follows? The driver refuses a stroke if the two readings differ by more than 0.1 %.
      Press Start/Stop between two strokes, and between a connect and the first stroke: the pump
      should run the stroke its program holds, and the next stroke from labmux must be refused with
      "someone used the pump without the driver".
- [ ] **Settings the pump already holds**: run the same stroke twice. Does the second one send no
      `0DIR...`, `0RAT...`, `0VOL...` - that is, do the queries `0RAT`, `0VOL`, `0DIR` answer exactly
      the numbers, units and direction that were sent (`20.00MM`, `5.000ML`, `INF`)? If the pump
      prints them differently, the driver sends them again for every stroke: harmless for the
      stroke, but a write to the pump's memory each time.
- [ ] **Rate limits**: are the ends of the range what the table in sec. 12.7 says? With a B-D 10 mL
      syringe (14.43 mm): is `0RAT500.4MH` accepted, and `0RAT500.5MH` refused? With a B-D 1 mL
      syringe (4.699 mm): `0RAT0.730UH` and `0RAT0.729UH`?
- [ ] **Volumes**: weigh what a 5 mL infuse delivers with the configured diameter.

Stopping and timing

- [ ] **STP when already stopped**: `00S` or `00S?NA`? The driver accepts both.
- [ ] **A command sent before the previous reply**: the manual says the pump accepts nothing while
      it processes a command, and that keypad use delays processing. Send two commands back to back
      from a terminal, and a command while someone holds a key at the pump: is the second one lost,
      or carried out late? Is 1 s (`reply_timeout_s`) enough? The driver's stop is built for both
      (it repeats STP until a reply shows the pump at rest), but only a pump can show that three
      attempts are enough.
- [ ] **Stop during a stroke**: cancel a stroke and use `stop_syringe` mid-stroke. Does the pump
      pause at once (`00P`), does a second STP reset it (`00S`), and is the counter that `DIS`
      shows afterwards what left the syringe?
- [ ] **Keypad during a stroke**: press Start/Stop mid-stroke. The driver must report the stroke as
      failed, not done. Change the diameter at the keypad between two strokes, and the volume
      units (sec. 7.1.2): the next stroke must be refused each time, before anything is set.

Other

- [ ] **Safe mode**: with the pump in Safe mode (`SAF 10` from a terminal), does it answer the
      driver's connect in Safe framing (the driver then says so) or not at all (time-out with Safe
      mode in the hint)?
- [ ] **Two pumps on one line**: do strokes on both run undisturbed, also while someone uses the
      keypad of one of them (which makes it answer late)? The driver skips replies that carry
      another pump's address; this has only ever run against two emulated pumps.
- [ ] **Memory wear**: does the vendor give a number of write cycles for the pump's non-volatile
      memory, and is `CLD` a write to it? The driver sends direction, rate and volume only when the
      pump does not hold them already, but `CLD` for every stroke and the program at every connect.
- [ ] **Other models and firmware**: does any of the above differ?
