"""Capabilities: the standard, vendor-neutral interfaces that devices implement.

A capability is a small set of commands and properties that means the same
thing on every instrument that offers it - ``temperature_control`` is the same
three commands whether the hardware is a heat block, a water bath or an
incubator.  A driver says what its instrument can do by inheriting from
capability classes and implementing their methods::

    class MyHeater(Device, TemperatureControl):
        async def set_temperature(self, temperature_c, ramp_rate_c_min=None):
            await self.transport.ask(f"SETT {temperature_c:.1f}")

Defining a new capability is just as direct: an ordinary class whose ``async``
methods are marked with :func:`command` or :func:`prop`.  The method signature
*is* the contract - type hints become the JSON Schema that callers are shown and
that every call is validated against, and the docstring becomes the description
that a language model reads::

    class Shaking(Capability):
        '''Orbital shaking of a plate or vessel.'''

        capability_id = "shaking"

        @command(risk=Risk.MODERATE)
        async def start_shaking(self, speed_rpm: Annotated[float, Q("rpm", ge=0, le=3000)]) -> None:
            '''Start shaking at the given speed and keep going until stopped.'''

Mistakes are reported where the class is written: a capability whose
member has a reserved name (:data:`labmux.device.RESERVED_NAMES`), no
docstring, a type hint that cannot be resolved yet, or a default outside its
own range raises :class:`~labmux.errors.ConfigurationError` when the class
statement runs - so define the types a signature uses above the class.

Binding by name
---------------

A driver implements a capability member by defining a method *of that
name*; there is no marker.  What follows from that, checked when the driver
class is defined:

* a driver method that has the name of a member of one of its capabilities
  *is* that member.  If its signature does not match - a helper method that
  happens to be called ``prime`` - the class is refused with a
  :class:`~labmux.errors.ConfigurationError` that names the method and the
  member;
* two capabilities that declare the same member name cannot be offered by
  one device (one method cannot fulfil two contracts): refused, naming both
  capabilities.  A capability cannot redeclare a member of one it extends.
  The standard library has no such pair (``labmux.lint.lint_library``
  checks it).

For capability authors this means: adding a member - even an optional one -
can collide with a method a driver already has, so it is a new *minor*
version (``capability_version``), announced in the changelog; and member
names should be specific enough that a driver's helper methods will not
have them (``prime_dosing_line``, not ``prime``; never a name from
:data:`~labmux.device.RESERVED_NAMES`).

Results with more than the capability declares
----------------------------------------------

A result type declared with :data:`result_type` guarantees its fields and
*allows more*: a driver may return fields of its own next to them (a serial
number of the measurement, a raw reading), and they reach the caller
unchanged.  To type such a method for ``mypy --strict``, declare the
driver's result as a ``TypedDict`` that extends the capability's::

    @result_type
    class Ph200Reading(PhReading):      # PhReading: the capability's result type
        electrode_mv: float

    class AcmePh200(Device, PhMeasurement):
        async def measure_ph(self) -> Ph200Reading:   # PhReading would do as well
            ...

What callers are shown (``describe_device``) is the capability's result
schema, whatever the method's annotation says: the extra fields are not
described there.  (Publishing the driver's own schema would mean building the
member's result schema from the implementing method's return annotation
when it extends the declared type, and checking it against the
capability's; that is not done in this version.)
"""

from __future__ import annotations

import functools
import inspect
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar, TypeVar, get_type_hints, overload

from jsonschema import Draft202012Validator
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PydanticSchemaGenerationError,
    TypeAdapter,
    create_model,
    with_config,
)

from labmux.errors import ConfigurationError, NotSupportedError
from labmux.model import (
    CapabilitySpec,
    CommandSpec,
    Constraint,
    Escalation,
    PropertySpec,
    Risk,
    classification_problem,
    escalation_problem,
)
from labmux.schema import annotate_tree, annotate_units, clean_schema, empty_params_schema, schema_unit
from labmux.units import DIMENSIONLESS

__all__ = [
    "Capability",
    "ClassInterface",
    "CommandBinding",
    "PropertyBinding",
    "Q",
    "capability_spec",
    "class_interface",
    "command",
    "is_capability_definition",
    "param_type",
    "prop",
    "result_type",
]

