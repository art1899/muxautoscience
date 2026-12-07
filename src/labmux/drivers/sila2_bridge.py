"""A bridge to any SiLA 2 server, through the ``unitelabs-sila`` library.

SiLA 2 servers describe themselves: each *feature* comes with an XML feature
definition (FDL) listing its commands, properties, metadata and errors.  This
driver turns the features of one server into labmux commands and properties,
so that an instrument nobody wrote a labmux driver for can still be reached.
It is also the riskiest kind of driver there is - labmux knows nothing about
what a SiLA command does - so every decision below leans towards refusing.

* **The interface is pinned, not discovered.**  An operator fetches the
  feature definitions once (``python -m labmux.drivers.sila2_bridge fetch
  ...``), reviews them and names the directory in ``features_dir``.  The
  device's commands are built from those files when it is created, so they
  exist without a connection and the site's ``limits``, ``risks`` and
  ``enable`` apply as for any driver.  At connect the driver asks the server
  for its feature definitions and refuses to go into service if the set of
  features or any definition differs from the pinned files: a firmware update
  cannot change what a model may call.  The library's FDL parser is given the
  pinned files only.  (The library does check a server's reply against the FDL
  XML schema before the bridge sees it; that check was seen to fetch nothing.)
* **The comparison is repeated after every reconnect.**  gRPC reconnects on
  its own and says nothing.  The bridge watches the channel, looks at it
  before and after each request, and compares the server with the pinned
  files again before the next request once the connection was seen away from
  "ready"; another server, or other definitions, take the device out of
  service.  gRPC's own retries are off.  What remains: gRPC may move a request
  made in the very instant of a reconnect to the new connection before
  anything can be compared - that one request is then reported as "outcome
  unknown", never as done.  ``stop()`` and the stop commands are sent without
  this check: a stop is not held back.
* **Names** are snake_case: ``TemperatureController.ControlTemperature``
  becomes ``temperature_controller_control_temperature``, parameters,
  response fields and structure elements likewise.  Collisions, and names of
  standard labmux members, are refused; so are two features with the same
  identifier.  A member whose name would be longer than 64 characters is left
  out with a note.  Each feature is a capability ``sila2_<feature>``.  SiLA
  units are shown as the server declares them (in ``x-unit`` and the
  description); they are never converted or guessed.
* **Exposure.**  Core features (``org.silastandard/core...``: SiLA service,
  locking, authorisation, cancelling...) are never offered to callers.  Of the
  rest, the option ``expose`` narrows what is offered.  Members that use the
  ``Any`` type, or a data type that contains itself, are left out with a note.
* **Risk.**  Properties are ``SAFE`` (a SiLA property read has no effect by
  definition).  Commands are ``MODERATE`` - ``HIGH`` when the operator
  acknowledged with ``no_software_stop`` that labmux cannot stop the device -
  unless the option ``risk`` classifies them.
* **Arguments** are checked against a JSON Schema generated from the FDL
  (``additionalProperties: false``: the library would drop unknown names
  silently), converted strictly, and checked once more by the library's own
  offline check (date ranges, patterns of fixed format...) before anything is
  sent.  ``Schema`` constraints are removed from the definitions before the
  library sees them: the library fetches a schema URL as soon as it parses
  one (server-controlled requests from the lab host), and an inline XML schema
  can import from URLs.  A ``Pattern`` constraint is a regular expression the
  other side wrote, and the library would match it with a backtracking engine
  in the event loop - for hours, on the wrong pattern, with every device and
  the emergency stop waiting.  Only patterns of fixed format are matched
  here; the others are shown to the caller and left to the server.
* **Definitions are hostile input.**  Each file is bounded in size and refused
  if it declares a DTD or an entity: the library hands FDL to the standard
  expat parser, whose entity expansion its ``forbid_*`` settings do not turn
  off.  Every text that comes back - descriptions, error messages, strings in
  results - is stripped of everything unprintable (control characters,
  terminal escapes, direction overrides, invisible "tag" characters) and
  bounded in length, and the values of configured metadata are blanked out
  of it.  A binary that the server announces as larger than
  ``max_binary_bytes`` is refused before it is downloaded.
* **Metadata** (lock identifiers, access tokens) is never a command
  parameter.  Values come from ``metadata`` or, for secrets, from files named
  in ``metadata_files``.  Which calls need which metadata the server says at
  connect; a call that needs metadata nobody configured is refused before
  anything is sent.  The cancel controller and the stop commands get it too.
* **Stop.**  ``stop()`` first asks the server's cancel controller (if it has
  one) to cancel all running executions, then calls the parameterless
  ``stop_commands`` the operator listed, in order - each request with a short
  time limit of its own (``stop_call_timeout_s``), so that a step without an
  answer cannot keep the next from being sent.  A configuration with neither
  is refused unless ``no_software_stop: true`` acknowledges it.  ``stop()``
  raises - it never returns as if all were well - when a step failed; when
  the server has not itself reported the end of an execution labmux started
  (the answer to ``CancelAll`` alone is not taken for it); when the start of
  an observable command was never answered and nothing could cancel it; when
  an unobservable command that acts has been sent since the last successful
  stop and no stop command exists (a ``StartShaking`` may still be acting
  after it returned, and nothing in SiLA says when it ends); and when there is
  no connection while any of this is open.  Only a new successful connection
  clears these books: an operator reconnects a device after looking at it.
* **Unknown outcomes.**  A call that timed out or lost its connection after
  it was sent has an unknown outcome; the error says so, and nothing is sent
  again automatically.  While an observable command runs and its status
  stream is silent, the server is asked a question every ``call_timeout_s``:
  a connection that died without a word ends the command as "outcome
  unknown" instead of leaving it "running" for ever.
* **TLS** needs the server's CA (``ca_file``, which must hold a certificate:
  gRPC would treat an empty one as "use the system's authorities") unless
  ``tls: false`` is set explicitly (the description then says "unencrypted").
  Nothing is trusted on first use, discovery (mDNS) is not used, and a proxy
  named in the environment is not used either.

Simulation (``simulated=True``) contacts no server: commands validate and
convert their arguments exactly as for real and return placeholder values that
match their declared results.  It rehearses the call sequence, not the device.

Verified against: servers built with ``unitelabs-sila`` 0.14.2's own server
API in the labmux test-suite (``tests/sila_server``), plaintext and TLS, on
127.0.0.1, some of them bent to break the rules.  The feature definitions of
the SiLA standard's ``sila_base`` repository were loaded once, in simulation,
during review (not part of the test-suite).  Never run against a real SiLA 2
instrument or a third-party server implementation; see
``docs/drivers/sila2.md`` for what that leaves open.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import datetime as dt
import functools
import importlib
import math
import re
import sys
import warnings
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from labmux.device import Device
from labmux.errors import (
    CommunicationError,
    ConfigurationError,
    DeviceError,
    DriverError,
    IdentityMismatchError,
    InvalidParametersError,
    LabmuxError,
    OutcomeUnknownError,
)
from labmux.jobs import report_progress
from labmux.lint import Finding, lint_command, lint_property, standard_names
from labmux.model import CommandSpec, DeviceState, Maturity, PropertySpec, Risk

__all__ = [
    "CANCEL_CONTROLLER",
    "PinnedFeature",
    "Sila2Device",
    "Sila2Options",
    "clean_text",
    "download_features",
    "load_pinned_features",
    "main",
    "write_features",
]

#: The SiLA core feature through which running executions are cancelled.
CANCEL_CONTROLLER = "org.silastandard/core.commands/CancelController/v1"
_CANCEL_ALL = ("CancelController.CancelAll", f"{CANCEL_CONTROLLER}/Command/CancelAll")
_CANCEL_COMMAND = ("CancelController.CancelCommand", f"{CANCEL_CONTROLLER}/Command/CancelCommand")
#: A step of stop() is sent with at least this time limit (seconds), however little of the
#: stop's time is left: a request with no time at all would not even be sent.
_STOP_STEP_LEAST_S = 0.1
_SILA_SERVICE = "org.silastandard/core/SiLAService/v1"
_INSTALL_HINT = "Install the SiLA 2 extra: pip install 'labmux[sila]'"

MAX_FDL_BYTES = 512 * 1024
MAX_FEATURES = 64
#: Above this size SiLA moves a binary by "binary transfer" instead of inside the message.
_INLINE_BINARY = 2**21
#: A Pattern constraint is checked on this host only if its expression can be gone through in
#: at most this many ways and matches at most this many characters (see _disarm_patterns).
_PATTERN_WAYS = 256
_PATTERN_LENGTH = 2048
_ATOMS = frozenset({"LITERAL", "NOT_LITERAL", "IN", "ANY"})
_PEM_CERTIFICATE = b"-----BEGIN CERTIFICATE-----"
_FQI = re.compile(r"^[a-z][a-z0-9.]{0,99}/[a-z][a-z0-9.]{0,99}/[A-Z][A-Za-z0-9]{0,99}/v[0-9]{1,4}$")
_KEY = re.compile(r"^[A-Z][A-Za-z0-9]*(\.[A-Z][A-Za-z0-9]*)?$")
_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_DTD = re.compile(r"<!\s*(DOCTYPE|ENTITY)", re.IGNORECASE)
_TZ = r"(Z|[+-][0-9]{2}:[0-9]{2})"
_TIME = r"[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?"
_DATE_RE = re.compile(rf"^([0-9]{{4}})-([0-9]{{2}})-([0-9]{{2}}){_TZ}$")
_PATTERNS = {
    "Date": rf"^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}{_TZ}$",
    "Time": rf"^{_TIME}{_TZ}$",
    "Timestamp": rf"^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}T{_TIME}{_TZ}$",
}
_PLACEHOLDER_TEXT = {
    "Date": "1970-01-01+00:00",
    "Time": "00:00:00+00:00",
    "Timestamp": "1970-01-01T00:00:00+00:00",
}
_STATUS = {0: "waiting", 1: "running", 2: "finished", 3: "finished with error"}


def _sila() -> Any:
    try:
        import sila
        import sila.client
    except ImportError as exc:
        raise ConfigurationError(
            "the SiLA 2 bridge needs the package 'unitelabs-sila'", hint=_INSTALL_HINT
        ) from exc
    return sila


def clean_text(value: object, limit: int = 500, *, lines: bool = False, secrets: Sequence[str] = ()) -> str:
    """Make text from the other side safe to show: no control characters, bounded, secrets blanked.

    ``lines`` keeps line breaks and tabs (strings in results); otherwise all
    whitespace collapses to single spaces (names, descriptions, messages).
    What is not printable goes: control characters and terminal escapes, and
    also the invisible ones - direction overrides, zero-width and "tag"
    characters - in which text can hide from the person who reviews it.
    """
    raw = str(value)
    if secrets and not raw.isprintable():
        # A secret echoed with something unprintable inside it would be blanked neither as it
        # stands nor once that is turned into a space: take those characters out first.
        joined = "".join(ch for ch in raw if ch.isprintable() or ch.isspace())
        if any(secret in joined for secret in secrets):
            raw = joined
    for secret in secrets:
        raw = raw.replace(secret, "[redacted]")
    # Enough to fill ``limit`` even when half of it is invisible; the rest is only counted.
    window = 4 * limit + 1024
    text, beyond = raw[:window], max(0, len(raw) - window)
    if lines:
        text = text.replace("\r\n", "\n")
        if not text.isprintable():
            text = "".join(
                ch if ch.isprintable() or ch in "\n\t" else " " if ch.isspace() else "" for ch in text
            )
    else:
        if not text.isprintable():
            text = "".join(ch if ch.isprintable() else " " for ch in text)
        text = " ".join(text.split())
    for secret in secrets:  # again: removing characters can put an interrupted secret back together
        text = text.replace(secret, "[redacted]")
    if len(text) > limit or beyond:
        shown = text[:limit]
        text = f"{shown}... [{len(text) - len(shown) + beyond} more characters]"
    return text


def _snake(identifier: str) -> str:
    text = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", identifier)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", text).lower()


def _is_core(fqi: str) -> bool:
    return fqi.startswith("org.silastandard/core")


# --------------------------------------------------------------------------
# feature definitions


def _check_fdl(text: str, where: str) -> None:
    """Refuse definitions that are too large or declare a DTD (entities, external references)."""
    if len(text.encode("utf-8")) > MAX_FDL_BYTES:
        raise ConfigurationError(
            f"{where}: the feature definition is larger than {MAX_FDL_BYTES // 1024} KiB",
            hint="Real feature definitions are a few kilobytes. Look at the file before trusting this server.",
        )
    if _DTD.search(text):
        raise ConfigurationError(
            f"{where}: the feature definition declares a DTD or an entity",
            hint="SiLA feature definitions need neither, and the parser would expand them. Do not use "
            "this definition; ask the vendor why the server sends it.",
        )


def _canonical(text: str, where: str) -> str:
    _check_fdl(text, where)
    try:
        return ET.canonicalize(text.strip(), strip_text=True)
    except ET.ParseError as exc:
        raise ConfigurationError(f"{where}: not well-formed XML ({clean_text(exc, 200)})") from None


def _local(tag: str) -> str:
    return tag.rpartition("}")[2]


def _strip_schema_constraints(text: str) -> tuple[str, list[str]]:
    """Remove every ``Schema`` constraint before the library parses the definition.

    The library resolves a schema while it parses: it fetches a ``Url``, and
    an ``Inline`` XML schema may import others by URL.  Without the constraint
    the value is still a string or binary of the declared type.
    """
    root = ET.fromstring(text.strip())
    parents = {child: parent for parent in root.iter() for child in parent}
    notes: list[str] = []
    for constraints in [e for e in root.iter() if _local(e.tag) == "Constraints"]:
        for schema in [c for c in constraints if _local(c.tag) == "Schema"]:
            source = next((_local(c.tag) for c in schema if _local(c.tag) in ("Url", "Inline")), "?")
            notes.append(
                f"a Schema constraint ({source.lower()}) was removed; that value is not checked against it"
            )
            constraints.remove(schema)
        if len(constraints) == 0:
            constrained = parents[constraints]
            holder = parents[constrained]
            inner = next(c for c in constrained if _local(c.tag) == "DataType")
            index = list(holder).index(constrained)
            holder.remove(constrained)
            for offset, child in enumerate(inner):
                holder.insert(index + offset, child)
    if not notes:
        return text, notes
    namespace = root.tag[1:].partition("}")[0] if root.tag.startswith("{") else None
    for element in root.iter():  # serialise with the default namespace, as the library reads names
        element.tag = _local(element.tag)
    if namespace:
        root.set("xmlns", namespace)
    return ET.tostring(root, encoding="unicode"), notes


@dataclass(frozen=True)
class PinnedFeature:
    """One reviewed feature definition from ``features_dir``."""

    fqi: str
    identifier: str
    path: Path
    #: Canonical XML of the file as fetched: what the server must still send.
    canonical: str
    #: The definition as the library parses it (``Schema`` constraints removed).
    text: str
    #: The library's offline ``Feature`` object.
    feature: Any = field(repr=False)
    notes: tuple[str, ...] = ()

    @property
    def core(self) -> bool:
        return _is_core(self.fqi)


def _parse_feature(text: str, where: str, context: dict[str, Any] | None = None) -> tuple[Any, list[str]]:
    """Let the library parse a definition: ``(Feature, notes)``.  Its patterns are made safe to check."""
    sila = _sila()
    try:
        with warnings.catch_warnings():
            # A pattern the library cannot compile it skips with this warning; _disarm_patterns
            # reports the same thing as a note to the operator.
            warnings.filterwarnings("ignore", message="Skipping pattern validation", category=UserWarning)
            feature = sila.Feature.from_definition(text, context)
        return feature, _disarm_patterns(feature)
    except Exception as exc:  # the library raises ParseError, ValueError, TypeError, RecursionError...
        raise ConfigurationError(
            f"{where}: the library cannot read this feature definition: {clean_text(exc, 300)}"
        ) from None


def _data_types(feature: Any) -> list[Any]:
    """Every data type that occurs anywhere in a feature (each once, however they refer to each other)."""
    sila = _sila()
    pending: list[Any] = [*feature.data_type_definitions.values()]
    pending += [item.data_type for item in (*feature.properties.values(), *feature.metadata.values())]
    for command in feature.commands.values():
        elements = (command.parameters, command.responses, getattr(command, "intermediate_responses", {}))
        pending += [element.data_type for group in elements for element in group.values()]
    seen: dict[int, Any] = {}
    while pending:
        data_type = pending.pop()
        if id(data_type) in seen:
            continue
        seen[id(data_type)] = data_type
        if issubclass(data_type, (sila.Constrained, sila.List, sila.Custom)):
            pending.append(data_type.data_type)
        elif issubclass(data_type, sila.Structure):
            pending += [element.data_type for element in data_type.elements.values()]
    return list(seen.values())


def _disarm_patterns(feature: Any) -> list[str]:
    """Switch off every ``Pattern`` constraint whose check could run for an unbounded time.

    A pattern is a regular expression the other side wrote, and the library
    matches it with Python's backtracking engine in the event loop: against a
    caller's argument before sending, against the server's values on the way
    back.  On a pattern such as ``(a+)+b`` forty characters keep that engine -
    and with it every device and the emergency stop - busy for hours.  Only
    patterns of fixed format (no open-ended repetition, no repeated groups,
    few alternatives) are left to the library; for the others the constraint
    stays in the description, the server checks it, and a note says so.
    """
    sila = _sila()
    notes: list[str] = []
    for data_type in _data_types(feature):
        if not issubclass(data_type, sila.Constrained):
            continue
        for constraint in data_type.constraints:
            if not isinstance(constraint, sila.Pattern):
                continue
            shown = clean_text(constraint.value, 60)
            if constraint.regexp is None:
                note = f"the library cannot compile the Pattern constraint {shown!r}"
            elif _fixed_format(constraint.regexp):
                continue
            else:
                constraint.regexp = None  # the library then accepts every value
                note = f"the Pattern constraint {shown!r} has open-ended repetition"
            note += "; labmux shows it but does not check values against it (the server does)"
            if note not in notes:
                notes.append(note)
    return notes


def _fixed_format(regexp: re.Pattern[str]) -> bool:
    """Whether matching against this expression takes bounded time, whatever the value."""
    try:
        tree = importlib.import_module("re._parser").parse(regexp.pattern, regexp.flags)
        return _ways(tree) is not None
    except Exception:  # an interpreter without that parser, an expression too deep to walk: not provably safe
        return False


def _ways(items: Any) -> tuple[int, int] | None:
    """``(ways through it, longest match)`` of a parsed expression; ``None`` if one of them is not small."""
    ways, length = 1, 0
    for op, arg in items:
        kind = getattr(op, "name", "")
        if kind == "AT":
            continue
        if kind in _ATOMS:
            length += 1
        elif kind in ("MAX_REPEAT", "MIN_REPEAT"):
            low, high, body = arg
            inner = _ways(body) if high <= _PATTERN_LENGTH else None
            if inner is None:
                return None  # open-ended, or absurdly long
            if high > 1:
                if len(body) != 1 or getattr(body[0][0], "name", "") not in _ATOMS:
                    return None  # a repeated group: the ways to split a value among its rounds explode
                ways *= high - low + 1
            else:
                ways *= inner[0] + (1 if low == 0 else 0)
            length += inner[1] * high
        elif kind == "SUBPATTERN":
            inner = _ways(arg[3])
            if inner is None:
                return None
            ways, length = ways * inner[0], length + inner[1]
        elif kind == "BRANCH":
            branches = [_ways(branch) for branch in arg[1]]
            if any(branch is None for branch in branches):
                return None
            ways *= sum(branch[0] for branch in branches if branch is not None)
            length += max(branch[1] for branch in branches if branch is not None)
        else:
            return None  # look-arounds, back-references...: nothing an XML Schema pattern compiles to
        if ways > _PATTERN_WAYS or length > _PATTERN_LENGTH:
            return None
    return ways, length


def _read_definition(raw: str, where: str) -> tuple[str, str, tuple[str, ...], Any]:
    """Check one definition and parse it: ``(canonical XML, text for the library, notes, Feature)``."""
    canonical = _canonical(raw, where)
    text, notes = _strip_schema_constraints(raw)
    feature, pattern_notes = _parse_feature(text, where)
    if _is_core(str(feature.fully_qualified_identifier)):
        pattern_notes = []  # never offered to callers: nothing an operator needs to weigh
    return canonical, text, (*notes, *pattern_notes), feature


def load_pinned_features(directory: Path) -> list[PinnedFeature]:
    """Read and check every ``*.sila.xml`` file in ``directory``, sorted by feature id."""
    where = f"features_dir {str(directory)!r}"
    if not directory.is_dir():
        raise ConfigurationError(
            f"{where} is not a directory",
            hint="Fetch the definitions with 'python -m labmux.drivers.sila2_bridge fetch ...' and review them.",
        )
    try:
        files = sorted(p for p in directory.iterdir() if p.name.endswith(".sila.xml"))
    except OSError as exc:
        raise ConfigurationError(f"{where} cannot be listed: {exc.strerror}") from None
    if not files:
        raise ConfigurationError(f"{where} holds no *.sila.xml files")
    if len(files) > MAX_FEATURES:
        raise ConfigurationError(f"{where} holds more than {MAX_FEATURES} feature definitions")
    pinned: dict[str, PinnedFeature] = {}
    for path in files:
        label = f"{where}: {path.name}"
        try:
            if path.stat().st_size > MAX_FDL_BYTES:
                _check_fdl("x" * (MAX_FDL_BYTES + 1), label)
            raw = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            raise ConfigurationError(f"{label}: not UTF-8 text") from None
        except OSError as exc:
            raise ConfigurationError(
                f"{label}: cannot be read: {exc.strerror}",
                hint="Every *.sila.xml entry in features_dir must be a file labmux may read.",
            ) from None
        canonical, text, notes, feature = _read_definition(raw, label)
        fqi = str(feature.fully_qualified_identifier)
        if fqi in pinned:
            raise ConfigurationError(f"{label}: feature {fqi} is defined twice in {where}")
        pinned[fqi] = PinnedFeature(fqi, str(feature.identifier), path, canonical, text, feature, notes)
    return [pinned[fqi] for fqi in sorted(pinned)]


# --------------------------------------------------------------------------
# SiLA data types <-> JSON Schema and JSON values


class _UnsupportedError(Exception):
    """A member uses something this bridge does not map (the ``Any`` type)."""


def _basic(data_type: Any) -> str:
    sila = _sila()
    for name in (
        "String",
        "Integer",
        "Real",
        "Boolean",
        "Binary",
        "Date",
        "Time",
        "Timestamp",
        "Any",
        "Void",
    ):
        if issubclass(data_type, getattr(sila, name)):
            return name
    raise _UnsupportedError(
        f"unknown SiLA data type {clean_text(getattr(data_type, '__name__', data_type), 60)}"
    )


def _value(constant: Any) -> Any:
    return getattr(constant, "value", constant)


def _apply_constraints(node: dict[str, Any], constraints: Sequence[Any], base: str) -> None:
    """Add the constraints that JSON Schema expresses *exactly*; the library checks the rest."""
    numeric = base in ("Integer", "Real")
    bounds = {
        "MinimalInclusive": "minimum",
        "MaximalInclusive": "maximum",
        "MinimalExclusive": "exclusiveMinimum",
        "MaximalExclusive": "exclusiveMaximum",
    }
    for constraint in constraints:
        kind = type(constraint).__name__
        if kind in bounds and numeric:
            node[bounds[kind]] = _value(constraint.value)
        elif kind == "Length" and base == "String":
            node["minLength"] = node["maxLength"] = int(constraint.value)
        elif kind == "MinimalLength" and base == "String":
            node["minLength"] = int(constraint.value)
        elif kind == "MaximalLength" and base == "String":
            node["maxLength"] = int(constraint.value)
        elif kind == "Set" and base in ("String", "Integer", "Real"):
            values = [_value(v) for v in constraint.values]
            node["enum"] = [clean_text(v, 200) if isinstance(v, str) else v for v in values]
        elif kind == "ElementCount" and node.get("type") == "array":
            node["minItems"] = node["maxItems"] = int(constraint.value)
        elif kind == "MinimalElementCount" and node.get("type") == "array":
            node["minItems"] = int(constraint.value)
        elif kind == "MaximalElementCount" and node.get("type") == "array":
            node["maxItems"] = int(constraint.value)
        elif kind == "Unit":
            label = clean_text(constraint.label, 20)
            node["x-unit"] = label
            node["x-sila-unit"] = label
        elif kind == "Pattern":
            node["x-sila-pattern"] = clean_text(constraint.value, 200)


def _describe(description: object, node: Mapping[str, Any]) -> str:
    text = clean_text(description, 300)
    if "x-sila-unit" in node:
        return f"{text} [unit: {node['x-sila-unit']}, as declared by the SiLA feature]"
    if node.get("type") in ("integer", "number"):
        return f"{text} (the SiLA feature declares no unit)"
    if "x-sila-pattern" in node:
        return f"{text} (must match the SiLA pattern {node['x-sila-pattern']})"
    return text


def _schema(data_type: Any, max_binary: int) -> dict[str, Any]:
    """JSON Schema of a SiLA data type."""
    sila = _sila()
    if issubclass(data_type, sila.Constrained):
        node = _schema(data_type.data_type, max_binary)
        inner = data_type.data_type
        base = "List" if issubclass(inner, sila.List) else _basic(_unwrap(inner))
        _apply_constraints(node, data_type.constraints, base)
        return node
    if issubclass(data_type, sila.Custom):
        return _schema(data_type.data_type, max_binary)
    if issubclass(data_type, sila.List):
        return {"type": "array", "items": _schema(data_type.data_type, max_binary)}
    if issubclass(data_type, sila.Structure):
        return _object(data_type.elements, max_binary, "structure")
    basic = _basic(data_type)
    if basic == "Any":
        raise _UnsupportedError("uses the SiLA type Any, which this bridge does not map")
    if basic == "Binary":
        return {"type": "string", "contentEncoding": "base64", "maxLength": 4 * math.ceil(max_binary / 3)}
    if basic in _PATTERNS:
        return {"type": "string", "pattern": _PATTERNS[basic], "x-sila-type": basic}
    simple = {
        "String": "string",
        "Integer": "integer",
        "Real": "number",
        "Boolean": "boolean",
        "Void": "null",
    }
    return {"type": simple[basic]}


def _unwrap(data_type: Any) -> Any:
    sila = _sila()
    while issubclass(data_type, (sila.Constrained, sila.Custom)):
        data_type = data_type.data_type
    return data_type


def _names(elements: Mapping[str, Any], what: str) -> dict[str, str]:
    """``{labmux name: SiLA identifier}``, refusing collisions."""
    out: dict[str, str] = {}
    for identifier in elements:
        name = _snake(str(identifier))
        if not _NAME.match(name):
            raise _UnsupportedError(f"{what} name {clean_text(identifier, 80)!r} is too long")
        if name in out:
            raise _UnsupportedError(f"{what} names {out[name]} and {identifier} both become {name!r}")
        out[name] = str(identifier)
    return out


def _object(elements: Mapping[str, Any], max_binary: int, what: str) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    for name, identifier in _names(elements, what).items():
        element = elements[identifier]
        node = _schema(element.data_type, max_binary)
        node["description"] = _describe(element.description, node)
        properties[name] = node
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def _to_native(data_type: Any, value: Any, where: str, max_binary: int) -> Any:
    """A JSON value (already checked against the schema) as the library's Python value."""
    sila = _sila()
    if issubclass(data_type, (sila.Constrained, sila.Custom)):
        return _to_native(data_type.data_type, value, where, max_binary)
    if issubclass(data_type, sila.List):
        return [_to_native(data_type.data_type, v, f"{where}[{i}]", max_binary) for i, v in enumerate(value)]
    if issubclass(data_type, sila.Structure):
        names = _names(data_type.elements, "structure")
        return {
            identifier: _to_native(
                data_type.elements[identifier].data_type, value[name], f"{where}.{name}", max_binary
            )
            for name, identifier in names.items()
        }
    basic = _basic(data_type)
    try:
        if basic == "Binary":
            raw = base64.b64decode(value, validate=True)
            # Larger arguments would need a SiLA binary upload, which this bridge does not do.
            allowed = min(max_binary, _INLINE_BINARY)
            if len(raw) > allowed:
                raise ValueError(f"{len(raw)} bytes is more than the {allowed} allowed for an argument")
            return raw
        if basic == "Date":
            match = _DATE_RE.match(value)
            if match is None:
                raise ValueError("expected YYYY-MM-DD with a UTC offset")
            offset = dt.datetime.fromisoformat(f"2000-01-01T00:00:00{match.group(4)}").tzinfo
            return sila.datetime.date(
                int(match.group(1)), int(match.group(2)), int(match.group(3)), tzinfo=offset
            )
        if basic == "Time":
            return dt.time.fromisoformat(value)
        if basic == "Timestamp":
            return dt.datetime.fromisoformat(value)
    except ValueError as exc:
        raise InvalidParametersError(
            f"{where}: {clean_text(exc, 200)}",
            hint="Dates, times and timestamps are ISO 8601 with a UTC offset, e.g. 2026-01-31+00:00; "
            "binary values are base64.",
        ) from None
    if basic == "Integer":
        return int(value)
    if basic == "Real":
        return float(value)
    return value


