"""Conformance checks: the tests every driver should pass, ready-made.

A driver is a promise - "this instrument does what the capability says" - and
most of that promise can be checked without the instrument.  :func:`check_driver`
runs the checks and returns a report, so a driver's own test-suite starts as
three lines::

    import pytest
    from labmux.testing import check_driver

    pytestmark = pytest.mark.anyio

    async def test_conformance():
        report = await check_driver(MyStirrer, exercise={"start_stirring": {"speed_rpm": 300}})
        assert report.ok, report.summary()

What is checked
---------------

*Without creating a device* (also available alone as :func:`static_findings`):
the class builds an interface; it has a name, a description and a ``stop()``;
its own commands follow the naming and unit conventions (:mod:`labmux.lint`);
and the ranges it accepts have been narrowed from the capability's generous
physical bounds to what the instrument can really do.

*Against the driver's simulation* - its protocol emulator
(:meth:`labmux.device.Device.simulator`) if it has one, which exercises the
real driver code, parsing and all: it connects and identifies itself; every
property reads and has the declared type; ``stop()`` works when idle and twice
in a row, with two calls overlapping, and when it is itself cancelled (it
must give way), and so does every stop command; every read-only command
without required parameters runs; every command listed in ``exercise`` runs
and returns what it declares; a long-running one can be cancelled and leaves
the device stoppable; every one that acts, cut short a few milliseconds in as
a lab deadline would cut it, gives way and is followed by a working
``stop()``; the members the driver adds in ``setup()`` follow the same
conventions as declared ones; and the device reconnects after a disconnect.

What is *not* checked - and cannot be, here - is whether the real instrument
does what the emulator does.  Passing this suite makes a driver well-formed;
only a person at the bench makes it :attr:`~labmux.model.Maturity.VERIFIED`.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError

from labmux.capability import capability_spec, class_interface, is_capability_definition
from labmux.device import Device, is_simulation_class
from labmux.errors import ConfigurationError, LabmuxError
from labmux.lint import Finding, lint_command, lint_device, lint_driver_capabilities, lint_property
from labmux.model import DeviceState, range_text
from labmux.schema import json_safe
from labmux.units import DIMENSIONLESS_SUFFIXES

__all__ = ["ConformanceReport", "check_driver", "static_findings"]

_DRIVER_NAME = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9][a-z0-9_]*)+$")
_BOUNDS = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum")
#: How long a command runs before the check cuts it short as a lab deadline would (seconds).
_DEADLINE_S = 0.005


@dataclass
class ConformanceReport:
    """The outcome of :func:`check_driver`."""

    driver: str
    findings: list[Finding] = field(default_factory=list)
    #: Commands that were run against the simulation.
    exercised: list[str] = field(default_factory=list)
    #: Commands that act on hardware and were not run: pass parameters for
    #: them in ``exercise`` to cover them.
    not_exercised: list[str] = field(default_factory=list)
    #: Exercised long-running commands whose cancellation could not be tested
    #: because the device refused to start them a second time.
    not_cancelled: list[str] = field(default_factory=list)
    #: ``False`` when the driver's own code could not be run, because it cannot
    #: simulate itself (it has no ``simulator()``); only its declarations were checked.
    simulated: bool = True

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.level == "error"]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.level == "warning"]

    @property
    def ok(self) -> bool:
        """No errors.  Warnings are advice and do not fail a driver."""
        return not self.errors

    def summary(self) -> str:
        """A report for a terminal or an assertion message."""
        verdict = "conforms" if self.ok else "does NOT conform"
        lines = [f"{self.driver}: {verdict} ({len(self.errors)} error(s), {len(self.warnings)} warning(s))"]
        lines += [f"  {finding}" for finding in self.findings]
        if self.exercised:
            lines.append(f"  exercised: {', '.join(self.exercised)}")
        if self.not_exercised:
            lines.append(
                f"  not exercised (give parameters in exercise=...): {', '.join(self.not_exercised)}"
            )
        if not self.simulated:
            lines.append("  nothing was run: the driver has no simulation")
        return "\n".join(lines)

    def raise_if_failed(self) -> None:
        if not self.ok:
            raise AssertionError(self.summary())


def _label(cls: type) -> str:
    return str(getattr(cls, "driver", "") or f"{cls.__module__}:{cls.__qualname__}")


def _numeric_range(node: Any) -> tuple[Any, ...] | None:
    """The bounds of a numeric parameter (through ``anyOf`` with null), or ``None``."""
    if not isinstance(node, dict):
        return None
    branches = [node, *[b for b in node.get("anyOf", ()) if isinstance(b, dict)]]
    for branch in branches:
        if branch.get("type") in ("number", "integer") and any(key in branch for key in _BOUNDS):
            return tuple(branch.get(key) for key in _BOUNDS)
    return None


def _narrowing(cls: type[Device]) -> list[Finding]:
    """Setpoints that still accept the capability's whole physical range."""
    findings: list[Finding] = []
    limits = getattr(cls, "limits", {}) or {}
    unsupported = getattr(cls, "unsupported_params", {}) or {}
    interface = class_interface(cls)
    for klass in cls.__mro__:
        if not is_capability_definition(klass):
            continue
        spec = capability_spec(klass)
        for name, command in spec.commands.items():
            if name not in interface.commands or command.read_only or command.stop:
                continue
            for param, node in command.params.get("properties", {}).items():
                if param in unsupported.get(name, ()) or param in limits.get(name, {}):
                    continue
                # Times and counts are rarely what makes an instrument unsafe.  (The unit decides,
                # not the name: flow_rate_ul_s ends in "_s" and is a rate.)
                if node.get("x-unit") == "s" or param.endswith(DIMENSIONLESS_SUFFIXES):
                    continue
                if _numeric_range(node) is None:
                    continue
                findings.append(
                    Finding(
                        "warning",
                        f"{_label(cls)}.{name}.{param}",
                        # Worded as describe_device words it: gt=0 is "above 0", not "0".
                        f"accepts the whole range of capability {spec.id!r} ({range_text(node)}); "
                        f"narrow it to what this instrument can do with "
                        f"limits = {{{name!r}: {{{param!r}: {{'min': ..., 'max': ...}}}}}}",
                    )
                )
    return findings


