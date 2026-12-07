# Extending labmux

labmux is extended from the outside. A separate Python package can add a capability, a
simulator, a driver, a safety rule, a transport or a model backend; once the package is
installed, every lab configuration on that machine can use what it adds. Nothing in labmux has
to change, and nothing in labmux names the package.

This page explains how labmux finds such plugins, then takes each of the six kinds in turn,
using a complete example package that adds one of each:
[examples/plugin-package/](../examples/plugin-package/). Apart from the one under "Without a
package", every code excerpt below is taken from that package, and its tests run every piece. Writing a driver - the most common extension - has
a page of its own: [writing-drivers.md](writing-drivers.md).

## How labmux finds plugins

labmux keeps one registry of named plugins, in six groups:

| group | what a name stands for | entry-point group | used in a lab configuration as |
|---|---|---|---|
| `capabilities` | a capability definition (a `labmux.Capability` subclass) | `labmux.capabilities` | the capabilities of a driver |
| `simulators` | a simulated implementation of the capability with the same name | `labmux.simulators` | `simulate: true` |
| `drivers` | a `labmux.Device` subclass | `labmux.drivers` | `driver: acme.uv_chamber` |
| `transports` | a `labmux.transports.BaseTransport` subclass | `labmux.transports` | `transport: {type: acme.pipe, ...}` |
| `safety_rules` | a `labmux.safety.rules.SafetyRule` subclass | `labmux.safety_rules` | `safety: {rules: [{use: acme.uv_exposure_limit}]}` |
| `backends` | a `labmux.agent.ModelBackend` subclass | `labmux.backends` | `agent: {backend: acme.status}`, `labmux chat --backend` |

The registry is filled from three sources, in this order:

1. the plugins that ship with labmux;
2. **entry points** of installed packages - a standard Python packaging mechanism: a package
   declares, in its `pyproject.toml`, names that other programs can look up;
3. objects registered while the program runs, with `labmux.registry.registry.register(...)`.