def _to_json(data_type: Any, value: Any, limits: tuple[int, int, Sequence[str]]) -> Any:
    """A value the library returned, as JSON: deterministic, bounded, cleaned."""
    sila = _sila()
    max_binary, max_text, secrets = limits
    if issubclass(data_type, (sila.Constrained, sila.Custom)):
        return _to_json(data_type.data_type, value, limits)
    if issubclass(data_type, sila.List):
        return [_to_json(data_type.data_type, v, limits) for v in value]
    if issubclass(data_type, sila.Structure):
        names = _names(data_type.elements, "structure")
        return {
            name: _to_json(data_type.elements[i].data_type, value.get(i), limits) for name, i in names.items()
        }
    basic = _basic(data_type)
    if basic == "Binary":
        if len(value) > max_binary:
            raise _TooLargeError(len(value))
        return base64.b64encode(bytes(value)).decode("ascii")
    if basic in _PATTERNS:
        return str(value.isoformat())
    if basic == "String":
        return clean_text(value, max_text, lines=True, secrets=secrets)
    if basic == "Real":
        return float(value)
    return value


class _TooLargeError(Exception):
    def __init__(self, size: int) -> None:
        super().__init__(size)
        self.size = size


@functools.cache
def _download_refused() -> type[Exception]:
    """The error with which a binary download is refused before it starts.

    It has to be one of the library's own errors: those pass through the
    library's conversions unchanged, while anything else comes out as a
    ``ConversionError`` that carries only the text.
    """

    class DownloadRefused(_sila().SiLAError):  # type: ignore[misc]
        """The server announced a binary larger than ``max_binary_bytes``."""

    return DownloadRefused


