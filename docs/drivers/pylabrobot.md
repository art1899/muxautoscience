# PyLabRobot liquid handlers - `pylabrobot.liquid_handler`

> **Experimental. No robot has ever been connected to this bridge.** It was run only against
> PyLabRobot 0.2.2 (Python 3.13) with its own recording back end and PyLabRobot's
> `LiquidHandlerChatterboxBackend`, which talk to no hardware. The Hamilton STAR, Vantage and Tecan
> EVO back ends were constructed and failed at `setup()` because `pylabrobot[usb]` was not
> installed - nothing more of them ran. What this page says about those back ends ("read in the
> source") was read in the installed PyLabRobot 0.2.2, not observed on a robot. Work through
> [Before you trust this bridge](#before-you-trust-this-bridge) with the robot, water and a person
> at the bench first.

Source: `src/labmux/drivers/pylabrobot_bridge.py` (driver `PlrLiquidHandler`, back end
`recording_backend()`). Tests: `tests/test_driver_pylabrobot.py`.

## What it reaches

[PyLabRobot](https://github.com/PyLabRobot/pylabrobot) (MIT licence) is a Python library that drives
liquid handlers at firmware level: Hamilton STAR / STARlet, Vantage and Nimbus, Tecan Freedom EVO and
others. Its README says: "If you use a firmware driver, such as the STAR driver provided here, you do
so at your own risk." The vendor's own software cannot be connected to the robot at the same time.

labmux did not write those back ends and cannot see what they send. This bridge puts PyLabRobot's
`LiquidHandler` behind the standard `liquid_handling` capability, with these restrictions:

* **One channel.** Channel 0 does everything; `pipette_channel_count` reads 1 whatever the head has.
  A command with several wells is several strokes, one after the other. Slow, simple and predictable.
* **Labware only from the configuration.** A caller can declare only labware definitions listed in
  `labware_types`, only on the slots of the configured deck and carriers. Both lists are published in
  the command schemas, so a model sees what it may use.
* **No volume splitting.** A transfer moves at most one tip's volume per destination well, and never
  more than 1000 uL in one stroke.
* **Tips go to the deck's trash.** The deck must have a trash area.

| labmux | what it does through PyLabRobot |
|---|---|
| `load_labware(slot, labware_type, labware_id?)` | creates the PyLabRobot resource and puts it on the slot; nothing moves. A new tip rack is full. Declaring the same again changes nothing; other labware is refused until `remove_labware` |
| `remove_labware(slot)` | takes the resource off the deck; nothing moves |
| `pick_up_tips(slot, wells?)` | one tip: the next unused one in that rack (column order A1, B1, ... H1, A2), or the position given |
| `drop_tips(slot?, wells?)` | without `slot`: into the trash. With `slot`: back into the rack, to where it came from or to the position given (refused while the tip holds liquid, and for a rack of another type than the one the tip came from). Nothing happens without a tip |
| `aspirate(slot, wells, volume_ul, flow_rate_ul_s?)` | one stroke per well, all into the one tip |
| `dispense(slot, wells, volume_ul, flow_rate_ul_s?)` | one stroke per well, from the one tip |
| `transfer(...)` | composed by the driver: tip, aspirate, dispense, `mix_after_count` x (aspirate, dispense) in the destination, tip into the trash; per destination well, in order. `new_tip`: `always`, `once`, `never` |
| `stop_pipetting()`, `stop()` | see [Stop](#stop-what-it-does-and-what-it-cannot-do) |
| `deck_slots`, `deck`, `tips_attached`, `labware_types`, `pipette_channel_count` | from the configuration and the trackers; `tips_attached` is a record, not a sensor reading |
| `declare_volume(slot, wells, volume_ul)` | device-specific, **moderate** risk: tells the volume tracker what a person put into wells. Nothing moves, but it changes what later commands are allowed to do |
| `read_volumes(slot, wells)` | device-specific, safe: what the tracker counts in each well. Not a measurement |

A tip that was returned to its rack has been used. It is not handed out again as "the next unused
tip" (by `pick_up_tips` without `wells`, or by `transfer`); a caller who wants to reuse it names its
position. Declaring the rack anew (`remove_labware`, `load_labware`) makes every position count as
full and fresh again - the robot only knows what it was told.

The descriptions a caller is shown for the standard commands are the capability's. Where they
promise more than this robot can do - `stop_pipetting`: "Halt the pipetting head where it is" - the
driver appends what is true here ("On this robot the head CANNOT be halted where it is ..."); the
same for the motion commands and for `tips_attached`.

Not offered: `height_from_bottom_mm` (PyLabRobot's `liquid_height` is the liquid level, which back ends
use in their own ways) and `blow_out` (PyLabRobot's `blow_out_air_volume` is a volume of air whose
right value labmux cannot know). The 96-head, the gripper, liquid classes, liquid-level detection and
every other `**backend_kwargs` are not reachable through this bridge. The back end's defaults apply
instead; read in the source of the STAR back end: without a liquid height and with liquid-level
detection off (its default) it takes the **bottom of the well** as the liquid surface, for aspirating
and for dispensing, and it pipettes with Hamilton's liquid class for water - which corrects the
volume and adds transport air and a blow-out volume - whatever the liquid really is.

## Configuration

A complete device entry. It is loaded with `load_config` and `build_lab` in simulation by the test
`test_the_documented_configuration_builds_and_runs_in_simulation`, so it stays correct.

```yaml
labmux: 1
lab:
  name: Liquid handling bench
devices:
  starlet:
    driver: pylabrobot.liquid_handler
    name: Hamilton STARlet
    connect_timeout_s: 600             # connecting initialises the robot; see "Connecting"
    notes: Open deck. Tip carrier on rail 3, plate carrier on rail 15.
    identity:
      pylabrobot_version: "0.2.2"      # refuse to start with another PyLabRobot version
    options:
      backend: hamilton_star
      backend_options: {}              # passed to STARBackend(...) as keyword arguments
      deck: hamilton_starlet
      carriers:
        - {name: tips, type: TIP_CAR_480_A00, rails: 3}
        - {name: plates, type: PLT_CAR_L5AC_A00, rails: 15}
      labware_types:
        - hamilton_96_tiprack_300uL_filter
        - cor_96_wellplate_360uL_Fb
      stroke_wait_s: 5
      stroke_timeout_s: 600
    limits:                            # what the robot accepts and can finish in time; see "Flow rates"
      aspirate: {flow_rate_ul_s: {min: 2, max: 500}}
      dispense: {flow_rate_ul_s: {min: 2, max: 500}}
    risks:                             # an open deck that people can reach into
      pick_up_tips: high
      drop_tips: high
      aspirate: high
      dispense: high
      transfer: high
```

Until the registry entry for `pylabrobot.liquid_handler` is in your labmux version, write
`driver: labmux.drivers.pylabrobot_bridge:PlrLiquidHandler` instead.

Install the extra, and PyLabRobot's hardware extra for USB-connected robots (STAR, Vantage, EVO):

```bash
pip install 'labmux[pylabrobot]' 'pylabrobot[usb]'
```

Check that the configuration builds, with the recording back end in place of the real one:

```bash
python -c "from labmux.config import build_lab; build_lab('lab.yaml', simulate=True)"
```

### Options

| option | meaning |
|---|---|
| `backend` | `hamilton_star` (`STARBackend`, STAR and STARlet), `hamilton_vantage` (`VantageBackend`), `tecan_evo` (`EVOBackend`), `hamilton_nimbus` (`NimbusBackend`, TCP), or `module:Class` naming any PyLabRobot `LiquidHandlerBackend` |
| `backend_options` | keyword arguments for the back end's constructor (strings, numbers, booleans) - for example `serial_number` for a STAR, `host` for a Nimbus |
| `deck` | `hamilton_starlet`, `hamilton_star`, `hamilton_vantage_1_3m`, `opentrons_ot2`, or `module:Class` naming a subclass of PyLabRobot's `Deck` with a trash area (it is created without arguments; nothing else is ever called) |
| `carriers` | rail-based decks only: `name` (lowercase, not starting with `labmux_`; slots are `<name>/1`, `<name>/2`, ...), `type` (a tip or plate carrier definition in `pylabrobot.resources`), `rails` |
| `labware_types` | tip rack and plate definitions in `pylabrobot.resources` that `load_labware` accepts; at least one of each |
| `stroke_wait_s` | how long `stop()` waits for a stroke under way to end (default 5 s; keep it below the lab's `stop_timeout_s`) |
| `stroke_timeout_s` | how long the bridge waits for one PyLabRobot call - one stroke - to answer (default 600 s). After that it stops waiting, without cancelling the call, and the outcome counts as unknown. Keep it above the back end's own read time-out (read in the source: the STAR back end waits up to 300 s for an aspirate or dispense) |
| `time_scale` | simulation only: how much faster than real time a simulated stroke (1 s) runs |

The deck's slots are the carrier sites (`tips/1` ... `tips/5`) on a rail-based deck, or the deck's own
slot numbers on a slot-based deck (`opentrons_ot2`: `1` to `11`; slot 12 holds the trash). A tip
carrier site takes only tip racks and a plate carrier site only plates; on a slot-based deck any slot
takes either. PyLabRobot itself does not refuse a plate on a tip carrier: the bridge does.

**The deck must be the robot's.** A back end computes positions from the deck it is given, and
PyLabRobot's STAR, Vantage and EVO back ends do not check whose deck that is. The bridge accepts a
built-in back end only with the deck class of its robot (`hamilton_star` with a `HamiltonSTARDeck`,
`hamilton_vantage` with a `VantageDeck`, `tecan_evo` with a `TecanDeck`, `hamilton_nimbus` with a
`NimbusDeck`). It cannot tell a STAR from a STARlet (`hamilton_star` and `hamilton_starlet` are the
same class with different sizes), and it checks nothing for a back end given as `module:Class`: that
is yours to get right.

The Tecan EVO and Hamilton Nimbus decks of PyLabRobot 0.2.2 have no trash area, so this bridge refuses
them; the `tecan_evo` and `hamilton_nimbus` back ends can only be used with a deck class of your own
(`module:Class`, a `TecanDeck` or `NimbusDeck`) that has one. For Opentrons robots use labmux's own
Opentrons driver rather than PyLabRobot's OT-2 back end; `opentrons_ot2` is in the deck table as a
slot-based deck and goes with none of the built-in back ends.

Configuration is refused, with a message, for: an unknown back end or deck; a class that is not a
back end or deck, or that fails when it is imported or created; a built-in back end with another
robot's deck; a deck without a trash area; carriers on a slot-based deck or none on a rail-based
one; a carrier that is not a plain tip or plate carrier; labware that is not a tip rack or a plate;
and any definition PyLabRobot marks as **deprecated** (it is about to change or disappear - use the
name the message gives).

### Flow rates

`flow_rate_ul_s` is passed to the back end unchanged; without it the back end's default applies. The
capability's range (up to 10000 uL/s) is far wider than any robot's, and the bridge does not know
the range of yours. Narrow it under `limits:` as in the example. Read in the source of the STAR
back end: it accepts 0.4 to 500 uL/s and raises on anything else - after which the bridge has to
treat the stroke as failed with an unknown outcome and takes the device out of service (see
[When something fails](#when-something-fails-on-the-robot)), although nothing was sent. The lower
limit matters as much: a stroke that takes longer than the back end waits for the robot (300 s for
an aspirate or dispense on a STAR) ends in a time-out with the robot still moving. The example
keeps a full 300 uL tip at 150 s. The bridge refuses by itself only a stroke that could not end
within `stroke_timeout_s` at the flow rate asked for.

### What PyLabRobot does on its own

* **It reads a configuration file of its own.** When PyLabRobot is imported it looks for
  `pylabrobot.ini` or `pylabrobot.json` in the working directory and every directory above it. If
  the file names a `log_dir`, PyLabRobot creates that directory and writes its log file there; if
  it cannot load the file - any `pylabrobot.json`, in 0.2.2 - the import fails and the device
  cannot be built (the error says so). labmux's configuration has no say in this.
* **The tracking switches are global**; see [Tracking](#tracking-what-the-robot-knows).
* **A Nimbus would reconnect by itself.** Read in the source: PyLabRobot creates `NimbusBackend`
  with `auto_reconnect=True`, and it then runs its set-up again whenever it finds its connection
  gone, in the middle of whatever it was asked to do. The bridge creates the `hamilton_nimbus` back
  end with `auto_reconnect=False`, so that a lost connection ends as a failed stroke with an unknown
  outcome instead; `backend_options: {auto_reconnect: true}` brings PyLabRobot's behaviour back.

## Connecting

**Connecting is not a passive act: it initialises the robot, and the robot moves.** The lab connects
every device when it starts, and nobody is asked first - unless the emergency stop is engaged when
the lab starts: then it connects nothing, and the operator's reset of the stop connects every
device it held back, this robot included, right after the incident that caused the stop. Before
resetting, clear the deck and keep hands out of the robot. A restart of labmux, `Lab.connect_device`
from Python and `labmux check --connect` connect it too (`check --connect` shows `connect_effects` and asks first). Read in the source of the STAR back end's
`setup()` (not observed on a robot): it opens the USB port and asks the robot for its configuration;
a robot that is not initialised is initialised (PyLabRobot waits up to 300 s for that), one that is
has all channels raised; tips found on the channels are discarded; the autoload, the iSWAP gripper
and the 96-head, where present, are initialised if they are not and moved to their parked or safe
positions. `describe_device` says so (`connect_effects`) before anything is connected, and the
configured `identity:` is compared before `setup()` runs. So:

* **Before labmux starts, and before anyone resets the emergency stop, make sure nobody is
  reaching into the robot and nothing is in the way of the head and the gripper**, as you would
  before starting the vendor's software.
* **Give it time.** The lab's default `connect_timeout_s` is 20 s; an initialisation takes longer.
  Set it in the device's own section, as in the example: it then applies to this device only, at
  start and on every reconnect, and the other devices of the lab keep failing fast (at most 3600 s;
  `safety: connect_timeout_s` would raise it for all of them). When the time is up the lab gives up waiting and the
  bridge closes the connection again. What the robot then makes of an initialisation it had begun
  was not observed; the device stays out of service until an operator reconnects it.
* **Which robot?** The bridge cannot ask the robot who it is: its identity is the PyLabRobot version
  and the back end's class. With more than one Hamilton on the computer, give `serial_number` in
  `backend_options`; read in the source: without it PyLabRobot takes the first one it finds.
* **The pinned version is checked first.** `identity: {pylabrobot_version: ...}` is compared before
  the back end is set up, so another PyLabRobot version never gets to drive the robot.
* **A set-up that fails closes what it opened**, so that a later reconnect finds the port free. The
  robot may have started to move before the failure: look at it before reconnecting.
* **After every connect the bridge assumes an empty deck and no tip on the head.** It cannot check
  either. Take a tip off the head by hand if the robot did not discard it, and declare the labware
  and the liquid again.

## Who decides what reaches the robot

The lab configuration is trusted; callers - people at a console, models - are not.

* What reaches PyLabRobot's constructors comes only from the configuration: the back end class and
  `backend_options`, the deck, the carriers and the labware definitions. Nothing a caller sends is
  ever passed to a constructor or to `**backend_kwargs`.
* PyLabRobot resource names are made by the driver (`labmux_0`, `labmux_1`, ...). The caller's
  `labware_id` is only stored and shown back; it must be 1 to 64 printable characters (no line
  breaks, no invisible or direction-changing characters, not only spaces).
* Every text that comes back from PyLabRobot or a back end (error messages, per-channel errors) is
  reduced to one line of printable characters and cut to a bounded length before it reaches an
  error or a result.
* A PyLabRobot upgrade can change what a labware name means (in 1.0.0b1
  `hamilton_96_tiprack_1000uL_filter` describes different geometry than in 0.2.2). The device reports
  `pylabrobot_version` as part of its identity; pin it with `identity:` as above so that an upgrade
  keeps the robot out of service - before anything is sent to it - until someone has checked the
  deck layout.

## Tracking: what the robot "knows"

The bridge switches on PyLabRobot's tip and volume tracking. **These switches are global to the
Python process**: every PyLabRobot resource in the same process is tracked from then on, and other
code in the process can switch them off again. The bridge therefore switches them on again before
every stroke.

Before each stroke is sent - when the request is submitted (before anyone is asked to approve it) and
again right before it runs - the driver checks it against the trackers: the slot holds the right kind
of labware, the wells exist on it, the head has (or has no) tip, the back end says its channel can
pick up that kind of tip, the tip has room, each well has enough liquid and enough room, walking the
strokes in order (a transfer that drains a well half way is refused as a whole). Nothing reaches the
back end until all of that holds.

The trackers know only what they were told. Liquid a person filled in is declared with
`declare_volume`; until then every well counts as empty and aspirating from it is refused. A wrong
declaration makes the robot draw air or overflow a well. So although it moves nothing,
`declare_volume` is **moderate** risk: a person approves it even after the lab has stopped
supervising every action of this experimental driver (`supervise_experimental: false`), and the
approval asks them to check that the wells really hold the volume. (`load_labware` keeps the
capability's low risk; a site that wants a person to confirm every declaration raises it with
`risks: {load_labware: moderate, remove_labware: moderate}`.)

While a stroke is under way, `tips_attached` reports what PyLabRobot has confirmed (no tip yet
during a pick-up, still a tip during a drop), and `read_volumes` already counts the stroke.

## Stop: what it does and what it cannot do

PyLabRobot cannot abort a firmware command that is under way, and the back end's own `stop()` closes
the connection to the robot - the bridge never calls it to halt anything.

* `stop()` (emergency stop, stopping the device, `stop_pipetting`) ends what the driver is composing:
  a `transfer`, or an `aspirate`/`dispense` over several wells, ends **before its next stroke**. The
  tip stays on and liquid in it stays there. Such a command returns no result: it ends with "halted
  by a stop after N of M transfers" and the code `stopped` (labmux's `CommandStoppedError`; under a
  lab its job is *cancelled*).
* If a stroke is under way, `stop()` waits up to `stroke_wait_s` for it to end. If it ends, the stop
  is confirmed. If not, `stop()` raises an error saying that the robot is finishing its current
  stroke and cannot be halted from software; the lab then reports that the device did not confirm
  a safe state. **Use the robot's own emergency stop button if anything is at risk.**
* After a stroke that failed or never answered, **no stop is confirmed** until an operator has
  reconnected the device: nobody knows then whether the robot came to rest (see
  [When something fails on the robot](#when-something-fails-on-the-robot)). The emergency stop then
  lists the device among those that did not confirm.
* When nothing is moving and nothing is in doubt, `stop()` returns at once, as often as it is
  called.

## Cancellation

Cancelling a command does not stop the robot either. A PyLabRobot call is never cancelled: the
command waits for the stroke under way to end (for `stroke_timeout_s` at most) and only then gives
way, however often it is cancelled, so that a cancellation never leaves PyLabRobot's trackers
half updated. A cancelled
`transfer` finishes the transfer under way (tip, aspirate, dispense, mixing, tip into the trash) and
then stops; cancelling it a second time ends it before its next stroke, as a stop does. Through a
lab, the lab's stop follows the cancellation and the next transfer never begins. An emergency stop
during a transfer ends it before its next stroke.

Closing the lab cancels what is running and therefore waits for the stroke under way as well.

## When something fails on the robot

If PyLabRobot or the back end raises during a call, or gives no answer within `stroke_timeout_s`,
the outcome is **unknown**: the robot may have moved, picked up a tip or drawn liquid, and
PyLabRobot's records may no longer match it. **The robot may also still be moving.** Read in the
source of PyLabRobot's Hamilton back ends: when a firmware command takes longer than their read
time-out they raise `TimeoutError` and stop waiting, and nothing is sent that would stop the
firmware. The bridge therefore:

* reports the error with "outcome unknown", the exception's class and its bounded text (and the
  per-channel errors of a `ChannelizedError`), and for a failure inside a `transfer` how many
  transfers were completed before it. A call that gave no answer within `stroke_timeout_s`, a
  `TimeoutError` of the back end and a connection closed under a stroke - the robot may still be
  moving - are `outcome_unknown` errors (labmux's `OutcomeUnknownError`): a lab then takes the
  device out of service at once, with an error in its own words whose hint starts with the
  bridge's advice to use the robot's emergency stop button. Any other exception is a `device_error`;
* refuses every further command except reads (`InterlockError`), and confirms no stop, until an
  operator reconnects the device;
* starts every reconnect with an empty deck: declare the labware and the liquid again after a person
  has checked the deck and taken any tip off the head.

It never repeats a stroke by itself. The same applies when the connection is closed under a stroke.
An error PyLabRobot raises before it sends anything - a flow rate the back end does not accept, for
example - looks the same from here and is treated the same.

Connecting can fail with a missing package: STAR, Vantage and EVO need `pylabrobot[usb]`, and
PyLabRobot reports its absence only when the back end is set up. The error is a configuration error
that names the extra.

## Risks and defaults

The capability's defaults: `load_labware`, `remove_labware` low; `pick_up_tips`, `drop_tips`,
`aspirate`, `dispense`, `transfer` moderate (each asks the approver to check that the deck holds
what is declared and that nothing is in the way); `stop_pipetting` is a stop command.
`declare_volume` is moderate (see [Tracking](#tracking-what-the-robot-knows)), `read_volumes` safe.

For a robot without an enclosure, or whose enclosure is open while people work at it, raise the
motion commands to `high` in the lab configuration, as in the example above. Mind what that means
for approvals: by default the lab accepts an approval of a `high` request only from its own
operator console, not from a dialog shown by another program such as an MCP client
(`safety.client_approval_max_risk`, default `moderate`).

Volumes are limited to the nominal volume of the largest configured tip (300 uL in the example) and
to 1000 uL in any case, and `declare_volume` to the largest configured well.

## Simulation

With `simulate: true` on the device, or `build_lab(..., simulate=True)` for the whole lab, the
configured back end is replaced by a recording back end
(a subclass of PyLabRobot's `LiquidHandlerBackend` that records each call and prints nothing; each
operation takes 1 s divided by `time_scale`). The deck, carriers, labware and trackers are
PyLabRobot's own, so the simulation exercises the driver and PyLabRobot's bookkeeping - **it rehearses
the call sequence, not the robot**: no geometry, collision, liquid-class or firmware check of the
real back end runs, the recording back end accepts every tip and every flow rate, and it never
fails or times out. PyLabRobot's chatterbox back ends are not used because they print to standard
output, which would corrupt an MCP server's stdio stream - for the same reason, do not configure one
as `module:Class` behind an MCP server.

## What was verified, against what

| What | Against |
|---|---|
| deck, carriers, labware, trackers, tip and volume checks, transfers on a rail-based (STARlet) and a slot-based (OT-2) deck, cancellation, stop during a stroke, failure handling, conformance kit | PyLabRobot 0.2.2, Python 3.13, recording back end |
| a full transfer, `backend_options` reaching the constructor | PyLabRobot 0.2.2 `LiquidHandlerChatterboxBackend` (output captured) |
| a missing `pylabrobot[usb]` named at connect | PyLabRobot 0.2.2 `STARBackend` without pyusb |
| time-outs, calls that never answer, a set-up that fails or is cut short, a port that is held, tips a back end refuses | stand-ins in the tests, written from the PyLabRobot 0.2.2 sources - they show that the bridge does what it says, not that a robot behaves like the stand-in |
| a transfer and the conformance kit in simulation | PyLabRobot 1.0.0b1 (pre-release), with the carriers renamed to `hamilton_tip_carrier_L5` / `hamilton_plate_carrier_L5_ac` - the 0.2 names are deprecated there and refused |

Not verified at all: any real back end beyond construction, any robot, any firmware, PyLabRobot's
behaviour when a call is cancelled or fails half way on hardware, and everything this page marks as
"read in the source".

## Before you trust this bridge

A person at the bench, with water, a fresh tip rack and the robot's emergency stop within reach:

1. **Connecting.** Watch the robot while labmux starts: what moves, how long it takes, what happens
   to a tip left on a channel. Set `connect_timeout_s` to more than that. Then start labmux with the
   robot switched off, and once more with too short a `connect_timeout_s`: the device must stay out
   of service, and reconnecting it afterwards must work without restarting labmux (from Python,
   `Lab.connect_device`: no front end of 0.1 reconnects a single device).
2. **Deck layout.** Compare the configured deck, carriers and rails with the robot, and check one
   pick-up and one aspirate position by eye at low speed in the vendor's or PyLabRobot's own tooling.
   The bridge relies entirely on PyLabRobot's deck and labware definitions for geometry.
3. **One stroke at a time.** Run `pick_up_tips`, `aspirate`, `dispense`, `drop_tips` once each and
   check that the robot does exactly that, with channel 1 (PyLabRobot's channel 0), and where the tip
   stands in the well when it aspirates and dispenses.
4. **Tip order.** Confirm that "next unused tip" takes A1, B1, ... H1, A2 of the rack you expect.
5. **Volumes and flow rates.** Weigh a few dispenses of water; the bridge uses the back end's default
   liquid class. Try the lowest and the highest flow rate you allow under `limits:`.
6. **Stop.** Start a long transfer and use the emergency stop of the lab: the robot must finish the
   stroke under way and do nothing more. Note how long a stroke takes, and set `stroke_wait_s` to more
   than that (and below the lab's `stop_timeout_s`).
7. **Failure.** Provoke an error the robot reports (an empty tip position declared as full): the
   device must refuse further motion, and report no confirmed stop, until it is reconnected.
8. **A slow stroke.** Find out what the robot does when PyLabRobot stops waiting for it (a stroke
   longer than the back end's read time-out): does it finish the stroke, and what does the next
   connect make of it?
9. **Cancellation.** Cancel a command during a stroke: the stroke must complete, then nothing else.
10. **Pin the version.** Keep `identity: {pylabrobot_version: ...}` at the version you checked.

Report what you find; until then treat every motion as supervised.

## Not supported yet

* More than one channel per stroke; the 96-head; the gripper (`move_plate` and friends).
* Volumes larger than one tip (no splitting into several strokes), or than 1000 uL.
* Tip height, blow-out, liquid classes, liquid-level detection, any `**backend_kwargs`.
* Labware other than tip racks and plates (troughs, tube racks), carriers other than plain tip and
  plate carriers, decks without a trash area.
* Asking the robot anything: which robot it is, whether a tip is on a channel, whether it is at rest.
* PyLabRobot's other machines (plate readers, heater-shakers, ...).
* PyLabRobot 1.0's new device API; the bridge imports the 0.2 front end, falling back from
  `pylabrobot.legacy` (1.0 betas) to `pylabrobot` (0.2).

## Tests

```bash
.venv/bin/python -m pytest tests/test_driver_pylabrobot.py -q
```