def static_findings(driver_cls: type) -> list[Finding]:
    """Everything that can be said about a driver class without creating a device.

    It sees what the *class* declares.  Commands and properties that the
    driver adds at run time, in ``setup()`` from its options or from a file,
    need an instance: :func:`check_driver`, which builds one, checks those
    too (with :func:`labmux.lint.lint_command` and
    :func:`~labmux.lint.lint_property`).  A class that overrides ``setup()``
    is therefore not reported for declaring nothing itself.
    """
    label = _label(driver_cls)
    if not (isinstance(driver_cls, type) and issubclass(driver_cls, Device)):
        return [Finding("error", label, "is not a subclass of labmux.Device")]
    findings: list[Finding] = []
    name = getattr(driver_cls, "driver", "")
    if not name:
        findings.append(
            Finding(
                "warning",
                label,
                "has no registry name; set driver = '<vendor>.<model>' so that configurations can refer to it",
            )
        )
    elif not _DRIVER_NAME.match(name):
        findings.append(
            Finding(
                "error",
                label,
                f"driver name {name!r} must be lowercase and dot-separated, e.g. 'acme.thermo_bath'",
            )
        )
    if not (driver_cls.__doc__ or "").strip():
        findings.append(
            Finding(
                "warning",
                label,
                "has no docstring; its first paragraph is how the device is described to operators "
                "and models",
            )
        )
    try:
        interface = class_interface(driver_cls)
    except ConfigurationError as exc:
        return [*findings, Finding("error", label, exc.message)]
    acts = sorted(n for n, b in interface.commands.items() if not b.spec.read_only)
    if acts and driver_cls.stop is Device.stop:
        findings.append(
            Finding(
                "error",
                label,
                f"has commands that act on hardware ({', '.join(acts[:4])}) but does not define stop()",
            )
        )
    if not interface.commands and not interface.properties and driver_cls.setup is Device.setup:
        findings.append(Finding("warning", label, "offers no commands and no properties"))
    findings += lint_device(driver_cls)
    # The capabilities it brings that are not standard ones, as a lab built from a configuration
    # checks them (labmux.config refuses one with errors).
    findings += lint_driver_capabilities(driver_cls)
    if not is_simulation_class(driver_cls):  # a simulation has no ranges of its own to narrow
        findings += _narrowing(driver_cls)
    return findings