def _new_client(host: str, port: int, ca_pem: bytes | None, timeout_s: float) -> Any:
    """The library's client for one server: TLS with exactly the given CA, or (``None``) plaintext."""
    from sila import client as sila_client

    config = sila_client.ClientConfig(
        hostname=host,
        port=port,
        tls=ca_pem is not None,
        root_certificates=ca_pem,
        options={
            # gRPC would otherwise send the connection through a proxy named in the environment
            # (https_proxy, http_proxy, grpc_proxy): a host the lab's configuration never named.
            "grpc.enable_http_proxy": False,
            # A request that meets a connection that has just broken fails - it is not moved by gRPC
            # to a new connection, behind which another server may answer before the bridge has
            # compared it with the pinned definitions.  Nothing is ever sent twice either.
            "grpc.enable_retries": False,
        },
        default_timeout=timeout_s * 1000,
    )
    return sila_client.Client(config)


def _limit_downloads(client: Any, limit: int) -> None:
    """Make the library refuse a binary transfer when the server announces more than ``limit`` bytes.

    Left alone, the library downloads whatever size the server names into
    memory, and the bridge could compare it with the limit only afterwards.
    """
    handler = client.binary_transfer_handler
    announced = handler.get_binary_info

    async def get_binary_info(request: Any, **kwargs: Any) -> Any:
        info = await announced(request, **kwargs)
        size = int(info.binary_size)
        if size > limit:
            raise _download_refused()(str(size))
        return info

    handler.get_binary_info = get_binary_info


