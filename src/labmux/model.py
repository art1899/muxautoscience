"""The labmux data model: what a device says about itself.

These plain data classes are the heart of the standard.  A *device descriptor*
lists the commands and properties a device offers, each with a JSON Schema for
its parameters, a risk level and execution semantics.  Everything above this
layer - the safety pipeline, the model-facing tools, the MCP server - works
from descriptors alone, so it never needs to know what kind of hardware it is
talking to.

The JSON form produced by ``to_dict()`` is language-neutral and versioned by
:data:`SPEC_VERSION`; it is documented in ``docs/specification.md``.
"""

from __future__ import annotations

import copy
import enum
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from jsonschema import Draft202012Validator

from labmux.errors import ConfigurationError

__all__ = [
    "SPEC_VERSION",
    "AtLeastOneOf",
    "AtMostOneOf",
    "CapabilitySpec",
    "CommandSpec",
    "Constraint",
    "DeviceDescriptor",
    "DeviceState",
    "Escalation",
    "ExactlyOneOf",
    "Maturity",
    "PropertySpec",
    "Risk",
    "alternative_escalation_problem",
    "classification_problem",
    "escalation_problem",
    "range_text",
]

#: Version of the descriptor format.  Bumped only for incompatible changes.
SPEC_VERSION = "1"


class Risk(enum.IntEnum):
    """How much harm a command can do if it is wrong.

    The level describes the *worst plausible outcome of a mistaken call*, not
    how likely a mistake is.  Policy (see :mod:`labmux.safety`) decides which
    levels need a human's approval; by default that is ``MODERATE`` and above.
    """

    #: Reads state only.  No physical effect, no change to the instrument.
    SAFE = 0
    #: A physical or state change that is benign and trivially undone
    #: (switch a lamp on, tare a balance, open a plate-reader tray).
    LOW = 1
    #: Can spoil a sample or an experiment, consume reagents, or wear equipment
    #: (dispense liquid, start shaking, heat within a mild range).
    MODERATE = 2
    #: Can injure a person, damage equipment or release something hazardous
    #: (spin a centrifuge, heat above burn temperature, apply high voltage,
    #: open containment, move a robot arm).
    HIGH = 3

    @property
    def label(self) -> str:
        return self.name.lower()

    @classmethod
    def parse(cls, value: Risk | str | int) -> Risk:
        """Accept ``Risk.HIGH``, ``"high"`` or ``3``."""
        if isinstance(value, Risk):
            return value
        if isinstance(value, bool):
            raise ConfigurationError(f"not a risk level: {value!r}")
        if isinstance(value, int):
            try:
                return cls(value)
            except ValueError:
                raise ConfigurationError(
                    f"not a risk level: {value!r}", hint="use 0-3 or safe/low/moderate/high"
                ) from None
        if isinstance(value, str):
            try:
                return cls[value.strip().upper()]
            except KeyError:
                raise ConfigurationError(
                    f"not a risk level: {value!r}", hint="use safe, low, moderate or high"
                ) from None
        raise ConfigurationError(f"not a risk level: {value!r}")


class Maturity(enum.StrEnum):
    """How much a driver has been exercised against real hardware.

    Shown to operators and to the model so that nobody mistakes an untested
    driver for a proven one.
    """

    #: No hardware involved: a simulator.
    SIMULATED = "simulated"
    #: Written from the vendor's documentation and tested against a protocol
    #: emulator only.  Expect to supervise it closely on first use.
    EXPERIMENTAL = "experimental"
    #: Reported working on real hardware by at least one lab.
    COMMUNITY = "community"
    #: Tested on real hardware by the maintainers of the driver.
    VERIFIED = "verified"


class DeviceState(enum.StrEnum):
    """Coarse lifecycle state of a device, as tracked by labmux."""

    DISCONNECTED = "disconnected"
    IDLE = "idle"
    BUSY = "busy"
    #: The last connection attempt or command left the device unusable until
    #: someone intervenes (reconnect, clear a fault).
    ERROR = "error"