def _build(driver_cls: type[Device], options: Mapping[str, Any] | None) -> Device | None:
    """A simulated instance of the driver, or ``None`` if it cannot simulate itself."""
    given = dict(options or {})
    fields = getattr(driver_cls.Options, "model_fields", {})
    if "time_scale" in fields and "time_scale" not in given:
        given["time_scale"] = 1000.0  # simulated processes should not make tests slow
    # Named after the driver, so that what its own code reports ("device 'acme_bath' ...") says
    # which driver was checked.
    device_id = _device_id_for(driver_cls)
    if driver_cls.transport_kind is None:
        if is_simulation_class(driver_cls) or driver_cls.self_simulating:
            return driver_cls(device_id, options=given, simulated=True)
        return None
    parsed: BaseModel = driver_cls.Options.model_validate(given)
    transport = driver_cls.simulator(parsed)
    if transport is None:
        return None
    return driver_cls(device_id, transport=transport, options=given, simulated=True)


def _device_id_for(driver_cls: type[Device]) -> str:
    """A valid device id made from the driver's name (``acme.thermo_bath`` -> ``acme_thermo_bath``)."""
    name = str(getattr(driver_cls, "driver", "") or driver_cls.__name__).lower()
    words = [w for w in re.split(r"[^a-z0-9]+", name) if w]
    device_id = "_".join(words)[:32].rstrip("_")
    if not device_id or not device_id[0].isalpha():
        device_id = f"d_{device_id}"[:32].rstrip("_")
    return device_id


def _describe(exc: BaseException) -> str:
    if isinstance(exc, LabmuxError):
        return f"{exc.code}: {exc.message}"
    return f"{type(exc).__name__}: {exc}"