def _read_ca(path: Path, where: str) -> bytes:
    """The PEM file with the server's CA; refused if it holds no certificate.

    gRPC treats an empty value like no value and falls back to the system's
    certificate authorities - any of which could then vouch for the server.
    """
    try:
        pem = path.read_bytes()
    except OSError as exc:
        raise ConfigurationError(
            f"{where}: cannot read the CA file {str(path)!r}: {exc.strerror}",
            hint="Check that the file exists and that labmux may read it.",
        ) from None
    if _PEM_CERTIFICATE not in pem:
        raise ConfigurationError(
            f"{where}: the CA file {str(path)!r} holds no PEM certificate",
            hint="Give the server's CA certificate, or its self-signed certificate, in PEM form "
            "(-----BEGIN CERTIFICATE-----). Without one the server could not be pinned.",
        )
    return pem


def _placeholder(node: Mapping[str, Any]) -> Any:
    """A value valid against ``node``: what a simulated command returns."""
    if node.get("enum"):
        return node["enum"][0]
    kind = node.get("type")
    if kind == "object":
        return {name: _placeholder(sub) for name, sub in node.get("properties", {}).items()}
    if kind == "array":
        return [_placeholder(node["items"]) for _ in range(node.get("minItems", 0))]
    if kind in ("integer", "number"):
        value: float = node.get("minimum", 0)
        if "exclusiveMinimum" in node and value <= node["exclusiveMinimum"]:
            value = node["exclusiveMinimum"] + 1
        upper = node.get("maximum", node.get("exclusiveMaximum"))
        if upper is not None and value >= upper:
            low = node.get("minimum", node.get("exclusiveMinimum", upper - 1))
            value = (low + upper) / 2 if kind == "number" else math.ceil(low)
        return int(value) if kind == "integer" else float(value)
    if kind == "boolean":
        return False
    if kind == "string":
        if node.get("x-sila-type") in _PLACEHOLDER_TEXT:
            return _PLACEHOLDER_TEXT[node["x-sila-type"]]
        return "x" * int(node.get("minLength", 0))
    return None


# --------------------------------------------------------------------------
# options


_Key = str
_RiskLabel = Literal["safe", "low", "moderate", "high"]


class Sila2Options(BaseModel):
    """Options of a ``sila2.device`` in the lab configuration (the trusted file)."""

    model_config = ConfigDict(extra="forbid")

    #: Address of the SiLA 2 server.
    host: str = Field(min_length=1, max_length=253)
    port: int = Field(ge=1, le=65535)
    #: Directory of the reviewed feature definitions.  In a lab configuration a relative path is
    #: taken relative to the configuration file; in Python it must be absolute.
    features_dir: Path
    #: ``false`` only on an isolated network; the description then says "unencrypted".
    tls: bool = True
    #: PEM file with the CA (or the self-signed certificate) of the server.  Required with TLS.
    #: Relative paths as for ``features_dir``.
    ca_file: Path | None = None
    #: ``Feature`` or ``Feature.Member`` entries to offer; default: every non-core member.
    expose: list[_Key] | None = None
    #: The operator's classification of commands, ``Feature.Command -> safe|low|moderate|high``.
    risk: dict[_Key, _RiskLabel] = Field(default_factory=dict)
    #: Parameterless, unobservable commands to call on ``stop()``, in order (``Feature.Command``).
    stop_commands: list[_Key] = Field(default_factory=list)
    #: Acknowledges that labmux cannot stop this device (no cancel controller, no stop command).
    no_software_stop: bool = False
    #: Static metadata, ``Feature.Metadata -> value`` (not for secrets: use metadata_files).
    metadata: dict[_Key, Any] = Field(default_factory=dict)
    #: Metadata read from files, ``Feature.Metadata -> path`` (tokens, lock identifiers).  Absolute
    #: paths only, also in a lab configuration: the configuration resolves single path options, not
    #: the values of a mapping.
    metadata_files: dict[_Key, Path] = Field(default_factory=dict)
    connect_timeout_s: float = Field(default=5.0, gt=0, le=120)
    #: Time limit of each request to the server (not of an observable command's run).
    call_timeout_s: float = Field(default=30.0, gt=0, le=3600)
    #: Time limit of each request that stops or cancels (CancelAll, CancelCommand, every stop
    #: command), and of the wait for the server to report cancelled executions as ended.  Short, so
    #: that one silent step cannot use up the time the lab gives a stop (``stop_timeout_s``, 10 s).
    stop_call_timeout_s: float = Field(default=3.0, gt=0, le=60)
    #: How long a cancelled observable command waits for the server to confirm.
    cancel_wait_s: float = Field(default=5.0, gt=0, le=60)
    max_binary_bytes: int = Field(default=65536, ge=0, le=16 * 1024 * 1024)
    max_text_chars: int = Field(default=4000, ge=100, le=1_000_000)
    #: Simulation only: how much faster than nominal a simulated observable command runs.
    time_scale: float = Field(default=1.0, gt=0, le=100_000)

    @model_validator(mode="after")
    def _check(self) -> Sila2Options:
        if self.tls and self.ca_file is None:
            raise ValueError(
                "ca_file is required with TLS; give the server's CA (or self-signed certificate) as a PEM file, "
                "or set tls: false explicitly for a server on an isolated network"
            )
        if not self.tls and self.ca_file is not None:
            raise ValueError("ca_file is given but tls is false")
        # A lab configuration hands features_dir and ca_file over absolute (relative to the file), so a
        # relative one comes from code that builds the driver itself: the process's working directory
        # is no anchor for definitions an operator reviewed.
        for name, path in (("features_dir", self.features_dir), ("ca_file", self.ca_file)):
            if path is not None and not path.is_absolute():
                raise ValueError(
                    f"{name} {str(path)!r} is a relative path: give an absolute one when the driver is "
                    "built in Python (in a lab configuration file, a relative path is taken relative to "
                    "the file)"
                )
        for key, path in self.metadata_files.items():
            if not path.is_absolute():
                raise ValueError(
                    f"metadata_files: {key}: {str(path)!r} is a relative path; give an absolute one (also in a "
                    "lab configuration file: paths inside metadata_files are not resolved against it)"
                )
        keys = [*(self.expose or []), *self.risk, *self.stop_commands, *self.metadata, *self.metadata_files]
        for key in keys:
            if not _KEY.match(key):
                raise ValueError(f"{key!r} is not of the form Feature or Feature.Member")
        both = set(self.metadata) & set(self.metadata_files)
        if both:
            raise ValueError(f"metadata given twice (metadata and metadata_files): {', '.join(sorted(both))}")
        return self


# --------------------------------------------------------------------------
# the driver


@dataclass
class _Member:
    key: str  # Feature.Member
    fqi: str
    sila: Any  # the library's offline command or property
    observable: bool
    acting: bool = False
    params: dict[str, str] = field(default_factory=dict)  # labmux name -> SiLA identifier
    schema: dict[str, Any] = field(default_factory=dict)  # params (commands) / value (properties)
    result: dict[str, Any] = field(default_factory=dict)


