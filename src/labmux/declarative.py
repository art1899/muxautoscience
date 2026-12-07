"""Declarative drivers: an instrument described in a YAML file instead of Python.

Most bench instruments - balances, stirrers, hotplates, pumps, baths, power
supplies - speak a line-based ASCII protocol that their manual documents in a
few pages.  The person holding that manual is usually a scientist, not a
Python developer.  A *driver file* lets them put such an instrument behind
labmux's standard interface by describing the mapping between a capability's
commands and the wire messages::

    labmux_driver: 1
    driver: acme.thermo_bath
    description: Refrigerated circulating bath (RS-232).
    capabilities: [temperature_control]
    commands:
      set_temperature: {send: "SS {temperature_c:.2f}"}
    ...

The guide for authors is ``docs/declarative-drivers.md``; this docstring is
about how the loader is built and why.

**A file is data, never code.**  Nothing in a file is executed, imported or
used to open other files.  Templates and conditions are a tiny expression
language (numbers, names, arithmetic, comparisons, ``and``/``or``/``not``,
``a if c else b`` and six functions) checked node by node with :mod:`ast` and
evaluated by an interpreter in this module - never with ``eval``.  Every value
that reaches the wire is either a number formatted here, a word the file
itself wrote (``map:``), a choice from a closed list, or text of bounded
length that matches a pattern the file gave; what kind a value is, is decided
from its declared type and from where it flows, never from how an expression
is spelled.  Every rendered message is refused before anything is sent if a
substituted value holds a control character or one of the file's separators
(``transport.forbidden_in_values``).  Replies are hostile input too: their
length is bounded, patterns are anchored, compiled at load time and built so
that matching cannot backtrack (the time to match grows with the length of
the reply, not with a power of it), text taken from a reply is made printable
before it leaves the driver, and nothing read from a reply can change what is
sent next except through an ``until:`` condition.  YAML's own surprises - merge
keys, numbers that are not written the way they are meant, keys that differ
only in spelling - are refused when the file is parsed.

**A file cannot make labmux less safe than the capability says.**  The
generated class subclasses the capability classes it implements, so the
parameter schemas, units, risks, escalations and stop flags come from the
capability definitions; the file can only raise risks, narrow limits and add
escalations, and each attempt to do otherwise is a load error.  That includes
the indirect ways: an extension may not send what a capability command sends
under limits; a ``risk: safe`` command and an extension property, which run
unapproved even during an emergency stop, may send only messages the file's
own protocol rule (``transport.queries_end_with``) marks as queries; no
reading (any property, the identity and error-queue queries) may be a
message the file uses to act; a ``stop: true`` extension sends only what the
``stop:`` section sends; and a parameter whose value can reach no message
and no result is an error instead of a silently ignored promise.  A file
whose commands act on hardware must say how to stop it (``stop:``), with
messages that are really sent, replies that are really checked by checks
that can fail, and within a time the lab's stop limit leaves room for.  The
maturity is ``experimental`` unless whoever loads the file accepts the
file's own claim (``accept_maturity``).

**A command that fails half-way is not left half-done.**  State kept with
``set:`` becomes real only when the whole command succeeded; when an acting
command fails after it wrote to the instrument, the stop steps (or the
command's own ``on_failure:`` steps) are sent and the error says so.  The
same happens when a command is cancelled, also while a failure is being
handled.

**A reply is accepted only as the answer to the request it answers.**  A
stream pairs replies with requests by order alone, and one line too many or
too few would leave every later reply one step behind.  So, on a protocol
whose instrument may answer more than queries, the driver listens after each
``send:`` for the transport's settle time (``resync_settle_s``): a line that
begins there - however late it ends - is that message's answer; an error
line is its refusal (also for the last message of a command and of a stop
section), any other line means the file is wrong about that message, and
either way the command fails before that line can answer anything else.  A
line still arriving when a query is due is read to its end and dropped, so
that its tail is not taken for the answer.  Every reply is checked inside its exchange
(``transport.exclusive()``), so a reply that does not fit ends the exchange
with an error, and the transport - which resynchronises after an exchange
that was cut short - waits for a quiet line before the next request.  What
arrived before a query was written answers nothing that is still asked and
is dropped (:meth:`StreamTransport.ask`); after a reply that never came the
driver waits out that reply's time limit.  A stop section holds the line
from its first message to its last, so that nothing comes between them, and
a property read of the same device that keeps the line gives way to it.

**Mistakes surface when the file is loaded, all at once.**  Every problem is
reported with its place in the file (``commands.set_temperature.steps[1]
.expect``, with the line number when the definition came from a file) and,
where possible, a suggestion, in one :class:`~labmux.errors.ConfigurationError`.

**Runtime shape.**  :func:`load_driver` returns a real class: a subclass of
:class:`DeclarativeDevice` and of the capability classes, with one generated
coroutine method per mapped capability member, so ``class_interface``,
``static_findings``, ``limits`` and generic twins work exactly as for a
hand-written driver.  Device-specific ``extensions:`` are registered in
``setup()`` with ``add_command`` / ``add_property``.  A run of consecutive
wire steps holds the transport (``exclusive()``) so that no other traffic can
interleave; waits and polling intervals release it, so that an emergency stop
or a property read is never stuck behind a ten-minute timed stir.  All real
time passes through :meth:`DeclarativeDevice._sleep` and is measured with
:meth:`DeclarativeDevice._now`, which tests replace.

The ``checks:`` of a file are the manual's example exchanges as executable
tests; :func:`run_checks` replays them against a scripted emulator, and
``python -m labmux.declarative check FILE`` does the same from a terminal.
"""

from __future__ import annotations

import ast
import asyncio
import codecs
import contextlib
import dataclasses
import decimal
import difflib
import fnmatch
import inspect
import itertools
import logging
import math
import re
import string
import sys
import time
import warnings
from collections.abc import Callable, Hashable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import yaml
from jsonschema import Draft202012Validator
from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, SecretStr, create_model

from labmux.capability import capability_spec, class_interface, is_capability_definition
from labmux.device import RESERVED_NAMES, Device
from labmux.errors import (
    CommandTimeoutError,
    CommunicationError,
    ConfigurationError,
    DeviceBusyError,
    DeviceError,
    DriverError,
    IdentityMismatchError,
    InterlockError,
    InvalidParametersError,
    LabmuxError,
    error_to_dict,
)
from labmux.jobs import report_progress
from labmux.model import CommandSpec, DeviceState, Escalation, Maturity, PropertySpec, Risk
from labmux.schema import annotate_units, narrow_params, remove_params
from labmux.transports.base import StreamTransport
from labmux.transports.emulated import EmulatedTransport, Emulator

__all__ = [
    "FORMAT_VERSION",
    "CheckResult",
    "DeclarativeDevice",
    "capability_outline",
    "driver_json_schema",
    "load_driver",
    "load_driver_file",
    "main",
    "run_checks",
]

log = logging.getLogger(__name__)

#: The version of the file format this module reads (``labmux_driver: 1``).
FORMAT_VERSION = 1

# -- bounds --------------------------------------------------------------------
# Generous for any real instrument, small enough that a hostile file or reply
# cannot make the loader or a driver slow or large.
_MAX_FILE_BYTES = 256 * 1024
_MAX_YAML_NODES = 20_000
_MAX_DEPTH = 32
_MAX_EXPR_CHARS = 200
_MAX_EXPR_NODES = 60
_MAX_PATTERN_CHARS = 300
_MAX_MESSAGE_CHARS = 512
_DEFAULT_MAX_REPLY = 512
_NUMBER_LIMIT = 1e18
_MAX_WAIT_S = 604_800.0
_MAX_STEPS = 64
_SHOWN_CHARS = 120
#: The longest text a caller or a site may give for a text parameter or option
#: unless the file says otherwise (``max_length:``); checked before any pattern.
_MAX_TEXT_CHARS = 256
#: The longest a number may be once it is written into a message.
_MAX_FIELD_CHARS = 40
#: The most digits of a whole number read from a reply (``{name:d}``).
_MAX_DIGITS = 20
_MAX_ERROR_CHARS = 600
_MAX_REPEAT = 1000
# -- the stop section's time budget ---------------------------------------------
# The lab gives a device ``stop_timeout_s`` (10 s by default) to stop.  A stop
# section must fit well inside it, with room for the line to be resynchronised
# first and for the error queue to be read afterwards.
#: The longest a stop step may wait for one reply.
_STOP_REPLY_MAX_S = 2.0
#: The longest all the waits of a stop section may take together.
_STOP_WAIT_MAX_S = 1.0
#: The longest the waits and reply time limits of a stop section may add up to.
_STOP_BUDGET_S = 4.0
#: The longest reading the error queue after the stop steps may take.
_STOP_DRAIN_S = 1.5
#: After a reply that did not come in time the driver listens until the line has
#: been silent for that reply's time limit, but never longer than this (and
#: before a stop query, this) - a late reply must not be taken for the next one.
_LATE_QUIET_MAX_S = 2.0
_LATE_QUIET_STOP_S = 0.5
#: How long a stop lets a property read of the same device that holds the line
#: finish before it interrupts it.
_STOP_READ_GRACE_S = 0.5
#: After a ``send:`` the driver listens for an answer for the transport's
#: ``resync_settle_s`` (the protocol's settle time; this is the transport's own
#: default), but never longer than ``_LATE_QUIET_MAX_S`` - or, in a stop
#: section, ``_LATE_QUIET_STOP_S``.
_DEFAULT_SETTLE_S = 0.2
#: The most messages of a file that are compared pairwise for the rule that an
#: extension must not send what a capability command sends (in automaton steps).
_COINCIDE_BUDGET = 400_000
#: The most expression evaluations a file may cost for deciding which names can
#: change a value (see ``_Reader.reaching``) and whether a stop check can fail.
_PROBE_BUDGET = 200_000
#: Replies a stop query's expect: must reject at least one of (an empty line
#: is left out: a pattern that rejects only that still accepts every answer).
_PROBE_REPLIES: tuple[str, ...] = (
    "0",
    "1",
    "-1",
    "OK",
    "ok",
    "ERR 7",
    "E07",
    "-85",
    "?",
    "!",
    "#",
    "@",
    "NAK",
    "BUSY",
    "FAULT 12",
    "9.91E37",
    '0,"No error"',
    '-222,"Data out of range"',
    "60.0 1",
    "ON",
    "OFF",
    "garbage reply",
    "x" * 60,
)
#: An expect: must reject one of the probe replies at most this long: refusals are
#: short ('ERR 7', '-85', 'NAK'), and a pattern that rejects only long lines
#: ('/.{0,40}/') would still take any of them for a confirmation.
_PROBE_SHORT = 24
#: Values tried for a name of each kind in those decisions: zero, signs,
#: fractions, bit patterns, and sizes from small to beyond any setpoint.
_PROBE_INTEGERS: tuple[int, ...] = (0, 1, -1, 2, 3, 7, 10, 100, -100, 255, 4095, 65535, 1_000_000, 2**31 - 1)
_PROBE_NUMBERS: tuple[float, ...] = (0.0, 1.0, -1.0, 0.5, -0.5, 2.0, 2.5, 7.0, 37.5, 100.0, -100.0, 1e-3, 1e6)
_PROBE_TEXTS: tuple[str, ...] = ("", "0", "1", "A", "OK", "ERR", "OFF", "ON", "x y")

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
_DRIVER_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9][a-z0-9_]*)+$")
_CAPTURE_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_SPEC_RE = re.compile(
    r"(?P<align>[<>^=])?(?P<sign>[+\- ])?(?P<zero>0)?(?P<width>[1-9][0-9]?)?"
    r"(?:\.(?P<precision>[0-9][0-9]?))?(?P<type>[dfFeEgGxX%])?\Z"
)
_FLOAT_RE = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
_INT_RE = r"[+-]?[0-9]+"
_HEX_RE = r"(?:0[xX])?[0-9A-Fa-f]+"
_DEFAULT_FORBIDDEN = "\r\n;"
#: The functions of the expression language: name -> (fewest, most) arguments.
_FUNCTIONS: dict[str, tuple[int, int]] = {
    "abs": (1, 1),
    "bit": (2, 2),
    "int": (1, 2),
    "max": (1, 4),
    "min": (1, 4),
    "round": (1, 2),
}
_CONSTANT_NAMES: dict[str, Any] = {"true": True, "false": False, "null": None, "none": None}
_RISKS = ("safe", "low", "moderate", "high")
_TYPES = ("number", "integer", "boolean", "string")
_MATURITY_RANK = {Maturity.EXPERIMENTAL: 0, Maturity.COMMUNITY: 1, Maturity.VERIFIED: 2}
#: What ``int(text, base)`` reads, per base.
_BASE_RE: dict[int, re.Pattern[str]] = {
    2: re.compile(r"[+-]?(?:0[bB])?[01]{1,62}\Z"),
    8: re.compile(r"[+-]?(?:0[oO])?[0-7]{1,20}\Z"),
    10: re.compile(r"[+-]?[0-9]{1,18}\Z"),
    16: re.compile(r"[+-]?(?:0[xX])?[0-9A-Fa-f]{1,15}\Z"),
}


def _clean(text: str) -> str:
    """``text`` with every control and non-ASCII character written out (``\\x1b``).

    Text from an instrument ends up in terminals, logs, notebooks and prompts;
    none of them should have to trust it.
    """
    if text.isascii() and text.isprintable():
        return text
    return "".join(
        c if 32 <= ord(c) < 127 else (f"\\x{ord(c):02x}" if ord(c) < 256 else f"\\u{ord(c):04x}")
        for c in text
    )


def _show(text: object, limit: int = _SHOWN_CHARS) -> str:
    """A bounded, printable rendering of text from a reply or a file, for messages."""
    raw = str(text)
    return f"'{_clean(raw[:limit])}{'...' if len(raw) > limit else ''}'"


def _close(name: str, known: Iterable[str]) -> str:
    """``did you mean ...?`` text, or ``""``."""
    matches = difflib.get_close_matches(name, list(known), n=2, cutoff=0.6)
    return f"did you mean {' or '.join(repr(m) for m in matches)}?" if matches else ""


def _transport_type_problem(name: str) -> str:
    """Why ``name`` cannot be listed under ``transport.types`` (``""`` when it can).

    The list restricts the lab's choice (a lab that chooses another type is
    refused), so a misspelt name would make the driver unusable with a message
    that blames the lab; a plugin's type (``acme.subpipe``) counts once its
    package is installed.
    """
    from labmux.registry import registry

    if name == "http":
        return "'http' is not a stream transport; a driver file talks over serial, tcp, visa or a plugin's stream"
    if registry.has("transports", name):
        return ""
    known = [n for n in registry.names("transports") if n != "http"]
    return (
        f"{_show(name, 48)} is not a registered transport type; "
        + (_close(name, known) or f"the types are: {', '.join(known)}")
        + " (a plugin's type, such as acme.subpipe, is registered once its package is installed)"
    )


def _capability_class(cap_id: str) -> type:
    """The capability registered as ``cap_id``, or a ConfigurationError that says why there is none.

    A capability that is registered but fails to load, or is not a capability
    definition, is a fault of the package that registers it: saying that it
    does not exist (and suggesting its own name) would send the reader looking
    for a typo that is not there.
    """
    from labmux.registry import registry

    if not registry.has("capabilities", cap_id):
        known = registry.names("capabilities")
        raise ConfigurationError(
            f"there is no capability {cap_id!r}",
            hint=_close(cap_id, known) or f"The capabilities are: {', '.join(sorted(known))}.",
        )
    cls = registry.get("capabilities", cap_id)  # says which package registers it and why it failed
    if not (isinstance(cls, type) and is_capability_definition(cls)):
        raise ConfigurationError(
            f"{cap_id!r} is registered as a capability but is not a capability definition",
            hint="This is a mistake in the plugin that registers it; 'labmux plugins' names the package.",
        )
    return cls


def _mapkey(value: object) -> str:
    """The key under which a value is looked up in a ``map:`` table."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer() and abs(value) <= _NUMBER_LIMIT:
        return str(int(value))
    return str(value).strip()


def _code_key(value: object) -> str:
    """The key of an error code: numbers are compared as numbers (``02`` is ``2``)."""
    text = _mapkey(value)
    if re.fullmatch(r"[+-]?[0-9]{1,18}", text):
        return str(int(text))
    return text


def _printable(text: str) -> bool:
    return all(32 <= ord(c) < 127 for c in text)


def _usable_number(value: int | float) -> bool:
    """Finite and of a size an instrument could mean.  (``math.isfinite`` fails on huge ints.)"""
    if isinstance(value, int):
        return abs(value) <= _NUMBER_LIMIT
    return math.isfinite(value) and abs(value) <= _NUMBER_LIMIT


def _seconds(value: float) -> str:
    """A duration for a message: ``0.55``, ``3``, ``1250``."""
    return f"{value:.0f}" if value >= 100 else f"{value:.3g}"


# ==============================================================================
# expressions


class _ExprError(Exception):
    """An expression could not be evaluated with the values it was given."""


@dataclasses.dataclass(frozen=True)
class _Expr:
    text: str
    tree: ast.expr
    names: frozenset[str]

    @property
    def bare_name(self) -> str | None:
        return self.tree.id if isinstance(self.tree, ast.Name) else None


_BINOPS: dict[type[ast.operator], str] = {
    ast.Add: "+",
    ast.Sub: "-",
    ast.Mult: "*",
    ast.Div: "/",
    ast.FloorDiv: "//",
    ast.Mod: "%",
    ast.Pow: "**",
}
_CMPOPS = (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)
_ALLOWED_NODES = (
    ast.Expression,
    ast.BinOp,
    ast.UnaryOp,
    ast.BoolOp,
    ast.Compare,
    ast.IfExp,
    ast.Call,
    ast.Name,
    ast.Constant,
    ast.Load,
    ast.USub,
    ast.UAdd,
    ast.Not,
    ast.And,
    ast.Or,
    *_BINOPS,
    *_CMPOPS,
)
_EXPR_HELP = (
    "an expression may use numbers, 'quoted text', the names listed for this place, "
    "+ - * / // % **, comparisons (== != < <= > >=), and / or / not, 'a if condition else b', "
    "and the functions abs, bit, int, max, min, round"
)
_ARITY_HELP = {
    "abs": "abs(x) takes one number",
    "bit": "bit(value, n) takes a whole number and the number of the bit (0 is the lowest)",
    "int": "int(x) takes one value, int(text, base) text and a base of 2, 8, 10 or 16",
    "max": "max() takes one to four numbers",
    "min": "min() takes one to four numbers",
    "round": "round(x) takes a number, round(x, n) a number and a count of decimals",
}


def _const_expr(value: Any) -> _Expr:
    return _Expr(repr(value), ast.Constant(value=value), frozenset())


def _compile_expr(source: object) -> _Expr:
    """Check an expression from a file.  Raises ``ValueError`` with a reason for the author."""
    if isinstance(source, bool) or source is None:
        return _const_expr(source)
    if isinstance(source, (int, float)):
        if not _usable_number(source):
            raise ValueError(f"{_show(source, 40)} is not a usable number")
        return _const_expr(source + 0)  # a plain int or float, whatever subclass YAML handed over
    if not isinstance(source, str):
        raise ValueError(f"expected an expression (text), got {_describe(source)}")
    text = source.strip()
    if not text:
        raise ValueError("the expression is empty")
    if len(text) > _MAX_EXPR_CHARS:
        raise ValueError(f"the expression is longer than {_MAX_EXPR_CHARS} characters")
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"{text!r} is not a valid expression ({exc.msg}); {_EXPR_HELP}") from None
    except (ValueError, RecursionError, MemoryError, OverflowError):
        raise ValueError(f"{_show(text)} is not a valid expression") from None
    nodes = list(ast.walk(tree))
    if len(nodes) > _MAX_EXPR_NODES:
        raise ValueError(f"the expression {text!r} is too complicated (more than {_MAX_EXPR_NODES} parts)")
    callees: set[int] = set()
    names: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Attribute):
            raise ValueError(f"{text!r}: attribute access ('.') is not allowed; {_EXPR_HELP}")
        if isinstance(node, ast.Subscript):
            raise ValueError(f"{text!r}: indexing ('[...]') is not allowed; {_EXPR_HELP}")
        if not isinstance(node, _ALLOWED_NODES):
            raise ValueError(f"{text!r}: {type(node).__name__} is not allowed; {_EXPR_HELP}")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in _FUNCTIONS:
                called = node.func.id if isinstance(node.func, ast.Name) else "this"
                raise ValueError(
                    f"{text!r}: calling {called!r} is not allowed; the functions are {', '.join(_FUNCTIONS)}"
                )
            if any(isinstance(arg, ast.Starred) for arg in node.args):
                raise ValueError(f"{text!r}: '*' arguments are not allowed")
            fewest, most = _FUNCTIONS[node.func.id]
            if node.keywords or not fewest <= len(node.args) <= most:
                raise ValueError(
                    f"{text!r}: {node.func.id}() was given {len(node.args) + len(node.keywords)} "
                    f"argument(s); {_ARITY_HELP[node.func.id]}"
                )
            if node.func.id == "int" and len(node.args) == 2:
                base = node.args[1]
                if not (
                    isinstance(base, ast.Constant)
                    and isinstance(base.value, int)
                    and not isinstance(base.value, bool)
                    and base.value in _BASE_RE
                ):
                    raise ValueError(
                        f"{text!r}: the base of int(text, base) is written as a number: 2, 8, 10 or 16"
                    )
            callees.add(id(node.func))
        elif isinstance(node, ast.Constant):
            value = node.value
            if isinstance(value, str):
                if len(value) > 64 or not _printable(value):
                    raise ValueError(f"{text!r}: quoted text must be short printable ASCII")
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                if not _usable_number(value):
                    raise ValueError(f"{text!r}: the number {_show(value, 40)} is too large")
            elif value is not None and not isinstance(value, bool):
                raise ValueError(f"{text!r}: {type(value).__name__} constants are not allowed")
    for node in nodes:
        if isinstance(node, ast.Name) and id(node) not in callees:
            if node.id.startswith("_"):
                raise ValueError(f"{text!r}: names starting with '_' are not allowed")
            if node.id in _FUNCTIONS:
                raise ValueError(f"{text!r}: {node.id} is a function; call it, e.g. {node.id}(x)")
            if node.id not in _CONSTANT_NAMES:
                names.add(node.id)
    return _Expr(text, tree.body, frozenset(names))


def _truth(value: object) -> bool:
    """``when:``, ``verify:`` and friends: only ``null`` and ``false`` are false (``0`` is a value)."""
    return value is not None and value is not False


def _number(value: object, what: str) -> int | float:
    if value is None:
        raise _ExprError(f"{what} has no value (an optional parameter that was not given?)")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _ExprError(f"{what} is {_show(value, 40)}, not a number")
    if not _usable_number(value):
        raise _ExprError(f"{what} is not a finite number of a usable size")
    return value


def _bounded(value: int | float) -> int | float:
    if not _usable_number(value):
        raise _ExprError("the result is too large or not a finite number")
    return value


def _round_half_up(value: int | float, digits: int = 0) -> int | float:
    """Round the way a person does it on paper: 21.25 to one decimal is 21.3, -2.5 is -3.

    Python's ``round`` gives 21.2 and -2 (halves go to the even neighbour, and
    a float is not exactly the decimal that was written).  An instrument's
    manual means the decimal number, so the decimal number is what is rounded.
    """
    if isinstance(value, int):
        return value
    with decimal.localcontext() as context:
        context.prec = 60
        rounded = decimal.Decimal(repr(value)).quantize(
            decimal.Decimal(1).scaleb(-digits), rounding=decimal.ROUND_HALF_UP
        )
    return int(rounded) if digits == 0 else float(rounded)


def _evaluate(node: ast.expr, env: Mapping[str, Any]) -> Any:
    """Interpret a checked expression tree.  Raises :class:`_ExprError`."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in _CONSTANT_NAMES:
            return _CONSTANT_NAMES[node.id]
        return env.get(node.id)
    if isinstance(node, ast.UnaryOp):
        operand = _evaluate(node.operand, env)
        if isinstance(node.op, ast.Not):
            return not _truth(operand)
        number = _number(operand, ast.unparse(node.operand))
        return -number if isinstance(node.op, ast.USub) else number
    if isinstance(node, ast.BoolOp):
        # As in Python, the deciding operand is the result: 'volume_ml or 0' is a number.
        wanted = isinstance(node.op, ast.Or)
        chosen: Any = None
        for item in node.values:
            chosen = _evaluate(item, env)
            if _truth(chosen) is wanted:
                break
        return chosen
    if isinstance(node, ast.IfExp):
        branch = node.body if _truth(_evaluate(node.test, env)) else node.orelse
        return _evaluate(branch, env)
    if isinstance(node, ast.BinOp):
        left = _number(_evaluate(node.left, env), ast.unparse(node.left))
        right = _number(_evaluate(node.right, env), ast.unparse(node.right))
        op = _BINOPS[type(node.op)]
        try:
            if op == "+":
                return _bounded(left + right)
            if op == "-":
                return _bounded(left - right)
            if op == "*":
                return _bounded(left * right)
            if op == "/":
                return _bounded(left / right)
            if op == "//":
                return _bounded(left // right)
            if op == "%":
                return _bounded(left % right)
            if abs(right) > 64 or abs(left) > 1e6:
                raise _ExprError("'**' is limited to bases up to 1e6 and exponents up to 64")
            result: Any = left**right
            if isinstance(result, complex):
                raise _ExprError("the result is not a real number")
            return _bounded(result)
        except ZeroDivisionError:
            raise _ExprError(f"division by zero in {ast.unparse(node)}") from None
        except OverflowError:
            raise _ExprError(f"{ast.unparse(node)} is too large") from None
    if isinstance(node, ast.Compare):
        left = _evaluate(node.left, env)
        for cmp, comparator in zip(node.ops, node.comparators, strict=True):
            right = _evaluate(comparator, env)
            if not _compare(cmp, left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        args = [_evaluate(a, env) for a in node.args]
        try:
            return _call(node.func.id, args)
        except OverflowError:
            raise _ExprError(f"{ast.unparse(node)} is too large") from None
    raise _ExprError(f"cannot evaluate {type(node).__name__}")  # pragma: no cover - rejected at load


def _compare(op: ast.cmpop, left: object, right: object) -> bool:
    if isinstance(op, ast.Eq):
        return left == right
    if isinstance(op, ast.NotEq):
        return left != right
    if left is None or right is None:
        return False  # a missing value is never above or below anything
    both_numbers = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (left, right))
    both_text = isinstance(left, str) and isinstance(right, str)
    if not (both_numbers or both_text):
        raise _ExprError(f"cannot compare {_show(left, 30)} with {_show(right, 30)}")
    a: Any = left
    b: Any = right
    if isinstance(op, ast.Lt):
        return bool(a < b)
    if isinstance(op, ast.LtE):
        return bool(a <= b)
    if isinstance(op, ast.Gt):
        return bool(a > b)
    return bool(a >= b)


def _whole(value: object, what: str) -> int:
    number = _number(value, what)
    if isinstance(number, float):
        if not number.is_integer():
            raise _ExprError(f"{what} is {number!r}, not a whole number")
        return int(number)
    return number


def _outcome(expr: _Expr, env: Mapping[str, Any]) -> tuple[str, Any]:
    """What ``expr`` gives in ``env``, comparable across values (``0 * -1`` is ``0 * 1``)."""
    try:
        value = _evaluate(expr.tree, env)
    except Exception:  # a probe: any failure is one outcome among others
        return ("error", None)
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return ("value", value)
    if isinstance(value, (int, float)):
        return ("number", float(value) + 0.0)
    return ("other", repr(value))


def _call(name: str, args: list[Any]) -> Any:
    if name == "int":
        value = args[0]
        if len(args) == 2:
            base = args[1]
            if not isinstance(value, str):
                raise _ExprError(
                    f"int(text, base) reads text, but was given {_show(value, 30)}; a field read with "
                    "{name:d} or {name:x} is a number already"
                )
            if isinstance(base, bool) or base not in _BASE_RE or not _BASE_RE[base].match(value.strip()):
                raise _ExprError(f"{_show(value, 30)} is not a whole number in base {base}")
            return _bounded(int(value.strip(), base))
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, str):
            if not _BASE_RE[10].match(value.strip()):
                raise _ExprError(f"{_show(value, 30)} is not a whole number")
            return int(value.strip())
        return int(_number(value, "the argument of int()"))
    if name == "abs":
        return abs(_number(args[0], "the argument of abs()"))
    if name == "bit":
        value = _whole(args[0], "the first argument of bit()")
        index = args[1]
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index <= 62:
            raise _ExprError("bit(value, n) needs n between 0 and 62")
        if value < 0:
            raise _ExprError("bit(value, n) needs a value of 0 or more")
        return bool((value >> index) & 1)
    if name == "round":
        value = _number(args[0], "the argument of round()")
        if len(args) == 1:
            return _round_half_up(value)
        digits = args[1]
        if isinstance(digits, bool) or not isinstance(digits, int) or not 0 <= digits <= 12:
            raise _ExprError("round(x, n) needs n between 0 and 12")
        return _round_half_up(value, digits)
    numbers = [_number(a, f"an argument of {name}()") for a in args]
    return min(numbers) if name == "min" else max(numbers)


# -- what kind of value an expression gives --------------------------------------
# Decided from the declared types of the names, at load time, so that a mistake
# ("status % 2" on text) or a way around a rule (free text reaching the wire
# through a detour) shows before anything is connected.

_NUMERIC = ("integer", "number")


def _join_kinds(kinds: Sequence[str]) -> str:
    present = {k for k in kinds if k != "null"} or {"null"}
    if len(present) == 1:
        return next(iter(present))
    if present <= set(_NUMERIC):
        return "number"
    return "any"


def _infer(node: ast.expr, kinds: Mapping[str, str], found: list[str]) -> str:
    """The kind of ``node``'s value: integer, number, boolean, string, null or any.

    Definite mistakes - arithmetic on text, text compared with a number - are
    added to ``found`` in words for the file's author.
    """

    def numeric(sub: ast.expr) -> str:
        kind = _infer(sub, kinds, found)
        if kind in ("string", "boolean", "null"):
            what = {"string": "text", "boolean": "true/false", "null": "null"}[kind]
            advice = (
                "; read the field as a number ({name:d}, {name:f}, {name:x}) or convert it with "
                "int(text) / int(text, 16)"
                if kind == "string"
                else "; int(x) turns true/false into 1/0"
                if kind == "boolean"
                else ""
            )
            found.append(f"{ast.unparse(sub)} is {what}, not a number{advice}")
            return "number"
        return kind

    if isinstance(node, ast.Constant):
        value = node.value
        if value is None:
            return "null"
        if isinstance(value, bool):
            return "boolean"
        if isinstance(value, int):
            return "integer"
        return "number" if isinstance(value, float) else "string"
    if isinstance(node, ast.Name):
        if node.id in _CONSTANT_NAMES:
            return "null" if _CONSTANT_NAMES[node.id] is None else "boolean"
        return kinds.get(node.id, "any")
    if isinstance(node, ast.UnaryOp):
        if isinstance(node.op, ast.Not):
            _infer(node.operand, kinds, found)
            return "boolean"
        kind = numeric(node.operand)
        return kind if kind in _NUMERIC else "number"
    if isinstance(node, ast.BoolOp):
        return _join_kinds([_infer(item, kinds, found) for item in node.values])
    if isinstance(node, ast.IfExp):
        _infer(node.test, kinds, found)
        return _join_kinds([_infer(node.body, kinds, found), _infer(node.orelse, kinds, found)])
    if isinstance(node, ast.BinOp):
        left, right = numeric(node.left), numeric(node.right)
        whole = left == "integer" and right == "integer" and not isinstance(node.op, (ast.Div, ast.Pow))
        return "integer" if whole else "number"
    if isinstance(node, ast.Compare):
        sides = [node.left, *node.comparators]
        side_kinds = [_infer(side, kinds, found) for side in sides]
        for i, op in enumerate(node.ops):
            a, b = side_kinds[i], side_kinds[i + 1]
            pair = f"{ast.unparse(sides[i])} and {ast.unparse(sides[i + 1])}"
            texts = (a == "string", b == "string")
            if any(texts) and (a in _NUMERIC or b in _NUMERIC):
                found.append(
                    f"{pair}: one is text and the other a number, so they never compare as equal or in "
                    "order; quote the number ('1') or read the field as a number ({name:d})"
                )
            elif not isinstance(op, (ast.Eq, ast.NotEq)) and "boolean" in (a, b):
                found.append(f"{pair}: true/false has no order; compare with == or !=")
        return "boolean"
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        name = node.func.id
        if name == "int":
            first = _infer(node.args[0], kinds, found)
            if len(node.args) == 2 and first in (*_NUMERIC, "boolean"):
                found.append(
                    f"{ast.unparse(node)}: int(text, base) reads text, but {ast.unparse(node.args[0])} is "
                    "a number already; in a pattern, {name:x} reads a hexadecimal number directly"
                )
            return "integer"
        arg_kinds = [numeric(arg) for arg in node.args]
        if name == "bit":
            return "boolean"
        if name == "round":
            return "integer" if len(node.args) == 1 else "number"
        if name == "abs":
            return arg_kinds[0] if arg_kinds[0] in _NUMERIC else "number"
        return "integer" if all(kind == "integer" for kind in arg_kinds) else "number"
    return "any"  # pragma: no cover - other nodes are rejected when the expression is compiled