A later source can never replace a name an earlier one provides: a package that declared
`ika.hotplate` a second time would change what existing lab configurations mean. The newcomer is
ignored, and the clash is reported as a problem (shown by `labmux plugins` as `problem: ...` and
added to the lab's warnings). Registering a taken name at run time raises a
`ConfigurationError`. Choose names that start with something you own - `acme.` for drivers,
rules, transports and backends, `acme_` for capability ids (which must be snake_case).

Plugins are imported when first used, not when labmux starts. A plugin whose import fails is
still listed by `labmux plugins`, marked `CANNOT BE LOADED` with the reason, and labmux itself
keeps working. An entry point whose module is missing from the installed package reads "driver
'acme.uv_chamber' (from <distribution>) could not be loaded: its entry point names a module that
does not exist (<module>)".

The entry points of the example package, from its
[pyproject.toml](../examples/plugin-package/pyproject.toml):

```toml
[project.entry-points."labmux.capabilities"]
acme_uv_exposure = "acme_labmux.capability:AcmeUvExposure"

[project.entry-points."labmux.simulators"]
acme_uv_exposure = "acme_labmux.sim:SimAcmeUvExposure"

[project.entry-points."labmux.drivers"]
"acme.uv_chamber" = "acme_labmux.driver:AcmeUvChamber"

[project.entry-points."labmux.safety_rules"]
"acme.uv_exposure_limit" = "acme_labmux.rules:UvExposureLimit"

[project.entry-points."labmux.transports"]
"acme.pipe" = "acme_labmux.transport:PipeTransport"

[project.entry-points."labmux.backends"]
"acme.status" = "acme_labmux.backend:StatusBackend"
```

The key is the name a lab configuration uses; the value is `module:attribute`. Names that
contain a dot must be quoted in TOML.

### Without a package

For a plugin that only one lab uses, packaging is optional:

* `driver:` accepts a file and a class, `./drivers/stirrer.py:Stirrer`, relative to the
  configuration file (see [writing-drivers.md](writing-drivers.md)), and an import path,
  `mylab.drivers:Stirrer`.
* `use:` of a safety rule accepts an import path, `mylab.rules:NoHeatingAbove`.
* The top-level `plugins:` list of a lab configuration names Python modules - `package.module`
  or `./file.py` - that are imported before the devices are built. A module there can register
  anything with `registry.register(group, name, object)`:

```python
"""Rules of this lab only: registered when lab.yaml is loaded, no package needed."""

from __future__ import annotations

from typing import TYPE_CHECKING

from labmux.errors import SafetyViolationError
from labmux.registry import registry
from labmux.safety.rules import CommandRequest, Decision, SafetyRule, Verdict

if TYPE_CHECKING:
    from labmux.lab import Lab


class NoHeatingAbove(SafetyRule):
    """Refuse every set_temperature above a ceiling, on every device."""

    name = "mylab.no_heating_above"

    def __init__(self, *, max_c: float) -> None:
        self.max_c = max_c

    async def evaluate(self, request: CommandRequest, lab: Lab) -> Decision | None:
        temperature_c = request.params.get("temperature_c")
        if request.spec.name != "set_temperature" or temperature_c is None or temperature_c <= self.max_c:
            return None
        return Decision(
            Verdict.DENY,
            rules=(self.name,),
            error=SafetyViolationError(
                f"{request.label}: this lab does not heat above {self.max_c:g} degC",
                hint="Choose a lower temperature.",
            ),
        )


registry.register("safety_rules", "mylab.no_heating_above", NoHeatingAbove)
```

Saved as `my_rules.py` next to this configuration:

```yaml
labmux: 1
plugins: [./my_rules.py]
safety:
  rules:
    - use: mylab.no_heating_above
      options: {max_c: 80}
devices:
  hotplate_1:
    driver: sim.hotplate_stirrer
```

```bash
labmux call hotplate_1 set_temperature temperature_c=95
```

```text
error: hotplate_1.set_temperature: this lab does not heat above 80 degC
hint: Choose a lower temperature.
```

Run-time registrations exist only in the process that made them: `labmux plugins` does not read
a lab configuration and does not list them.

## The example package

[examples/plugin-package/](../examples/plugin-package/) is an installable package named
`acme-labmux` (import name `acme_labmux`). Its instrument, the ACME UVC-1 UV chamber, is made up;
the package exists to show the shape of each kind of plugin, and nothing in it has touched
hardware. Install it into the environment where labmux is installed:

```bash
pip install -e 'examples/plugin-package[test]'
```

labmux now lists its plugins, each with the package it comes from:

```bash
labmux plugins
```

```text
drivers (38):
  acme.uv_chamber  (from acme-labmux 0.1.0)
  mettler.sics_balance  (built in)
  namur.hotplate_stirrer  (built in)
  ...

capabilities (33):
  absorbance_reading  (built in)
  acme_uv_exposure  (from acme-labmux 0.1.0)
  ...

transports (5):
  acme.pipe  (from acme-labmux 0.1.0)
  http  (built in)
  ...

simulators (33):
  absorbance_reading  (built in)
  acme_uv_exposure  (from acme-labmux 0.1.0)
  ...

safety_rules (1):
  acme.uv_exposure_limit  (from acme-labmux 0.1.0)

backends (3):
  acme.status  (from acme-labmux 0.1.0)
  anthropic  (built in)
  scripted  (built in)
```

`labmux plugins --group drivers` shows one group; `--json` prints the same with the import
target of each plugin and the list of problems. The package's
[lab.yaml](../examples/plugin-package/lab.yaml) uses four of the six plugins:

```yaml
labmux: 1
lab:
  name: UV bench
  description: One UV chamber for crosslinking membranes.
safety:
  rules:
    - use: acme.uv_exposure_limit
      options: {confirm_above_s: 300, refuse_above_s: 1200}
devices:
  uv_1:
    name: UV chamber
    driver: acme.uv_chamber
    simulate: true
agent:
  backend: acme.status
```

```bash
labmux check -c examples/plugin-package/lab.yaml
```

```text
examples/plugin-package/lab.yaml: valid. Lab "UV bench" - SIMULATED - no real hardware - 1 device(s).

acme.uv_chamber (device uv_1): ok

All checks passed.
```

Its tests run the conformance checks of the driver and of the simulator, the safety rule in a
lab, the driver over the transport and a real pipe, and the backend contract check:

```bash
cd examples/plugin-package && pytest
```

```text
...
tests/test_backend.py ..                                                 [  8%]
tests/test_capability.py .                                               [ 12%]
tests/test_driver.py .......                                             [ 40%]
tests/test_entry_points.py ......                                        [ 64%]
tests/test_rules.py .....                                                [ 84%]
tests/test_transport.py ....                                             [100%]

============================== 25 passed in 1.91s ==============================
```

Remove it again with:

```bash
pip uninstall acme-labmux
```

## Capabilities

A capability is the standard interface for one kind of instrument: commands, properties,
parameters with units and ranges, a risk level per command. Define a new one only when no
standard capability fits ([capabilities.md](capabilities.md) lists them) - every new capability
is one more thing that models and driver authors have to learn. `labmux new-capability NAME`
writes a starting module and its lint test, and a driver for it can be scaffolded at once from the
file:

```bash
labmux new-capability acme_osmometry
labmux new-driver acme.osmometer --capability ./acme_osmometry.py:AcmeOsmometry
```

The driver imports the capability (`from acme_osmometry import AcmeOsmometry`), so the capability
must end up in an installed package. To use it by its id - `--capability acme_osmometry`,
`capabilities:` in a YAML driver, `labmux spec acme_osmometry` - register it under
`[project.entry-points."labmux.capabilities"]` and `pip install -e` the package. The driver's
generated `pyproject.toml` depends on `labmux>=0.1,<0.2` and, for a capability that an installed
distribution registers, on that distribution; for one that is still a file, the `Next:` lines say
to add it.

A capability is a class whose `async` methods are declared with `@command` and `@prop` and have
no body. Signatures and docstrings are the contract: type hints become the JSON Schema callers
are shown and validated against, docstrings what a model reads. From
[capability.py](../examples/plugin-package/src/acme_labmux/capability.py), shortened:

```python
@result_type
class UvExposureResult(TypedDict):
    """What a finished exposure delivered."""

    exposed_s: Annotated[float, Q(description="How long the lamp was on.")]
    intensity_pct: Annotated[
        float, Q(description="Lamp power during the exposure, in percent of full power.")
    ]


class AcmeUvExposure(Capability):
    """Expose the samples in a closed chamber to ultraviolet light for a set time.
    ...
    """

    capability_id = "acme_uv_exposure"
    capability_version = "1.0"
    capability_title = "ACME UV exposure"

    @command(
        risk=Risk.MODERATE,
        long_running=True,
        checks=("Only the samples meant for this exposure are in the chamber",),
        escalations=[
            Escalation(
                "duration_s",
                Risk.HIGH,
                above=900,
                reason="exposures longer than 15 minutes heat the chamber and its contents",
            ),
        ],
    )
    async def expose_uv(
        self,
        intensity_pct: Annotated[float, Q(ge=1, le=100, description="Lamp power, in percent of full power.")],
        duration_s: Annotated[float, Q(gt=0, le=7200, description="How long the lamp stays on.")],
    ) -> UvExposureResult:
        """Switch the lamp on at the given power, keep it on for duration_s, then switch it off.
        ...
        """

    @command(risk=Risk.LOW, stop=True)
    async def stop_uv_exposure(self) -> None:
        """Switch the lamp off now. The door stays as it is."""

    @prop
    async def uv_lamp_on(self) -> bool:
        """True while the lamp is on."""

    @prop
    async def door_closed(self) -> bool:
        """True while the chamber door is closed."""
```

The conventions, which `labmux.lint.lint_capability` enforces:

* Every number carries its unit, in its name (`duration_s`, `intensity_pct`) and in its schema.
  `Q(unit, ge=..., le=..., description=...)` describes a quantity; the unit is taken from the
  name's suffix when not given. A number without a unit is an error.
* Every parameter has a description.
* `risk` is mandatory: the worst plausible outcome of a mistaken call (`safe`, `low`,
  `moderate`, `high`). `checks` are things the approving person should verify because software
  cannot; `escalations` raise the risk when a parameter crosses a threshold.
* Anything that can be started can be stopped: a capability with a `start_...` command needs a
  stop command (`stop=True`, risk `low`, no parameters).
* Two warnings: an escalation that covers one alternative of an `exactly_one_of` /
  `at_most_one_of` group but not the others (a request given as another alternative would not be
  raised), and a parameter that takes text, a list or a map without a bound (`maxLength` or
  `pattern`, `maxItems`, `maxProperties`; `labmux.capabilities.types.Name` is one) - every
  accepted call is written to the audit log whole.
* Names do not collide with other capabilities, so that any of them can be combined on one
  device. Linted against a library (`library=STANDARD`), a member that a library capability also
  defines and a capability id the library already uses are errors. labmux runs this lint itself
  on every non-standard capability of a driver when a lab is built and when a driver is checked:
  an error refuses the device (and so the lab, and `labmux check`), a warning becomes a lab
  warning (`capability lint: warning: ...`). Lint your capability against the standard library in
  its own tests:

```python
from labmux.capabilities import STANDARD
from labmux.lint import lint_capability

from acme_labmux.capability import AcmeUvExposure


def test_follows_the_conventions() -> None:
    assert lint_capability(AcmeUvExposure, library=STANDARD) == []
```

`capability_version` is `major.minor`: raise the minor for additions, the major for changes
that break drivers or callers. Once registered, `labmux spec` outlines the capability for driver
authors:

```bash
labmux spec acme_uv_exposure
```

```text
acme_uv_exposure (ACME UV exposure): Expose the samples in a closed chamber to ultraviolet light for a set time.
  command expose_uv [required, risk moderate]
      Switch the lamp on at the given power, keep it on for duration_s, then switch it off.
      param intensity_pct: number, %, 1 to 100
      param duration_s: number, s, > 0 to 7200
      result exposed_s: number, s
      result intensity_pct: number, %
  command stop_uv_exposure [required, risk low, stop]
      Switch the lamp off now. The door stays as it is.
  property door_closed [required]: boolean
      True while the chamber door is closed.
  property uv_lamp_on [required]: boolean
      True while the lamp is on.
```

For mypy, switch off its `empty-body` check for the capability module, as the example's
`pyproject.toml` does: the methods have docstrings and no body on purpose.

## Simulators

A simulator implements one capability in software, so that a lab can rehearse without the
instrument. It is a mixin class: a subclass of the capability that implements its methods on top
of `labmux.sim.SimDevice`, which supplies a simulated clock (`self.clock`, which runs faster
under `simulation.time_scale`), seeded noise (`self.noise(sigma)`) and the hooks. Registered
under the capability's own id in the `simulators` group, it is what labmux builds a **generic
twin** from: the stand-in for any driver of that capability that has no protocol emulator of its
own, when a lab says `simulate: true`. (The driver in the example package has an emulator, so its
dry runs run the driver's own code; the simulator serves the drivers others write for the same
capability.)

The conventions, from `labmux.sim.base`: all state lives in attributes named `sim_<word of the
capability>_...`, created in `sim_init`; `sim_stop` is the mixin's share of the device's safe
state; `sim_precheck` is its interlock. From
[sim.py](../examples/plugin-package/src/acme_labmux/sim.py):

```python
class SimAcmeUvExposure(AcmeUvExposure):
    """Simulated UV chamber: a lamp that is on or off, and a door.
    ...
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock

    def sim_init(self) -> None:
        self.sim_uv_lamp_on = False
        self.sim_uv_door_closed = True
        self.sim_uv_run = 0

    async def sim_stop(self) -> None:
        self._sim_uv_off()

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command == "expose_uv" and not self.sim_uv_door_closed:
            raise InterlockError(
                "the chamber door is open; the UV lamp cannot be switched on",
                hint="Ask a person to close the chamber door, then send the request again.",
            )

    def _sim_uv_off(self) -> None:
        if self.sim_uv_lamp_on:
            self.sim_uv_lamp_on = False
            self.sim_uv_run += 1

    async def expose_uv(self, intensity_pct: float, duration_s: float) -> UvExposureResult:
        self.sim_uv_run += 1
        run = self.sim_uv_run
        self.sim_uv_lamp_on = True
        started = self.clock.now()

        async def sleep(seconds: float) -> None:
            await self.clock.sleep(seconds)
            if self.sim_uv_run != run:  # switched off from elsewhere: never report success
                raise CommandStoppedError(
                    f"the UV exposure was stopped after {self.clock.now() - started:.0f} s of {duration_s:g} s",
                    hint="Read uv_lamp_on to confirm the lamp is off before you start another exposure.",
                )

        async def off() -> None:
            if self.sim_uv_run == run:  # do not switch off a newer exposure
                self._sim_uv_off()

        await run_for(duration_s, then=off, sleep=sleep, what="UV exposure")
        return {"exposed_s": float(duration_s), "intensity_pct": float(intensity_pct)}

    ...
```

A simulator keeps the same rules as a driver ([writing-drivers.md](writing-drivers.md)): a
command ended early by a stop raises `CommandStoppedError`, cancellation is let through, and
`sim_stop` is idempotent. The conformance kit checks a simulator the same way it checks a driver.
The example tests the twin labmux would build:

```python
async def test_the_generic_twin_built_from_the_simulator_conforms() -> None:
    twin, missing = build_twin(AcmeUvChamber)
    assert missing == ["device-specific 'lamp_hours_h'"]
    report = await check_driver(twin, exercise={"expose_uv": EXPOSURE})
    assert report.ok, report.summary()
```

A twin has the driver's standard commands, limits and risks, and lacks its device-specific
members (here `lamp_hours_h`). It knows only what the driver's class publishes: anything that
lives in the instrument is the simulator's default.

## Drivers

A driver puts one kind of instrument behind one or more capabilities: see
[writing-drivers.md](writing-drivers.md), which follows the example package's driver,
`acme.uv_chamber`, from its manual to the conformance checks. Drivers for simple line protocols
can be YAML files: [declarative-drivers.md](declarative-drivers.md). The drivers that ship with
labmux are listed in [drivers/index.md](drivers/index.md).

A YAML driver can be shipped in a package and used by a registered name like a Python driver:
load the file once, at module level, and register the resulting class. That is how labmux ships
its own two (`labmux.drivers.generic`):

```python
from importlib import resources

from labmux.declarative import load_driver_file
from labmux.device import Device

__all__ = ["Os20Stirrer"]


def _load(filename: str) -> type[Device]:
    resource = resources.files("acme_labmux").joinpath("definitions", filename)
    with resources.as_file(resource) as path:
        return load_driver_file(path)


Os20Stirrer: type[Device] = _load("os20_stirrer.yaml")
```

```toml
[project.entry-points."labmux.drivers"]
"acme.os20_stirrer" = "acme_labmux.yaml_drivers:Os20Stirrer"
```

The registered name should be the file's own `driver:` name; the package must include the YAML
file (for hatchling, anything under the package directory is).

## Safety rules

Every request to a device passes a fixed sequence of safety rules before it can run (the order
and what each does are in [../SAFETY.md](../SAFETY.md)). A plugin rule is added to that sequence
by a lab, in its configuration:

```yaml
safety:
  rules:
    - use: acme.uv_exposure_limit
      options: {confirm_above_s: 300, refuse_above_s: 1200}
```

`use` is a registered name or an import path (`package.module:Class`); `options` are passed to
the rule's constructor as keyword arguments (override the classmethod `from_config` to read them
differently). Rules run in this order: the emergency-stop latch, the policy's deny list, rate
limits, the policy's interlocks, the check for repeated requests, **the lab's own rules in the
order listed**, and last the rule that decides on approval by risk level.

