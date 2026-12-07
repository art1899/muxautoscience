# What 0.1 leaves out

labmux 0.1.0 is an alpha. This page lists what it deliberately does not do yet, what it does today
in each case, and what a contribution would have to get right. It is a list of invitations, not a
schedule: nothing here has a date, and an item is done when someone does it well.
[CONTRIBUTING.md](../CONTRIBUTING.md) says how to start; the safety-relevant gaps are also listed in
[SAFETY.md](../SAFETY.md).

## Hardware validation

**Today.** No driver or bridge in this repository has been run against its instrument. Every driver
for real hardware declares `maturity: experimental`; they were written from manuals, other
open-source drivers, protocol notes or the vendor's source code and tested against emulators written
from the same material, so a misreading shared by both would not show. By default a person approves
every action through such a driver on a real instrument, unless a standing approval covers it
(`supervise_experimental: true`). The two bridges were run only against their own test
servers or back ends: the SiLA 2 bridge against servers built with the same library it uses
(`unitelabs-sila`), the PyLabRobot bridge against PyLabRobot 0.2.2's recording and "chatterbox" back
ends.

**Wanted.** Reports from people who have the instrument. Each driver page has a section "Before you
trust this driver" (or bridge) that lists what to try with the instrument on the bench; start with
the connection check, which connects, identifies the instrument and reads its properties once:

```bash
labmux check -c lab.yaml --connect
```

It sends no command, but it is not read-only: connecting runs the driver's connect sequence, and
for some drivers that acts. The PyLabRobot bridge initialises the robot, which moves; the NE-1000
driver writes the syringe diameter and a program to the pump. Before it connects, the check shows
what each driver declares about this (`connect_effects`) and asks for confirmation; read the
driver's page on connecting first.

Then use the "Hardware report" issue form, with the output and the firmware version. A driver moves
to `community` when at least one lab reports it working, and to `verified` when its maintainers have
tested it on real hardware. The pages: [drivers/index.md](drivers/index.md).

## Safety features that do not exist

Each of these is something a reader of [SAFETY.md](../SAFETY.md) might expect. None is implemented.

* **Two-person approval.** One person's decision resolves a request. There is no rule that a
  high-risk request needs two different people.
* **Operator accounts.** The operator console has one operator token, and whoever holds it signs in
  under a name they type themselves; the terminal chat records the name given with `--operator`
  (default: the login name). labmux cannot tell two people who share the token apart, and has no
  roles (who may approve what, who may reset the emergency stop).
* **An unattended mode.** labmux does not offer a way to leave a model working with nobody there.
  What it has: a request that needs a person and has no channel to ask ends at once as `denied`
  (`approval_unavailable`); the browser console interrupts the running chat turns when no signed-in
  page has been open for 30 seconds (`unattended_turn_s`); standing approvals let a script do a
  narrow, pre-approved thing without asking. There are no heartbeats from instruments, no way to
  reach a person who has left, and no automatic move to a safe state when the operator goes away.
  Jobs that are already running go on.
* **Reagent and labware ledgers.** labmux does not know what is in a tube, on a deck or in a rotor.
  A person who approves a request is trusted to have looked. (The PyLabRobot bridge tracks tips and
  volumes inside PyLabRobot; nothing tracks them across instruments.)
* **Hardware emergency-stop monitoring.** labmux's emergency stop is a software latch: it cancels
  jobs and tells every driver to bring its instrument to a safe state, over the same links that may
  be what failed. It cuts no power and reads no hardware emergency-stop circuit; pressing the
  bench's emergency-stop button does not engage labmux's latch. A site can write an interlock on a
  property (for example a digital input read through `signal_io`), but an interlock refuses new
  commands; it does not stop what is running.
* **TLS, and a token per MCP client.** The console and the MCP endpoint speak plain HTTP; off the
  loopback interface the tokens cross the network unencrypted (labmux warns about it, and
  [deployment.md](deployment.md) recommends an SSH tunnel). All MCP clients share one client token
  and name themselves, and that name is what the audit log records.
* **A protected audit log.** The log is a local file of plain JSON lines with an unkeyed hash
  chain: not encrypted, not signed, not copied anywhere else.

## Operating and extending

None of these is implemented.

* **Reconnecting a single device from the console** (or from the command line, or the chat).
  **Today:** a device out of service (its `error` state, or one the reset of an emergency stop could
  not connect) is connected again by restarting labmux, which connects every device as it starts;
  a lab driven from Python calls `Lab.connect_device`. Every hint that tells someone to reconnect a
  device says so. **Wanted:** an operator action in the console, recorded in the audit log, that
  shows the driver's `connect_effects` and asks first - connecting can move an instrument.