# ==============================================================================
# templates (outgoing messages)


@dataclasses.dataclass(frozen=True)
class _Field:
    expr: _Expr
    spec: str

    @property
    def kind(self) -> str:
        """The format's type letter (``d``, ``f``, ``x``...), or ``""`` when it names none."""
        return self.spec[-1] if self.spec and self.spec[-1] in "dfFeEgGxX%" else ""


@dataclasses.dataclass(frozen=True)
class _Template:
    text: str
    parts: tuple[str | _Field, ...]

    @property
    def fields(self) -> list[_Field]:
        return [p for p in self.parts if isinstance(p, _Field)]

    @property
    def names(self) -> frozenset[str]:
        out: set[str] = set()
        for f in self.fields:
            out |= f.expr.names
        return frozenset(out)

    @property
    def word(self) -> tuple[str | _Field, ...]:
        """The command word: everything before the first blank the file wrote."""
        out: list[str | _Field] = []
        for part in self.parts:
            if isinstance(part, str) and " " in part:
                head = part.split(" ", 1)[0]
                if head:
                    out.append(head)
                break
            out.append(part)
        return tuple(out)

    @property
    def header(self) -> str:
        """The literal text before the first space or field: the command word."""
        first = self.parts[0] if self.parts else ""
        return first.split(" ", 1)[0] if isinstance(first, str) else ""


def _check_literal(text: str, forbidden: str) -> None:
    for char in text:
        if not 32 <= ord(char) < 127:
            raise ValueError(
                f"contains the control or non-ASCII character {_show(char)}; the line ending is added "
                "by the transport (write_termination), do not write it into the message"
            )
        if char in forbidden:
            raise ValueError(
                f"contains {char!r}, which this file lists in transport.forbidden_in_values; send one "
                "message per step"
            )


def _number_advice(source: object) -> str:
    """For text that YAML read as a number: how to write it as text."""
    if isinstance(source, (int, float)) and not isinstance(source, bool):
        return f"; {_quote_advice(source)}"
    return ""


def _compile_template(source: object, forbidden: str) -> _Template:
    if not isinstance(source, str):
        raise ValueError(f"expected the message text, got {_describe(source)}{_number_advice(source)}")
    if not source:
        raise ValueError("the message is empty")
    if len(source) > _MAX_MESSAGE_CHARS:
        raise ValueError(f"the message is longer than {_MAX_MESSAGE_CHARS} characters")
    try:
        pieces = list(string.Formatter().parse(source))
    except ValueError as exc:
        raise ValueError(f"{_show(source)}: {exc}; write {{{{ and }}}} for literal braces") from None
    parts: list[str | _Field] = []
    for literal, field, spec, conversion in pieces:
        if literal:
            _check_literal(literal, forbidden)
            parts.append(literal)
        if field is None:
            continue
        if conversion is not None:
            raise ValueError(f"{{{field}!{conversion}...}}: '!' conversions are not allowed")
        if not field.strip():
            raise ValueError("'{}' is empty; put a parameter or option name inside, e.g. {temperature_c:.1f}")
        if spec and not _SPEC_RE.match(spec):
            raise ValueError(
                f"{{{field}:{spec}}}: format {spec!r} is not allowed; use e.g. .2f, .0f, 03d, +.1e "
                "(width and precision at most 2 digits, no fill characters, no nested fields)"
            )
        try:
            expr = _compile_expr(field)
        except ValueError as exc:
            raise ValueError(f"{{{field}}}: {exc}") from None
        parts.append(_Field(expr, spec or ""))
    return _Template(source, tuple(parts))


class _FormatError(Exception):
    """A number cannot be written into a message the way the template asks."""

    def __init__(self, reason: str, *, value_at_fault: bool) -> None:
        super().__init__(reason)
        self.reason = reason
        #: The caller's value is the problem (not the driver file).
        self.value_at_fault = value_at_fault


def _plain(value: float) -> decimal.Decimal:
    """``value`` in plain digits - never ``1e-05`` - with at most twelve decimals."""
    exact = decimal.Decimal(repr(value))
    rounded = exact.quantize(decimal.Decimal(1).scaleb(-12), rounding=decimal.ROUND_HALF_EVEN)
    if rounded != exact and abs(rounded - exact) > abs(exact) * decimal.Decimal("1e-9"):
        raise _FormatError(
            "cannot be written in plain digits without losing it; give the field a format, "
            "for example {name:.3e}",
            value_at_fault=False,
        )
    if rounded.is_zero():
        return decimal.Decimal("0.0")
    text = format(rounded.normalize(), "f")
    return decimal.Decimal(text if "." in text else text + ".0")


def _format_number(value: int | float, spec: str) -> str:
    """A number as the template's format asks, in a form a firmware parser can read.

    Halves are rounded away from zero (``2.5`` with ``.0f`` is ``3``), a number
    without a format is written in plain digits (never ``1e-05``), ``-0.00``
    does not occur, and nothing longer than ``_MAX_FIELD_CHARS`` is produced.
    """
    if not _usable_number(value):
        raise _FormatError("is not a finite number of a size an instrument takes", value_at_fault=True)
    parsed = _SPEC_RE.match(spec)
    kind = (parsed["type"] if parsed else None) or ""
    precision = parsed["precision"] if parsed else None
    try:
        with decimal.localcontext() as context:
            context.prec = 60
            if kind in ("d", "x", "X"):
                if isinstance(value, float):
                    if not value.is_integer():
                        raise _FormatError("must be a whole number for this instrument", value_at_fault=True)
                    value = int(value)
                text = format(value, spec)
            elif kind in ("f", "F"):
                digits = int(precision) if precision is not None else 6
                exact = decimal.Decimal(repr(value)) if isinstance(value, float) else decimal.Decimal(value)
                rounded = exact.quantize(decimal.Decimal(1).scaleb(-digits), rounding=decimal.ROUND_HALF_UP)
                text = format(rounded.copy_abs() if rounded.is_zero() else rounded, spec)
            elif kind == "" and precision is None:
                text = format(value, spec) if isinstance(value, int) else format(_plain(value), spec + "f")
            else:
                text = format(float(value), spec)
                if "-" in text:
                    try:
                        zero = float(text.strip().rstrip("%")) == 0
                    except ValueError:
                        zero = False
                    if zero:
                        text = format(0.0, spec)
    except (ValueError, TypeError, OverflowError, decimal.InvalidOperation) as exc:
        raise _FormatError(str(exc) or type(exc).__name__, value_at_fault=False) from None
    if len(text) > _MAX_FIELD_CHARS:
        raise _FormatError(
            f"would be written with {len(text)} characters, more than any instrument takes for a number",
            value_at_fault=True,
        )
    return text


# -- can two messages be the same text? -----------------------------------------
# Used at load time to refuse an extension that sends what a capability command
# sends under limits, and a "query" that is really one of the file's commands.
# A message is described as a sequence of items ``(characters, repeats)``:
# a literal character, or one of a set that may repeat (a number), or anything.

_Item = tuple[frozenset[str] | None, bool]
_NUMBER_CHARS: dict[str, frozenset[str]] = {
    "d": frozenset("0123456789+- "),
    "x": frozenset("0123456789ABCDEF+- "),
    "f": frozenset("0123456789+-. "),
    "e": frozenset("0123456789+-.E "),
    "%": frozenset("0123456789+-.% "),
}


def _literal_items(text: str) -> list[_Item]:
    return [(frozenset(char), False) for char in re.sub(r" +", " ", text.upper())]


def _number_items(field: _Field) -> list[_Item]:
    kind = field.kind
    if kind in ("d", "f", "%"):
        chars = _NUMBER_CHARS[kind]
    elif kind in ("x", "X"):
        chars = _NUMBER_CHARS["x"]
    elif kind == "F" or (kind == "" and "." not in field.spec):
        chars = _NUMBER_CHARS["f"]
    else:
        chars = _NUMBER_CHARS["e"]
    return [(chars, False), (chars, True)]


def _may_coincide(a: Sequence[_Item], b: Sequence[_Item], budget: list[int]) -> bool:
    """Whether two message shapes can render to the same text (letter case aside).

    When the comparison budget is used up the answer is ``True``: what cannot
    be shown to differ is treated as the same.
    """
    seen = {(0, 0)}
    todo = [(0, 0)]
    while todo:
        budget[0] -= 1
        if budget[0] < 0:
            return True
        i, j = todo.pop()
        if i == len(a) and j == len(b):
            return True
        moves: list[tuple[int, int]] = []
        if i < len(a) and a[i][1]:
            moves.append((i + 1, j))
        if j < len(b) and b[j][1]:
            moves.append((i, j + 1))
        if i < len(a) and j < len(b):
            chars_a, repeat_a = a[i]
            chars_b, repeat_b = b[j]
            if chars_a is None or chars_b is None or chars_a & chars_b:
                moves.append((i if repeat_a else i + 1, j if repeat_b else j + 1))
        for move in moves:
            if move not in seen:
                seen.add(move)
                todo.append(move)
    return False


# ==============================================================================
# patterns (incoming replies)
#
# Replies are hostile input, and the event loop that matches them is the one
# that must deliver an emergency stop.  Every pattern is therefore translated
# so that matching cannot backtrack: a field ends where the text that follows
# it in the pattern first occurs, repeats take all they can and give nothing
# back, and a group keeps the first alternative that fits.  The time to match
# then grows with the length of the reply and not with a power of it.


@dataclasses.dataclass(frozen=True)
class _Pattern:
    text: str
    regex: re.Pattern[str]
    kinds: tuple[tuple[str, str], ...]
    full_regex: bool

    @property
    def captures(self) -> frozenset[str]:
        return frozenset(name for name, _ in self.kinds)

    @property
    def capture_kinds(self) -> dict[str, str]:
        """What kind of value each field holds, for the checks on expressions."""
        kinds = {"f": "number", "d": "integer", "x": "integer"}
        return {name: kinds.get(kind, "string") for name, kind in self.kinds}

    def match(self, reply: str) -> dict[str, Any] | None:
        """The captured values, or ``None`` when the reply does not have this shape.

        Text is returned printable: control and non-ASCII characters are
        written out (``\\x1b``), so that nothing an instrument sends can act
        on a terminal, a log viewer or a notebook that shows it later.
        """
        subject = reply.strip() if self.full_regex else " ".join(reply.split())
        found = self.regex.fullmatch(subject)
        if found is None:
            return None
        out: dict[str, Any] = {}
        for name, kind in self.kinds:
            raw = found.group(name)
            if raw is None:
                out[name] = None
            elif kind == "f":
                value = float(raw)
                if not math.isfinite(value):
                    return None
                out[name] = value
            elif kind in ("d", "x"):
                if len(raw) > _MAX_DIGITS + 3:
                    return None
                number = int(raw, 16 if kind == "x" else 10)
                if abs(number) > _NUMBER_LIMIT:
                    return None
                out[name] = number
            else:
                out[name] = _clean(raw)
        return out


def _nested_quantifier(body: str) -> bool:
    """Whether a regex repeats a group that itself repeats or alternates (``(a+)+``, ``(a|aa)*``).

    Those are the shapes behind catastrophic backtracking; rejecting them is
    cheaper and clearer than trying to time out a regular expression.
    """
    stack: list[bool] = []
    in_class = False
    i = 0
    while i < len(body):
        char = body[i]
        if char == "\\":
            i += 2
            continue
        if in_class:
            in_class = char != "]"
        elif char == "[":
            in_class = True
        elif char == "(":
            stack.append(False)
        elif char == ")":
            risky = stack.pop() if stack else False
            follower = body[i + 1 : i + 2]
            if risky and follower in ("*", "+", "{"):
                return True
            if stack and (risky or follower in ("*", "+", "{")):
                stack[-1] = True
        elif char in "*+{|" and stack:
            stack[-1] = True
        i += 1
    return False


_FIELD_HELP = (
    "use {name} (any text), {name:f} (a number), {name:d} (a whole number), {name:x} (a hexadecimal "
    "number) or {name:w} (one word)"
)
#: What a number field can start with, for telling where the text before it ends.
_FIELD_START = {"f": r"[+\-0-9.]", "d": r"[+\-0-9]", "x": "[0-9A-Fa-f]"}


def _pattern_tokens(text: str) -> list[tuple[str, str, str]]:
    """Split a ``{name}`` pattern into ``("text", literal, "")`` and ``("field", name, kind)``."""
    tokens: list[tuple[str, str, str]] = []
    names: set[str] = set()

    def literal(chars: str) -> None:
        if tokens and tokens[-1][0] == "text":
            tokens[-1] = ("text", tokens[-1][1] + chars, "")
        else:
            tokens.append(("text", chars, ""))

    i = 0
    while i < len(text):
        char = text[i]
        if char == "{" and text.startswith("{{", i):
            literal("{")
            i += 2
        elif char == "{":
            end = text.find("}", i)
            if end < 0:
                raise ValueError(
                    f"{_show(text)}: '{{' without a closing '}}'; write {{{{ for a literal brace"
                )
            name, _, kind = text[i + 1 : end].partition(":")
            name = name.strip()
            if kind not in ("", "f", "d", "w", "x"):
                raise ValueError(f"{{{text[i + 1 : end]}}}: unknown field type {kind!r}; {_FIELD_HELP}")
            if tokens and tokens[-1][0] == "field":
                raise ValueError(
                    f"{_show(text)}: two fields directly next to each other cannot be told apart; "
                    "write the text that separates them (a space counts)"
                )
            if name and not _CAPTURE_RE.match(name):
                raise ValueError(f"{{{name}}}: names are lowercase letters, digits and '_', e.g. {{value:f}}")
            if name in names:
                raise ValueError(f"{{{name}}} appears twice in the pattern")
            names.add(name)
            tokens.append(("field", name, kind or "s"))
            i = end + 1
        elif char == "}":
            if not text.startswith("}}", i):
                raise ValueError(f"{_show(text)}: single '}}'; write }}}} for a literal brace")
            literal("}")
            i += 2
        elif char.isspace():
            while i < len(text) and text[i].isspace():
                i += 1
            if not (tokens and tokens[-1][0] == "text" and tokens[-1][1].endswith(" ")):
                literal(" ")
        else:
            if not 32 <= ord(char) < 127:
                raise ValueError(f"{_show(text)}: contains a control or non-ASCII character")
            literal(char)
            i += 1
    return tokens


def _compile_pattern(source: object) -> _Pattern:
    if not isinstance(source, str):
        raise ValueError(
            f"expected the reply's shape as text, got {_describe(source)}{_number_advice(source)}"
        )
    if len(source) > _MAX_PATTERN_CHARS:
        raise ValueError(f"the pattern is longer than {_MAX_PATTERN_CHARS} characters")
    if len(source) >= 2 and source.startswith("/") and source.endswith("/"):
        return _compile_regex(source)
    text = source.strip()
    if not text:
        raise ValueError("the pattern is empty")
    tokens = _pattern_tokens(text)
    out: list[str] = []
    kinds: list[tuple[str, str]] = []
    for index, (what, value, kind) in enumerate(tokens):
        if what == "text":
            out.append(re.escape(value))
            continue
        following = tokens[index + 1][1] if index + 1 < len(tokens) else ""
        after = tokens[index + 2] if index + 2 < len(tokens) else None
        group = f"(?P<{value}>" if value else "(?:"
        if kind in ("f", "d", "x"):
            shown = f"{{{value}:{kind}}}"
            clash = (
                following[:1].isdigit()
                or (kind == "f" and (following[:1] == "." or re.match(r"[eE][+-]?[0-9]", following)))
                or (kind == "x" and following[:1] in "abcdefABCDEF" and following[:1] != "")
            )
            if clash:
                raise ValueError(
                    f"{_show(text)}: the text after {shown} starts with {following[:1]!r}, which could "
                    "also be part of the number, so the two cannot be told apart; put a separator "
                    "between them or describe the reply with a /regular expression/"
                )
            number = {"f": _FLOAT_RE, "d": _INT_RE, "x": _HEX_RE}[kind]
            # A blank on either side of a number is tolerated ('T= 25.3 C' for 'T={value:f}C').
            before = "" if (out and out[-1].endswith(re.escape(" "))) or not out else " ?"
            behind = "" if following.startswith(" ") or not following else " ?"
            out.append(f"{before}(?>{group}{number})){behind}")
        else:
            # The field ends where the text that follows it in the pattern first occurs.
            stop = re.escape(following)
            if after is not None and after[2] in _FIELD_START:
                stop += f"(?={_FIELD_START[after[2]]})"
            if kind == "w":
                piece = "[^ ]+" if not following or following.startswith(" ") else f"(?:(?!{stop})[^ ])+"
            else:
                piece = ".*" if not following else f"(?:(?!{stop}).)*"
            out.append(f"(?>{group}{piece}))")
        if value:
            kinds.append((value, kind))
    return _Pattern(source, re.compile("".join(out)), tuple(kinds), False)


# -- regular expressions written by a file ----------------------------------------

_ALL_CHARS = frozenset(chr(code) for code in range(32, 127)) | {"\t"}
_CLASS_SETS = {
    "d": frozenset("0123456789"),
    "w": frozenset(string.ascii_letters + string.digits + "_"),
    "s": frozenset(" \t"),
}
_QUANTIFIER_RE = re.compile(r"[*+?]|\{(?:[0-9]+(?:,[0-9]*)?|,[0-9]+)\}")
_REGEX_HELP = (
    "allowed are literal characters, '.', classes such as [A-Z0-9] and \\d \\w \\s, groups "
    "(...), (?:...) and (?P<name>...), '|' and the repeats * + ? {n} {m,n}"
)


@dataclasses.dataclass
class _RegexToken:
    kind: str  # atom | open | close | alt
    text: str = ""
    chars: frozenset[str] = frozenset()
    repeat: tuple[int, int | None] | None = None


def _escape_chars(body: str, i: int, *, in_class: bool) -> tuple[frozenset[str], str]:
    """The characters ``\\x`` at ``body[i]`` stands for, and its text."""
    code = body[i + 1 : i + 2]
    if not code:
        raise ValueError("ends with a single backslash")
    if code in "dws":
        return _CLASS_SETS[code], "\\" + code
    if code in "DWS":
        return _ALL_CHARS - _CLASS_SETS[code.lower()], "\\" + code
    if code == "t":
        return frozenset("\t"), "\\t"
    if code.isdigit() and not in_class:
        raise ValueError("back-references are not allowed")
    if code.isalnum():
        raise ValueError(
            f"'\\{code}' is not allowed (only \\d \\w \\s \\D \\W \\S \\t and escaped punctuation such "
            "as \\. or \\(); a pattern always has to match the whole reply, so anchors are not needed"
        )
    return frozenset(code), "\\" + code


def _class_chars(body: str, start: int) -> tuple[frozenset[str], int]:
    """The characters of the class ``[...]`` that starts at ``body[start]``, and where it ends."""
    i = start + 1
    negated = body.startswith("^", i)
    if negated:
        i += 1
    chars: set[str] = set()
    first = True
    while True:
        if i >= len(body):
            raise ValueError("'[' without a closing ']'")
        char = body[i]
        if char == "]" and not first:
            break
        first = False
        if char == "\\":
            members, _ = _escape_chars(body, i, in_class=True)
            i += 2
            if len(members) != 1:
                chars |= members
                continue
            low = next(iter(members))
        else:
            low = char
            i += 1
        if body.startswith("-", i) and body[i + 1 : i + 2] not in ("", "]"):
            high = body[i + 1]
            i += 2
            if high == "\\":
                members, _ = _escape_chars(body, i - 1, in_class=True)
                if len(members) != 1:
                    raise ValueError("a range in a class must end with a single character")
                high = next(iter(members))
                i += 1
            if ord(high) < ord(low):
                raise ValueError(f"the range {low}-{high} in a class is backwards")
            chars |= {chr(code) for code in range(ord(low), ord(high) + 1)}
        else:
            chars.add(low)
    return (_ALL_CHARS - chars if negated else frozenset(chars)), i + 1


def _safe_regex(body: str) -> str:
    """Rewrite a regular expression from a file so that matching cannot backtrack.

    Every repeat is made possessive and every group atomic, and the constructs
    that could reintroduce backtracking or reach outside the reply (lazy
    repeats, look-arounds, back-references, flags) are refused.  Raises
    ``ValueError`` with a reason for the author.
    """
    out: list[str] = []
    tokens: list[_RegexToken] = []
    closings: list[str] = []
    i = 0
    while i < len(body):
        char = body[i]
        start = i
        repeatable = True
        if char == "\\":
            chars, text = _escape_chars(body, i, in_class=False)
            out.append(text)
            i += 2
            tokens.append(_RegexToken("atom", body[start:i], chars))
        elif char == "[":
            chars, i = _class_chars(body, i)
            out.append(body[start:i])
            tokens.append(_RegexToken("atom", body[start:i], chars))
        elif char == "(":
            repeatable = False
            if body.startswith("(?P<", i):
                end = body.find(">", i)
                name = body[i + 4 : end] if end > 0 else ""
                if not _CAPTURE_RE.match(name):
                    raise ValueError(
                        f"group name {name!r} must be lowercase letters, digits and '_', as in (?P<code>...)"
                    )
                out.append("(?>" + body[i : end + 1])
                closings.append("))")
                i = end + 1
            elif body.startswith("(?:", i):
                out.append("(?>")
                closings.append(")")
                i += 3
            elif body.startswith("(?P=", i):
                raise ValueError("back-references are not allowed")
            elif body.startswith("(?", i):
                raise ValueError(
                    "only the groups (...), (?:...) and (?P<name>...) are allowed: no look-arounds, "
                    "flags or conditions"
                )
            else:
                out.append("(?>")  # what a plain group captures has no name, so nothing can use it
                closings.append(")")
                i += 1
            tokens.append(_RegexToken("open"))
        elif char == ")":
            if not closings:
                raise ValueError("')' without a '(' before it")
            out.append(closings.pop())
            i += 1
            tokens.append(_RegexToken("close", ")"))
        elif char == "|":
            repeatable = False
            out.append("|")
            i += 1
            tokens.append(_RegexToken("alt"))
        elif char in "^$":
            repeatable = False
            out.append(char)
            i += 1
        elif char in "*+?":
            raise ValueError(f"the {char!r} at position {i + 1} has nothing to repeat; {_REGEX_HELP}")
        else:
            out.append("." if char == "." else re.escape(char))
            i += 1
            tokens.append(_RegexToken("atom", char, _ALL_CHARS if char == "." else frozenset(char)))
        if not repeatable:
            continue
        found = _QUANTIFIER_RE.match(body, i)
        if found is None:
            continue
        repeat = found.group()
        i = found.end()
        if repeat in "*+?":
            low, high = {"*": (0, None), "+": (1, None), "?": (0, 1)}[repeat]
        else:
            first, comma, second = repeat[1:-1].partition(",")
            low = int(first) if first else 0
            high = (int(second) if second else None) if comma else low
        if low > _MAX_REPEAT or (high is not None and (high > _MAX_REPEAT or high < low)):
            raise ValueError(f"the repeat {repeat} is out of range (counts up to {_MAX_REPEAT})")
        if body.startswith("?", i):
            raise ValueError(
                f"lazy repeats ('{repeat}?') are not allowed: in a driver file a repeat takes all it can. "
                "Say what it may contain instead, e.g. [^,]* for 'everything up to the comma'"
            )
        if body.startswith("+", i):
            i += 1  # already written as possessive
        out.append(repeat + "+")
        tokens[-1].repeat = (low, high)
        tokens[-1].text += repeat
    if closings:
        raise ValueError("'(' without a closing ')'")
    _check_repeats(tokens)
    return "".join(out)


def _check_repeats(tokens: Sequence[_RegexToken]) -> None:
    """Refuse a repeat that would have to give back what it took for the pattern to match.

    ``.*,`` is the usual case: the ``.*`` takes the comma too, and since
    nothing is given back the ``,`` after it can never match.
    """
    for index, token in enumerate(tokens):
        if token.kind != "atom" or token.repeat is None or token.repeat[0] == token.repeat[1]:
            continue
        j = index + 1
        while j < len(tokens):
            other = tokens[j]
            if other.kind == "open":
                j += 1
            elif other.kind == "close":
                if other.repeat is not None:
                    break
                j += 1
            elif other.kind == "alt":
                # What follows is an alternative to what came before: go on after the group.
                depth = 0
                j += 1
                while j < len(tokens) and not (tokens[j].kind == "close" and depth == 0):
                    depth += {"open": 1, "close": -1}.get(tokens[j].kind, 0)
                    j += 1
            else:
                required = other.repeat is None or other.repeat[0] >= 1
                if required and token.chars & other.chars:
                    raise ValueError(
                        f"the repeat {token.text!r} is followed by {other.text!r}, which could match the "
                        "same characters. In a driver file a repeat takes all it can and gives nothing "
                        "back, so what follows it would never match; say exactly what the repeat may "
                        "contain (for example [^,]* for 'everything up to the comma')"
                    )
                if required:
                    break
                j += 1


def _compile_safe(body: str, shown: str) -> re.Pattern[str]:
    """Compile a file's regular expression in its non-backtracking form."""
    if not _printable(body):
        raise ValueError(f"{shown}: contains a control or non-ASCII character")
    if _nested_quantifier(body):
        raise ValueError(
            f"{shown}: a repeated group that itself repeats or has alternatives ('(a+)+', "
            "'(a|b)*') can take forever on a hostile reply; rewrite it, or use a {name} pattern"
        )
    try:
        safe = _safe_regex(body)
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            return re.compile(safe)
    except ValueError as exc:
        raise ValueError(f"{shown}: {exc}") from None
    except (re.error, Warning, RecursionError, OverflowError) as exc:
        reason = exc.msg if isinstance(exc, re.error) else str(exc)
        raise ValueError(f"{shown} is not a valid regular expression: {reason}; {_REGEX_HELP}") from None


def _compile_regex(source: str) -> _Pattern:
    body = source[1:-1]
    if not body:
        raise ValueError("'//' is an empty regular expression")
    regex = _compile_safe(body, _show(source))
    return _Pattern(source, regex, tuple((name, "s") for name in regex.groupindex), True)


@dataclasses.dataclass(frozen=True)
class _Message:
    """Text for a person, with ``{name}`` placeholders filled from captures."""

    text: str
    names: frozenset[str]

    def render(self, values: Mapping[str, Any]) -> str:
        def fill(match: re.Match[str]) -> str:
            value = values.get(match.group(1))
            return _show(value, 80)[1:-1] if value is not None else "?"

        return re.sub(r"\{([a-z][a-z0-9_]*)\}", fill, self.text)


def _compile_message(source: object) -> _Message:
    if not isinstance(source, str) or not source.strip():
        raise ValueError("expected a sentence for a person")
    if len(source) > 300:
        raise ValueError("the message is longer than 300 characters")
    try:
        pieces = list(string.Formatter().parse(source))
    except ValueError as exc:
        raise ValueError(f"{_show(source)}: {exc}") from None
    names: set[str] = set()
    for _, field, spec, conversion in pieces:
        if field is None:
            continue
        if spec or conversion or not _CAPTURE_RE.match(field):
            raise ValueError(f"{{{field}}}: in a message, a placeholder is just {{name}}")
        names.add(field)
    return _Message(source, frozenset(names))


# ==============================================================================
# the compiled program of a driver file


@dataclasses.dataclass(frozen=True)
class _Until:
    template: _Template
    expect: _Pattern | None
    parse: _Pattern | None
    done: _Expr
    poll_s: float
    timeout_s: float
    error_replies: bool = True


@dataclasses.dataclass(frozen=True)
class _Step:
    kind: str  # send | query | wait | until | set
    path: str
    template: _Template | None = None
    maps: Mapping[str, Mapping[str, str]] = dataclasses.field(default_factory=dict)
    expect: _Pattern | None = None
    parse: _Pattern | None = None
    verify: _Expr | None = None
    timeout_s: float | None = None
    wait: _Expr | None = None
    until: _Until | None = None
    assign: Mapping[str, _Expr] = dataclasses.field(default_factory=dict)
    when: _Expr | None = None
    #: Whether the ``errors.replies`` rules apply to this step's reply.
    error_replies: bool = True
    #: ``read: true`` - the author's word that this query only asks (a status
    #: poll), so a property may send the same message; see ``check_collisions``.
    read: bool = False

    @property
    def wire(self) -> _Template | None:
        """The message this step writes, if it writes one."""
        if self.kind == "until":
            return self.until.template if self.until is not None else None
        return self.template


@dataclasses.dataclass(frozen=True)
class _TextRule:
    """What a text parameter may hold: checked by the driver before anything is sent."""

    max_chars: int
    regex: re.Pattern[str] | None
    shown: str


@dataclasses.dataclass(frozen=True)
class _Command:
    name: str
    path: str
    steps: tuple[_Step, ...]
    #: Changes something on the instrument (or may): supervised, needs ``stop:``.
    acting: bool
    require: tuple[tuple[_Expr, str], ...] = ()
    result: _Expr | Mapping[str, _Expr] | None = None
    #: What happens when the command fails after it wrote to the instrument:
    #: ``stop`` (the file's stop steps), ``steps`` (``failure_steps``) or ``nothing``.
    on_failure: str = "stop"
    failure_steps: tuple[_Step, ...] = ()
    texts: Mapping[str, _TextRule] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class _Property:
    name: str
    path: str
    template: _Template
    parse: _Pattern
    kind: str  # number | integer | boolean | string | any
    verify: _Expr | None = None
    value_map: Mapping[str, Any] | None = None
    scale: _Expr | None = None
    offset: _Expr | None = None
    null_when: _Expr | None = None
    timeout_s: float | None = None
    #: ``value:`` - the property computed from the reply's fields, options and state.
    value: _Expr | None = None
    error_replies: bool = True
    allowed: tuple[Any, ...] | None = None


@dataclasses.dataclass(frozen=True)
class _ErrorRule:
    path: str
    pattern: _Pattern
    message: _Message
    codes: Mapping[str, str]


@dataclasses.dataclass(frozen=True)
class _ErrorQueue:
    path: str
    template: _Template
    parse: _Pattern
    empty_when: _Expr
    max_reads: int
    message: _Message
    codes: Mapping[str, str]
    timeout_s: float | None


@dataclasses.dataclass(frozen=True)
class _Identify:
    template: _Template
    parse: _Pattern
    expect: Mapping[str, str]
    timeout_s: float | None


_MISSING: Any = object()


@dataclasses.dataclass(frozen=True)
class _Check:
    index: int
    path: str
    kind: str  # call | read | stop | identify
    target: str
    params: Mapping[str, Any]
    options: Mapping[str, Any]
    state: Mapping[str, Any]
    exchange: tuple[tuple[str, str | None], ...]
    value: Any = _MISSING
    result: Any = _MISSING
    error: str | None = None
    #: ``state_after:`` - what the driver's state must be when the check is over.
    state_after: Mapping[str, Any] | None = None


