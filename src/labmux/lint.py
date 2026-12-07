"""Checks that keep capabilities consistent - the standard ones and yours.

A capability is a promise to every driver author and to every model that
reads it, so the conventions are enforced by code rather than by review:

* every number says what unit it is in, and a unit in a name (``_ul``,
  ``_rpm``) agrees with the schema;
* every parameter is described;
* anything that can be started can be stopped;
* names do not collide, so that any capabilities can be combined on one device.

``lint_capability`` checks one capability, ``lint_library`` a set of them
against each other, ``lint_device`` the commands a driver adds of its own.  The standard library passes both with no findings (that
is a test); run them on your own capabilities in yours::

    from labmux.lint import lint_capability

    def test_my_capability_follows_the_conventions():
        assert lint_capability(PlasmaEtching) == []
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from labmux.capability import capability_spec, is_capability_definition
from labmux.errors import ConfigurationError
from labmux.model import CapabilitySpec, CommandSpec, Escalation, PropertySpec, alternative_escalation_problem
from labmux.schema import carries_numbers, numbers_without_unit
from labmux.units import unit_for_name

__all__ = [
    "Finding",
    "lint_capability",
    "lint_command",
    "lint_device",
    "lint_driver_capabilities",
    "lint_library",
    "lint_property",
    "standard_names",
]

_ENUM_VALUE = re.compile(r"^[a-z0-9][a-z0-9_]*$")
_UNIT_MARKER = re.compile(r"\s*\[[^\]]*\]\s*$")


@dataclass(frozen=True)
class Finding:
    """One thing a capability does differently from the conventions."""

    #: ``"error"`` breaks a rule of the standard; ``"warning"`` is advice.
    level: str
    #: Where: ``capability.command.parameter``.
    where: str
    message: str

    def __str__(self) -> str:
        return f"{self.level}: {self.where}: {self.message}"


def _named_values(schema: Any, prefix: str) -> Iterator[tuple[str, str, dict[str, Any]]]:
    """``(path, name, node)`` for every named value in a schema, however deeply nested."""
    if not isinstance(schema, dict):
        return
    for name, node in (schema.get("properties") or {}).items():
        if isinstance(node, dict):
            path = f"{prefix}.{name}"
            yield path, name, node
            yield from _named_values(node, path)
    for key in ("items", "additionalProperties"):
        yield from _named_values(schema.get(key), prefix)
    for sub in (schema.get("patternProperties") or {}).values():
        yield from _named_values(sub, prefix)
    for key in ("anyOf", "oneOf", "allOf"):
        for branch in schema.get(key, ()):
            yield from _named_values(branch, prefix)


def _enum_values(schema: Any) -> Iterator[Any]:
    if isinstance(schema, dict):
        if isinstance(schema.get("enum"), list):
            yield from schema["enum"]
        for key, value in schema.items():
            if key not in ("enum", "default", "examples", "const"):
                yield from _enum_values(value)
    elif isinstance(schema, list):
        for item in schema:
            yield from _enum_values(item)


def _check_values(schema: Any, where: str, *, describe: bool) -> Iterator[Finding]:
    for path, name, node in _named_values(schema, where):
        if carries_numbers(node):
            implied = unit_for_name(name)
            declared = node.get("x-unit")
            if implied and declared and implied != declared:
                yield Finding(
                    "error",
                    path,
                    f"the name says the unit is {implied!r} but the schema says {declared!r}",
                )
        if describe and not _UNIT_MARKER.sub("", str(node.get("description", ""))).strip():
            yield Finding("warning", path, "has no description; say what it means with Q(description=...)")
    for path in numbers_without_unit(schema, where):
        yield Finding(
            "error",
            path,
            "is a number without a unit; name it with a unit suffix (temperature_c, volume_ul), "
            "or declare Q('<unit>'), or Q('1') if it has none",
        )
    for value in _enum_values(schema):
        if isinstance(value, str) and not _ENUM_VALUE.match(value):
            yield Finding("warning", where, f"choice {value!r} should be lower_snake_case")


def _check_command(cap: str, spec: CommandSpec) -> Iterator[Finding]:
    where = f"{cap}.{spec.name}"
    # Top-level parameters must be described; fields nested in them should be.
    yield from _check_values(spec.params, where, describe=True)
    if spec.result is not None:
        yield from _check_values(spec.result, f"{where} (result)", describe=False)
    elif spec.read_only:
        yield Finding("warning", where, "is read-only (risk SAFE) but returns nothing")
    params = spec.params.get("properties", {})
    if spec.name.startswith("stop_") and not spec.stop:
        yield Finding(
            "warning",
            where,
            "is named like a stop command but is not declared with stop=True, so it can be held back "
            "by approvals and by the emergency stop",
        )
    if "duration_s" in params and not spec.long_running:
        yield Finding("warning", where, "takes a duration but is not long_running")
    if spec.risk.label == "high" and not (spec.checks or spec.always_confirm or spec.escalations):
        yield Finding(
            "warning",
            where,
            "is high risk; give the approver something to verify (checks=...) or mark it always_confirm",
        )
    yield from _check_alternatives(where, spec, spec.escalations)
    defs = spec.params.get("$defs") or {}
    for path in _unbounded(spec.params, where, defs if isinstance(defs, dict) else {}):
        yield Finding(
            "warning",
            path,
            "takes text, a list or a map of any size: give it a bound (maxLength or a pattern, maxItems, "
            "maxProperties; e.g. labmux.capabilities.types.Name) - every accepted call is written to the "
            "audit log whole",
        )


def _unbounded(node: Any, path: str, defs: dict[str, Any], depth: int = 0) -> list[str]:
    """Paths in a parameter schema where one value can be arbitrarily large."""
    if not isinstance(node, dict) or depth > 32:
        return []
    if "$ref" in node:
        return _unbounded(defs.get(str(node["$ref"]).rsplit("/", 1)[-1]), path, defs, depth + 1)
    out: list[str] = []
    for key in ("anyOf", "oneOf", "allOf"):
        for branch in node.get(key, ()):
            out += _unbounded(branch, path, defs, depth + 1)
    kind = node.get("type")
    closed = "enum" in node or "const" in node
    if kind == "string" and not closed and "maxLength" not in node and "pattern" not in node:
        out.append(path)
    elif kind == "array":
        out += [] if "maxItems" in node else [path]
        out += _unbounded(node.get("items"), f"{path}[]", defs, depth + 1)
    elif kind == "object":
        extra = node.get("additionalProperties")
        if extra not in (None, False) and "maxProperties" not in node:
            out.append(path)
        for name, sub in (node.get("properties") or {}).items():
            out += _unbounded(sub, f"{path}.{name}", defs, depth + 1)
        if isinstance(extra, dict):
            out += _unbounded(extra, f"{path}{{}}", defs, depth + 1)
    elif (
        kind is None
        and not closed
        and not any(k in node for k in ("anyOf", "oneOf", "allOf"))
        # Untyped (a program's setting): bounded only if it can be neither text nor a container.
        and ("maxLength" not in node or node.get("not") != {"type": ["object", "array"]})
    ):
        out.append(path)
    return list(dict.fromkeys(out))


def _check_alternatives(
    where: str, spec: CommandSpec, escalations: Sequence[Escalation]
) -> Iterator[Finding]:
    """A warning when ``escalations`` raise a request given by one alternative parameter but not another."""
    problem = alternative_escalation_problem(spec, escalations, none_given=False)
    if problem is not None:
        yield Finding("warning", where, f"{problem[0]}. {problem[1]}")


def _check_property(owner: str, prop: PropertySpec) -> Iterator[Finding]:
    where = f"{owner}.{prop.name}"
    implied = unit_for_name(prop.name)
    declared = prop.schema.get("x-unit")
    if carries_numbers(prop.schema) and implied and declared and implied != declared:
        yield Finding(
            "error", where, f"the name says the unit is {implied!r} but the schema says {declared!r}"
        )
    for path in numbers_without_unit(prop.schema, where):
        yield Finding("error", path, "is a number without a unit; use a unit suffix or @prop(unit=...)")
    for finding in _check_values(prop.schema, where, describe=False):
        if "without a unit" not in finding.message:
            yield finding


def lint_command(owner: str, spec: CommandSpec) -> list[Finding]:
    """Check one command against the conventions (names, units, descriptions, flags).

    For code that builds commands from data instead of Python classes - a
    declarative driver file, a bridge to another ecosystem - and wants the
    same checks that :func:`lint_capability` and :func:`lint_device` apply.
    ``owner`` names the capability or driver in the findings.
    """
    return list(_check_command(owner, spec))


def lint_property(owner: str, spec: PropertySpec) -> list[Finding]:
    """Check one property against the conventions; see :func:`lint_command`."""
    return list(_check_property(owner, spec))


def lint_capability(cap_cls: type, *, library: Iterable[type] = ()) -> list[Finding]:
    """Check one capability definition against the conventions.

    :param library: other capability classes it should be combinable with -
        typically ``labmux.capabilities.STANDARD``.  Names it shares with them
        are reported.
    """
    if not is_capability_definition(cap_cls):
        return [
            Finding("error", getattr(cap_cls, "__name__", repr(cap_cls)), "is not a capability definition")
        ]
    cap = str(vars(cap_cls)["capability_id"])
    try:
        spec = capability_spec(cap_cls)
    except ConfigurationError as exc:
        return [Finding("error", cap, exc.message)]

    from labmux.device import RESERVED_NAMES

    findings: list[Finding] = []
    for name in sorted(set(spec.commands) | set(spec.properties)):
        if name in RESERVED_NAMES:
            findings.append(Finding("error", f"{cap}.{name}", "collides with an attribute of labmux.Device"))
    for command in spec.commands.values():
        findings += _check_command(cap, command)
    for prop in spec.properties.values():
        findings += _check_property(cap, prop)
    starts = sorted(n for n in spec.commands if n.startswith("start_"))
    if starts and not any(c.stop for c in spec.commands.values()):
        findings.append(
            Finding(
                "error",
                cap,
                f"{', '.join(starts)} start(s) something but the capability has no stop command "
                "(declare one with @command(risk=Risk.LOW, stop=True))",
            )
        )
    others = [c for c in library if c is not cap_cls]
    if others:
        # Checked last, so that what it shares with the library is reported against it (lint_library
        # reports a clash at the second capability that uses the name).
        findings += [
            f for f in lint_library([*others, cap_cls]) if f.where == cap or f.where.startswith(f"{cap}.")
        ]
    return findings


def lint_device(cls: type, *, library: Iterable[type] | None = None) -> list[Finding]:
    """Check what a driver defines *itself*: its device-specific commands and properties.

    Capability members were checked where the capability is defined; this
    looks at the extensions a driver adds with ``@command`` / ``@prop`` on its
    own class - the same conventions apply to them - and warns when one of
    them takes the name of a standard command or property, which callers
    would mistake for the real thing.

    :param library: the capabilities whose names count as taken.  Default: the
        standard library, ``labmux.capabilities.STANDARD``.
    """
    from labmux.capability import class_interface

    owner = getattr(cls, "driver", "") or getattr(cls, "__qualname__", repr(cls))
    try:
        interface = class_interface(cls)
    except ConfigurationError as exc:
        return [Finding("error", owner, exc.message)]
    if library is None:
        from labmux.capabilities import STANDARD

        library = STANDARD
    taken = standard_names(library)
    findings: list[Finding] = []
    own_commands = [b.spec for b in interface.commands.values() if b.spec.capability is None]
    own_properties = [b.spec for b in interface.properties.values() if b.spec.capability is None]
    for command in own_commands:
        findings += _check_command(owner, command)
    for prop in own_properties:
        findings += _check_property(owner, prop)
    for name in sorted([*(c.name for c in own_commands), *(q.name for q in own_properties)]):
        if name in taken:
            findings.append(
                Finding(
                    "warning",
                    f"{owner}.{name}",
                    f"has the name of a standard member of capability {taken[name]!r}; implement that "
                    "capability (so that callers get the standard contract) or choose another name",
                )
            )
    # The escalations the driver adds to capability commands (``escalations = {...}`` on the class).
    for name, extra in sorted((getattr(cls, "escalations", None) or {}).items()):
        bound = interface.commands.get(name)
        if bound is not None and isinstance(extra, (list, tuple)):
            findings += _check_alternatives(f"{owner}.{name}", bound.spec, extra)
    starts = sorted(c.name for c in own_commands if c.name.startswith("start_"))
    if starts and not any(b.spec.stop for b in interface.commands.values()):
        findings.append(
            Finding(
                "warning",
                owner,
                f"{', '.join(starts)} start(s) something but the driver has no stop command; "
                "callers can only use stop_device to end it",
            )
        )
    return findings


def lint_driver_capabilities(cls: type) -> list[Finding]:
    """:func:`lint_capability`, against the standard library, of each capability ``cls`` implements outside it.

    The capabilities a plugin or a site brings along are held to the same
    conventions as the standard ones, where a site meets them: when a lab is
    built (:func:`labmux.config.build_lab`) and when a driver is checked
    (:func:`labmux.testing.static_findings`).  A member that a standard
    capability also defines is an error there, as it is for the library
    itself: a caller - and the safety rules - would take it for the
    standard one.
    """
    from labmux.capabilities import STANDARD

    findings: list[Finding] = []
    for klass in getattr(cls, "__mro__", ()):
        if is_capability_definition(klass) and klass not in STANDARD:
            findings += _plugin_findings(klass)
    return findings


_checked: dict[type, list[Finding]] = {}


def _plugin_findings(cap_cls: type) -> list[Finding]:
    """``lint_capability(cap_cls, library=STANDARD)``, once per capability class."""
    if cap_cls not in _checked:
        from labmux.capabilities import STANDARD

        _checked[cap_cls] = lint_capability(cap_cls, library=STANDARD)
    return list(_checked[cap_cls])


def standard_names(cap_classes: Iterable[type]) -> dict[str, str]:
    """``{command or property name: capability id}`` over a set of capabilities."""
    names: dict[str, str] = {}
    for cap_cls in cap_classes:
        spec = capability_spec(cap_cls)
        for name in (*spec.commands, *spec.properties):
            names.setdefault(name, spec.id)
    return names


def _param_types(spec: CapabilitySpec) -> Iterator[tuple[str, str, str]]:
    for command in spec.commands.values():
        for name, node in command.params.get("properties", {}).items():
            kinds = sorted(
                str(branch.get("type", "any"))
                for branch in (node, *node.get("anyOf", ()))
                if isinstance(branch, dict)
                and branch.get("type") != "null"
                and ("type" in branch or branch is node)
                and not (branch is node and "anyOf" in node)
            )
            yield name, "/".join(kinds) or "any", f"{spec.id}.{command.name}"


def lint_library(cap_classes: Iterable[type]) -> list[Finding]:
    """Check a set of capabilities against each other.

    Any two of them may end up on one device, where commands and properties
    share a single namespace: a name defined twice is an error.  A parameter
    name that means one type here and another there is a warning - callers
    learn names, not definitions.
    """
    findings: list[Finding] = []
    owners: dict[str, str] = {}
    ids: dict[str, type] = {}
    kinds: dict[str, tuple[str, str]] = {}
    for cap_cls in cap_classes:
        if not is_capability_definition(cap_cls):
            findings.append(
                Finding(
                    "error", getattr(cap_cls, "__name__", repr(cap_cls)), "is not a capability definition"
                )
            )
            continue
        try:
            spec = capability_spec(cap_cls)
        except ConfigurationError as exc:
            findings.append(Finding("error", str(vars(cap_cls)["capability_id"]), exc.message))
            continue
        if spec.id in ids and ids[spec.id] is not cap_cls:
            findings.append(Finding("error", spec.id, "this capability id is defined twice"))
            continue
        ids[spec.id] = cap_cls
        for name in (*spec.commands, *spec.properties):
            if name in owners and owners[name] != spec.id:
                findings.append(
                    Finding(
                        "error",
                        f"{spec.id}.{name}",
                        f"is also defined by capability {owners[name]!r}; a device offering both could not tell them apart",
                    )
                )
            owners.setdefault(name, spec.id)
        for name, kind, where in _param_types(spec):
            if name in kinds and kinds[name][0] != kind:
                findings.append(
                    Finding(
                        "warning",
                        f"{where}.{name}",
                        f"is of type {kind} here but {kinds[name][0]} in {kinds[name][1]}",
                    )
                )
            kinds.setdefault(name, (kind, where))
    return findings