* **A build-time check of a plugin safety rule's options.** **Today:** a rule gets its `options`
  and nothing else; a device id misspelt in them shows only when the rule evaluates a request
  ([extending.md](extending.md#safety-rules)). **Wanted:** a hook, called where the lab reviews its
  policy, through which a rule checks its options against the lab, as the built-in interlocks are
  checked.
* **The configuration's directory for plugins.** **Today:** a relative path in the options of a
  safety rule, a transport or a model backend is relative to the working directory of the process,
  not to `lab.yaml`. **Wanted:** `from_config(options, *, base_dir=...)` for rules, transports and
  backends, so that such paths resolve next to `lab.yaml`.

## Limits of the standard

* **Nested parameters cannot be narrowed.** A site's or driver's `limits` apply to top-level
  parameters only. The stages of a thermocycler profile (`run_profile`'s `stages`, an array of
  objects) cannot be given a smaller temperature range; the configuration is refused with
  "'stages' is not numeric; min / max do not apply". Today the capability's own ranges inside the
  stages apply; a site that needs tighter ones can write a safety rule
  ([extending.md](extending.md)) that reads the stages and refuses.
* **SiLA 2 features are not mapped onto standard capabilities.** A shaker behind the SiLA 2 bridge
  offers `shaker_controller_start_shaking`, not `start_shaking`. A mapping would have to be written
  down by a person, with unit conversions, and checked when the lab is loaded;
  [drivers/sila2.md](drivers/sila2.md#not-supported-yet) describes what it would take.

## Simulation

* **Devices that share an instrument do not share a simulation.** In a dry run every device gets
  its own emulator, also when the real devices share a transport: the three Opentrons devices of one
  robot do not see each other's state.
* **A generic twin knows only what the driver class publishes.** A driver without an emulator of its
  own is simulated by combining the simulators of its capabilities. Facts that live in the
  instrument (a gauge's pressure reference, the names of stored programs) are the simulator's
  defaults, and the driver's own code does not run. `namur.hotplate_stirrer` and
  `scpi.power_supply` are simulated this way. `labmux check` does run their real code, but only
  against the example exchanges in their files' `checks:`; an emulator for either would let a
  simulated lab run the real driver code too.
* **Simulated instruments do not share samples.** What the simulated liquid handler pipettes is not
  what the simulated plate reader reads.

## Open points in the drivers

Each driver page ends with what it does not support; the larger items:

* `newera.ne1000`: Safe mode (length and CRC-16 framing, the communications watchdog, unsolicited
  alarm packets) is not implemented; it needs a heartbeat and a reader for unsolicited packets,
  which the transport layer does not offer yet. Pumping programs beyond one rate phase are not
  offered. [newera-ne1000.md](drivers/newera-ne1000.md#not-implemented).
* `mettler.sics_balance`: streaming weights (`SIR`, `SR`), the immediate (`ZI`, `TI`) and timed
  (`SC`, `ZC`, `TC`) variants of weighing, zero and tare, presetting the tare, units other than g, mg
  and kg.
  [mettler-sics.md](drivers/mettler-sics.md#not-implemented).
* `opentrons.*`: Flex access control, the thermocycler, magnetic, absorbance reader, stacker and
  vacuum modules, step-by-step liquid handling, error recovery.
  [opentrons.md](drivers/opentrons.md#not-supported-yet).
* `pylabrobot.liquid_handler`: more than one channel, the 96-head and gripper, volume splitting,
  PyLabRobot's other machines, and PyLabRobot 1.0's new device API (the bridge uses only the 0.2
  front end, and the `labmux[pylabrobot]` extra installs 0.2.x).
  [pylabrobot.md](drivers/pylabrobot.md#not-supported-yet).
* `sila2.device`: intermediate responses of observable commands, subscriptions to observable
  properties, taking SiLA locks, discovery. [sila2.md](drivers/sila2.md#not-supported-yet).
* Instruments described in a YAML file, after a request whose reply never comes at all: every later
  stop of that device is reported as not confirmed until an ordinary exchange has waited the
  reply's whole time limit out, because the wait is counted from each new attempt, not from the
  moment the request was sent. And on a protocol whose commands are acknowledged (one without
  `queries_end_with`), a late reply that arrives after the line was resynchronised is read as the
  answer to the stop's first message, and the stop is reported as failed. Both err on the side of
  "not confirmed". [declarative-drivers.md](declarative-drivers.md#replies-and-requests).
* Drivers for instruments nobody has written one for. Most line-based instruments need only a YAML
  file: [declarative-drivers.md](declarative-drivers.md).

## Bridges and formats

* **A SiLA 2 server side.** labmux reaches SiLA 2 servers but does not offer a lab as one.
* **OPC UA LADS.** No labmux code reads or writes OPC UA.
* **Autoprotocol.** labmux protocols are a format of their own; there is no import.

What these are and how labmux relates to them: [related-work.md](related-work.md).

## Model backends

**Today.** Two backends ship: `anthropic`, Claude through the Anthropic Messages API (default model
`claude-opus-5-5`), and `scripted`, which plays back a fixed script for tests and demonstrations.
The Anthropic backend is tested only against a fake of the SDK's wire format; nothing in this
repository's tests contacts the API. It uses the plain Messages API on purpose: the loop that runs
tools stays on the lab computer, with a person in it.

**Wanted.** Backends for other model providers are plugins in the `labmux.backends` entry-point
group and can live in their own package ([extending.md](extending.md)). A backend for a hosted agent
service, where the provider runs the tool loop, would have to keep every tool call coming back to
the lab's own pipeline and approvals; none exists.

## Platforms

The CI workflow in `.github/workflows/ci.yml` runs the suite on GitHub's Linux, macOS and Windows
runners, and it passes on all three. Neither Windows nor macOS ran against real serial or VISA
hardware, and nobody has run a bench from either. Reports from Windows and macOS are welcome.