_COMMAND_ATTR = "__labmux_command__"
_PROPERTY_ATTR = "__labmux_property__"
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")

_AsyncFn = TypeVar("_AsyncFn", bound=Callable[..., Awaitable[Any]])


def Q(  # noqa: N802 - reads like a type in annotations
    unit: str | None = None,
    *,
    ge: float | None = None,
    le: float | None = None,
    gt: float | None = None,
    lt: float | None = None,
    min_items: int | None = None,
    max_items: int | None = None,
    description: str | None = None,
    examples: list[Any] | None = None,
) -> Any:
    """Describe a quantity: its unit, its allowed range and what it means.

    Use it inside ``Annotated``::

        temperature_c: Annotated[float, Q("degC", ge=-20, le=150, description="Target temperature")]

    Pass ``Q("1", ...)`` (or :data:`labmux.units.DIMENSIONLESS`) for numbers
    without a unit such as counts and ratios.  When ``unit`` is omitted it is
    inferred from the parameter name's suffix (``_c``, ``_rpm``, ``_ul`` ...).

    For a list, describe the element and the list separately - the range
    belongs to the element, the length to the list::

        wavelengths_nm: Annotated[list[Annotated[float, Q(ge=200, le=1000)]], Q("nm", min_items=1, max_items=8)]

    ``Q`` returns a pydantic ``Field``; use ``pydantic.Field`` directly for
    anything it does not cover (string patterns, lengths).
    """
    extra: dict[str, Any] | None = {"x-unit": unit} if unit else None
    return Field(
        ge=ge,
        le=le,
        gt=gt,
        lt=lt,
        min_length=min_items,
        max_length=max_items,
        description=description,
        examples=examples,
        json_schema_extra=extra,
    )


#: Class decorator for a ``TypedDict`` used as a structured *parameter* (a
#: profile stage, a sample): exactly the declared fields are accepted, so a
#: misspelt field is an error instead of being silently dropped.
param_type = with_config(ConfigDict(extra="forbid"))

#: Class decorator for a ``TypedDict`` returned as a command's *result* or a
#: property's value: the declared fields are guaranteed and checked, and a
#: driver may add fields of its own next to them.
result_type = with_config(ConfigDict(extra="allow"))

# pydantic leaves a range it cannot apply in the schema under the keyword's own name.
_BOUNDS = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "ge", "le", "gt", "lt")


def _misplaced_bounds(node: Any, path: str) -> str | None:
    """Path of a list or object that carries a numeric range (it belongs on the element)."""
    if not isinstance(node, dict):
        return None
    if node.get("type") in ("array", "object") and any(key in node for key in _BOUNDS):
        return path
    for name, sub in (node.get("properties") or {}).items():
        found = _misplaced_bounds(sub, f"{path}.{name}" if path else name)
        if found:
            return found
    for key in ("items", "additionalProperties"):
        found = _misplaced_bounds(node.get(key), f"{path}[]")
        if found:
            return found
    for key in ("anyOf", "oneOf"):
        for branch in node.get(key, ()):
            found = _misplaced_bounds(branch, path)
            if found:
                return found
    return None


@dataclass(frozen=True)
class _CommandMeta:
    risk: Risk
    long_running: bool
    cancellable: bool
    idempotent: bool
    allowed_while_busy: bool
    escalations: tuple[Escalation, ...]
    timeout_s: float | None
    optional: bool
    always_confirm: bool
    checks: tuple[str, ...]
    stop: bool
    constraints: tuple[Constraint, ...]
    opt_in: bool


@dataclass(frozen=True)
class _PropertyMeta:
    unit: str | None
    optional: bool


