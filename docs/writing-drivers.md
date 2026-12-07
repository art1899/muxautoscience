# Writing a driver

A driver is what puts one kind of instrument behind labmux's standard interface. It is a Python
class: a subclass of `labmux.Device` that inherits the capabilities the instrument offers (say
`TemperatureControl`) and implements their methods by talking to the instrument. Everything above
the driver - the safety pipeline, approvals, the emergency stop, the audit log, the chat and the
MCP server - then works for that instrument without further code.

This page goes from an instrument's manual to a driver that passes labmux's conformance checks.
It follows one complete driver, `acme.uv_chamber` in
[examples/plugin-package/src/acme_labmux/driver.py](../examples/plugin-package/src/acme_labmux/driver.py).
Its instrument, the ACME UVC-1 UV chamber, is made up: a lamp, a door switch and a seven-command
serial protocol, small enough to show every part of a driver on one page. The protocol is
written out in the module's docstring.

If your instrument speaks a simple line protocol (send a command, read one reply), a driver can
be a YAML file instead of Python: see [declarative-drivers.md](declarative-drivers.md). For an
instrument that already has an HTTP API, a SiLA 2 server or a PyLabRobot backend, look at the
bridges in [drivers/index.md](drivers/index.md) before writing anything.

A word on status, once: labmux is version 0.1. No driver in this repository, the shipped ones
included, has been run against its instrument; each has been run only against an emulator or a
fake of the instrument's protocol. The tools on this page check that a driver is well-formed and keeps labmux's
rules. They cannot check that the instrument does what the emulator does.

## Before you start

You need three things from the manual:

* **How to reach it**: the interface (RS-232, USB serial, TCP, HTTP) and the line settings.
* **The command set**: what to send, what comes back, how errors are reported, how the
  instrument identifies itself.
* **How it stops**: which command puts it into a safe state, and how long it takes to get there.

Then find the capabilities that describe what the instrument does. A capability is a standard
interface - the same commands, parameters, units and risk levels for every instrument of its
kind. List them, then look at one:

```bash
labmux plugins --group capabilities
```

```bash
labmux spec temperature_control
```

```text
temperature_sensing (Temperature Sensing): Measure a temperature.
  property temperature_c [required]: number, degC
      The temperature measured right now.
temperature_control (Temperature Control): Hold a block, plate nest, vessel, bath or chamber at a temperature.
  extends: temperature_sensing
  command set_temperature [required, risk low]
      Set the target temperature and start regulating towards it.
      param temperature_c: number, degC, -273.15 to 3000
      param ramp_rate_c_min: number, degC/min, > 0 to 6000, may be null (optional)
  command stop_temperature_control [required, risk low, stop]
      Switch heating and cooling off. The temperature then drifts towards ambient.
  property target_temperature_c [required]: number, degC, may be null
      The active setpoint, or null while temperature control is off.
```