class Sila2Device(Device):
    """A SiLA 2 server, reached through its pinned feature definitions (experimental bridge).

    Commands and properties are generated from feature definitions an operator
    fetched and reviewed.  labmux does not know what any of these commands do:
    read each one's description, and read the device's properties before and
    after acting.
    """

    driver: ClassVar[str] = "sila2.device"
    vendor: ClassVar[str] = "SiLA 2"
    model: ClassVar[str] = "any SiLA 2 server"
    maturity: ClassVar[Maturity] = Maturity.EXPERIMENTAL
    transport_kind: ClassVar[str | None] = None
    self_simulating: ClassVar[bool] = True
    Options: ClassVar[type[BaseModel]] = Sila2Options

    options: Sila2Options

    def setup(self) -> None:
        """Build the interface from the pinned definitions (no connection)."""
        opts = self.options
        self.features = load_pinned_features(opts.features_dir)
        #: Notes and lint findings about the generated interface, for the operator.
        self.notes_for_operator: list[str] = []
        self.findings: list[Finding] = []
        self._members: dict[str, _Member] = {}
        self._client: Any = None
        self._metadata_values: list[Any] = []  # the library's metadata objects, built at connect
        self._needs: dict[str, list[str]] = {}  # call FQI -> metadata keys it needs (from the server)
        # What labmux started and has no word of an end for.  Only the server's own report (an
        # execution's final status, a stop command's answer) or a new connection clears these.
        self._running: dict[str, tuple[str, Any]] = {}  # execution UUID -> (command, the library's execution)
        self._unconfirmed: set[str] = set()  # observable commands whose start was never answered
        self._lingering: set[str] = set()  # unobservable acting commands sent since the last full stop
        # The gRPC channel reconnects by itself.  Every time it was seen to leave "ready" the server
        # must be compared with the pinned definitions again before anything else is sent.
        self._watcher: asyncio.Task[None] | None = None
        self._watching = False
        self._drops = 0  # times the channel left "ready" on this connection
        self._checked = -1  # value of _drops at the last successful comparison
        self._check_lock = asyncio.Lock()
        self._identity: dict[str, Any] = {}
        self._secrets: list[str] = [str(v) for v in opts.metadata.values() if len(str(v)) >= 4]
        by_name: dict[str, PinnedFeature] = {}
        for pf in self.features:
            twin = by_name.setdefault(pf.identifier, pf)
            # Options, command names and metadata keys say "Feature.Member": two features of one
            # name (two major versions, two vendors) could not be told apart.
            if twin is not pf and not (twin.core and pf.core):
                raise ConfigurationError(
                    f"{self._where}: features_dir holds two features called {pf.identifier} "
                    f"({twin.fqi} and {pf.fqi})",
                    hint="This bridge names commands, options and metadata by the feature's identifier and "
                    "cannot tell the two apart. A server that offers both is not supported yet.",
                )
        self._twice = {pf.identifier for pf in self.features if by_name[pf.identifier] is not pf}
        self._cancel = next((pf for pf in self.features if pf.fqi == CANCEL_CONTROLLER), None)
        self._check_keys(by_name)
        #: ``(Feature.Command, FQI)`` of the stop commands, in order.
        self._stop_calls = [(key, self._command_fqi(key)) for key in opts.stop_commands]
        #: The cancel controller's calls, if the server has one: stop() and cancellation use them.
        self._cancel_calls = [_CANCEL_ALL, _CANCEL_COMMAND] if self._cancel is not None else []

        from labmux.capabilities import STANDARD

        taken = standard_names(STANDARD)
        owners: dict[str, str] = {}
        for pf in self.features:
            self.notes_for_operator += [f"{pf.identifier}: {note}" for note in pf.notes]
            if pf.core:
                continue
            capability = f"sila2_{_snake(pf.identifier)}"
            members = [*pf.feature.commands.items(), *pf.feature.properties.items()]
            offered = False
            for identifier, item in members:
                key = f"{pf.identifier}.{identifier}"
                if not self._exposed(pf.identifier, key):
                    continue
                name = f"{_snake(pf.identifier)}_{_snake(identifier)}"
                try:
                    if not _NAME.match(name):
                        # Left out rather than refused: one long name (the standard's own features
                        # have some) must not put the rest of the device out of reach.
                        raise _UnsupportedError(
                            f"would be named {name[:70]!r}..., longer than the 64 characters of a labmux name"
                        )
                    if name in owners or name in taken:
                        other = owners.get(name) or f"the standard capability {taken[name]!r}"
                        raise ConfigurationError(
                            f"{self._where}: {key} would be named {name!r}, like {other}",
                            hint="Leave one of them out with the option 'expose'.",
                        )
                    try:
                        member = self._build(pf, identifier, item, name, capability)
                    except RecursionError:
                        raise _UnsupportedError("uses a data type that contains itself") from None
                except _UnsupportedError as exc:
                    note = f"{key} is not offered: it {exc}"
                    if key in (opts.expose or []):
                        raise ConfigurationError(f"{self._where}: {note}") from None
                    if key in opts.stop_commands:
                        note += " (stop() still calls it)"
                    self.notes_for_operator.append(note)
                    continue
                owners[name] = key
                self._members[name] = member
                offered = True
            if offered:
                self.add_capability(capability)

    @property
    def _where(self) -> str:
        return f"device {self.id!r} (sila2.device)"

    def _check_keys(self, by_name: Mapping[str, PinnedFeature]) -> None:
        """Every name in the options must exist in the pinned definitions."""
        opts = self.options

        def find(key: str, kinds: Sequence[str]) -> Any:
            feature_id, _, member_id = key.partition(".")
            pf = by_name.get(feature_id)
            if pf is None:
                raise ConfigurationError(
                    f"{self._where}: {key!r} names no feature in features_dir",
                    hint=f"features there: {', '.join(sorted(by_name))}",
                )
            if feature_id in self._twice:
                raise ConfigurationError(
                    f"{self._where}: {key!r} is ambiguous: features_dir holds more than one feature "
                    f"called {feature_id}",
                    hint="This bridge cannot address one of several features with the same identifier yet.",
                )
            if not member_id:
                return pf
            for kind in kinds:
                found = getattr(pf.feature, kind).get(member_id)
                if found is not None:
                    return found
            raise ConfigurationError(
                f"{self._where}: feature {feature_id} has no {kinds[0][:-1]} {member_id!r}"
            )

        for key in opts.expose or []:
            pf = by_name.get(key.partition(".")[0])
            find(key, ("commands", "properties"))
            if pf is not None and pf.core:
                raise ConfigurationError(
                    f"{self._where}: {key!r} is part of a SiLA core feature; those are never offered to callers"
                )
        for key in opts.risk:
            if "." not in key:
                raise ConfigurationError(
                    f"{self._where}: risk: {key!r} must name a command (Feature.Command)"
                )
            find(key, ("commands",))
        for key in opts.stop_commands:
            command = find(key, ("commands",)) if "." in key else None
            if command is None or by_name[key.partition(".")[0]].core:
                raise ConfigurationError(
                    f"{self._where}: stop_commands: {key!r} must name a non-core command"
                )
            if command.observable or command.parameters:
                raise ConfigurationError(
                    f"{self._where}: stop_commands: {key} must be unobservable and take no parameters",
                    hint="stop() must be quick and cannot choose arguments.",
                )
            if key in opts.risk:
                raise ConfigurationError(f"{self._where}: {key} is a stop command; its risk cannot be set")
        for key in [*opts.metadata, *opts.metadata_files]:
            if "." not in key:
                raise ConfigurationError(f"{self._where}: metadata: {key!r} must be Feature.Metadata")
            find(key, ("metadata",))
        if opts.no_software_stop and (self._cancel is not None or opts.stop_commands):
            means = "a cancel controller" if self._cancel is not None else "stop_commands"
            raise ConfigurationError(
                f"{self._where}: no_software_stop is set, but there is {means}: labmux can try to stop "
                "this device",
                hint="no_software_stop only acknowledges that nothing exists to call. Remove it; to have every "
                "command confirmed, classify the commands as high under 'risk'.",
            )
        if self._cancel is None and not opts.stop_commands and not opts.no_software_stop:
            raise ConfigurationError(
                f"{self._where}: labmux would have no way to stop this device: the server implements no "
                f"cancel controller ({CANCEL_CONTROLLER}) and no stop_commands are configured",
                hint="List the server's stop commands under stop_commands (e.g. ShakerController.StopShaking), "
                "or set no_software_stop: true to acknowledge that only a person at the instrument can stop it.",
            )

    def _exposed(self, feature_id: str, key: str) -> bool:
        expose = self.options.expose
        return expose is None or feature_id in expose or key in expose

    def _build(self, pf: PinnedFeature, identifier: str, item: Any, name: str, capability: str) -> _Member:
        opts = self.options
        key = f"{pf.identifier}.{identifier}"
        is_command = identifier in pf.feature.commands
        kind = "Command" if is_command else "Property"
        fqi = f"{pf.fqi}/{kind}/{identifier}"
        description = clean_text(item.description, 1000)
        if not is_command:
            node = _schema(item.data_type, opts.max_binary_bytes)
            node["description"] = _describe(item.description, node)
            unit = node.get("x-unit")
            prop = PropertySpec(name, f"{description} (SiLA property {key})", node, unit, capability)
            self.findings += lint_property(self.driver, prop)
            self.add_property(prop, self._reader(name))
            return _Member(key, fqi, item, bool(item.observable), schema=node)

        params = _object(item.parameters, opts.max_binary_bytes, "parameter")
        result = _object(item.responses, opts.max_binary_bytes, "response")
        if item.observable and getattr(item, "intermediate_responses", None):
            _object(item.intermediate_responses, opts.max_binary_bytes, "intermediate response")  # Any check
        is_stop = key in opts.stop_commands
        default = Risk.HIGH if opts.no_software_stop else Risk.MODERATE
        risk = Risk.LOW if is_stop else Risk.parse(opts.risk.get(key, default))
        notes = [f"SiLA command {key}"]
        if item.observable:
            notes.append("observable: runs as a job and reports the server's progress")
            if self._cancel is None:
                notes.append("the server has no cancel controller, so cancelling the job does not stop it")
        if opts.no_software_stop:
            notes.append("labmux cannot stop this device; only a person at the instrument can")
        checks: tuple[str, ...] = ()
        if risk is Risk.HIGH:
            checks = (
                f"The instrument is ready for {key}; labmux cannot see what this SiLA command does.",
                "Someone can stop the instrument by hand if it misbehaves.",
            )
        spec = CommandSpec(
            name=name,
            description=f"{description} ({'; '.join(notes)})",
            params=params,
            risk=risk,
            result=result,
            capability=capability,
            checks=checks,
            stop=is_stop,
            idempotent=is_stop,
            long_running=bool(item.observable),
            cancellable=bool(item.observable) and self._cancel is not None,
        )
        self.findings += lint_command(self.driver, spec)
        member = _Member(
            key,
            fqi,
            item,
            bool(item.observable),
            risk is not Risk.SAFE,
            _names(item.parameters, "parameter"),
            params,
            result,
        )
        self.add_command(spec, self._handler(name))
        return member

    # ------------------------------------------------------------------
    # description and identity

    @property
    def description(self) -> str:
        opts = self.options
        parts = [super().description]
        if self.simulated:
            parts.append("SIMULATED: no SiLA server was contacted; every result is a placeholder.")
        security = "TLS with a pinned CA" if opts.tls else "UNENCRYPTED (tls: false)"
        parts.append(f"SiLA 2 server at {opts.host}:{opts.port}, {security}.")
        if opts.no_software_stop:
            parts.append(
                "labmux CANNOT STOP THIS DEVICE: it has no cancel controller and no stop command; only a "
                "person at the instrument can stop it."
            )
        else:
            steps = (["cancels all running executions"] if self._cancel else []) + [
                f"calls {key}" for key in opts.stop_commands
            ]
            parts.append(f"stop() {' and '.join(steps)}.")
            if not opts.stop_commands:
                parts.append(
                    "There is no stop command: after an unobservable command has acted, stop() reports that it "
                    "cannot confirm a safe state."
                )
        return " ".join(parts)

    async def identify(self) -> dict[str, Any]:
        return dict(self._identity)

    # ------------------------------------------------------------------
    # connection

    async def on_connect(self) -> None:
        if self._client is not None:  # left over from a connection that ended in an error
            await self.on_disconnect()
        if self.simulated:
            self._identity = {"server_name": "(simulated)"}
            return
        sila = _sila()
        from sila import client as sila_client

        opts = self.options
        target = f"{opts.host}:{opts.port}"
        certificate = _read_ca(opts.ca_file, self._where) if opts.ca_file else None
        values = await self._metadata_inputs()
        client = _new_client(opts.host, opts.port, certificate, opts.call_timeout_s)
        _limit_downloads(client, opts.max_binary_bytes)
        try:
            try:
                await client.open(timeout=opts.connect_timeout_s * 1000, sync=False)
            except sila.SiLAConnectionError:
                raise CommunicationError(
                    f"no SiLA 2 server answered at {target} within {opts.connect_timeout_s:g} s",
                    hint="Either the server is not running or not reachable (address, port, firewall), or the "
                    "TLS settings do not match it (a wrong ca_file, a certificate that does not name this "
                    "address, or tls: true against a plaintext server or the reverse): these look the same "
                    "from here.",
                ) from None
            await self._compare(client)
            factories = {
                "unobservable_command_factory": sila_client.UnobservableCommand,
                "observable_command_factory": sila_client.ObservableCommand,
                "unobservable_property_factory": sila_client.UnobservableProperty,
                "observable_property_factory": sila_client.ObservableProperty,
                "metadata_factory": sila_client.Metadata,
            }
            for pf in self.features:
                if pf.fqi != _SILA_SERVICE:
                    client.register_feature(_parse_feature(pf.text, pf.path.name, factories)[0])
            metadata_values = [
                await self._metadata_object(client, key, value) for key, value in values.items()
            ]
            needs = await self._load_needs(client)
            # stop() and cancellation must be able to run: what they call may need metadata, too.
            for key, fqi in [*self._stop_calls, *self._cancel_calls]:
                missing = [k for k in needs[fqi] if k not in values]
                if missing:
                    raise ConfigurationError(
                        f"{self._where}: {key}, which stop() calls, needs metadata {', '.join(missing)}, "
                        "which is not configured",
                        hint="Add it under metadata or metadata_files; stop() must be able to run.",
                    )
            names = ("server_name", "server_type", "server_uuid", "server_version", "server_vendor_url")
            identity: dict[str, Any] = dict(await _identity_of(client, names, self._secrets))
        except LabmuxError:
            await self._close(client)
            raise
        except sila.SiLAError as exc:
            await self._close(client)
            raise CommunicationError(f"SiLA 2 server at {target}: {self._text(exc)}") from None
        except Exception as exc:  # the library gave up on something the server sent
            await self._close(client)
            raise CommunicationError(
                f"SiLA 2 server at {target}: a reply of the server could not be read "
                f"({type(exc).__name__}: {self._text(exc)})",
                hint="The server sent something that fits neither the SiLA standard nor its own definitions.",
            ) from None
        except BaseException:
            await self._close(client)
            raise
        # In service.  What an earlier connection left without an end is forgotten only now: an
        # operator reconnects a device after having looked at it.
        self._metadata_values, self._needs, self._identity = metadata_values, needs, identity
        self._running.clear()
        self._unconfirmed.clear()
        self._lingering.clear()
        self._client = client
        self._drops, self._checked, self._watching = 0, 0, True
        self._watcher = asyncio.ensure_future(self._watch(client))

    async def _load_needs(self, client: Any) -> dict[str, list[str]]:
        """Ask the server which calls each metadata affects: ``{call FQI: [metadata keys it needs]}``."""
        await client.refresh_affects(timeout=self.options.call_timeout_s * 1000)
        calls = [*((m.key, m.fqi) for m in self._members.values()), *self._stop_calls, *self._cancel_calls]
        return {fqi: [self._metadata_key(m) for m in client.get_metadata_by_affect(fqi)] for _, fqi in calls}

    @staticmethod
    def _ready(client: Any) -> bool:
        """Whether the gRPC channel is connected right now (``False`` also when that cannot be told)."""
        try:  # the library has no public notice of a lost connection or a reconnect
            return bool(client._channel.get_state().name == "READY")
        except Exception:
            return False

    async def _watch(self, client: Any) -> None:
        """Count every time the gRPC channel leaves "ready"; it comes back by itself, without a word.

        Ends when the channel is closed.  If the channel cannot be watched,
        ``_ensure_current`` compares the server before every request instead.
        """
        try:
            channel = client._channel  # the library has no public notice of a lost connection
            seen = channel.get_state()
            if seen.name != "READY":
                self._drops += 1
            while True:
                await channel.wait_for_state_change(seen)
                now = channel.get_state()
                if now.name == "SHUTDOWN":
                    return
                if seen.name == "READY" or now.name != "READY":
                    self._drops += 1  # it left "ready", wherever it is by now
                seen = now
        except Exception:
            return
        finally:
            self._watching = False

    def _same_connection(self, before: int, what: str, *, sent: bool) -> None:
        """After a request: do not pass its answer on if the connection was lost or replaced meanwhile.

        gRPC moves a request that it has not yet put on the wire to the new
        connection, and does not say which connection carried an answer.  So
        the answer may come from a server that was never compared with the
        pinned definitions; it is compared before the next request.
        """
        if self._drops == before:
            return
        if sent:
            raise OutcomeUnknownError(
                f"{what}: outcome unknown: the connection to the server was lost or replaced while the "
                "request was under way, and it is not certain which server answered it",
                hint="labmux compares the server with the pinned definitions before the next request. Read the "
                "device's properties to find out what happened; do not send the command again until you know.",
                details={"outcome": "unknown"},
            )
        raise CommunicationError(
            f"{what}: the connection to the server was lost or replaced while the value was read; it is not "
            "shown",
            hint="Read it again: labmux compares the server with the pinned definitions first.",
        )

    async def _ensure_current(self, client: Any) -> None:
        """Before a request: compare the server again if the connection was lost since the last time.

        gRPC reconnects on its own, and what answers then may be other firmware,
        or another instrument at the same address.  A server that no longer
        matches takes the device out of service, as it would at connect.
        """
        if not self._ready(client):
            self._drops += 1
        if self._watching and self._checked == self._drops:
            return
        async with self._check_lock:
            if self._watching and self._checked == self._drops:
                return
            drops = self._drops
            sila = _sila()
            try:
                known = self._identity.get("server_uuid")
                if known is not None:
                    answering = clean_text(await client.get_server_uuid(), 200, secrets=self._secrets)
                    if answering != known:
                        raise IdentityMismatchError(
                            f"{self._where}: after a reconnect another server answers at this address "
                            f"(server_uuid {answering!r}, it was {known!r})",
                            hint="Nothing was sent to it. An operator must check what is connected there and "
                            "reconnect the device.",
                        )
                await self._compare(client)
                needs = await self._load_needs(client)
            except (IdentityMismatchError, ConfigurationError) as exc:
                # No longer the server that was pinned: out of service until an operator reconnects it.
                self.state = DeviceState.ERROR
                self.last_error = exc.to_dict()
                raise
            except LabmuxError:
                raise
            except Exception as exc:
                lost = isinstance(exc, sila.SiLAConnectionError)
                raise CommunicationError(
                    f"{self.id}: the connection to the SiLA server was interrupted, and the server could not "
                    f"be checked against the pinned definitions again ({self._text(exc)})",
                    hint="Nothing was sent. "
                    + (
                        "Check that the server is running and reachable." if lost else "Reconnect the device."
                    ),
                ) from None
            self._needs = needs
            self._checked = drops

    async def _compare(self, client: Any) -> None:
        """Refuse a server whose features differ in any way from the pinned definitions."""
        refetch = (
            "If the change is expected (a firmware update), fetch the definitions again with "
            "'python -m labmux.drivers.sila2_bridge fetch', review them and replace features_dir; "
            "until then nothing is sent to this server."
        )
        implemented = [clean_text(f, 300) for f in await client.get_implemented_features()]
        pinned = {pf.fqi: pf for pf in self.features}
        added = sorted(set(implemented) - set(pinned))
        removed = sorted(set(pinned) - set(implemented))
        if added or removed:
            listing = "; ".join(
                [
                    *(f"{f} is implemented but not pinned" for f in added[:5]),
                    *(f"{f} is pinned but gone" for f in removed[:5]),
                ]
            )
            raise IdentityMismatchError(
                f"{self._where}: the server's features differ from features_dir: {listing}", hint=refetch
            )
        for fqi in sorted(pinned):
            text = await client.get_feature_definition(fqi)
            if _canonical(str(text), f"the server's definition of {fqi}") != pinned[fqi].canonical:
                raise IdentityMismatchError(
                    f"{self._where}: the server's definition of {fqi} differs from {pinned[fqi].path.name}",
                    hint=refetch,
                )

    async def _metadata_inputs(self) -> dict[str, Any]:
        opts = self.options
        values: dict[str, Any] = dict(opts.metadata)
        for key, path in opts.metadata_files.items():
            secret = self._read_file(path, f"metadata_files[{key}]").decode("utf-8", "replace").rstrip("\r\n")
            values[key] = secret
            if len(secret) >= 4 and secret not in self._secrets:
                self._secrets.append(secret)
        return values

    def _read_file(self, path: Path, what: str) -> bytes:
        try:
            return path.read_bytes()
        except OSError as exc:
            raise ConfigurationError(
                f"{self._where}: cannot read {what} {str(path)!r}: {exc.strerror}",
                hint="Check that the file exists and that labmux may read it.",
            ) from None

    async def _metadata_object(self, client: Any, key: str, value: Any) -> Any:
        feature_id, _, metadata_id = key.partition(".")
        pf = next(pf for pf in self.features if pf.identifier == feature_id)
        cls = client.get_metadata(f"{pf.fqi}/Metadata/{metadata_id}")
        try:
            node = _schema(cls.data_type, self.options.max_binary_bytes)
            from jsonschema import Draft202012Validator

            if not Draft202012Validator(node).is_valid(value):
                raise ValueError("wrong type")
            native = _to_native(cls.data_type, value, key, self.options.max_binary_bytes)
            return await cls.from_native(client, native)
        except Exception:  # never echo the value: it may be a secret
            raise ConfigurationError(
                f"{self._where}: the configured value of metadata {key} does not fit its SiLA data type",
                hint=f"Read the definition of {key} in {pf.path.name}.",
            ) from None

    @staticmethod
    def _metadata_key(metadata_cls: Any) -> str:
        fqi = str(metadata_cls.fully_qualified_identifier())
        parts = fqi.split("/")
        return f"{parts[2]}.{parts[-1]}"

    async def on_disconnect(self) -> None:
        client, self._client = self._client, None
        watcher, self._watcher = self._watcher, None
        if watcher is not None:
            # Not waited for: gRPC ends a wait on a channel only when it has let go of the channel's
            # last call, which can be well after the channel was closed.
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        if client is not None:
            await self._close(client)

    @staticmethod
    async def _close(client: Any) -> None:
        with contextlib.suppress(Exception):  # shutdown must complete
            await client.close()

    # ------------------------------------------------------------------
    # calls

    async def precheck(self, command: str, params: Mapping[str, Any]) -> None:
        member = self._members.get(command)
        if member is not None and self._client is not None:
            self._metadata_for(member.key, member.fqi)

    def _metadata_for(self, key: str, fqi: str) -> list[Any]:
        needed = self._needs.get(fqi, [])
        configured = {self._metadata_key(type(m)): m for m in self._metadata_values}
        missing = [name for name in needed if name not in configured]
        if missing:
            raise ConfigurationError(
                f"{self.id}: {key} needs SiLA metadata {', '.join(missing)}, which is not configured; "
                "nothing was sent",
                hint="Only an operator can provide metadata (options metadata / metadata_files); callers cannot "
                "pass it as a parameter.",
            )
        return [configured[key] for key in needed]

    def _text(self, exc: BaseException) -> str:
        message = getattr(exc, "message", None) or str(exc) or type(exc).__name__
        return clean_text(message, 500, secrets=self._secrets)

    def _limits(self) -> tuple[int, int, Sequence[str]]:
        return self.options.max_binary_bytes, self.options.max_text_chars, self._secrets

    def _connected(self) -> Any:
        if self._client is None:
            raise CommunicationError(
                f"{self.id}: not connected to the SiLA server", hint="Reconnect the device."
            )
        return self._client

    def _reader(self, name: str) -> Any:
        async def read() -> Any:
            member = self._members[name]
            if self.simulated:
                return _placeholder(member.schema)
            client = self._connected()
            await self._ensure_current(client)
            metadata = self._metadata_for(member.key, member.fqi)
            before = self._drops
            try:
                value = await client.get_property(member.fqi).read(
                    metadata=metadata, timeout=self.options.call_timeout_s * 1000
                )
                result = _to_json(member.sila.data_type, value, self._limits())
            except _TooLargeError as exc:
                raise DeviceError(
                    f"{self.id}.{name}: the value has {exc.size} bytes, more than max_binary_bytes"
                ) from None
            except Exception as exc:
                raise self._error(exc, member, sent=False) from None
            self._same_connection(before, f"{self.id}: {member.key}", sent=False)
            return result

        return read

    def _handler(self, name: str) -> Any:
        async def run(params: dict[str, Any]) -> Any:
            member = self._members[name]
            sila_args = {
                identifier: _to_native(
                    member.sila.parameters[identifier].data_type,
                    params[snake],
                    snake,
                    self.options.max_binary_bytes,
                )
                for snake, identifier in member.params.items()
            }
            issues = (await member.sila.check_parameters(sila_args)).issues
            if issues:
                problems = [
                    {
                        "param": _snake(str(i.path[0])) if i.path else None,
                        "rule": "sila",
                        "message": self._text(i.message),
                    }
                    for i in issues
                ]
                raise InvalidParametersError(
                    f"invalid parameters for {self.id}.{name}: "
                    + "; ".join(f"{p['param']}: {p['message']}" for p in problems),
                    hint="Nothing was sent. Fix the values and try again.",
                    details={"violations": problems},
                )
            if self.simulated:
                return await self._simulate(member)
            client = self._connected()
            if member.key not in self.options.stop_commands:  # a stop is not held back, here as in stop()
                await self._ensure_current(client)
            metadata = self._metadata_for(member.key, member.fqi)
            if member.observable:
                return await self._run_observable(client, member, sila_args, metadata)
            if member.acting and member.key not in self.options.stop_commands:
                self._lingering.add(member.key)
            before = self._drops
            try:
                responses = await client.get_command(member.fqi).execute(sila_args, metadata=metadata)
            except Exception as exc:
                raise self._error(exc, member, sent=True) from None
            self._same_connection(before, f"{self.id}: {member.key}", sent=True)
            return self._result(member, responses)

        return run

    def _result(self, member: _Member, responses: Any) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for snake, identifier in _names(member.sila.responses, "response").items():
            try:
                out[snake] = _to_json(
                    member.sila.responses[identifier].data_type, responses[identifier], self._limits()
                )
            except _TooLargeError as exc:
                raise DeviceError(
                    f"{self.id}: {member.key} ran, but its response field {snake} has {exc.size} bytes, more "
                    "than max_binary_bytes; the result is not shown",
                    hint="The command has acted. Do not repeat it; an operator can raise max_binary_bytes.",
                ) from None
            except (KeyError, TypeError, AttributeError):
                raise DriverError(
                    f"{self.id}: {member.key} ran, but the server's response lacks or garbles {snake}",
                    hint="The command has probably acted. Read the device's properties; do not repeat it.",
                ) from None
        return out

    async def _simulate(self, member: _Member) -> dict[str, Any]:
        if member.observable:
            for step in range(1, 11):
                await asyncio.sleep(0.1 / self.options.time_scale)
                report_progress(step / 10, "simulated")
        return dict(_placeholder(member.result))

    async def _run_observable(
        self, client: Any, member: _Member, args: dict[str, Any], metadata: list[Any]
    ) -> dict[str, Any]:
        sila = _sila()
        what = f"{self.id}: {member.key}"
        before = self._drops
        try:
            execution = await client.get_command(member.fqi).execute(args, metadata=metadata)
            self._same_connection(before, what, sent=True)
        except asyncio.CancelledError:
            # Interrupted before the answer: the server may have started it all the same, and
            # without the execution's id nothing can follow it or cancel it alone.
            self._unconfirmed.add(member.key)
            raise
        except LabmuxError:  # started, but perhaps by a server that was never compared
            self._unconfirmed.add(member.key)
            raise
        except Exception as exc:
            # Only an error the server answered with says that nothing was started.  (The library
            # itself raises InvalidCommandExecutionUUID when a server hands out an id twice.)
            answered = isinstance(exc, sila.SiLAError) and not isinstance(
                exc, (sila.SiLAConnectionError, sila.InvalidCommandExecutionUUID)
            )
            if not answered:
                self._unconfirmed.add(member.key)
            raise self._error(exc, member, sent=True) from None
        uuid = clean_text(execution.command_execution_uuid, 64)
        self._running[uuid] = (member.key, execution)
        whereabouts = (
            "The server may still be running it. Read the device's properties to find out; stop_device "
            "makes labmux try to cancel it. Do not send the command again until you know."
        )
        try:
            await self._follow(client, execution)
            if not execution.done:
                raise OutcomeUnknownError(
                    f"{what}: outcome unknown: the server stopped reporting on the execution before it "
                    "reported its end",
                    hint=whereabouts,
                    details={"outcome": "unknown"},
                )
            responses = await execution.get_responses()
        except asyncio.CancelledError:
            await asyncio.shield(self._cancel_execution(client, execution))
            raise
        except OutcomeUnknownError:
            raise
        except Exception as exc:
            if execution.done:  # the server reported its end: only then is it off the books
                self._running.pop(uuid, None)
                raise self._error(exc, member, sent=True) from None
            if isinstance(exc, sila.SiLAConnectionError):
                self._drops += 1
                raise OutcomeUnknownError(
                    f"{what}: outcome unknown: the command was started, but the connection to the server "
                    f"was lost while it ran ({self._text(exc)})",
                    hint=whereabouts,
                    details={"outcome": "unknown"},
                ) from None
            raise self._error(exc, member, sent=True) from None
        self._running.pop(uuid, None)
        return self._result(member, responses)

    async def _follow(self, client: Any, execution: Any) -> None:
        """Pass the server's status on as progress until its status stream ends.

        A stream can stay silent for a long step - or because the connection
        died without a word (a pulled cable sends no goodbye, and nothing is
        being sent that would notice).  So when nothing has come for
        ``call_timeout_s``, the server is asked a question; no answer ends the
        wait with the connection error.
        """
        sila = _sila()
        quiet = self.options.call_timeout_s
        stream = await execution.subscribe_status()
        while True:
            try:
                async with asyncio.timeout(quiet) as silence:
                    info = await anext(stream)
            except StopAsyncIteration:
                return
            except TimeoutError:
                if not silence.expired():
                    raise
                try:
                    await client.get_server_uuid(timeout=quiet * 1000)
                except sila.SiLAConnectionError:
                    raise
                except Exception:  # it answered, in whatever form: the connection is alive
                    pass
                continue
            progress = float(_value(execution.progress) or 0.0)
            status = _STATUS.get(int(info.status), "unknown")
            report_progress(progress if 0.0 <= progress <= 1.0 else None, f"SiLA status: {status}")

    async def _ended(self, executions: Sequence[Any], within_s: float) -> None:
        """Wait, at most ``within_s``, for the server to report the end of every execution given."""
        for _ in range(math.ceil(within_s / 0.02)):  # the library offers no event for this
            if all(e.done for e in executions):
                return
            await asyncio.sleep(0.02)

    async def _cancel_execution(self, client: Any, execution: Any) -> None:
        """Ask the server to cancel one execution and give it ``cancel_wait_s`` to report the end.

        What came of it is reported by the ``stop()`` that the lab calls next:
        an execution whose end the server has not reported makes it try again
        and, failing that, raise.
        """
        if self._cancel is None:
            return
        key, fqi = _CANCEL_COMMAND
        with contextlib.suppress(Exception):  # not confirmed: stop() tries again and reports
            await client.get_command(fqi).execute(
                {"CommandExecutionUUID": str(execution.command_execution_uuid)},
                metadata=self._metadata_for(key, fqi),
                timeout=self.options.stop_call_timeout_s * 1000,
            )
            await self._ended([execution], self.options.cancel_wait_s)

    def _still_running(self) -> list[str]:
        """Commands with an execution whose end the server has not reported (the others are dropped)."""
        for uuid in [uuid for uuid, (_, execution) in self._running.items() if execution.done]:
            del self._running[uuid]
        return sorted({key for key, _ in self._running.values()})

    # ------------------------------------------------------------------
    # stop

    async def stop(self) -> None:
        """Cancel what runs (cancel controller), call the stop commands; raise unless confirmed.

        Returns normally only when every step was confirmed by the server and
        nothing labmux sent may still be acting.  Every request has its own
        short time limit (``stop_call_timeout_s``), so that a step that gets no
        answer cannot keep the next one from being sent.  The steps - the
        cancel controller's ``CancelAll``, each stop command, the wait for the
        cancelled executions to end - share nine tenths of the time the lab
        gives a stop (:attr:`~labmux.device.Device.stop_timeout_s`): a step
        gets at most its share of what is left, so that every one is sent and
        stop() reports what came of them before the lab stops waiting.  See
        the module docstring.
        """
        if self.simulated:
            return
        person = (
            "A person must check the instrument now and stop it there (its own stop button or power "
            "switch) if it is still running. labmux cannot confirm it from software."
        )
        client = self._client
        if client is None:
            open_ends = sorted({*self._still_running(), *self._unconfirmed, *self._lingering})
            if not open_ends:
                return  # nothing labmux sent can be acting
            raise DeviceError(
                f"{self.id}: not connected to the SiLA server, so nothing could be stopped; "
                f"{', '.join(open_ends)} may still be acting",
                hint=person,
            )
        problems: list[str] = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 0.9 * self.stop_timeout_s
        steps = len(self._stop_calls) + (2 if self._cancel is not None else 0)

        def share_s() -> float:
            """This step's time limit: its share of what is left, at most ``stop_call_timeout_s``."""
            nonlocal steps
            left = max(deadline - loop.time(), 0.0) / max(steps, 1)
            steps -= 1
            return max(min(self.options.stop_call_timeout_s, left), _STOP_STEP_LEAST_S)

        cancelled = False
        if self._cancel is not None:
            key, fqi = _CANCEL_ALL
            try:
                await client.get_command(fqi).execute(
                    {}, metadata=self._metadata_for(key, fqi), timeout=share_s() * 1000
                )
                cancelled = True
            except Exception as exc:
                self._drops += 1  # whatever answers next is compared with the pinned definitions first
                problems.append(f"the cancel controller refused or did not answer: {self._text(exc)}")
        failed = False
        for key, fqi in self._stop_calls:
            try:
                metadata = self._metadata_for(key, fqi)
                await client.get_command(fqi).execute({}, metadata=metadata, timeout=share_s() * 1000)
            except Exception as exc:  # each step is reported; none may keep the others from running
                failed = True
                self._drops += 1
                problems.append(f"{key} failed: {self._text(exc)}")
        if self._stop_calls and not failed:
            self._lingering.clear()
        if cancelled:
            # The answer to CancelAll is a claim; the end of each execution, reported by the server
            # itself (the standard demands it), is the confirmation.
            await self._ended([e for _, e in self._running.values()], share_s())
            self._unconfirmed.clear()  # no execution id, so nothing to wait for: the answer is all there is
        running = self._still_running()
        if running and cancelled:
            problems.append(
                "the cancel controller answered, but the server has not reported the end of: "
                + ", ".join(running)
            )
        elif running:
            problems.append(f"still running and not cancelled: {', '.join(running)}")
        if self._unconfirmed:
            problems.append(
                f"{', '.join(sorted(self._unconfirmed))} may have been started (its start was never answered) "
                "and nothing could cancel it"
            )
        if self._lingering and not self._stop_calls:
            problems.append(
                f"{', '.join(sorted(self._lingering))} may still be acting and this device has no stop command"
            )
        if problems:
            raise DeviceError(
                f"{self.id}: the SiLA server did not confirm a safe state: {'; '.join(problems)}", hint=person
            )

    def _command_fqi(self, key: str) -> str:
        feature_id, _, command_id = key.partition(".")
        pf = next(pf for pf in self.features if pf.identifier == feature_id)
        return f"{pf.fqi}/Command/{command_id}"

    def _error(self, exc: Exception, member: _Member, *, sent: bool) -> LabmuxError:
        sila = _sila()
        text = self._text(exc)
        what = f"{self.id}: {member.key}"
        if isinstance(exc, sila.SiLAConnectionError):
            self._drops += 1  # whatever answers next is compared with the pinned definitions first
        if isinstance(exc, _download_refused()):
            return DeviceError(
                f"{what}: the server announced a binary value of {text} bytes, more than max_binary_bytes "
                f"({self.options.max_binary_bytes}); it was not downloaded",
                hint=("The command has acted; do not repeat it. " if sent else "")
                + "An operator can raise max_binary_bytes.",
            )
        if isinstance(exc, sila.ValidationError):
            return InvalidParametersError(
                f"{what}: the server refused the parameters: {text}", hint="Nothing was done."
            )
        if isinstance(exc, sila.DefinedExecutionError):
            identifier = clean_text(getattr(exc, "identifier", "") or type(exc).__name__, 100)
            return DeviceError(
                f"{what} failed: {identifier}: {text}",
                device_code=identifier,
                hint="This is an error the SiLA feature defines. Read the device's properties to see its state "
                "before trying anything else.",
            )
        if isinstance(exc, sila.SiLAConnectionError) and sent:
            return OutcomeUnknownError(
                f"{what}: outcome unknown: the request was sent but no answer came ({text})",
                hint="The server may or may not have acted. Read the device's properties to find out; do not "
                "send the command again until you know.",
                details={"outcome": "unknown"},
            )
        if isinstance(exc, sila.SiLAConnectionError):
            return CommunicationError(
                f"{what}: {text}", hint="Check that the SiLA server is running and reachable."
            )
        if isinstance(exc, sila.UndefinedExecutionError):
            return DeviceError(
                f"{what} failed with an error the feature does not define: {text}",
                hint="The server's state is unknown. Read the device's properties; do not repeat the call blindly.",
            )
        if isinstance(exc, sila.SiLAError):
            return DeviceError(
                f"{what}: the SiLA server refused the call: {text}",
                hint="Read the device's properties before trying again.",
            )
        if isinstance(exc, (sila.DecodeError, sila.ConversionError)):
            # The library could not turn the server's answer into what the pinned definition declares.
            acted = (
                "The command has probably acted: do not repeat it; read the device's properties. "
                if sent
                else ""
            )
            return DeviceError(
                f"{what}: the server answered, but its answer does not fit the pinned definition: {text}",
                hint=f"{acted}If the server's software has changed, fetch its definitions again and review them.",
            )
        if sent:
            return OutcomeUnknownError(
                f"{what}: outcome unknown: the SiLA library failed after the request was sent "
                f"({type(exc).__name__}: {text})",
                hint="Read the device's properties to find out what happened; do not send the command again "
                "until you know. Report this to the labmux maintainers.",
                details={"outcome": "unknown"},
            )
        return DriverError(f"{what}: the SiLA library failed: {type(exc).__name__}: {text}")