def command(
    *,
    risk: Risk,
    long_running: bool = False,
    cancellable: bool | None = None,
    idempotent: bool = False,
    allowed_while_busy: bool = False,
    escalations: Sequence[Escalation] = (),
    timeout_s: float | None = None,
    optional: bool = False,
    always_confirm: bool = False,
    checks: Sequence[str] = (),
    stop: bool = False,
    constraints: Sequence[Constraint] = (),
    opt_in: bool = False,
) -> Callable[[_AsyncFn], _AsyncFn]:
    """Mark an ``async`` method as a command.

    ``risk`` is mandatory on purpose: deciding how much harm a wrong call could
    do is the most important thing a capability or driver author writes down.

    :param risk: worst plausible outcome of a mistaken call; see :class:`Risk`.
    :param long_running: may outlast a normal request (callers get a job handle).
    :param cancellable: the command may be interrupted while it runs.  Cancelling
        its job then interrupts it, and the lab calls the driver's ``stop()``
        before it lets go of the device.  A command that is not cancellable is
        interrupted only by a stop (``stop_device``, the emergency stop).
        Defaults to ``long_running``.  The interruption arrives as
        ``asyncio.CancelledError``: tidy up if need be and let it pass.  A
        handler that swallows it, or fails while tidying up, changes nothing:
        its command counts as interrupted, and the device is stopped.
    :param idempotent: repeating the call with the same parameters changes nothing more.
    :param allowed_while_busy: may run while another action is in progress on the device.
    :param escalations: parameter thresholds that raise the risk.
    :param timeout_s: hard upper bound on execution time.
    :param optional: in a capability, devices may leave this command unimplemented.
    :param always_confirm: ask a human every time; standing approvals never cover
        it.  For commands that open containment or defeat a guard.  Not
        allowed with ``risk=Risk.SAFE``: nobody is asked about a reading.
    :param checks: what the approver should verify in person because software
        cannot ("Rotor loaded symmetrically"); shown with every approval
        request.  Not allowed with ``risk=Risk.SAFE``, for the same reason.
    :param stop: this is a *stop command*: it only brings the instrument toward
        its safe state (stop shaking, heater off, output disabled).  Stop
        commands are never held back by approvals, deny rules, rate limits,
        interlocks or the emergency-stop latch, and may run while the device
        is busy.  They must be declared ``risk=Risk.LOW`` and take no
        parameters at all (a "stop" that takes a value is a setpoint
        command); they cannot be ``always_confirm`` or ``opt_in`` or have
        escalations; they are idempotent by definition.  Anything else is a
        :class:`~labmux.errors.ConfigurationError`.  A stop command ends the
        timed job it stops: under a lab, a running command of the same
        capability is ended as cancelled (code ``"stopped"``) when the stop
        command succeeds, and the device is not stopped again for it (see
        :attr:`labmux.model.CommandSpec.stop`).
    :param constraints: rules tying optional parameters together, e.g.
        ``[ExactlyOneOf("rcf_xg", "speed_rpm")]``; see :class:`labmux.model.Constraint`.
    :param opt_in: the command is switched off unless the lab configuration
        enables it for a device (``enable: [name]``).  For operations nobody
        should get by accident: raw passthrough, calibration writes, service modes.
    """
    if isinstance(checks, str):
        raise TypeError("checks must be a sequence of strings, not a single string")
    parsed = Risk.parse(risk)
    # Checked here for what is known already, so that the mistake surfaces
    # where it was written; again, with the parameters, when the spec is built.
    problem = classification_problem(
        risk=parsed,
        stop=stop,
        always_confirm=always_confirm,
        opt_in=opt_in,
        escalations=bool(escalations),
        checks=bool(checks),
        params=None,
    )
    if problem is not None:
        raise ConfigurationError(f"@command: {problem[0]}", hint=problem[1])
    if stop:
        idempotent = True
        allowed_while_busy = True
    meta = _CommandMeta(
        risk=parsed,
        long_running=long_running,
        cancellable=long_running if cancellable is None else cancellable,
        idempotent=idempotent,
        allowed_while_busy=allowed_while_busy,
        escalations=tuple(escalations),
        timeout_s=timeout_s,
        optional=optional,
        always_confirm=always_confirm,
        checks=tuple(checks),
        stop=stop,
        constraints=tuple(constraints),
        opt_in=opt_in,
    )

    def decorate(fn: _AsyncFn) -> _AsyncFn:
        target: Any = fn
        if not inspect.iscoroutinefunction(target):
            raise TypeError(f"@command must decorate an 'async def' method, got {fn!r}")
        setattr(target, _COMMAND_ATTR, meta)
        return fn

    return decorate


@overload
def prop(fn: _AsyncFn, /) -> _AsyncFn: ...
@overload
def prop(*, unit: str | None = None, optional: bool = False) -> Callable[[_AsyncFn], _AsyncFn]: ...