`temperature_control` extends `temperature_sensing`, so a driver of it implements both.
`required` members must be implemented; members marked `optional` may be left out, and a
parameter marked `(optional)` may be omitted by the caller. The full catalogue,
with notes for driver authors under each capability, is [capabilities.md](capabilities.md). If
no capability fits your instrument, define one: see [extending.md](extending.md#capabilities).
The UV chamber needed its own (`acme_uv_exposure`); a thermostat bath would not.

## 1. Start from the scaffold

```bash
labmux new-driver acme.thermo_bath --capability temperature_control
```

```text
Wrote 6 file(s):
  acme-thermo-bath/pyproject.toml
  acme-thermo-bath/README.md
  acme-thermo-bath/src/acme_thermo_bath/__init__.py
  acme-thermo-bath/src/acme_thermo_bath/py.typed
  acme-thermo-bath/src/acme_thermo_bath/driver.py
  acme-thermo-bath/tests/test_driver.py

Next:
  write the methods of acme-thermo-bath/src/acme_thermo_bath/driver.py that raise NotImplementedError, and stop()
  labmux check --driver acme-thermo-bath/src/acme_thermo_bath/driver.py
  cd acme-thermo-bath && pip install -e '.[test]' && pytest
```

The name (`acme.thermo_bath`) is the driver's registry name: lowercase, dot-separated, starting
with something you own. It must not be the name of another registered driver. `driver.py` has one
method per capability member, each raising `NotImplementedError`, with the capability's contract in
its docstring. `pyproject.toml` registers the driver under the `labmux.drivers` entry point and
depends on `labmux>=0.1,<0.2`, the minor version it was generated with. After `pip install -e
acme-thermo-bath` every lab configuration can say `driver: acme.thermo_bath`; until then the name
is unknown (`labmux check --driver acme.thermo_bath` answers `unknown driver 'acme.thermo_bath'`),
so name the driver by its file, as below. `labmux new-driver --yaml` writes a declarative driver
file instead.

For an instrument that needs a capability of its own, write the capability first and give
`new-driver` its file:

```bash
labmux new-capability acme_osmometry
labmux new-driver acme.osmometer --capability ./acme_osmometry.py:AcmeOsmometry
```

The driver then imports it (`from acme_osmometry import AcmeOsmometry`), which works once the
capability is in an installed package: register it under `[project.entry-points."labmux.capabilities"]`,
`pip install -e` that package, and add it to the driver's `dependencies` - the `Next:` lines of
both commands say so. `--capability` also takes `package.module:Class`, and, for a capability that
is registered already, its id ([extending.md](extending.md#capabilities)).

`labmux check --driver` lists what is left to do:

```bash
labmux check --driver acme-thermo-bath/src/acme_thermo_bath/driver.py
```

```text
acme-thermo-bath/src/acme_thermo_bath/driver.py:AcmeThermoBath: PROBLEMS
  warning: acme.thermo_bath.set_temperature.temperature_c: accepts the whole range of capability 'temperature_control' (-273.15 to 3000); narrow it to what this instrument can do with limits = {'set_temperature': {'temperature_c': {'min': ..., 'max': ...}}}
  warning: acme.thermo_bath.set_temperature.ramp_rate_c_min: accepts the whole range of capability 'temperature_control' (above 0 to 6000); narrow it to what this instrument can do with limits = {'set_temperature': {'ramp_rate_c_min': {'min': ..., 'max': ...}}}
  warning: acme.thermo_bath: has no simulator() of its own, so the driver's own code was not exercised here - only what it declares was checked. (A lab can still simulate such a device with a generic twin of its capabilities, but that runs the twin's code, not this driver's.) To make it testable without the instrument, give it a simulator() that returns an EmulatedTransport around a small protocol emulator (labmux.transports.LineEmulator).
  unfinished (still raise NotImplementedError): set_temperature, stop_temperature_control, temperature_c, target_temperature_c, stop

Not ready: see the problems above.
```

It exits with status 1 while there is an error or a member that still raises
`NotImplementedError`; warnings alone do not fail it.

## 2. Describe the driver

The class attributes say what the driver is. From the UV chamber:

```python
class AcmeUvChamber(Device, AcmeUvExposure):
    """ACME UVC-1 UV chamber (a made-up instrument): timed UV-C exposure behind a door switch.

    The lamp runs at 10 to 100 % power in whole percent; exposures last at
    most one hour.  A stop switches the lamp off and leaves the door as it is.
    """

    driver = "acme.uv_chamber"
    vendor = "ACME"
    model = "UVC-1"
    maturity = Maturity.EXPERIMENTAL
    transport_kind = "stream"
    transport_defaults: ClassVar[Mapping[str, Any]] = {
        "baudrate": 9600,
        "write_termination": "\r\n",
        "read_termination": "\r\n",
    }
    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "expose_uv": {"intensity_pct": {"min": 10, "max": 100}, "duration_s": {"max": 3600}},
    }
```

* The **docstring's first paragraph** is how the device is described to operators and to the
  model (`labmux describe` prints it). Say what the instrument is and what it cannot do.
* **`driver`** is the registry name. It must not be the registry name of another registered
  driver, also not by inheritance: a class derived from a registered driver inherits its name
  unless it sets one, and `build_lab` refuses it (`calls itself 'newera.ne1000', which is the
  registry name of another driver`), so a subclass gives itself a name of its own. A class without
  a `driver` of its own is treated as a base class: its class statement may leave capability
  members to subclasses, but creating a device of it while a member is missing is refused.
* **`maturity`** is one of `experimental`, `community`, `verified`. See [Maturity](#maturity).
  `simulated` is reserved for labmux's own simulators, transport-less subclasses of
  `labmux.sim.SimDevice`; any other class that declares it is refused when the class statement
  runs. Whether a device is simulated follows from how it was built (`simulate: true`, an
  emulator), never from the maturity its class declares.
* **`transport_kind`** is `"stream"` for bytes over serial, TCP or VISA, `"http"` for an
  instrument with a web API, `None` for a driver that needs no transport (a vendor SDK). The site
  chooses the actual transport in its lab configuration; the driver only says which kind it
  needs, and gets it as `self.transport`.
* **`transport_types`** (optional) restricts the transport types the driver works with, by their
  registry names: `transport_types = ("serial",)` for an instrument whose protocol exists only on
  RS-232. A lab that gives the device another type is refused with a message that lists these; so
  is a device built in Python on another transport. An emulator stands in for any type. Empty (the
  default) allows every transport of the driver's `transport_kind`.
* **`connect_effects`** (optional) is one sentence, at most 300 printable characters, on what
  connecting does to the instrument beyond identifying it and reading it: writing settings,
  homing, initialising a robot. `describe_device` shows it, and `labmux check --connect` shows it
  before it asks for confirmation. Declare it whenever `on_connect()` sends anything but queries
  ([4. Identify the instrument](#4-identify-the-instrument)).
* **`transport_defaults`** are the line settings the manual prescribes. They are merged under the
  device's `transport:` section in the lab configuration: the site's values win key by key, and a
  default the chosen transport has no setting for is dropped (a TCP bridge has no baud rate). A
  `type` key here is a configuration error - the site always chooses the type. A transport that
  several devices share by name (`transports:` in the configuration) takes no driver defaults.
* **`limits`**, **`risks`**, **`escalations`** and **`unsupported_params`** are covered in
  [Limits and risks](#limits-and-risks).
* **`Options`** is a pydantic model of settings the site gives under `options:` (a syringe
  diameter, a channel count). The scaffold writes an empty one; the UV chamber needs none.

## 3. Talk to the instrument

A stream transport offers `ask(text)` (send one line, return the one-line reply, atomically),
`send`, `receive`, `write`, `read_until`, `read_exactly` and `exclusive()` for an exchange of
several messages that nothing else may interleave with. Line endings come from the transport's
settings. The UV chamber wraps the two reply shapes of its protocol:

```python
async def _ok(self, line: str) -> None:
    """Send a command that answers ``OK`` or ``ERR <n>``."""
    reply = await self.transport.ask(line)
    if reply == "OK":
        return
    code = reply[4:].strip() if reply.startswith("ERR ") else None
    if code is not None:
        raise DeviceError(
            f"{self.id}: {_ERRORS.get(code, 'the chamber reported an error')} (sent {line!r})",
            device_code=code,
            hint="Read door_closed and uv_lamp_on to see the chamber's state.",
        )
    raise CommunicationError(
        f"{self.id}: unexpected reply {reply!r} to {line!r}",
        hint="Check that the instrument on this port is an ACME UVC-1 and that the line settings "
        "are 9600 baud, 8N1.",
    )
```

Raise the classes in `labmux.errors`, always with a `hint` that says what to do next - the reader
is often a language model, sometimes an operator at 2 am. `DeviceError` is for faults the
instrument reports (put its own code in `device_code`), `CommunicationError` for replies that
make no sense or a line that is gone, `InterlockError` for preconditions that are not met. A raw
`ValueError` or `OSError` must not leave the driver. A timeout of the transport arrives as
`CommandTimeoutError` already; let it pass.

When an exchange is cut short (a time limit, a cancellation), the stream transport remembers
that a late reply may still come and resynchronises before its next write: it waits until the
line has been silent for `resync_settle_s` (default 0.2 s), at most `resync_timeout_s` (default
2 s). The driver does not have to handle this, but should know that the first exchange after an
interruption takes that much longer.

## 4. Identify the instrument

`on_connect()` runs after the transport is open. Use it to check that the instrument on the other
end is the kind this driver is for - talking to the wrong device is how hardware gets damaged.
`identify()` returns what the instrument says about itself:

```python
async def on_connect(self) -> None:
    reply = await self.transport.ask("*IDN?")
    parts = [part.strip() for part in reply.split(",")]
    if len(parts) != 4 or parts[:2] != ["ACME", "UVC-1"]:
        raise IdentityMismatchError(
            f"{self.id}: the instrument answered {reply!r}, which is not an ACME UVC-1",
            hint="Check which instrument is connected to this port.",
        )
    self._idn = parts


async def identify(self) -> dict[str, Any]:
    _, model, serial, firmware = self._idn
    return {"vendor": "ACME", "model": model, "serial": serial, "firmware": firmware}
```

`on_connect()` runs whenever the device is connected: when the lab starts (a restart of labmux is
how an operator reconnects a device in 0.1), when Python code calls `Lab.connect_device`, after a
reset of an emergency stop that was engaged when the lab started, and with `labmux check --connect`. Keep it to queries where you can. If it must act - write the instrument's
settings, home an axis, initialise a robot - say so in `connect_effects` (one sentence, shown
before anyone connects):

```python
connect_effects = "writes the syringe diameter and a two-phase program to the pump"
```

The keys of `identify()` are what a site can pin in its lab configuration, so that one particular
unit is required (`*` is a wildcard):

```yaml
devices:
  uv_1:
    driver: acme.uv_chamber
    transport: {type: serial, port: /dev/ttyUSB0}
    identity: {serial: "UVC1-0042"}
```

If the instrument reports anything else when it connects, the device stays out of service with an
`IdentityMismatchError` until an operator corrects the cabling or the configuration. With
`identity: {serial: "UVC1-9999"}` and the unit `UVC1-0042` on the line,
`labmux check -c lab.yaml --connect --yes` reports (shortened):

```text
uv_1 [REAL, acme.uv_chamber]: error
  identity: {"vendor": "ACME", "model": "UVC-1", "serial": "UVC1-0042", "firmware": "1.2"}
  OUT OF SERVICE: device 'uv_1' is not the instrument the configuration expects: serial is 'UVC1-0042', expected 'UVC1-9999'
  hint: Another instrument may be connected where this one should be (a re-plugged adapter, two units swapped). An operator must check the cabling or correct the configuration; nothing will be sent to this device until then.
```

The check is skipped for simulated devices. Return identity fields that tell units apart - a serial number
above all - and nothing secret.

## 5. Implement the capability

Each capability member becomes an ordinary `async def` method with the **same parameter names**
as the capability's declaration. Do not decorate it with `@command` or `@prop`: the capability
owns the contract (description, units, ranges, risk), and the driver only implements it. A
method may accept extra parameters if they have defaults; a capability parameter the instrument
does not offer is removed with `unsupported_params` (see [Limits and risks](#limits-and-risks))
rather than ignored.

The UV chamber's exposure command, complete:

```python
async def expose_uv(self, intensity_pct: float, duration_s: float) -> ChamberExposureResult:
    power = round(intensity_pct)
    await self._ok(f"PWR {power}")
    try:
        await self._ok("ON")
    except BaseException:
        # The lamp may have come on even though the reply was lost: whatever went wrong,
        # this command switches off what it may have started.
        with contextlib.suppress(Exception):
            await asyncio.shield(self._ok("OFF"))
        raise

    async def sleep(seconds: float) -> None:
        await asyncio.sleep(seconds)
        if not await self._flag("LAMP?"):  # switched off from elsewhere: never report success
            raise CommandStoppedError(
                f"{self.id}: the UV exposure was stopped before its {duration_s:g} s were up",
                hint="Read uv_lamp_on and door_closed to see the chamber's state.",
            )

    # run_for switches the lamp off at the end, and also when the wait is cut short.
    await run_for(duration_s, then=self.stop_uv_exposure, sleep=sleep, what="UV exposure")
    return {
        "exposed_s": float(duration_s),
        "intensity_pct": float(power),
        "lamp_hours_h": await self.lamp_hours_h(),
    }
```

It shows the four rules that every command which starts something has to keep.

**A command that fails after it has started something stops it itself.** The lab calls the
driver's `stop()` when a command is cancelled or exceeds its time limit - not when the command
fails on its own. Here, a lost reply to `ON` may mean the lamp is on: the `except` branch switches
it off before the error goes up. Write such clean-up with `try`/`finally` or `try`/`except`, and
shield it from a second cancellation.

**Cancellation arrives as `asyncio.CancelledError`; let it pass.** Long-running commands
(`long_running=True` in the capability) are cancellable by default: cancelling the job interrupts
the method. Tidy up and re-raise. A handler that swallows the cancellation and returns normally
is reported by the conformance kit:

```text
error: acme.swallower.start_stirring: swallowed its cancellation and returned normally; clean up, then let asyncio.CancelledError propagate so that the job is recorded as cancelled
```

**A command ended early by a stop never returns a result.** The exposure did not last its
duration; reporting success would be a lie. If the driver notices that what it was waiting for
was stopped from elsewhere - by the capability's stop command, by `stop()`, by the stop key on the
instrument, here by the door being opened - it raises `labmux.errors.CommandStoppedError` (error
code `stopped`) saying how far it got. Under a lab the job then ends as cancelled. When a stop
command sent through the lab (here `stop_uv_exposure`) ends a running command of the same
capability, the lab ends that job itself, before the driver notices. The job's state is then
`cancelled` and its `error` is:

```text
{'code': 'stopped', 'message': 'uv_1.expose_uv was stopped by stop_uv_exposure (job job-8c6a49dc)', 'retryable': False}
```

Called directly, without a lab, the same command ends with the driver's `CommandStoppedError`.

**Timed waits use `labmux.run_for`.** `run_for(duration_s, then=..., sleep=..., what=...)` waits
in steps of one second (of a two-hundredth of the duration when that is longer), reports progress
to the job, and runs `then` when the time is up
*and* when the wait is cut short. `then` runs shielded, and the lab may call `stop()` after it:
both must be safe to run twice. The `sleep` argument lets the driver check the instrument between
steps, as the UV chamber does with `LAMP?`.

### Results

A command returns what its capability declares (here `UvExposureResult`: `exposed_s` and
`intensity_pct`). labmux checks the returned value against the declaration; a result that does
not match becomes a `DriverError` that tells the caller the instrument has probably acted. A
driver may add fields of its own next to the declared ones - they are passed on. To keep the
driver's code typed, declare them in a subclass of the capability's result type:

```python
class ChamberExposureResult(UvExposureResult):
    """The capability's result, plus a field that only this instrument reports."""

    lamp_hours_h: Annotated[float, Q(description="Lamp operating hours after the exposure.")]
```

### Properties and device-specific members

Properties are `async` methods without parameters that return the declared type. Reading one
must not change anything on the instrument or the sample. labmux checks the returned value; a
property that returns `"fast"` where a number is declared fails the conformance check with
`driver_error: ... which is not what the property is declared to be`.

What only your instrument has goes on the driver class itself, with the decorators a capability
uses. The same naming and unit conventions apply (the conformance kit lints them):

```python
@prop
async def lamp_hours_h(self) -> float:
    """Hours the lamp has been on in its life. The manual says to replace it at 8000 h."""
    reply = await self.transport.ask("HOURS?")
    try:
        return float(reply)
    except ValueError:
        raise CommunicationError(f"{self.id}: unexpected reply {reply!r} to 'HOURS?'") from None
```

A device-specific command is declared with `@command(risk=...)` in the same way; `risk` is
mandatory. Raw passthrough, calibration writes and service modes are declared with
`opt_in=True`: they stay switched off until a lab configuration enables them for a device
(`enable: [name]`).

## 6. stop() and stop commands

`stop()` brings the instrument to its safe state as fast as is safe. "Safe" depends on the
instrument and is not always "off": a heater is switched off, a pump stopped, but an incubator
keeps holding its setpoint and a centrifuge brakes with its lid locked. A driver whose commands
act on hardware cannot be created without one (see [Common mistakes](#common-mistakes)).

The lab calls `stop()` on an emergency stop, when a device is stopped (`stop_device`), and when a
command that acts does not run to its end - its job is cancelled, or it exceeds its time limit.
It is not called when a command fails on its own (see above), and not when the lab closes:
closing a lab (`Lab.close()`, ending `labmux chat` or `labmux serve`) cancels unfinished jobs and
stops no device.

Write `stop()` for the worst moment:

* **It must be idempotent and must tolerate overlap.** It can be called twice in a row and twice
  at the same time for one incident (by the stop itself and by the command it interrupted, on its
  way out). It must not raise when the instrument is already idle. The conformance kit calls it
  when idle, a second time, and twice at once.
* **It can run right after an interrupted exchange** and must not depend on what the
  interrupted command was doing. The transport resynchronises first; if the line cannot be
  brought back into step, the stop fails with a `CommunicationError` and counts as not confirmed.
* **It must not wait for the instrument to finish.** The lab gives it `safety.stop_timeout_s`
  (default 10 s) and then gives up. A stop that raises, times out or is cancelled counts as not
  confirmed; where it followed a command that was cut short, the device is taken out of service
  until an operator reconnects it.

The UV chamber's `stop()` is one command, because `OFF` answers `OK` whether or not the lamp was
on:

```python
async def stop(self) -> None:
    await self._ok("OFF")
```

**Stop commands** are capability commands declared with `stop=True`, such as `stop_uv_exposure`,
`stop_stirring` or `stop_spin`. Nothing holds them back: no approval, deny rule, rate limit,
interlock, emergency-stop latch or plugin rule is consulted for them, and they may run while the
device is busy. They take no parameters and have risk `low`. Where coming to rest takes a long
time, the stop command does not wait for it and a property says when rest is reached - the
centrifugation capability's `stop_spin` returns at once, and `rotor_at_rest` tells when braking
is over.

## 7. precheck: interlocks

`precheck(command, params)` checks a precondition before a command runs and raises
`InterlockError` when it is not met:

```python
async def precheck(self, command: str, params: Mapping[str, Any]) -> None:
    if command == "expose_uv" and not await self._flag("DOOR?"):
        raise InterlockError(
            f"{self.id}: the chamber door is open; the UV lamp cannot be switched on",
            hint="Ask a person to close the chamber door, then send the request again.",
        )
```

The lab calls it when a request is submitted - before anyone is asked to approve it, so that
nobody approves a request that cannot run - and again right before the command runs, because a
request can wait a long time in between. Keep it cheap (a status query, not a measurement) and
free of side effects: it must not move, switch or reset anything, and must give the same answer
when asked twice about the same state. It is never called for stop commands.

`precheck` is a software check at two moments. Once the lamp is on, the door can still be opened
by hand; what must never happen needs an interlock in the instrument (the UVC-1 switches its lamp
off when the door opens). Under a lab, `Lab.submit` raises the `InterlockError` and no job is
made; in the wire form that a model or an MCP client receives it reads:

```text
{'code': 'interlock', 'message': 'uv_1: the chamber door is open; the UV lamp cannot be switched on', 'retryable': False, 'hint': 'Ask a person to close the chamber door, then send the request again.'}
```

## Limits and risks

A capability's ranges are deliberately generous - `temperature_control` accepts -273.15 to
3000 degC - so that every instrument of the kind fits. A driver narrows them to what its
instrument can really do, and the conformance kit warns about every setpoint that still accepts
the capability's whole range.

* **`limits`** - `{command: {parameter: {"min": ..., "max": ..., "allowed": [...]}}}`. A narrowed
  range is what callers are shown and what every request is validated against. An optional
  parameter whose default is `null` stays optional when its values are narrowed; one whose
  default falls outside the narrowed range loses that default and becomes required, so that a
  limit cannot be bypassed by leaving the parameter out. Only top-level parameters can be
  narrowed; nested fields (the stages of a thermal profile) cannot.
* **`risks`** - `{command: Risk}` raises a command's risk on this instrument (an overhead stirrer
  whose impeller is within reach). Risk can be raised, never lowered; trying is an error when the
  driver is created:

  ```text
  error: acme.lowered: could not be created: configuration_error: driver 'acme.lowered': cannot lower the risk of acme_lowered.start_stirring from low to safe
  ```

  The risk of a stop command cannot be changed at all.
* **`escalations`** - `{command: [Escalation(param, risk, above=...|below=...|equals=..., reason=...)]}`
  raises the risk of a request when a parameter crosses a threshold, with a reason that the
  approver is shown. Where a command takes one of several alternative parameters (a spin given as
  `speed_rpm` or as `rcf_xg`), an escalation on one of them does not hold a request given as
  another: give each alternative its own threshold. labmux does not convert between them; the
  lint warns about an escalation that covers one alternative and not the others.
* **`unsupported_params`** - `{command: [parameter, ...]}` removes optional parameters the
  instrument does not have; they disappear from the published schema, so nobody is offered them.

A site can narrow further, and raise further, in its lab configuration (`limits:`, `risks:`,
`escalations:` per device; see [configuration.md](configuration.md#limits-risks-and-escalations)),
where a limit or an escalation on one alternative is refused unless the others have one too. A
device's description leaves out an escalation that its limits put out of reach. Neither a driver nor
a site can widen a capability's range or lower a risk: loosening is done in the open, by a person,
with standing approvals in the safety policy.

## 8. The emulator: run the driver without the instrument

An emulator plays the instrument's side of the protocol. Returned from the driver's
`simulator()` classmethod, it makes `simulate: true` in a lab configuration run *the driver's own
code* - parsing and error handling included - with nothing plugged in, and it is what the
conformance kit exercises. For a line protocol, subclass `labmux.transports.LineEmulator` and
answer one line at a time:

```python
class AcmeUvEmulator(LineEmulator):
    def __init__(self, serial: str = "UVC1-0042") -> None:
        super().__init__(command_termination="\r\n", reply_termination="\r\n")
        self.serial = serial
        self.door_closed = True
        self.lamp_on = False
        self.power_pct = 100
        self.lamp_hours_h = 1234.5
        self.received: list[str] = []

    def reset(self) -> None:  # called when the transport opens: the power-on state
        super().reset()
        self.lamp_on = False

    def handle(self, line: str) -> str:
        self.received.append(line)
        if line == "*IDN?":
            return f"ACME,UVC-1,{self.serial},1.2"
        if line == "DOOR?":
            return "1" if self.door_closed else "0"
        ...
        return "ERR 1"
```

```python
@classmethod
def simulator(cls, options: BaseModel) -> BaseTransport | None:
    return EmulatedTransport(AcmeUvEmulator(), write_termination="\r\n", read_termination="\r\n")
```

For a quick test, `ScriptedEmulator({"*IDN?": "ACME,UVC-1,1,1.2", "DOOR?": "1"})` answers from a
table and records every line it received. An emulator is only as good as your reading of the
manual: keep it to what the manual says, and write down where you had to guess.

What `simulate: true` builds, in order of preference:

1. the driver against its own emulator, if `simulator()` returns one;
2. the driver itself, if it needs no transport and sets `self_simulating = True` (a driver
   around a vendor SDK with a dry-run mode);
3. otherwise a **generic twin**: a simulated device composed from the registered simulator of each
   capability. It has the driver's standard commands, limits and risks, but none of its
   device-specific members, and it knows only what the driver's class publishes - anything that
   lives in the instrument (a stored program name, a gauge's pressure reference) is the
   simulator's default. labmux adds a warning to the lab when the twin lacks something the
   driver offers.

In simulation every device gets its own emulator, also where the real devices share one
transport; devices that share a bus do not see each other's state in a dry run.

## 9. The conformance kit

`labmux check --driver` runs the checks that need neither the instrument nor a test file. It
accepts a registered name, `module:Class`, `path/to/driver.py[:Class]` or a `.yaml` driver file;
`--option KEY=VALUE` passes driver options.

```bash
labmux check --driver acme.uv_chamber
```

```text
acme.uv_chamber: ok
  exercised on the simulation: stop_uv_exposure
  not exercised (they act; give parameters in a test): expose_uv

All checks passed.
```

Commands that act need parameters to be run, so the full check lives in the driver's tests, with
`labmux.testing.check_driver`. The `exercise` mapping says how to run each acting command; give
short durations:

```python
import pytest
from labmux.testing import check_driver

from acme_labmux.driver import AcmeUvChamber

pytestmark = pytest.mark.anyio


async def test_conforms() -> None:
    report = await check_driver(
        AcmeUvChamber, exercise={"expose_uv": {"intensity_pct": 50, "duration_s": 0.05}}
    )
    assert report.ok, report.summary()
```

```text
acme.uv_chamber: conforms (0 error(s), 0 warning(s))
  exercised: stop_uv_exposure, expose_uv
```

(The tests need an `anyio_backend` fixture that returns `"asyncio"`; the scaffold writes one.)

What the kit checks:

* without creating a device: the class builds an interface; it has a registry name, a docstring
  and a `stop()`; its own commands and properties follow the naming and unit conventions; every
  non-standard capability it implements passes the lint against the standard library (a member
  that a standard capability also defines, or a capability id the library uses, is an error, and
  `build_lab` refuses such a device too); every setpoint has been narrowed from the capability's
  range. Two lint warnings concern the declarations: an escalation of the capability's or the
  driver's own that covers one alternative of an `exactly_one_of` / `at_most_one_of` group but not
  the others, and a parameter that takes text, a list or a map without a bound (`maxLength` or
  `pattern`, `maxItems`, `maxProperties`; `labmux.capabilities.types.Name` is one), since every
  accepted call is written to the audit log whole;
* against the driver's emulator, with a device named after the driver (`acme.uv_chamber` becomes
  `acme_uv_chamber`, the name its messages use): it connects and identifies itself (an
  `identify()` that raises reads "identify() of driver 'acme.uv_chamber' failed for device
  'acme_uv_chamber': ..."); every property reads and has
  its declared type; `stop()` works when idle, a second time and twice at once; every stop
  command works when idle and a second time; every read-only command without required
  parameters runs; every command in `exercise` runs and returns what it declares, the device is
  read and stopped after it, and a long-running cancellable one is started a second time,
  cancelled shortly after it has started, and must let the cancellation through; the device
  reconnects after a disconnect. A `stop()` or a command that swallows its cancellation is an
  error, reported within the check's time limit instead of hanging the check.

What it does not check, and cannot: whether the instrument does what the emulator does. A driver
without `simulator()` gets only the first group, with a warning. Add tests of your own for the
failure paths the manual describes - error replies, the interlock, a stop from elsewhere, the
wrong instrument on the port. The example package tests the last three in
[tests/test_driver.py](../examples/plugin-package/tests/test_driver.py).

## 10. Try it on the instrument

With the instrument connected and a lab configuration that names it, `--connect` connects,
identifies and reads every property once. No command is sent, but connecting runs the driver's
`on_connect()`, which for some instruments acts (the NE-1000 driver writes the syringe diameter and
a program to the pump; the PyLabRobot bridge initialises the robot, which moves it). For a device
that is not simulated it asks for confirmation first and shows what the driver declares in
`connect_effects` - one more reason to declare it; `--yes` gives the confirmation on the command
line:

```bash
labmux check -c lab.yaml --driver acme.uv_chamber --connect --yes
```

Shown here against the emulator running as a separate program behind the `acme.pipe` transport
(see [extending.md](extending.md#transports)), which labmux cannot tell from real hardware:

```text
acme.uv_chamber: ok
  exercised on the simulation: stop_uv_exposure
  not exercised (they act; give parameters in a test): expose_uv

uv_1 [REAL, acme.uv_chamber]: idle
  identity: {"vendor": "ACME", "model": "UVC-1", "serial": "UVC1-0042", "firmware": "1.2"}
  door_closed = true
  lamp_hours_h = 1234.5 h
  uv_lamp_on = false

All checks passed.
```

After that, use the driver under supervision: with the default safety policy, every command of an
`experimental` driver that acts (stop commands excepted) needs a person's approval, whatever its
risk level, unless a standing approval covers it (`safety.supervise_experimental`). Start with the smallest settings, watch the instrument, and
keep a hand near its own stop button. labmux's emergency stop is software; it is not a substitute
for the instrument's.

## Maturity

`maturity` tells operators and the model how far to trust a driver. It is shown wherever the
device is described.

| value | meaning |
|---|---|
| `experimental` | Written from the documentation and run against an emulator only. |
| `community` | Reported working on real hardware by at least one lab. |
| `verified` | Tested on real hardware by the driver's maintainers. |
| `simulated` | No hardware involved: one of labmux's simulators. Reserved for transport-less subclasses of `labmux.sim.SimDevice`; a driver never declares it. |

A new driver is `experimental`, and stays so until a person has run it at the bench and checked
what it does. Passing the conformance kit does not change that. Say in the driver's
documentation what you tested and against what, what rests on your reading of the manual, and
what a lab should check before it trusts the driver; the pages under [drivers/](drivers/index.md)
each have such a section, "Before you trust this driver" (or "bridge"), for example
[mettler-sics.md](drivers/mettler-sics.md), and so do the two YAML drivers labmux ships
([declarative-drivers.md](declarative-drivers.md#the-shipped-examples)).

## Use it without packaging, or package it

While you write it, a lab configuration can load the driver straight from its file - no
installation, no entry point:

```yaml
devices:
  bath_1:
    driver: ./drivers/thermo_bath.py:AcmeThermoBath
    simulate: true
```

A relative path is resolved against the configuration file's directory. `driver:` also accepts
an import path (`acme_labmux.driver:AcmeUvChamber`), a registered name (`acme.uv_chamber`) and a
declarative driver file (`./drivers/os20_stirrer.yaml`). `labmux check` runs the conformance
checks on drivers referenced in any of these ways.
To publish the driver, package it with an entry point under `labmux.drivers`, as the scaffold
does; [extending.md](extending.md) explains how labmux finds it.

## Common mistakes

Each of these is caught by `labmux check --driver`: by the conformance kit, when the device is
created, or already when the class is defined (the module then cannot be loaded at all, and the
check says `CANNOT BE LOADED`). The messages are the real ones.

**Commands that act, and no `stop()`.**

```text
error: acme.no_stop: has commands that act on hardware (start_stirring, stop_stirring) but does not define stop()
```

Creating such a device raises a `ConfigurationError` that says the same. If there is truly
nothing to stop, write an explicit no-op and say why.

**`stop()` that fails when there is nothing to stop.**

```text
error: acme.fragile_stop.stop: when idle: failed: RuntimeError: nothing to stop (stop() must be idempotent)
```

The next three are found when the class is defined. `labmux check --driver
drivers/stirrer.py:Redecorated` then reports the module as not loadable:

**Re-declaring a capability command in the driver.**

```text
drivers/stirrer.py:Redecorated: CANNOT BE LOADED
  /path/to/drivers/stirrer.py failed to load: Redecorated.start_stirring implements stirring.start_stirring; remove the @command / @prop decorator
  hint: The capability owns the contract. Adjust risk or limits with the driver's 'risks', 'escalations' and 'limits' attributes instead.
```

**Renaming a parameter.**

```text
/path/to/drivers/stirrer.py failed to load: WrongSignature.start_stirring does not match stirring.start_stirring(self, speed_rpm: ..., duration_s: ... = None) -> 'None': does not accept ['speed_rpm'] and requires extra parameters ['rpm']
```

(The real message prints the full annotations where `...` stands.)

**Leaving out a required member.**

```text
/path/to/drivers/stirrer.py failed to load: Incomplete claims capability 'stirring' but does not implement: stirring_speed_rpm
```

**A number without a unit** in a device-specific command or property:

```text
error: acme.unitless.set_brightness.level: is a number without a unit; name it with a unit suffix (temperature_c, volume_ul), or declare Q('<unit>'), or Q('1') if it has none
```

**A property that returns the wrong type.**

```text
error: acme.bad_property.stirring_speed_rpm: could not be read after connecting: driver_error: driver 'acme.bad_property' returned 'fast' for acme_bad_property.stirring_speed_rpm, which is not what the property is declared to be: value: Input should be a valid number, unable to parse string as a number
```

**Swallowing the cancellation** (found only when the command is in `exercise`):

```text
error: acme.swallower.start_stirring: swallowed its cancellation and returned normally; clean up, then let asyncio.CancelledError propagate so that the job is recorded as cancelled
```

**Lowering a risk** - see [Limits and risks](#limits-and-risks).

**A registry name that is not lowercase and dotted.**

```text
error: AcmeStirrer: driver name 'AcmeStirrer' must be lowercase and dot-separated, e.g. 'acme.thermo_bath'
```

**A device-specific `stop_...` command that is not a stop command** (a warning: it would be held
back by approvals and the emergency stop like any other command):

```text
warning: acme.stop_named.stop_pump: is named like a stop command but is not declared with stop=True, so it can be held back by approvals and by the emergency stop
```

**A device-specific member with a standard name** (a warning: callers would take it for the
standard one):

```text
warning: acme.std_name.temperature_c: has the name of a standard member of capability 'temperature_sensing'; implement that capability (so that callers get the standard contract) or choose another name
```

**Not narrowing a setpoint** (a warning; see the scaffold's output in step 1).

## See also

* [extending.md](extending.md) - every kind of plugin, and how labmux finds them.
* [declarative-drivers.md](declarative-drivers.md) - drivers as YAML files.
* [concepts.md](concepts.md) and [specification.md](specification.md) - the model behind
  capabilities, risk, jobs and approvals.
* [configuration.md](configuration.md) - the lab configuration a driver is used from.
* [examples/scripting](../examples/scripting/README.md) - driving a lab from a Python script, without a model.
* [../SAFETY.md](../SAFETY.md) - what labmux's safety measures do and do not cover.