@dataclass(frozen=True)
class Escalation:
    """Raise a command's risk when a parameter crosses a threshold.

    ``Escalation("temperature_c", above=60, risk=Risk.HIGH, reason="burn hazard")``
    turns an otherwise moderate "set temperature" call into a high-risk one
    when asked for more than 60 degrees.  Exactly one of ``above``, ``below``
    and ``equals`` must be given.
    """

    param: str
    risk: Risk
    above: float | None = None
    below: float | None = None
    equals: Any = None
    reason: str = ""

    def __post_init__(self) -> None:
        given = sum(x is not None for x in (self.above, self.below, self.equals))
        if given != 1:
            raise ConfigurationError(
                f"escalation on {self.param!r} needs exactly one of above / below / equals"
            )
        if not isinstance(self.param, str) or not self.param:
            raise ConfigurationError(f"an escalation needs the name of a parameter, not {self.param!r}")
        object.__setattr__(self, "risk", Risk.parse(self.risk))
        for key in ("above", "below"):
            value = getattr(self, key)
            if value is not None and not _finite_number(value):
                raise ConfigurationError(
                    f"escalation on {self.param!r}: {key} must be a finite number, not {value!r}",
                    hint="A threshold that is not a number is never crossed: the escalation would never fire.",
                )

    def applies(self, params: dict[str, Any]) -> bool:
        if self.param not in params:
            return False
        value = params[self.param]
        if self.equals is not None:
            return bool(value == self.equals)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        if self.above is not None:
            return value > self.above
        assert self.below is not None
        return value < self.below

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"param": self.param, "risk": self.risk.label}
        for key in ("above", "below", "equals"):
            if getattr(self, key) is not None:
                out[key] = getattr(self, key)
        if self.reason:
            out["reason"] = self.reason
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Escalation:
        unknown = set(data) - {"param", "risk", "above", "below", "equals", "reason"}
        if unknown or "param" not in data or "risk" not in data:
            raise ConfigurationError(
                f"invalid escalation {data!r}",
                hint="expected {param, risk, and one of above/below/equals, reason?}",
            )
        return cls(
            param=data["param"],
            risk=Risk.parse(data["risk"]),
            above=data.get("above"),
            below=data.get("below"),
            equals=data.get("equals"),
            reason=data.get("reason", ""),
        )


_CONSTRAINT_KINDS = ("exactly_one_of", "at_most_one_of", "at_least_one_of")