def prop(
    fn: _AsyncFn | None = None,
    /,
    *,
    unit: str | None = None,
    optional: bool = False,
) -> _AsyncFn | Callable[[_AsyncFn], _AsyncFn]:
    """Mark a parameterless ``async`` method as a readable property.

    Reading a property must have no side effects on the instrument or the
    sample; anything that moves, measures or consumes is a :func:`command`.
    Usable bare (``@prop``) or with arguments (``@prop(unit="degC")``).
    """
    meta = _PropertyMeta(unit=unit, optional=optional)

    def decorate(target: _AsyncFn) -> _AsyncFn:
        method: Any = target
        if not inspect.iscoroutinefunction(method):
            raise TypeError(f"@prop must decorate an 'async def' method, got {target!r}")
        params = [p for p in inspect.signature(method).parameters.values() if p.name != "self"]
        if params:
            raise TypeError(
                f"@prop method {method.__qualname__} must take no parameters; "
                "use @command(risk=Risk.SAFE) for parameterised reads"
            )
        setattr(method, _PROPERTY_ATTR, meta)
        return target

    return decorate if fn is None else decorate(fn)


class Capability:
    """Base class of every capability definition.

    A subclass that sets ``capability_id`` in its own body *defines* a
    capability; subclasses of that class (simulators, drivers) *implement* it.
    """

    #: Globally unique snake_case identifier.  Third-party capabilities should
    #: use a prefix they own, e.g. ``acme_plasma_etching``.
    capability_id: ClassVar[str]
    #: ``major.minor``.  Bump the minor for additions, the major for breaks.
    capability_version: ClassVar[str] = "1.0"
    #: Human-readable name; defaults to the class name split into words.
    capability_title: ClassVar[str] = ""

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if "capability_id" not in vars(cls):
            return
        cap_id = cls.capability_id
        if not isinstance(cap_id, str) or not _NAME_RE.match(cap_id):
            raise ConfigurationError(f"{cls.__qualname__}: capability_id must be snake_case, got {cap_id!r}")
        if not re.fullmatch(r"\d+\.\d+", str(cls.capability_version)):
            raise ConfigurationError(
                f"{cls.__qualname__}: capability_version must look like '1.0', got {cls.capability_version!r}"
            )
        # Replace each declaration with a stub that fails loudly, so calling an
        # operation a device did not implement can never silently do nothing.
        for name, fn in list(vars(cls).items()):
            if inspect.isfunction(fn) and (hasattr(fn, _COMMAND_ATTR) or hasattr(fn, _PROPERTY_ATTR)):
                setattr(cls, name, _make_stub(cap_id, fn))
        _check_definition(cls)


def _check_definition(cls: type) -> None:
    """Everything about a capability definition that can be checked where it is written.

    Member names that a device needs for itself, a member that a capability
    it extends declares already, and then the whole specification - names,
    docstrings, type hints, ranges and defaults - is built once, so that a
    mistake is reported when the class is defined, not when the first driver
    is instantiated.
    """
    from labmux.device import RESERVED_NAMES  # labmux.device imports this module

    cap_id: str = vars(cls)["capability_id"]
    names = [name for name, _ in _decorated(cls)]
    clash = sorted(set(names) & RESERVED_NAMES)
    if clash:
        raise ConfigurationError(
            f"capability {cap_id!r}: {', '.join(clash)} "
            f"{'is a name' if len(clash) == 1 else 'are names'} that every device uses for itself "
            "(attributes of labmux.Device) and cannot be a command or property",
            hint="Choose more specific names (pump_state instead of state, stop_pumping instead of "
            "stop); labmux.device.RESERVED_NAMES lists them all.",
        )
    for base in cls.__mro__[1:]:
        if not is_capability_definition(base):
            continue
        again = sorted(set(names) & {name for name, _ in _decorated(base)})
        if again:
            raise ConfigurationError(
                f"capability {cap_id!r} declares {', '.join(again)}, which capability "
                f"{vars(base)['capability_id']!r} that it extends declares already",
                hint="A capability cannot redefine a member of one it builds on: a device offering "
                "both would have two contracts for one name. Give the member another name.",
            )
    capability_spec(cls)