@dataclasses.dataclass(frozen=True)
class _Program:
    source: str
    commands: Mapping[str, _Command]
    properties: Mapping[str, _Property]
    stop: tuple[_Step, ...]
    error_rules: tuple[_ErrorRule, ...]
    error_queue: _ErrorQueue | None
    identify: _Identify | None
    state: Mapping[str, Any]
    forbidden: str
    max_reply_chars: int
    checks: tuple[_Check, ...]
    ext_commands: Mapping[str, CommandSpec]
    ext_properties: Mapping[str, PropertySpec]
    write_termination: str
    read_termination: str
    encoding: str
    #: The instrument answers only what the file marks as a query
    #: (``transport.queries_end_with``): a ``send:`` is never answered, so the
    #: driver does not listen after one.  Without it, every ``send:`` is
    #: followed by a short listen for an answer (an error line, most often).
    answers_queries_only: bool = False
    #: The longest a stop query waits for its reply when the step names no time.
    stop_reply_s: float = _STOP_REPLY_MAX_S
    #: Options whose values never appear in messages, errors or logs.
    secrets: frozenset[str] = frozenset()
    #: What each option may hold, in words (for the hint of a refused configuration).
    option_words: str = ""


@dataclasses.dataclass
class _Run:
    """One execution of a command: what it wrote and what it wants to remember."""

    #: Something was written to the instrument.
    touched: bool = False
    #: The messages written, as they may be shown (secrets masked).
    sent: list[str] = dataclasses.field(default_factory=list)
    #: ``set:`` assignments, applied to the driver's state only if the command succeeds.
    assigned: dict[str, Any] = dataclasses.field(default_factory=dict)
    #: The error queue was read to its end.
    drained: bool = False


@dataclasses.dataclass
class _SafeRun:
    """One pass through stop steps (``stop:`` or a command's ``on_failure:``)."""

    steps: tuple[_Step, ...]
    env: dict[str, Any]
    #: The caller stopped waiting: write what is left without waiting for replies.
    hurry: bool = False
    position: int = 0
    sent: list[str] = dataclasses.field(default_factory=list)
    assigned: dict[str, Any] = dataclasses.field(default_factory=dict)
    failures: list[Exception] = dataclasses.field(default_factory=list)
    #: Messages whose answer (or refusal) was not waited for.
    unconfirmed: list[str] = dataclasses.field(default_factory=list)
    #: The position of the last ``send:`` written: a hurry does not write it again.
    written: int = -1


# ==============================================================================
# the device class that generated drivers derive from

_FILE_BUG = (
    "This is a mistake in the driver file (or a parameter it does not guard with 'when:'); report "
    "it to the file's author."
)
_CHECK_IN_PERSON = (
    "The instrument may still be running. Check it in person before anything else is sent to it."
)


def _trim(exc: LabmuxError) -> None:
    """Bound a message that quotes what an instrument sent (a megabyte of line noise, say)."""
    if len(exc.message) > _MAX_ERROR_CHARS:
        total = len(exc.message)
        exc.message = f"{_clean(exc.message[:_MAX_ERROR_CHARS])}... ({total} characters in all)"


class _OutOfStepError(Exception):
    """Ends an exchange (``transport.exclusive()``) that went wrong but raised nothing.

    A block that ends with an exception after it wrote counts as cut short, and
    the transport resynchronises before its next write: that is how a stop
    section, which records its failures and carries on, hands the line back
    in step.
    """


def _stated_options(program_options: Mapping[str, Mapping[str, Any]]) -> str:
    """What each option may hold, in words, for the hint of a refused lab configuration."""
    parts: list[str] = []
    for name, node in program_options.items():
        if "enum" in node:
            parts.append(f"{name}: one of {', '.join(str(v) for v in node['enum'])}")
            continue
        words = {"integer": "a whole number", "number": "a number", "boolean": "true or false"}
        what = words.get(str(node.get("type")), "text")
        if "minimum" in node and "maximum" in node:
            what += f" from {node['minimum']} to {node['maximum']}"
        elif "minimum" in node:
            what += f" of at least {node['minimum']}"
        elif "maximum" in node:
            what += f" of at most {node['maximum']}"
        if "x-pattern" in node:
            what += f" matching {node['x-pattern']}"
        parts.append(f"{name}: {what}")
    return "; ".join(parts)


class DeclarativeDevice(Device):
    """Base class of every driver generated from a driver file.

    Holds the interpreter for the file's steps.  Do not subclass it yourself:
    :func:`load_driver` creates the subclasses.
    """

    #: Where the definition came from (a file path, or ``<memory>``).
    definition_source: ClassVar[str] = ""
    #: The file's ``transport.defaults``: what the instrument's manual
    #: prescribes (baud rate, terminations...).  The lab configuration's
    #: ``transport:`` section is merged over it, key by key.
    transport_defaults: ClassVar[Mapping[str, Any]] = {}
    #: The transport ``type`` values the file says it was written for
    #: (``serial``, ``tcp``...), from ``transport.types``; empty = any.
    transport_types: ClassVar[tuple[str, ...]] = ()
    #: Advice found while loading the file (not errors).
    definition_warnings: ClassVar[tuple[str, ...]] = ()
    #: What the file says about itself under ``maturity:``.  A file cannot
    #: promote itself: ``maturity`` - what labmux goes by, for example when it
    #: supervises experimental drivers - is this value only if whoever loaded
    #: the file accepted the claim (``accept_maturity``), otherwise experimental.
    claimed_maturity: ClassVar[Maturity] = Maturity.EXPERIMENTAL
    _lm_program: ClassVar[_Program | None] = None

    _lm_state: dict[str, Any]
    #: After a reply that did not come: how long the line must be silent
    #: before the next request (0 = the line is in step).
    _lm_late: float
    #: What is known about that reply: the transport's resynchronisation mark
    #: when it went missing (``None``: nothing to rely on - several replies are
    #: owed, or a stop wrote without waiting for answers), and the shapes it
    #: may have (``None``: any line).  See :meth:`_lm_settle`.
    _lm_late_mark: int | None
    _lm_late_shapes: tuple[_Pattern, ...] | None
    #: Property reads on the line now, each in a task of its own that a stop interrupts.
    _lm_reading: set[asyncio.Task[Any]]
    #: Those of them that a stop interrupted.
    _lm_interrupted: set[asyncio.Task[Any]]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        try:
            super().__init__(*args, **kwargs)
        except ConfigurationError as exc:
            # The core reports options the configuration got wrong; say what the file allows
            # (more than the core's generic hint can).
            program = type(self)._lm_program
            if program is not None and "invalid options" in exc.message:
                exc.hint = (
                    f"Fix the device's options: in the lab configuration. The driver file "
                    f"({program.source}) allows {program.option_words or 'no options'}."
                )
            raise

    # -- hooks ---------------------------------------------------------------

    @classmethod
    def _lm(cls) -> _Program:
        program = cls._lm_program
        if program is None:
            raise ConfigurationError(
                f"{cls.__qualname__} is not a generated driver",
                hint="Create declarative drivers with labmux.declarative.load_driver().",
            )
        return program

    def setup(self) -> None:
        program = self._lm()
        self._lm_state = dict(program.state)
        self._lm_in_step()
        self._lm_reading = set()
        self._lm_interrupted = set()
        for name, spec in program.ext_commands.items():
            self.add_command(spec, self._lm_command_handler(name))
        for name, pspec in program.ext_properties.items():
            self.add_property(pspec, self._lm_property_reader(name))

    def _lm_command_handler(self, name: str) -> Callable[[dict[str, Any]], Any]:
        async def handler(params: dict[str, Any]) -> Any:
            return await self._lm_run_command(name, params)

        return handler

    def _lm_property_reader(self, name: str) -> Callable[[], Any]:
        async def reader() -> Any:
            return await self._lm_read(name)

        return reader

    async def _sleep(self, seconds: float) -> None:
        """Every real wait of a declarative driver (``wait_s``, ``until`` polling) passes here."""
        await asyncio.sleep(seconds)

    def _now(self) -> float:
        """The clock that ``until:`` measures its time limit on, in seconds.

        Tests that replace :meth:`_sleep` need not replace this: time that
        was slept counts even if the clock did not move.
        """
        return time.monotonic()

    async def on_connect(self) -> None:
        # State describes what labmux did since connecting; a new connection starts afresh.
        self._lm_state = dict(self._lm().state)
        self._lm_in_step()

    def resolve(self, command: str, params: Mapping[str, Any] | None) -> dict[str, Any]:
        resolved = super().resolve(command, params)
        cmd = self._lm().commands.get(command)
        if cmd is not None:
            self._lm_check_values(cmd, resolved)
        return resolved

    async def identify(self) -> dict[str, Any]:
        program = self._lm()
        ident = program.identify
        if ident is None:
            return {}
        env = self._lm_env({})
        transport = self._lm_transport()
        text, shown = self._lm_render(ident.template, env, {}, "identify.query")
        # Checked within the exchange: a reply that does not fit leaves the line to be resynchronised.
        async with transport.exclusive():
            reply = await self._lm_ask(transport, text, ident.timeout_s, shapes=(ident.parse,))
            return self._lm_identity(reply, shown)

    def _lm_identity(self, reply: str, shown: str) -> dict[str, Any]:
        ident = self._lm().identify
        assert ident is not None
        self._lm_check_reply(reply, shown, "identify")
        found = ident.parse.match(reply)
        if found is None:
            raise IdentityMismatchError(
                f"device {self.id!r} answered {_show(reply)} to {shown!r}, which does not have the shape "
                f"{ident.parse.text!r} that driver {self.driver_name!r} expects",
                hint="Another instrument may be connected, or the communication settings are wrong. "
                "Nothing will be sent to this device until an operator has checked.",
            )
        identity = {key: str(value) for key, value in found.items() if value is not None}
        wrong = {
            key: {"expected": pattern, "reported": identity.get(key)}
            for key, pattern in ident.expect.items()
            if not fnmatch.fnmatchcase(identity.get(key, ""), pattern)
        }
        if wrong:
            listing = "; ".join(
                f"{key} is {_show(item['reported'] or '')}, expected {item['expected']!r}"
                for key, item in wrong.items()
            )
            raise IdentityMismatchError(
                f"device {self.id!r} is not an instrument that driver {self.driver_name!r} can drive: {listing}",
                hint="Another instrument may be connected where this one should be. An operator must "
                "check the cabling or choose the right driver; nothing will be sent to it until then.",
                details={"mismatch": wrong, "reported": identity},
            )
        return identity

    async def precheck(self, command: str, params: Mapping[str, Any]) -> None:
        program = self._lm()
        cmd = program.commands.get(command)
        if cmd is None or not cmd.require:
            return
        env = self._lm_env(params)
        for expr, message in cmd.require:
            if not _truth(self._lm_eval(expr, env, f"{cmd.path}.require")):
                raise InterlockError(
                    f"{self.id}.{command} is refused: {message}",
                    hint="This is a precondition written in the driver file; satisfy it first.",
                )

    async def stop(self) -> None:
        """Send the file's ``stop:`` steps - all of them, even if one fails - then read the error queue.

        If the caller stops waiting (the lab's time limit for a stop), what is
        left is still written, without waiting for answers.  A stop that could
        not be confirmed - a query whose reply did not confirm it, an error line
        in answer to a ``send:``, the error queue - is an error, and the
        driver's ``state:`` is then back at the values the file gives it (those
        it has right after connecting): labmux no longer knows what the
        instrument does.
        """
        program = self._lm()
        if not program.stop:
            return
        safe = await self._lm_safe_state(program.stop)
        if not safe.failures:
            return
        first = safe.failures[0]
        if isinstance(first, LabmuxError):
            if len(safe.failures) > 1:
                first.details["other_failures"] = [error_to_dict(f) for f in safe.failures[1:]]
            first.details.setdefault("note", "every stop step was still sent")
            first.details.setdefault("sent", list(safe.sent))
            raise first
        raise DriverError(
            f"stopping {self.id!r} failed: {type(first).__name__}: {_show(first, 200)[1:-1]}",
            hint="Every stop step was still sent. Check the instrument in person.",
        ) from first

    # -- running a command ------------------------------------------------------

    async def _lm_run_command(self, name: str, params: Mapping[str, Any]) -> Any:
        program = self._lm()
        cmd = program.commands[name]
        self._lm_check_values(cmd, params)
        env = self._lm_env(params)
        run = _Run()
        try:
            result = await self._lm_execute(cmd, env, run)
        except asyncio.CancelledError:
            if cmd.acting:
                # The stop steps run in a task of their own: a second cancellation hurries
                # them, it does not skip them.
                await self._lm_quiet_stop(forget=run.touched)
            raise
        except LabmuxError as exc:
            if cmd.acting and run.touched:
                try:
                    await self._lm_after_failure(cmd, run, exc)
                except asyncio.CancelledError:
                    # Cancelled while the failure was being handled: the full stop, then go.
                    await self._lm_quiet_stop()
                    raise
            raise
        # Only now is what the command wanted to remember true.
        self._lm_state.update(run.assigned)
        return result

    async def _lm_execute(self, cmd: _Command, env: dict[str, Any], run: _Run) -> Any:
        program = self._lm()
        try:
            await self._lm_steps(cmd.steps, env, run)
            if cmd.acting and program.error_queue is not None:
                queued = await self._lm_drain(program.error_queue, cmd.path)
                run.drained = True
                if queued is not None:
                    raise queued
            if cmd.result is None:
                return None
            if isinstance(cmd.result, _Expr):
                return self._lm_eval(cmd.result, env, f"{cmd.path}.result")
            return {
                key: self._lm_eval(expr, env, f"{cmd.path}.result.{key}") for key, expr in cmd.result.items()
            }
        except LabmuxError:
            raise
        except Exception as exc:
            raise self._lm_unexpected(exc, cmd.name) from exc

    def _lm_unexpected(self, exc: Exception, doing: str) -> DriverError:
        return DriverError(
            f"{self.id}: {doing} failed in a way the driver did not foresee: {type(exc).__name__}: "
            f"{_show(exc, 200)[1:-1]}",
            hint="This is a defect in labmux's support for driver files, not in your request. Report it "
            "together with the driver file; check the instrument before going on.",
        )

    def _lm_check_values(self, cmd: _Command, params: Mapping[str, Any]) -> None:
        """Refuse values no instrument can mean before anything is rendered or sent."""
        for name, value in params.items():
            if isinstance(value, bool):
                continue
            if isinstance(value, (int, float)) and not _usable_number(value):
                raise InvalidParametersError(
                    f"{self.id}.{cmd.name}: {name} is not a finite number of a size an instrument takes; "
                    "nothing was sent",
                    hint="Check the value and its unit.",
                )
            rule = cmd.texts.get(name)
            if rule is None or not isinstance(value, str):
                continue
            if len(value) > rule.max_chars:
                raise InvalidParametersError(
                    f"{self.id}.{cmd.name}: {name} is {len(value)} characters long; at most "
                    f"{rule.max_chars} are accepted. Nothing was sent",
                    hint="Text sent to an instrument is short; see the parameter's description.",
                )
            if rule.regex is not None and rule.regex.fullmatch(value) is None:
                raise InvalidParametersError(
                    f"{self.id}.{cmd.name}: {name} = {_show(value, 40)} does not have the form "
                    f"{rule.shown}; nothing was sent",
                    hint="See the parameter's description for what it may hold.",
                )

    async def _lm_after_failure(self, cmd: _Command, run: _Run, exc: LabmuxError) -> None:
        """An acting command failed after it wrote to the instrument: leave nothing half-done.

        Every state value goes back to what the file gives it under ``state:``
        - the values right after connecting - and not to what it was before
        this command: what the command did before it failed is not known to
        have taken effect or not, and neither is what the commands before it
        set up.  That forgets more than this command changed (after a failed
        ``enable_output`` the SCPI file's ``setpoints_given`` is false again),
        which is the safe side.  The stop steps' own ``set:`` count if the
        stop went through cleanly.
        """
        program = self._lm()
        self._lm_state = dict(program.state)
        message = exc.message.rstrip(".")
        if cmd.on_failure == "nothing":
            exc.message = (
                f"{message}. Nothing was sent after this failure (on_failure: nothing in the driver "
                f"file): what the earlier steps of {cmd.name} did on the instrument is still in effect."
            )
            exc.details["after_failure"] = {"action": "nothing", "state": "reset to the values at connect"}
            return
        steps = program.stop if cmd.on_failure == "stop" else cmd.failure_steps
        what = "stop steps" if cmd.on_failure == "stop" else "on_failure steps"
        safe = await self._lm_safe_state(steps)
        sent = ", ".join(repr(text) for text in safe.sent) or "nothing"
        confirmed = not safe.failures
        if confirmed:
            exc.message = f"{message}. The driver then sent its {what} ({sent})."
        else:
            first = safe.failures[0]
            reason = first.message if isinstance(first, LabmuxError) else f"{type(first).__name__}: {first}"
            exc.message = (
                f"{message}. The driver then sent its {what} ({sent}), which did not go through "
                f"cleanly either: {_show(reason, 300)[1:-1]}"
            )
            exc.hint = _CHECK_IN_PERSON
        exc.details["after_failure"] = {
            "action": cmd.on_failure,
            "sent": list(safe.sent),
            "confirmed": confirmed,
            "failures": [error_to_dict(failure) for failure in safe.failures],
            # ...and then whatever the safe steps' own set: did, if they went through cleanly.
            "state": "reset to the values at connect",
        }

    async def _lm_quiet_stop(self, *, forget: bool = True) -> None:
        """The stop section after a cancellation.  Raises nothing but a cancellation."""
        program = self._lm()
        if forget:
            self._lm_state = dict(program.state)
        if not program.stop:
            return
        safe = await self._lm_safe_state(program.stop)
        if safe.failures:
            self.last_error = error_to_dict(safe.failures[0])

    # -- the safe state: stop steps -------------------------------------------------

    async def _lm_safe_state(self, steps: tuple[_Step, ...]) -> _SafeRun:
        """Send stop steps: all of them, whatever fails and whoever stops waiting.

        The steps run in a task of their own.  When the caller is cancelled -
        the lab's time limit for a stop, a second cancellation of a command -
        that task is told to hurry: it stops waiting for answers, writes what
        is left, and only then does the cancellation travel on.
        """
        safe = _SafeRun(steps, self._lm_env({}))
        # A read of this device that still holds the line after a short grace gives way: a stop
        # must not wait for the reply of a silent instrument (the read reports that it was
        # interrupted).  The grace lets an ordinary reply arrive first - a reply cut off
        # unread would still be on its way, and the stop could not be confirmed until it
        # had come (see _lm_settle).
        interrupt = asyncio.get_running_loop().call_later(_STOP_READ_GRACE_S, self._lm_interrupt_reads)
        worker = asyncio.ensure_future(self._lm_safe_worker(safe))
        worker.add_done_callback(lambda _: interrupt.cancel())
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError:
            safe.hurry = True
            worker.cancel()
            # Writes and short fixed waits only: this is brief.  Cancelled again, or the worker's own
            # cancellation: either way, go on.
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(worker)
            if safe.failures:
                self.last_error = error_to_dict(safe.failures[0])
                log.warning("%s: stop steps not confirmed: %s", self.id, _show(safe.failures[0], 300))
            raise
        return safe

    def _lm_interrupt_reads(self) -> None:
        """Interrupt the property reads of this device that are on the line (for a stop)."""
        for reading in list(self._lm_reading):
            if not reading.done():
                self._lm_interrupted.add(reading)
                reading.cancel()

    async def _lm_safe_worker(self, safe: _SafeRun) -> None:
        try:
            transport = self._lm_transport()
        except LabmuxError as exc:
            safe.failures.append(exc)
            return
        try:
            await self._lm_safe_steps(safe, transport)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if not safe.hurry or task is None:
                raise
            task.uncancel()
            await self._lm_safe_hurry(safe, transport)
        except Exception as exc:  # the steps record their own failures; this is the last line
            safe.failures.append(exc)
        if safe.failures:
            # A stop that was not confirmed: labmux no longer knows what the instrument does.
            self._lm_state = dict(self._lm().state)
        else:
            self._lm_state.update(safe.assigned)

    async def _lm_safe_steps(self, safe: _SafeRun, transport: StreamTransport) -> None:
        program = self._lm()
        steps = safe.steps
        # The section holds the line from its first message to its last, its short waits
        # included: nothing else may come between two stop messages, and a stop must not have
        # to queue for the line a second time half-way.  It waits for the line as long as the
        # lab gives it to stop - an exchange in progress ends within its own time limit, and a
        # read of this device has been interrupted (see _lm_safe_state).
        wait_for_line = max(transport.timeout_s, float(self.stop_timeout_s))
        failed = len(safe.failures)
        try:
            with contextlib.suppress(_OutOfStepError):
                async with transport.exclusive(timeout_s=wait_for_line):
                    while safe.position < len(steps):
                        await self._lm_safe_step(steps[safe.position], safe, transport)
                        safe.position += 1
                    if len(safe.failures) > failed:
                        # Every stop step still went out, but a reply was missing, extra or wrong:
                        # the transport resynchronises before the next exchange.
                        raise _OutOfStepError
        except CommandTimeoutError as exc:
            # Only taking the line raises here (each step records its own failures).
            unsent = ", ".join(repr(text) for text in self._lm_unsent(safe)) or "nothing"
            safe.failures.append(
                CommandTimeoutError(
                    f"{self.id}: the stop steps could not be sent ({unsent}): {exc.message}",
                    hint=_CHECK_IN_PERSON,
                )
            )
            return
        if program.error_queue is None:
            return
        try:
            async with asyncio.timeout(_STOP_DRAIN_S):
                queued = await self._lm_drain(program.error_queue, "stop")
            if queued is not None:
                safe.failures.append(queued)
        except TimeoutError:
            safe.failures.append(
                CommandTimeoutError(
                    f"{self.id}: the instrument's error queue could not be read within "
                    f"{_STOP_DRAIN_S:g} s after the stop steps, so the stop is not confirmed",
                    hint=_CHECK_IN_PERSON,
                )
            )
        except LabmuxError as exc:
            safe.failures.append(exc)

    async def _lm_safe_step(self, step: _Step, safe: _SafeRun, transport: StreamTransport) -> None:
        """One stop step.  Its failure is recorded, and the next step still runs."""
        program = self._lm()
        try:
            if step.when is not None and not _truth(self._lm_eval(step.when, safe.env, f"{step.path}.when")):
                return
            if step.kind == "send":
                assert step.template is not None
                text, shown = self._lm_render(step.template, safe.env, step.maps, f"{step.path}.send")
                limit = min(step.timeout_s or _STOP_REPLY_MAX_S, _STOP_REPLY_MAX_S)
                await self._lm_send(transport, text, limit, settle=False)
                safe.sent.append(shown)
                safe.written = safe.position
                # A stop the instrument refuses ('-85') must not be reported as done.
                await self._lm_listen(transport, shown, step.path, longest_s=_LATE_QUIET_STOP_S)
            elif step.kind == "query":
                assert step.template is not None
                text, shown = self._lm_render(step.template, safe.env, step.maps, f"{step.path}.query")
                limit = (
                    step.timeout_s
                    if step.timeout_s is not None
                    else min(program.stop_reply_s, transport.timeout_s)
                )
                try:
                    # A late answer to something else must not pass for this one's.
                    await self._lm_settle(transport, _LATE_QUIET_STOP_S)
                except CommunicationError as exc:
                    safe.failures.append(exc)  # the message goes out all the same
                try:
                    # What is waiting unread belongs to whatever went before: ask() drops it.
                    reply = await self._lm_ask(
                        transport, text, limit, settle=False, shapes=(step.expect, step.parse)
                    )
                except CommandTimeoutError:
                    safe.sent.append(shown)
                    raise
                safe.sent.append(shown)
                self._lm_reply(step, step.path, shown, reply, safe.env, safe.sent)
            elif step.kind == "wait":
                assert step.wait is not None
                seconds = self._lm_eval(step.wait, safe.env, f"{step.path}.wait_s")
                if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds > 0:
                    await self._sleep(min(float(seconds), _STOP_WAIT_MAX_S))
            else:
                for name, expr in step.assign.items():
                    value = self._lm_eval(expr, safe.env, f"{step.path}.set.{name}")
                    safe.assigned[name] = value
                    safe.env[name] = value
        except Exception as exc:
            safe.failures.append(exc)

    def _lm_unsent(self, safe: _SafeRun) -> list[str]:
        """The messages of the stop steps from ``safe.position`` on, as they may be shown."""
        out: list[str] = []
        for step in safe.steps[safe.position :]:
            if step.template is None or step.kind not in ("send", "query"):
                continue
            try:
                out.append(self._lm_render(step.template, safe.env, step.maps, step.path)[1])
            except LabmuxError:
                out.append(step.template.text)
        return out

    async def _lm_safe_hurry(self, safe: _SafeRun, transport: StreamTransport) -> None:
        """The caller stopped waiting: write what is left of the stop steps, wait for no answer."""
        try:
            # One exchange for all of them, like the section itself (see _lm_safe_steps).
            async with transport.exclusive(timeout_s=_STOP_REPLY_MAX_S):
                await self._lm_safe_hurry_writes(safe, transport)
        except CommandTimeoutError as exc:
            if safe.position < len(safe.steps):
                unsent = ", ".join(repr(text) for text in self._lm_unsent(safe)) or "nothing"
                safe.failures.append(
                    CommandTimeoutError(
                        f"{self.id}: the stop steps could not be sent ({unsent}): {exc.message}",
                        hint=_CHECK_IN_PERSON,
                    )
                )
            safe.position = len(safe.steps)
        if safe.unconfirmed:
            # Their answers (or refusals) are on the way to nobody: listen before the next request.
            # Several may come, of any shape: none of them can be told from another's.
            self._lm_late = max(self._lm_late, _LATE_QUIET_STOP_S)
            self._lm_late_mark = self._lm_late_shapes = None
        safe.failures.append(
            CommandTimeoutError(
                f"{self.id}: the time for stopping ran out before the instrument had confirmed the stop "
                f"steps; they were written without waiting for answers ({', '.join(map(repr, safe.sent))})",
                hint=_CHECK_IN_PERSON,
            )
        )

    async def _lm_safe_hurry_writes(self, safe: _SafeRun, transport: StreamTransport) -> None:
        start = safe.position
        if safe.written == start:
            # Written already; only the listen for a refusal was cut short.
            safe.unconfirmed.append(safe.sent[-1])
            start += 1
        for step in safe.steps[start:]:
            try:
                if step.when is not None and not _truth(
                    self._lm_eval(step.when, safe.env, f"{step.path}.when")
                ):
                    continue
                if step.kind in ("send", "query"):
                    assert step.template is not None
                    text, shown = self._lm_render(
                        step.template, safe.env, step.maps, f"{step.path}.{step.kind}"
                    )
                    await self._lm_send(transport, text, _STOP_REPLY_MAX_S, settle=False)
                    safe.sent.append(shown)
                    if step.kind == "query" or not self._lm().answers_queries_only:
                        safe.unconfirmed.append(shown)
                elif step.kind == "wait":
                    assert step.wait is not None
                    seconds = self._lm_eval(step.wait, safe.env, f"{step.path}.wait_s")
                    if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds > 0:
                        await self._sleep(min(float(seconds), _STOP_WAIT_MAX_S))
            except Exception as exc:
                safe.failures.append(exc)
        safe.position = len(safe.steps)

    # -- steps ---------------------------------------------------------------------

    async def _lm_steps(self, steps: Sequence[_Step], env: dict[str, Any], run: _Run) -> None:
        """Run steps in order.  Consecutive wire steps hold the transport; waits release it."""
        transport = self._lm_transport()
        i = 0
        while i < len(steps):
            if steps[i].kind in ("wait", "until"):
                await self._lm_step(steps[i], env, run, transport)
                i += 1
                continue
            async with transport.exclusive():
                while i < len(steps) and steps[i].kind not in ("wait", "until"):
                    await self._lm_step(steps[i], env, run, transport)
                    i += 1

    async def _lm_step(self, step: _Step, env: dict[str, Any], run: _Run, transport: StreamTransport) -> None:
        if step.when is not None and not _truth(self._lm_eval(step.when, env, f"{step.path}.when")):
            return
        if step.kind == "send":
            assert step.template is not None
            text, shown = self._lm_render(step.template, env, step.maps, f"{step.path}.send")
            run.touched = True
            await self._lm_send(transport, text, step.timeout_s)
            run.sent.append(shown)
            # An answer to this message is read now, before anything else is sent - also after
            # the last step, so that a refusal is this command's failure and not the next one's.
            await self._lm_listen(transport, shown, step.path)
        elif step.kind == "query":
            assert step.template is not None
            text, shown = self._lm_render(step.template, env, step.maps, f"{step.path}.query")
            run.touched = True
            reply = await self._lm_ask(transport, text, step.timeout_s, shapes=(step.expect, step.parse))
            run.sent.append(shown)
            self._lm_reply(step, step.path, shown, reply, env, run.sent)
        elif step.kind == "wait":
            assert step.wait is not None
            seconds = self._lm_eval(step.wait, env, f"{step.path}.wait_s")
            if (
                isinstance(seconds, bool)
                or not isinstance(seconds, (int, float))
                or not _usable_number(seconds)
                or seconds < 0
            ):
                raise DriverError(
                    f"{self._lm().source}: {step.path}.wait_s: {step.wait.text} gave {_show(seconds, 40)}, "
                    "not a number of seconds",
                    hint=_FILE_BUG,
                )
            await self._lm_wait(min(float(seconds), _MAX_WAIT_S))
        elif step.kind == "until":
            assert step.until is not None
            await self._lm_until(step, step.until, env, run, transport)
        else:
            for name, expr in step.assign.items():
                value = self._lm_eval(expr, env, f"{step.path}.set.{name}")
                if value is not None and not isinstance(value, (bool, int, float, str)):
                    raise DriverError(
                        f"{self._lm().source}: {step.path}.set.{name}: {expr.text} gave a "
                        f"{type(value).__name__}, which state cannot hold",
                        hint=_FILE_BUG,
                    )
                # Visible to the steps that follow; remembered only if the command succeeds.
                run.assigned[name] = value
                env[name] = value

    async def _lm_wait(self, seconds: float) -> None:
        if seconds < 1.0:
            await self._sleep(seconds)
            return
        tick = max(1.0, seconds / 200)
        done = 0.0
        while done < seconds:
            step = min(tick, seconds - done)
            await self._sleep(step)
            done += step
            report_progress(done / seconds, f"{max(0.0, seconds - done):.0f} s remaining")

    async def _lm_until(
        self, step: _Step, until: _Until, env: dict[str, Any], run: _Run, transport: StreamTransport
    ) -> None:
        started = self._now()
        slept = 0.0
        while True:
            text, shown = self._lm_render(until.template, env, step.maps, f"{step.path}.until.query")
            run.touched = True
            # One exchange per poll, checked within it: a reply that does not fit leaves the line
            # to be resynchronised before the next poll or command.
            async with transport.exclusive():
                reply = await self._lm_ask(
                    transport, text, step.timeout_s, shapes=(until.expect, until.parse)
                )
                self._lm_reply(until, f"{step.path}.until", shown, reply, env, run.sent)
                done = _truth(self._lm_eval(until.done, env, f"{step.path}.until.done"))
            if done:
                return
            # Time spent waiting for answers counts: the limit is on the clock, not on the pauses.
            elapsed = max(self._now() - started, slept)
            if elapsed >= until.timeout_s:
                raise CommandTimeoutError(
                    f"{self.id}: {until.done.text} was still not true after {_seconds(elapsed)} s of "
                    f"asking {shown!r} (last reply {_show(reply)})",
                    hint="The instrument may still be busy, or stuck. Read its properties before deciding "
                    "what to do next.",
                )
            report_progress(None, f"waiting until {until.done.text} ({elapsed:.0f} s)")
            pause = min(until.poll_s, until.timeout_s - elapsed)
            await self._sleep(pause)
            slept += pause

    # -- the wire --------------------------------------------------------------------

    async def _lm_send(
        self, transport: StreamTransport, text: str, timeout_s: float | None, *, settle: bool = True
    ) -> None:
        if settle:
            await self._lm_settle(transport)
        try:
            await transport.send(text, timeout_s=timeout_s)
        except CommunicationError as exc:
            _trim(exc)
            raise

    async def _lm_listen(
        self, transport: StreamTransport, shown: str, path: str, *, longest_s: float = _LATE_QUIET_MAX_S
    ) -> None:
        """After a ``send:``: wait the protocol's settle time for an answer the file says never comes.

        An instrument that answers queries only (``transport.queries_end_with``)
        never answers a ``send:``, so there is nothing to wait for.  Any other
        may refuse a message with an error line (NAMUR's ``-85``), and that
        line belongs to this message: it is read here, within the transport's
        ``resync_settle_s``, and fails the command (or is a stop failure).  A
        line that is no error means the file is wrong about this message - it
        is answered after all - and the command stops before that line can be
        taken for the answer to a later request.  Either way the exchange ends
        with an error, so the transport resynchronises before it writes again.
        """
        program = self._lm()
        if program.answers_queries_only:
            return
        window = min(transport.resync_settle_s, longest_s)
        try:
            # The first byte decides: a line that has begun within the window answers this
            # message even if it ends after the window ('-8' now, '5' a moment later).
            first: bytes | None = await transport.read_exactly(1, timeout_s=window)
        except CommandTimeoutError:
            return  # silent, as the file says
        except NotImplementedError:
            first = None  # a transport that reads whole lines only: listen for one
        except CommunicationError as exc:
            _trim(exc)
            raise
        if not isinstance(first, (bytes, bytearray)) or not first:
            try:
                line = await transport.receive(timeout_s=window)
            except CommandTimeoutError:
                return
            except CommunicationError as exc:
                _trim(exc)
                raise
        else:
            line = await self._lm_rest_of_line(transport, bytes(first), f"the answer to {shown!r}", longest_s)
        self._lm_check_reply(line, shown, path)  # an error rule names the refusal
        raise DeviceError(
            f"{self.id}: the instrument answered {_show(line)} to {shown!r}, which the driver file "
            f"sends without reading an answer ({program.source}: {path}.send); nothing more was sent "
            "in this exchange, so that this line cannot be taken for the answer to another request",
            hint="If the instrument acknowledges this message, the driver file must read the "
            "acknowledgement: write query: with expect: (e.g. expect: OK) instead of send:. If not, the "
            "line came late or by itself; read the device's properties before going on.",
            details={"sent": shown, "reply": _show(line)[1:-1]},
        )

    async def _lm_rest_of_line(
        self, transport: StreamTransport, first: bytes, what: str, longest_s: float
    ) -> str:
        """The line that began with ``first``, read to its end and decoded.

        Read through the read termination, however it is cut into pieces; a
        line that has begun must end within ``longest_s`` (bounded by the
        transport's time limit), or the line is out of step.  ``what`` names
        the line in messages ("the answer to 'STOP_1'", "a late reply").
        """
        program = self._lm()
        term = transport.read_termination.encode(transport.encoding)
        last = term[-1:]
        raw = first
        limit = min(transport.timeout_s, longest_s)
        try:
            while not raw.endswith(term):
                if len(raw) > program.max_reply_chars + len(term):
                    break  # reported below as a reply that is too long
                raw += await transport.read_until(last, timeout_s=limit)
        except CommandTimeoutError:
            raise CommunicationError(
                f"{self.id}: {what} began to arrive ({_show(raw.decode('ascii', 'replace'))}) but the "
                f"line did not end within {limit:g} s",
                hint="The line is out of step or garbled; labmux resynchronises it before the next "
                "request. Check the communication settings and the instrument.",
            ) from None
        except CommunicationError as exc:
            _trim(exc)
            raise
        try:
            text = raw.decode(transport.encoding)
        except UnicodeDecodeError:
            raise CommunicationError(
                f"{self.id}: {what} is not valid {transport.encoding}: "
                f"{_show(raw.decode('ascii', 'replace'))} (garbled)",
                hint="Wrong baud rate or framing usually shows up as garbage like this.",
            ) from None
        return text[: -len(transport.read_termination)] if text.endswith(transport.read_termination) else text

    async def _lm_ask(
        self,
        transport: StreamTransport,
        text: str,
        timeout_s: float | None,
        *,
        settle: bool = True,
        shapes: tuple[_Pattern | None, ...] = (),
    ) -> str:
        """Write a query and return its one-line reply.

        What arrived before the query was written answers nothing that is
        still asked - an answer to a ``send:`` is read right after it (see
        :meth:`_lm_listen`), a late reply is waited out (:meth:`_lm_settle`) -
        so :meth:`StreamTransport.ask` drops it.  Call it within an
        ``exclusive()`` block together with the checks of the reply: a reply
        that does not fit then ends the exchange with an error, and the
        transport resynchronises before the next request.  ``shapes``: what
        the reply may look like (``expect:``/``parse:``; none known: any line),
        for telling a late reply from a line nobody asked for.
        """
        limit = transport.timeout_s if timeout_s is None else timeout_s
        if settle:
            await self._lm_settle(transport)
        await self._lm_unasked(transport)
        try:
            reply = await transport.ask(text, timeout_s=timeout_s)
        except CommandTimeoutError:
            # The answer may still come: it must not be taken for the next one.
            self._lm_owe(transport, limit, shapes)
            raise
        except CommunicationError as exc:
            _trim(exc)
            raise
        except asyncio.CancelledError:
            self._lm_owe(transport, limit, shapes)
            raise
        return reply

    def _lm_owe(self, transport: StreamTransport, limit: float, shapes: tuple[_Pattern | None, ...]) -> None:
        """A query was left without its reply, which may still come: see :meth:`_lm_settle`."""
        if self._lm_late > 0:
            # Another reply is owed already: which line answers which cannot be told.
            self._lm_late_mark = self._lm_late_shapes = None
        else:
            self._lm_late_mark = transport.resync_mark()
            self._lm_late_shapes = tuple(shape for shape in shapes if shape is not None) or None
        self._lm_late = min(max(float(limit), 0.05), _LATE_QUIET_MAX_S)

    def _lm_in_step(self) -> None:
        """No reply is owed any more."""
        self._lm_late = 0.0
        self._lm_late_mark = self._lm_late_shapes = None

    def _lm_may_answer(self, line: str) -> bool:
        """Whether ``line`` has the shape of the reply still owed, or of an error reply."""
        shapes = self._lm_late_shapes
        if shapes is None:
            return True
        return any(shape.match(line) is not None for shape in shapes) or any(
            rule.pattern.match(line) is not None for rule in self._lm().error_rules
        )

    def _lm_resynchronised(self, transport: StreamTransport) -> tuple[bool, str | None]:
        """What the transport's resynchronisations since the owed reply went missing threw away.

        Whether the first of them dropped that reply: whole lines only, at
        least one of its shape.  A reply without a known shape (a query
        without ``expect:`` or ``parse:``) is never found there: any line
        would pass for it, a line the instrument sent by itself too.  And the
        beginning of a line that the latest of them dropped, whose rest comes
        next (``""``: none, or none ran; ``None``: not known).  Nothing is
        known when the reply is not (``_lm_late_mark``) or the transport
        cannot tell what it dropped.
        """
        mark = self._lm_late_mark
        if mark is None:
            return False, None
        now = transport.resync_mark()
        if now == mark:
            return False, ""
        term = transport.read_termination
        first = transport.dropped_in_resync(mark)
        came = False
        if first is not None and self._lm_late_shapes is not None:
            *lines, rest = first.decode(transport.encoding, "replace").split(term)
            came = not rest and any(self._lm_may_answer(line) for line in lines)
        last = transport.dropped_in_resync(now - 1)
        head = None if last is None else last.decode(transport.encoding, "replace").rpartition(term)[2]
        return came, head

    async def _lm_unasked(self, transport: StreamTransport) -> None:
        """Before a query: drop a line that has begun to arrive unasked - all of it.

        :meth:`StreamTransport.ask` drops what has arrived, but of a line that
        is still arriving it can drop only the first part, and the rest would
        read as the answer ('99.' dropped, '9 2' taken for the temperature).
        On a protocol whose instrument may send more than answers to queries
        (no ``transport.queries_end_with``) such a line is read to its end
        here and dropped.  Where every line answers a query this is not
        needed, and not done: reading a message-based instrument that has
        nothing to say is an error on some of them.
        """
        if self._lm().answers_queries_only:
            return
        for _ in range(32):
            try:
                first = await transport.read_exactly(1, timeout_s=0)
            except (CommandTimeoutError, NotImplementedError):
                return  # nothing has begun to arrive
            except CommunicationError as exc:
                _trim(exc)
                raise
            if not first:
                return
            try:
                await self._lm_rest_of_line(
                    transport,
                    bytes(first),
                    "a line nobody asked for",
                    min(transport.timeout_s, _LATE_QUIET_MAX_S),
                )
            except CommunicationError as exc:
                if not exc.message.endswith("(garbled)"):
                    raise  # it did not end: the line is out of step
                # Line noise, read to its end: dropped like any line nobody asked for.
        raise CommunicationError(
            f"{self.id}: the instrument keeps sending lines nobody asked for, so its answers cannot be "
            "matched to requests; nothing was sent",
            hint="An instrument that streams readings by itself must be switched to polled "
            "(query/response) operation. Check it in person.",
        )

    async def _lm_settle(self, transport: StreamTransport, longest_s: float | None = None) -> None:
        """After a reply that never came: wait until the line is silent, drop what still arrives.

        The transport resynchronises too before it writes, by a short
        silence; this waits for as long as the missing reply was given, which
        is what the driver knows about how late its instrument can be.

        Once a line that can be that reply has come - whole, and of its shape
        (:meth:`_lm_may_answer`) - the line need only be quiet for the
        transport's settle time.  That holds for a line dropped here and for
        one that the transport's resynchronisation dropped since the reply
        went missing (an emergency stop writes without waiting for this, see
        :meth:`StreamTransport.dropped_in_resync`).  A line of another shape,
        or the beginning of one, shortens nothing: the reply may still come.
        """
        quiet = self._lm_late
        if quiet <= 0:
            return
        if longest_s is not None:
            quiet = min(quiet, longest_s)
        settled = max(transport.resync_settle_s, 0.01)
        # head: the beginning of a line that a resynchronisation dropped, whose rest comes first here.
        came, head = self._lm_resynchronised(transport)
        if came:
            quiet = min(quiet, settled)  # the reply came, and went, during a resynchronisation
        started = time.monotonic()
        dropped = 0
        while True:
            line: str | None = None
            try:
                # A line that has begun counts, even if it ends after the quiet period: its tail
                # must not become the answer to the next request.
                first = await transport.read_exactly(1, timeout_s=quiet)
                if first:
                    line = await self._lm_rest_of_line(transport, bytes(first), "a late reply", quiet)
            except CommandTimeoutError:
                break  # silent for the whole period
            except NotImplementedError:
                with contextlib.suppress(CommandTimeoutError):
                    await transport.receive(timeout_s=quiet)
                break
            except CommunicationError as exc:
                if not isinstance(exc.__cause__, UnicodeDecodeError) and not exc.message.endswith(
                    "(garbled)"
                ):
                    _trim(exc)
                    raise
            dropped += 1
            # One request was left without its answer: once a line of its shape has come, it most
            # likely was that answer, and the line need only be quiet for the transport's settle
            # time.  (A line too garbled to tell counts, and so does any line where nothing is known
            # about what came before it.)
            if head is None or line is None or self._lm_may_answer(head + line):
                quiet = min(quiet, settled)
            head = ""
            if dropped >= 32 or time.monotonic() - started > 4 * self._lm_late + 1.0:
                raise CommunicationError(
                    f"{self.id}: the instrument keeps sending lines nobody asked for, so its answers "
                    "cannot be matched to requests; nothing was sent",
                    hint="An instrument that streams readings by itself must be switched to polled "
                    "(query/response) operation. Check it in person.",
                )
        self._lm_in_step()

    def _lm_reply(
        self,
        step: _Step | _Until | _Property,
        path: str,
        sent_text: str,
        reply: str,
        env: dict[str, Any],
        sent: Sequence[str],
    ) -> None:
        """Check a reply against the file: error rules first, then expect, parse, verify."""
        expect = None if isinstance(step, _Property) else step.expect
        verify = None if isinstance(step, _Until) else step.verify
        self._lm_check_reply(reply, sent_text, path, rules=step.error_replies)
        for pattern, what in ((expect, "expect"), (step.parse, "parse")):
            if pattern is None:
                continue
            found = pattern.match(reply)
            if found is None:
                raise DeviceError(
                    f"{self.id}: the instrument answered {_show(reply)} to {sent_text!r}, but the driver "
                    f"expects {pattern.text!r} ({self._lm().source}: {path}.{what})",
                    hint="The instrument refused or did not understand the request, or it is in a state "
                    "the driver file does not describe. Read its properties before retrying.",
                    details={"sent": sent_text, "reply": _show(reply)[1:-1]},
                )
            if what == "parse":
                env.update(found)
        if verify is not None and not _truth(self._lm_eval(verify, env, f"{path}.verify")):
            values = ", ".join(f"{n} = {_show(env.get(n), 30)[1:-1]}" for n in sorted(verify.names))
            raise DeviceError(
                f"{self.id}: after sending {', '.join(repr(s) for s in sent)} the instrument read back "
                f"{_show(reply)}, which fails the check {verify.text} ({values})",
                hint="The instrument did not take the setting as sent. Read its properties to see what "
                "it is doing now; it may be in local mode, or the value may be outside its range.",
                details={"sent": list(sent), "reply": _show(reply)[1:-1], "check": verify.text},
            )

    def _lm_check_reply(self, reply: str, sent_text: str, path: str, *, rules: bool = True) -> None:
        program = self._lm()
        if len(reply) > program.max_reply_chars:
            raise CommunicationError(
                f"{self.id}: the reply to {sent_text!r} is {len(reply)} characters long, more than the "
                f"{program.max_reply_chars} the driver accepts: {_show(reply)}",
                hint="Wrong communication settings or a desynchronised line usually look like this. "
                "Raise transport.max_reply_chars in the driver file only if the manual says so.",
            )
        if not rules:
            return
        for rule in program.error_rules:
            found = rule.pattern.match(reply)
            if found is None:
                continue
            code = found.get("code")
            meaning = rule.codes.get(_code_key(code)) if code is not None else None
            values = {**found, "meaning": meaning, "reply": reply}
            message = rule.message.render(values)
            if meaning and "meaning" not in rule.message.names:
                message = f"{message}: {meaning}"
            raise DeviceError(
                f"{self.id}: {message} (in reply to {sent_text!r})",
                device_code=code if isinstance(code, (int, str)) else None,
                hint="The instrument reported a fault. Read its properties and check it in person "
                "before retrying.",
                details={"sent": sent_text, "reply": _show(reply)[1:-1]},
            )

    async def _lm_drain(self, queue: _ErrorQueue, path: str) -> DeviceError | None:
        """Read the instrument's error queue until it is empty.

        Returns the error for the first entry (``None`` when the queue was
        empty); raises when the queue cannot be read to its end.
        """
        transport = self._lm_transport()
        env = self._lm_env({})
        text, shown = self._lm_render(queue.template, env, {}, "errors.after_command.query")
        first: dict[str, Any] | None = None
        entries = 0
        async with transport.exclusive():
            for _ in range(queue.max_reads):
                reply = await self._lm_ask(transport, text, queue.timeout_s, shapes=(queue.parse,))
                self._lm_check_reply(reply, shown, "errors.after_command")
                found = queue.parse.match(reply)
                if found is None:
                    raise DeviceError(
                        f"{self.id}: the error queue answered {_show(reply)} to {shown!r}, which does not have "
                        f"the shape {queue.parse.text!r} ({self._lm().source}: errors.after_command.parse)",
                        hint="The instrument's state is unknown; read its properties before going on.",
                    )
                if _truth(
                    self._lm_eval(queue.empty_when, {**env, **found}, "errors.after_command.empty_when")
                ):
                    break
                entries += 1
                if first is None:
                    first = {**found, "reply": reply}
            else:
                raise DeviceError(
                    f"{self.id}: the error queue was still not empty after {queue.max_reads} reads of {shown!r}",
                    hint="The instrument keeps reporting errors. Check it in person.",
                )
        if first is None:
            return None
        code = first.get("code")
        meaning = queue.codes.get(_code_key(code)) if code is not None else None
        message = queue.message.render({**first, "meaning": meaning})
        if meaning and "meaning" not in queue.message.names:
            message = f"{message}: {meaning}"
        more = f" ({entries - 1} more error(s) were queued)" if entries > 1 else ""
        return DeviceError(
            f"{self.id}: {message}{more} ({path})",
            device_code=code if isinstance(code, (int, str)) else None,
            hint="The instrument rejected part of the request. Read its properties to see what it is "
            "doing now before retrying.",
        )

    # -- properties --------------------------------------------------------------

    async def _lm_read(self, name: str) -> Any:
        try:
            return await self._lm_read_checked(name)
        except LabmuxError:
            raise
        except Exception as exc:
            raise self._lm_unexpected(exc, f"reading {name}") from exc

    async def _lm_read_checked(self, name: str) -> Any:
        program = self._lm()
        prop = program.properties[name]
        env = self._lm_env({})
        transport = self._lm_transport()
        text, shown = self._lm_render(prop.template, env, {}, f"{prop.path}.query")
        # The exchange runs in a task of its own, so that a stop can interrupt it (see
        # _lm_safe_state); a cancellation of the reader reaches it as well.
        exchange = asyncio.ensure_future(self._lm_read_exchange(prop, transport, text, shown, env))
        self._lm_reading.add(exchange)
        try:
            return await exchange
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if exchange in self._lm_interrupted and (current is None or not current.cancelling()):
                raise DeviceBusyError(
                    f"{self.id}.{name}: the read was interrupted by a stop of the device; nothing was read",
                    hint="Read it again once the stop is over.",
                ) from None
            raise
        finally:
            self._lm_reading.discard(exchange)
            self._lm_interrupted.discard(exchange)

    async def _lm_read_exchange(
        self, prop: _Property, transport: StreamTransport, text: str, shown: str, env: dict[str, Any]
    ) -> Any:
        # Checked and converted within the exchange: a reply that does not fit - an extra line,
        # an answer to something else - leaves the line to be resynchronised before the next one.
        async with transport.exclusive():
            reply = await self._lm_ask(transport, text, prop.timeout_s, shapes=(prop.parse,))
            return self._lm_value(prop, reply, shown, env)

    def _lm_value(self, prop: _Property, reply: str, shown: str, env: dict[str, Any]) -> Any:
        """A property's value from its reply, or a ``DeviceError`` that shows the reply."""
        program = self._lm()
        name = prop.name
        self._lm_reply(prop, prop.path, shown, reply, env, [shown])
        if prop.null_when is not None and _truth(
            self._lm_eval(prop.null_when, env, f"{prop.path}.null_when")
        ):
            return None
        strange = "The instrument may be in a state the driver file does not describe."
        if prop.value is not None:
            raw = self._lm_eval(prop.value, env, f"{prop.path}.value")
        else:
            raw = env.get("value")
        if prop.value_map is not None:
            key = _mapkey(raw)
            if key not in prop.value_map:
                raise DeviceError(
                    f"{self.id}.{name}: the instrument answered {_show(reply)}; the driver knows only "
                    f"{', '.join(repr(k) for k in prop.value_map)} ({program.source}: {prop.path}.map)",
                    hint=strange,
                )
            return prop.value_map[key]
        if prop.kind in ("number", "integer"):
            if isinstance(raw, str):
                try:
                    raw = float(raw)
                except ValueError:
                    raw = None
            if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not _usable_number(raw):
                raise DeviceError(
                    f"{self.id}.{name}: the instrument answered {_show(reply)}, which holds no usable number",
                    hint=strange,
                )
            value: int | float = raw
            if prop.scale is not None:
                value = value * _number(self._lm_eval(prop.scale, env, f"{prop.path}.scale"), "scale")
            if prop.offset is not None:
                value = value + _number(self._lm_eval(prop.offset, env, f"{prop.path}.offset"), "offset")
            if not _usable_number(value):
                raise DeviceError(
                    f"{self.id}.{name}: the instrument answered {_show(reply)}, which gives no usable number",
                    hint=strange,
                )
            if prop.kind == "integer":
                if not float(value).is_integer():
                    raise DeviceError(
                        f"{self.id}.{name}: {value!r} is not a whole number (reply {_show(reply)})",
                        hint=strange,
                    )
                return int(value)
            return value
        wanted = {"boolean": bool, "string": str}.get(prop.kind)
        if wanted is not None and not isinstance(raw, wanted):
            raise DeviceError(
                f"{self.id}.{name}: the reply {_show(reply)} gave {_show(raw, 40)}, which is not "
                f"{'true/false' if wanted is bool else 'text'} ({program.source}: {prop.path})",
                hint=strange,
            )
        if prop.allowed is not None and raw not in prop.allowed:
            raise DeviceError(
                f"{self.id}.{name}: the instrument answered {_show(reply)}; the property is one of "
                f"{', '.join(repr(v) for v in prop.allowed)}. Translate replies with map: "
                f"({program.source}: {prop.path})",
                hint=strange,
            )
        return raw

    # -- helpers -------------------------------------------------------------------

    def _lm_transport(self) -> StreamTransport:
        transport = self.transport
        if not isinstance(transport, StreamTransport):
            raise CommunicationError(
                f"device {self.id!r}: driver {self.driver_name!r} needs a stream transport (serial, TCP, VISA)",
                hint="Give the device a 'transport:' section of a stream type.",
            )
        return transport

    def _lm_env(self, params: Mapping[str, Any]) -> dict[str, Any]:
        env: dict[str, Any] = {
            name: value.get_secret_value() if isinstance(value, SecretStr) else value
            for name, value in self.options.model_dump().items()
        }
        env.update(self._lm_state)
        env.update(params)
        return env

    def _lm_eval(self, expr: _Expr, env: Mapping[str, Any], path: str) -> Any:
        try:
            return _evaluate(expr.tree, env)
        except _ExprError as exc:
            raise DriverError(f"{self._lm().source}: {path}: {expr.text}: {exc}", hint=_FILE_BUG) from None

    def _lm_render(
        self, template: _Template, env: Mapping[str, Any], maps: Mapping[str, Mapping[str, str]], path: str
    ) -> tuple[str, str]:
        """The message to send and how to show it (secret options masked), or an error before anything is sent."""
        program = self._lm()
        out: list[str] = []
        shown: list[str] = []
        for part in template.parts:
            if isinstance(part, str):
                out.append(part)
                shown.append(part)
                continue
            secret = bool(part.expr.names & program.secrets)
            name = part.expr.bare_name
            if name is not None and name in maps:
                value = env.get(name)
                word = maps[name].get(_mapkey(value))
                if word is None:
                    raise InvalidParametersError(
                        f"{self.id}: {name} = {'***' if secret else _show(value, 40)} cannot be sent: the "
                        f"driver knows only {', '.join(repr(k) for k in maps[name])}",
                        hint="Use one of the values listed; nothing was sent.",
                    )
                text = word
            else:
                value = self._lm_eval(part.expr, env, path)
                text = self._lm_format(value, part, path, secret)
                bad = next((c for c in text if not 32 <= ord(c) < 127 or c in program.forbidden), None)
                if bad is not None:
                    raise InvalidParametersError(
                        f"{self.id}: the value {'***' if secret else _show(text, 40)} for "
                        f"{{{part.expr.text}}} contains {_show(bad)}, "
                        "which could end the message and start another; nothing was sent",
                        hint="Text sent to an instrument may hold printable characters only, without line "
                        "breaks or the protocol's separators.",
                    )
            out.append(text)
            shown.append("***" if secret else text)
        message = "".join(out)
        if len(message) > _MAX_MESSAGE_CHARS:
            raise InvalidParametersError(
                f"{self.id}: the message for {path} would be {len(message)} characters long; nothing was sent",
                hint=f"A message to an instrument has at most {_MAX_MESSAGE_CHARS} characters; check "
                "the values and their units.",
            )
        return message, "".join(shown)

    def _lm_format(self, value: Any, part: _Field, path: str, secret: bool = False) -> str:
        where = f"{{{part.expr.text}}}"
        source = self._lm().source
        if value is None:
            raise DriverError(
                f"{source}: {path}: {where} has no value",
                hint="An optional parameter was not given; guard the step with 'when: <name>'.",
            )
        if isinstance(value, bool):
            raise DriverError(
                f"{source}: {path}: {where} is true/false; translate it with 'map:' or int()",
                hint=_FILE_BUG,
            )
        if isinstance(value, str):
            if part.spec:
                raise DriverError(f"{source}: {path}: {where} is text; it takes no format", hint=_FILE_BUG)
            return value
        if not isinstance(value, (int, float)):
            raise DriverError(
                f"{source}: {path}: {where} is a {type(value).__name__}; only numbers and words can be "
                "written into a message. Nothing was sent",
                hint=_FILE_BUG,
            )
        try:
            return _format_number(value, part.spec)
        except _FormatError as exc:
            shown = "***" if secret else _show(value, 40)[1:-1]
            if exc.value_at_fault:
                raise InvalidParametersError(
                    f"{self.id}: {part.expr.text} = {shown} {exc.reason}; nothing was sent",
                    hint="Check the value and its unit. (For the author of the driver file: a field with "
                    "the format d needs round() or int() around a value that can have decimals.)",
                ) from None
            raise DriverError(f"{source}: {path}: {where}: {exc.reason}", hint=_FILE_BUG) from None