# --------------------------------------------------------------------------
# fetching definitions (the operator's command)


async def download_features(
    host: str, port: int, *, ca_pem: bytes | None, timeout_s: float = 10.0
) -> tuple[dict[str, str], dict[str, str]]:
    """Ask a server for its identity and every feature definition: ``(identity, {fqi: xml})``.

    ``ca_pem`` ``None`` means plaintext.  Every definition must pass the same
    checks as a pinned file before anything is returned.
    """
    sila = _sila()
    if ca_pem is not None and _PEM_CERTIFICATE not in ca_pem:
        raise ConfigurationError(
            "the CA given for the server holds no PEM certificate",
            hint="Give the server's CA certificate, or its self-signed certificate, in PEM form.",
        )
    client = _new_client(host, port, ca_pem, timeout_s)
    try:
        await client.open(timeout=timeout_s * 1000, sync=False)
        identity = await _identity_of(client, ("server_name", "server_uuid", "server_version"))
        fqis = [str(f) for f in await client.get_implemented_features()]
        if len(fqis) > MAX_FEATURES:
            raise ConfigurationError(
                f"the server reports {len(fqis)} features; at most {MAX_FEATURES} are accepted"
            )
        texts: dict[str, str] = {}
        for fqi in fqis:
            if not _FQI.match(fqi):
                raise ConfigurationError(
                    f"the server reports a malformed feature id {clean_text(fqi, 120)!r}"
                )
            texts[fqi] = str(await client.get_feature_definition(fqi))
            _canonical(texts[fqi], fqi)
    except LabmuxError:
        raise
    except sila.SiLAConnectionError:
        raise CommunicationError(
            f"no SiLA 2 server answered at {host}:{port} within {timeout_s:g} s",
            hint="Not reachable, or the TLS settings do not match (--ca-file / --insecure).",
        ) from None
    except sila.SiLAError as exc:
        raise CommunicationError(f"the server at {host}:{port} failed: {clean_text(exc, 300)}") from None
    except Exception as exc:  # the library gave up on something the server sent
        raise CommunicationError(
            f"a reply of the server at {host}:{port} could not be read "
            f"({type(exc).__name__}: {clean_text(exc, 300)})",
            hint="The server sent something that fits neither the SiLA standard nor its own definitions.",
        ) from None
    finally:
        await Sila2Device._close(client)
    return identity, texts