@dataclass(frozen=True)
class Constraint:
    """A rule that ties several optional parameters of one command together.

    Some commands take alternatives - a centrifuge run is specified by force
    *or* by speed, a pump by volume *or* by time.  A constraint states the
    rule so that it is published with the command and checked before every
    call, instead of living in each driver::

        @command(risk=Risk.MODERATE, constraints=[ExactlyOneOf("rcf_xg", "speed_rpm")])

    A parameter counts as *given* when it is present and not ``null``.
    """

    #: ``"exactly_one_of"``, ``"at_most_one_of"`` or ``"at_least_one_of"``.
    kind: str
    params: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.kind not in _CONSTRAINT_KINDS:
            raise ConfigurationError(
                f"unknown constraint {self.kind!r}", hint=f"Use one of: {', '.join(_CONSTRAINT_KINDS)}."
            )
        if not self.params or len(set(self.params)) != len(self.params):
            raise ConfigurationError(f"constraint {self.kind} needs distinct parameter names")

    def violation(self, params: dict[str, Any]) -> str | None:
        """Why ``params`` breaks this rule, or ``None`` if it does not."""
        given = [name for name in self.params if params.get(name) is not None]
        names = ", ".join(self.params)
        if self.kind == "exactly_one_of" and len(given) != 1:
            if len(self.params) == 1:
                return f"{names} is required"
            got = "none of them" if not given else "both" if len(given) == 2 else ", ".join(given)
            return f"give exactly one of {names} (got {got})"
        if self.kind == "at_most_one_of" and len(given) > 1:
            return f"give at most one of {names} (got {', '.join(given)})"
        if self.kind == "at_least_one_of" and not given:
            return f"{names} is required" if len(self.params) == 1 else f"give at least one of {names}"
        return None

    def without(self, removed: set[str]) -> Constraint | None:
        """This rule for a device that does not offer the ``removed`` parameters."""
        left = tuple(name for name in self.params if name not in removed)
        if left == self.params:
            return self
        if not left or (self.kind == "at_most_one_of" and len(left) < 2):
            return None
        return Constraint(self.kind, left)

    def to_dict(self) -> dict[str, Any]:
        return {self.kind: list(self.params)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Constraint:
        if len(data) != 1:
            raise ConfigurationError(
                f"invalid constraint {data!r}", hint="expected e.g. {exactly_one_of: [rcf_xg, speed_rpm]}"
            )
        ((kind, names),) = data.items()
        if not isinstance(names, (list, tuple)) or not all(isinstance(n, str) for n in names):
            raise ConfigurationError(f"invalid constraint {data!r}: expected a list of parameter names")
        return cls(str(kind), tuple(names))


def ExactlyOneOf(*params: str) -> Constraint:  # noqa: N802 - reads like a type
    """Exactly one of these optional parameters must be given."""
    return Constraint("exactly_one_of", tuple(params))


def AtMostOneOf(*params: str) -> Constraint:  # noqa: N802
    """These optional parameters exclude each other."""
    return Constraint("at_most_one_of", tuple(params))


def AtLeastOneOf(*params: str) -> Constraint:  # noqa: N802
    """At least one of these optional parameters must be given."""
    return Constraint("at_least_one_of", tuple(params))


def _bound(branch: dict[str, Any], inclusive: str, exclusive: str, lower: bool) -> tuple[float | None, bool]:
    """The bound in force on one side of a range, and whether it is exclusive.

    A schema can carry both keywords for one side: a capability declares
    ``gt=0`` (``exclusiveMinimum``) and a driver or a site narrows the
    parameter with an inclusive ``minimum``.  Both apply; the stricter one is
    the one to put into words (at the same value, the exclusive one).
    """

    def number(key: str) -> float | None:
        value = branch.get(key)
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    closed, open_ = number(inclusive), number(exclusive)
    if open_ is None:
        return closed, False
    if closed is None:
        return open_, True
    closed_is_stricter = closed > open_ if lower else closed < open_
    return (closed, False) if closed_is_stricter else (open_, True)


def _bounds_text(branch: dict[str, Any]) -> str:
    low, above = _bound(branch, "minimum", "exclusiveMinimum", lower=True)
    high, below = _bound(branch, "maximum", "exclusiveMaximum", lower=False)
    if low is not None and high is not None:
        return f"{'above ' if above else ''}{low:g} to {'below ' if below else ''}{high:g}"
    if low is not None:
        return f"above {low:g}" if above else f"at least {low:g}"
    if high is not None:
        return f"below {high:g}" if below else f"at most {high:g}"
    return ""


def range_text(node: dict[str, Any]) -> str:
    """Human wording of the bounds in a parameter's schema, or ``""`` if it has none.

    ``0 to 6000``, ``above 0 to 6000`` for an exclusive minimum, ``at most
    5``, ``one of a, b``.  What ``describe_device`` shows (the ``ranges`` of
    a command) and what the conformance kit quotes are worded by this.
    """
    if isinstance(node.get("enum"), list):
        return "one of " + ", ".join(str(v) for v in node["enum"])
    branches = [node, *(b for key in ("anyOf", "oneOf") for b in node.get(key, ()) if isinstance(b, dict))]
    for branch in branches:
        if isinstance(branch.get("enum"), list):
            return "one of " + ", ".join(str(v) for v in branch["enum"])
        text = _bounds_text(branch)
        if text:
            return text
        items = branch.get("items")
        if isinstance(items, dict):
            each = range_text(items)
            if each:
                return f"each {each}"
    return ""


_MEMBER_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")


def _finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _member_problem(kind: str, name: Any, description: Any) -> tuple[str, str] | None:
    """What is wrong with the name or the description of a command or property."""
    if not isinstance(name, str) or not _MEMBER_NAME_RE.match(name):
        return (
            f"{kind} name {name!r} is not snake_case",
            "Use lowercase letters, digits and underscores, starting with a letter (at most 48 "
            "characters), e.g. 'start_shaking'.",
        )
    if not isinstance(description, str) or not description.strip():
        return (
            f"{kind} {name!r} has no description",
            "The description is the only documentation a caller (or a model) sees; write one.",
        )
    return None


def escalation_problem(escalation: Escalation, params: Mapping[str, Any]) -> str | None:
    """Why ``escalation`` can never fire for a command with the parameter schema ``params``.

    ``None`` if it can.  An escalation whose threshold lies outside the
    parameter's range, or that compares a number with something that is not
    one, reads as a protection and protects nothing.  Checked where an
    escalation is declared (the ``@command`` decorator, ``add_command``, a
    driver's or a site's ``escalations``) - not again when a limit later
    narrows the range, which may make an escalation moot on purpose.  A
    device does not publish an escalation that has become moot
    (``CommandSpec.reachable_escalations``).
    """
    node = (params.get("properties") or {}).get(escalation.param)
    where = f"escalation on {escalation.param!r}"
    if not isinstance(node, Mapping):
        return f"{where} refers to a parameter the command does not have"
    if escalation.equals is not None:
        if not Draft202012Validator(dict(node)).is_valid(escalation.equals):
            return f"{where} can never fire: {escalation.equals!r} is not a value the parameter accepts"
        return None
    branches = [node, *(b for key in ("anyOf", "oneOf") for b in node.get(key, ()) if isinstance(b, Mapping))]
    numeric = [
        b
        for b in branches
        if b.get("type") in ("number", "integer")
        or (isinstance(b.get("type"), list) and {"number", "integer"} & set(b["type"]))
    ]
    if not numeric:
        return f"{where} can never fire: the parameter is not a number"
    above = escalation.above is not None
    threshold = escalation.above if above else escalation.below
    for branch in numeric:
        closed = branch.get("maximum" if above else "minimum")
        open_ = branch.get("exclusiveMaximum" if above else "exclusiveMinimum")
        beyond = [b for b in (closed, open_) if _finite_number(b)]
        if all((b > threshold) if above else (b < threshold) for b in beyond):  # type: ignore[operator]
            return None
    return (
        f"{where} can never fire: the parameter's range ends "
        f"{'below' if above else 'above'} the threshold ({'above' if above else 'below'} {threshold})"
    )


def alternative_escalation_problem(
    spec: CommandSpec, escalations: Sequence[Escalation], *, none_given: bool = True
) -> tuple[str, str] | None:
    """Why one block of ``escalations`` on ``spec`` would not raise every request it reads as raising.

    Returns ``(message, hint)``, or ``None`` when nothing is left open.  Some
    parameters are alternatives (:class:`Constraint`): a centrifuge run is
    given by speed *or* by force, a pump run by volume *or* by time *or* by
    neither.  "Spins above 3000 rpm are high risk" reads as a statement about
    the spin, but a request given as ``rcf_xg`` never crosses a threshold on
    ``speed_rpm``.  So an escalation on a member of an ``exactly_one_of`` /
    ``at_most_one_of`` constraint needs, in the same block, an escalation to
    at least the same risk on every other member the command offers.  The
    thresholds are independent bounds: labmux does not convert between the
    alternatives (speed and force are related through the rotor radius,
    which only the driver knows).

    ``none_given``: for ``at_most_one_of``, also report that a request giving
    none of the members (a pump that runs until stopped) is not raised,
    unless a member is required or has a default.  A site's escalations are
    held to that (:meth:`labmux.device.Device.apply_overrides`); the
    catalogue lint, which warns about a capability's or driver's own
    escalations, looks at the members only.
    """
    offered: Mapping[str, Any] = spec.params.get("properties", {})
    required = set(spec.params.get("required", ()))
    for constraint in spec.constraints:
        if constraint.kind == "at_least_one_of":
            continue
        members = [p for p in constraint.params if p in offered]
        for esc in escalations:
            if esc.param not in members:
                continue
            free = [
                p
                for p in members
                if p != esc.param and not any(e.param == p and e.risk >= esc.risk for e in escalations)
            ]
            open_ended = (
                none_given
                and constraint.kind == "at_most_one_of"
                and not any(
                    p in required
                    or (isinstance(offered[p], Mapping) and offered[p].get("default") is not None)
                    for p in members
                )
            )
            if not free and not open_ended:
                continue
            ways = [f"given as {p}" for p in free] + (
                ["given as none of them (it then runs until stopped)"] if open_ended else []
            )
            message = (
                f"an escalation on {esc.param} (to {esc.risk.label}) does not cover a request "
                f"{' or '.join(ways)}: {', '.join(constraint.params)} are alternatives ({constraint.kind})"
            )
            if free and not open_ended:
                hint = (
                    f"Add one for {' and '.join(free)} as well, with risk {esc.risk.label} or above, at a threshold "
                    "that means the same for this unit: labmux does not convert between alternatives."
                )
            else:
                hint = (
                    "Remove the escalation, and raise the risk of the command as a whole "
                    f"(risks: {{{spec.name}: {esc.risk.label}}}) so that every run is held to that level."
                )
            return message, hint
    return None


def classification_problem(
    *,
    risk: Risk,
    stop: bool,
    always_confirm: bool,
    opt_in: bool,
    escalations: bool,
    checks: bool,
    params: dict[str, Any] | None,
) -> tuple[str, str] | None:
    """Why a command may not be classified the way it is, as ``(message, hint)``; ``None`` if it may.

    Two classifications switch protections off: a *stop command* is never
    held back by anything, and a command with risk ``SAFE`` is treated as a
    reading.  Whatever contradicts them - a stop command that takes a value,
    a "reading" that needs a person's confirmation - is refused here instead
    of being accepted and silently ignored.  Every route by which a command
    comes into being ends in this one check: the ``@command`` decorator,
    ``Device.add_command``, data-driven drivers and overrides all create a
    :class:`CommandSpec`, which calls it.

    :param params: the parameter schema; ``None`` when it is not known yet
        (the decorator checks the rest before the signature is read).
    """
    if stop:
        not_a_stop = (
            "A stop command is never held back - not by approvals, deny rules, interlocks or the "
            "emergency stop - so it may do nothing but bring the instrument toward its safe state. "
        )
        if risk is not Risk.LOW:
            return (
                f"a stop command must be risk: low (risk=Risk.LOW), not {risk.label}",
                not_a_stop + "Declare it with risk low; if that understates what it can do, "
                "it is not a stop command: remove the stop flag.",
            )
        if always_confirm or opt_in or escalations:
            what = "always_confirm" if always_confirm else "opt_in" if opt_in else "escalations"
            return (
                f"a stop command cannot need confirmation, be opt-in or have escalations (it has {what})",
                not_a_stop + f"Remove {what}, or remove stop=True if the command really needs it.",
            )
        if params is not None:
            names = sorted(params.get("properties") or {})
            if names:
                return (
                    f"a stop command takes no parameters, but this one has {', '.join(names)}",
                    not_a_stop + "A command that takes a value is a setpoint command (a flow of 0 "
                    "stops a pump; a flow of 500 does not). Remove stop=True, or offer a "
                    "parameterless stop command next to the one that takes the value.",
                )
            if params.get("additionalProperties", True) is not False or params.get("patternProperties"):
                return (
                    "a stop command takes no parameters, but its parameter schema accepts arbitrary ones",
                    not_a_stop + 'Give it the schema {"type": "object", "properties": {}, '
                    '"additionalProperties": false}.',
                )
    if risk is Risk.SAFE and (always_confirm or checks):
        what = "always_confirm" if always_confirm else "checks"
        return (
            f"a command with risk SAFE cannot have {what}",
            "SAFE means the command only reads: nobody is asked about it, so nobody would see "
            f"{'the confirmation' if always_confirm else 'the checks'}. If it moves, switches, "
            "exposes or changes anything, give it risk LOW or higher; otherwise remove "
            f"{what}.",
        )
    return None


@dataclass(frozen=True)
class CommandSpec:
    """Everything a caller needs to know to invoke one command safely."""

    name: str
    description: str
    #: JSON Schema (an ``object``) for the keyword parameters.
    params: dict[str, Any]
    #: Worst plausible outcome of a mistaken call.  Deliberately has no
    #: default: whoever defines a command must decide.
    risk: Risk
    #: JSON Schema for the result, or ``None`` if the command returns nothing.
    result: dict[str, Any] | None = None
    #: Id of the capability that defines this command; ``None`` for
    #: device-specific extensions.
    capability: str | None = None
    escalations: tuple[Escalation, ...] = ()
    #: A human is asked every single time, whatever the policy's standing
    #: approvals say.  For commands whose effect cannot be judged from their
    #: parameters or bounded by limits - in the standard library only the raw
    #: passthrough, ``raw_command.send_raw_command``.  Not for a command with
    #: risk ``SAFE``: nobody is asked about a reading.
    always_confirm: bool = False
    #: What the approver should verify with their own eyes, because software
    #: cannot: "Rotor loaded symmetrically", "Tubes rated for this speed".
    checks: tuple[str, ...] = ()
    #: A *stop command*: it only moves the instrument toward its safe state
    #: (stop shaking, switch a heater off, disable an output).  Stop commands
    #: are never held back - no approval, no deny rule, no rate limit, no
    #: interlock, not even the emergency-stop latch - and they may run while
    #: the device is busy.  Because the flag switches all of that off, what
    #: may carry it is narrow and checked wherever a spec is created: risk
    #: ``LOW``, no parameters at all (a "stop" with an argument is a setpoint
    #: command), no escalations, not ``always_confirm``, not ``opt_in``.
    #:
    #: A stop command ends the timed job it stops.  When it succeeds while a
    #: command *of the same capability* runs on the device (``stop_shaking``
    #: during ``start_shaking(duration_s=600)``), the lab cancels that job:
    #: it ends as cancelled, with error code ``"stopped"`` and the reason
    #: "<device>.<command> was stopped by <stop command> (job <id>)", and the
    #: device is not stopped once more for it - the stop command was the
    #: stop.  A command of the same capability that waits for the device and
    #: has not started is withdrawn the same way ("... before it started",
    #: code ``"stopped"``); one still waiting for a person's approval is left
    #: alone.  Jobs of other capabilities on the device are left alone (a
    #: capability and one that extends it count as one; a driver's own
    #: commands, which belong to no capability, count as one).  A
    #: driver whose timed command notices the stop first ends it with
    #: :class:`~labmux.errors.CommandStoppedError`, which the lab treats the
    #: same way.  A command that is ended by a stop never returns a result
    #: (the rule in full, for every kind of stop: :meth:`labmux.device.Device.stop`).
    stop: bool = False
    #: May take longer than a normal request/response round trip; callers
    #: should expect a job handle and poll it.
    long_running: bool = False
    #: Cancelling the job interrupts the command while it runs; the lab then
    #: calls the driver's ``stop()``.  If ``False``, only a stop
    #: (``stop_device``, the emergency stop) interrupts it.
    cancellable: bool = False
    #: Repeating the call with the same parameters has no additional effect.
    idempotent: bool = False
    #: May run while the device is busy with another action (for example a
    #: mid-run speed change).  Read-only commands are always allowed.
    allowed_while_busy: bool = False
    #: Upper bound on execution time, enforced by labmux; ``None`` = no bound.
    timeout_s: float | None = None
    #: Rules tying optional parameters together ("exactly one of ...").
    constraints: tuple[Constraint, ...] = ()
    #: Switched off unless the lab configuration enables it for a device
    #: (``enable: [name]``).  For operations no site should get by accident:
    #: raw passthrough, calibration writes, service modes.
    opt_in: bool = False

    def __post_init__(self) -> None:
        # The invariants every route to a command shares (the decorator,
        # Device.add_command, data-driven drivers, overrides): what a caller is
        # shown must be well-formed, and nothing may switch a protection off.
        object.__setattr__(self, "risk", Risk.parse(self.risk))
        problem = _member_problem("command", self.name, self.description)
        if problem is not None:
            message, hint = problem
            raise ConfigurationError(f"command {self.name!r}: {message}", hint=hint)
        problem = classification_problem(
            risk=self.risk,
            stop=self.stop,
            always_confirm=self.always_confirm,
            opt_in=self.opt_in,
            escalations=bool(self.escalations),
            checks=bool(self.checks),
            params=self.params,
        )
        if problem is None:
            problem = self._shape_problem()
        if problem is not None:
            message, hint = problem
            raise ConfigurationError(f"command {self.name!r}: {message}", hint=hint)

    def _shape_problem(self) -> tuple[str, str] | None:
        params = self.params
        if (
            not isinstance(params, dict)
            or params.get("type") != "object"
            or not isinstance(params.get("properties", {}), dict)
            or params.get("additionalProperties") is not False
        ):
            return (
                "its parameters must be an object schema that accepts no other parameters",
                'Give it {"type": "object", "properties": {...}, "additionalProperties": false}: a '
                "parameter that is not declared must be refused, not passed on unchecked.",
            )
        names = set(params.get("properties", {}))
        required: Any = params.get("required", [])
        if not isinstance(required, list) or not all(isinstance(r, str) for r in required):
            return (
                f"its 'required' must be a list of parameter names, not {required!r}",
                '"required": ["speed_rpm"]',
            )
        unknown_required = [r for r in required if r not in names]
        if unknown_required:
            # A required parameter that is not declared can never be given: the command could never run.
            return (
                f"'required' names parameters it does not declare: {unknown_required}",
                f"Declare them under 'properties', or remove them from 'required'. Parameters: {sorted(names)}",
            )
        escalations: tuple[Any, ...] = self.escalations  # as given, whatever the annotation says
        for esc in escalations:
            if not isinstance(esc, Escalation):
                return (
                    f"escalations must be Escalation objects, not {esc!r}",
                    "Escalation(param, risk, above=...)",
                )
            if esc.param not in names:
                return f"escalation refers to unknown parameter {esc.param!r}", f"parameters: {sorted(names)}"
        for constraint in self.constraints:
            unknown = [p for p in getattr(constraint, "params", ()) if p not in names]
            if not isinstance(constraint, Constraint) or unknown:
                return (
                    f"constraint {constraint!r} refers to unknown parameters {unknown}",
                    f"parameters: {sorted(names)}",
                )
        if self.timeout_s is not None and (not _finite_number(self.timeout_s) or self.timeout_s <= 0):
            return (
                f"timeout_s must be a positive number of seconds, not {self.timeout_s!r}",
                "Leave it out (None) for no time limit.",
            )
        return None

    @property
    def read_only(self) -> bool:
        """``True`` when no call of this command can be anything but a reading.

        Its risk is ``SAFE`` and no escalation can raise it.  This is a
        statement about the command.  How one *request* is treated - whether
        it runs without approval, alongside other commands and during an
        emergency stop - is decided per request, from the risk of its actual
        parameters (:attr:`labmux.safety.rules.CommandRequest.read_only`).
        """
        return self.risk is Risk.SAFE and not self.escalations

    def units(self) -> dict[str, str]:
        """``{parameter: unit}`` for the parameters that carry a unit."""
        out: dict[str, str] = {}
        for name, node in self.params.get("properties", {}).items():
            unit = node.get("x-unit") if isinstance(node, dict) else None
            if isinstance(unit, str) and unit and unit != "1":
                out[name] = unit
        return out

    def ranges(self) -> dict[str, str]:
        """``{parameter: "100 to 3000 rpm"}``: the allowed range of each bounded parameter.

        For people: shown next to the requested value when a human is asked to
        approve a call, so that "2900 rpm" can be read against "up to 3000".
        """
        units = self.units()
        out: dict[str, str] = {}
        for name, node in self.params.get("properties", {}).items():
            if not isinstance(node, dict):
                continue
            text = range_text(node)
            if text:
                out[name] = f"{text} {units[name]}" if name in units and "one of" not in text else text
        return out

    def violations(self, params: dict[str, Any]) -> list[str]:
        """The parameter constraints that ``params`` breaks (empty list = none)."""
        return [text for c in self.constraints if (text := c.violation(params)) is not None]

    def effective_risk(self, params: dict[str, Any]) -> tuple[Risk, list[str]]:
        """Risk of this command for these parameters, with the reasons for any raise."""
        risk = self.risk
        reasons: list[str] = []
        for esc in self.escalations:
            if esc.applies(params):
                if esc.risk > risk:
                    risk = esc.risk
                reasons.append(esc.reason or f"{esc.param} crosses a risk threshold")
        return risk, reasons

    def reachable_escalations(self) -> tuple[Escalation, ...]:
        """The escalations that parameters inside this command's range can set off.

        A limit (the driver's, the site's) may narrow a parameter's range
        until an escalation's threshold lies outside it: on a heater limited
        to 70 degC, "risk rises above 150 degC" can never happen.  Such an
        escalation is kept - it is part of the command - but not published
        for the device (see :meth:`to_dict`).
        """
        return tuple(e for e in self.escalations if escalation_problem(e, self.params) is None)

    def to_dict(self, *, reachable_only: bool = False) -> dict[str, Any]:
        """The command's specification as JSON-compatible data.

        ``reachable_only``: list only the escalations that the parameters'
        range can set off (:meth:`reachable_escalations`) - for a device,
        whose limits apply (``DeviceDescriptor.to_dict``).  A capability's
        own specification lists them all.
        """
        escalations = self.reachable_escalations() if reachable_only else self.escalations
        out: dict[str, Any] = {
            "description": self.description,
            "capability": self.capability,
            "risk": self.risk.label,
            "long_running": self.long_running,
            "cancellable": self.cancellable,
            "idempotent": self.idempotent,
            "params": copy.deepcopy(self.params),
            "result": copy.deepcopy(self.result),
        }
        if self.constraints:
            out["constraints"] = [c.to_dict() for c in self.constraints]
        if escalations:
            out["escalations"] = _merged(escalations)
        if self.opt_in:
            out["opt_in"] = True
        if self.read_only:
            out["read_only"] = True
        if self.stop:
            out["stop"] = True
        if self.always_confirm:
            out["always_confirm"] = True
        if self.checks:
            out["checks"] = list(self.checks)
        if self.allowed_while_busy:
            out["allowed_while_busy"] = True
        if self.timeout_s is not None:
            out["timeout_s"] = self.timeout_s
        return out


def _merged(escalations: tuple[Escalation, ...]) -> list[dict[str, Any]]:
    """The escalations as data, each threshold once: entries that differ only in their reason are one.

    A capability and a driver (or a site) may each give a reason for the same
    threshold; a reader needs the threshold once, with both reasons.
    """
    merged: dict[str, dict[str, Any]] = {}
    for escalation in escalations:
        data = escalation.to_dict()
        reason = data.pop("reason", "")
        key = repr(sorted(data.items()))
        entry = merged.setdefault(key, data)
        if reason and reason not in entry.get("reason", "").split("; "):
            entry["reason"] = f"{entry['reason']}; {reason}" if entry.get("reason") else reason
    return list(merged.values())


@dataclass(frozen=True)
class PropertySpec:
    """A value that can be read from a device at any time without side effects."""

    name: str
    description: str
    #: JSON Schema of the value.
    schema: dict[str, Any]
    #: Unit of the value, if it has one (also present as ``x-unit`` in the schema).
    unit: str | None = None
    capability: str | None = None

    def __post_init__(self) -> None:
        problem = _member_problem("property", self.name, self.description)
        schema: Any = self.schema  # as given, whatever the annotation says
        if problem is None and not isinstance(schema, dict):
            problem = (
                f"its schema must be a JSON Schema object, not {self.schema!r}",
                'e.g. {"type": "number"}',
            )
        if problem is not None:
            message, hint = problem
            raise ConfigurationError(f"property {self.name!r}: {message}", hint=hint)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "description": self.description,
            "capability": self.capability,
            "schema": copy.deepcopy(self.schema),
        }
        if self.unit:
            out["unit"] = self.unit
        return out