A rule implements one method, `evaluate(request, lab)`, and returns `None` (no view), or a
`Decision`. From [rules.py](../examples/plugin-package/src/acme_labmux/rules.py):

```python
class UvExposureLimit(SafetyRule):
    """Approval above one exposure time, refusal above another."""

    name = "acme.uv_exposure_limit"
    state_dependent = False

    def __init__(
        self, *, confirm_above_s: float | None = None, refuse_above_s: float | None = None
    ) -> None: ...

    async def evaluate(self, request: CommandRequest, lab: Lab) -> Decision | None:
        if request.spec.capability != "acme_uv_exposure" or request.spec.name != "expose_uv":
            return None
        duration_s = float(request.params["duration_s"])
        if self.refuse_above_s is not None and duration_s > self.refuse_above_s:
            return Decision(
                Verdict.DENY,
                rules=(self.name,),
                error=SafetyViolationError(
                    f"{request.label}: exposures longer than {self.refuse_above_s:g} s are not allowed "
                    f"in this lab (asked for {duration_s:g} s)",
                    hint="Split the exposure into shorter ones, or ask the operator whether the "
                    "lab's limit should change.",
                ),
            )
        if self.confirm_above_s is not None and duration_s > self.confirm_above_s:
            return Decision(
                Verdict.CONFIRM,
                rules=(self.name,),
                reasons=(
                    f"exposure of {duration_s:g} s is longer than this lab's {self.confirm_above_s:g} s",
                ),
            )
        return None
```

