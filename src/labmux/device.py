"""The device base class: one instrument behind the standard interface.

A driver is a subclass of :class:`Device` that mixes in the capabilities its
instrument offers and implements their methods.  The base class turns that
into a uniform, self-describing object:

* ``device.commands`` / ``device.properties`` - what it can do, as specs with
  JSON Schemas (already narrowed by the driver's and the site's limits);
* ``device.invoke(name, params)`` / ``device.read(name)`` - do it, by name,
  with JSON-compatible values in and out;
* ``device.stop()`` - put the instrument into its safe state.

.. warning::
   Calling a device directly - ``await heater.set_temperature(90)`` or
   ``heater.invoke(...)`` - validates parameters but skips approvals,
   emergency-stop checks and the audit log.  That is right for driver
   development and tests.  Anything driven by a model must go through
   :class:`labmux.lab.Lab`.
"""

from __future__ import annotations

import asyncio
import dataclasses
import difflib
import fnmatch
import inspect
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from types import MappingProxyType
from typing import Any, ClassVar

from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from labmux.capability import ClassInterface, CommandBinding, PropertyBinding, class_interface
from labmux.errors import (
    CommunicationError,
    ConfigurationError,
    DeviceNotConnectedError,
    DriverError,
    IdentityMismatchError,
    InvalidParametersError,
    LabmuxError,
    UnknownCommandError,
    UnknownPropertyError,
    error_to_dict,
)
from labmux.model import (
    CommandSpec,
    DeviceDescriptor,
    DeviceState,
    Escalation,
    Maturity,
    PropertySpec,
    Risk,
    alternative_escalation_problem,
    escalation_problem,
)
from labmux.schema import (
    SchemaValidator,
    apply_defaults,
    json_safe,
    narrow_params,
    remove_params,
    value_excerpt,
)
from labmux.transports.base import BaseTransport

__all__ = ["RESERVED_NAMES", "CommandHandler", "Device", "NoOptions", "PropertyReader"]

log = logging.getLogger(__name__)

_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_ANY: TypeAdapter[Any] = TypeAdapter(Any)

#: What :meth:`Device.add_command` takes: called with the resolved JSON
#: parameters, returns JSON-compatible data.
CommandHandler = Callable[[dict[str, Any]], Awaitable[Any]]
#: What :meth:`Device.add_property` takes: called without arguments, returns
#: the property's JSON-compatible value.
PropertyReader = Callable[[], Awaitable[Any]]

#: Longest note :meth:`Device.annotate` appends in one call, and in all to one member.
_NOTE_MAX = 500
_NOTES_MAX = 1000
#: Longest :attr:`Device.connect_effects`, in characters.
_CONNECT_EFFECTS_MAX = 300


def _pydantic_problems(exc: PydanticValidationError, limit: int = 3) -> str:
    errors = exc.errors()
    shown = [f"{'.'.join(str(p) for p in e['loc']) or 'value'}: {e['msg']}" for e in errors[:limit]]
    more = f" (and {len(errors) - limit} more)" if len(errors) > limit else ""
    return "; ".join(shown) + more


class NoOptions(BaseModel):
    """Options model of a driver that takes no options."""

    model_config = ConfigDict(extra="forbid")


@dataclasses.dataclass
class _BoundCommand:
    spec: CommandSpec
    validator: SchemaValidator
    handler: CommandHandler
    #: Checks data-driven results against the declared result schema.
    result_validator: Draft202012Validator | None = None
    #: For a command implemented by a method: the model of its parameters,
    #: which knows every default, nested ones included (see ``Device.resolve``).
    params_model: type[BaseModel] | None = None


@dataclasses.dataclass
class _BoundProperty:
    spec: PropertySpec
    reader: PropertyReader


def _plain(value: Any) -> Any:
    """``value`` with tuples as lists and keys as strings: what a JSON Schema validator expects."""
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _unknown(kind: str, name: str, known: Sequence[str]) -> str:
    close = difflib.get_close_matches(name, known, n=3, cutoff=0.5)
    if close:
        return f"did you mean {' or '.join(repr(c) for c in close)}?"
    return f"available {kind}: {', '.join(sorted(known)) or '(none)'}"