@dataclass(frozen=True)
class CapabilitySpec:
    """A vendor-neutral set of commands and properties, such as ``shaking``."""

    id: str
    version: str
    title: str
    description: str
    commands: dict[str, CommandSpec] = field(default_factory=dict)
    properties: dict[str, PropertySpec] = field(default_factory=dict)
    #: Names of the commands and properties a device must implement to claim
    #: the capability.  Everything else is optional.
    required: frozenset[str] = frozenset()
    #: Ids of the capabilities this one builds on: a device that offers this
    #: capability offers those too (``temperature_control`` extends
    #: ``temperature_sensing``).
    extends: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "labmux": SPEC_VERSION,
            "id": self.id,
            "version": self.version,
            "title": self.title,
            "description": self.description,
            "extends": list(self.extends),
            "required": sorted(self.required),
            "commands": {n: c.to_dict() for n, c in sorted(self.commands.items())},
            "properties": {n: p.to_dict() for n, p in sorted(self.properties.items())},
        }


@dataclass(frozen=True)
class DeviceDescriptor:
    """The complete, self-describing interface of one configured device."""

    id: str
    name: str
    driver: str
    vendor: str
    model: str
    maturity: Maturity
    simulated: bool
    description: str
    #: ``{capability id: version}`` for every capability the device implements.
    capabilities: dict[str, str]
    commands: dict[str, CommandSpec]
    properties: dict[str, PropertySpec]
    #: Free text from the lab configuration: where the device stands, what is
    #: loaded on it, anything the operator wants callers to know.
    notes: str = ""
    #: For a simulated device: ``{"driver", "maturity", "by"}`` of the driver it
    #: stands in for (see ``Device.stands_in_for``); ``None`` otherwise.
    #: ``maturity`` above is that of the class that runs - for a generic twin
    #: ``simulated`` - and this says what the simulation stands for.
    stands_in_for: dict[str, str] | None = None
    #: What connecting does to the instrument (``Device.connect_effects``);
    #: empty if it only opens the connection and reads the identity.
    connect_effects: str = ""
    #: The driver class's own ``driver`` name where it differs from :attr:`driver`,
    #: the name the lab configuration used to find it (``./stirrer.py:Stirrer``);
    #: empty otherwise.
    declared_driver: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "labmux": SPEC_VERSION,
            "id": self.id,
            "name": self.name,
            "driver": self.driver,
            "vendor": self.vendor,
            "model": self.model,
            "maturity": self.maturity.value,
            "simulated": self.simulated,
            "description": self.description,
            "notes": self.notes,
            "capabilities": dict(sorted(self.capabilities.items())),
            # This device's limits apply: an escalation they put out of reach is left out.
            "commands": {n: c.to_dict(reachable_only=True) for n, c in sorted(self.commands.items())},
            "properties": {n: p.to_dict() for n, p in sorted(self.properties.items())},
        }
        if self.stands_in_for is not None:
            out["stands_in_for"] = dict(self.stands_in_for)
        if self.connect_effects:
            out["connect_effects"] = self.connect_effects
        if self.declared_driver:
            out["declared_driver"] = self.declared_driver
        return out