def _make_stub(cap_id: str, declaration: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(declaration)
    async def stub(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise NotSupportedError(
            f"{type(self).__name__} does not implement {cap_id}.{declaration.__name__}",
        )

    stub.__labmux_stub__ = True  # type: ignore[attr-defined]
    return stub


def is_capability_definition(klass: type) -> bool:
    """``True`` for classes that define (rather than implement) a capability."""
    return (
        isinstance(klass, type)
        and issubclass(klass, Capability)
        and klass is not Capability
        and "capability_id" in vars(klass)
    )


# --------------------------------------------------------------------------
# bindings: a spec plus what is needed to call the Python method behind it


@dataclass(frozen=True)
class CommandBinding:
    """A command of a device class: its specification and the method that carries it out."""

    spec: CommandSpec
    #: Name of the method on the device class.
    attr: str
    #: Converts validated JSON parameters into the Python values the method expects.
    params_model: type[BaseModel]
    #: Serialises the method's return value to JSON-compatible data.
    result_adapter: TypeAdapter[Any] | None
    optional: bool = False


@dataclass(frozen=True)
class PropertyBinding:
    """A property of a device class: its specification and the method that reads it."""

    spec: PropertySpec
    attr: str
    adapter: TypeAdapter[Any] | None
    optional: bool = False


@dataclass(frozen=True)
class ClassInterface:
    """Everything a device class offers, discovered by introspection."""

    capabilities: dict[str, CapabilitySpec]
    commands: dict[str, CommandBinding]
    properties: dict[str, PropertyBinding]


def _declaration(fn: Callable[..., Any]) -> Callable[..., Any]:
    """The author's function behind a capability stub (or ``fn`` itself)."""
    unwrapped: Callable[..., Any] = inspect.unwrap(fn)
    return unwrapped


def _description(fn: Callable[..., Any], owner: str) -> str:
    doc = inspect.getdoc(fn)
    if not doc or not doc.strip():
        raise ConfigurationError(
            f"{owner}.{fn.__name__} has no docstring",
            hint="The docstring is the only documentation a caller (or a model) sees; write one.",
        )
    return doc.strip()


def _check_name(name: str, owner: str) -> None:
    if not _NAME_RE.match(name):
        raise ConfigurationError(
            f"{owner}.{name}: command and property names must be snake_case "
            "(lowercase letters, digits, underscores; at most 48 characters)"
        )


def _hints(fn: Callable[..., Any], owner: str) -> dict[str, Any]:
    try:
        return get_type_hints(fn, include_extras=True)
    except Exception as exc:
        raise ConfigurationError(
            f"{owner}.{fn.__name__}: cannot resolve type hints: {exc}",
            hint="Types used in a signature must be importable at module level.",
        ) from exc


def _check_defaults(params_schema: dict[str, Any], where: str) -> None:
    """Refuse a default that its own parameter does not accept (``speed_rpm: Q(ge=100) = 0``).

    Such a default would reach the instrument whenever a caller leaves the
    parameter out - a value the published range says is impossible.
    """
    for pname, node in (params_schema.get("properties") or {}).items():
        if not isinstance(node, dict) or "default" not in node:
            continue
        errors = list(Draft202012Validator(node).iter_errors(node["default"]))
        if errors:
            raise ConfigurationError(
                f"{where}: the default {node['default']!r} of parameter {pname!r} is not a value the "
                f"parameter accepts: {errors[0].message}",
                hint="Give a default inside the declared range (or type), or make the parameter "
                "required; a value left out must be as valid as one given.",
            )


def _build_command(
    fn: Callable[..., Any], meta: _CommandMeta, capability: str | None, owner: str
) -> CommandBinding:
    name = fn.__name__
    _check_name(name, owner)
    hints = _hints(fn, owner)
    fields: dict[str, Any] = {}
    for pname, param in inspect.signature(fn).parameters.items():
        if pname == "self":
            continue
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD, param.POSITIONAL_ONLY):
            raise ConfigurationError(f"{owner}.{name}: parameter {pname!r} must be a plain named parameter")
        if pname not in hints:
            raise ConfigurationError(f"{owner}.{name}: parameter {pname!r} needs a type hint")
        default = ... if param.default is param.empty else param.default
        fields[pname] = (hints[pname], default)

    try:
        params_model = create_model(
            f"{name}_params",
            __config__=ConfigDict(extra="forbid", arbitrary_types_allowed=False),
            **fields,
        )
        if fields:
            params_schema = clean_schema(params_model.model_json_schema())
            params_schema.setdefault("properties", {})
            params_schema.setdefault("required", [])
            params_schema["additionalProperties"] = False
            params_schema.pop("description", None)
            annotate_tree(params_schema)
            misplaced = _misplaced_bounds(params_schema, "")
            if misplaced:
                raise ConfigurationError(
                    f"{owner}.{name}: {misplaced} is a list or mapping with a numeric range",
                    hint="Put the range on the element type: list[Annotated[float, Q(ge=..., le=...)]].",
                )
            _check_defaults(params_schema, f"{owner}.{name}")
        else:
            params_schema = empty_params_schema()

        result_adapter: TypeAdapter[Any] | None = None
        result_schema: dict[str, Any] | None = None
        returns = hints.get("return", inspect.Signature.empty)
        if returns not in (inspect.Signature.empty, None, type(None)):
            result_adapter = TypeAdapter(returns)
            result_schema = annotate_tree(clean_schema(result_adapter.json_schema(mode="serialization")))
    except PydanticSchemaGenerationError as exc:
        raise ConfigurationError(
            f"{owner}.{name}: a type in the signature cannot be expressed as JSON Schema: {exc}"
        ) from exc

    for esc in meta.escalations:
        if esc.param not in fields:
            raise ConfigurationError(f"{owner}.{name}: escalation refers to unknown parameter {esc.param!r}")
        problem = escalation_problem(esc, params_schema)
        if problem:
            raise ConfigurationError(
                f"{owner}.{name}: {problem}",
                hint="Choose a threshold inside the parameter's range, or remove the escalation.",
            )
    for constraint in meta.constraints:
        for pname in constraint.params:
            if pname not in fields:
                raise ConfigurationError(
                    f"{owner}.{name}: constraint {constraint.kind} refers to unknown parameter {pname!r}"
                )
            if fields[pname][1] is not None:
                raise ConfigurationError(
                    f"{owner}.{name}: parameter {pname!r} is part of a constraint ({constraint.kind}) "
                    "and must therefore be optional with a default of None"
                )

    description = _description(fn, owner)
    try:
        spec = CommandSpec(
            name=name,
            description=description,
            params=params_schema,
            result=result_schema,
            capability=capability,
            risk=meta.risk,
            escalations=meta.escalations,
            long_running=meta.long_running,
            cancellable=meta.cancellable,
            idempotent=meta.idempotent,
            allowed_while_busy=meta.allowed_while_busy,
            timeout_s=meta.timeout_s,
            always_confirm=meta.always_confirm,
            checks=meta.checks,
            stop=meta.stop,
            constraints=meta.constraints,
            opt_in=meta.opt_in,
        )
    except ConfigurationError as exc:
        # The spec knows its own name; say whose command it is.
        raise ConfigurationError(f"{owner}: {exc.message}", hint=exc.hint) from None
    return CommandBinding(
        spec=spec,
        attr=name,
        params_model=params_model,
        result_adapter=result_adapter,
        optional=meta.optional,
    )


def _build_property(
    fn: Callable[..., Any], meta: _PropertyMeta, capability: str | None, owner: str
) -> PropertyBinding:
    name = fn.__name__
    _check_name(name, owner)
    hints = _hints(fn, owner)
    returns = hints.get("return", inspect.Signature.empty)
    if returns in (inspect.Signature.empty, None, type(None)):
        raise ConfigurationError(f"{owner}.{name}: a property needs a return type hint")
    try:
        adapter: TypeAdapter[Any] = TypeAdapter(returns)
        schema = clean_schema(adapter.json_schema(mode="serialization"))
    except PydanticSchemaGenerationError as exc:
        raise ConfigurationError(
            f"{owner}.{name}: the return type cannot be expressed as JSON Schema: {exc}"
        ) from exc
    if meta.unit:
        schema["x-unit"] = meta.unit
    annotate_units(name, schema)
    annotate_tree(schema)
    schema.pop("description", None)  # the PropertySpec carries the description
    unit = schema_unit(schema)
    if schema.get("x-unit") == DIMENSIONLESS:
        unit = None
    spec = PropertySpec(
        name=name,
        description=_description(fn, owner),
        schema=schema,
        unit=unit,
        capability=capability,
    )
    return PropertyBinding(spec=spec, attr=name, adapter=adapter, optional=meta.optional)


def _decorated(klass: type) -> list[tuple[str, Callable[..., Any]]]:
    """Functions defined directly on ``klass`` that carry labmux metadata."""
    out: list[tuple[str, Callable[..., Any]]] = []
    for name, obj in vars(klass).items():
        if inspect.isfunction(obj) and (hasattr(obj, _COMMAND_ATTR) or hasattr(obj, _PROPERTY_ATTR)):
            out.append((name, obj))
    return out


@functools.cache
def _capability_members(
    cap_cls: type,
) -> tuple[dict[str, CommandBinding], dict[str, PropertyBinding]]:
    cap_id = cap_cls.capability_id  # type: ignore[attr-defined]
    owner = f"capability {cap_id!r}"
    commands: dict[str, CommandBinding] = {}
    properties: dict[str, PropertyBinding] = {}
    for name, stub in _decorated(cap_cls):
        fn = _declaration(stub)
        if hasattr(fn, _COMMAND_ATTR):
            commands[name] = _build_command(fn, getattr(fn, _COMMAND_ATTR), cap_id, owner)
        else:
            properties[name] = _build_property(fn, getattr(fn, _PROPERTY_ATTR), cap_id, owner)
    if not commands and not properties:
        raise ConfigurationError(f"{owner} defines no commands or properties")
    return commands, properties


def _title(cap_cls: type) -> str:
    explicit = getattr(cap_cls, "capability_title", "")
    if explicit:
        return str(explicit)
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", cap_cls.__name__)


@functools.cache
def capability_spec(cap_cls: type) -> CapabilitySpec:
    """The full standard definition of a capability class."""
    if not is_capability_definition(cap_cls):
        raise ConfigurationError(f"{cap_cls!r} does not define a capability (no capability_id)")
    commands, properties = _capability_members(cap_cls)
    doc = inspect.getdoc(cap_cls)
    if not doc:
        raise ConfigurationError(f"capability {cap_cls.capability_id!r} has no docstring")  # type: ignore[attr-defined]
    required = {n for n, b in commands.items() if not b.optional}
    required |= {n for n, b in properties.items() if not b.optional}
    extends = tuple(
        vars(base)["capability_id"] for base in cap_cls.__mro__[1:] if is_capability_definition(base)
    )
    return CapabilitySpec(
        id=cap_cls.capability_id,  # type: ignore[attr-defined]
        version=cap_cls.capability_version,  # type: ignore[attr-defined]
        title=_title(cap_cls),
        description=doc.strip(),
        extends=extends,
        commands={n: b.spec for n, b in commands.items()},
        properties={n: b.spec for n, b in properties.items()},
        required=frozenset(required),
    )


def _check_override(cls: type, name: str, declared: Callable[..., Any], cap_id: str) -> None:
    impl = inspect.getattr_static(cls, name)
    where = f"{cls.__qualname__}.{name}"
    if not inspect.isfunction(impl) or not inspect.iscoroutinefunction(impl):
        raise ConfigurationError(f"{where} must be an 'async def' method (it implements {cap_id}.{name})")
    if hasattr(impl, _COMMAND_ATTR) or hasattr(impl, _PROPERTY_ATTR):
        raise ConfigurationError(
            f"{where} implements {cap_id}.{name}; remove the @command / @prop decorator",
            hint="The capability owns the contract. Adjust risk or limits with the "
            "driver's 'risks', 'escalations' and 'limits' attributes instead.",
        )
    wanted = [p for p in inspect.signature(declared).parameters if p != "self"]
    got = inspect.signature(impl).parameters
    accepts_any = any(p.kind is p.VAR_KEYWORD for p in got.values())
    missing = [p for p in wanted if p not in got and not accepts_any]
    extra = [
        p.name
        for p in got.values()
        if p.name != "self"
        and p.name not in wanted
        and p.default is p.empty
        and p.kind not in (p.VAR_KEYWORD, p.VAR_POSITIONAL)
    ]
    if missing or extra:
        problems = []
        if missing:
            problems.append(f"does not accept {missing}")
        if extra:
            problems.append(f"requires extra parameters {extra}")
        raise ConfigurationError(
            f"{where} does not match {cap_id}.{name}{inspect.signature(declared)}: " + " and ".join(problems)
        )


def class_interface(cls: type, *, complete: bool = True) -> ClassInterface:
    """Discover the capabilities, commands and properties a device class offers.

    Raises :class:`ConfigurationError` when the class breaks a contract: a
    required capability member is missing, a signature does not match, two
    capabilities claim the same name, or a docstring is absent.

    :param complete: whether every required member must be there.  ``False``
        for a *base* of drivers - a family class such as ``class
        HeaterBase(Device, TemperatureControl)`` whose subclasses, one per
        model, implement the members; the missing ones are then left out of
        the interface.  A device is never created from such a class: its
        instances are checked with ``complete=True``.
    """
    interface: ClassInterface = _class_interface(cls, complete)
    return interface


@functools.cache
def _class_interface(cls: Any, complete: bool = True) -> ClassInterface:
    capabilities: dict[str, CapabilitySpec] = {}
    commands: dict[str, CommandBinding] = {}
    properties: dict[str, PropertyBinding] = {}
    owners: dict[str, str] = {}

    def claim(name: str, owner: str) -> None:
        if name in owners and owners[name] != owner:
            raise ConfigurationError(
                f"{cls.__qualname__}: {name!r} is defined by both {owners[name]} and {owner}"
            )
        owners[name] = owner

    # Two capabilities that declare the same member cannot both be offered by
    # one device: one method would have to fulfil two contracts.
    declared: dict[str, str] = {}
    for klass in reversed(cls.__mro__):
        if not is_capability_definition(klass):
            continue
        for name, _ in _decorated(klass):
            other = declared.setdefault(name, vars(klass)["capability_id"])
            if other != vars(klass)["capability_id"]:
                raise ConfigurationError(
                    f"{cls.__qualname__}: capabilities {other!r} and "
                    f"{vars(klass)['capability_id']!r} both declare {name!r}; one device cannot "
                    "offer both",
                    hint="A capability member is implemented by the method of that name, so a "
                    "device can offer only one of two capabilities that share a member name.",
                )

    for klass in reversed(cls.__mro__):
        if not is_capability_definition(klass):
            continue
        cap_id: str = vars(klass)["capability_id"]
        cap_commands, cap_properties = _capability_members(klass)
        missing: list[str] = []
        members: list[tuple[str, CommandBinding | PropertyBinding]] = [
            *cap_commands.items(),
            *cap_properties.items(),
        ]
        for name, binding in members:
            stub = vars(klass)[name]
            if getattr(cls, name, stub) is stub:
                if not binding.optional:
                    missing.append(name)
                continue
            _check_override(cls, name, _declaration(stub), cap_id)
            claim(name, f"capability {cap_id!r}")
            if isinstance(binding, CommandBinding):
                commands[name] = binding
            else:
                properties[name] = binding
        if cls is not klass and missing and complete:
            raise ConfigurationError(
                f"{cls.__qualname__} claims capability {cap_id!r} but does not implement: "
                + ", ".join(sorted(missing)),
                hint="Implement them, or drop the capability from the class's bases.",
            )
        if cls is not klass:
            capabilities[cap_id] = capability_spec(klass)

    # Device-specific extensions: decorated methods that belong to no capability.
    for klass in cls.__mro__:
        if klass in (object, Capability) or is_capability_definition(klass):
            continue
        for name, fn in _decorated(klass):
            if name in owners:
                continue  # a capability member, or already defined by a more derived class
            owner = f"driver {cls.__qualname__}"
            claim(name, owner)
            if hasattr(fn, _COMMAND_ATTR):
                commands[name] = _build_command(fn, getattr(fn, _COMMAND_ATTR), None, owner)
            else:
                properties[name] = _build_property(fn, getattr(fn, _PROPERTY_ATTR), None, owner)

    return ClassInterface(capabilities=capabilities, commands=commands, properties=properties)