# ==============================================================================
# YAML


class _RefusedError(Exception):
    pass


class _YamlInt(int):
    """A whole number that YAML read from text it does not write back the same way (``010`` is 8)."""

    source: str = ""


class _YamlFloat(float):
    """A number that YAML read from text it does not write back the same way (``1.50``, ``1e3``)."""

    source: str = ""


def _yaml_number_text(value: object) -> str | None:
    """The text a number was written as in the file, when YAML changed it (``"010"``), else ``None``."""
    if isinstance(value, (_YamlInt, _YamlFloat)):
        return value.source
    return None


def _plain_value(value: object) -> object:
    """``value`` without the :class:`_YamlInt` / :class:`_YamlFloat` wrapper."""
    if isinstance(value, _YamlInt):
        return int(value)
    if isinstance(value, _YamlFloat):
        return float(value)
    return value


def _quote_advice(value: object) -> str:
    written = _yaml_number_text(value)
    if written is not None:
        return f'write it in quotes, "{written}": unquoted, YAML reads {written} as the number {_plain_value(value)!r}'
    return f'write it in quotes, "{_mapkey(value)}"'


class _SafeLoader(yaml.SafeLoader):
    """PyYAML's safe loader, minus aliases, merge keys, duplicate keys and unbounded nesting.

    YAML 1.1 rewrites some text before a program sees it: ``010`` is 8,
    ``1:30`` is 90, ``yes`` and ``true`` are the same key.  Numbers whose text
    YAML would not write back the same way are handed over as :class:`_YamlInt`
    / :class:`_YamlFloat`, which remember what the file said, so that the
    places where a word goes to the wire can refuse them; keys are compared
    after YAML has read them, so that ``1`` and ``01`` are reported as the same.
    """

    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self._lm_depth = 0
        self._lm_nodes = 0

    def compose_node(self, parent: yaml.Node | None, index: int) -> yaml.Node | None:
        event = self.peek_event()  # type: ignore[no-untyped-call]
        if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None):
            raise _RefusedError(
                f"line {event.start_mark.line + 1}: anchors and aliases (&name, *name, <<:) are not "
                "allowed in a driver file; write the values out"
            )
        self._lm_nodes += 1
        if self._lm_nodes > _MAX_YAML_NODES:
            raise _RefusedError(f"the file has more than {_MAX_YAML_NODES} values")
        self._lm_depth += 1
        if self._lm_depth > _MAX_DEPTH:
            raise _RefusedError(
                f"line {event.start_mark.line + 1}: nested more than {_MAX_DEPTH} levels deep"
            )
        try:
            return super().compose_node(parent, index)
        finally:
            self._lm_depth -= 1

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Hashable, Any]:
        seen: dict[Any, str] = {}
        for key_node, _ in node.value:
            line = key_node.start_mark.line + 1
            if key_node.tag == "tag:yaml.org,2002:merge":
                raise _RefusedError(
                    f"line {line}: merge keys ('<<:') are not allowed in a driver file; write the "
                    "values out where they belong"
                )
            if not isinstance(key_node, yaml.ScalarNode):
                continue
            key = self.construct_object(key_node)
            # Compared as Python compares them: true, yes and 1 are one key of a dict.
            marker = key + 0 if isinstance(key, (_YamlInt, _YamlFloat)) else key
            try:
                hash(marker)
            except TypeError:
                continue
            if marker in seen:
                first = seen[marker]
                same = (
                    f"the key {key_node.value!r} appears twice in the same section"
                    if first == key_node.value
                    else f"the keys {first!r} and {key_node.value!r} mean the same to YAML ({_describe(key)})"
                )
                raise _RefusedError(f"line {line}: {same}; the second would silently replace the first")
            seen[marker] = key_node.value
        return super().construct_mapping(node, deep=deep)

    def construct_yaml_int(self, node: yaml.ScalarNode) -> int:
        value: int = super().construct_yaml_int(node)
        if str(value) != node.value:
            wrapped = _YamlInt(value)
            wrapped.source = node.value
            return wrapped
        return value

    def construct_yaml_float(self, node: yaml.ScalarNode) -> float:
        value: float = super().construct_yaml_float(node)
        if repr(value) != node.value:
            wrapped = _YamlFloat(value)
            wrapped.source = node.value
            return wrapped
        return value


_SafeLoader.add_constructor("tag:yaml.org,2002:int", _SafeLoader.construct_yaml_int)
_SafeLoader.add_constructor("tag:yaml.org,2002:float", _SafeLoader.construct_yaml_float)


def _node_lines(node: yaml.Node) -> dict[str, int]:
    """``path -> line`` for every value of a composed document, in the reader's path notation."""
    lines: dict[str, int] = {}
    todo: list[tuple[yaml.Node, str]] = [(node, "")]
    while todo:
        current, path = todo.pop()
        if path:
            lines.setdefault(path, current.start_mark.line + 1)
        if isinstance(current, yaml.MappingNode):
            for key, value in current.value:
                if isinstance(key, yaml.ScalarNode):
                    child = f"{path}.{key.value}" if path else str(key.value)
                    lines[child] = key.start_mark.line + 1
                    todo.append((value, child))
        elif isinstance(current, yaml.SequenceNode):
            for i, item in enumerate(current.value):
                todo.append((item, f"{path}[{i}]"))
    return lines


def _parse_yaml(text: str, source: str) -> tuple[Any, dict[str, int]]:
    """The data of a driver file and the line of every path in it."""
    loader = _SafeLoader(text)
    try:
        node = loader.get_single_node()
        if node is None:
            return None, {}
        data = loader.construct_document(node)
        return data, _node_lines(node)
    except _RefusedError as exc:
        raise ConfigurationError(f"{source}: {exc}", hint="See docs/declarative-drivers.md.") from None
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f"line {mark.line + 1}, column {mark.column + 1}: " if mark is not None else ""
        problem = getattr(exc, "problem", None) or str(exc)
        raise ConfigurationError(
            f"{source}: {where}not valid YAML: {_show(problem, 200)[1:-1]}",
            hint="Check indentation and quoting near that line; text with ':' or '{' needs quotes.",
        ) from None
    except (ValueError, OverflowError, TypeError) as exc:
        # PyYAML's own constructors: a 5000-digit number, 2024-13-45, 0x_ ...
        raise ConfigurationError(
            f"{source}: not valid YAML: a value cannot be read ({_show(exc, 160)[1:-1]})",
            hint="Quote values that are meant as text (serial numbers, dates, firmware versions).",
        ) from None
    except RecursionError:
        raise ConfigurationError(
            f"{source}: the file is nested too deeply", hint="See docs/declarative-drivers.md."
        ) from None
    finally:
        loader.dispose()