async def _identity_of(client: Any, names: Sequence[str], secrets: Sequence[str] = ()) -> dict[str, str]:
    """What the server says about itself, cleaned; a value in a form the standard forbids is left out.

    The library refuses such a value (a server type or vendor URL that breaks
    its pattern).  That is no reason to refuse the server: a ``server_uuid``
    that the configuration pins but that cannot be read keeps the device out
    of service all the same.
    """
    sila = _sila()
    identity: dict[str, str] = {}
    for name in names:
        try:
            value = await getattr(client, f"get_{name}")()
        except sila.SiLAConnectionError:
            raise
        except Exception:
            continue
        identity[name] = clean_text(value, 200, secrets=secrets)
    return identity


def write_features(out: Path, identity: Mapping[str, str], texts: Mapping[str, str]) -> list[str]:
    """Write downloaded definitions, one file per feature, into a new directory; return a report.

    Nothing is written unless every definition passes the checks of a pinned
    file and describes the feature the server reported it for.
    """
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ConfigurationError(
            f"{out} exists and is not an empty directory", hint="Choose a new directory."
        )
    files: dict[str, str] = {}
    for fqi, text in texts.items():
        if not _FQI.match(fqi):
            raise ConfigurationError(f"malformed feature id {clean_text(fqi, 120)!r}")
        described = str(_read_definition(text, fqi)[3].fully_qualified_identifier)
        if described != fqi:
            raise ConfigurationError(
                f"the server reports the feature {fqi}, but the definition it sends for it describes "
                f"{clean_text(described, 300)}",
                hint="Server and definition contradict each other. Nothing was written.",
            )
        originator, category, identifier, version = fqi.split("/")
        name = f"{originator}_{category}_{identifier}_{version}.sila.xml"
        if name.lower() in {other.lower() for other in files}:
            raise ConfigurationError(f"two features would be written to the same file, {name}")
        files[name] = text
    if not files:
        raise ConfigurationError("there are no feature definitions to write")
    try:
        out.mkdir(parents=True, exist_ok=True)
        for name, text in files.items():
            (out / name).write_text(text, encoding="utf-8")
    except OSError as exc:
        raise ConfigurationError(f"cannot write the definitions to {out}: {exc.strerror}") from None
    uuid = identity.get("server_uuid", "?")
    lines = [f"server: {identity.get('server_name')} (uuid {uuid}, version {identity.get('server_version')})"]
    for pf in load_pinned_features(out):
        lines.append(f"{pf.fqi}{'  [core: never offered to callers]' if pf.core else ''}  -> {pf.path.name}")
        for cid, command in pf.feature.commands.items():
            kind = "observable command" if command.observable else "command"
            lines.append(f"    {kind} {pf.identifier}.{cid}: {clean_text(command.description, 100)}")
        for prop_id, prop in pf.feature.properties.items():
            lines.append(f"    property {pf.identifier}.{prop_id}: {clean_text(prop.description, 100)}")
        lines += [f"    metadata {pf.identifier}.{metadata_id}" for metadata_id in pf.feature.metadata]
        lines += [f"    note: {note}" for note in pf.notes]
    lines += _preview(out)
    lines.append(
        f"Review every file in {out} before naming it as features_dir, and pin the server in the lab "
        f"configuration with identity: {{server_uuid: {uuid}}}."
    )
    return lines