async def _run(
    device: Device, report: ConformanceReport, exercise: Mapping[str, Any], limit_s: float
) -> None:
    label = report.driver
    problems = report.findings

    async def bounded(what: str, awaitable: Any) -> tuple[bool, Any]:
        try:
            async with asyncio.timeout(limit_s) as deadline:
                result = await awaitable
        except TimeoutError:
            problems.append(Finding("error", f"{label}.{what}", f"did not finish within {limit_s:g} s"))
        except Exception as exc:
            problems.append(Finding("error", f"{label}.{what}", f"failed: {_describe(exc)}"))
        else:
            if not deadline.expired():
                return True, result
            # It came back, but only after the time limit had cancelled it: it swallowed the cancellation.
            problems.append(
                Finding(
                    "error",
                    f"{label}.{what}",
                    f"did not finish within {limit_s:g} s and carried on after being cancelled; "
                    "let asyncio.CancelledError propagate (clean up in a finally block)",
                )
            )
        return False, None

    async def read_everything(when: str) -> None:
        for name in sorted(device.properties):
            try:
                async with asyncio.timeout(limit_s):
                    json_safe(await device.read(name))
            except Exception as exc:
                problems.append(
                    Finding("error", f"{label}.{name}", f"could not be read {when}: {_describe(exc)}")
                )

    ok, _ = await bounded("connect", device.connect())
    if not ok:
        return
    try:
        await read_everything("after connecting")
        for attempt in ("when idle", "a second time"):
            stopped, _ = await bounded("stop", device.stop())
            if not stopped:
                problems[-1] = Finding(
                    "error", f"{label}.stop", f"{attempt}: {problems[-1].message} (stop() must be idempotent)"
                )
                break
        else:
            # An emergency stop and the clean-up of the command it interrupts can both call stop(),
            # at the same moment.
            both, _ = await bounded("stop", asyncio.gather(device.stop(), device.stop()))
            if not both:
                problems[-1] = Finding(
                    "error",
                    f"{label}.stop",
                    f"two calls at the same time: {problems[-1].message} (stop() must tolerate overlapping calls)",
                )
        await _cancelled_stop(device, problems, label, limit_s)
        # Stop commands take no parameters and must work in any state, so they need no instructions.
        for name, spec in sorted(device.commands.items()):
            if not spec.stop:
                continue
            for attempt in ("when idle", "a second time"):
                stopped, _ = await bounded(name, device.invoke(name, {}))
                if not stopped:
                    problems[-1] = Finding(
                        "error",
                        f"{label}.{name}",
                        f"{attempt}: {problems[-1].message} (stop commands must be idempotent)",
                    )
                    break
            else:
                report.exercised.append(name)

        for name, spec in sorted(device.commands.items()):
            required = spec.params.get("required", [])
            if name in exercise or not spec.read_only or required:
                continue
            done, _ = await bounded(name, device.invoke(name, {}))
            if done:
                report.exercised.append(name)

        for name, params in exercise.items():
            if name not in device.commands:
                problems.append(
                    Finding(
                        "error",
                        f"{label}.{name}",
                        "is listed in exercise= but the device has no such command",
                    )
                )
                continue
            spec = device.commands[name]
            done, _ = await bounded(name, device.invoke(name, dict(params or {})))
            if done:
                report.exercised.append(name)
            await read_everything(f"after {name}")
            await bounded("stop", device.stop())
            if spec.long_running and spec.cancellable and done:
                task = asyncio.ensure_future(device.invoke(name, dict(params or {})))
                await asyncio.sleep(0.01)
                # False when the command had already returned (an open-ended start): nothing to cancel.
                interrupted = task.cancel()
                try:
                    if not await _given_way(task, limit_s):
                        raise TimeoutError
                    await task
                except asyncio.CancelledError:
                    pass
                except TimeoutError:
                    problems.append(
                        Finding("error", f"{label}.{name}", f"ignored cancellation for {limit_s:g} s")
                    )
                except Exception as exc:
                    if not interrupted and isinstance(exc, LabmuxError):
                        # Refused before there was anything to cancel: the first run left the device in
                        # a state from which the command cannot start again (a gripper that now holds
                        # the plate).  That is correct behaviour, not a cancellation defect.
                        report.not_cancelled.append(name)
                        problems.append(
                            Finding(
                                "warning",
                                f"{label}.{name}",
                                f"could not be started a second time, so cancelling it was not tested "
                                f"({_describe(exc)})",
                            )
                        )
                    else:
                        problems.append(
                            Finding(
                                "error", f"{label}.{name}", f"failed while being cancelled: {_describe(exc)}"
                            )
                        )
                else:
                    if interrupted:
                        problems.append(
                            Finding(
                                "error",
                                f"{label}.{name}",
                                "swallowed its cancellation and returned normally; clean up, then let "
                                "asyncio.CancelledError propagate so that the job is recorded as cancelled",
                            )
                        )
                await bounded("stop", device.stop())
                await read_everything(f"after cancelling {name}")

        # Last, as they may leave the device in a state the exercises above did not expect: each
        # command that acts, cut short by a deadline the way the lab cuts it, then stopped at once.
        for name, params in exercise.items():
            if name in device.commands and not device.commands[name].read_only:
                await _stop_after_deadline(device, name, dict(params or {}), problems, label, limit_s)
                await read_everything(f"after a stop that followed {name} cut short by its deadline")

        report.not_exercised = sorted(
            n for n, s in device.commands.items() if not s.read_only and n not in report.exercised
        )
    finally:
        await device.disconnect()
    if device.state is not DeviceState.DISCONNECTED:
        problems.append(Finding("error", f"{label}.disconnect", "left the device connected"))
        return
    ok, _ = await bounded("connect", device.connect())
    if ok:
        await read_everything("after reconnecting")
        await device.disconnect()
    elif problems:
        problems[-1] = Finding("error", f"{label}.connect", f"after a disconnect: {problems[-1].message}")


def _retrieve(task: asyncio.Future[Any]) -> None:
    """Done callback of a task that is no longer waited for: take its outcome, so nothing is left unread."""
    if not task.cancelled():
        task.exception()