What the three verdicts do:

* **`DENY`** refuses the request with the given error; the first refusal ends the evaluation.
  Use a `labmux.errors` class with a `hint`.
* **`CONFIRM`** asks for a person's approval, with the `reasons` shown to the approver next to
  those of other rules. A standing approval in the safety policy does not cover it - standing
  approvals are applied only by the risk rule - and neither does `confirm_simulated: false`: a
  rule's `CONFIRM` applies to simulated devices too, unless the rule itself checks
  `request.device.simulated`. A caller without an approval channel (a script) gets the job back
  denied with `approval_unavailable`.
* **`ALLOW`** is a note for the audit log (`notes=...`), nothing more. The rules after it are
  still consulted, the risk rule included: a rule cannot approve a request.

What the request offers: `request.device`, `request.spec` (the command's name, capability, risk,
flags), `request.params` (validated, defaults filled in), `request.risk` and
`request.risk_reasons` (the effective risk for these parameters), `request.ctx` (who is asking:
`actor`, `source`, `session_id`), `request.label` (`device.command`). Read them; never change
them: a rule that changes `request.params` is named in the refusal (`details.rule`) and the request
is refused, whatever the rule answered.

A rule that depends on another instrument reads it through the lab, as the built-in interlocks do:

```python
temperature_c = await lab.device("hotplate").read("temperature_c")
```