# ==============================================================================
# reading a definition


_TOP_KEYS = (
    "labmux_driver",
    "driver",
    "vendor",
    "model",
    "description",
    "maturity",
    "transport",
    "options",
    "state",
    "identify",
    "errors",
    "capabilities",
    "properties",
    "commands",
    "stop",
    "limits",
    "risks",
    "escalations",
    "extensions",
    "checks",
)
_STEP_KEYS = (
    "send",
    "query",
    "expect",
    "parse",
    "verify",
    "map",
    "wait_s",
    "when",
    "until",
    "set",
    "timeout_s",
    "error_replies",
    "read",
)
_STEP_ACTIONS = ("send", "query", "wait_s", "until", "set")
_STEP_ALLOWED = {
    "send": {"send", "map", "when", "timeout_s"},
    "query": {"query", "expect", "parse", "verify", "map", "when", "timeout_s", "error_replies", "read"},
    "wait_s": {"wait_s", "when"},
    "until": {"until", "map", "when", "timeout_s", "read"},
    "set": {"set", "when"},
}
_COMMAND_KEYS = ("steps", "unsupported", "result", "require", "on_failure")
_EXT_COMMAND_KEYS = (
    "description",
    "risk",
    "params",
    "result",
    "long_running",
    "idempotent",
    "allowed_while_busy",
    "always_confirm",
    "operator_checks",
    "opt_in",
    "stop",
    "steps",
    "require",
    "on_failure",
)
_PROPERTY_KEYS = (
    "query",
    "parse",
    "verify",
    "map",
    "scale",
    "offset",
    "value",
    "null_when",
    "timeout_s",
    "error_replies",
)
_EXT_PROPERTY_KEYS = ("description", "type", "unit", "enum", *_PROPERTY_KEYS)
_PARAM_KEYS = (
    "type",
    "description",
    "unit",
    "minimum",
    "maximum",
    "enum",
    "pattern",
    "max_length",
    "default",
    "optional",
)
_OPTION_KEYS = (
    "type",
    "description",
    "minimum",
    "maximum",
    "enum",
    "pattern",
    "max_length",
    "default",
    "secret",
)
_UNTIL_KEYS = ("query", "expect", "parse", "done", "poll_s", "timeout_s", "error_replies")


@dataclasses.dataclass
class _Scope:
    """What the expressions of one command or property may refer to."""

    #: name -> schema node of parameters, options and state (what templates may use).
    sendable: dict[str, dict[str, Any]]
    #: names read from replies so far (verify / result / until.done only), and their kinds.
    captures: dict[str, str] = dataclasses.field(default_factory=dict)
    #: names whose value can reach a message that is sent: fields of templates,
    #: words chosen with map:, a wait_s that a message follows - each only if
    #: the value can change it.
    wired: set[str] = dataclasses.field(default_factory=set)
    #: names whose value can reach this command's result: (it counts as used
    #: for the command's own parameters, but state that only a result returns
    #: reaches no instrument).
    returned: set[str] = dataclasses.field(default_factory=set)
    #: state name -> the names whose values set: keeps in it (they count as
    #: used only if that state reaches a message somewhere in the file).
    stored: dict[str, set[str]] = dataclasses.field(default_factory=dict)
    #: names used in the when: of a step that sends (or of a wait a message
    #: follows): they decide whether, or when, a message goes out.
    conditions: set[str] = dataclasses.field(default_factory=set)


def _scalar_kind(node: Mapping[str, Any]) -> tuple[str | None, bool, bool]:
    """``(type, constrained, nullable)`` of a schema node: the JSON type of its
    non-null value, whether its values are a closed or patterned set, and whether
    it may be null."""
    kinds: list[str] = []
    constrained = any(key in node for key in ("enum", "pattern", "const", "x-pattern"))
    raw = node.get("type")
    if isinstance(raw, str):
        kinds.append(raw)
    elif isinstance(raw, list):
        kinds.extend(str(k) for k in raw)
    for key in ("anyOf", "oneOf"):
        for branch in node.get(key, ()):
            if isinstance(branch, Mapping):
                sub, sub_constrained, _ = _scalar_kind(branch)
                if sub is not None:
                    kinds.append(sub)
                    constrained = constrained or sub_constrained
                elif branch.get("type") == "null":
                    kinds.append("null")
    nullable = "null" in kinds
    values = [k for k in kinds if k != "null"]
    if len(set(values)) != 1:
        return None, constrained, nullable
    return values[0], constrained, nullable


def _value_kind(node: Mapping[str, Any]) -> str:
    """The kind of a schema node for :func:`_infer`."""
    kind, _, _ = _scalar_kind(node)
    if kind in ("integer", "number", "boolean", "string"):
        return kind
    if "const" in node and isinstance(node["const"], str):
        return "string"
    return "any"


def _template_items(template: _Template, maps: Mapping[str, Mapping[str, str]]) -> list[_Item]:
    """The shape of the texts a template can produce, for :func:`_may_coincide`."""
    items: list[_Item] = []
    for part in template.parts:
        if isinstance(part, str):
            items.extend(_literal_items(part))
            continue
        name = part.expr.bare_name
        if name is not None and name in maps:
            chars = frozenset(c for word in maps[name].values() for c in word.upper())
            items.append((chars, True))
        elif part.kind or part.spec:
            items.extend(_number_items(part))
        else:
            items.append((None, True))
    return items


def _shown_word(template: _Template) -> str:
    return "".join(p if isinstance(p, str) else "{" + p.expr.text + "}" for p in template.word)