async def _given_way(task: asyncio.Future[Any], limit_s: float) -> bool:
    """Whether a cancelled ``task`` ended within ``limit_s``.

    Waited for with :func:`asyncio.wait`, which does not cancel what it
    waits for: awaiting the task under :func:`asyncio.timeout` would, at the
    limit, cancel it once more and then wait for it without bound - a check
    that hangs on exactly the code it is meant to catch.  A task that has not
    ended is cancelled once more and left alone.
    """
    done, _ = await asyncio.wait({task}, timeout=limit_s)
    if done:
        return True
    task.cancel()
    task.add_done_callback(_retrieve)
    return False


async def _cancelled_stop(device: Device, problems: list[Finding], label: str, limit_s: float) -> None:
    """A ``stop()`` that is itself cancelled must give way, and the device must stay stoppable.

    The lab cancels a stop that has not confirmed within ``stop_timeout_s``
    and waits no longer; a stop that holds on to its cancellation would
    keep running beside the lab's next one.
    """
    task = asyncio.ensure_future(device.stop())
    await asyncio.sleep(0)  # let it begin its first exchange
    interrupted = task.cancel()
    if not await _given_way(task, limit_s):
        problems.append(
            Finding(
                "error",
                f"{label}.stop",
                f"did not give way within {limit_s:g} s of being cancelled; let asyncio.CancelledError "
                "propagate (the lab cancels a stop that does not confirm in time)",
            )
        )
        return
    if not task.cancelled():
        failure = task.exception()
        if failure is not None:
            problems.append(
                Finding("error", f"{label}.stop", f"failed when it was cancelled: {_describe(failure)}")
            )
        elif interrupted:  # it returned normally although it was cancelled while it ran
            problems.append(
                Finding(
                    "warning",
                    f"{label}.stop",
                    "carried on after being cancelled; let asyncio.CancelledError propagate once the "
                    "instrument has been told to stop",
                )
            )
    await _stop_now(device, problems, label, limit_s, "right after a stop that was cancelled")


async def _stop_now(device: Device, problems: list[Finding], label: str, limit_s: float, when: str) -> None:
    """``device.stop()``, in a task of its own, given ``limit_s`` (see :func:`_given_way`)."""
    stop = asyncio.ensure_future(device.stop())
    done, _ = await asyncio.wait({stop}, timeout=limit_s)
    if not done:
        stop.cancel()
        stop.add_done_callback(_retrieve)
        problems.append(Finding("error", f"{label}.stop", f"{when}: did not return within {limit_s:g} s"))
    elif stop.cancelled():
        problems.append(Finding("error", f"{label}.stop", f"{when}: ended in a cancellation of its own"))
    elif (failure := stop.exception()) is not None:
        problems.append(Finding("error", f"{label}.stop", f"{when}: failed: {_describe(failure)}"))


async def _stop_after_deadline(
    device: Device,
    name: str,
    params: dict[str, Any],
    problems: list[Finding],
    label: str,
    limit_s: float,
) -> None:
    """Cut a command short as the lab does at its deadline, then stop the device at once.

    The command runs in a task of its own and is cancelled after a few
    milliseconds (a command that is done by then has nothing to cut).  It
    must give way, and ``stop()`` must work right after it - after an
    exchange that may have been interrupted half way.
    """
    task = asyncio.ensure_future(device.invoke(name, params))
    done, _ = await asyncio.wait({task}, timeout=_DEADLINE_S)
    if done:
        if not task.cancelled():
            task.exception()  # a refusal (the device's state after the exercises) is not this check's business
        return
    task.cancel()
    if not await _given_way(task, limit_s):
        problems.append(
            Finding("error", f"{label}.{name}", f"ignored the cancellation at its deadline for {limit_s:g} s")
        )
        return
    if not task.cancelled():
        task.exception()  # how a command that is cut short ends is checked with its cancellation, above
    await _stop_now(device, problems, label, limit_s, f"right after {name} was cut short by its deadline")