`lab.device(id)` raises `UnknownDeviceError` for an id the lab does not have and `read` raises
when the device cannot be read (not connected, not answering); let such a rule fail closed - a
rule that raises refuses the request - and declare `state_dependent = True`, so that it is asked
again when the command starts. The device read from is not held: its state can change while the
command runs.

Options are checked only by the rule: `from_config(options)` (by default the constructor) gets the
`options` mapping and nothing else - not the lab, not the configuration's directory. So a rule
cannot check its options against the lab's devices when the lab is built, as the built-in
interlocks are checked; a device id misspelt in a rule's options shows only when the rule
evaluates a request (and then refuses it, if the rule fails closed). Validate what can be validated
in the constructor, and say in the rule's documentation which device ids it expects. A relative
path in the options of a rule (and of a transport or a model backend) is used as given, that is
relative to the working directory of the process, not to `lab.yaml`: give absolute paths there.
Driver files, `plugins:`, `state_dir`, the audit paths and driver options that a driver declares
as paths are relative to the configuration file.

A rule is consulted several times about one request: when a protocol containing it is planned,
when it is submitted, after a person has approved it, and - if it declares
`state_dependent = True` - once more at the moment of execution. Only the consultation at
submission counts; the others have `request.dry_run` set, and a rule that counts or remembers
requests must not do so for them. Set `state_dependent = True` only for a rule whose verdict
depends on what devices read right now; it must then be cheap, free of side effects and give the
same answer twice. Stop commands are never put to any rule.