class _Reader:
    """Turns a definition into a :class:`_Program` plus class attributes, collecting every problem."""

    def __init__(self, data: Mapping[str, Any], source: str, *, accept_maturity: bool = False) -> None:
        self.data = data
        self.source = source
        self.accept_maturity = accept_maturity
        self.problems: list[str] = []
        self.warnings: list[str] = []
        self.forbidden = _DEFAULT_FORBIDDEN
        self.options: dict[str, dict[str, Any]] = {}
        self.option_rules: dict[str, _TextRule] = {}
        self.secrets: set[str] = set()
        self.state: dict[str, Any] = {}
        self.cap_classes: list[type] = []
        self.cap_commands: dict[str, tuple[CommandSpec, Callable[..., Any]]] = {}
        self.cap_properties: dict[str, tuple[PropertySpec, Callable[..., Any]]] = {}
        self.required: dict[str, str] = {}
        self.queries_end_with: str | None = None
        #: How long the driver listens after a send: (``transport.defaults.resync_settle_s``).
        self.settle_s = _DEFAULT_SETTLE_S
        #: The capabilities could not be read: problems that follow from that are not reported.
        self.capabilities_failed = False
        self.coincide_budget = [_COINCIDE_BUDGET]
        #: Expression evaluations left for deciding which names can change a value.
        self.probe_budget = [_PROBE_BUDGET]
        #: Every scope read, for the file-wide question which state reaches a message.
        self.scopes: list[_Scope] = []
        #: (parameters, required, scope, path) of each command, checked once the file is read.
        self.param_checks: list[tuple[dict[str, dict[str, Any]], list[str], _Scope, str]] = []

    # -- generic readers ------------------------------------------------------------

    def problem(self, path: str, message: str) -> None:
        self.problems.append(f"{path}: {message}" if path else message)

    def mapping(
        self,
        value: Any,
        path: str,
        keys: Sequence[str] | None,
        *,
        required: Sequence[str] = (),
        what: str = "",
    ) -> dict[str, Any] | None:
        if not isinstance(value, Mapping):
            self.problem(path, f"expected a section of 'key: value' lines{what}, got {_describe(value)}")
            return None
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                if isinstance(key, bool):
                    self.problem(
                        path,
                        f"the key {key!r} must be text: quote it (unquoted on/off, yes/no and "
                        "true/false are read as true or false)",
                    )
                else:
                    self.problem(path, f"the key {_describe(key)} must be text: {_quote_advice(key)}")
                continue
            if keys is not None and key not in keys:
                hint = _close(key, keys)
                self.problem(
                    f"{path}.{key}" if path else key,
                    f"unknown key; {hint or 'allowed here: ' + ', '.join(keys)}",
                )
                continue
            out[key] = item
        for key in required:
            if key not in value:
                self.problem(path, f"'{key}' is missing")
        return out

    def text(self, value: Any, path: str, *, limit: int = 2000, empty_ok: bool = False) -> str | None:
        if not isinstance(value, str) or (not empty_ok and not value.strip()):
            self.problem(path, f"expected text, got {_describe(value)}")
            return None
        if len(value) > limit:
            self.problem(path, f"longer than {limit} characters")
            return None
        return value

    def number(
        self,
        value: Any,
        path: str,
        *,
        low: float | None = None,
        high: float | None = None,
        positive: bool = False,
    ) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not _usable_number(value):
            self.problem(path, f"expected a number, got {_describe(value)}")
            return None
        if positive and value <= 0:
            self.problem(path, f"must be greater than 0, got {value + 0!r}")
            return None
        if (low is not None and value < low) or (high is not None and value > high):
            bounds = (
                f"between {low:g} and {high:g}"
                if low is not None and high is not None
                else (f"at least {low:g}" if low is not None else f"at most {high:g}")
            )
            self.problem(path, f"must be {bounds}, got {value + 0!r}")
            return None
        return float(value)

    def boolean(self, value: Any, path: str) -> bool | None:
        if not isinstance(value, bool):
            self.problem(path, f"expected true or false, got {_describe(value)}")
            return None
        return value

    def name(self, value: Any, path: str, what: str) -> str | None:
        if not isinstance(value, str) or not _NAME_RE.match(value):
            self.problem(
                path,
                f"{_show(value, 40)} is not a valid {what} name: lowercase letters, digits and '_', "
                "starting with a letter (at most 48 characters)",
            )
            return None
        return value

    def scope(self, sendable: dict[str, dict[str, Any]]) -> _Scope:
        """A new scope, registered for the file-wide use checks."""
        scope = _Scope(sendable)
        self.scopes.append(scope)
        return scope

    def reaching(self, expr: _Expr, scope: _Scope) -> set[str]:
        """The names in ``expr`` whose value can change the value of ``expr``.

        ``{voltage_v + 0 * current_limit_a:.3f}`` names ``current_limit_a``,
        but no value of it can reach the message.  Decided by evaluating the
        expression for a few values of each name (per kind) while the others
        are held; a name that cannot be tried that way counts as reaching.
        """
        names = set(expr.names)
        if expr.bare_name is not None or not names:
            return names
        probes: dict[str, tuple[Any, ...]] = {}
        out: set[str] = set()
        for name in names:
            values = self.probe_values(name, scope)
            if values is None:
                out.add(name)
            else:
                probes[name] = values
        for name in sorted(probes):
            if self.can_change(expr, name, probes):
                out.add(name)
        return out

    def probe_values(self, name: str, scope: _Scope) -> tuple[Any, ...] | None:
        """Values to try for ``name``, or ``None`` when it cannot be tried."""
        if name in scope.captures:
            kind = scope.captures[name]
            return {"number": _PROBE_NUMBERS, "integer": _PROBE_INTEGERS}.get(kind, _PROBE_TEXTS)
        node = scope.sendable.get(name)
        if node is None:
            return None
        if isinstance(node.get("enum"), list) and node["enum"]:
            return tuple(node["enum"])
        if "const" in node:
            return (node["const"],)
        kind = _value_kind(node)
        if kind == "boolean":
            return (False, True)
        if kind == "integer":
            return _PROBE_INTEGERS
        if kind == "number":
            return _PROBE_NUMBERS
        if kind == "string":
            return _PROBE_TEXTS
        return None

    def can_change(self, expr: _Expr, name: str, probes: Mapping[str, tuple[Any, ...]]) -> bool:
        """Whether some value of ``name`` changes ``expr``, with the other names held at a few values."""
        others = sorted(n for n in probes if n != name)
        for base in range(4 if others else 1):
            env = {n: probes[n][(base * 5 + 3 * i) % len(probes[n])] for i, n in enumerate(others)}
            seen: set[tuple[str, Any]] = set()
            for value in probes[name]:
                if self.probe_budget[0] <= 0:
                    return True  # too much to try: count it as used rather than refuse the file
                self.probe_budget[0] -= 1
                env[name] = value
                seen.add(_outcome(expr, env))
                if len(seen) > 1:
                    return True
        return False

    def kinds(self, scope: _Scope) -> dict[str, str]:
        out = {name: _value_kind(node) for name, node in scope.sendable.items()}
        out.update(scope.captures)
        return out

    def expr(
        self,
        value: Any,
        path: str,
        allowed: Iterable[str],
        scope: _Scope | None = None,
        *,
        numeric: bool = False,
    ) -> _Expr | None:
        try:
            expr = _compile_expr(value)
        except ValueError as exc:
            self.problem(path, str(exc))
            return None
        known = set(allowed)
        unknown = sorted(expr.names - known)
        for name in unknown:
            if scope is not None and name in scope.captures:
                self.problem(
                    path,
                    f"{name!r} is read from a reply; values from replies may only be used in verify:, "
                    "result:, value:, until.done: and null_when:, never to decide what is sent",
                )
            else:
                hint = _close(name, known)
                listing = ", ".join(sorted(known)) or "(none)"
                self.problem(path, f"unknown name {name!r}; {hint or 'names you can use here: ' + listing}")
        if scope is not None and not unknown:
            found: list[str] = []
            kind = _infer(expr.tree, self.kinds(scope), found)
            for mistake in found:
                self.problem(path, mistake)
            if numeric and not found and kind in ("string", "boolean"):
                what = "text" if kind == "string" else "true/false"
                self.problem(path, f"{expr.text} gives {what}; a number is needed here")
        return expr

    def free_text(self, names: Iterable[str], scope: _Scope) -> list[str]:
        """The names among ``names`` whose values a caller may choose freely as text."""
        out: list[str] = []
        for name in names:
            node = scope.sendable.get(name)
            if node is None:
                continue
            kind, constrained, _ = _scalar_kind(node)
            if kind == "string" and not constrained:
                out.append(name)
        return sorted(out)

    def template(
        self,
        value: Any,
        path: str,
        scope: _Scope,
        maps: Mapping[str, Mapping[str, str]],
        *,
        query: bool | None,
    ) -> _Template | None:
        try:
            template = _compile_template(value, self.forbidden)
        except ValueError as exc:
            self.problem(path, str(exc))
            return None
        kinds = self.kinds(scope)
        for field in template.fields:
            names = field.expr.names
            unknown = names - set(scope.sendable)
            if unknown:
                scope.wired |= names  # reported below; a second problem about its use would be noise
                self.expr(field.expr.text, path, scope.sendable, scope)
                continue
            scope.wired |= self.reaching(field.expr, scope)
            name = field.expr.bare_name
            if name is not None and name in maps:
                continue
            refused = False
            for item in sorted(names):
                node = scope.sendable[item]
                kind, constrained, _ = _scalar_kind(node)
                if kind not in ("integer", "number", "boolean", "string") and "x-state" not in node:
                    self.problem(
                        path,
                        f"{{{field.expr.text}}}: {item!r} is a structured value or has no single type; only "
                        "numbers and words can be written into a message",
                    )
                    refused = True
                elif kind == "string" and not constrained:
                    self.problem(
                        path,
                        f"{{{field.expr.text}}}: {item!r} is free text, which could smuggle extra commands "
                        "onto the wire; translate it with map:, or (for an extension) give the parameter "
                        "an enum or a pattern",
                    )
                    refused = True
                elif kind == "boolean" and name == item:
                    self.problem(
                        path,
                        f"{{{item}}} is true/false; say which word to send for each with "
                        f"map: {{{item}: {{true: ON, false: OFF}}}}",
                    )
                    refused = True
            if refused:
                continue
            found: list[str] = []
            kind = _infer(field.expr.tree, kinds, found)
            for mistake in found:
                self.problem(path, f"{{{field.expr.text}}}: {mistake}")
            if kind == "string" and field.spec:
                self.problem(path, f"{{{field.expr.text}:{field.spec}}}: text takes no format")
            elif kind == "boolean":
                self.problem(
                    path,
                    f"{{{field.expr.text}}} is true/false; write int(...) for 1/0, or send words with map:",
                )
            elif kind == "number" and field.kind in ("d", "x", "X"):
                self.warnings.append(
                    f"{path}: {{{field.expr.text}:{field.spec}}} can have decimals, and the format "
                    f"{field.spec!r} takes whole numbers only: a call with such a value fails. Write "
                    f"{{round({field.expr.text}):{field.spec}}} (tenths of a degree: "
                    "{round(temperature_c * 10):+05d})"
                )
        if query is not None and self.queries_end_with and template.word:
            last = template.word[-1]
            ends = isinstance(last, str) and last.endswith(self.queries_end_with)
            shown = _shown_word(template)
            if query and not ends:
                self.problem(
                    path,
                    f"{shown!r} does not end with {self.queries_end_with!r}, so the instrument "
                    "will not answer it (transport.queries_end_with); use send: for commands",
                )
            elif not query and ends:
                self.problem(
                    path,
                    f"{shown!r} is a query (ends with {self.queries_end_with!r}): its answer must "
                    "be read; use query: instead of send:",
                )
        return template

    def pattern(self, value: Any, path: str) -> _Pattern | None:
        try:
            return _compile_pattern(value)
        except ValueError as exc:
            self.problem(path, str(exc))
            return None

    def message(self, value: Any, path: str, allowed: Iterable[str]) -> _Message | None:
        try:
            message = _compile_message(value)
        except ValueError as exc:
            self.problem(path, str(exc))
            return None
        known = set(allowed)
        for name in sorted(message.names - known):
            self.problem(path, f"unknown placeholder {{{name}}}; available: {', '.join(sorted(known))}")
        return message

    def word(self, value: Any, path: str) -> str | None:
        """A word that is sent to or compared with the instrument: text only, written as in the file."""
        if isinstance(value, bool) or not isinstance(value, str):
            if isinstance(value, (int, float)):
                self.problem(path, f"the word to send must be text: {_quote_advice(value)}")
            else:
                self.problem(path, f"expected the word to send, got {_describe(value)}")
            return None
        return value

    def key_text(self, key: Any, path: str, what: str) -> str | None:
        """A key that is compared with text from the instrument (a reply word, an error code)."""
        if isinstance(key, (list, dict)) or key is None:
            self.problem(path, f"the {what} {_describe(key)} must be a single value")
            return None
        if isinstance(key, float) and not isinstance(key, _YamlFloat) and not key.is_integer():
            self.problem(path, f"the {what} {_describe(key)} must be text: {_quote_advice(key)}")
            return None
        if _yaml_number_text(key) is not None:
            self.problem(
                path, f"the {what} {_yaml_number_text(key)} is not what YAML reads: {_quote_advice(key)}"
            )
            return None
        return _mapkey(key)

    def codes(self, value: Any, path: str) -> dict[str, str]:
        out: dict[str, str] = {}
        if value is None:
            return out
        if not isinstance(value, Mapping):
            self.problem(path, f"expected 'code: meaning' lines, got {_describe(value)}")
            return out
        for key, meaning in value.items():
            if isinstance(key, bool):
                self.problem(path, f"the code {key!r} must be a number or text")
                continue
            text_key = self.key_text(key, path, "code")
            if text_key is None:
                continue
            text = self.text(meaning, f"{path}.{key}", limit=200)
            if text is not None:
                out[_code_key(text_key)] = text
        return out

    def timeout(self, raw: Mapping[str, Any], path: str, *, high: float = 3600) -> float | None:
        if "timeout_s" not in raw:
            return None
        return self.number(raw["timeout_s"], f"{path}.timeout_s", positive=True, high=high)

    def text_rule(self, raw: Mapping[str, Any], path: str) -> tuple[_TextRule, str | None]:
        """The length limit and pattern of a text parameter or option, checked."""
        max_chars = _MAX_TEXT_CHARS
        if "max_length" in raw:
            given = raw["max_length"]
            if isinstance(given, bool) or not isinstance(given, int) or not 1 <= given <= _MAX_MESSAGE_CHARS:
                self.problem(
                    f"{path}.max_length", f"expected a whole number between 1 and {_MAX_MESSAGE_CHARS}"
                )
            else:
                max_chars = int(given)
        regex: re.Pattern[str] | None = None
        source: str | None = None
        if "pattern" in raw:
            source = raw["pattern"] if isinstance(raw["pattern"], str) else None
            if source is None or not source:
                self.problem(f"{path}.pattern", "expected a regular expression as text")
            else:
                try:
                    regex = _compile_safe(source, _show(source))
                except ValueError as exc:
                    self.problem(f"{path}.pattern", str(exc))
                    source = None
        return _TextRule(max_chars, regex, source or ""), source

    # -- sections ----------------------------------------------------------------------

    def read(self) -> dict[str, Any]:
        """Read everything; returns the class namespace (meaningful only without problems)."""
        top = self.mapping(
            self.data, "", _TOP_KEYS, required=("labmux_driver", "driver", "description", "capabilities")
        )
        if top is None:
            return {}
        version = top.get("labmux_driver")
        if "labmux_driver" in top and (isinstance(version, bool) or version != FORMAT_VERSION):
            self.problem(
                "labmux_driver",
                f"this labmux reads format version {FORMAT_VERSION}, the file says {_describe(version)}",
            )
        driver = top.get("driver")
        if driver is not None and (not isinstance(driver, str) or not _DRIVER_RE.match(driver)):
            self.problem(
                "driver",
                f"{_show(driver, 60)} is not a driver name: lowercase, dot-separated, starting with a "
                "prefix you own, e.g. 'acme.thermo_bath'",
            )
        vendor = self.text(top.get("vendor", ""), "vendor", limit=100, empty_ok=True)
        model = self.text(top.get("model", ""), "model", limit=100, empty_ok=True)
        description = (
            self.text(top.get("description"), "description", limit=4000) if "description" in top else None
        )
        claimed = Maturity.EXPERIMENTAL
        if "maturity" in top:
            allowed = ("experimental", "community", "verified")
            if top["maturity"] not in allowed:
                self.problem(
                    "maturity",
                    f"{_show(top['maturity'], 30)} is not one of {', '.join(allowed)}; 'verified' and "
                    "'community' claim that a person ran the file on the instrument",
                )
            else:
                claimed = Maturity(top["maturity"])
        maturity = claimed if self.accept_maturity else Maturity.EXPERIMENTAL
        if claimed is not maturity:
            self.warnings.append(
                f"maturity: the file claims {claimed.value!r}; labmux treats it as experimental (and "
                "supervises it as such) until whoever loads it accepts the claim (accept_maturity)"
            )

        transport = self.read_transport(top.get("transport", {}))
        self.read_options(top.get("options", {}))
        self.read_state(top.get("state", {}))
        if "capabilities" in top:
            self.read_capabilities(top["capabilities"])
        else:
            self.capabilities_failed = True
        identify = self.read_identify(top["identify"]) if "identify" in top else None
        rules, queue = self.read_errors(top.get("errors", {}))
        stop: tuple[_Step, ...] = ()
        if "stop" in top:
            stop = self.read_stop(top["stop"])
        extensions = self.mapping(top.get("extensions", {}), "extensions", ("commands", "properties")) or {}
        ext_commands, ext_programs = self.read_ext_commands(extensions.get("commands", {}), stop)
        ext_properties, ext_property_programs = self.read_ext_properties(extensions.get("properties", {}))
        commands, unsupported = self.read_commands(top.get("commands", {}), set(ext_commands), stop)
        commands.update(ext_programs)
        properties = self.read_properties(top.get("properties", {}), set(ext_properties))
        properties.update(ext_property_programs)
        self.check_params_used()
        self.check_names(ext_commands, ext_properties)
        if not self.capabilities_failed:
            missing = sorted(n for n in self.required if n not in commands and n not in properties)
            for name in missing:
                section = "commands" if name in self.cap_commands else "properties"
                self.problem(
                    section,
                    f"capability {self.required[name]!r} requires {name!r}, which the file does not map; "
                    f"add {section}.{name}",
                )
        acting = sorted(
            n for n, c in commands.items() if c.acting or any(s.kind in ("send", "set") for s in c.steps)
        )
        if "stop" not in top and acting:
            self.problem(
                "stop",
                f"the file has commands that act on the instrument ({', '.join(acting[:4])}) but no "
                "stop: steps. Write the messages that bring it to its safe state (heater off, output "
                "off, motor stopped); labmux sends them on an emergency stop",
            )
        self.check_collisions(commands, properties, ext_commands, stop, identify, queue)

        specs = self.effective_specs(commands, ext_commands, unsupported)
        limits = self.read_limits(top.get("limits", {}), specs)
        risks = self.read_risks(top.get("risks", {}), specs)
        escalations = self.read_escalations(top.get("escalations", {}), specs)
        checks = self.read_checks(top.get("checks", []), commands, properties)

        defaults = transport["defaults"]
        program = _Program(
            source=self.source,
            commands=commands,
            properties=properties,
            stop=stop,
            error_rules=rules,
            error_queue=queue,
            identify=identify,
            state=dict(self.state),
            forbidden=self.forbidden,
            max_reply_chars=transport.get("max_reply_chars", _DEFAULT_MAX_REPLY),
            checks=checks,
            ext_commands=ext_commands,
            ext_properties=ext_properties,
            write_termination=str(defaults.get("write_termination", "\n")),
            read_termination=str(defaults.get("read_termination", "\n")),
            encoding=str(defaults.get("encoding", "ascii")),
            answers_queries_only=self.queries_end_with is not None,
            secrets=frozenset(self.secrets),
            option_words=_stated_options(self.options),
        )
        return {
            "driver": driver,
            "vendor": vendor or "",
            "model": model or "",
            "description": description or "",
            "maturity": maturity,
            "claimed_maturity": claimed,
            "transport_kind": "stream",
            "transport_defaults": dict(defaults),
            "transport_types": tuple(transport["types"]),
            "limits": limits,
            "risks": risks,
            "escalations": escalations,
            "unsupported_params": unsupported,
            "program": program,
        }

    def read_transport(self, value: Any) -> dict[str, Any]:
        out: dict[str, Any] = {"defaults": {}, "types": ()}
        raw = self.mapping(
            value,
            "transport",
            ("kind", "types", "defaults", "forbidden_in_values", "max_reply_chars", "queries_end_with"),
        )
        if raw is None:
            return out
        if raw.get("kind", "stream") != "stream":
            self.problem(
                "transport.kind",
                f"{_show(raw.get('kind'), 30)}: declarative drivers talk over a 'stream' transport "
                "(serial, TCP, VISA); write a Python driver for other kinds",
            )
        types = raw.get("types", [])
        if not isinstance(types, list) or not all(isinstance(t, str) for t in types):
            self.problem("transport.types", "expected a list of transport types, e.g. [serial, tcp]")
        else:
            wrong = [(i, _transport_type_problem(t)) for i, t in enumerate(types)]
            for i, problem in wrong:
                if problem:
                    self.problem(f"transport.types[{i}]", problem)
            if not any(problem for _, problem in wrong):
                out["types"] = tuple(types)
        defaults = self.mapping(raw.get("defaults", {}), "transport.defaults", None)
        if defaults is not None:
            for key, item in defaults.items():
                where = f"transport.defaults.{key}"
                if key == "type":
                    self.problem(
                        where,
                        "the transport type is chosen by the lab configuration, not by the driver; "
                        "list the types the driver suits under transport.types",
                    )
                elif not _NAME_RE.match(key):
                    self.problem(where, "setting names are lowercase letters, digits and '_'")
                elif item is None or isinstance(item, (list, dict)):
                    self.problem(where, f"expected a single value, got {_describe(item)}")
                elif isinstance(item, str) and len(item) > 200:
                    self.problem(where, "longer than 200 characters")
                elif (
                    isinstance(item, (int, float)) and not isinstance(item, bool) and not _usable_number(item)
                ):
                    self.problem(where, f"expected a usable number, got {_describe(item)}")
                else:
                    out["defaults"][key] = item + 0 if isinstance(item, (_YamlInt, _YamlFloat)) else item
            for key in ("write_termination", "read_termination", "encoding"):
                if key in out["defaults"] and not isinstance(out["defaults"][key], str):
                    self.problem(f"transport.defaults.{key}", "expected text")
                    del out["defaults"][key]
            if out["defaults"].get("read_termination") == "":
                self.problem("transport.defaults.read_termination", "must not be empty")
            encoding = out["defaults"].get("encoding", "ascii")
            try:
                codecs.lookup(encoding)
            except (LookupError, TypeError, ValueError):
                self.problem(
                    "transport.defaults.encoding", f"{_show(encoding, 30)} is not a known text encoding"
                )
                out["defaults"].pop("encoding", None)
                encoding = "ascii"
            for key in ("write_termination", "read_termination"):
                ending = out["defaults"].get(key)
                if isinstance(ending, str):
                    try:
                        ending.encode(encoding)
                    except (UnicodeError, LookupError):
                        self.problem(
                            f"transport.defaults.{key}",
                            f"{_show(ending, 20)} cannot be written in the encoding {encoding!r}",
                        )
                        del out["defaults"][key]
        if "forbidden_in_values" in raw:
            forbidden = raw["forbidden_in_values"]
            if not isinstance(forbidden, str) or len(forbidden) > 32:
                self.problem("transport.forbidden_in_values", "expected a short text of characters")
            else:
                self.forbidden = forbidden
        if "max_reply_chars" in raw:
            limit = raw["max_reply_chars"]
            if isinstance(limit, bool) or not isinstance(limit, int) or not 16 <= limit <= 65_536:
                self.problem("transport.max_reply_chars", "expected a whole number between 16 and 65536")
            else:
                out["max_reply_chars"] = int(limit)
        if "queries_end_with" in raw:
            marker = self.text(raw["queries_end_with"], "transport.queries_end_with", limit=4)
            self.queries_end_with = marker
        settle = out["defaults"].get("resync_settle_s")
        if isinstance(settle, (int, float)) and not isinstance(settle, bool) and settle > 0:
            self.settle_s = float(settle)
        return out

    def schema_node(
        self, value: Any, path: str, keys: Sequence[str], *, option: bool
    ) -> tuple[dict[str, Any], _TextRule | None] | None:
        """A parameter, option or result field as a JSON Schema node, and the rule for its text."""
        raw = self.mapping(value, path, keys, required=("type", "description"))
        if raw is None or "type" not in raw:
            return None
        kind = raw["type"]
        if kind not in _TYPES:
            self.problem(f"{path}.type", f"{_show(kind, 30)} is not one of {', '.join(_TYPES)}")
            return None
        node: dict[str, Any] = {"type": kind}
        description = self.text(raw.get("description"), f"{path}.description", limit=500)
        if description:
            node["description"] = description
        numeric = kind in ("number", "integer")
        for key in ("minimum", "maximum"):
            if key in raw:
                if not numeric:
                    self.problem(f"{path}.{key}", f"only numbers have a {key}")
                elif (bound := self.number(raw[key], f"{path}.{key}")) is not None:
                    node[key] = int(bound) if kind == "integer" and bound.is_integer() else bound
        if "minimum" in node and "maximum" in node and node["minimum"] > node["maximum"]:
            self.problem(path, "minimum is above maximum")
        if "enum" in raw:
            values = raw["enum"]
            ok = isinstance(values, list) and 0 < len(values) <= 64
            if ok and kind == "string":
                ok = all(isinstance(v, str) and _printable(v) and 0 < len(v) <= 64 for v in values)
            elif ok:
                ok = all(
                    not isinstance(v, bool)
                    and isinstance(v, (int, float))
                    and _usable_number(v)
                    and (kind == "number" or float(v).is_integer())
                    for v in values
                )
            if not ok or kind == "boolean":
                self.problem(f"{path}.enum", "expected a short list of allowed values of the declared type")
            else:
                node["enum"] = [v + 0 if isinstance(v, (int, float)) else v for v in values]
        rule: _TextRule | None = None
        if "pattern" in raw or "max_length" in raw or kind == "string":
            if kind != "string":
                for key in ("pattern", "max_length"):
                    if key in raw:
                        self.problem(f"{path}.{key}", f"only text has a {key}")
            else:
                rule, source = self.text_rule(raw, path)
                node["maxLength"] = rule.max_chars
                if source:
                    node["x-pattern"] = source
        if "unit" in raw:
            unit = self.text(raw["unit"], f"{path}.unit", limit=20)
            if unit and not numeric:
                self.problem(f"{path}.unit", "only numbers have a unit")
            elif unit:
                node["x-unit"] = unit
        if "secret" in raw:
            if not option:
                self.problem(f"{path}.secret", "only options can be secret")
            elif self.boolean(raw["secret"], f"{path}.secret") and kind != "string":
                self.problem(f"{path}.secret", "only text options can be secret")
            elif raw["secret"] is True:
                node["x-secret"] = True
        if "default" in raw:
            default = raw["default"]
            plain = {k: v for k, v in node.items() if not k.startswith("x-")}
            ok = Draft202012Validator(plain).is_valid(default)
            if ok and isinstance(default, (int, float)) and not isinstance(default, bool):
                ok = _usable_number(default)
            if ok and rule is not None and isinstance(default, str):
                ok = rule.regex is None or rule.regex.fullmatch(default) is not None
            if not ok:
                shown = "***" if node.get("x-secret") else _show(default, 40)
                self.problem(f"{path}.default", f"{shown} is not an allowed value")
            else:
                node["default"] = default + 0 if isinstance(default, (_YamlInt, _YamlFloat)) else default
        if "optional" in raw and self.boolean(raw["optional"], f"{path}.optional"):
            node["x-optional"] = True
        return node, rule

    def read_options(self, value: Any) -> None:
        raw = self.mapping(value, "options", None)
        for name, spec in (raw or {}).items():
            path = f"options.{name}"
            if self.name(name, path, "option") is None:
                continue
            if hasattr(BaseModel, name) or name.startswith("model_"):
                self.problem(path, "this name is reserved; choose another")
                continue
            read = self.schema_node(spec, path, _OPTION_KEYS, option=True)
            if read is None:
                continue
            node, rule = read
            if node["type"] == "string" and "enum" not in node and "x-pattern" not in node:
                self.problem(
                    path, "a text option needs an enum or a pattern, because options may reach the wire"
                )
                continue
            if node.pop("x-secret", False):
                self.secrets.add(name)
            if rule is not None:
                self.option_rules[name] = rule
            self.options[name] = node

    def read_state(self, value: Any) -> None:
        raw = self.mapping(value, "state", None)
        for name, initial in (raw or {}).items():
            path = f"state.{name}"
            if self.name(name, path, "state") is None:
                continue
            if name in self.options:
                self.problem(path, f"{name!r} is already an option")
                continue
            if isinstance(initial, str) and (len(initial) > 64 or not _printable(initial)):
                self.problem(path, "text values of state must be short printable ASCII")
            elif initial is not None and not isinstance(initial, (bool, int, float, str)):
                self.problem(
                    path, f"expected a single value (true/false, a number or text), got {_describe(initial)}"
                )
            elif (
                isinstance(initial, (int, float))
                and not isinstance(initial, bool)
                and not _usable_number(initial)
            ):
                self.problem(path, f"{_describe(initial)} is not a usable number")
            else:
                self.state[name] = initial + 0 if isinstance(initial, (_YamlInt, _YamlFloat)) else initial

    def read_capabilities(self, value: Any) -> None:
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            self.problem("capabilities", f"expected a list of capability ids, got {_describe(value)}")
            self.capabilities_failed = True
            return
        classes: list[type] = []
        for i, cap_id in enumerate(value):
            try:
                cls = _capability_class(cap_id)
            except ConfigurationError as exc:
                hint = (exc.hint or "").rstrip(".")
                self.problem(
                    f"capabilities[{i}]", exc.message + (f"; {hint[0].lower()}{hint[1:]}" if hint else "")
                )
                self.capabilities_failed = True
                continue
            classes.append(cls)
        # A capability that another listed one extends is implied by it.
        self.cap_classes = [
            c for c in dict.fromkeys(classes) if not any(o is not c and issubclass(o, c) for o in classes)
        ]
        for cap_cls in self.cap_classes:
            for klass in reversed(cap_cls.__mro__):
                if not is_capability_definition(klass):
                    continue
                spec = capability_spec(klass)
                for name, cspec in spec.commands.items():
                    self.cap_commands[name] = (cspec, inspect.unwrap(vars(klass)[name]))
                for name, pspec in spec.properties.items():
                    self.cap_properties[name] = (pspec, inspect.unwrap(vars(klass)[name]))
                for name in spec.required:
                    self.required[name] = spec.id

    def base_scope(self) -> dict[str, dict[str, Any]]:
        sendable: dict[str, dict[str, Any]] = dict(self.options)
        for name, initial in self.state.items():
            kind = (
                "boolean"
                if isinstance(initial, bool)
                else "number"
                if isinstance(initial, (int, float))
                else "string"
                if isinstance(initial, str)
                else None
            )
            # State changes only through 'set:' from values that could be sent anyway.
            node: dict[str, Any] = {"x-state": True}
            if kind is not None:
                node["type"] = kind
            if kind == "string":
                node["const"] = initial
            sendable[name] = node
        return sendable

    def read_maps(self, value: Any, path: str, scope: _Scope) -> dict[str, dict[str, str]]:
        out: dict[str, dict[str, str]] = {}
        raw = self.mapping(value, path, None)
        for name, table in (raw or {}).items():
            where = f"{path}.{name}"
            if name not in scope.sendable:
                hint = _close(name, scope.sendable)
                self.problem(
                    where, f"unknown name {name!r}; {hint or 'map translates a parameter or option'}"
                )
                continue
            if not isinstance(table, Mapping) or not table:
                self.problem(where, "expected 'value: word to send' lines")
                continue
            words: dict[str, str] = {}
            for key, word in table.items():
                if isinstance(key, (list, dict)) or key is None:
                    self.problem(where, f"the key {_describe(key)} must be a single value")
                    continue
                if _yaml_number_text(key) is not None:
                    self.problem(
                        where,
                        f"the key {_yaml_number_text(key)} is not what YAML reads: {_quote_advice(key)}",
                    )
                    continue
                text = self.word(word, f"{where}.{_mapkey(key)}")
                if text is None:
                    continue
                try:
                    _check_literal(text, self.forbidden)
                except ValueError as exc:
                    self.problem(f"{where}.{_mapkey(key)}", str(exc))
                    continue
                words[_mapkey(key)] = text
            node = scope.sendable[name]
            kind, _, _ = _scalar_kind(node)
            needed: list[str] = []
            if kind == "boolean":
                needed = ["true", "false"]
            elif isinstance(node.get("enum"), list):
                needed = [_mapkey(v) for v in node["enum"]]
            missing = [k for k in needed if k not in words]
            if missing:
                self.problem(where, f"no word for {', '.join(missing)}")
            out[name] = words
        return out

    def read_steps(
        self, raw: Mapping[str, Any], path: str, scope: _Scope, *, in_stop: bool = False
    ) -> tuple[_Step, ...]:
        if "steps" in raw:
            inline = [k for k in _STEP_KEYS if k in raw]
            if inline:
                self.problem(
                    path, f"use either steps: or the keys of a single step ({', '.join(inline)}), not both"
                )
            items = raw["steps"]
            if not isinstance(items, list) or not items:
                self.problem(f"{path}.steps", "expected a list of steps")
                return ()
            if len(items) > _MAX_STEPS:
                self.problem(f"{path}.steps", f"more than {_MAX_STEPS} steps; write a Python driver")
                return ()
            steps = [
                self.read_step(item, f"{path}.steps[{i}]", scope, in_stop=in_stop)
                for i, item in enumerate(items)
            ]
        else:
            single = {k: raw[k] for k in _STEP_KEYS if k in raw}
            if not single:
                self.problem(path, "says nothing to send; add send:, query: or steps:")
                return ()
            steps = [self.read_step(single, path, scope, in_stop=in_stop)]
        read = tuple(s for s in steps if s is not None)
        for i, step in enumerate(read):
            # A wait decides when the next message goes out; a wait at the end decides nothing.
            followed = any(s.wire is not None for s in read[i + 1 :])
            if step.wait is not None and followed:
                scope.wired |= self.reaching(step.wait, scope)
            # A when: decides whether a message goes out (or when): that is all it can decide.
            if step.when is not None and (step.wire is not None or (step.kind == "wait" and followed)):
                scope.conditions |= step.when.names
        return read

    def read_step(self, value: Any, path: str, scope: _Scope, *, in_stop: bool) -> _Step | None:
        raw = self.mapping(value, path, _STEP_KEYS)
        if raw is None:
            return None
        actions = [k for k in _STEP_ACTIONS if k in raw]
        if len(actions) != 1:
            self.problem(
                path,
                "a step does exactly one of send:, query:, wait_s:, until:, set:"
                + (f" (this one has {', '.join(actions)})" if actions else ""),
            )
            return None
        action = actions[0]
        for key in raw:
            if key not in _STEP_ALLOWED[action]:
                self.problem(f"{path}.{key}", f"does not belong to a {action}: step")
        when = None
        if "when" in raw:
            when = self.expr(raw["when"], f"{path}.when", scope.sendable, scope)
        maps = self.read_maps(raw["map"], f"{path}.map", scope) if "map" in raw else {}
        timeout_s = self.timeout(raw, path, high=_STOP_REPLY_MAX_S if in_stop else 3600)
        error_replies = True
        if "error_replies" in raw:
            error_replies = self.boolean(raw["error_replies"], f"{path}.error_replies") is not False
        read = False
        if "read" in raw:
            read = self.boolean(raw["read"], f"{path}.read") is True
            if read and in_stop:
                self.problem(
                    f"{path}.read",
                    "every message of stop: and on_failure: counts as acting on the instrument; remove read:",
                )
                read = False
        if action == "send":
            template = self.template(raw["send"], f"{path}.send", scope, maps, query=False)
            return _Step("send", path, template=template, maps=maps, timeout_s=timeout_s, when=when)
        if action == "query":
            template = self.template(raw["query"], f"{path}.query", scope, maps, query=True)
            expect = self.pattern(raw["expect"], f"{path}.expect") if "expect" in raw else None
            parse = self.pattern(raw["parse"], f"{path}.parse") if "parse" in raw else None
            if parse is not None:
                self.add_captures(parse, f"{path}.parse", scope)
            verify = None
            if "verify" in raw:
                verify = self.expr(raw["verify"], f"{path}.verify", [*scope.sendable, *scope.captures], scope)
            if in_stop and expect is None and verify is None:
                self.problem(
                    path,
                    "labmux would not notice if the instrument refused this stop message; say what "
                    "confirms it with expect: (e.g. expect: OK), or verify: after parse:",
                )
            elif in_stop:
                self.check_confirmation(expect, verify, scope, path)
            return _Step(
                "query",
                path,
                template=template,
                maps=maps,
                expect=expect,
                parse=parse,
                verify=verify,
                timeout_s=timeout_s,
                when=when,
                error_replies=error_replies,
                read=read,
            )
        if action == "wait_s":
            wait = self.expr(raw["wait_s"], f"{path}.wait_s", scope.sendable, scope, numeric=True)
            if wait is not None and isinstance(wait.tree, ast.Constant):
                limit = _STOP_WAIT_MAX_S if in_stop else _MAX_WAIT_S
                self.number(wait.tree.value, f"{path}.wait_s", low=0, high=limit)
            elif in_stop:
                self.problem(
                    f"{path}.wait_s",
                    f"a stop step may only wait a fixed time of at most {_STOP_WAIT_MAX_S:g} s",
                )
            return _Step("wait", path, wait=wait, when=when)
        if action == "until":
            if in_stop:
                self.problem(f"{path}.until", "stop must not wait for the instrument; remove until:")
            until = self.read_until(raw["until"], f"{path}.until", scope, maps)
            return _Step("until", path, until=until, maps=maps, timeout_s=timeout_s, when=when, read=read)
        assign: dict[str, _Expr] = {}
        table = self.mapping(raw["set"], f"{path}.set", None)
        for name, expr_source in (table or {}).items():
            where = f"{path}.set.{name}"
            if name not in self.state:
                hint = _close(name, self.state)
                self.problem(
                    where, f"{name!r} is not declared under state:; {hint or 'declare it there first'}"
                )
                continue
            expr = self.expr(expr_source, where, scope.sendable, scope)
            if expr is None:
                continue
            scope.stored.setdefault(name, set()).update(self.reaching(expr, scope))
            # Decided by what flows into the state, not by how the expression is spelled.
            free = self.free_text(expr.names, scope)
            if free:
                self.problem(
                    where,
                    f"{', '.join(map(repr, free))} is free text and cannot be kept in state (state can "
                    "reach the wire)",
                )
                continue
            if any(
                n in scope.sendable and n not in self.state and _value_kind(scope.sendable[n]) == "any"
                for n in expr.names
            ):
                self.problem(where, "a structured value cannot be kept in state")
                continue
            assign[name] = expr
        return _Step("set", path, assign=assign, when=when)

    def check_confirmation(
        self, expect: _Pattern | None, verify: _Expr | None, scope: _Scope, path: str
    ) -> None:
        """A stop query's check must be able to fail, or a refused stop passes for a confirmed one.

        ``expect`` must reject at least one of a set of very different replies
        (``ERR 7``, ``-85``, ``?``, a long line...); ``verify`` must use a field
        of the reply and be false for at least one value of those fields.
        """
        if expect is not None and all(
            expect.match(reply) is not None for reply in _PROBE_REPLIES if len(reply) <= _PROBE_SHORT
        ):
            self.problem(
                f"{path}.expect",
                f"{expect.text!r} accepts every reply, so this check cannot fail: an instrument that "
                "refuses the stop would pass for one that confirms it. Write the reply that confirms "
                "the stop (e.g. expect: OK)",
            )
        if verify is None:
            return
        fields = sorted(name for name in verify.names if name in scope.captures)
        if not fields:
            self.problem(
                f"{path}.verify",
                f"{verify.text} uses nothing read from the reply, so this check cannot fail when the "
                "instrument refuses the stop. Compare a field of parse: (e.g. verify: state == 'OFF')",
            )
        elif not self.falsifiable(verify, scope, fields):
            self.problem(
                f"{path}.verify",
                f"{verify.text} is true whatever the reply holds, so this check cannot fail: an "
                "instrument that refuses the stop would pass for one that confirms it. Compare a "
                "field of the reply with what confirms the stop (e.g. verify: value == 0)",
            )

    def falsifiable(self, expr: _Expr, scope: _Scope, fields: Sequence[str]) -> bool:
        """Whether ``expr`` is false (or fails) for some values of the reply's ``fields``."""
        env: dict[str, Any] = {}
        for name in expr.names - set(fields):
            node = self.options.get(name)
            if node is not None and "default" in node:
                env[name] = node["default"]
            elif name in self.state:
                env[name] = self.state[name]
            else:
                values = self.probe_values(name, scope)
                env[name] = values[0] if values else None
        choices = [self.probe_values(name, scope) or (None,) for name in fields]
        for combination in itertools.islice(itertools.product(*choices), 4096):
            if self.probe_budget[0] <= 0:
                return True  # too much to try: give the file the benefit of the doubt
            self.probe_budget[0] -= 1
            env.update(zip(fields, combination, strict=True))
            kind, value = _outcome(expr, env)
            if kind == "error" or not _truth(value):
                return True
        return False

    def add_captures(self, pattern: _Pattern, path: str, scope: _Scope) -> None:
        for name, kind in pattern.capture_kinds.items():
            if name in scope.sendable:
                self.problem(
                    path, f"the field {{{name}}} has the name of a parameter, option or state; rename it"
                )
            scope.captures[name] = kind

    def read_until(
        self, value: Any, path: str, scope: _Scope, maps: Mapping[str, Mapping[str, str]]
    ) -> _Until | None:
        raw = self.mapping(value, path, _UNTIL_KEYS, required=("query", "done", "timeout_s"))
        if raw is None or not {"query", "done", "timeout_s"} <= set(raw):
            return None
        template = self.template(raw["query"], f"{path}.query", scope, maps, query=True)
        expect = self.pattern(raw["expect"], f"{path}.expect") if "expect" in raw else None
        parse = self.pattern(raw["parse"], f"{path}.parse") if "parse" in raw else None
        if parse is not None:
            self.add_captures(parse, f"{path}.parse", scope)
        done = self.expr(raw["done"], f"{path}.done", [*scope.sendable, *scope.captures], scope)
        poll_s = self.number(raw.get("poll_s", 1.0), f"{path}.poll_s", low=0.05, high=3600)
        timeout_s = self.number(raw["timeout_s"], f"{path}.timeout_s", positive=True, high=_MAX_WAIT_S)
        error_replies = True
        if "error_replies" in raw:
            error_replies = self.boolean(raw["error_replies"], f"{path}.error_replies") is not False
        if template is None or done is None or poll_s is None or timeout_s is None:
            return None
        return _Until(template, expect, parse, done, poll_s, timeout_s, error_replies)

    def read_require(self, value: Any, path: str, scope: _Scope) -> tuple[tuple[_Expr, str], ...]:
        if not isinstance(value, list):
            self.problem(path, "expected a list of {when: ..., message: ...}")
            return ()
        out: list[tuple[_Expr, str]] = []
        for i, item in enumerate(value):
            raw = self.mapping(item, f"{path}[{i}]", ("when", "message"), required=("when", "message"))
            if raw is None or "when" not in raw or "message" not in raw:
                continue
            expr = self.expr(raw["when"], f"{path}[{i}].when", scope.sendable, scope)
            message = self.text(raw["message"], f"{path}[{i}].message", limit=300)
            if expr is not None and message is not None:
                out.append((expr, message))
        return tuple(out)

    def read_result(
        self, value: Any, path: str, scope: _Scope, schema: Mapping[str, Any] | None
    ) -> _Expr | dict[str, _Expr] | None:
        names = [*scope.sendable, *scope.captures]
        if isinstance(value, Mapping):
            out: dict[str, _Expr] = {}
            fields = schema.get("properties") if isinstance(schema, Mapping) else None
            for key, source in value.items():
                where = f"{path}.{key}"
                if not isinstance(key, str):
                    self.problem(path, f"the key {_describe(key)} must be text")
                    continue
                if isinstance(fields, Mapping) and key not in fields:
                    hint = _close(key, fields)
                    self.problem(
                        where,
                        f"the command's result has no field {key!r}; {hint or 'fields: ' + ', '.join(fields)}",
                    )
                    continue
                expr = self.expr(source, where, names, scope)
                if expr is not None:
                    out[key] = expr
                    scope.returned |= self.reaching(expr, scope)
            required = schema.get("required", []) if isinstance(schema, Mapping) else []
            for key in required:
                if key not in out and key not in value:
                    self.problem(path, f"the result needs {key!r}")
            return out
        single = self.expr(value, path, names, scope)
        if single is not None:
            scope.returned |= self.reaching(single, scope)
        return single

    def read_on_failure(
        self, body: Mapping[str, Any], path: str, *, acting: bool
    ) -> tuple[str, tuple[_Step, ...]]:
        if "on_failure" not in body:
            return "stop", ()
        value = body["on_failure"]
        where = f"{path}.on_failure"
        if not acting:
            self.problem(where, "only a command that acts on the instrument has an on_failure:")
            return "stop", ()
        if value in ("stop", "nothing"):
            return str(value), ()
        if isinstance(value, list) and value:
            steps = self.read_steps({"steps": value}, where, self.scope(self.base_scope()), in_stop=True)
            self.check_stop_steps(steps, where)
            return "steps", steps
        self.problem(where, "expected stop (the default), nothing, or a list of steps like those of stop:")
        return "stop", ()

    def command_params(self, spec: CommandSpec) -> dict[str, dict[str, Any]]:
        props = spec.params.get("properties", {})
        return {name: dict(node) for name, node in props.items() if isinstance(node, Mapping)}

    def live_state(self) -> set[str]:
        """The state names whose values can reach a message somewhere in the file."""
        wired: set[str] = set()
        for scope in self.scopes:
            wired |= scope.wired
        names = set(self.state)
        live = names & wired
        grown = True
        while grown:
            grown = False
            for scope in self.scopes:
                for target, sources in scope.stored.items():
                    if target in live and not (sources & names) <= live:
                        live |= sources & names
                        grown = True
        return live

    def check_params_used(self) -> None:
        """A parameter whose value reaches no message and no result would be silently ignored.

        Used means: it can change a message that is sent (a template field, a
        word chosen with map:, a wait_s that a message follows), or the result
        of its own command, or it is kept with set: in state that changes a
        message somewhere in the file (or that its own command returns).  A
        when: alone, a verify:, a value kept in state that nothing sends, or
        state that only another command returns does not count.
        """
        live = self.live_state()
        for params, required, scope, path in self.param_checks:
            needed = set(required)
            for name in params:
                if name in scope.wired or name in scope.returned:
                    continue
                kept = sorted(target for target, sources in scope.stored.items() if name in sources)
                if any(target in live or target in scope.returned for target in kept):
                    continue
                if name in scope.conditions and name not in needed and not kept:
                    continue
                why = ""
                if kept:
                    why = f" (it is only kept in state {', '.join(map(repr, kept))}, which no message uses)"
                elif name in scope.conditions:
                    why = " (a when: alone does not send it)"
                self.problem(
                    path,
                    f"the parameter {name!r} is never sent; use it in a step{why}"
                    + (" or list it under unsupported:" if name not in needed else ""),
                )

    def read_commands(
        self, value: Any, extension_names: set[str], stop: tuple[_Step, ...]
    ) -> tuple[dict[str, _Command], dict[str, list[str]]]:
        commands: dict[str, _Command] = {}
        unsupported: dict[str, list[str]] = {}
        raw = self.mapping(value, "commands", None)
        for name, definition in (raw or {}).items():
            path = f"commands.{name}"
            if name not in self.cap_commands:
                if self.capabilities_failed:
                    continue  # reported with the capabilities
                if name in self.cap_properties:
                    self.problem(path, f"{name!r} is a property of the capability; put it under properties:")
                elif name in extension_names:
                    self.problem(path, f"{name!r} is also defined under extensions.commands")
                else:
                    hint = _close(name, self.cap_commands)
                    self.problem(
                        path,
                        "no listed capability defines this command; device-specific commands go under "
                        f"extensions.commands{'; ' + hint if hint else ''}",
                    )
                continue
            spec, _ = self.cap_commands[name]
            body = self.mapping(definition, path, (*_STEP_KEYS, *_COMMAND_KEYS))
            if body is None:
                continue
            params = self.command_params(spec)
            dropped: list[str] = []
            if "unsupported" in body:
                items = body["unsupported"]
                if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
                    self.problem(f"{path}.unsupported", "expected a list of parameter names")
                else:
                    required = set(spec.params.get("required", []))
                    for item in items:
                        if item not in params:
                            hint = _close(item, params)
                            self.problem(
                                f"{path}.unsupported",
                                f"{name} has no parameter {item!r}; {hint}".rstrip("; "),
                            )
                        elif item in required:
                            self.problem(
                                f"{path}.unsupported",
                                f"{item!r} is required by the capability and cannot be dropped",
                            )
                        else:
                            dropped.append(item)
                    if dropped:
                        unsupported[name] = dropped
            offered = {k: v for k, v in params.items() if k not in dropped}
            scope = self.scope({**self.base_scope(), **offered})
            self.check_param_clash(params, path)
            steps = self.read_steps(body, path, scope)
            require = (
                self.read_require(body["require"], f"{path}.require", scope) if "require" in body else ()
            )
            if require and spec.stop:
                self.problem(
                    f"{path}.require",
                    f"{name} is a stop command and cannot have preconditions: it must always run",
                )
            result: _Expr | dict[str, _Expr] | None = None
            if spec.result is not None and "result" not in body:
                self.problem(path, f"{name} returns a result; say how to build it with result:")
            elif spec.result is None and "result" in body:
                self.problem(f"{path}.result", f"{name} returns nothing in the capability")
            elif "result" in body:
                result = self.read_result(body["result"], f"{path}.result", scope, spec.result)
            self.param_checks.append((offered, list(spec.params.get("required", [])), scope, path))
            acting = not spec.read_only
            on_failure, failure_steps = self.read_on_failure(body, path, acting=acting)
            commands[name] = _Command(name, path, steps, acting, require, result, on_failure, failure_steps)
        return commands, unsupported

    def check_param_clash(self, params: Mapping[str, Any], path: str) -> None:
        for name in params:
            if name in self.options or name in self.state:
                self.problem(
                    path, f"the parameter {name!r} has the same name as an option or state; rename that"
                )

    def read_properties(self, value: Any, extension_names: set[str]) -> dict[str, _Property]:
        out: dict[str, _Property] = {}
        raw = self.mapping(value, "properties", None)
        for name, definition in (raw or {}).items():
            path = f"properties.{name}"
            if name not in self.cap_properties:
                if self.capabilities_failed:
                    continue
                if name in self.cap_commands:
                    self.problem(path, f"{name!r} is a command of the capability; put it under commands:")
                elif name in extension_names:
                    self.problem(path, f"{name!r} is also defined under extensions.properties")
                else:
                    hint = _close(name, self.cap_properties)
                    self.problem(
                        path,
                        "no listed capability defines this property; device-specific properties go under "
                        f"extensions.properties{'; ' + hint if hint else ''}",
                    )
                continue
            spec, _ = self.cap_properties[name]
            body = self.mapping(definition, path, _PROPERTY_KEYS, required=("query",))
            if body is None or "query" not in body:
                continue
            prop = self.read_property(name, body, path, spec.schema)
            if prop is not None:
                out[name] = prop
        return out

    def read_property(
        self, name: str, raw: Mapping[str, Any], path: str, schema: Mapping[str, Any]
    ) -> _Property | None:
        kind, _, nullable = _scalar_kind(schema)
        if kind is None:
            self.problem(path, f"{name} is a structured value; a driver file can only map single values")
            return None
        scope = self.scope(self.base_scope())
        template = self.template(raw["query"], f"{path}.query", scope, {}, query=True)
        default = "{value:f}" if kind == "number" else "{value:d}" if kind == "integer" else "{value}"
        parse = self.pattern(raw.get("parse", default), f"{path}.parse")
        value_expr: _Expr | None = None
        if parse is not None:
            self.add_captures(parse, f"{path}.parse", scope)
            if "value" not in parse.captures and "value" not in raw:
                self.problem(
                    f"{path}.parse",
                    "the pattern must have a {value} field (the property's value), or compute the value "
                    "with value: <expression>",
                )
        names = [*scope.sendable, *scope.captures]
        if "value" in raw:
            value_expr = self.expr(raw["value"], f"{path}.value", names, scope)
        verify = self.expr(raw["verify"], f"{path}.verify", names, scope) if "verify" in raw else None
        null_when = None
        if "null_when" in raw:
            if not nullable:
                self.problem(
                    f"{path}.null_when",
                    f"{name} always has a value in its capability, so it cannot be null; remove null_when:. "
                    "To report a value in another state (for example 0 when stopped), compute it with "
                    'value: (e.g. value: "speed if running == 1 else 0")',
                )
            null_when = self.expr(raw["null_when"], f"{path}.null_when", names, scope)
        value_map: dict[str, Any] | None = None
        if "map" in raw:
            table = raw["map"]
            if not isinstance(table, Mapping) or not table:
                self.problem(f"{path}.map", "expected 'reply: value' lines")
            else:
                value_map = {}
                checker = Draft202012Validator(
                    {k: v for k, v in schema.items() if not str(k).startswith("x-")}
                )
                for key, item in table.items():
                    text_key = self.key_text(key, f"{path}.map", "reply word")
                    if text_key is None:
                        continue
                    if not checker.is_valid(item):
                        self.problem(
                            f"{path}.map.{text_key}", f"{_show(item, 40)} is not a valid value of {name}"
                        )
                    else:
                        value_map[text_key] = item
        elif kind == "boolean" and value_expr is None:
            self.problem(
                path, f"{name} is true/false; translate the reply with map: {{'1': true, '0': false}}"
            )
        scale = offset = None
        for key in ("scale", "offset"):
            if key in raw:
                if kind not in ("number", "integer"):
                    self.problem(f"{path}.{key}", "only numbers can be scaled")
                    continue
                expr = self.expr(raw[key], f"{path}.{key}", list(self.options), scope, numeric=True)
                if key == "scale":
                    scale = expr
                else:
                    offset = expr
        allowed: tuple[Any, ...] | None = None
        if kind == "string" and isinstance(schema.get("enum"), list) and value_map is None:
            allowed = tuple(schema["enum"])
        error_replies = True
        if "error_replies" in raw:
            error_replies = self.boolean(raw["error_replies"], f"{path}.error_replies") is not False
        if template is None or parse is None:
            return None
        return _Property(
            name,
            path,
            template,
            parse,
            kind,
            verify,
            value_map,
            scale,
            offset,
            null_when,
            self.timeout(raw, path),
            value_expr,
            error_replies,
            allowed,
        )

    def read_identify(self, value: Any) -> _Identify | None:
        raw = self.mapping(
            value, "identify", ("query", "parse", "expect", "timeout_s"), required=("query", "parse")
        )
        if raw is None or "query" not in raw or "parse" not in raw:
            return None
        scope = self.scope(self.base_scope())
        template = self.template(raw["query"], "identify.query", scope, {}, query=True)
        parse = self.pattern(raw["parse"], "identify.parse")
        expect: dict[str, str] = {}
        table = self.mapping(raw.get("expect", {}), "identify.expect", None)
        for key, glob in (table or {}).items():
            if parse is not None and key not in parse.captures:
                self.problem(f"identify.expect.{key}", f"identify.parse has no field {{{key}}}")
            elif self.text(glob, f"identify.expect.{key}", limit=100) is not None:
                expect[key] = glob
        if template is None or parse is None:
            return None
        return _Identify(template, parse, expect, self.timeout(raw, "identify"))

    def read_errors(self, value: Any) -> tuple[tuple[_ErrorRule, ...], _ErrorQueue | None]:
        raw = self.mapping(value, "errors", ("replies", "after_command"))
        if raw is None:
            return (), None
        rules: list[_ErrorRule] = []
        replies = raw.get("replies", [])
        if not isinstance(replies, list):
            self.problem("errors.replies", "expected a list of {match, message, codes}")
            replies = []
        for i, item in enumerate(replies):
            path = f"errors.replies[{i}]"
            rule = self.mapping(item, path, ("match", "message", "codes"), required=("match", "message"))
            if rule is None or "match" not in rule or "message" not in rule:
                continue
            pattern = self.pattern(rule["match"], f"{path}.match")
            names = [*(pattern.captures if pattern else ()), "meaning", "reply"]
            message = self.message(rule["message"], f"{path}.message", names)
            codes = self.codes(rule.get("codes"), f"{path}.codes")
            if codes and pattern is not None and "code" not in pattern.captures:
                self.problem(f"{path}.codes", "codes: needs a {code} field in match:")
            if pattern is not None and message is not None:
                rules.append(_ErrorRule(path, pattern, message, codes))
        queue = None
        if "after_command" in raw:
            path = "errors.after_command"
            body = self.mapping(
                raw["after_command"],
                path,
                ("query", "parse", "empty_when", "max_reads", "message", "codes", "timeout_s"),
                required=("query", "parse", "empty_when", "message"),
            )
            if body is not None and {"query", "parse", "empty_when", "message"} <= set(body):
                scope = self.scope(self.base_scope())
                template = self.template(body["query"], f"{path}.query", scope, {}, query=True)
                parse = self.pattern(body["parse"], f"{path}.parse")
                if parse is not None:
                    self.add_captures(parse, f"{path}.parse", scope)
                captures = list(parse.captures) if parse else []
                empty_when = self.expr(
                    body["empty_when"], f"{path}.empty_when", [*scope.sendable, *captures], scope
                )
                message = self.message(body["message"], f"{path}.message", [*captures, "meaning"])
                max_reads = body.get("max_reads", 10)
                if isinstance(max_reads, bool) or not isinstance(max_reads, int) or not 1 <= max_reads <= 50:
                    self.problem(f"{path}.max_reads", "expected a whole number between 1 and 50")
                    max_reads = 10
                codes = self.codes(body.get("codes"), f"{path}.codes")
                if template and parse and empty_when and message:
                    queue = _ErrorQueue(
                        path,
                        template,
                        parse,
                        empty_when,
                        int(max_reads),
                        message,
                        codes,
                        self.timeout(body, path),
                    )
        return tuple(rules), queue

    def read_stop(self, value: Any) -> tuple[_Step, ...]:
        if isinstance(value, list) and not value:
            self.problem(
                "stop",
                "needs at least one step, e.g. [{send: 'OUTP OFF'}] (a file whose commands only read "
                "may leave 'stop' out)",
            )
            return ()
        if not isinstance(value, list):
            self.problem("stop", "expected a list of steps, e.g. [{send: 'OUTP OFF'}]")
            return ()
        scope = self.scope(self.base_scope())
        steps = self.read_steps({"steps": value}, "stop", scope, in_stop=True)
        self.check_stop_steps(steps, "stop")
        return steps

    def check_stop_steps(self, steps: Sequence[_Step], path: str) -> None:
        """A stop section must really send something, and fit in the time a lab gives a stop."""
        unconditional = [
            s
            for s in steps
            if s.kind in ("send", "query")
            and (s.when is None or (isinstance(s.when.tree, ast.Constant) and _truth(s.when.tree.value)))
        ]
        if steps and not unconditional:
            self.problem(
                path,
                "no step sends anything for certain (each is a wait, a set: or has a when:); a stop "
                "must send at least one message that brings the instrument to its safe state",
            )
        waits = 0.0
        replies = 0.0
        listen = 0.0 if self.queries_end_with is not None else min(self.settle_s, _LATE_QUIET_STOP_S)
        wire = [i for i, step in enumerate(steps) if step.kind in ("send", "query")]
        for i, step in enumerate(steps):
            if step.kind == "wait" and step.wait is not None and isinstance(step.wait.tree, ast.Constant):
                value = step.wait.tree.value
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    waits += float(value)
            elif step.kind == "query":
                replies += step.timeout_s if step.timeout_s is not None else _STOP_REPLY_MAX_S
            elif step.kind == "send":
                replies += listen  # the listen for a refusal (see transport.queries_end_with)
                if listen and any(j > i for j in wire):
                    # A listen that heard nothing leaves the transport to make sure the line is
                    # quiet before the next message (resync_settle_s on a real line).
                    replies += self.settle_s
        if waits > _STOP_WAIT_MAX_S:
            self.problem(
                path,
                f"the waits add up to {waits:g} s; a stop may wait at most {_STOP_WAIT_MAX_S:g} s in all, "
                "because the lab gives a device only a few seconds to stop",
            )
        elif waits + replies > _STOP_BUDGET_S:
            self.problem(
                path,
                f"waits ({waits:g} s) and the time allowed for replies ({replies:g} s: "
                f"{_STOP_REPLY_MAX_S:g} s per query unless it has a shorter timeout_s, and "
                f"{listen:g} s of listening for a refusal after each send:, then "
                f"{self.settle_s if listen else 0:g} s of quiet before the next message) add up to "
                f"{waits + replies:g} s, more than the {_STOP_BUDGET_S:g} s a stop may take; send "
                "fewer messages, use send: where nothing is answered, or give the queries a shorter "
                "timeout_s",
            )

    # -- extensions -----------------------------------------------------------------------

    def read_ext_commands(
        self, value: Any, stop: tuple[_Step, ...]
    ) -> tuple[dict[str, CommandSpec], dict[str, _Command]]:
        specs: dict[str, CommandSpec] = {}
        programs: dict[str, _Command] = {}
        raw = self.mapping(value, "extensions.commands", None)
        for name, definition in (raw or {}).items():
            path = f"extensions.commands.{name}"
            if self.name(name, path, "command") is None:
                continue
            if name in self.cap_commands or name in self.cap_properties:
                self.problem(
                    path,
                    f"{name!r} is a member of a listed capability; map it under commands: or properties:",
                )
                continue
            body = self.mapping(
                definition, path, (*_EXT_COMMAND_KEYS, *_STEP_KEYS), required=("description",)
            )
            if body is None or "description" not in body:
                continue
            description = self.text(body["description"], f"{path}.description", limit=2000)
            risk = Risk.MODERATE
            if "risk" in body:
                if body["risk"] not in _RISKS:
                    self.problem(
                        f"{path}.risk", f"{_show(body['risk'], 20)} is not one of {', '.join(_RISKS)}"
                    )
                else:
                    risk = Risk.parse(body["risk"])
            params_schema: dict[str, Any] = {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            }
            texts: dict[str, _TextRule] = {}
            sendable_params: dict[str, dict[str, Any]] = {}
            table = self.mapping(body.get("params", {}), f"{path}.params", None)
            for pname, pdef in (table or {}).items():
                ppath = f"{path}.params.{pname}"
                if self.name(pname, ppath, "parameter") is None:
                    continue
                read = self.schema_node(pdef, ppath, _PARAM_KEYS, option=False)
                if read is None:
                    continue
                node, rule = read
                if node["type"] == "string" and "enum" not in node and "x-pattern" not in node:
                    self.problem(
                        ppath,
                        "a text parameter needs an enum (a list of allowed values) or a pattern, so that a "
                        "caller cannot smuggle extra commands onto the wire",
                    )
                    continue
                if rule is not None:
                    texts[pname] = rule
                optional = node.pop("x-optional", False)
                annotate_units(pname, node)
                sendable_params[pname] = dict(node)
                published = {k: v for k, v in node.items() if k != "x-pattern"}
                if "x-pattern" in node:
                    published["description"] = (
                        f"{published.get('description', '')} (must match: {node['x-pattern']})".strip()
                    )
                params_schema["properties"][pname] = published
                if "default" not in node and not optional:
                    params_schema["required"].append(pname)
            flags: dict[str, bool] = {}
            for flag in (
                "long_running",
                "idempotent",
                "allowed_while_busy",
                "always_confirm",
                "opt_in",
                "stop",
            ):
                if flag in body:
                    flags[flag] = bool(self.boolean(body[flag], f"{path}.{flag}"))
            checks: tuple[str, ...] = ()
            if "operator_checks" in body:
                items = body["operator_checks"]
                if not isinstance(items, list) or not all(isinstance(i, str) and i.strip() for i in items):
                    self.problem(f"{path}.operator_checks", "expected a list of sentences for the approver")
                else:
                    checks = tuple(items)
            if flags.get("stop"):
                if risk is not Risk.LOW:
                    self.problem(f"{path}.risk", "a stop command must be risk: low")
                if params_schema["properties"]:
                    self.problem(f"{path}.params", "a stop command takes no parameters")
                if flags.get("opt_in") or flags.get("always_confirm"):
                    self.problem(path, "a stop command cannot be opt_in or always_confirm")
                flags["idempotent"] = flags["allowed_while_busy"] = True
            result_schema: dict[str, Any] | None = None
            result_exprs: dict[str, Any] = {}
            if "result" in body:
                result_schema = {"type": "object", "properties": {}, "required": []}
                rtable = self.mapping(body["result"], f"{path}.result", None)
                for rname, rdef in (rtable or {}).items():
                    rpath = f"{path}.result.{rname}"
                    if self.name(rname, rpath, "result field") is None:
                        continue
                    rbody = self.mapping(
                        rdef,
                        rpath,
                        ("value", "type", "unit", "description"),
                        required=("value", "type", "description"),
                    )
                    if rbody is None or not {"value", "type", "description"} <= set(rbody):
                        continue
                    read = self.schema_node(
                        {k: v for k, v in rbody.items() if k != "value"},
                        rpath,
                        ("type", "unit", "description"),
                        option=False,
                    )
                    if read is None:
                        continue
                    node = {k: v for k, v in read[0].items() if k != "maxLength"}
                    annotate_units(rname, node)
                    result_schema["properties"][rname] = node
                    result_schema["required"].append(rname)
                    result_exprs[rname] = rbody["value"]
            scope = self.scope({**self.base_scope(), **sendable_params})
            self.check_param_clash(params_schema["properties"], path)
            steps = self.read_steps(body, path, scope)
            require = (
                self.read_require(body["require"], f"{path}.require", scope) if "require" in body else ()
            )
            if require and flags.get("stop"):
                self.problem(
                    f"{path}.require", "a stop command cannot have preconditions: it must always run"
                )
            if risk is Risk.SAFE:
                self.check_safe_command(steps, path)
            if flags.get("stop"):
                self.check_stop_command(steps, stop, path)
            result = (
                self.read_result(result_exprs, f"{path}.result", scope, result_schema)
                if result_schema
                else None
            )
            self.param_checks.append((sendable_params, list(params_schema["required"]), scope, path))
            if not params_schema["required"]:
                params_schema.pop("required")
            spec = CommandSpec(
                name=name,
                description=description or name,
                params=params_schema,
                risk=risk,
                result=result_schema,
                capability=None,
                long_running=flags.get("long_running", False),
                cancellable=flags.get("long_running", False),
                idempotent=flags.get("idempotent", False),
                allowed_while_busy=flags.get("allowed_while_busy", False),
                always_confirm=flags.get("always_confirm", False),
                checks=checks,
                stop=flags.get("stop", False),
                opt_in=flags.get("opt_in", False),
                timeout_s=_time_limit(steps),
            )
            acting = not spec.read_only
            on_failure, failure_steps = self.read_on_failure(body, path, acting=acting)
            specs[name] = spec
            programs[name] = _Command(
                name, path, steps, acting, require, result, on_failure, failure_steps, texts
            )
        return specs, programs

    def check_safe_command(self, steps: Sequence[_Step], path: str) -> None:
        """``risk: safe`` - never approved, allowed during an emergency stop - must be shown to only read."""
        acting = [s for s in steps if s.kind in ("send", "set")]
        if acting:
            self.problem(
                f"{path}.risk",
                "a command that sends or changes state cannot be risk: safe, which is for commands that "
                f"only read ({acting[0].path}). Give it risk: low or higher",
            )
            return
        if self.queries_end_with is None:
            self.problem(
                f"{path}.risk",
                "risk: safe means nobody approves the command and it runs even during an emergency "
                "stop, so labmux must be able to tell that every message only asks. That needs the "
                "protocol's rule for queries (transport.queries_end_with, e.g. '?'); without it, give "
                "the command risk: low or higher",
            )

    def check_stop_command(self, steps: Sequence[_Step], stop: Sequence[_Step], path: str) -> None:
        """A ``stop: true`` extension runs unapproved during an emergency stop: it may only send what stop: sends."""
        allowed = {s.wire.text for s in stop if s.wire is not None}
        assigned = {(name, expr.text) for s in stop for name, expr in s.assign.items()}
        for step in steps:
            wire = step.wire
            if wire is not None and wire.text not in allowed:
                self.problem(
                    step.path,
                    f"{wire.text!r} is not one of the messages of the stop: section; a stop command "
                    "runs without approval even during an emergency stop, so it may only send what "
                    "stop: sends",
                )
            for name, expr in step.assign.items():
                if (name, expr.text) not in assigned:
                    self.problem(
                        f"{step.path}.set.{name}",
                        "a stop command may only change state the way the stop: section does",
                    )

    def read_ext_properties(self, value: Any) -> tuple[dict[str, PropertySpec], dict[str, _Property]]:
        specs: dict[str, PropertySpec] = {}
        programs: dict[str, _Property] = {}
        raw = self.mapping(value, "extensions.properties", None)
        for name, definition in (raw or {}).items():
            path = f"extensions.properties.{name}"
            if self.name(name, path, "property") is None:
                continue
            if name in self.cap_commands or name in self.cap_properties:
                self.problem(
                    path,
                    f"{name!r} is a member of a listed capability; map it under commands: or properties:",
                )
                continue
            body = self.mapping(
                definition, path, _EXT_PROPERTY_KEYS, required=("description", "type", "query")
            )
            if body is None or not {"description", "type", "query"} <= set(body):
                continue
            if self.queries_end_with is None:
                # Like risk: safe - read without approval, even during an emergency stop.
                self.problem(
                    f"{path}.query",
                    "an extension property is read without approval, even during an emergency stop, "
                    "so labmux must be able to tell that its message only asks. That needs the "
                    "protocol's rule for queries (transport.queries_end_with, e.g. '?'); without it, "
                    "make it an extension command with risk: low or higher, which a person approves",
                )
            read = self.schema_node(
                {k: body[k] for k in ("type", "unit", "description", "enum") if k in body},
                path,
                ("type", "unit", "description", "enum"),
                option=False,
            )
            if read is None:
                continue
            node = {k: v for k, v in read[0].items() if k != "maxLength"}
            description = node.pop("description", name)
            annotate_units(name, node)
            node.pop("description", None)
            if "null_when" in body:
                node["type"] = [node["type"], "null"]
            unit = node.get("x-unit") if node.get("x-unit") != "1" else None
            specs[name] = PropertySpec(
                name=name, description=description, schema=node, unit=unit, capability=None
            )
            prop = self.read_property(
                name, {k: v for k, v in body.items() if k in _PROPERTY_KEYS}, path, node
            )
            if prop is not None:
                programs[name] = prop
        return specs, programs

    def check_names(
        self, commands: Mapping[str, CommandSpec], properties: Mapping[str, PropertySpec]
    ) -> None:
        for name in sorted(set(commands) | set(properties)):
            where = "extensions.commands" if name in commands else "extensions.properties"
            if name in RESERVED_NAMES:
                self.problem(
                    f"{where}.{name}",
                    "collides with an attribute of labmux.Device; choose a more specific name",
                )
            if name in commands and name in properties:
                self.problem(f"extensions.properties.{name}", "is also an extension command")
        from labmux.lint import lint_command, lint_property  # the conventions, as for Python drivers

        for spec in commands.values():
            for finding in lint_command(self.driver_label, spec):
                self.lint(finding.level, f"extensions.commands.{spec.name}", finding.message)
        for pspec in properties.values():
            for finding in lint_property(self.driver_label, pspec):
                self.lint(finding.level, f"extensions.properties.{pspec.name}", finding.message)

    def only_asks(self, step: _Step) -> bool:
        """Whether the protocol's rule for queries (``transport.queries_end_with``) marks ``step`` as a question.

        The loader refuses a ``query:`` that does not end with the marker and a
        ``send:`` that does, so a query that ends with it is a question by the
        file's own rule - the rule that also lets extension properties exist.
        """
        wire = step.wire
        if step.kind not in ("query", "until") or wire is None or not self.queries_end_with:
            return False
        last = wire.word[-1] if wire.word else None
        return isinstance(last, str) and last.endswith(self.queries_end_with)

    def check_collisions(
        self,
        commands: Mapping[str, _Command],
        properties: Mapping[str, _Property],
        ext_commands: Mapping[str, CommandSpec],
        stop: Sequence[_Step],
        identify: _Identify | None = None,
        queue: _ErrorQueue | None = None,
    ) -> None:
        """Refuse the indirect ways around the capability's rules.

        An extension may not send a message that a capability command sends -
        that command's limits, escalations and risk would not apply to it - and
        a reading (a property, a command that only reads, the identity query
        sent on every connect, the error queue read after every stop) may not be
        a message that the file elsewhere uses to act.  Every message of a
        command that acts counts as acting, whatever checks its reply, unless
        it ends with ``transport.queries_end_with`` or its step says ``read:
        true``; every message of ``stop:`` and ``on_failure:`` does.
        """
        # A stop command carries no limits or escalations that sending its message elsewhere could bypass.
        capability = {
            name: [s for s in cmd.steps if s.wire is not None]
            for name, cmd in commands.items()
            if name in self.cap_commands and cmd.acting and not self.cap_commands[name][0].stop
        }
        for ext_name in ext_commands:
            cmd = commands.get(ext_name)
            if cmd is None:
                continue
            for step in cmd.steps:
                wire = step.wire
                if wire is None:
                    continue
                items = _template_items(wire, step.maps)
                for cap_name, cap_steps in capability.items():
                    clash = next(
                        (
                            other
                            for other in cap_steps
                            if other.wire is not None
                            and _may_coincide(
                                items, _template_items(other.wire, other.maps), self.coincide_budget
                            )
                        ),
                        None,
                    )
                    if clash is not None and clash.wire is not None:
                        self.problem(
                            step.path,
                            f"{wire.text!r} can be the same message as {clash.wire.text!r} of "
                            f"commands.{cap_name}; an extension may not send what a capability command "
                            f"sends, because the limits, escalations and risk of {cap_name} would not "
                            "apply to it",
                        )
                        break
        # Messages the file uses to act: every message of a command that acts and of its on_failure:,
        # whatever checks its reply (parse: and verify: can acknowledge a start as well as expect:
        # can), unless the protocol's rule marks it as a question or the author says read: true.
        # Every message of stop: acts.
        acting: list[tuple[str, _Step]] = []
        marked: list[_Step] = []
        #: Steps that could say read: true (a query or poll of a command's own steps).
        markable: set[str] = set()
        for cmd in commands.values():
            if not cmd.acting:
                continue  # its queries are readings themselves, checked below
            for step in (*cmd.steps, *cmd.failure_steps):
                if step.wire is None or self.only_asks(step):
                    continue
                if step.read:
                    marked.append(step)
                    continue
                acting.append((cmd.path, step))
                if step.kind in ("query", "until") and step in cmd.steps:
                    markable.add(step.path)
        for step in stop:
            if step.kind in ("send", "query"):
                acting.append(("stop", step))
        # read: true is a claim about the message, so it must hold wherever the message is sent.
        for step in marked:
            assert step.wire is not None
            items = _template_items(step.wire, step.maps)
            for owner, other in acting:
                if other.wire is not None and _may_coincide(
                    items, _template_items(other.wire, other.maps), self.coincide_budget
                ):
                    self.problem(
                        f"{step.path}.read",
                        f"{step.wire.text!r} can be the same message as {other.wire.text!r} in {owner}, "
                        "which is sent there to act on the instrument; read: true says that a message "
                        "only asks, so it cannot hold for one of them. Remove read: here, or send the "
                        "question with a message of its own",
                    )
                    break
        readings: list[tuple[str, _Template]] = [(f"{p.path}.query", p.template) for p in properties.values()]
        if identify is not None:
            readings.append(("identify.query", identify.template))
        if queue is not None:
            readings.append((f"{queue.path}.query", queue.template))
        for name, cmd in commands.items():
            # A command that only reads (read_weight, a risk: safe extension) runs unapproved too.
            spec = ext_commands.get(name)
            if not cmd.acting or (spec is not None and spec.risk is Risk.SAFE):
                readings.extend((f"{s.path}.query", s.wire) for s in cmd.steps if s.wire is not None)
        for where, template in readings:
            items = _template_items(template, {})
            for owner, step in acting:
                if step.wire is not None and _may_coincide(
                    items, _template_items(step.wire, step.maps), self.coincide_budget
                ):
                    poll = ""
                    if step.path in markable:
                        poll = (
                            f". If {step.wire.text!r} only asks the instrument (a status poll), say so "
                            f"with read: true on that step ({step.path})"
                        )
                    self.problem(
                        where,
                        f"{template.text!r} can be the same message as {step.wire.text!r} in {owner}, "
                        "which acts on the instrument; a reading is sent without approval, even during "
                        "an emergency stop, so it must not be a message that changes anything" + poll,
                    )
                    break

    @property
    def driver_label(self) -> str:
        driver = self.data.get("driver") if isinstance(self.data, Mapping) else None
        return driver if isinstance(driver, str) else "driver"

    def lint(self, level: str, path: str, message: str) -> None:
        if level == "error":
            self.problem(path, message)
        else:
            self.warnings.append(f"{path}: {message}")

    # -- limits, risks, escalations ----------------------------------------------------------

    def effective_specs(
        self,
        commands: Mapping[str, _Command],
        ext: Mapping[str, CommandSpec],
        unsupported: Mapping[str, list[str]],
    ) -> dict[str, CommandSpec]:
        out: dict[str, CommandSpec] = dict(ext)
        for name in commands:
            if name in self.cap_commands:
                spec = self.cap_commands[name][0]
                if name in unsupported:
                    try:
                        params = remove_params(spec.params, unsupported[name], where=name)
                        spec = dataclasses.replace(spec, params=params)
                    except ConfigurationError:
                        pass  # reported by read_commands
                out[name] = spec
        return out

    def command_target(self, name: str, path: str, specs: Mapping[str, CommandSpec]) -> CommandSpec | None:
        if name not in specs:
            if self.capabilities_failed:
                return None  # reported with the capabilities
            hint = _close(name, specs)
            listing = ", ".join(sorted(specs)) or "none: map one under commands: first"
            self.problem(path, f"the file maps no command {name!r}; {hint or 'its commands: ' + listing}")
            return None
        return specs[name]

    def read_limits(
        self, value: Any, specs: Mapping[str, CommandSpec]
    ) -> dict[str, dict[str, dict[str, Any]]]:
        out: dict[str, dict[str, dict[str, Any]]] = {}
        raw = self.mapping(value, "limits", None)
        looser = re.compile(
            r"(?P<key>\w+)=(?P<value>[^\s;]+) is looser than the built-in (?P<keyword>\w+) (?P<existing>[^\s;]+)"
        )
        for name, per_param in (raw or {}).items():
            path = f"limits.{name}"
            spec = self.command_target(name, path, specs)
            table = self.mapping(per_param, path, None)
            if spec is None or table is None:
                continue
            cleaned: dict[str, dict[str, Any]] = {}
            for param, limit in table.items():
                lim = self.mapping(limit, f"{path}.{param}", ("min", "max", "allowed"))
                if lim is not None:
                    bad = [
                        k
                        for k in ("min", "max")
                        if k in lim and self.number(lim[k], f"{path}.{param}.{k}") is None
                    ]
                    if not bad:
                        cleaned[param] = {
                            k: v + 0 if isinstance(v, (int, float)) else v for k, v in lim.items()
                        }
            try:
                _, notes = narrow_params(spec.params, cleaned, where=path)
            except ConfigurationError as exc:
                text = exc.message.removeprefix(f"{path}: ").removeprefix(f"{path}.")
                # The core's words for a limit, in the words of this format.
                text = text.replace(
                    "a limit can only narrow a range", "a driver file can only narrow a range"
                )
                self.problem(path, text + (f" ({exc.hint})" if exc.hint else ""))
                continue
            for note in notes:
                found = looser.search(note)
                where = note.split(": ", 1)[0] if ": " in note else path
                if found is not None:
                    bound = {"maximum": "max", "minimum": "min"}.get(found["keyword"], found["keyword"])
                    self.problem(
                        where,
                        f"{found['key']} {found['value']} is wider than the capability allows "
                        f"({bound} {found['existing']}); a driver file can only narrow a range: narrow it "
                        "or delete it",
                    )
                else:
                    self.problem(
                        path, f"{note.removeprefix(path + '.')}: a driver file can only narrow a range"
                    )
            out[name] = cleaned
        return out

    def read_risks(self, value: Any, specs: Mapping[str, CommandSpec]) -> dict[str, Risk]:
        out: dict[str, Risk] = {}
        raw = self.mapping(value, "risks", None)
        for name, level in (raw or {}).items():
            path = f"risks.{name}"
            spec = self.command_target(name, path, specs)
            if spec is None:
                continue
            if level not in _RISKS:
                self.problem(path, f"{_show(level, 20)} is not one of {', '.join(_RISKS)}")
                continue
            risk = Risk.parse(level)
            if risk < spec.risk:
                self.problem(
                    path,
                    f"cannot lower the risk of {name} from {spec.risk.label} to {risk.label}; risk can only be raised",
                )
            elif spec.stop and risk is not spec.risk:
                self.problem(path, f"{name} is a stop command; its risk cannot be changed")
            else:
                out[name] = risk
        return out

    def read_escalations(
        self, value: Any, specs: Mapping[str, CommandSpec]
    ) -> dict[str, tuple[Escalation, ...]]:
        out: dict[str, tuple[Escalation, ...]] = {}
        raw = self.mapping(value, "escalations", None)
        for name, items in (raw or {}).items():
            path = f"escalations.{name}"
            spec = self.command_target(name, path, specs)
            if spec is None:
                continue
            if not isinstance(items, list):
                self.problem(path, "expected a list of {param, above|below|equals, risk, reason}")
                continue
            if spec.stop and items:
                self.problem(path, f"{name} is a stop command; it cannot have escalations")
                continue
            found: list[Escalation] = []
            for i, item in enumerate(items):
                where = f"{path}[{i}]"
                body = self.mapping(
                    item,
                    where,
                    ("param", "above", "below", "equals", "risk", "reason"),
                    required=("param", "risk"),
                )
                if body is None or "param" not in body or "risk" not in body:
                    continue
                if not isinstance(body["param"], str) or body["param"] not in spec.params.get(
                    "properties", {}
                ):
                    self.problem(where, f"{name} has no parameter {_describe(body['param'])}")
                    continue
                if body["risk"] not in _RISKS:
                    self.problem(
                        f"{where}.risk", f"{_show(body['risk'], 20)} is not one of {', '.join(_RISKS)}"
                    )
                    continue
                bad = [
                    k
                    for k in ("above", "below")
                    if k in body and self.number(body[k], f"{where}.{k}") is None
                ]
                if bad:
                    continue
                try:
                    found.append(Escalation.from_dict(dict(body)))
                except ConfigurationError as exc:
                    self.problem(where, exc.message)
            out[name] = tuple(found)
        return out

    # -- checks ----------------------------------------------------------------------------------

    def read_checks(
        self, value: Any, commands: Mapping[str, _Command], properties: Mapping[str, _Property]
    ) -> tuple[_Check, ...]:
        if not isinstance(value, list):
            self.problem("checks", f"expected a list of checks, got {_describe(value)}")
            return ()
        out: list[_Check] = []
        keys = (
            "call",
            "read",
            "stop",
            "identify",
            "params",
            "options",
            "state",
            "exchange",
            "value",
            "result",
            "error",
            "state_after",
        )
        for i, item in enumerate(value):
            path = f"checks[{i}]"
            raw = self.mapping(item, path, keys, required=("exchange",))
            if raw is None:
                continue
            kinds = [k for k in ("call", "read", "stop", "identify") if k in raw]
            if len(kinds) != 1:
                self.problem(path, "a check does exactly one of call:, read:, stop: true, identify: true")
                continue
            kind = kinds[0]
            target = raw[kind]
            if kind in ("call", "read") and not isinstance(target, str):
                self.problem(
                    f"{path}.{kind}", f"expected the name of a {'command' if kind == 'call' else 'property'}"
                )
                continue
            if kind == "call" and target not in commands:
                if not self.capabilities_failed:
                    hint = _close(str(target), commands)
                    self.problem(f"{path}.call", f"the file maps no command {target!r}; {hint}".rstrip("; "))
                continue
            if kind == "read" and target not in properties:
                if not self.capabilities_failed:
                    hint = _close(str(target), properties)
                    self.problem(f"{path}.read", f"the file maps no property {target!r}; {hint}".rstrip("; "))
                continue
            if kind in ("stop", "identify") and target is not True:
                self.problem(f"{path}.{kind}", "write true")
                continue
            exchange: list[tuple[str, str | None]] = []
            pairs = raw.get("exchange")
            if not isinstance(pairs, list):
                self.problem(f"{path}.exchange", "expected a list of [sent, reply] pairs")
                continue
            for j, pair in enumerate(pairs):
                ok = isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str)
                ok = ok and (pair[1] is None or isinstance(pair[1], str))
                if not ok:
                    self.problem(
                        f"{path}.exchange[{j}]",
                        "expected [sent, reply] with reply null for no reply; quote replies that look "
                        "like numbers ('0')",
                    )
                else:
                    exchange.append((pair[0], pair[1]))
            params = self.mapping(raw.get("params", {}), f"{path}.params", None) or {}
            options = self.mapping(raw.get("options", {}), f"{path}.options", None) or {}
            state = self.mapping(raw.get("state", {}), f"{path}.state", None) or {}
            for key in state:
                if key not in self.state:
                    self.problem(f"{path}.state.{key}", "not declared under state:")
            state_after: dict[str, Any] | None = None
            if "state_after" in raw:
                state_after = self.mapping(raw["state_after"], f"{path}.state_after", None) or {}
                for key in state_after:
                    if key not in self.state:
                        self.problem(f"{path}.state_after.{key}", "not declared under state:")
            if "error" in raw and not isinstance(raw["error"], str):
                self.problem(f"{path}.error", "expected the text the error message must contain")
            if "error" in raw and ("value" in raw or "result" in raw):
                self.problem(path, "a check expects either an error or a value/result, not both")
            for key in ("value", "result"):
                if key in raw and not _plain_expected(raw[key]):
                    self.problem(f"{path}.{key}", "expected a plain value (numbers of a usable size)")
            out.append(
                _Check(
                    index=i,
                    path=path,
                    kind=kind,
                    target=str(target) if kind in ("call", "read") else kind,
                    params=params,
                    options=options,
                    state=state,
                    exchange=tuple(exchange),
                    value=raw.get("value", _MISSING),
                    result=raw.get("result", _MISSING),
                    error=raw.get("error") if isinstance(raw.get("error"), str) else None,
                    state_after=state_after,
                )
            )
        return tuple(out)