async def check_driver(
    driver: type[Device] | Device,
    *,
    options: Mapping[str, Any] | None = None,
    exercise: Mapping[str, Mapping[str, Any] | None] | None = None,
    limit_s: float = 10.0,
) -> ConformanceReport:
    """Run the conformance checks on a driver.

    :param driver: a driver class - it is then instantiated against its own
        simulation - or a device you built yourself (for instance around an
        :class:`~labmux.transports.emulated.EmulatedTransport`).  It must not
        be connected to real hardware: commands are sent to it.
    :param options: the driver's options for the simulated instance.
    :param exercise: ``{command: parameters}`` for the commands that act and
        therefore cannot be run without being told how.  Each is run, read
        back, stopped, and - if it is long-running and cancellable -
        run a second time and cancelled 10 ms (real time) after that run
        starts.  Give short durations.
        Commands run in the order given, on one device, so an entry can
        rely on the state the entries before it left behind (pick, then
        place).  Where the device refuses the second run (the gripper
        already holds the plate), cancellation goes untested for that
        command: it is listed in ``not_cancelled`` and reported as a warning.
    :param limit_s: longest any single step may take (real seconds).
    """
    cls = driver if isinstance(driver, type) else type(driver)
    report = ConformanceReport(_label(cls))
    report.findings += static_findings(cls)
    if any(f.level == "error" for f in report.findings):
        report.simulated = False
        return report
    device: Device | None
    if isinstance(driver, type):
        try:
            device = _build(driver, options)
        except (LabmuxError, PydanticValidationError) as exc:
            report.findings.append(Finding("error", report.driver, f"could not be created: {_describe(exc)}"))
            report.simulated = False
            return report
    else:
        device = driver
        if not device.simulated:
            report.findings.append(
                Finding(
                    "error",
                    report.driver,
                    "the device is not simulated; conformance checks send commands and must never "
                    "run against real hardware",
                )
            )
            report.simulated = False
            return report
    if device is None:
        report.simulated = False
        report.findings.append(Finding("warning", report.driver, _not_exercised(cls)))
        return report
    report.findings += _runtime_findings(cls, device)
    # static_findings leaves this to the instance for a driver that builds its interface in setup().
    empty = not (device.commands or device.properties or device.disabled_commands)
    if empty and cls.setup is not Device.setup:
        report.findings.append(Finding("warning", report.driver, "offers no commands and no properties"))
    await _run(device, report, dict(exercise or {}), limit_s)
    return report


def _not_exercised(cls: type[Device]) -> str:
    """What is true of a driver that cannot simulate itself, and how to make it testable."""
    text = (
        "has no simulator() of its own, so the driver's own code was not exercised here - only "
        "what it declares was checked. (A lab can still simulate such a device with a generic twin "
        "of its capabilities, but that runs the twin's code, not this driver's.) "
    )
    if getattr(cls, "definition_source", None) is not None:  # a driver file (labmux.declarative)
        program = getattr(cls, "_lm_program", None)
        count = len(getattr(program, "checks", ()) or ())
        if count:
            return text + (
                ("Its entry under 'checks:' is" if count == 1 else f"Its {count} entries under 'checks:' are")
                + " replayed against its own code by 'labmux check'; to cover more of it, add checks there."
            )
        return text + (
            "To make it testable without the instrument, add a 'checks:' section to the driver file "
            "(the manual's example exchanges), which 'labmux check' replays against its own code."
        )
    return text + (
        "To make it testable without the instrument, give it a simulator() that returns an "
        "EmulatedTransport around a small protocol emulator (labmux.transports.LineEmulator)."
    )


def _runtime_findings(cls: type[Device], device: Device) -> list[Finding]:
    """The conventions of :mod:`labmux.lint` for the members a driver added at run time.

    ``static_findings`` checked what the class declares; this checks what
    only the instance knows - the commands and properties ``setup()`` added.
    """
    interface = class_interface(cls)
    findings: list[Finding] = []
    commands = {**device.disabled_commands, **device.commands}
    for name, spec in sorted(commands.items()):
        if name not in interface.commands:
            findings += lint_command(_label(cls), spec)
    for name, prop in sorted(device.properties.items()):
        if name not in interface.properties:
            findings += lint_property(_label(cls), prop)
    return findings