The example's tests show the refusal and the request for a person in a lab, including that a
standing approval does not let a long exposure through: [tests/test_rules.py](../examples/plugin-package/tests/test_rules.py).

## Transports

A transport is the pipe between a driver and its instrument; drivers never open ports
themselves. labmux ships `serial`, `tcp`, `visa` and `http`. A new one is needed only for a new
kind of connection. The example's `acme.pipe` talks to a program over its standard input and
output - the shape of a vendor command-line tool that relays to an instrument:

```yaml
devices:
  uv_1:
    driver: acme.uv_chamber
    transport:
      type: acme.pipe
      command: [python, -m, acme_labmux.driver]
```

(`python -m acme_labmux.driver` runs the UVC-1 emulator on stdin and stdout, so this is the real
driver over a real operating-system pipe. `python` must be the interpreter in which
`acme-labmux` is installed, as it is inside an activated virtual environment.)

A stream transport subclasses `labmux.transports.StreamTransport` and implements six primitives.
The base class adds the rest: the lock that keeps one exchange from interleaving with another,
time limits, resynchronisation after an exchange that was cut short, and the text helpers
(`ask`, `send`, `receive`) that drivers use. From
[transport.py](../examples/plugin-package/src/acme_labmux/transport.py), shortened:

```python
class PipeTransport(StreamTransport):
    """Talks to a program over its stdin and stdout."""

    def __init__(
        self,
        *,
        command: Sequence[str],
        timeout_s: float = 2.0,
        write_termination: str = "\n",
        read_termination: str = "\n",
        encoding: str = "ascii",
        resync_settle_s: float = 0.2,
        resync_timeout_s: float = 2.0,
    ) -> None:
        super().__init__(
            timeout_s=timeout_s,
            write_termination=write_termination,
            read_termination=read_termination,
            encoding=encoding,
            resync_settle_s=resync_settle_s,
            resync_timeout_s=resync_timeout_s,
        )
        ...

    async def _open(self) -> None:  # start the program and a task that collects its output
        ...

    async def _close(self) -> None:  # close its stdin, wait a second, kill it if need be
        ...

    async def _write(self, data: bytes) -> None: ...

    async def _read_until(self, terminator: bytes) -> bytes:  # bytes up to and including terminator
        ...

    async def _read_exactly(self, count: int) -> bytes: ...

    async def _discard_input(self) -> None:  # drop what has arrived; must not wait
        self._buffer.clear()
```