class Device:
    """Base class for every driver.

    Class attributes describe the driver; override them in subclasses.  They
    are checked when the subclass is defined (see :meth:`__init_subclass__`).

    Typing a driver for ``mypy --strict``: the base class can only promise
    that ``options`` is *some* pydantic model and ``transport`` *some*
    transport, so re-declare both, as annotations without a value, in the
    driver's class body::

        class Ph200Options(BaseModel):
            poll_s: float = 0.5

        class AcmePh200(Device, PhMeasurement):
            Options = Ph200Options
            transport_kind = "stream"

            options: Ph200Options          # what __init__ validated with Options
            transport: StreamTransport     # what transport_kind guarantees

            async def value_ph(self) -> float:
                reply = await self.transport.ask("PH?")   # type-checks
                await asyncio.sleep(self.options.poll_s)  # type-checks
                return float(reply)

    :meth:`simulator` receives the options as a ``BaseModel``; narrow them
    with ``isinstance(options, Ph200Options)`` (or validate them again with
    ``Ph200Options.model_validate(options.model_dump())``).  A capability
    module of your own declares members without bodies (``...``): give it the
    mypy override that labmux uses for its own, ``disable_error_code =
    ["empty-body"]`` for that module.  :data:`CommandHandler` and
    :data:`PropertyReader` type what :meth:`add_command` and
    :meth:`add_property` take.
    """

    #: The validated options of this device (an instance of :attr:`Options`).
    options: BaseModel
    #: The transport this device talks through, or ``None`` for a driver that needs none.
    transport: BaseTransport | None

    #: Registry name of the driver, e.g. ``"acme.thermo_bath"``.  Lower-case,
    #: dot-separated, prefixed with something the author owns.
    driver: ClassVar[str] = ""
    vendor: ClassVar[str] = ""
    model: ClassVar[str] = ""
    #: How well the driver has been proven on real hardware.  Be honest.
    maturity: ClassVar[Maturity] = Maturity.EXPERIMENTAL
    #: ``"stream"`` (bytes: serial, TCP, VISA), ``"http"``, or ``None`` when the
    #: driver needs no transport (simulators, drivers wrapping a vendor SDK).
    transport_kind: ClassVar[str | None] = None
    #: The registry names of the transport types this driver works with, e.g.
    #: ``("serial",)`` for an instrument whose protocol only exists on RS-232.
    #: Empty (the default): any transport of its :attr:`transport_kind`.  A lab
    #: configuration that gives the device another ``type`` is refused, with
    #: a message that lists these.
    transport_types: ClassVar[tuple[str, ...]] = ()
    #: The connection settings the instrument's manual prescribes, for a
    #: serial instrument e.g. ``{"baudrate": 9600, "bytesize": 8, "parity":
    #: "N", "stopbits": 1, "terminator": "\r\n"}``.  Where a lab configuration
    #: gives the device a ``transport:`` section of its own, these are merged
    #: *under* it: the site's values win, key by key, and a default that the
    #: chosen transport type has no setting for is left out (a TCP bridge has
    #: no baud rate).  The site always chooses the transport ``type``; a
    #: ``type`` key here is a configuration error.  A transport that several
    #: devices share by name is configured where it is defined and takes no
    #: driver defaults - two drivers could disagree.  A plain mapping of
    #: JSON-compatible values with string keys.
    transport_defaults: ClassVar[Mapping[str, Any]] = {}
    #: Limits this instrument imposes on top of its capabilities' ranges:
    #: ``{command: {parameter: {"min": ..., "max": ..., "allowed": [...]}}}``.
    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {}
    #: Commands that are riskier on this instrument than the capability's
    #: default: ``{command: Risk}``.  Risk can be raised here, never lowered.
    risks: ClassVar[Mapping[str, Risk | str]] = {}
    #: Extra parameter thresholds that raise risk: ``{command: [Escalation, ...]}``.
    escalations: ClassVar[Mapping[str, Sequence[Escalation]]] = {}
    #: Optional parameters of capability commands that this instrument does
    #: not offer: ``{"set_temperature": ["ramp_rate_c_min"]}``.  They vanish
    #: from the published schema, so callers are never offered something the
    #: hardware cannot do; the method simply never receives them.
    unsupported_params: ClassVar[Mapping[str, Sequence[str]]] = {}
    #: Pydantic model of the driver's ``options`` in the lab configuration.
    Options: ClassVar[type[BaseModel]] = NoOptions
    #: Set to ``True`` in a driver that needs no transport and simulates itself
    #: when constructed with ``simulated=True`` (e.g. by choosing a vendor
    #: SDK's dry-run backend).
    self_simulating: ClassVar[bool] = False
    #: What connecting does to the instrument, in one sentence, for a driver
    #: whose :meth:`on_connect` does more than open the connection and read
    #: the identity: "initialises the robot: homes all axes and discards tips
    #: found on the channels"; "writes the syringe diameter and a two-phase
    #: program to the pump".  Published before anyone connects (the device's
    #: descriptor, ``describe_device``, ``labmux check --connect``).  A
    #: printable string of at most 300 characters (no line breaks); empty,
    #: the default, means that connecting does nothing else.
    connect_effects: ClassVar[str] = ""
    #: How long the lab waits for :meth:`stop` to return, in seconds.  Set by
    #: the lab from ``safety.stop_timeout_s`` when the device is added; read
    #: it in a ``stop()`` that needs several exchanges, to budget them.
    stop_timeout_s: float = 10.0

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Check a driver class where it is written, not when it is first used.

        The class-level declarations a driver author fills in by hand, the
        capability contracts (every required member implemented, with a
        matching signature; no member name claimed twice - a class that sets
        no ``driver`` of its own is a base of drivers and may leave members
        to its subclasses, but no device is created from it), the names of
        commands and properties (none may be an attribute of ``Device``), and
        the driver's ``limits`` on the commands the class defines.  What a
        driver adds at run time, in :meth:`setup`, is checked when it is
        instantiated.  Any problem is a :class:`~labmux.errors.ConfigurationError`.
        """
        super().__init_subclass__(**kwargs)
        # What the lab reads to decide whether and what a device may run: a class
        # attribute of that name (``state = "idle"``, a protocol table called
        # ``commands``) would hide it and be read in its place.
        shadowed = sorted(set(vars(cls)) & _LAB_BOOKKEEPING)
        if shadowed:
            raise ConfigurationError(
                f"driver class {cls.__qualname__}: {', '.join(shadowed)} "
                f"{'is a name' if len(shadowed) == 1 else 'are names'} that labmux.Device uses for its "
                "own bookkeeping (the device's lifecycle state and its published interface); a driver "
                f"cannot define {'it' if len(shadowed) == 1 else 'them'}",
                hint="Keep the instrument's own state or tables in attributes of the driver's own, "
                "e.g. pump_state or command_table.",
            )
        _check_declarations(cls)
        if cls.maturity is Maturity.SIMULATED and not is_simulation_class(cls):
            raise ConfigurationError(
                f"driver class {cls.__qualname__}: maturity SIMULATED is reserved for simulators - "
                "classes derived from labmux.sim.SimDevice that use no transport. A device of this "
                "class would be treated as simulated (no approvals where simulations need none, no "
                "identity check) while it talks to whatever it is connected to",
                hint="Use Maturity.EXPERIMENTAL for a driver that has not been proven on the "
                "instrument. Whether a device is simulated is decided by how labmux builds it "
                "('simulate: true' in the lab configuration runs the driver's simulator() or a "
                "generic twin), not declared by its class.",
            )
        # A class that names no driver of its own is a base of drivers (a family class whose
        # subclasses implement the members): what it leaves out is checked in the drivers derived
        # from it, and when a device is created (__init__ asks for the complete interface).
        interface = class_interface(cls, complete="driver" in vars(cls))
        clash = sorted((set(interface.commands) | set(interface.properties)) & RESERVED_NAMES)
        if clash:
            raise ConfigurationError(
                f"driver class {cls.__qualname__}: {', '.join(clash)} "
                f"{'is a name' if len(clash) == 1 else 'are names'} that every device uses for itself "
                "(attributes of labmux.Device) and cannot be a command or property",
                hint="Choose more specific names; labmux.device.RESERVED_NAMES lists them all.",
            )
        # The driver's narrowing of the commands the class defines, as __init__
        # will apply it (commands added in setup() are checked when the device is built).
        where = f"driver class {cls.__qualname__}"
        for name, binding in interface.commands.items():
            params = binding.spec.params
            unsupported = cls.unsupported_params.get(name)
            if unsupported:
                params = remove_params(params, unsupported, where=f"{where}: unsupported_params[{name!r}]")
            if name in cls.limits:
                params, _ = narrow_params(
                    params,
                    cls.limits[name],
                    where=f"{where}: {name}",
                    allows="the capability allows",
                    strict=True,
                )
            for esc in cls.escalations.get(name, ()):
                problem = escalation_problem(esc, params)
                if problem:
                    raise ConfigurationError(
                        f"{where}: escalations[{name!r}]: {problem}",
                        hint="Choose a threshold inside the parameter's range, or remove the escalation.",
                    )

    def __init__(
        self,
        device_id: str,
        *,
        name: str | None = None,
        transport: BaseTransport | None = None,
        options: Mapping[str, Any] | BaseModel | None = None,
        notes: str = "",
        simulated: bool | None = None,
    ) -> None:
        if not isinstance(device_id, str) or not _ID_RE.match(device_id):
            raise ConfigurationError(
                f"invalid device id {device_id!r}",
                hint="Use lowercase letters, digits and underscores, starting with a letter "
                "(at most 32 characters), e.g. 'shaker_1'.",
            )
        if "__" in device_id or device_id.endswith("_"):
            # The per-device tools are named <device id>__<command> (Toolset(expanded=True)), and
            # their name is split at the first '__': such an id would give tools that cannot be called.
            raise ConfigurationError(
                f"invalid device id {device_id!r}: two underscores in a row, or one at the end",
                hint="'__' separates the device from the command in the names of the per-device tools "
                "(shaker_1__start_shaking), so an id may not contain it or end with '_'. Use single "
                "underscores between words, e.g. 'shaker_1'.",
            )
        cls = type(self)
        self.id = device_id
        #: The name the lab configuration used to find the driver; set by labmux.config (see driver_name).
        self._driver_ref: str | None = None
        self.name = name or device_id
        self.notes = notes
        self.transport = transport
        #: Whether this device holds one reference to its transport (opened it and has not
        #: closed it since).  Ownership is tracked here, not derived from the state: ERROR can
        #: mean "connect failed, nothing held" as well as "a command failed, still held", and
        #: a transport shared by several devices must never be released twice.
        self._holds_transport = False
        self.state = DeviceState.DISCONNECTED
        #: Wire form of the error that put the device into ``ERROR``, if any.
        self.last_error: dict[str, Any] | None = None
        #: Identity reported by the instrument at connect time (serial number...).
        self.identity: dict[str, Any] = {}
        #: What the instrument must report about itself (``{"serial": "B123*"}``;
        #: ``*`` is a wildcard).  Set from the lab configuration.  A mismatch at
        #: connect time keeps the device out of service - see
        #: :class:`labmux.errors.IdentityMismatchError`.
        self.expect_identity: dict[str, str] = {}

        if cls.transport_kind is not None:
            if transport is None:
                raise ConfigurationError(
                    f"device {device_id!r}: driver {self.driver_name!r} needs a "
                    f"{cls.transport_kind!r} transport",
                    hint="Add a 'transport:' section to the device, or set 'simulate: true'.",
                )
            if transport.kind != cls.transport_kind:
                raise ConfigurationError(
                    f"device {device_id!r}: driver {self.driver_name!r} needs a "
                    f"{cls.transport_kind!r} transport, got {transport.kind!r}"
                )
            # Where the transport is attached, so that a device built in Python is held to it as
            # one from a configuration is.  An emulator stands in for any type.
            if cls.transport_types and not transport.simulated:
                names = {transport.type_name} if transport.type_name else _registered_names(transport)
                if not names & set(cls.transport_types):
                    given = (
                        repr(transport.type_name) if transport.type_name else f"a {type(transport).__name__}"
                    )
                    raise ConfigurationError(
                        f"device {device_id!r}: driver {self.driver_name!r} works only with transports of "
                        f"type {', '.join(repr(t) for t in cls.transport_types)}, not {given}",
                        hint="Connect the instrument through one of those, or choose another driver. "
                        "The driver's author restricted it because the instrument's protocol does not "
                        "work over other kinds of connection.",
                    )
        # Simulated is a fact about how the device is built - a simulator class, or a
        # simulated transport - never a claim of the class (see is_simulation_class).
        if simulated is None:
            simulated = is_simulation_class(cls) or bool(transport is not None and transport.simulated)
        elif simulated and transport is not None and not transport.simulated:
            raise ConfigurationError(
                f"device {device_id!r}: cannot be simulated on transport {type(transport).__name__}, "
                "which reaches a real instrument",
                hint="A simulated device runs on a simulated transport (an EmulatedTransport around "
                "the driver's protocol emulator, from its simulator()) or on none. This is a defect "
                "in the code that built the device.",
            )
        self.simulated = bool(simulated)

        try:
            if isinstance(options, BaseModel):
                options = options.model_dump()
            self.options = cls.Options.model_validate(dict(options or {}))
        except PydanticValidationError as exc:
            known = list(getattr(cls.Options, "model_fields", {}))

            def problem(e: Any) -> str:
                where = ".".join(str(p) for p in e["loc"]) or "options"
                if e["type"] == "extra_forbidden" and len(e["loc"]) == 1:
                    return f"unknown option {where!r} ({_unknown('options', where, known)})"
                if e["type"] == "missing":
                    return f"{where}: is missing; it is required"
                return f"{where}: {e['msg']}"

            raise ConfigurationError(
                f"device {device_id!r}: invalid options for driver {self.driver_name!r}: "
                + "; ".join(problem(e) for e in exc.errors()),
                hint="The driver's documentation lists its options.",
            ) from exc

        self._capabilities: dict[str, str] = {}
        self._commands: dict[str, _BoundCommand] = {}
        #: Opt-in commands that the lab configuration has not enabled.
        self._disabled: dict[str, _BoundCommand] = {}
        self._enabled: set[str] = set()
        self._properties: dict[str, _BoundProperty] = {}
        #: Capability members a device must offer to claim the capability: ``{name: capability id}``.
        self._required: dict[str, str] = {}
        #: How much :meth:`annotate` has appended to each member's description.
        self._annotated: dict[str, int] = {}
        #: ``True`` while the interface is being built (until ``__init__`` returns).
        self._building = True
        self._load_class_interface(class_interface(cls))
        # The class's own narrowing first, for the members the class defines; then
        # setup(), which may narrow further for the unit at hand (a syringe of the
        # size in the options) but never widen; then the class's narrowing of the
        # members setup() added.
        defined = {*self._commands, *self._disabled}
        for early in (True, False):
            if not early:
                self.setup()

            def part(mapping: Mapping[str, Any], early: bool = early) -> dict[str, Any]:
                return {name: value for name, value in mapping.items() if (name in defined) is early}

            self._drop_unsupported(part(cls.unsupported_params))
            self.apply_overrides(
                limits=part(cls.limits),
                risks=part(cls.risks),
                escalations=part(cls.escalations),
                source=f"driver {self.driver_name!r}",
            )
        acts = [n for n, b in {**self._commands, **self._disabled}.items() if not b.spec.read_only]
        if acts and cls.stop is Device.stop:
            raise ConfigurationError(
                f"driver {self.driver_name!r} has commands that act on hardware "
                f"({', '.join(sorted(acts)[:4])}...) but does not define stop()",
                hint="Implement 'async def stop(self)' to bring the instrument to its safe state. "
                "If there is truly nothing to stop, say so with an explicit no-op.",
            )
        self._building = False

    # ------------------------------------------------------------------
    # identity

    @property
    def state(self) -> DeviceState:
        """Where the device is in its lifecycle, as labmux tracks it.

        The lab decides from it whether a command may run at all, so it only
        ever holds a :class:`~labmux.model.DeviceState`.  It is not the place
        for the instrument's own state (``"idle"``, ``"pumping"``): keep that
        in an attribute of the driver's own, e.g. ``self.pump_state``.
        """
        return self._state

    @state.setter
    def state(self, value: DeviceState) -> None:
        if not isinstance(value, DeviceState):
            raise TypeError(
                f"{type(self).__name__}.state is the device's lifecycle state as labmux tracks it and "
                f"only takes a labmux.DeviceState, not {value!r}; keep the instrument's own state in "
                "an attribute of the driver's own, e.g. self.pump_state"
            )
        self._state = value

    @property
    def driver_name(self) -> str:
        """The driver's name as operators, models and the audit log see it.

        For a device built from a lab configuration, the name the
        configuration used to find the driver (its registry name, or the
        reference - ``./stirrer.py:Stirrer``): a class's own :attr:`driver`
        is a claim of its author, and a plugin must not pass for a driver it
        is not.  Otherwise the class's :attr:`driver`.
        """
        configured: str | None = getattr(self, "_driver_ref", None)
        if configured:
            return configured
        cls = type(self)
        return cls.driver or f"{cls.__module__}:{cls.__qualname__}"

    @property
    def description(self) -> str:
        return (inspect.getdoc(type(self)) or "").strip().split("\n\n")[0].replace("\n", " ")

    # ------------------------------------------------------------------
    # hooks for drivers

    @classmethod
    def simulator(cls, options: BaseModel) -> BaseTransport | None:
        """Return a transport that behaves like this instrument, for simulation.

        Override this in a driver that talks over a transport to make
        ``simulate: true`` run the *real driver code* against an emulator of
        the instrument's protocol - the most faithful kind of dry run, and the
        same emulator makes the driver testable without hardware::

            @classmethod
            def simulator(cls, options):
                return EmulatedTransport(MyBathEmulator())

        Return ``None`` (the default) when there is no emulator; labmux then
        substitutes a generic simulated device with the same capabilities.
        """
        return None

    def setup(self) -> None:
        """Register commands and properties that are only known at run time.

        Called once from ``__init__`` after options are validated.  Drivers
        written as ordinary classes do not need it; data-driven drivers call
        :meth:`add_command`, :meth:`add_property` and :meth:`add_capability`.
        """

    async def on_connect(self) -> None:
        """Identify and initialise the instrument.  The transport is already open.

        Raise if the instrument on the other end is not what this driver
        expects: talking to the wrong device is how hardware gets damaged.
        The lab checks the configured identity (``identity:`` in the lab
        configuration) only after this returns, with what :meth:`identify`
        reports.  So a driver whose ``on_connect`` moves hardware or
        initialises the instrument (homing, a robot's set-up) reads the
        identity first and calls :meth:`check_identity` with it *before* it
        acts - and says what it does in :attr:`connect_effects`.

        If connecting fails after this has returned (``identify()`` raises,
        the identity does not match), :meth:`on_disconnect` is called before
        the transport is released.
        """

    async def on_disconnect(self) -> None:
        """Leave the instrument in a sensible state before the transport closes.

        Also called when connecting fails after :meth:`on_connect` returned;
        there it is bounded by :attr:`stop_timeout_s` and its errors are
        logged, not raised.
        """

    async def identify(self) -> dict[str, Any]:
        """Identity read from the instrument (serial number, firmware version...)."""
        return {}

    async def stop(self) -> None:
        """Bring the instrument to its *safe state* as fast as is safe.

        "Safe" is device-specific and is not always "off": switch a heater
        off, let a centrifuge spin down with its lid locked, stop a pump,
        park a valve - but keep an incubator or a freezer holding its
        setpoint.

        The lab calls this on an emergency stop, when the device is stopped
        (``Lab.stop_device``), and whenever a command that acts on the
        instrument does not run to its end: its job is cancelled, or the
        command exceeds its time limit.  It is not called when the lab is
        closed, nor for a command whose process was stopped already: one that
        ends itself with :class:`~labmux.errors.CommandStoppedError`, or one
        that a stop command of its own capability ended (the stop command was
        the stop).

        The rule for a command that a stop ends - the capability's stop
        command, this method, an emergency stop, the stop key on the
        instrument - is the same everywhere, and the capabilities' docstrings
        rely on it: such a command never returns a result.  Under a lab its
        job ends as cancelled.  Where the command is interrupted as a task
        (the lab cancels it), let ``asyncio.CancelledError`` pass.  Where the
        stop arrived on another path and the command notices it itself (a
        status poll reads "stopped"), end it with
        :class:`~labmux.errors.CommandStoppedError` - or, in a driver written
        before that existed, with a :class:`~labmux.errors.DeviceError` that
        says it was stopped early (the simulators use
        ``device_code="aborted"`` and a hint that nothing of the run was
        kept).  Never return as if the command had run to its end.

        How long the lab waits for it is :attr:`stop_timeout_s` (the lab's
        ``safety.stop_timeout_s``, set when the device is added): a stop that
        needs several exchanges budgets them against that number.

        Write it for the worst moment:

        * It can run right after an interrupted exchange - a request went
          out and its reply was never read, a sequence of messages stopped
          half way.  It must not depend on anything the interrupted command
          was in the middle of.  A stream transport resynchronises before it
          writes again (it waits until the line has been silent, at most its
          ``resync_timeout_s``), so the stop's first exchange takes that much
          longer and is not answered by the interrupted request's late
          reply; if the line cannot be brought back into step, the stop
          fails with a ``CommunicationError`` - not confirmed.
        * It is called more than once for the same incident - by the stop
          itself and again by the command the stop interrupted, on its way
          out - and two calls can overlap.  It must be idempotent, and must
          not raise if the instrument is already idle.
        * It must not wait for the instrument to finish.  The lab gives it
          ``stop_timeout_s`` to return, then cancels it and waits no longer.
          A normal return means that the instrument accepted the stop, not
          that all of it is at rest: the lab reports it as ``stopped`` and
          says that parts which were moving may still be coming to rest (a
          rotor that brakes).  A stop that raises, does not return in time or
          ends in a cancellation of its own making counts as *not
          confirmed*.  Where
          it follows a command that was cut short, the device is taken out
          of service (error state) until an operator has reconnected it.
        """

    async def approval_context(self, command: str, params: Mapping[str, Any]) -> Sequence[str]:
        """What a person approving ``command`` should also read, in the instrument's own words.

        For a command whose parameters do not say what it does - a program
        or a stored protocol started by name - return a few lines that do:
        the stored protocol's summary, the program's steps.  They are shown
        in the approval request under the parameters, marked as coming from
        the instrument, and are part of what is approved (its digest).

        At most 10 lines of at most 200 characters are shown; characters
        that are not printable are shown as escapes.  The lab gives the hook
        2 seconds; one that raises or takes longer contributes a single line
        saying that the instrument's description could not be read - it never
        holds up or fails the request.  Read only: it must not change
        anything on the instrument.  The default returns nothing.
        """
        return ()

    async def precheck(self, command: str, params: Mapping[str, Any]) -> None:
        """Verify interlocks before ``command`` runs.

        Raise :class:`labmux.errors.InterlockError` when a precondition is not
        met, e.g. a lid is open or no plate is loaded.  The default checks
        nothing.

        This is an interlock for commands that start or change something.  It
        is not called for *stop commands* (``stop=True``): a driver that
        refuses every command while a lid is open must not thereby refuse
        ``stop_shaking``.  Nothing holds back a stop.

        The lab calls this at least twice for every command it runs: when the
        request is submitted (before a human is asked), and again at the
        moment of execution.  A request can wait a long time between the
        two.  The second time the lab holds the device, so that no other
        command that needs the device to itself comes between the check and
        the command.  (Commands that run alongside others - readings, stop
        commands, those declared ``allowed_while_busy`` - are checked again
        too, without holding it.)  So keep it cheap - a status query, not a
        measurement - and free of side effects: it must not move, switch or
        reset anything, and it must give the same answer when asked twice
        about the same state.

        It is a software check: once the command runs, the lid can still be
        opened by hand.  What must never happen needs an interlock in the
        instrument itself.
        """

    # ------------------------------------------------------------------
    # building the interface

    def _load_class_interface(self, interface: ClassInterface) -> None:
        clash = sorted((set(interface.commands) | set(interface.properties)) & _RESERVED)
        if clash:
            raise ConfigurationError(
                f"driver {self.driver_name!r}: {', '.join(clash)} "
                "collide with attributes of labmux.Device; choose more specific names"
            )
        self._capabilities.update({cid: spec.version for cid, spec in interface.capabilities.items()})
        for cid, cap in interface.capabilities.items():
            self._required.update(dict.fromkeys(cap.required, cid))
        for binding in interface.commands.values():
            self._bind_command(binding.spec, self._method_handler(binding), binding.params_model)
        for name, pbinding in interface.properties.items():
            self._properties[name] = _BoundProperty(pbinding.spec, self._method_reader(pbinding))

    def _method_handler(self, binding: CommandBinding) -> CommandHandler:
        method = getattr(self, binding.attr)
        model = binding.params_model
        adapter = binding.result_adapter

        async def handler(params: dict[str, Any]) -> Any:
            try:
                parsed = model.model_validate(params)
            except PydanticValidationError as exc:
                raise InvalidParametersError(
                    f"invalid parameters for {self.id}.{binding.attr}: {exc.errors()[0]['msg']}"
                ) from exc
            kwargs = {field: getattr(parsed, field) for field in model.model_fields}
            result = await method(**kwargs)
            if adapter is None:
                return json_safe(_ANY.dump_python(result, mode="json"))
            try:
                checked = adapter.validate_python(result)
            except PydanticValidationError as exc:
                raise self._bad_result(binding.attr, _pydantic_problems(exc)) from exc
            return json_safe(adapter.dump_python(checked, mode="json"))

        return handler

    def _bad_result(self, command: str, problems: str) -> DriverError:
        return DriverError(
            f"{self.id}.{command} ran, but driver {self.driver_name!r} returned a result that does "
            f"not match the command's declared result: {problems}",
            hint="The instrument has probably acted. Read its properties to see its state; do not "
            "simply repeat the command. This is a bug to report to the driver's author.",
        )

    def _method_reader(self, binding: PropertyBinding) -> PropertyReader:
        method = getattr(self, binding.attr)
        adapter = binding.adapter or _ANY

        async def reader() -> Any:
            value = await method()
            try:
                checked = adapter.validate_python(value)
            except PydanticValidationError as exc:
                raise DriverError(
                    f"driver {self.driver_name!r} returned {value!r} for {self.id}.{binding.attr}, "
                    f"which is not what the property is declared to be: {_pydantic_problems(exc)}",
                ) from exc
            return json_safe(adapter.dump_python(checked, mode="json"))

        return reader

    def _bind_command(
        self, spec: CommandSpec, handler: CommandHandler, params_model: type[BaseModel] | None = None
    ) -> None:
        validator = SchemaValidator(spec.params, where=f"{self.id}.{spec.name}")
        previous = self._commands.get(spec.name) or self._disabled.get(spec.name)
        bound = _BoundCommand(
            spec, validator, handler, previous.result_validator if previous else None, params_model
        )
        if spec.opt_in and spec.name not in self._enabled:
            self._commands.pop(spec.name, None)
            self._disabled[spec.name] = bound
        else:
            self._disabled.pop(spec.name, None)
            self._commands[spec.name] = bound

    def _drop_unsupported(self, unsupported: Mapping[str, Sequence[str]]) -> None:
        for name, params in unsupported.items():
            bound = self._commands.get(name) or self._disabled.get(name)
            where = f"driver {self.driver_name!r}: unsupported_params[{name!r}]"
            if bound is None:
                raise ConfigurationError(f"{where}: the device has no such command")
            if isinstance(params, str):
                raise ConfigurationError(f"{where} must be a list of parameter names")
            removed = set(params)
            spec = bound.spec
            schema = remove_params(spec.params, params, where=where)
            constraints = tuple(kept for c in spec.constraints if (kept := c.without(removed)) is not None)
            escalations = tuple(e for e in spec.escalations if e.param not in removed)
            self._bind_command(
                dataclasses.replace(spec, params=schema, constraints=constraints, escalations=escalations),
                bound.handler,
                bound.params_model,
            )

    def add_capability(self, capability_id: str, version: str = "1.0") -> None:
        """Declare that this device implements a capability (data-driven drivers)."""
        self._capabilities[capability_id] = version

    def add_command(self, spec: CommandSpec, handler: CommandHandler) -> None:
        """Register a command at run time.

        ``handler`` receives the validated, default-filled JSON parameters as a
        dict and returns JSON-compatible data.

        The spec is held to the same rules as a command declared with
        :func:`~labmux.capability.command` (the :class:`CommandSpec` checks
        itself; here its escalations are checked to be reachable), and a
        member the device already has - a capability member, another
        command or a property - is never replaced: a
        :class:`~labmux.errors.ConfigurationError` instead.
        """
        if spec.name in _RESERVED:
            raise ConfigurationError(
                f"device {self.id!r}: {spec.name!r} is a name every device uses for itself; "
                "it cannot be a command",
                hint="labmux.device.RESERVED_NAMES lists the reserved names.",
            )
        if spec.name in self._commands or spec.name in self._disabled or spec.name in self._properties:
            raise ConfigurationError(
                f"device {self.id!r} already has a member named {spec.name!r}; add_command does not "
                "replace one",
                hint="A command declared by a capability or by the driver class keeps its contract "
                "(and its risk). Give the new command another name.",
            )
        for esc in spec.escalations:
            problem = escalation_problem(esc, spec.params)
            if problem:
                raise ConfigurationError(f"device {self.id!r}: command {spec.name!r}: {problem}")
        self._bind_command(spec, handler)
        if spec.result is not None:
            bound = self._commands.get(spec.name) or self._disabled[spec.name]
            try:
                Draft202012Validator.check_schema(spec.result)
            except Exception as exc:
                raise ConfigurationError(
                    f"device {self.id!r}: the result schema of {spec.name!r} is not valid JSON Schema: {exc}"
                ) from exc
            bound.result_validator = Draft202012Validator(spec.result)

    def enable_commands(self, names: Sequence[str], *, source: str = "configuration") -> None:
        """Switch on opt-in commands (see :func:`labmux.capability.command`).

        Only an operator's configuration should call this: an opt-in command
        is one that no site should get by accident.
        """
        for name in names:
            if name in self._commands:
                if not self._commands[name].spec.opt_in:
                    raise ConfigurationError(
                        f"{source}: {self.id}.{name} is always available; only opt-in commands are enabled"
                    )
                continue
            if name not in self._disabled:
                raise ConfigurationError(
                    f"{source}: device {self.id!r} has no opt-in command {name!r}",
                    hint=f"opt-in commands of this device: {', '.join(sorted(self._disabled)) or '(none)'}",
                )
            self._enabled.add(name)
            self._commands[name] = self._disabled.pop(name)

    @property
    def disabled_commands(self) -> Mapping[str, CommandSpec]:
        """Opt-in commands this device has but the lab configuration has not enabled."""
        return MappingProxyType({n: b.spec for n, b in self._disabled.items()})

    def add_property(self, spec: PropertySpec, reader: PropertyReader) -> None:
        """Register a readable property at run time.

        Never replaces a member the device already has.  What ``reader``
        returns is checked against ``spec.schema`` on every read, as the
        value of a property declared with :func:`~labmux.capability.prop` is
        checked against its type: a value that does not fit is a
        :class:`~labmux.errors.DriverError`, not something a caller is shown.
        """
        if spec.name in _RESERVED:
            raise ConfigurationError(
                f"device {self.id!r}: {spec.name!r} is a name every device uses for itself; "
                "it cannot be a property",
                hint="labmux.device.RESERVED_NAMES lists the reserved names.",
            )
        if spec.name in self._commands or spec.name in self._disabled or spec.name in self._properties:
            raise ConfigurationError(
                f"device {self.id!r} already has a member named {spec.name!r}; add_property does not "
                "replace one",
                hint="Give the new property another name.",
            )
        try:
            Draft202012Validator.check_schema(spec.schema)
        except Exception as exc:
            raise ConfigurationError(
                f"device {self.id!r}: the schema of property {spec.name!r} is not valid JSON Schema: {exc}"
            ) from exc
        self._properties[spec.name] = _BoundProperty(spec, self._checked_reader(spec, reader))

    def _checked_reader(self, spec: PropertySpec, reader: PropertyReader) -> PropertyReader:
        validator = Draft202012Validator(spec.schema)

        async def checked() -> Any:
            value = _plain(await reader())
            problems = sorted(validator.iter_errors(value), key=lambda e: list(map(str, e.path)))
            if problems:
                where = ".".join(str(part) for part in problems[0].path) or "value"
                raise DriverError(
                    f"driver {self.driver_name!r} returned {value!r} for {self.id}.{spec.name}, which is "
                    f"not what the property is declared to be: {where}: {problems[0].message}",
                    hint="This is a bug to report to the driver's author; the value was not passed on.",
                )
            return json_safe(value)

        return checked

    def remove_command(self, name: str) -> None:
        """Withdraw a command that this particular instrument cannot offer.

        For :meth:`setup`: a driver whose options say that the unit at hand
        lacks a feature (no heater fitted, a firmware level without a
        command) withdraws the *optional* capability member - or a command of
        its own - so that callers are never offered it.  A member that a
        capability the device claims requires, and a stop command, cannot be
        withdrawn: :class:`~labmux.errors.ConfigurationError`.  (A stop
        command is how its capability's process is ended; withdraw the
        commands it stops instead.)  Only while the device is being built.
        """
        self._check_removable("command", name, self._commands.get(name) or self._disabled.get(name))
        bound = self._commands.get(name) or self._disabled[name]
        if bound.spec.stop:
            raise ConfigurationError(
                f"device {self.id!r}: {name!r} is a stop command and cannot be withdrawn",
                hint="A stop command is never in the way: it only ends what its capability started. "
                "Withdraw the commands it stops if this instrument cannot do them.",
            )
        self._commands.pop(name, None)
        self._disabled.pop(name, None)
        self._enabled.discard(name)

    def remove_property(self, name: str) -> None:
        """Withdraw a property that this particular instrument cannot offer.

        The counterpart of :meth:`remove_command`, with the same rules: only
        an optional capability member or a property of the driver's own, and
        only from :meth:`setup`.
        """
        self._check_removable("property", name, self._properties.get(name))
        del self._properties[name]

    def _check_removable(self, kind: str, name: str, bound: object) -> None:
        if not self._building:
            raise ConfigurationError(
                f"device {self.id!r}: {kind} {name!r} can only be withdrawn while the device is set up",
                hint="Call it from setup(); once a device is built, callers may already rely on its interface.",
            )
        if bound is None:
            known = (
                list(self._commands) + list(self._disabled) if kind == "command" else list(self._properties)
            )
            raise ConfigurationError(
                f"device {self.id!r} has no {kind} {name!r} to withdraw",
                hint=_unknown(f"{kind}s", name, known),
            )
        if name in self._required:
            raise ConfigurationError(
                f"device {self.id!r}: {name!r} is required by capability {self._required[name]!r} "
                "and cannot be withdrawn",
                hint="A device that claims a capability offers all of its required members. If this "
                "instrument cannot, it does not offer the capability: leave it out of the driver's bases.",
            )

    def annotate(self, name: str, note: str) -> None:
        """Add a device-specific sentence to what callers read about a command or property.

        For :meth:`setup`: the description of a capability member is the
        capability's, and says what every instrument does; where this one
        differs - "on this robot a stroke under way cannot be halted" - say
        so here.  The note is appended as a paragraph of its own; the
        capability's wording is never replaced.  A note is printable ASCII,
        at most 500 characters, and at most 1000 characters of notes are
        added to one member.  Only while the device is being built.
        """
        if not self._building:
            raise ConfigurationError(
                f"device {self.id!r}: {name!r} can only be annotated while the device is set up",
                hint="Call annotate() from setup().",
            )
        problem = None
        if not isinstance(note, str) or not note.strip():
            problem = "is empty" if isinstance(note, str) else f"is a {type(note).__name__}, not a str"
        elif not all(" " <= c <= "~" for c in note):
            problem = "contains characters that are not printable ASCII (line breaks included)"
        elif len(note) > _NOTE_MAX:
            problem = f"has {len(note)} characters; at most {_NOTE_MAX} are allowed"
        if problem:
            raise ConfigurationError(f"device {self.id!r}: the note for {name!r} {problem}")
        note = note.strip()
        used = self._annotated.get(name, 0) + len(note)
        if used > _NOTES_MAX:
            raise ConfigurationError(
                f"device {self.id!r}: the notes for {name!r} would exceed {_NOTES_MAX} characters",
                hint="Say it in fewer words; the details belong in the driver's documentation.",
            )
        command = self._commands.get(name) or self._disabled.get(name)
        if command is not None:
            command.spec = dataclasses.replace(
                command.spec, description=f"{command.spec.description}\n\n{note}"
            )
        elif name in self._properties:
            prop = self._properties[name]
            prop.spec = dataclasses.replace(prop.spec, description=f"{prop.spec.description}\n\n{note}")
        else:
            known = [*self._commands, *self._disabled, *self._properties]
            raise ConfigurationError(
                f"device {self.id!r} has no command or property {name!r} to annotate",
                hint=_unknown("members", name, known),
            )
        self._annotated[name] = used

    def apply_overrides(
        self,
        *,
        limits: Mapping[str, Mapping[str, Mapping[str, Any]]] | None = None,
        risks: Mapping[str, Risk | str] | None = None,
        escalations: Mapping[str, Sequence[Escalation]] | None = None,
        source: str = "configuration",
    ) -> list[str]:
        """Tighten this device's interface.

        Overrides only ever make the interface stricter: limits narrow ranges,
        ``risks`` raise risk levels, ``escalations`` add thresholds.  Loosening
        is done in the open, with standing approvals in the safety policy.  A
        limit that is wider than what the device already allows is a
        :class:`~labmux.errors.ConfigurationError` that states both bounds.

        A limit that excludes a parameter's default removes the default: the
        parameter becomes required, and a sentence in :attr:`notes` says why
        ("the limit excludes the default 5: the parameter must be given").

        Returns warnings about settings that were ignored - none any more,
        since every setting that would be ignored is an error; the list is
        kept for callers written against the earlier contract.
        """
        warnings: list[str] = []
        known = {**self._disabled, **self._commands}
        touched = {**(limits or {}), **(risks or {}), **(escalations or {})}
        for name in touched:
            if name not in known:
                raise ConfigurationError(
                    f"{source}: device {self.id!r} has no command {name!r}",
                    hint=_unknown("commands", name, list(known)),
                )
        allows = "the capability allows" if source.startswith("driver") else "the device allows"
        for name, per_param in (limits or {}).items():
            bound = known[name]
            if not source.startswith("driver"):
                alternative = _alternative_limit_problem(bound.spec, set(per_param))
                if alternative is not None:
                    raise ConfigurationError(
                        f"{source}: {self.id}.{name}: {alternative[0]}", hint=alternative[1]
                    )
            before = bound.spec.params.get("properties", {})
            schema, notes = narrow_params(
                bound.spec.params, per_param, where=f"{source}: {self.id}.{name}", allows=allows, strict=True
            )
            warnings += notes
            for param, node in schema.get("properties", {}).items():
                old_node = before.get(param)
                if isinstance(old_node, dict) and "default" in old_node and "default" not in node:
                    default = json.dumps(old_node["default"])
                    self._add_note(
                        f"{name}: the limit on {param} excludes its default {default}: "
                        f"the parameter must be given."
                    )
            bound.spec = dataclasses.replace(bound.spec, params=schema)
            bound.validator = SchemaValidator(schema, where=f"{self.id}.{name}")
        for name, level in (risks or {}).items():
            bound = known[name]
            risk = Risk.parse(level)
            if risk < bound.spec.risk:
                raise ConfigurationError(
                    f"{source}: cannot lower the risk of {self.id}.{name} "
                    f"from {bound.spec.risk.label} to {risk.label}",
                    hint="Risk describes the hazard and can only be raised. To skip the "
                    "confirmation prompt for a command, add a standing approval under "
                    "'safety.allow'.",
                )
            if bound.spec.stop and risk is not bound.spec.risk:
                raise ConfigurationError(
                    f"{source}: {self.id}.{name} is a stop command; its risk cannot be changed",
                    hint="A stop command only brings the instrument toward its safe state and is never held back.",
                )
            bound.spec = dataclasses.replace(bound.spec, risk=risk)
        for name, extra in (escalations or {}).items():
            bound = known[name]
            params = bound.spec.params.get("properties", {})
            if bound.spec.stop and extra:
                raise ConfigurationError(
                    f"{source}: {self.id}.{name} is a stop command; it cannot have escalations"
                )
            for esc in extra:
                if esc.param not in params:
                    raise ConfigurationError(
                        f"{source}: escalation on {self.id}.{name} refers to unknown parameter {esc.param!r}"
                    )
                problem = escalation_problem(esc, bound.spec.params)
                if problem:
                    raise ConfigurationError(
                        f"{source}: {self.id}.{name}: {problem}",
                        hint="Choose a threshold inside the parameter's range, or remove the escalation.",
                    )
            if not source.startswith("driver"):
                # The same rule as for a site's limits on alternatives (above); a driver's or a
                # capability's own escalations get a lint warning instead (labmux.lint).
                alternative = alternative_escalation_problem(bound.spec, extra)
                if alternative is not None:
                    raise ConfigurationError(
                        f"{source}: {self.id}.{name}: {alternative[0]}", hint=alternative[1]
                    )
            bound.spec = dataclasses.replace(bound.spec, escalations=(*bound.spec.escalations, *extra))
        return warnings

    def _add_note(self, sentence: str) -> None:
        """Append a sentence to :attr:`notes`, what callers read about this unit."""
        if sentence not in self.notes:
            self.notes = f"{self.notes}\n{sentence}".strip()

    # ------------------------------------------------------------------
    # the uniform interface

    @property
    def capabilities(self) -> Mapping[str, str]:
        """``{capability id: version}`` implemented by this device."""
        return MappingProxyType(self._capabilities)

    @property
    def commands(self) -> Mapping[str, CommandSpec]:
        return MappingProxyType({n: b.spec for n, b in self._commands.items()})

    @property
    def properties(self) -> Mapping[str, PropertySpec]:
        return MappingProxyType({n: b.spec for n, b in self._properties.items()})

    def command_spec(self, name: str) -> CommandSpec:
        try:
            return self._commands[name].spec
        except KeyError:
            if name in self._disabled:
                raise UnknownCommandError(
                    f"{name!r} is switched off on device {self.id!r}",
                    hint="It is an opt-in command. Only an operator can enable it, in the lab "
                    "configuration; ask them if the task really needs it.",
                ) from None
            hint = _unknown("commands", name, list(self._commands))
            if name in self._properties:
                hint = f"{name!r} is a property of this device: read it instead of executing it"
            raise UnknownCommandError(
                f"device {self.id!r} has no command {value_excerpt(name)}", hint=hint
            ) from None

    def property_spec(self, name: str) -> PropertySpec:
        try:
            return self._properties[name].spec
        except KeyError:
            raise UnknownPropertyError(
                f"device {self.id!r} has no property {value_excerpt(name)}",
                hint=_unknown("properties", name, list(self._properties)),
            ) from None

    def resolve(self, command: str, params: Mapping[str, Any] | None) -> dict[str, Any]:
        """Validate ``params`` for ``command`` and return the final parameters.

        The result is complete: every default is filled in, also those inside
        nested objects and list elements, and it is plain JSON-compatible data
        that belongs to the caller.  It is resolved once, before anyone is
        asked - exactly this object is what the lab shows to an approver,
        writes to the audit log and hands to the handler, which has nothing
        left to add.  A default is held to the device's limits like a value
        the caller gave; only a default of ``null`` - "not set" - is exempt.

        For a command implemented by a method the parameters go through the
        method's parameter model (so a nested model contributes its defaults);
        for a data-driven command the defaults come from its schema.
        """
        spec = self.command_spec(command)
        bound = self._commands[command]
        given = dict(params or {})
        bound.validator.validate(given)
        if bound.params_model is not None:
            try:
                parsed = bound.params_model.model_validate(given)
            except PydanticValidationError as exc:
                raise InvalidParametersError(
                    f"invalid parameters for {self.id}.{command}: {_pydantic_problems(exc)}"
                ) from exc
            # Parameters this instrument does not offer (unsupported_params) are
            # in the model but not in the published schema: not part of a request.
            offered = spec.params.get("properties", {})
            dumped = parsed.model_dump(mode="json")
            resolved = {name: json_safe(value) for name, value in dumped.items() if name in offered}
        else:
            resolved = apply_defaults(spec.params, given)
        # What was filled in is part of the request: a default does not get
        # past a limit that a value given by the caller would not get past.
        # (A parameter left at a default of null is "not set", not a value.)
        final = {name: value for name, value in resolved.items() if name in given or value is not None}
        if final != given:
            bound.validator.validate(final)
        broken = spec.violations(resolved)
        if broken:
            raise InvalidParametersError(
                f"invalid parameters for {self.id}.{command}: {'; '.join(broken)}",
                hint="These parameters are alternatives; see 'constraints' in the command's description.",
                details={
                    "violations": [{"param": None, "rule": "constraint", "message": text} for text in broken],
                    "constraints": [c.to_dict() for c in spec.constraints],
                },
            )
        return resolved

    async def invoke(self, command: str, params: Mapping[str, Any] | None = None) -> Any:
        """Validate and run a command by name.  No approvals, no audit - see the module docs."""
        return await self.run_resolved(command, self.resolve(command, params))

    async def run_resolved(self, command: str, resolved: dict[str, Any]) -> Any:
        """Run a command with parameters that :meth:`resolve` already checked."""
        self._require_connected()
        bound = self._commands[command]
        result = json_safe(await bound.handler(resolved))
        if bound.result_validator is not None:
            problems = sorted(
                bound.result_validator.iter_errors(result), key=lambda e: list(map(str, e.path))
            )
            if problems:
                first = problems[0]
                where = ".".join(str(part) for part in first.path) or "result"
                raise self._bad_result(command, f"{where}: {first.message}")
        return result

    async def read(self, name: str) -> Any:
        """Read one property by name."""
        self.property_spec(name)
        self._require_connected()
        return json_safe(await self._properties[name].reader())

    async def read_all(self, names: Sequence[str] | None = None) -> dict[str, dict[str, Any]]:
        """Read several properties (default: all), tolerating individual failures.

        Returns ``{name: {"value": ..., "unit": ...}}`` or ``{name: {"error": {...}}}``.
        """
        wanted = list(names) if names is not None else sorted(self._properties)
        for name in wanted:
            self.property_spec(name)  # fail fast on unknown names
        out: dict[str, dict[str, Any]] = {}
        for name in wanted:
            spec = self._properties[name].spec
            try:
                entry: dict[str, Any] = {"value": await self.read(name)}
                if spec.unit:
                    entry["unit"] = spec.unit
            except Exception as exc:  # one bad sensor must not hide the others
                entry = {"error": error_to_dict(exc)}
            out[name] = entry
        return out

    def stands_in_for(self) -> dict[str, str] | None:
        """For a simulated device: the driver it stands in for, that driver's maturity, and how.

        ``None`` for a device that is not simulated.  The same for every kind
        of simulation, so that a simulated device never reads as more mature
        than the driver behind it: ``driver`` and ``maturity`` are those of the
        driver the lab configuration names (an approval cites the same
        maturity), and ``by`` says what runs in its place - ``"emulator"``:
        the driver's own code against an emulated instrument; ``"twin"``: a
        generic twin of its capabilities, none of the driver's code;
        ``"driver"``: the driver simulates itself (a simulator driver, or one
        that is ``self_simulating``).
        """
        if not self.simulated:
            return None
        cls = type(self)
        origin: type[Device] | None = getattr(cls, "twin_of", None)
        real = origin or cls
        if origin is not None:
            by = "twin"
        elif self.transport is not None and self.transport.simulated:
            by = "emulator"
        else:
            by = "driver"
        configured: str | None = getattr(self, "_driver_ref", None)
        return {
            "driver": configured or real.driver or f"{real.__module__}:{real.__qualname__}",
            "maturity": real.maturity.value,
            "by": by,
        }

    def descriptor(self) -> DeviceDescriptor:
        """The complete, self-describing interface of this device."""
        cls = type(self)
        return DeviceDescriptor(
            id=self.id,
            name=self.name,
            driver=self.driver_name,
            declared_driver=cls.driver if cls.driver and cls.driver != self.driver_name else "",
            vendor=cls.vendor,
            model=cls.model,
            maturity=cls.maturity,
            simulated=self.simulated,
            description=self.description,
            capabilities=dict(self._capabilities),
            commands=dict(self.commands),
            properties=dict(self.properties),
            notes=self.notes,
            stands_in_for=self.stands_in_for(),
            connect_effects=cls.connect_effects.strip(),
        )

    # ------------------------------------------------------------------
    # lifecycle

    def _require_connected(self) -> None:
        if self.state is DeviceState.DISCONNECTED:
            raise DeviceNotConnectedError(
                f"device {self.id!r} is not connected",
                hint="An operator must check power and cabling, then connect it: restart labmux, which "
                "connects every device as it starts (from Python: Device.connect, or Lab.connect_device "
                "under a lab).",
            )

    async def connect(self) -> None:
        """Open the transport and initialise the instrument.  Idempotent.

        The transport is opened only if this device does not hold it already,
        and released again if connecting fails: a device takes at most one
        reference to a transport that several devices may share, and gives
        back only what it took.
        """
        if self.state in (DeviceState.IDLE, DeviceState.BUSY):
            return
        try:
            if self.transport is not None and not self._holds_transport:
                await self.transport.open()
                self._holds_transport = True
            initialised = False
            try:
                await self.on_connect()
                initialised = True
                try:
                    self.identity = dict(await self.identify())
                except Exception as exc:
                    if isinstance(exc, LabmuxError):
                        raise
                    raise CommunicationError(
                        f"identify() of driver {self.driver_name!r} failed for device {self.id!r}: "
                        f"{type(exc).__name__}: {exc}",
                        hint="What the instrument said about itself could not be read, so it was not "
                        "checked against the configuration and the device is out of service. If the "
                        "instrument answers normally otherwise, this is a defect to report to the "
                        "driver's author.",
                    ) from exc
                self.check_identity(self.identity)
            except BaseException:
                try:
                    if initialised:
                        await self._undo_connect()
                finally:  # also when the undo is interrupted in its turn (a second cancel)
                    await self._release_transport()
                raise
        except LabmuxError as exc:
            self.state = DeviceState.ERROR
            self.last_error = exc.to_dict()
            raise
        except Exception as exc:
            self.state = DeviceState.ERROR
            self.last_error = error_to_dict(exc)
            raise CommunicationError(
                f"could not connect to device {self.id!r}: {type(exc).__name__}: {exc}"
            ) from exc
        self.state = DeviceState.IDLE
        self.last_error = None

    async def _undo_connect(self) -> None:
        """``on_disconnect()`` after an ``on_connect()`` that ran, for a connection that then failed.

        A driver that holds a connection of its own (a bridge to a vendor
        SDK) opens it in ``on_connect``; without this it would stay open in
        the error state.  Bounded by :attr:`stop_timeout_s`; its own failure
        is logged, never raised - the reason the connection failed is the
        one to report.
        """
        try:
            async with asyncio.timeout(self.stop_timeout_s):
                await self.on_disconnect()
        except Exception as exc:
            log.warning(
                "device %r: on_disconnect() after a failed connection did not complete: %s: %s",
                self.id,
                type(exc).__name__,
                exc,
            )

    def check_identity(self, identity: Mapping[str, Any]) -> None:
        """Refuse to work with an instrument other than the one configured.

        Compares ``identity`` - what the instrument reported about itself -
        with :attr:`expect_identity` and raises
        :class:`~labmux.errors.IdentityMismatchError` if they differ.  The
        lab calls it after :meth:`on_connect` with what :meth:`identify`
        returned; a driver whose ``on_connect`` moves or initialises the
        instrument reads the identity first and calls it itself, before it
        acts.  Nothing is checked for a simulated device or when the
        configuration expects nothing.
        """
        if self.simulated or not self.expect_identity:
            return
        identity = dict(identity)
        wrong = {
            key: {"expected": expected, "reported": identity.get(key)}
            for key, expected in self.expect_identity.items()
            if identity.get(key) is None or not fnmatch.fnmatchcase(str(identity[key]), str(expected))
        }
        if wrong:
            listing = "; ".join(
                f"{key} is {item['reported']!r}, expected {item['expected']!r}" for key, item in wrong.items()
            )
            raise IdentityMismatchError(
                f"device {self.id!r} is not the instrument the configuration expects: {listing}",
                hint="Another instrument may be connected where this one should be (a re-plugged "
                "adapter, two units swapped). An operator must check the cabling or correct "
                "the configuration; nothing will be sent to this device until then.",
                details={"mismatch": wrong, "reported": identity},
            )

    def _check_identity(self) -> None:
        """Private alias: :meth:`check_identity` with :attr:`identity`."""
        self.check_identity(self.identity)

    async def disconnect(self) -> None:
        """Close the connection.  Never raises, and never hangs: shutdown must always complete.

        The transport is released only if this device holds it (see
        :meth:`connect`): a device whose connection failed has nothing to
        give back, and must not close a shared transport under its neighbours.
        :meth:`on_disconnect` and the release of the transport are each given
        :attr:`stop_timeout_s`; one that takes longer is given up (logged, and
        kept in ``last_error``) and the device counts as disconnected.
        """
        if self.state is DeviceState.DISCONNECTED:
            await self._bounded(self._release_transport, "releasing the transport")
            return
        await self._bounded(self.on_disconnect, "on_disconnect()")
        await self._bounded(self._release_transport, "releasing the transport")
        self.state = DeviceState.DISCONNECTED

    async def _bounded(self, step: Callable[[], Awaitable[None]], what: str) -> None:
        """One step of :meth:`disconnect`: at most :attr:`stop_timeout_s`; its failure is kept, not raised."""
        try:
            async with asyncio.timeout(self.stop_timeout_s):
                await step()
        except TimeoutError:
            log.error(
                "device %r: %s did not complete within %g s; given up", self.id, what, self.stop_timeout_s
            )
            self.last_error = CommunicationError(
                f"device {self.id!r}: {what} did not complete within {self.stop_timeout_s:g} s while "
                "disconnecting; it was given up",
                hint="The connection to the instrument may still be open. Check the instrument and its "
                "connection before it is used again.",
            ).to_dict()
        except Exception as exc:
            self.last_error = error_to_dict(exc)

    async def _release_transport(self) -> None:
        """Give back the reference to the transport, if this device holds one."""
        if self.transport is not None and self._holds_transport:
            self._holds_transport = False
            await self.transport.close()

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.id!r} ({self.state.value})>"


def _declaration_problem(cls: type[Device]) -> tuple[str, str] | None:
    """What is wrong with the hand-written class-level declarations of a driver, as ``(message, hint)``."""
    # Read through Any: the point is to catch values that contradict the declared types.
    c: Any = cls

    def mapping_of(value: Any, inner: Callable[[Any], bool]) -> bool:
        return isinstance(value, Mapping) and all(isinstance(k, str) and inner(v) for k, v in value.items())

    def names(value: Any) -> bool:
        return isinstance(value, (list, tuple)) and all(isinstance(v, str) and v for v in value)

    def risk(value: Any) -> bool:
        try:
            Risk.parse(value)
        except ConfigurationError:
            return False
        return True

    def escalations(value: Any) -> bool:
        return isinstance(value, (list, tuple)) and all(isinstance(e, Escalation) for e in value)

    for attr in ("driver", "vendor", "model"):
        if not isinstance(getattr(c, attr), str):
            return f"{attr} must be a str, not {getattr(c, attr)!r}", f'{attr} = "..."'
    if not isinstance(c.maturity, Maturity):
        return (
            f"maturity must be a labmux.Maturity, not {c.maturity!r}",
            "from labmux import Maturity; maturity = Maturity.EXPERIMENTAL (or COMMUNITY, VERIFIED)",
        )
    if c.transport_kind not in (None, "stream", "http"):
        return (
            f"transport_kind must be 'stream', 'http' or None, not {c.transport_kind!r}",
            'transport_kind = "stream" for serial, TCP and VISA instruments; to accept only some '
            'types of transport, add transport_types = ("serial",).',
        )
    if not isinstance(c.transport_types, tuple) or not names(c.transport_types):
        return f"transport_types must be a tuple of transport type names, not {c.transport_types!r}", (
            'transport_types = ("serial", "tcp")'
        )
    if c.transport_types and c.transport_kind is None:
        return "transport_types is set, but transport_kind is None (the driver uses no transport)", (
            'Set transport_kind = "stream" (or "http"), or remove transport_types.'
        )
    if not mapping_of(c.limits, lambda per: mapping_of(per, lambda lim: isinstance(lim, Mapping))):
        return f"limits must map command names to {{parameter: {{min, max, allowed}}}}, not {c.limits!r}", (
            'limits = {"set_temperature": {"temperature_c": {"max": 120}}}'
        )
    if not mapping_of(c.risks, risk):
        return f"risks must map command names to risk levels, not {c.risks!r}", (
            'risks = {"start_shaking": Risk.HIGH}'
        )
    if not mapping_of(c.escalations, escalations):
        return f"escalations must map command names to lists of Escalation, not {c.escalations!r}", (
            'escalations = {"set_temperature": [Escalation("temperature_c", Risk.HIGH, above=60)]}'
        )
    if not mapping_of(c.unsupported_params, names):
        return (
            f"unsupported_params must map command names to lists of parameter names, "
            f"not {c.unsupported_params!r}",
            'unsupported_params = {"set_temperature": ["ramp_rate_c_min"]}',
        )
    if not (isinstance(c.Options, type) and issubclass(c.Options, BaseModel)):
        return f"Options must be a pydantic model class, not {c.Options!r}", (
            "class MyOptions(pydantic.BaseModel): ...; Options = MyOptions (a dataclass will not do)"
        )
    if not isinstance(c.self_simulating, bool):
        return f"self_simulating must be True or False, not {c.self_simulating!r}", "self_simulating = True"
    effects = c.connect_effects
    if not isinstance(effects, str) or (effects and not effects.strip()):
        what = "is blank" if isinstance(effects, str) else f"must be a str, not {type(effects).__name__}"
    elif not effects.isprintable():
        what = "contains characters that are not printable (line breaks included)"
    elif len(effects) > _CONNECT_EFFECTS_MAX:
        what = f"has {len(effects)} characters; at most {_CONNECT_EFFECTS_MAX} are allowed"
    else:
        what = ""
    if what:
        return f"connect_effects {what}", (
            'connect_effects = "initialises the robot: homes all axes" - one sentence on what '
            "on_connect does to the instrument, or leave it out if it only opens the connection"
        )
    # transport_defaults is checked by labmux.config, which is where it is used.
    return None


def _registered_names(transport: BaseTransport) -> set[str]:
    """The names the class of ``transport`` is registered under in the plugin registry (none loaded)."""
    from labmux.registry import registry  # here: labmux.registry is imported after this module

    cls = type(transport)
    path = f"{cls.__module__}:{cls.__qualname__}"
    return {p.name for p in registry.plugins("transports") if p._object is cls or p.target == path}


def _alternative_limit_problem(spec: CommandSpec, limited: set[str]) -> tuple[str, str] | None:
    """Why a site's limits on ``spec`` would not bound what they read as bounding, as ``(message, hint)``.

    Some parameters are alternatives (:class:`~labmux.model.Constraint`): a
    centrifuge run is given by force *or* by speed, a pump run by volume *or*
    by time *or* by neither (until stopped).  A limit on one of them reads as
    a bound on the run - a rotor's rated speed, a vessel's volume - but a
    request that uses another alternative is not held to it.  So a limit on
    a member of an ``exactly_one_of`` / ``at_most_one_of`` constraint needs
    a limit on every other member the device offers; for ``at_most_one_of``
    also the form that gives none of them must be impossible (a member is
    required, or has a default).  ``at_least_one_of`` members are separate
    settings that may be given together, each held to its own limit.
    """
    offered: Mapping[str, Any] = spec.params.get("properties", {})
    required = set(spec.params.get("required", ()))
    for constraint in spec.constraints:
        if constraint.kind == "at_least_one_of":
            continue
        members = [p for p in constraint.params if p in offered]
        hit = [p for p in members if p in limited]
        if not hit:
            continue
        free = [p for p in members if p not in limited]
        open_ended = constraint.kind == "at_most_one_of" and not any(
            p in required or (isinstance(offered[p], dict) and offered[p].get("default") is not None)
            for p in members
        )
        if not free and not open_ended:
            continue
        ways = [f"given as {p}" for p in free] + (
            ["given as none of them (it then runs until stopped)"] if open_ended else []
        )
        message = (
            f"a limit on {' and '.join(hit)} does not bound a request {' or '.join(ways)}: "
            f"{', '.join(constraint.params)} are alternatives ({constraint.kind})"
        )
        if free and not open_ended:
            hint = f"Add a limit on {' and '.join(free)} as well, one that means the same for this unit."
        else:
            hint = (
                "Remove the limit. To keep such runs in check, limit the other parameters of the command "
                f"(the rate), and raise its risk (risks: {{{spec.name}: high}}) so that a person approves each run."
            )
        return message, hint
    return None


def is_simulation_class(cls: type[Device]) -> bool:
    """Whether ``cls`` is a simulator: derived from :class:`labmux.sim.SimDevice`, with no transport.

    Only such a class may declare ``maturity = SIMULATED``, and only its
    devices are simulated without being told so (:class:`Device` with
    ``simulated=None``).  A driver that talks to a transport is simulated only
    when labmux builds it on a simulated transport.  Shared with
    :mod:`labmux.config` and :mod:`labmux.testing`; not in ``__all__``, so not
    part of the stable API.
    """
    if cls.transport_kind is not None:
        return False
    import importlib

    base = importlib.import_module("labmux.sim.base")  # imports this module: not at the top
    sim_device: type | None = getattr(base, "SimDevice", None)
    if sim_device is None:  # labmux.sim.base is defining SimDevice itself right now
        return cls.__module__ == "labmux.sim.base" and cls.__qualname__ == "SimDevice"
    return issubclass(cls, sim_device)


def _check_declarations(cls: type[Device]) -> None:
    problem = _declaration_problem(cls)
    if problem is not None:
        message, example = problem
        raise ConfigurationError(
            f"driver class {cls.__qualname__}: {message}", hint=f"Write it as: {example}"
        )


#: Names that capabilities and drivers may not use for commands or properties:
#: every public attribute of :class:`Device`, because a capability member *is*
#: a method of the device class.  New public API on ``Device`` takes a name from
#: this set, so it grows only with a minor version and is listed in the changelog.
RESERVED_NAMES: frozenset[str] = frozenset(
    name for name in dir(Device) if not name.startswith("_")
) | frozenset(
    {
        "id",
        "name",
        "notes",
        "transport",
        "state",
        "last_error",
        "identity",
        "simulated",
        "options",
    }
)
#: Private alias of :data:`RESERVED_NAMES`, kept for code written before it was public.
_RESERVED = RESERVED_NAMES
#: Attributes of :class:`Device` that the lab reads to decide whether and what a
#: device may run, and that a driver class must therefore not define itself.
_LAB_BOOKKEEPING = frozenset(
    {"state", "_state", "commands", "properties", "capabilities", "disabled_commands", "descriptor"}
)