def _plain_expected(value: Any) -> bool:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _usable_number(value)
    if isinstance(value, Mapping):
        return all(_plain_expected(v) for v in value.values())
    if isinstance(value, list):
        return all(_plain_expected(v) for v in value)
    return True


def _time_limit(steps: Sequence[_Step]) -> float | None:
    """A time limit for a command that polls: its until: limits and fixed waits, with room for the replies."""
    untils = [s.until for s in steps if s.kind == "until" and s.until is not None]
    if not untils:
        return None
    total = 0.0
    for step in steps:
        if step.kind == "wait":
            if step.wait is None or not isinstance(step.wait.tree, ast.Constant):
                return None  # a wait the caller chooses: no limit can be given in advance
            value = step.wait.tree.value
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                total += float(value)
        elif step.kind in ("send", "query"):
            total += step.timeout_s or 10.0
    for until in untils:
        total += until.timeout_s + 10.0
    return min(total + 30.0, _MAX_WAIT_S)


def _describe(value: Any) -> str:
    if value is None:
        return "nothing"
    if isinstance(value, bool):
        return f"{str(value).lower()}"
    written = _yaml_number_text(value)
    if written is not None:
        return f"{written} (which YAML reads as {value + 0!r})"
    if isinstance(value, int) and not _usable_number(value):
        return f"a number with {len(str(abs(value)))} digits"
    if isinstance(value, (int, float, str)):
        return _show(value, 40)
    if isinstance(value, Mapping):
        return "a section"
    if isinstance(value, list):
        return "a list"
    return type(value).__name__


def _check_plain(data: Any, source: str) -> None:
    """Refuse anything that is not plain YAML/JSON data before reading it."""
    problems: list[str] = []
    count = 0

    def walk(value: Any, path: str, depth: int, stack: tuple[int, ...]) -> None:
        nonlocal count
        count += 1
        if count > _MAX_YAML_NODES or len(problems) > 20:
            return
        if depth > _MAX_DEPTH:
            problems.append(f"{path or 'the definition'}: nested more than {_MAX_DEPTH} levels deep")
            return
        if isinstance(value, (Mapping, list)):
            if id(value) in stack:
                problems.append(f"{path}: refers to itself")
                return
            stack = (*stack, id(value))
        if isinstance(value, Mapping):
            for key, item in value.items():
                if not isinstance(key, (str, int, bool)) or isinstance(key, float):
                    problems.append(f"{path or 'top level'}: the key {_show(key, 40)} must be text")
                    continue
                walk(item, f"{path}.{key}" if path else str(key), depth + 1, stack)
        elif isinstance(value, list):
            for i, item in enumerate(value):
                walk(item, f"{path}[{i}]", depth + 1, stack)
        elif isinstance(value, float):
            if not math.isfinite(value):
                problems.append(f"{path}: {value!r} is not a usable number")
        elif value is not None and not isinstance(value, (str, int, bool)):
            problems.append(
                f"{path}: {_show(value, 40)} ({type(value).__name__}) is not plain text, a number or true/false; "
                "quote it"
            )

    walk(data, "", 0, ())
    if count > _MAX_YAML_NODES:
        problems.append(f"the definition has more than {_MAX_YAML_NODES} values")
    if problems:
        raise _definition_error(source, problems)