def _preview(features_dir: Path) -> list[str]:
    """What labmux would offer from these files with default options, and the lint findings."""
    pinned = load_pinned_features(features_dir)
    preview = {
        "host": "preview",
        "port": 1,
        "features_dir": str(features_dir),
        "tls": False,
        "no_software_stop": all(pf.fqi != CANCEL_CONTROLLER for pf in pinned),
    }
    try:
        device = Sila2Device("preview", options=preview, simulated=True)
    except ConfigurationError as exc:
        return [f"labmux cannot offer these features as they are: {exc}"]
    lines = ["labmux would offer (default options):"]
    lines += [
        f"    command {name} (risk {spec.risk.label})" for name, spec in sorted(device.commands.items())
    ]
    lines += [f"    property {name}" for name in sorted(device.properties)]
    lines += [f"    note: {note}" for note in device.notes_for_operator]
    lines += [f"    lint: {finding}" for finding in device.findings]
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m labmux.drivers.sila2_bridge fetch --host H --port P (--ca-file F | --insecure) --out DIR``."""
    parser = argparse.ArgumentParser(prog="python -m labmux.drivers.sila2_bridge")
    commands = parser.add_subparsers(dest="command", required=True)
    fetch = commands.add_parser("fetch", help="download a server's feature definitions for review")
    fetch.add_argument("--host", required=True)
    fetch.add_argument("--port", required=True, type=int)
    security = fetch.add_mutually_exclusive_group(required=True)
    security.add_argument("--ca-file", type=Path, help="PEM file with the server's CA or certificate")
    security.add_argument("--insecure", action="store_true", help="plaintext (isolated networks only)")
    fetch.add_argument("--out", required=True, type=Path, help="a new, empty directory")
    fetch.add_argument("--timeout", type=float, default=10.0, help="seconds (default 10)")
    args = parser.parse_args(argv)
    try:
        if args.out.exists() and (not args.out.is_dir() or any(args.out.iterdir())):
            raise ConfigurationError(f"{args.out} exists and is not an empty directory")
        ca_pem = _read_ca(args.ca_file, "--ca-file") if args.ca_file else None
        download = download_features(args.host, args.port, ca_pem=ca_pem, timeout_s=args.timeout)
        identity, texts = asyncio.run(download)
        print("\n".join(write_features(args.out, identity, texts)))
    except (LabmuxError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