Points that are easy to get wrong:

* **Spell the settings out.** labmux builds a transport from its `transport:` section by passing
  the keys to the constructor (`BaseTransport.from_config`), and reads the constructor's
  signature twice: to reject unknown settings (the error lists the accepted ones), and to decide
  which of a driver's `transport_defaults` apply - a default is passed only to a transport that
  has a setting of that name. Where a constructor passes `**kwargs` on, labmux follows them to the
  next constructor along the class hierarchy (`labmux.transports.base.settings_named` returns the
  result), but keyword parameters of your own are what a reader of your transport sees.
* **`type_name`** is set by labmux to the name the configuration used for the type (`acme.pipe`).
  A driver's `transport_types` is checked against it; a transport built in Python has none, and is
  then matched by the names under which its class is registered.
* **`_discard_input` is required** and must return at once: without it the transport cannot be
  brought back into step after a timeout, and a late reply would be taken for the answer to the
  next request. Let it return the bytes it dropped (the example returns nothing, which means
  "cannot tell"): the resynchronisation then reports what it threw away
  (`StreamTransport.dropped_in_resync`), and a declarative driver whose request was interrupted
  by an emergency stop learns that the late reply has come and gone instead of waiting for it for
  its whole time limit. An override of `_resync` reports the same way, by returning the bytes. A transport class that leaves out one of the base class's abstract methods is
  refused when the lab is built (`transport plugin 'acme.pipe' (PipeTransport) does not implement
  _close, _open`).
* **Implement `_read_exactly`.** Resynchronisation reads byte by byte until the line is silent;
  a transport whose `_read_exactly` raises `NotImplementedError` is listened to line by line,
  which misses a line still being sent.
* **Raise `CommunicationError` with a hint** for every failure of the connection - a program
  that cannot be started, a closed pipe. A raw `OSError` must not escape.
* **Set `kind`** only if the transport is not a byte stream. `StreamTransport` sets
  `kind = "stream"`, which is what drivers with `transport_kind = "stream"` accept; HTTP
  transports subclass `labmux.transports.BaseHttpTransport`.
* **Set `simulated = True`** only on a transport with nothing physical behind it (an emulator).
  A device on such a transport counts as simulated.

The example's tests run the UV chamber driver over `acme.pipe` against the emulator in a child
process, and check what happens when the program is missing or ends:
[tests/test_transport.py](../examples/plugin-package/tests/test_transport.py).

## Model backends

A backend connects labmux's agent - the loop behind `labmux chat` and the console's chat - to a
model provider. The agent runs the tools, enforces the turn limits, asks for approvals and
writes the audit log; the backend only keeps the conversation's history in its provider's format
and turns one model call into a `ModelReply`. labmux ships `anthropic` (Claude) and `scripted`
(a script played back, for tests and demonstrations).

A backend keeps four promises, written out in the docstring of `labmux.agent.backend`:

1. The history grows only by complete exchanges: a reply that failed, was cut off or was
   cancelled leaves it as it was.
2. `generate()` does not raise for the world's problems (provider down, network gone, bad
   credentials): it returns `ModelReply("error", detail=...)` with something a person can act
   on. It raises `BackendUsageError` only for programming errors.
