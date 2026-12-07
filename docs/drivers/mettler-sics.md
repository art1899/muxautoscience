# Mettler-Toledo balances (MT-SICS) - `mettler.sics_balance`

> **Experimental.** Nobody has run this driver against a balance. It was written from a protocol
> description assembled from hardware-tested open-source drivers and from manual text relayed
> second-hand (no Mettler-Toledo manual could be opened), and it is tested only against its own
> emulator and against scripted byte sequences, both written from the same description. Work
> through [Before you trust this driver](#before-you-trust-this-driver) with the balance on the bench
> before you rely on it, and report what you find.

Source: `src/labmux/drivers/mettler.py` (driver `MtSicsBalance`, emulator `MtSicsEmulator`).
Tests: `tests/test_driver_mettler.py`.

## The instrument

MT-SICS ("Mettler-Toledo Standard Interface Command Set") is the command language of
Mettler-Toledo laboratory balances and weigh modules. The sources this driver was written from
cover the Excellence, XPR, NewClassic and MA series and the WXS / WXT weigh modules; the only
device any of them quotes byte for byte is a WXS205SDU. The command set is organised in levels;
this driver uses **level 0** (identify, read the weight, zero) and from **level 1** only `T` (tare)
and `TA` (tare weight). The balance's own `I0` list says which commands it implements; the driver
reads it at connect time and does not send `T` or `TA` to a balance whose list lacks them.

The driver implements the `weighing` capability:

| labmux                            | sends   | reply the driver accepts                     |
|-----------------------------------|---------|----------------------------------------------|
| `read_weight` (stable_only=true)  | `S`     | `S S <value> <unit>`                         |
| `read_weight` (stable_only=false) | `SI`    | `S S <value> <unit>` or `S D <value> <unit>` |
| `tare`                            | `T`     | `T S <tare value> <unit>`                    |
| `zero`                            | `Z`     | `Z A`                                        |
| property `weight_g`               | `SI`    | as above                                     |
| property `weight_stable`          | `SI`    | as above (`S` = stable, `D` = dynamic)       |
| property `tare_weight_g`          | `TA`    | `TA A <value> <unit>`                        |
| property `capacity_g`             | -       | option `capacity_g`, else read from `I2` at connect time |
| property `readability_g`          | -       | option `readability_g`; without it the property does not exist |
| connect                           | `SI`, `I4`, `I2`, `I3`, `I0` | see below               |
| `stop()`                          | nothing | see below                                    |

Every request is one of nine fixed byte strings in the driver (`b"S\r\n"`, `b"TA\r\n"`, ...): no
command takes a parameter that reaches the wire.

**Weights** are returned in grams. The driver converts readings in `g`, `mg` and `kg` by moving the
decimal point of the text the balance sent, so the number is exactly what the balance said. A
reading in any other unit is refused with an error that says to set the balance's host unit to g,
mg or kg (`tare` itself still works: it does not use the value in the reply). A value must be a
plain decimal of at most 15 characters (the protocol description gives it 10); anything else - an
exponent, `nan`, a run of digits - is treated as a damaged line, never as a number. A rounded small
negative value (`-0.00`) is returned as 0.

**Connect** sends `SI` first, because `SI` ends an `SIR` stream that other software may have left
running (`describe_device` says so under `connect_effects`). Then `I4` (serial number), `I2` (type and capacity), `I3` (software version, optional) and
`I0` (command list, optional). A stream line cannot be told from the reply to `SI` - both start
with `S` - so the real reply may arrive while `I4` is already out, and a balance may send an
`I4 A` line by itself after power-on: while connecting, and only then, up to five such foreign lines
in total are skipped. More than five (a balance left in a continuous-send mode, for example) fail
the connection. `identify()` reports `serial`, `model` and `firmware`, so the configuration can pin
the serial number. Every connection attempt starts from nothing: if it fails half-way, the capacity
and command list read during an earlier connection are forgotten, not reported.

**Errors.** Every reply status the protocol description defines ends in a labmux error with a hint,
never in a number: `+` / `-` (overload / underload, out of the zero or taring range) ->
`DeviceError`; `I` (not executable now: busy, or the balance's own stability limit ran out) ->
`DeviceBusyError` - for `read_weight` with `stable_only=true` a timeout error suggesting
`stable_only=false` instead; `L` and `EL` -> `DeviceError`; `ES` -> `NotSupportedError`; `ET` ->
`CommunicationError`; `S S Error <code><trigger>` (weigh-module fault) -> `DeviceError` naming the
fault; the MA-series statuses `M` / `N` (below minimum weight) -> `DeviceError`. A line that does
not parse, that contains control characters, or that belongs to another command is discarded and the
command fails with a `CommunicationError`. An `S D` line in answer to `S` counts as belonging to
another command: `S` is answered `S S`, `S I`, `S +` or `S -`, never with a dynamic value, so such a
line comes from a stream or from the print key.

**Time limits.** `SI`, `I0`-`I4` and `TA` get `immediate_timeout_s` (2 s). The limit is for one
reply line: each further line of the `I0` list gets it anew, because at 9600 baud a list line takes
about 15 ms and a long list would otherwise fail on its length alone; the list as a whole gets ten
times the limit, and at most 1000 lines. `T` and `Z` wait on the balance until the load is stable
and get `settle_timeout_s` (60 s). `read_weight` with `stable_only=true` sends `S` with the caller's
`timeout_s` as its limit. If the balance gives up first (it answers `S I`; about 30 s on the one
device for which a figure exists), the read ends then with a timeout error, even if `timeout_s` was
longer: the driver does not send `S` again by itself.

**Late replies.** When an exchange ends without its own reply - it timed out, was cancelled, or the
line was garbled or foreign - the balance may still answer it later (an `S` keeps waiting for
stability after labmux gave up). The driver remembers that and, before its next command, waits for
that reply and discards it - at most until the balance must have answered: `settle_timeout_s` after
an `S`, `Z` or `T` was sent (whatever `timeout_s` the caller gave), the command's own limit
otherwise, and never less than one `immediate_timeout_s` from the moment the exchange was given up.
So after an abandoned stable read, tare or zero, the next command can take up to a minute to start.
Then the transport, as after any exchange that was cut short, waits until the line has been quiet
for `resync_settle_s` (0.2 s) before it writes: that costs 0.2 s more and finds nothing the
driver has not already read. This is deliberate: the manual warns that a balance sent a new
command before it has answered the last one may confuse them or ignore commands. For the same reason, do not set `settle_timeout_s`
below the time the balance itself waits for stability: the next command would then reach a balance
that is still busy, and fail.

**A tare or zero whose reply did not arrive is unknown, not failed.** `T` and `Z` act when the
load has settled, which can be after labmux stopped waiting, and a reply can be lost or damaged
after the balance acted. The error then says "it is not known whether the balance tared" (or "set
a new zero") and its hint names the property that shows what happened (`tare_weight_g`, `weight_g`).
Read it before weighing; repeat the command if needed. An error that says a command "was not sent"
means exactly that: the connection was closed, or failed while an earlier late reply was awaited,
before the request went out.

**What the protocol cannot show.** MT-SICS lines carry no checksum and no sequence number, and the
bare lines `ES`, `ET` and `EL` do not name a command. Three things can therefore not be recognised,
by this driver or any other:

* A line damaged into another well-formed line. A digit that turns into another digit is a
  different weight; with 8N1 there is no parity bit to catch it either.
* An extra line that carries the ID of the request in flight. If the balance sends a weight line by
  itself during a weight read (the print key, a stream switched on at the balance), that line is
  taken for the reading - unless it is an `S D` line during a stable read, which fails the read. It
  is a weight the balance sent at that moment, but not the reply; the reply proper is thrown away
  before the next command goes out. If the next command is sent before the reply proper has arrived
  (a matter of milliseconds after `SI`, but of however long the load takes to settle after `S`), it
  reaches a balance that is still busy, or takes that reply for its own (a weight read) or fails on
  it (any other command).
* A bare `ES`, `ET` or `EL` that the balance sends for a reason of its own while a request is in
  flight (the description names a break on the line as one cause of `ET`). It is taken as the
  answer to that request.

**`stop()`** sends nothing. A balance does not move, heat or dispense, so there is nothing to stop.
The one command that interrupts a balance, `@`, may clear the tare, and an emergency stop must not
change what the next weighing means. A request the balance is still working on is left to finish and
its reply is discarded as described above - a cancelled `tare` may therefore still take effect. The
driver never sends `@` and never sends `C`.

## Wiring and line settings

* RS-232, 9600 baud, 8 data bits, no parity, 1 stop bit, no handshake, commands and replies ending
  in CR LF. The driver declares these as its transport defaults; a site value in `transport:` wins.
  The sources cover RS-232 only; nothing here is known about the balance's other interfaces.
* Set the balance's interface to MT-SICS / host mode (not a printer protocol, not continuous send),
  and its host unit to g (or mg / kg).
* Some manuals give XON/XOFF as the factory handshake. If your balance uses it, set
  `xonxoff: true` in `transport:`; the driver drops stray XON / XOFF bytes in replies either way.

## Configuration

```yaml
devices:
  balance_1:
    driver: mettler.sics_balance
    name: Analytical balance, bench 3
    transport:
      type: serial
      port: /dev/ttyUSB0        # 9600 8N1, CR LF come from the driver's defaults
    options:
      capacity_g: 220           # from the data plate; otherwise read from I2
      readability_g: 0.0001     # from the data plate; MT-SICS levels 0/1 do not report it
      immediate_timeout_s: 2
      settle_timeout_s: 60      # not below the balance's own stability limit
    identity:
      serial: "B207696838"      # refuse to work with any other balance on this port
```

The line settings need not be written out: labmux merges the driver's transport defaults
(`MtSicsBalance.transport_defaults`: 9600 baud, 8N1, CR LF both ways, no handshake) under the
device's `transport:` section, so `{type: serial, port: /dev/ttyUSB0}` is enough. A value given in
`transport:` wins, for example `xonxoff: true` for a balance set to XON/XOFF.

`simulate: true` runs the real driver against `MtSicsEmulator`; option `time_scale` (simulation
only) makes the emulated loads settle faster.

## Not implemented

* Streaming (`SIR`, `SR`), the immediate variants `ZI` and `TI`, the timed variants `SC`, `ZC`, `TC`.
* Presetting or clearing the tare (`TA <value> <unit>`, `TAC`), `C` (cancel), `@` (reset).
* Display, keypad, adjustment and settings commands (`D`, `DW`, `K`, `M..`); settings persist in the
  balance and are deliberately not offered.
* Units other than g, mg, kg.
* Readings below the minimum weight (statuses `M` / `N`) are refused, not returned.
* Automatic retry after `ET` or after `S I`: the error is reported as retryable and the caller
  decides.
* Waking the balance from standby: the only command the sources give for that is `@`.
* Pacing. The description's safe default is to poll `SI` at 10 Hz or slower. The driver sends each
  read when it is asked to - one at a time, each after the reply to the one before - and adds no
  pause of its own; a caller that polls should keep to that rate.

## The emulator

`MtSicsEmulator` models a load on the pan (`place(grams, settle_s=...)`), zero, tare, capacity and
settling. `S`, `Z` and `T` on an unsettled load are answered when it has settled - or with `<ID> I`
when the balance's own stability limit (`stability_timeout_s`) runs out first - and a waiting `Z`
or `T` takes effect at that moment, not before; `@` cancels it. `MtSicsEmulatedTransport` delivers
those delayed replies on time, and when it resynchronises after an exchange that was cut short it
lets every reply due within `resync_settle_s` arrive and discards it, as a real line would.
`fail_next(command, raw_bytes)` replaces (or with `None` swallows) the next reply to a command; by default the command is not carried out either, with
`executed=True` it is and only its reply is wrong.

A simplification to know about: what a waiting command will answer is decided from the load on the
pan when the command arrives. A load placed while it waits changes neither the reply nor its
timing; a real balance would start waiting anew.

Switches for the points the sources disagree about or leave open, each tested with the driver:
`at_clears_tare`, `bare_final_i0`, `xonxoff_noise`, `zero_clears_tare`, `zero_range_fraction`,
`power_on_line`, `unit_width`, `streaming`, `level1`, `ignores_while_busy` (a command sent while
`S` / `Z` / `T` waits is ignored instead of answered `<ID> I`), `negative_tare_status` (what `T`
answers to a negative gross weight: `-`, `L`, `I` or the bare `EL`) and `delta_range_above_g`
(DeltaRange: the last decimal place is a space above that weight). The `I3` reply text is the
emulator's invention.

The tests also drive the driver from `ScriptedLine` (in the test file): literal bytes from the
protocol description with real delays, without any model of a balance - for replies that come
late, in pieces, twice, unasked or never. (The emulator itself has no print key; a test that wants
an unsolicited line from it can put raw bytes on the line with the transport's `inject`.)

## What rests on inference

No manufacturer manual was read; where the description quotes one, the quotation came through a
third party. Beyond that, these decisions in the driver are the driver authors' own: the
description does not prescribe them, and where it suggests something else, that is said.

* Skipping up to five foreign lines while connecting (one of the source drivers skips "about 5"
  on every command; this driver does it only while connecting).
* Waiting for and discarding a late reply instead of cancelling the request, and the length of
  that wait. (The description suggests `C` where the balance's `I0` list has it; the one balance
  whose list it quotes answers `C` with `ES`. `@` is ruled out because of the tare.)
* Giving each line of the `I0` list the time limit anew, and giving up on a list after ten times
  the limit or 1000 lines.
* Reporting `S I` in answer to `S` as a timeout (the balance gave up waiting) rather than as
  "busy", which is the other meaning the description gives for `I`.
* Treating an `S D` line after `S` as a stray line and waiting for the reply proper: the
  description lists the replies to `S` without it, but nobody here has watched a balance.
* Accepting a value of up to 15 characters, and treating any control character in a line as damage.
* Reading `Error <code><trigger>` in a `T S` reply as a fault, by analogy with `S S Error ...`.
* Treating `T S <value> <unit>` as a successful tare whatever the unit.
* Answering a busy reply (`I`) to an identity command at connect time by failing the connection.
* Taking the `I0` list at its word for `T` and `TA`, but sending the level 0 commands `S`, `SI`
  and `Z` without looking them up.
* Not retrying by itself after `ET` (the description suggests one retry) or after `S I`.
* Reading a bare `ES`, `ET` or `EL` as the answer to the request in flight, and as "nothing was
  done".
* What a print-key line looks like: the description names such lines but shows none; the tests
  assume a weight line like the reply to `SI`.

## Protocol notes

`src/labmux/drivers/mettler.py` cites these notes in brackets (`[F11]`, `[F15 (a)]`). They come
from the protocol research done before the driver was written, and each says what it rests on. No
Mettler-Toledo manual was opened: the sources are the open-source drivers PyLabRobot (its Mettler
driver and protocol notes, tested on a WXS205SDU), janelia `mettler_toledo_device`,
Atlantis-Software `mt-sics`, EPICS `mettlerToledo` and LabMCP's `labmcp-mettler-toledo`, and
sentences of the MT-SICS reference manuals (Excellence 11780711, APW
11781363, NewClassic 30014405, MA 30572180A, XPR) quoted by those sources or by search results.

### F10

**Line settings, framing and command levels.** 9600 baud, 8 data bits, no parity, 1 stop bit is
the documented default (Excellence, MA, WXS/WXT, NewClassic) and what the hardware-tested drivers
use. The factory handshake is disputed (XON/XOFF in some manuals, none in the drivers), so the
driver uses none and drops stray XON/XOFF bytes. The balance's interface must be set to MT-SICS
(host), not to printer mode. Commands are upper-case ASCII, fields separated by one space, and
"each command must be closed by CRLF"; replies end with CR LF. One command at a time: a balance
sent several "confuses the sequence of command processing or ignores entire commands" (APW manual
sec. 2.2). Level 0 is `@`, `I0`-`I5`, `S`, `SI`, `SIR`, `Z`, `ZI`; level 1 adds `C`, `D`, `DW`,
`K`, `SC`, `SR`, `T`, `TA`, `TAC`, `TC`, `TI`, `ZC`. `I0` lists what a balance implements; the
WXS205SDU listed 62 commands and answered `ES` to `C`, `D`, `DW`, `SC`, `ZC` and `TC`.

### F11

**Reply grammar.** `<ID> <status> [fields]` CR LF. The ID is the command's, except that `SI`,
`SIR` and `SR` answer with `S` and `@` with `I4`. Status: `A` done (last line), `B` done and more
lines follow, `S` stable weight, `D` dynamic weight, `I` understood but not executable now, `L`
wrong parameter, `+` overload or upper limit, `-` underload or lower limit. In a weight reply the
value is 10 characters wide, right-aligned, the sign in front of the first digit; on DeltaRange
balances "the last decimal is a space" outside the fine range; the unit has 1 to 5 characters.
`ES`, `ET` and `EL` are bare lines without a status. A fatal weigh-module error takes the place of
the value: `S S Error <code><trigger>` (APW manual sec. 2.1.3.3). Replies are split into fields
(weights are padded with spaces), never cut at fixed columns.

### F12

**Commands of levels 0 and 1.** `@` answers `I4 A "<serial>"`, cancels what runs on the interface
(streams included) and returns the balance to its power-on state; what it does to the tare is
disputed (F15 (a)). `I0` answers `I0 B <level> "<command>"` lines and a final `I0 A` line, on some
balances a bare `I0 A`. `I2` answers one quoted string `"<type> <capacity> <unit>"` whose type may
contain spaces. `S` waits for a stable weight: `S S`, `S I`, `S +`, `S -`. `SI` answers at once:
`S S` or `S D`, or `S I`, `S +`, `S -`. `SIR` streams weight lines until `S`, `SI`, `SR` or `@`
"overwrites" it. `Z` answers `Z A`, `Z I`, `Z +`, `Z -`; `T` answers `T S <tare> <unit>`, `T I`,
`T +`, `T -`; `TA` reads or presets the tare, `TAC` clears it. A command that is pending (`S`,
`Z`, `T`) is answered when the load has settled, and `@` cancels it. Settings commands (`M..`)
persist across power cycles and are not undone by `@`, so the driver does not offer them.

### F13

**Error replies.** `ES`: syntax error, command not recognised or not allowed (also the answer to a
command the balance does not have). `ET`: transmission error (parity, interface break). `EL`:
logical error, cannot be executed. `<ID> I`: understood but not executable now - busy with another
command, or the balance's own stability limit ran out - and worth retrying. `<ID> L`: wrong
parameter. `+` / `-`: out of range (the weighing range for `S`, the zero-setting or taring range
for `Z` and `T`).

### F15

**Timing, safe defaults and disagreements.** Hardware-tested code waits 2 s for commands that
answer at once (EPICS `mettlerToledo`: "often didn't get a reply within 1s") and 60 s for `S`,
`Z` and `T`; the balance's own stability limit is about 30 s. Read lines until the expected ID,
"skipping at most about 5" stale or unsolicited lines (print key, an earlier stream); flush on
connect, identify with `I4`, `I2`, `I3` and discover with `I0`. If a stream is running, `SI`
ends it. Never send `@` where the tare matters. Numbers are plain decimals. The sources disagree
or are unconfirmed on: (a) whether `@` clears the tare; (b) whether the last `I0` line carries
data; (c) the factory handshake; (d) `T -`, `T L`, `TAC L` and the width of the unit field
(recollection only); (e) whether zeroing clears the tare memory; (f) the size of the zero-setting
range (2 % of capacity is assumed); (g) an unsolicited `I4 A` line after power-on.

### F16

**What the emulator models.** (1) CR LF framing; non-ASCII input is answered `ET`, an unknown
command `ES`, a known one with bad parameters `<ID> L`. (2) A load on the pan, zero, tare,
capacity, readability and unit; net = load - zero - tare; stable when the load has not changed
for a settling time. (3) Weight lines `<ID> <status> <value right-aligned in 10> <unit>`. (4)
`SI` answers at once; `S` waits for stability and answers `S I` when its limit runs out; overload
`S +`, underload `S -`. (5) `SIR` streams until `S`, `SI`, `SR` or `@`, and one more stream line
may come before the reply to the command that ends it. (6) `Z` and `ZI`, with `+` / `-` outside
the zero range. (7) `T`, `TI`, `TA`, `TAC`. (8) `I0` to `I4`, `@`. (9) Switches for what the
sources disagree on, `<ID> I` for a command that arrives while `S`, `Z` or `T` waits, and faults:
a dropped reply, an unsolicited line, `S S Error`, XON/XOFF bytes. None of it is checked against a
balance.

### F31

**Late replies.** Measured with a TCP fixture: a read abandoned on a time-out goes on in the
worker thread, and without a pause its reply comes back as the answer to the next command. So the
driver checks each reply's ID and, after a time-out, waits for the late reply and throws it away
before the line is used again.

## Before you trust this driver

Run `labmux check -c lab.yaml --driver mettler.sics_balance --connect` with the balance attached, then check
each point below and report the result (balance model, firmware from `I3`, what you saw - a capture
of the raw bytes is best):

1. **Line settings and handshake.** Does the balance talk at 9600 8N1 with no handshake out of the
   box, or does it need XON/XOFF (manual snippets and one third-party reading say XON/XOFF is the
   factory setting; the hardware-tested drivers use none)? If XON / XOFF bytes show up in replies,
   where? The driver drops them anywhere in a line, but one between CR and LF would hide the end
   of the line and the command would time out. Is the very first command after opening the port
   answered normally? If it gets `ES` or `ET`, connecting fails and has to be repeated.
2. **Weight line format.** Is a weight reply exactly `S S` + one space + the value right-aligned in
   10 characters + one space + the unit, e.g. `S S     100.00 g`? Is the unit field padded? What
   does a DeltaRange balance send outside its fine range (expected: a space in place of the last
   decimal, `S S     100.0  g`)? What does a value look like that needs more than 10 characters?
   (Only the `I4` reply in the reference was captured from a device; the weight lines were built
   from the documented rule.)
3. **`S` when the load does not settle.** After how long does the balance answer `S I`, and does it
   ever answer `S D`? (The driver takes an `S D` line after `S` for a stray stream or print-key
   line: the read fails and the next command waits for a reply proper.) Does the late `S` reply
   really arrive after labmux gave up, and does the next command then work? Set
   `settle_timeout_s` above the time you measure.
4. **A command sent while the balance still waits.** With an unsettled load, send `T` and then,
   before it answers, `SI`. Does the balance answer `S I`, answer nothing, or drop the `T`? The
   manual text only says it "may confuse the sequence of command processing or ignore entire
   commands"; the `<ID> I` reply is an inference. The driver avoids the situation as long as
   `settle_timeout_s` is longer than the balance's own wait.
5. **Time limits.** Are 2 s enough for `SI`, `TA` and the `I` commands (one source reports replies
   that "often" took more than 1 s), and 60 s for `T` and `Z`?
6. **`I0` list.** Does the last line carry data (`I0 A 1 "TI"`) or is it a bare `I0 A`? Both are
   accepted; report which, how many lines the list has and how long it takes.
7. **`I2` text.** Is it `"<type> <capacity> <unit>"` as one quoted string, so that `capacity_g` is
   read correctly? Compare with the data plate.
8. **Tare errors.** What does `T` answer with a load outside the taring range, or a negative gross
   weight: `T +`, `T -`, `T L`, `T I`, `EL`? (`T -` is recollection only.) Are the values in `T S`
   and `TA A` replies in the host unit?
9. **Zero range and tare memory.** How large is the zero-setting range (the emulator assumes
   +/-2 % of capacity), and does zeroing clear the tare? What does `TA` answer when no tare is set
   (the driver expects a value of 0)? The driver reads the tare from the balance rather than
   assume, but report it.
10. **`@` and the tare.** Does `@` clear the tare memory? (Sources contradict each other. The driver
    never sends `@`; this matters for other software sharing the balance and for the emulator.)
11. **Streams and unsolicited lines.** Start `SIR` from a terminal program, then connect labmux:
    does `SI` end the stream, and how many stream lines still arrive after it? Does the balance
    send `I4 A "..."` by itself after power-on? What does pressing the print key send, and can such
    a line arrive during a labmux command? A line with another ID makes that command fail with
    "belongs to another command" (a tare or zero is then reported as unknown); a line that starts
    with `S` during a weight read is taken for the reading. Does the balance ever send a bare `ET`
    or `ES` that no command asked for (after the cable was touched, when the port is opened)?
12. **Standby.** What does a balance in standby answer to `SI`? The driver never sends `@`, the
    only command the sources give for waking it.
13. **Units.** Which host units can the balance be set to, and how are they spelled on the wire
    (`g`, `mg`, `kg`; micrograms as `ug` or with a non-ASCII letter, which the driver would take
    for line noise)?
14. **Minimum weight.** On MA-series and balances with a minimum-weight setting, do `M` / `N`
    statuses appear, and should labmux report such readings (with a flag) instead of refusing them?
15. **Hardware errors.** If you ever see `S S Error <code><trigger>`, report the code, the exact
    spacing (the sources show it with one space and with four after the status) and what the
    display said. Does `T` or `TA` ever carry `Error` in place of its value?