def _with_line(problem: str, lines: Mapping[str, int]) -> str:
    """``commands.x.steps[1].expect (line 12): ...`` - the line of the closest place that is known."""
    path, sep, rest = problem.partition(": ")
    if not sep or not lines:
        return problem
    place = path
    while place:
        if place in lines:
            return f"{path} (line {lines[place]}): {rest}"
        cut = max(place.rfind("."), place.rfind("["))
        place = place[:cut] if cut > 0 else ""
    return problem


def _definition_error(
    source: str, problems: Sequence[str], lines: Mapping[str, int] | None = None
) -> ConfigurationError:
    listed = [_with_line(p, lines or {}) for p in problems]
    shown = listed[:40]
    more = f"\n  ... and {len(listed) - 40} more" if len(listed) > 40 else ""
    count = len(listed)
    return ConfigurationError(
        f"{source}: {count} problem{'s' if count != 1 else ''} in the driver definition:\n  - "
        + "\n  - ".join(shown)
        + more
        + "\n",
        hint="Each line names the place in the file and what to change. docs/declarative-drivers.md "
        "describes every key.",
        details={"source": source, "problems": list(problems)},
    )


# ==============================================================================
# building the class


def _class_name(driver: str) -> str:
    return "".join(part.capitalize() for part in re.split(r"[._]", driver) if part) or "DeclarativeDriver"


def _command_method(name: str, declaration: Callable[..., Any], qualname: str) -> Callable[..., Any]:
    signature = inspect.signature(declaration)

    async def method(self: DeclarativeDevice, *args: Any, **kwargs: Any) -> Any:
        try:
            bound = signature.bind(self, *args, **kwargs)
        except TypeError as exc:
            raise InvalidParametersError(
                f"{self.id}.{name}: {exc}", hint=f"See the parameters of {name} in describe_device."
            ) from None
        bound.apply_defaults()
        params = {key: value for key, value in bound.arguments.items() if key != "self"}
        return await self._lm_run_command(name, params)

    method.__name__ = name
    method.__qualname__ = f"{qualname}.{name}"
    method.__doc__ = inspect.getdoc(declaration)
    method.__signature__ = signature  # type: ignore[attr-defined]
    return method


def _property_method(name: str, declaration: Callable[..., Any], qualname: str) -> Callable[..., Any]:
    async def method(self: DeclarativeDevice) -> Any:
        return await self._lm_read(name)

    method.__name__ = name
    method.__qualname__ = f"{qualname}.{name}"
    method.__doc__ = inspect.getdoc(declaration)
    method.__signature__ = inspect.signature(declaration)  # type: ignore[attr-defined]
    return method


def _text_check(rule: _TextRule, secret: bool) -> Callable[[Any], Any]:
    def check(value: Any) -> Any:
        raw = value.get_secret_value() if isinstance(value, SecretStr) else value
        if isinstance(raw, str):
            if len(raw) > rule.max_chars:
                raise ValueError(f"at most {rule.max_chars} characters are accepted")
            if rule.regex is not None and rule.regex.fullmatch(raw) is None:
                shown = "the value" if secret else _show(raw, 40)
                raise ValueError(f"{shown} does not have the form {rule.shown}")
        return value

    return check


def _options_model(
    options: Mapping[str, dict[str, Any]],
    rules: Mapping[str, _TextRule],
    secrets: frozenset[str],
    qualname: str,
) -> type[BaseModel]:
    types: dict[str, Any] = {"number": float, "integer": int, "boolean": bool, "string": str}
    fields: dict[str, Any] = {}
    for name, node in options.items():
        annotation: Any = types[node["type"]]
        if "enum" in node:
            annotation = Literal[tuple(node["enum"])]
            if node["type"] in ("number", "integer"):
                annotation = Annotated[annotation, BeforeValidator(_not_bool)]
        elif name in secrets:
            annotation = SecretStr
        if name in rules:
            annotation = Annotated[annotation, AfterValidator(_text_check(rules[name], name in secrets))]
        if node["type"] == "number" and "enum" not in node:
            annotation = Annotated[annotation, AfterValidator(_finite_option)]
        field = Field(
            default=node.get("default", ...),
            ge=node.get("minimum"),
            le=node.get("maximum"),
            description=node.get("description"),
            strict=(node["type"] in ("integer", "boolean") and "enum" not in node) or None,
        )
        fields[name] = (annotation, field)
    model: type[BaseModel] = create_model(
        f"{qualname}Options", __config__=ConfigDict(extra="forbid"), **fields
    )
    return model


def _not_bool(value: Any) -> Any:
    if isinstance(value, bool):
        raise ValueError("expected a number, not true/false")
    return value


def _finite_option(value: float) -> float:
    if not _usable_number(value):
        raise ValueError("expected a finite number of a usable size")
    return value


class _Silent(Emulator):
    def receive(self, data: bytes) -> bytes:
        return b""


def load_driver(
    definition: Mapping[str, Any], *, source: str = "<memory>", accept_maturity: bool = False
) -> type[Device]:
    """Build a driver class from a parsed driver definition.

    Raises :class:`ConfigurationError` listing every problem in the
    definition, each with its place (``commands.set_temperature.steps[1]``).
    The definition is data: nothing in it is executed or imported.

    :param accept_maturity: take the file's ``maturity:`` at its word.  A file
        cannot promote itself: without this the driver is experimental (and
        supervised as such) whatever the file claims; the claim is kept in
        ``claimed_maturity``.
    """
    return _load(definition, source=source, accept_maturity=accept_maturity, lines=None)


def _load(
    definition: Any, *, source: str, accept_maturity: bool, lines: Mapping[str, int] | None
) -> type[Device]:
    if not isinstance(definition, Mapping):
        raise ConfigurationError(
            f"{source}: a driver definition is a section of 'key: value' lines, got {_describe(definition)}",
            hint="See docs/declarative-drivers.md for a complete example.",
        )
    _check_plain(definition, source)
    reader = _Reader(definition, source, accept_maturity=accept_maturity)
    try:
        namespace = reader.read()
    except RecursionError:
        raise _definition_error(source, ["the definition is nested too deeply"]) from None
    if reader.problems:
        raise _definition_error(source, reader.problems, lines)
    program: _Program = namespace.pop("program")
    qualname = _class_name(str(namespace["driver"]))
    body: dict[str, Any] = {
        "__doc__": namespace.pop("description"),
        "__module__": __name__,
        "__qualname__": qualname,
        **namespace,
        "definition_source": source,
        "definition_warnings": tuple(reader.warnings),
        "_lm_program": program,
    }
    try:
        body["Options"] = _options_model(reader.options, reader.option_rules, program.secrets, qualname)
    except Exception as exc:  # pydantic's own wording is the most precise we have
        raise _definition_error(source, [f"options: {_show(exc, 300)[1:-1]}"]) from None
    for name in program.commands:
        if name in reader.cap_commands:
            body[name] = _command_method(name, reader.cap_commands[name][1], qualname)
    for name in program.properties:
        if name in reader.cap_properties:
            body[name] = _property_method(name, reader.cap_properties[name][1], qualname)
    problems: list[str] = []
    cls: type[DeclarativeDevice] | None = None
    try:
        cls = type(qualname, (DeclarativeDevice, *reader.cap_classes), body)
        class_interface(cls)
    except (ConfigurationError, TypeError) as exc:
        problems.append(f"capabilities: {exc.message if isinstance(exc, ConfigurationError) else exc}")
    if cls is not None and not problems:
        from labmux.lint import lint_device

        for finding in lint_device(cls):
            if finding.level == "error":
                problems.append(f"{finding.where}: {finding.message}")
        if all("default" in node for node in reader.options.values()):
            # Every option has a default: build one device to let the core's own checks speak.
            try:
                cls("load_check", transport=EmulatedTransport(_Silent()))
            except ConfigurationError as exc:
                problems.append(exc.message)
    if problems or cls is None:
        raise _definition_error(source, problems or ["the driver class could not be built"], lines)
    return cls


_file_cache: dict[tuple[Path, bool], tuple[tuple[int, int], type[Device]]] = {}


def load_driver_file(path: str | Path, *, accept_maturity: bool = False) -> type[Device]:
    """Load a driver file (``.yaml``), cached per path and modification time.

    This is what ``driver: ./my_bath.yaml`` in a lab configuration calls.
    Problems are reported with the line of the file they are on.  See
    :func:`load_driver` for ``accept_maturity``.
    """
    given = Path(path)
    try:
        resolved = given.expanduser().resolve(strict=True)
        status = resolved.stat()
    except (OSError, RuntimeError, ValueError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
        raise ConfigurationError(
            f"cannot open driver file {given}: {reason}",
            hint="Relative paths are resolved against the directory of the lab configuration file.",
        ) from None
    if not resolved.is_file():
        raise ConfigurationError(
            f"driver file {given} is not a file",
            hint="Give the path of the .yaml file itself, not of a directory.",
        )
    key = (status.st_mtime_ns, status.st_size)
    cached = _file_cache.get((resolved, accept_maturity))
    if cached is not None and cached[0] == key:
        return cached[1]
    if status.st_size > _MAX_FILE_BYTES:
        raise ConfigurationError(
            f"driver file {given} is {status.st_size} bytes; driver files are limited to {_MAX_FILE_BYTES}",
            hint="A protocol that needs this much description is better written as a Python driver.",
        )
    try:
        text = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigurationError(
            f"cannot read driver file {given}: {_show(exc, 200)[1:-1]}", hint="Save it as UTF-8 text."
        ) from None
    data, lines = _parse_yaml(text, str(given))
    cls = _load(data, source=str(given), accept_maturity=accept_maturity, lines=lines)
    _file_cache[(resolved, accept_maturity)] = (key, cls)
    return cls


# ==============================================================================
# checks


@dataclasses.dataclass(frozen=True)
class CheckResult:
    """The outcome of one entry of a driver file's ``checks:``."""

    index: int
    #: ``checks[2]: call set_temperature``
    label: str
    passed: bool
    #: What went wrong, in words; empty when the check passed.
    problems: tuple[str, ...]
    #: Every message the driver sent, in order.
    sent: tuple[str, ...]
    #: The exchange the check lists, ``(sent, reply or None)``.
    expected: tuple[tuple[str, str | None], ...]

    def __str__(self) -> str:
        if self.passed:
            return f"ok    {self.label}"
        return f"FAIL  {self.label}: " + "; ".join(self.problems)


class _ExchangeMismatchError(CommunicationError):
    """The driver sent what the check does not list: to the driver, a line that failed."""

    def __init__(self, problem: str) -> None:
        super().__init__(
            f"the check's scripted instrument stopped: {problem}",
            hint="Compare the check's exchange: with what the driver file sends.",
        )


class _ExchangeEmulator(Emulator):
    """The instrument as a check describes it: exactly the listed exchange, nothing else."""

    def __init__(
        self,
        exchange: Sequence[tuple[str, str | None]],
        write_termination: str,
        read_termination: str,
        encoding: str,
    ) -> None:
        self.exchange = list(exchange)
        self.position = 0
        self.sent: list[str] = []
        self.problem: str | None = None
        self.encoding = encoding
        self.terminator = write_termination.encode(encoding, errors="replace") if write_termination else b"\n"
        self.read_termination = read_termination
        self.pending = b""

    def receive(self, data: bytes) -> bytes:
        self.pending += data
        out = b""
        while self.terminator in self.pending:
            raw, self.pending = self.pending.split(self.terminator, 1)
            line = raw.decode(self.encoding, errors="replace")
            self.sent.append(line)
            if self.problem is not None:
                raise _ExchangeMismatchError(self.problem)
            if self.position >= len(self.exchange):
                self.problem = f"the driver sent {line!r} after the end of the listed exchange"
                raise _ExchangeMismatchError(self.problem)
            wanted, reply = self.exchange[self.position]
            self.position += 1
            if line != wanted:
                self.problem = (
                    f"message {self.position}: the driver sent {line!r}, the check expects {wanted!r}"
                )
                raise _ExchangeMismatchError(self.problem)
            if reply is not None:
                out += (reply + self.read_termination).encode(self.encoding, errors="replace")
        return out


class _CheckTransport(EmulatedTransport):
    """Caps every wait, so that a check where the instrument stays silent fails quickly.

    The scripted instrument answers while it is written to, so the listen
    after a ``send:`` (``resync_settle_s``) can be short without missing an
    answer the check lists.
    """

    cap_s = 0.25
    settle_s = 0.01

    async def read_until(self, terminator: bytes | None = None, *, timeout_s: float | None = None) -> bytes:
        limit = min(self.cap_s, timeout_s) if timeout_s is not None else self.cap_s
        return await super().read_until(terminator, timeout_s=limit)


async def _no_sleep(seconds: float) -> None:
    await asyncio.sleep(0)


def _same(expected: Any, actual: Any) -> bool:
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        if isinstance(actual, (int, float)) and not isinstance(actual, bool):
            if not (_usable_number(expected) and _usable_number(actual)):
                return bool(expected == actual)
            return math.isclose(float(expected), float(actual), rel_tol=1e-9, abs_tol=1e-9)
        return False
    if isinstance(expected, Mapping) and isinstance(actual, Mapping):
        return set(expected) <= set(actual) and all(_same(v, actual[k]) for k, v in expected.items())
    if isinstance(expected, list) and isinstance(actual, list):
        return len(expected) == len(actual) and all(
            _same(a, b) for a, b in zip(expected, actual, strict=True)
        )
    return bool(expected == actual)


def _error_text(exc: BaseException) -> str:
    if isinstance(exc, LabmuxError):
        return f"{exc.code}: {exc.message}"
    return f"{type(exc).__name__}: {exc}"


async def _run_check(driver_cls: type[DeclarativeDevice], program: _Program, check: _Check) -> CheckResult:
    label = f"{check.path}: {check.kind}{' ' + check.target if check.kind in ('call', 'read') else ''}"
    emulator = _ExchangeEmulator(
        check.exchange, program.write_termination, program.read_termination, program.encoding
    )
    transport = _CheckTransport(
        emulator,
        timeout_s=_CheckTransport.cap_s,
        write_termination=program.write_termination,
        read_termination=program.read_termination,
        encoding=program.encoding,
        resync_settle_s=_CheckTransport.settle_s,
    )
    problems: list[str] = []
    outcome: Any = None
    error: BaseException | None = None
    try:
        device = driver_cls("check", transport=transport, options=dict(check.options))
    except LabmuxError as exc:
        return CheckResult(
            check.index, label, False, (f"the driver could not be built: {exc.message}",), (), check.exchange
        )
    vars(device)["_sleep"] = _no_sleep
    await transport.open()
    try:
        device.state = DeviceState.IDLE
        await device.on_connect()
        device._lm_state.update(check.state)
        if check.kind == "call":
            resolved = device.resolve(check.target, check.params)
            await device.precheck(check.target, resolved)
            outcome = await device.run_resolved(check.target, resolved)
        elif check.kind == "read":
            outcome = await device.read(check.target)
        elif check.kind == "stop":
            await device.stop()
        else:
            outcome = await device.identify()
    except _ExchangeMismatchError:
        pass
    except Exception as exc:
        error = exc
    finally:
        await transport.close()
    if emulator.problem is not None:
        # The driver went off the listed exchange: that is the finding, whatever it then reported.
        problems.append(emulator.problem)
        return CheckResult(check.index, label, False, tuple(problems), tuple(emulator.sent), check.exchange)
    if emulator.position < len(check.exchange):
        # Also when an error was expected: a listed message that never went out is a false promise.
        unsent = ", ".join(repr(sent) for sent, _ in check.exchange[emulator.position :])
        problems.append(
            f"the driver sent {emulator.position} of the {len(check.exchange)} listed messages; "
            f"it never sent {unsent}"
        )
    if check.error is not None:
        if error is None:
            problems.append(f"expected an error containing {check.error!r}, but it succeeded")
        elif check.error not in _error_text(error):
            problems.append(f"expected an error containing {check.error!r}, got {_error_text(error)}")
    elif error is not None and emulator.problem is None:
        problems.append(f"failed: {_error_text(error)}")
    elif error is None:
        if check.value is not _MISSING and not _same(check.value, outcome):
            problems.append(f"expected the value {check.value!r}, got {outcome!r}")
        if check.result is not _MISSING and not _same(check.result, outcome):
            problems.append(f"expected the result {check.result!r}, got {outcome!r}")
    if check.state_after is not None:
        for key, wanted in check.state_after.items():
            actual = device._lm_state.get(key)
            if not _same(wanted, actual):
                problems.append(f"expected state {key} = {wanted!r} afterwards, got {actual!r}")
    return CheckResult(
        check.index, label, not problems, tuple(problems), tuple(emulator.sent), check.exchange
    )


async def run_checks(driver_cls: type) -> list[CheckResult]:
    """Replay a driver file's ``checks:`` against scripted instruments.

    Each check gets a fresh device whose transport expects exactly the listed
    exchange: a message the check does not list fails it at once, and so does
    a listed message the driver never sends (also in a check that expects an
    error).  No hardware is involved and no real time passes (``wait_s`` and
    ``until`` do not sleep).
    """
    if not (isinstance(driver_cls, type) and issubclass(driver_cls, DeclarativeDevice)):
        raise ConfigurationError(
            f"{driver_cls!r} is not a declarative driver",
            hint="run_checks works on classes returned by load_driver / load_driver_file.",
        )
    program = driver_cls._lm()
    return [await _run_check(driver_cls, program, check) for check in program.checks]


# ==============================================================================
# JSON Schema of the format


def driver_json_schema() -> dict[str, Any]:
    """JSON Schema of the driver file format, for editors and documentation.

    It describes the shape of a file; the loader checks more (names that
    exist, expressions, patterns, safety rules) and says so with the place.
    """
    text = {"type": "string"}
    expr = {
        "description": "An expression: numbers, names, + - * / // % **, comparisons, and/or/not, "
        "'a if c else b', abs/bit/int/max/min/round.",
        "type": ["string", "number", "boolean", "null"],
    }
    template = {"type": "string", "description": "A message with {name} / {expression:format} fields."}
    pattern = {
        "type": "string",
        "description": "A reply shape with {name}, {name:f}, {name:d}, {name:x}, {name:w} "
        "fields, or /a regular expression/ with named groups.",
    }
    timeout = {"type": "number", "exclusiveMinimum": 0, "maximum": 3600}
    maps = {
        "type": "object",
        "additionalProperties": {"type": "object", "additionalProperties": {"type": "string"}},
    }
    until = {
        "type": "object",
        "additionalProperties": False,
        "required": ["query", "done", "timeout_s"],
        "properties": {
            "query": template,
            "expect": pattern,
            "parse": pattern,
            "done": expr,
            "poll_s": {"type": "number", "minimum": 0.05},
            "timeout_s": {"type": "number", "exclusiveMinimum": 0},
            "error_replies": {"type": "boolean"},
        },
    }
    step = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "send": template,
            "query": template,
            "expect": pattern,
            "parse": pattern,
            "verify": expr,
            "map": maps,
            "wait_s": expr,
            "when": expr,
            "timeout_s": timeout,
            "error_replies": {"type": "boolean"},
            "read": {"type": "boolean"},
            "set": {"type": "object", "additionalProperties": expr},
            "until": until,
        },
    }
    value_schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["type", "description"],
        "properties": {
            "type": {"enum": list(_TYPES)},
            "description": text,
            "unit": text,
            "minimum": {"type": "number"},
            "maximum": {"type": "number"},
            "enum": {"type": "array"},
            "pattern": text,
            "max_length": {"type": "integer", "minimum": 1, "maximum": _MAX_MESSAGE_CHARS},
            "default": {},
            "optional": {"type": "boolean"},
        },
    }
    option_schema = {
        **value_schema,
        "properties": {
            **value_schema["properties"],  # type: ignore[dict-item]
            "secret": {"type": "boolean"},
        },
    }
    require = {
        "type": "array",
        "items": {
            "type": "object",
            "additionalProperties": False,
            "required": ["when", "message"],
            "properties": {"when": expr, "message": text},
        },
    }
    on_failure = {
        "oneOf": [
            {"enum": ["stop", "nothing"]},
            {"type": "array", "items": {"$ref": "#/$defs/step"}, "minItems": 1},
        ]
    }
    command = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            **step["properties"],  # type: ignore[dict-item]
            "steps": {"type": "array", "items": {"$ref": "#/$defs/step"}, "minItems": 1},
            "unsupported": {"type": "array", "items": text},
            "result": {"type": ["object", "string"]},
            "require": require,
            "on_failure": on_failure,
        },
    }
    prop = {
        "type": "object",
        "additionalProperties": False,
        "required": ["query"],
        "properties": {
            "query": template,
            "parse": pattern,
            "verify": expr,
            "map": {"type": "object"},
            "scale": expr,
            "offset": expr,
            "value": expr,
            "null_when": expr,
            "timeout_s": timeout,
            "error_replies": {"type": "boolean"},
        },
    }
    ext_command = {
        "type": "object",
        "additionalProperties": False,
        "required": ["description"],
        "properties": {
            **command["properties"],  # type: ignore[dict-item]
            "description": text,
            "risk": {"enum": list(_RISKS)},
            "params": {"type": "object", "additionalProperties": {"$ref": "#/$defs/value"}},
            "result": {
                "type": "object",
                "additionalProperties": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["value", "type", "description"],
                    "properties": {
                        "value": expr,
                        "type": {"enum": list(_TYPES)},
                        "unit": text,
                        "description": text,
                    },
                },
            },
            "long_running": {"type": "boolean"},
            "idempotent": {"type": "boolean"},
            "allowed_while_busy": {"type": "boolean"},
            "always_confirm": {"type": "boolean"},
            "opt_in": {"type": "boolean"},
            "stop": {"type": "boolean"},
            "operator_checks": {"type": "array", "items": text},
        },
    }
    ext_property = {
        "type": "object",
        "additionalProperties": False,
        "required": ["description", "type", "query"],
        "properties": {
            **prop["properties"],  # type: ignore[dict-item]
            "description": text,
            "type": {"enum": list(_TYPES)},
            "unit": text,
            "enum": {"type": "array"},
        },
    }
    exchange = {
        "type": "array",
        "items": {
            "type": "array",
            "minItems": 2,
            "maxItems": 2,
            "prefixItems": [text, {"type": ["string", "null"]}],
        },
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://labmux.org/schemas/declarative-driver-1.json",
        "title": "labmux declarative driver (format 1)",
        "type": "object",
        "additionalProperties": False,
        "required": ["labmux_driver", "driver", "description", "capabilities"],
        "$defs": {"step": step, "value": value_schema, "option": option_schema},
        "properties": {
            "labmux_driver": {"const": FORMAT_VERSION},
            "driver": {"type": "string", "pattern": _DRIVER_RE.pattern},
            "vendor": text,
            "model": text,
            "description": text,
            "maturity": {
                "enum": ["experimental", "community", "verified"],
                "description": "The file's claim; it takes effect only when the loader is told to "
                "accept it (accept_maturity), otherwise the driver is experimental.",
            },
            "transport": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "kind": {"const": "stream"},
                    "types": {"type": "array", "items": text},
                    "defaults": {
                        "type": "object",
                        "additionalProperties": {"type": ["string", "number", "boolean"]},
                    },
                    "forbidden_in_values": text,
                    "max_reply_chars": {"type": "integer", "minimum": 16, "maximum": 65536},
                    "queries_end_with": text,
                },
            },
            "options": {"type": "object", "additionalProperties": {"$ref": "#/$defs/option"}},
            "state": {
                "type": "object",
                "additionalProperties": {"type": ["string", "number", "boolean", "null"]},
            },
            "identify": {
                "type": "object",
                "additionalProperties": False,
                "required": ["query", "parse"],
                "properties": {
                    "query": template,
                    "parse": pattern,
                    "expect": {"type": "object", "additionalProperties": text},
                    "timeout_s": timeout,
                },
            },
            "errors": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "replies": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["match", "message"],
                            "properties": {"match": pattern, "message": text, "codes": {"type": "object"}},
                        },
                    },
                    "after_command": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["query", "parse", "empty_when", "message"],
                        "properties": {
                            "query": template,
                            "parse": pattern,
                            "empty_when": expr,
                            "max_reads": {"type": "integer", "minimum": 1, "maximum": 50},
                            "message": text,
                            "codes": {"type": "object"},
                            "timeout_s": timeout,
                        },
                    },
                },
            },
            "capabilities": {"type": "array", "items": text},
            "properties": {"type": "object", "additionalProperties": prop},
            "commands": {"type": "object", "additionalProperties": command},
            "stop": {"type": "array", "items": {"$ref": "#/$defs/step"}, "minItems": 1},
            "limits": {
                "type": "object",
                "additionalProperties": {
                    "type": "object",
                    "additionalProperties": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "min": {"type": "number"},
                            "max": {"type": "number"},
                            "allowed": {"type": "array"},
                        },
                    },
                },
            },
            "risks": {"type": "object", "additionalProperties": {"enum": list(_RISKS)}},
            "escalations": {
                "type": "object",
                "additionalProperties": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["param", "risk"],
                        "properties": {
                            "param": text,
                            "above": {"type": "number"},
                            "below": {"type": "number"},
                            "equals": {},
                            "risk": {"enum": list(_RISKS)},
                            "reason": text,
                        },
                    },
                },
            },
            "extensions": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "commands": {"type": "object", "additionalProperties": ext_command},
                    "properties": {"type": "object", "additionalProperties": ext_property},
                },
            },
            "checks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["exchange"],
                    "properties": {
                        "call": text,
                        "read": text,
                        "stop": {"const": True},
                        "identify": {"const": True},
                        "params": {"type": "object"},
                        "options": {"type": "object"},
                        "state": {"type": "object"},
                        "exchange": exchange,
                        "value": {},
                        "result": {},
                        "error": text,
                        "state_after": {"type": "object"},
                    },
                },
            },
        },
    }


# ==============================================================================
# what a capability asks of a driver file


def _schema_words(schema: Mapping[str, Any]) -> str:
    """``number, rpm, > 0 to 10000`` - a parameter's or property's schema in a few words."""
    node: Mapping[str, Any] = schema
    nullable = False
    for key in ("anyOf", "oneOf"):
        if isinstance(schema.get(key), list):
            branches = [b for b in schema[key] if isinstance(b, Mapping)]
            nullable = any(b.get("type") == "null" for b in branches)
            others = [b for b in branches if b.get("type") != "null"]
            if len(others) == 1:
                node = {**schema, **others[0]}
    words = [str(node.get("type", "any"))]
    unit = schema.get("x-unit", node.get("x-unit"))
    if unit:
        words.append(str(unit))
    low = (
        f"> {node['exclusiveMinimum']}"
        if "exclusiveMinimum" in node
        else (f"{node['minimum']}" if "minimum" in node else None)
    )
    high = (
        f"< {node['exclusiveMaximum']}"
        if "exclusiveMaximum" in node
        else (f"{node['maximum']}" if "maximum" in node else None)
    )
    if low is not None and high is not None:
        words.append(f"{low} to {high}")
    elif low is not None:
        words.append(f"at least {low}" if not low.startswith(">") else low)
    elif high is not None:
        words.append(f"at most {high}" if not high.startswith("<") else high)
    if "enum" in node:
        words.append("one of " + ", ".join(str(v) for v in node["enum"]))
    if "default" in schema and schema["default"] is not None:
        words.append(f"default {schema['default']}")
    if nullable:
        words.append("may be null")
    return ", ".join(words)


def _first_paragraph(text: str) -> str:
    return " ".join(text.strip().split("\n\n", 1)[0].split())


def capability_outline(cap_id: str) -> str:
    """What a driver file must and may map for one capability, as text.

    ``python -m labmux.declarative spec CAP`` prints it.  Commands are listed
    with their parameters, properties with their type and unit, and the
    members a file must map are marked.
    """
    cap_cls = _capability_class(cap_id)
    lines: list[str] = []
    for klass in reversed(cap_cls.__mro__):
        if not is_capability_definition(klass):
            continue
        spec = capability_spec(klass)
        lines.append(f"{spec.id} ({spec.title}): {_first_paragraph(spec.description)}".rstrip())
        if spec.extends:
            lines.append(f"  extends: {', '.join(spec.extends)}")
        for name, cmd in sorted(spec.commands.items()):
            mark = "required" if name in spec.required else "optional"
            lines.append(f"  command {name} [{mark}, risk {cmd.risk.label}{', stop' if cmd.stop else ''}]")
            if cmd.description:
                lines.append(f"      {_first_paragraph(cmd.description)}")
            needed = set(cmd.params.get("required", ()))
            for pname, pnode in cmd.params.get("properties", {}).items():
                opt = "" if pname in needed else " (optional)"
                lines.append(f"      param {pname}: {_schema_words(pnode)}{opt}")
            for rname, rnode in (cmd.result or {}).get("properties", {}).items():
                lines.append(f"      result {rname}: {_schema_words(rnode)}")
        for name, prop_spec in sorted(spec.properties.items()):
            mark = "required" if name in spec.required else "optional"
            lines.append(f"  property {name} [{mark}]: {_schema_words(prop_spec.schema)}")
            if prop_spec.description:
                lines.append(f"      {_first_paragraph(prop_spec.description)}")
    return "\n".join(lines) + "\n"


# ==============================================================================
# command line


_USAGE = """usage: python -m labmux.declarative check FILE [FILE ...]
       python -m labmux.declarative spec CAPABILITY
       python -m labmux.declarative schema

  check   load each driver file, report every problem, then replay its checks:
  spec    what a driver file maps for a capability (commands, parameters, properties)
  schema  the JSON Schema of the driver file format
"""


def main(argv: Sequence[str] | None = None) -> int:
    """The ``python -m labmux.declarative`` command line; returns the exit status."""
    import json

    args = list(sys.argv[1:] if argv is None else argv)
    out = sys.stdout
    if not args or args[0] in ("-h", "--help", "help"):
        out.write(_USAGE)
        return 0 if args else 2
    action, rest = args[0], args[1:]
    if action == "schema" and not rest:
        out.write(json.dumps(driver_json_schema(), indent=2) + "\n")
        return 0
    if action == "spec" and len(rest) == 1:
        try:
            out.write(capability_outline(rest[0]))
        except ConfigurationError as exc:
            out.write(f"error: {exc.message}\n" + (f"hint: {exc.hint}\n" if exc.hint else ""))
            return 1
        return 0
    if action == "check" and rest:
        status = 0
        for path in rest:
            try:
                cls = load_driver_file(path)
            except ConfigurationError as exc:
                out.write(f"{exc.message.rstrip()}\nhint: {exc.hint}\n" if exc.hint else exc.message + "\n")
                status = 1
                continue
            for warning in getattr(cls, "definition_warnings", ()):
                out.write(f"warning: {warning}\n")
            results = asyncio.run(run_checks(cls))
            for result in results:
                out.write(f"{result}\n")
            failed = sum(1 for r in results if not r.passed)
            out.write(f"{path}: loaded; {len(results) - failed} of {len(results)} checks passed\n")
            if failed:
                status = 1
        return status
    out.write(_USAGE)
    return 2


if __name__ == "__main__":
    # Run the module's own copy, so that classes are the ones the rest of labmux imports.
    from labmux.declarative import main as _main

    raise SystemExit(_main())