3. Tool calls exist only in a reply whose `stop` is `"tool_calls"`; their ids are never empty and
   never repeat within a conversation.
4. `add_user_text`, `add_tool_results` and `add_note` do no I/O.

The example's `acme.status` has no model behind it: whatever it is asked, it calls the
`get_lab_status` tool once and repeats the result. That keeps it short enough to read in full in
[backend.py](../examples/plugin-package/src/acme_labmux/backend.py); its `generate()`:

```python
async def generate(self, sink: ReplySink | None = None) -> ModelReply:
    self._require_started()
    if self._pending:
        raise BackendUsageError(
            "tool calls are waiting for their results", hint="Call add_tool_results() first."
        )
    if not self._unanswered:
        raise BackendUsageError(
            "there is nothing new to answer", hint="Call add_user_text() or add_tool_results() first."
        )
    sink = sink or NullSink()
    # A real backend would call its provider here, and on any failure return
    # ModelReply("error", detail=...) with the history left exactly as it was.
    if self._outcomes is None:
        ...
        asked = ToolCall(id=f"status_{self._calls}", name="get_lab_status", arguments={})
        reply = ModelReply("tool_calls", [asked], model=self.model)
        self._pending = [asked]
    else:
        ...
        sink.text(text)
        reply = ModelReply("end", text=text, model=self.model)
        self._outcomes = None
    self.history.append(("assistant", reply))
    self._unanswered = False
    return reply
```

labmux creates a backend as `BackendClass(**agent.options, model=...)`: the keyword arguments are
the `options` of the configuration's `agent:` section, plus `model` when `agent.model` or
`--model` gives one. Accept `model`. Take credentials from the environment, never from
`options`: the configuration file is read by more people than a secret should be. With the
example installed:

```bash
labmux chat -c examples/plugin-package/lab.yaml -p "How is the lab?"
```

```text
labmux chat - lab "UV bench" - SIMULATED - no real hardware
1 device(s); model: acme-status
...
-> get_lab_status
ok {"lab":"UV bench","simulated":"Every device in this lab is simulated; nothing touches real hardwa...
  Lab status: {"lab":"UV bench","simulated":"Every device in this lab is simulated; nothing touches real hardware.","emergency_stop":{"engaged":false},"devices":{"uv_1":{"state":"idle"}},"active_jobs":[],"active_job_count":0,"pending_approvals":[]}
[turn finished: end]
```

`labmux.agent.testing.check_backend_contract` walks a backend through a conversation and checks
the four promises. It needs a model that behaves in a known way - build your backend on a fake of
the provider's API, never on the network:

```python
async def test_keeps_the_backend_contract() -> None:
    report = await check_backend_contract(StatusBackend)
    assert report.ok, report.summary()
```

Give it `make_failing=` as well - a factory for a backend whose provider fails on the first
request and works on the second - to check that failures come back as replies and that the same
request can then be made again. (The example has no provider that could fail, so its test leaves
that out.) What the check cannot see from outside is whether the history stays valid for the
provider after each step; test that against your fake, request by request.
`labmux.agent.ScriptedBackend` is the shortest complete backend in labmux and the best one to
read first.

## What a plugin may and may not do

A plugin runs inside the labmux process, with that process's permissions: its code can do
anything the process can. Installing one is trusting its author as much as labmux's own, and a
lab that runs real instruments should install only plugins it has read.

The interfaces labmux gives plugins let them make a lab stricter, never looser:

* A driver can **raise** a capability command's risk, never lower it; it can **narrow** a
  range, never widen it. Loosening is done by a person, in the open, with standing approvals in
  the lab's safety policy.
* A safety rule can **refuse** a request or **ask a person** about it. It cannot approve one: its
  `ALLOW` changes nothing, and the risk rule always has its say.
* Nothing holds back a stop. Stop commands are not put to any rule, built-in or plugin, and
  neither are `stop_device` and the emergency stop.
* A plugin cannot take over a name that is already registered - a built-in one or another
  package's.
* No plugin interface approves a request, resets an emergency stop or changes the safety policy.
  Those belong to the operator, through the console or the command line.

How approvals, the emergency stop and the audit log work, and where they stop, is in
[../SAFETY.md](../SAFETY.md) and [concepts.md](concepts.md).
