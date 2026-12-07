"""Mettler-Toledo balances over MT-SICS, levels 0 and 1 - with an emulator of the balance.

**Nobody has run this driver against a balance.**  It was written from the
protocol notes F10-F16 and F31 - section "Protocol notes" of
``docs/drivers/mettler-sics.md``, which says what each rests on: hardware-tested
open-source drivers and manual text relayed second-hand, since no Mettler-Toledo
manual could be opened.  It is tested against
:class:`MtSicsEmulator`, which was written from the same description, so a
misreading shared by both would not show.  ``docs/drivers/mettler-sics.md``
lists what the first person with a balance must check.

How the protocol is used (the numbers of those notes in brackets):

* Requests are upper-case ASCII ending in CR LF; replies are lines ending in
  CR LF of the form ``<ID> <status> [fields]`` [F10, F11].  Every request this
  driver can send is a constant below (``_SI``, ``_S``, ...): nothing a caller
  passes ever reaches the wire, because no command here takes a parameter that
  is sent to the balance.
* A reply must start with the ID of its request (``SI`` is answered with
  ``S``) [F11].  A line with another ID is a late or unsolicited reply: it is
  discarded and the command fails - it is never reinterpreted.  So is an
  ``S D`` line after ``S``, which ``S`` is never answered with [F12].  The bare
  lines ``ES``, ``ET`` and ``EL`` carry no ID and answer whatever was sent [F13].
  Lines have no checksum and no sequence number, so an extra line that does
  carry the expected ID (a print-key line during a weight read) cannot be told
  from the reply; the documentation page says what follows from that.
* The status character decides [F11, F13]: ``S`` stable, ``D`` dynamic,
  ``A`` done, ``B`` more lines follow, ``I`` not executable now, ``L`` bad
  parameter, ``+`` / ``-`` over- / underload or out of range.  Over- and
  underload are errors, never numbers.
* ``S``, ``Z`` and ``T`` wait on the balance until it is stable, so they get
  a long time limit; everything else gets a short one [F15].  The limit is
  for one reply line: each further line of a list (``I0``) gets it anew,
  because at 9600 baud a list of a hundred commands alone takes over a second;
  the list as a whole gets ten times the limit.
* One exchange at a time [F10].  An exchange that ends without its own reply
  (timeout, cancellation, garbled or foreign line) leaves a reply possibly
  still on its way, so the next exchange first waits - bounded - for that
  late reply and throws it away [F15, F31]; the transport then resynchronises
  as after any exchange that was cut short (it waits for ``resync_settle_s``
  of silence before it writes), which costs that much more and catches
  nothing the catch-up has not already read.  If the abandoned request was a
  tare or a zero, the error says that it is not known whether the balance
  acted: it keeps waiting for stability and may still do it.
* ``@`` (reset) is never sent: it may clear the tare [F15 (a)], and nothing
  here needs it.  Settings commands (``M..``) are not offered [F12].

Weights are converted to grams from the unit the balance reports, by moving
the decimal point of the text the balance sent (no binary rounding on the
way); a unit this driver does not know is refused rather than guessed, and so
is a value that is not a plain decimal of a plausible length.

Not implemented: streaming (``SIR``, ``SR``), the immediate variants ``ZI`` and
``TI``, presetting or clearing the tare (``TA <value>``, ``TAC``), ``C``
(cancel), display and key commands, adjustment, and the MA-series statuses
``M`` / ``N`` (below minimum weight), which are refused.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, ClassVar, Final

from pydantic import BaseModel, ConfigDict, Field

from labmux.capabilities.weighing import Weighing, WeightReading
from labmux.device import Device
from labmux.errors import (
    CommandTimeoutError,
    CommunicationError,
    DeviceBusyError,
    DeviceError,
    LabmuxError,
    NotSupportedError,
)
from labmux.model import Maturity
from labmux.transports.base import StreamTransport
from labmux.transports.emulated import EmulatedTransport, Emulator

__all__ = ["MtSicsBalance", "MtSicsEmulatedTransport", "MtSicsEmulator", "MtSicsOptions"]


# ---------------------------------------------------------------------------
# what goes on the wire


_CRLF: Final = b"\r\n"


@dataclass(frozen=True)
class _Request:
    """One request this driver can send.  There is no other way to reach the wire."""

    #: The command as the balance's ``I0`` list names it.
    name: str
    #: The exact bytes sent [F10: "Each command must be closed by CRLF"].
    wire: bytes
    #: The ID the reply starts with [F11].
    reply_id: str
    #: Whether the balance waits for a stable weight before answering [F12, F15].
    waits_for_stability: bool = False
    #: What the command changes on the balance, as "<has done it>, <the property that shows it>";
    #: empty for a query.  When such an exchange ends without its own reply the
    #: balance may still act, and the error has to say so.
    effect: tuple[str, str] | None = None
    #: Statuses that cannot answer this request although the line carries its reply
    #: ID.  ``S`` is answered ``S S``, ``S I``, ``S +`` or ``S -`` [F12]; an ``S D``
    #: line after it comes from a stream or the print key [F16 (5)], and the reply
    #: proper is still to come.
    never: str = ""


_I0 = _Request("I0", b"I0\r\n", "I0")  # list of implemented commands [F12]
_I2 = _Request("I2", b"I2\r\n", "I2")  # balance type and capacity
_I3 = _Request("I3", b"I3\r\n", "I3")  # software version
_I4 = _Request("I4", b"I4\r\n", "I4")  # serial number
_S = _Request("S", b"S\r\n", "S", waits_for_stability=True, never="D")  # stable weight
_SI = _Request("SI", b"SI\r\n", "S")  # weight now, stable or not; also ends an SIR stream [F15]
_Z = _Request("Z", b"Z\r\n", "Z", waits_for_stability=True, effect=("set a new zero", "weight_g"))
_T = _Request("T", b"T\r\n", "T", waits_for_stability=True, effect=("tared", "tare_weight_g"))  # level 1
_TA = _Request("TA", b"TA\r\n", "TA")  # tare weight query (level 1)

#: Decimal places to shift for the units a weight reply may carry: grams =
#: value * 10**shift.  Others are refused: the balance can be set to units
#: whose spelling on the wire is not known here.
_DECIMAL_SHIFT: Final[Mapping[str, int]] = {"g": 0, "mg": -3, "kg": 3}
#: Longest value text accepted.  The weight field is 10 characters wide [F11];
#: what a balance does with a value that does not fit is not documented, so a
#: few more are tolerated - but not a run of digits that float() would turn
#: into infinity or silently round.
_MAX_VALUE_CHARS: Final = 15

#: Fatal weigh-module errors, ``S S Error <code><trigger>`` [F11, APW manual 2.1.3.3].
_HARDWARE_ERRORS: Final[Mapping[str, str]] = {
    "1": "boot error",
    "2": "brand error",
    "3": "checksum error",
    "9": "option fail",
    "10": "EEPROM error",
    "11": "device mismatch",
    "12": "hot plug out",
    "14": "weigh module / electronics mismatch",
    "15": "adjustment needed",
}

_STATUSES: Final = frozenset("ABSDIL+-MN")
_ID = re.compile(r"[A-Z][A-Z0-9]*|@")
# A field is a double-quoted string (which may contain spaces) or a run of other
# characters; fields are separated by one or more spaces (weights are padded) [F11].
_FIELD = re.compile(r' +(?:"(?P<quoted>[^"]*)"|(?P<bare>[^ "]+))')
# A plain decimal: optional sign, digits, optional point.  No exponent, no
# "nan" or "inf" - float() would accept those, the balance never sends them.
_DECIMAL = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)")
# Most lines read while catching up after a lost exchange: a bound that keeps
# a babbling line from hanging us.
_MAX_LINES: Final = 200
# Most lines a multi-line reply (I0) may have.  The one balance for which a
# figure exists lists 62 commands [F10], and the source it comes from counts 194
# in the whole command set; the bound is there for a line that never stops, not
# for a long list.
_MAX_LIST_LINES: Final = 1000
# ... and the most time it may take, in units of the limit for one line: 20 s
# with the default 2 s, where 1000 lines at 9600 baud take about 15 s.
_LIST_PATIENCE: Final = 10
# Unsolicited lines tolerated while connecting only (a power-on I4 line, a
# stream left running by other software) [F15: "skipping at most about 5"].
_CONNECT_SKIP: Final = 5


@dataclass(frozen=True)
class _Reply:
    """One parsed reply line."""

    raw: str
    ident: str
    #: ``None`` for the bare error lines ES, ET and EL [F11].
    status: str | None
    fields: tuple[str, ...] = ()
    quoted: tuple[bool, ...] = ()

    @property
    def code(self) -> str:
        """The ID and status, e.g. ``"S +"``, for error details."""
        return self.ident if self.status is None else f"{self.ident} {self.status}"


def _parse(raw: bytes) -> _Reply:
    """Parse one reply line (terminator included) or raise :class:`CommunicationError`."""
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        raise CommunicationError(
            f"the balance sent bytes that are not ASCII: {raw!r}",
            hint="Garbage like this usually means a wrong baud rate or framing; MT-SICS uses "
            "9600 baud, 8 data bits, no parity, 1 stop bit unless the balance was set otherwise. "
            "A unit with a non-ASCII letter (micrograms) looks like this too: set the balance's "
            "host unit to g, mg or kg.",
        ) from None
    # XON / XOFF may be interleaved when the balance uses software handshake [F10].
    line = text.removesuffix("\r\n").replace("\x11", "").replace("\x13", "").rstrip(" ")
    if any(not " " <= char <= "~" for char in line):
        # A NUL or a stray CR inside a line is noise, not a field: without this
        # check it would end up in a "unit" and be reported as a setting to change.
        raise CommunicationError(
            f"the balance sent a line with control characters in it: {line!r}",
            hint="The line was garbled; it was discarded and nothing was concluded from it. "
            "Check the cable and the line settings (9600 8N1), then retry.",
        )
    if line in ("ES", "ET", "EL"):
        return _Reply(line, line, None)
    ident, _, rest = line.partition(" ")
    status, _, rest = rest.partition(" ")
    fields: list[str] = []
    quoted: list[bool] = []
    position = 0
    rest = " " + rest if rest else ""
    for match in _FIELD.finditer(rest):
        if match.start() != position:
            break
        fields.append(match["bare"] if match["quoted"] is None else match["quoted"])
        quoted.append(match["quoted"] is not None)
        position = match.end()
    if not _ID.fullmatch(ident) or status not in _STATUSES or position != len(rest):
        raise CommunicationError(
            f"the balance sent a line that is not an MT-SICS reply: {line!r}",
            hint="It was discarded and nothing was concluded from it. Check that the balance's "
            "interface is set to MT-SICS (host mode), not to a printer protocol, then retry.",
        )
    return _Reply(line, ident, status, tuple(fields), tuple(quoted))


def _is_weight_text(value: str) -> bool:
    """Whether ``value`` is a plain decimal of a length a balance sends [F11]."""
    return len(value) <= _MAX_VALUE_CHARS and _DECIMAL.fullmatch(value) is not None


def _grams(reply: _Reply, value: str, unit: str) -> float:
    """Convert a weight field and unit field to grams."""
    if not _is_weight_text(value):
        raise CommunicationError(
            f"the balance's reply {reply.raw[:60]!r} has no readable weight",
            hint="The line was garbled or cut short; nothing was concluded from it. Retry.",
        )
    if unit not in _DECIMAL_SHIFT:
        raise DeviceError(
            f"the balance reports weights in {unit!r}, a unit this driver does not convert",
            device_code=reply.code,
            hint="Set the balance's host unit to g, mg or kg (balance menu, interface settings).",
        )
    # Shift the decimal point of the text the balance sent, then convert once:
    # float("8.2") * 0.001 is 0.008199999999999999, which the balance never said.
    # Adding 0.0 turns the "-0.00" of a rounded small negative value into plain zero.
    return float(Decimal(value).scaleb(_DECIMAL_SHIFT[unit])) + 0.0


def _fault(reply: _Reply) -> DeviceError | None:
    """The error for ``Error <code><trigger>`` in place of a weight value, else ``None`` [F11]."""
    if len(reply.fields) != 2 or reply.fields[0] != "Error" or any(reply.quoted):
        return None
    # <code><trigger>: the last character says where it was raised, 't' = terminal.
    code, trigger = reply.fields[1][:-1], reply.fields[1][-1:]
    where = "the terminal" if trigger == "t" else "the weighing electronics"
    return DeviceError(
        f"the balance reports a fault instead of a weight: error {reply.fields[1]} "
        f"({_HARDWARE_ERRORS.get(code, 'meaning not known to this driver')}, raised by {where})",
        device_code=reply.raw,
        hint="This needs a person at the balance: see the error list in its manual. "
        "Do not retry until the balance shows a weight again.",
    )


def _weighed(reply: _Reply, what: str) -> tuple[float, bool]:
    """``(grams, stable)`` from a weight reply (``S``, ``SI``) - or the error it reports."""
    status = reply.status
    if status in ("S", "D"):
        fault = _fault(reply)
        if fault is not None:
            raise fault
        if len(reply.fields) != 2 or any(reply.quoted):
            raise CommunicationError(
                f"the balance's reply {reply.raw[:60]!r} to {what} does not have the form '<value> <unit>'",
                hint="The line was garbled or cut short; nothing was concluded from it. Retry.",
            )
        return _grams(reply, *reply.fields), status == "S"
    if status == "+":
        raise DeviceError(
            "the balance is overloaded (or above the upper limit of the operation)",
            device_code=reply.code,
            hint="Remove load from the pan. No weight was read.",
        )
    if status == "-":
        raise DeviceError(
            "the balance reports underload: below its lower limit, or the weighing pan is not in place",
            device_code=reply.code,
            hint="Check that the pan is seated correctly and nothing is pressing it upward, "
            "then zero the balance with an empty pan. No weight was read.",
        )
    if status in ("M", "N"):
        raise DeviceError(
            "the load is below the minimum weight set on the balance; the reading would not meet "
            "the accuracy the minimum weight stands for",
            device_code=reply.code,
            hint="Weigh a larger quantity. This driver does not return readings below the minimum weight.",
        )
    raise _not_done(reply, what)


def _not_done(reply: _Reply, what: str) -> LabmuxError:
    """The error for a status that means the command was not carried out (``I``, ``L``, anything unknown)."""
    if reply.status == "I":
        return DeviceBusyError(
            f"the balance cannot execute {what} at present (it answered {reply.code!r})",
            hint="It is busy with another command, or did not become stable within its own time "
            "limit. Keep the pan still (close the draft shield), then retry.",
            details={"device_code": reply.code},
        )
    if reply.status == "L":
        return DeviceError(
            f"the balance rejected {what} as a logical error / wrong parameter (it answered {reply.code!r})",
            device_code=reply.code,
            hint="This driver sends no parameters with this command; report the reply with the "
            "balance model to the driver's author.",
        )
    return DeviceError(
        f"the balance answered {what} with {reply.raw!r}, which this driver does not expect",
        device_code=reply.code,
        hint="Nothing was concluded from this reply; it is not known whether the balance acted. "
        "Report it with the balance model to the driver's author.",
    )


def _refusal(reply: _Reply, request: _Request) -> LabmuxError:
    """The error for a bare ``ES`` / ``ET`` / ``EL`` reply [F13]."""
    if reply.ident == "ES":
        return NotSupportedError(
            f"the balance does not know the command {request.name!r} (it answered ES)",
            hint="This model or its current interface setting does not implement it. Nothing was done.",
        )
    if reply.ident == "ET":
        return CommunicationError(
            f"the balance received {request.name!r} damaged (it answered ET: transmission error)",
            hint="Nothing was done. Retry once; if it repeats, check the cable and the line settings "
            "(9600 8N1, handshake).",
        )
    return DeviceError(
        f"the balance cannot execute {request.name!r} (it answered EL: logical error)",
        device_code="EL",
        hint="The balance is in a state that does not allow this (a menu open, an application "
        "running). A person should look at the balance's display.",
    )


def _silence(request: _Request, limit_s: float, lines: int) -> CommandTimeoutError:
    """The error for a reply that did not come, or stopped after ``lines`` lines, within the limit."""
    if lines:
        return CommandTimeoutError(
            f"the balance's reply to {request.name!r} was still incomplete after {lines} line(s) "
            f"when its time ran out ({limit_s:g} s for a line, {_LIST_PATIENCE} times that for all of it)",
            hint="The reply stopped half-way or does not end, so nothing was concluded from it. "
            "Check the cable and what is connected to this port, then retry.",
        )
    if request.waits_for_stability:
        hint = (
            "Most likely the load did not settle in time (draft, vibration, something still "
            "moving on the pan). If the balance does not answer anything at all, check power, "
            "cable and that its interface is set to MT-SICS (host mode) at 9600 8N1."
        )
    else:
        hint = (
            "Check that the balance is powered, connected and set to MT-SICS (host mode) at "
            "9600 baud, 8 data bits, no parity, 1 stop bit."
        )
    return CommandTimeoutError(f"the balance did not answer {request.name!r} within {limit_s:g} s", hint=hint)


def _unconfirmed(exc: CommunicationError, done: str, shown_by: str) -> CommunicationError:
    """``exc`` for a tare or zero, saying what nobody can know at that point: whether the balance did it.

    Same class as ``exc``, so a timeout stays a timeout.
    """
    return type(exc)(
        f"{exc.message}; it is not known whether the balance {done}",
        hint="The balance waits for a stable weight before it acts and may still do so after this "
        f"error. Read {shown_by} to see what it did before relying on it, then repeat the command "
        f"if needed. {exc.hint or ''}".rstrip(),
        details=exc.details,
    )


# ---------------------------------------------------------------------------
# the driver


class MtSicsOptions(BaseModel):
    """Options of :class:`MtSicsBalance`."""

    model_config = ConfigDict(extra="forbid")

    #: Time limit for commands the balance answers at once (``SI``, ``I0``-``I4``, ``TA``) [F15: 2 s].
    immediate_timeout_s: float = Field(default=2.0, gt=0, le=30)
    #: Time limit for ``tare`` and ``zero``, which wait until the balance is
    #: stable [F15: 60 s; the balance's own stability limit is about 30 s].  Also
    #: how long the reply to an abandoned ``S``, ``Z`` or ``T`` is waited for
    #: before the next command is sent - so do not set it below the time the
    #: balance itself waits for stability.
    settle_timeout_s: float = Field(default=60.0, gt=0, le=600)
    #: Capacity in grams, from the data plate.  Unset: taken from the ``I2`` reply.
    capacity_g: float | None = Field(default=None, gt=0, le=1_000_000)
    #: Readability (scale interval d) in grams, from the data plate.  MT-SICS
    #: levels 0 and 1 do not report it; unset, the device has no ``readability_g``.
    readability_g: float | None = Field(default=None, gt=0, le=1_000)
    #: Simulation only: how much faster than real time the emulated balance settles.
    time_scale: float = Field(default=1.0, gt=0, le=100_000)


@dataclass
class _Outstanding:
    """A reply that may still be on its way after an exchange was abandoned."""

    reply_id: str
    deadline: float
    #: Statuses that are not the awaited reply (see ``_Request.never``), besides ``B``.
    never: str = ""


class MtSicsBalance(Device, Weighing):
    """Mettler-Toledo balance over MT-SICS levels 0 and 1. Experimental: tested against an emulator only.

    Reads the weight (settled or live), tares and zeroes.  Identifies the
    balance by serial number (``I4``), type and capacity (``I2``) and software
    version (``I3``), so a lab configuration can pin the serial number.
    """

    driver = "mettler.sics_balance"
    vendor = "Mettler-Toledo"
    model = "MT-SICS balance (levels 0 and 1)"
    maturity = Maturity.EXPERIMENTAL
    transport_kind = "stream"
    Options: ClassVar[type[BaseModel]] = MtSicsOptions
    #: What on_connect does to the balance, shown before anyone connects (describe_device).
    connect_effects: ClassVar[str] = (
        "sends SI first, which ends a weight stream (SIR) that other software may have left running; "
        "otherwise it only reads the balance's identity, capacity and command list"
    )
    #: Line settings [F10]: 9600 8N1, CR LF both ways, no handshake.  Some manuals
    #: give XON/XOFF as the factory handshake; the hardware-tested drivers use none.
    #: Stray XON / XOFF bytes are dropped from replies either way.
    transport_defaults: ClassVar[Mapping[str, Any]] = {
        "baudrate": 9600,
        "bytesize": 8,
        "parity": "N",
        "stopbits": 1,
        "xonxoff": False,
        "rtscts": False,
        "write_termination": "\r\n",
        "read_termination": "\r\n",
        "encoding": "ascii",
        "timeout_s": 2.0,
    }

    options: MtSicsOptions
    transport: StreamTransport

    def setup(self) -> None:
        self._outstanding: _Outstanding | None = None
        #: Foreign lines that may still be skipped; above zero only while connecting.
        self._skips_left = 0
        #: Commands the balance listed in its ``I0`` reply; ``None`` if it did not answer I0.
        self._implemented: frozenset[str] | None = None
        self._identity: dict[str, Any] = {}
        self._capacity_from_i2: float | None = None
        if self.options.readability_g is None:
            # MT-SICS levels 0/1 cannot report readability, so without the data
            # plate value the device simply does not offer the property.
            self.remove_property("readability_g")

    @classmethod
    def simulator(cls, options: BaseModel) -> StreamTransport:
        """An emulated balance (:class:`MtSicsEmulator`), settling ``time_scale`` times faster."""
        scale = options.time_scale if isinstance(options, MtSicsOptions) else 1.0
        return MtSicsEmulatedTransport(MtSicsEmulator(time_scale=scale))

    # -- talking to the balance ------------------------------------------

    async def _exchange(self, request: _Request, limit_s: float) -> list[_Reply]:
        """Send ``request`` and return its reply lines (several for ``B`` ... ``A``).

        ``limit_s`` is the time allowed for a reply line.  Holds the transport
        for the whole exchange.  A bare ``ES`` / ``ET`` / ``EL`` is raised
        here; every other status is for the caller to judge.  If the exchange
        ends without its own reply for any reason - timeout, cancellation, a
        garbled or foreign line - the reply is recorded as outstanding so that
        the next exchange waits for it first, and for a tare or zero the error
        says that it is not known whether the balance acted.
        """
        if not self.transport.is_open:
            # Said here, before anything is recorded as outstanding: nothing was sent.
            raise CommunicationError(
                f"{request.name!r} was not sent: the connection to the balance is not open",
                hint="An operator must reconnect the device (check power and cabling first).",
            )
        async with self.transport.exclusive():
            try:
                await self._catch_up()
            except CommunicationError as exc:
                # The line failed while an earlier reply was awaited.  One thing is known
                # then: this request never went out.  Say so, rather than leave a tare in doubt.
                raise CommunicationError(
                    f"{request.name!r} was not sent: {exc.message}",
                    hint=exc.hint or "An operator must reconnect the device (check power and cabling first).",
                    details=exc.details,
                ) from exc
            sent = time.monotonic()
            try:
                replies = await self._read_reply(request, limit_s)
            except BaseException as exc:
                # How long the balance may still take to answer: its own stability
                # limit for S / Z / T (settle_timeout_s covers it [F15]), the command's
                # limit otherwise - not the caller's patience, or a read abandoned
                # with timeout_s=600 would block the balance for ten minutes.
                window = self.options.settle_timeout_s if request.waits_for_stability else limit_s
                late = max(sent + window, time.monotonic() + self.options.immediate_timeout_s)
                self._outstanding = _Outstanding(request.reply_id, late, request.never)
                if isinstance(exc, CommunicationError) and request.effect is not None:
                    raise _unconfirmed(exc, *request.effect) from None
                raise
        if replies[-1].status is None:
            raise _refusal(replies[-1], request)
        return replies

    async def _read_reply(self, request: _Request, limit_s: float) -> list[_Reply]:
        replies: list[_Reply] = []
        started = time.monotonic()
        deadline = started + limit_s
        try:
            # query() drops whatever arrived unasked before writing [F15: "on connect flush"].
            raw = await self.transport.query(request.wire, terminator=_CRLF, timeout_s=limit_s)
            while True:
                reply = _parse(raw)
                if reply.status is None:  # ES / ET / EL answer whatever was sent
                    return [reply]
                if reply.ident == request.reply_id and reply.status not in request.never:
                    replies.append(reply)
                    if reply.status != "B":
                        return replies
                    if len(replies) >= _MAX_LIST_LINES:
                        raise CommunicationError(
                            f"the balance's reply to {request.name!r} did not end after "
                            f"{_MAX_LIST_LINES} lines",
                            hint="Something on the line keeps sending. Nothing was concluded from it; "
                            "check what is connected to this port.",
                        )
                    # More lines follow: each gets the limit anew.  One limit for a whole
                    # list would fail on length alone - a line takes about 15 ms at 9600 baud.
                    # The list as a whole is bounded too, so a line that dribbles cannot hold us.
                    deadline = min(time.monotonic() + limit_s, started + _LIST_PATIENCE * limit_s)
                elif self._skips_left > 0:
                    self._skips_left -= 1  # while connecting only; the limit is not renewed
                else:
                    raise CommunicationError(
                        f"expected the reply to {request.name!r}, got {reply.raw[:60]!r}, which belongs "
                        "to another command",
                        hint="A late or unsolicited line was on the wire. It was discarded and nothing "
                        "was concluded from it; the line is resynchronised before the next command. Retry.",
                    )
                # Past the deadline only a line that is already there is still taken.
                remaining = max(deadline - time.monotonic(), 0.001)
                raw = await self.transport.read_until(_CRLF, timeout_s=remaining)
        except CommandTimeoutError:
            # Named after the command and its limit, not the transport's "read: no response".
            raise _silence(request, limit_s, len(replies)) from None

    async def _catch_up(self) -> None:
        """Wait for, and discard, the reply to an abandoned exchange [F15, F31].

        Bounded by the time that reply could still take; if it never comes,
        the balance has given up on it and the line is quiet again.
        """
        outstanding = self._outstanding
        if outstanding is None:
            return
        for _ in range(_MAX_LINES):
            remaining = outstanding.deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                raw = await self.transport.read_until(_CRLF, timeout_s=remaining)
            except CommandTimeoutError:
                break
            try:
                reply = _parse(raw)
            except CommunicationError:
                continue
            if reply.status is None:
                break
            if reply.ident == outstanding.reply_id and reply.status not in "B" + outstanding.never:
                break
        # Only reached when catching up ended normally: a cancellation leaves the record in place.
        self._outstanding = None

    def _supports(self, request: _Request) -> None:
        if self._implemented is not None and request.name not in self._implemented:
            raise NotSupportedError(
                f"this balance does not implement {request.name!r} (it is not in the balance's I0 list)",
                hint="Nothing was sent. The balance's own command list is taken at its word; a model "
                "that offers only MT-SICS level 0 has no tare commands.",
            )

    # -- connecting --------------------------------------------------------

    async def on_connect(self) -> None:
        """End a stream left running, then read identity, capacity and command list.

        ``SI`` comes first because it ends an ``SIR`` stream that other software
        may have left running [F15].  A stream line cannot be told from the
        reply to ``SI`` (both start with ``S``), so the real reply, or one more
        stream line [F16 (5)], may arrive while the next command is already
        out; a power-on ``I4 A`` line [F15 (g)] may arrive at any point.  While
        connecting - and only then - up to ``_CONNECT_SKIP`` such foreign lines
        in total are skipped instead of failing the exchange.  The identity is
        still taken only from lines that carry the ID that was asked for.

        What an earlier connection learned is forgotten first: if this one
        fails half-way, the device must not go on reporting the capacity and
        command list of a balance that may no longer be the one on the line.
        """
        immediate = self.options.immediate_timeout_s
        self._identity = {}
        self._capacity_from_i2 = None
        self._implemented = None
        self._skips_left = _CONNECT_SKIP
        try:
            await self._exchange(_SI, immediate)
            serial = _quoted_text(await self._exchange(_I4, immediate), "I4")
            self._identity = {"serial": serial}
            model, self._capacity_from_i2 = _type_and_capacity(
                _quoted_text(await self._exchange(_I2, immediate), "I2")
            )
            self._identity["model"] = model
            with contextlib.suppress(NotSupportedError):  # I3 is informative only
                self._identity["firmware"] = _quoted_text(await self._exchange(_I3, immediate), "I3")
            try:
                self._implemented = _command_list(await self._exchange(_I0, immediate))
            except NotSupportedError:
                self._implemented = None  # try commands and let the balance say ES
        finally:
            self._skips_left = 0

    async def identify(self) -> dict[str, Any]:
        """``serial`` (I4), ``model`` (I2) and ``firmware`` (I3) as the balance reported them."""
        return dict(self._identity)

    # -- the capability ------------------------------------------------------

    async def read_weight(self, stable_only: bool = True, timeout_s: float = 15.0) -> WeightReading:
        """Read the weight: ``S`` (waits for stability, up to ``timeout_s``) or ``SI`` (at once)."""
        if not stable_only:
            grams, stable = _weighed((await self._exchange(_SI, self.options.immediate_timeout_s))[0], "SI")
            return WeightReading(weight_g=grams, is_stable=stable)
        try:
            reply = (await self._exchange(_S, timeout_s))[0]
        except CommandTimeoutError:
            raise CommandTimeoutError(
                f"the balance did not report a stable weight within {timeout_s:g} s",
                hint="The load is still moving (draft, vibration, evaporation). Read with "
                "stable_only=false for the current value, or retry with a longer timeout_s. The "
                "balance may still answer the abandoned request; the next command waits for that.",
            ) from None
        if reply.status == "I":  # the balance's own stability limit ran out first [F13]
            raise CommandTimeoutError(
                "the balance gave up waiting for a stable weight (it answered 'S I')",
                hint="The load is not settling, or the balance was busy. Read with stable_only=false "
                "for the current value, or reduce draft and vibration and retry.",
                details={"device_code": "S I"},
            )
        grams, stable = _weighed(reply, "S")
        assert stable  # an 'S D' line is not a reply to 'S' and fails the exchange (see _S)
        return WeightReading(weight_g=grams, is_stable=True)

    async def tare(self) -> None:
        """Send ``T``: the balance waits until stable, then stores the load as tare."""
        self._supports(_T)
        reply = (await self._exchange(_T, self.options.settle_timeout_s))[0]
        if reply.status in ("+", "-"):
            raise DeviceError(
                f"the balance refused to tare: the load is outside its taring range ({reply.code!r})",
                device_code=reply.code,
                hint="Nothing was tared. Check what is on the pan and that the pan is in place.",
            )
        if reply.status != "S":
            raise _not_done(reply, "T")
        fault = _fault(reply)
        if fault is not None:
            raise fault
        # 'T S <tare value> <unit>' [F12].  The value is not used, so a unit this driver
        # cannot convert does not turn a tare the balance reported into a failure - but
        # the line must have that form, or it was garbled and proves nothing.
        if len(reply.fields) != 2 or any(reply.quoted) or not _is_weight_text(reply.fields[0]):
            raise CommunicationError(
                f"the balance's reply {reply.raw[:60]!r} to T does not have the form "
                "'T S <tare value> <unit>'",
                hint="The line was garbled or cut short, so it does not prove that the balance tared. "
                "Read tare_weight_g to see what it did, then tare again if needed.",
            )

    async def zero(self) -> None:
        """Send ``Z``: the balance waits until stable, then sets zero."""
        reply = (await self._exchange(_Z, self.options.settle_timeout_s))[0]
        if reply.status == "A" and not reply.fields:
            return
        if reply.status in ("+", "-"):
            raise DeviceError(
                f"the balance refused to zero: the load is outside its zero-setting range ({reply.code!r})",
                device_code=reply.code,
                hint="Nothing was zeroed. Empty the pan (or tare instead, if a container should stay on it).",
            )
        raise _not_done(reply, "Z")

    async def weight_g(self) -> float:
        """The live net weight (``SI``)."""
        grams, _ = _weighed((await self._exchange(_SI, self.options.immediate_timeout_s))[0], "SI")
        return grams

    async def weight_stable(self) -> bool:
        """Whether the live reading is settled (status of ``SI``)."""
        _, stable = _weighed((await self._exchange(_SI, self.options.immediate_timeout_s))[0], "SI")
        return stable

    async def tare_weight_g(self) -> float:
        """The stored tare (``TA``)."""
        self._supports(_TA)
        reply = (await self._exchange(_TA, self.options.immediate_timeout_s))[0]
        if reply.status != "A":
            raise _not_done(reply, "TA")  # 'TA I': busy, retryable [F12, F13]
        if len(reply.fields) != 2 or any(reply.quoted):
            raise CommunicationError(
                f"the balance's reply to TA is not a tare weight: {reply.raw[:60]!r}",
                hint="Nothing was concluded from it. Retry.",
            )
        return _grams(reply, *reply.fields)

    async def capacity_g(self) -> float:
        """Capacity from the options, else from the balance's ``I2`` reply."""
        capacity = self.options.capacity_g or self._capacity_from_i2
        if capacity is None:
            raise NotSupportedError(
                "the balance's capacity is not known: its I2 reply did not state it in a form this "
                "driver reads, or the last connection attempt did not get as far as I2",
                hint="Set options.capacity_g from the balance's data plate.",
            )
        return capacity

    async def readability_g(self) -> float:
        """Readability from the options (MT-SICS levels 0 and 1 do not report it)."""
        assert self.options.readability_g is not None  # setup() removes the property otherwise
        return self.options.readability_g

    async def stop(self) -> None:
        """Nothing to stop: a balance does not move, heat or dispense.

        Sends nothing on purpose.  The only command that interrupts the balance
        is ``@``, and it may clear the tare [F15 (a)] - a stop must not change
        what the next weighing means.  A request the balance is still working on
        (``S``, ``Z``, ``T`` waiting for stability) is left to finish; its reply
        is recorded as outstanding, and the next exchange waits for it and
        discards it, so the line stays in a known state.
        """


def _quoted_text(replies: list[_Reply], what: str) -> str:
    """The single quoted field of an ``I2`` / ``I3`` / ``I4`` reply."""
    reply = replies[0]
    if reply.status in ("I", "L") and not reply.fields:
        raise _not_done(reply, what)  # '<ID> I': understood, not executable now [F13]
    if reply.status != "A" or reply.quoted != (True,) or not reply.fields[0].strip():
        raise CommunicationError(
            f"the balance's reply to {what} is not of the form '{what} A \"<text>\"': {reply.raw!r}",
            hint="Is this an MT-SICS balance set to host mode? Nothing was concluded from the reply.",
        )
    return reply.fields[0].strip()


def _type_and_capacity(text: str) -> tuple[str, float | None]:
    """Split the I2 text ``"<type> <capacity> <unit>"``; the type may contain spaces [F12].

    The capacity is ``None`` - unknown, to be given in the options - unless the
    text ends in a plain positive decimal and a unit this driver converts.
    """
    words = text.split()
    if len(words) >= 3 and _is_weight_text(words[-2]) and words[-1] in _DECIMAL_SHIFT:
        capacity = float(Decimal(words[-2]).scaleb(_DECIMAL_SHIFT[words[-1]]))
        if capacity > 0:
            return " ".join(words[:-2]), capacity
    return text, None


def _command_list(replies: list[_Reply]) -> frozenset[str]:
    """Command names from ``I0 B <level> "<name>"`` ... ``I0 A <level> "<name>"`` (or a bare ``I0 A``) [F12]."""
    if len(replies) == 1 and replies[0].status in ("I", "L") and not replies[0].fields:
        raise _not_done(replies[0], "I0")  # 'I0 I': understood, not executable now [F13]
    names: set[str] = set()
    for reply in replies:
        if reply.status == "A" and not reply.fields and reply is replies[-1]:
            continue  # the bare final line some balances send [F12, F15 (b)]
        if reply.status not in ("A", "B") or reply.quoted != (False, True) or not reply.fields[0].isdigit():
            raise CommunicationError(
                f"the balance's command list (I0) has a line this driver cannot read: {reply.raw!r}",
                hint="Nothing was concluded from it. Reconnect; report the line if it repeats.",
            )
        names.add(reply.fields[1])
    if replies[-1].status != "A":
        raise CommunicationError(
            "the balance's command list (I0) did not end",
            hint="Reconnect; report it with the balance model if it repeats.",
        )
    return frozenset(names)


# ---------------------------------------------------------------------------
# the emulator: the balance's side of the wire


@dataclass
class _Scheduled:
    """The reply of a command that waits for a stable weight."""

    due: float  # time.monotonic() at which the reply is on the wire
    data: bytes
    #: ``(zero, tare)`` the balance has from that moment on.  A waiting ``Z`` or
    #: ``T`` acts when it answers, not when it arrives - until then ``@`` cancels it.
    then: tuple[float, float] | None = None


@dataclass
class _Fault:
    """A one-shot fault for the next occurrence of a command."""

    #: Bytes to send instead of the real reply; ``None`` sends nothing at all.
    reply: bytes | None
    #: Whether the balance still carries the command out, so that only the reply is wrong.
    executed: bool = False


class MtSicsEmulator(Emulator):
    """An MT-SICS balance (levels 0 and 1) as far as the protocol findings describe one [F16].

    Written from the protocol description, independently of the driver's
    parser.  It models a load on the pan (:meth:`place`), zero, tare, capacity
    and the time a load takes to settle, scaled by ``time_scale``.  ``S``,
    ``Z`` and ``T`` on an unsettled load are answered when the load settles -
    or with ``<ID> I`` when the balance's own stability limit runs out first -
    as replies *scheduled* for later; :class:`MtSicsEmulatedTransport` delivers
    them on time.  A waiting ``Z`` or ``T`` takes effect when it is answered,
    not when it arrives, and ``@`` cancels it [F12].  A command arriving while
    one of those is pending gets ``<ID> I`` (busy) [F13, F16 (9)].

    A simplification to know about when writing tests: what a waiting ``S``,
    ``Z`` or ``T`` will answer (and store) is decided from the load on the pan
    when the command arrives.  A load placed while it waits changes neither the
    reply nor the moment it is sent; a real balance would start waiting anew.

    Switches for behaviours the sources disagree about or that are unverified
    [F15]; each defaults to the reading the driver's tests treat as primary:

    * ``at_clears_tare`` - ``@`` clears the tare (F15 a).  Default False.
    * ``bare_final_i0`` - the last ``I0`` line is a bare ``I0 A`` (F15 b). Default False.
    * ``xonxoff_noise`` - XON / XOFF bytes interleaved with replies (F10, F15 c). Default False.
    * ``zero_clears_tare`` - zeroing also clears the tare memory (F15 e). Default True.
    * ``zero_range_fraction`` - zero-setting range as a fraction of capacity (F15 f). Default 0.02.
    * ``power_on_line`` - an unsolicited ``I4 A`` line after power-on (F15 g). Default False.
    * ``unit_width`` - the unit field padded with spaces to this width (F15 d). Default 0 (no padding).
    * ``streaming`` - an ``SIR`` stream is running at power-on (F15: left by other software).
    * ``level1`` - the balance implements level 1 (``T``, ``TA``, ``TAC``, ``TI``).  Default True.
    * ``ignores_while_busy`` - a command arriving while ``S`` / ``Z`` / ``T`` waits is ignored
      instead of answered ``<ID> I`` (F10: the balance "ignores entire commands"; the
      ``<ID> I`` reading is F16 (9), an inference from F13).  Default False.
    * ``negative_tare_status`` - what ``T`` answers to a negative gross weight: ``-``
      (recollection only, F15 d), ``L``, ``I``, or ``EL`` for the bare line.  Default ``-``.
    * ``delta_range_above_g`` - a DeltaRange balance: above this weight the last decimal
      place is sent as a space (F11).  Default None: not a DeltaRange balance.

    Test hooks a real balance does not have: :meth:`place`, :meth:`fail_next`
    (replace or swallow the next reply to a command, with or without the
    command being carried out), :attr:`received`.
    """

    _LEVEL0: ClassVar[tuple[str, ...]] = ("@", "I0", "I1", "I2", "I3", "I4", "S", "SI", "SIR", "Z", "ZI")
    _LEVEL1: ClassVar[tuple[str, ...]] = ("T", "TA", "TAC", "TI")

    def __init__(
        self,
        *,
        serial: str = "0123456789",
        balance_type: str = "LABMUX-EMU",
        capacity_g: float = 220.0,
        decimals: int = 4,
        unit: str = "g",
        settle_s: float = 1.0,
        stability_timeout_s: float = 30.0,
        time_scale: float = 1.0,
        at_clears_tare: bool = False,
        bare_final_i0: bool = False,
        xonxoff_noise: bool = False,
        zero_clears_tare: bool = True,
        zero_range_fraction: float = 0.02,
        power_on_line: bool = False,
        unit_width: int = 0,
        streaming: bool = False,
        level1: bool = True,
        ignores_while_busy: bool = False,
        negative_tare_status: str = "-",
        delta_range_above_g: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if negative_tare_status not in ("-", "L", "I", "EL"):
            raise ValueError(
                f"negative_tare_status must be '-', 'L', 'I' or 'EL', not {negative_tare_status!r}"
            )
        self.serial = serial
        self.balance_type = balance_type
        self.capacity_g = capacity_g
        self.decimals = decimals
        self.unit = unit
        self.settle_s = settle_s
        self.stability_timeout_s = stability_timeout_s
        self.time_scale = time_scale
        self.at_clears_tare = at_clears_tare
        self.bare_final_i0 = bare_final_i0
        self.xonxoff_noise = xonxoff_noise
        self.zero_clears_tare = zero_clears_tare
        self.zero_range_fraction = zero_range_fraction
        self.power_on_line = power_on_line
        self.unit_width = unit_width
        self.streaming_at_power_on = streaming
        self.level1 = level1
        self.ignores_while_busy = ignores_while_busy
        self.negative_tare_status = negative_tare_status
        self.delta_range_above_g = delta_range_above_g
        self._clock = clock
        #: Every command line received, terminator included, for byte-level assertions.
        self.received: list[bytes] = []
        self.load_g = 0.0  # what is physically on the pan; survives a power cycle
        self._settled_at = 0.0
        self._faults: dict[str, list[_Fault]] = {}
        self.reset()

    # -- test hooks ----------------------------------------------------------

    def place(self, load_g: float, *, settle_s: float | None = None) -> None:
        """Put ``load_g`` on the pan (total); it settles after ``settle_s`` simulated seconds."""
        self.load_g = load_g
        self._settled_at = self._now() + (self.settle_s if settle_s is None else settle_s)

    def fail_next(self, command: str, reply: bytes | None, *, executed: bool = False) -> None:
        """Answer the next ``command`` with ``reply`` (raw bytes) instead - or not at all with ``None``.

        By default the command is not carried out either, as if the balance had
        never understood it.  With ``executed`` it is carried out and only its
        reply is replaced or lost [F16 (9): "dropped reply"] - what a damaged
        line looks like from the computer's side.
        """
        self._faults.setdefault(command, []).append(_Fault(reply, executed))

    # -- the wire --------------------------------------------------------------

    def reset(self) -> None:
        """Power-on: zero and tare cleared, nothing pending; the load stays on the pan."""
        self.zero_g = 0.0
        self.tare_g = 0.0
        self._input = b""
        self._scheduled: list[_Scheduled] = []
        self._streaming = self.streaming_at_power_on
        self._power_on_pending = self.power_on_line

    def receive(self, data: bytes) -> bytes:
        out = self.due_output()
        if self._power_on_pending:
            self._power_on_pending = False
            out += self._line(f'I4 A "{self.serial}"')
        self._input += data
        while b"\r\n" in self._input:
            raw, self._input = self._input.split(b"\r\n", 1)
            self.received.append(raw + b"\r\n")
            if self._streaming:  # a stream line is already on its way [F16 (5)]
                out += self._line(self._weight_line("S", self._stable_status()))
            out += self._answer(raw)
        return out

    def due_output(self) -> bytes:
        """Scheduled replies whose time has come, in order; what they report is done now."""
        now = time.monotonic()
        due = [s for s in self._scheduled if s.due <= now]
        self._scheduled = [s for s in self._scheduled if s.due > now]
        for item in due:
            if item.then is not None:
                self.zero_g, self.tare_g = item.then
        return b"".join(s.data for s in due)

    def seconds_to_next_reply(self) -> float | None:
        """Real seconds until the next scheduled reply, or ``None`` if none is pending."""
        if not self._scheduled:
            return None
        return max(0.0, min(s.due for s in self._scheduled) - time.monotonic())

    def _answer(self, raw: bytes) -> bytes:
        try:
            text = raw.decode("ascii")
        except UnicodeDecodeError:
            return self._line("ET")  # [F16 (1)]
        command, _, argument = text.partition(" ")
        faults = self._faults.get(command)
        fault = faults.pop(0) if faults else None
        if fault is None:
            return self._carry_out(command, argument)
        if not fault.executed:
            return fault.reply or b""
        waiting = len(self._scheduled)
        answered = self._carry_out(command, argument)
        for item in self._scheduled[waiting:]:  # it waits for stability: the wrong reply comes then
            item.data = fault.reply or b""
        return (fault.reply or b"") if answered else b""

    def _carry_out(self, command: str, argument: str) -> bytes:
        known = self._LEVEL0 + (self._LEVEL1 if self.level1 else ())
        if command not in known:
            return self._line("ES")
        if command in ("S", "SI", "SR", "@"):
            self._streaming = False  # these overwrite SIR [F12]
        if command == "@":
            self._scheduled.clear()  # @ cancels what is running [F12]
            if self.at_clears_tare:
                self.tare_g = 0.0
            return self._line(f'I4 A "{self.serial}"')
        reply_id = "S" if command in ("SI", "SIR") else command
        if any(s.due > time.monotonic() for s in self._scheduled):
            if self.ignores_while_busy:
                return b""  # "ignores entire commands" [F10, APW manual 2.2]
            return self._line(f"{reply_id} I")  # busy with S / Z / T [F13, F16 (9)]
        if argument and command != "TA":
            return self._line(f"{reply_id} L")  # [F16 (1)]
        return b"".join(self._line(line) for line in self._execute(command, argument))

    def _execute(self, command: str, argument: str) -> list[str]:
        if command == "I0":
            listed = [*self._LEVEL0, *(self._LEVEL1 if self.level1 else ())]
            lines = [f'I0 B {0 if name in self._LEVEL0 else 1} "{name}"' for name in listed]
            if self.bare_final_i0:
                return [*lines, "I0 A"]
            return [*lines[:-1], lines[-1].replace("I0 B", "I0 A", 1)]
        if command == "I1":
            return ['I1 A "01" "2.20" "2.20"' if self.level1 else 'I1 A "0" "2.20"']
        if command == "I2":
            return [f'I2 A "{self.balance_type} {self._in_unit(self.capacity_g)} {self.unit}"']
        if command == "I3":
            return ['I3 A "1.00 0.0.0.0.0"']  # invented by the emulator
        if command == "I4":
            return [f'I4 A "{self.serial}"']
        if command == "SI":
            return [self._range("S") or self._weight_line("S", self._stable_status())]
        if command == "SIR":
            self._streaming = True
            return [self._range("S") or self._weight_line("S", self._stable_status())]
        if command == "S":
            return self._when_stable("S", lambda: self._range("S") or self._weight_line("S", "S"))
        if command == "Z":
            return self._when_stable("Z", lambda: self._zero("Z") or "Z A")
        if command == "ZI":
            return [self._zero("ZI") or f"ZI {self._stable_status()}"]
        if command == "T":
            return self._when_stable("T", lambda: self._tare("T", "S"))
        if command == "TI":
            return [self._tare("TI", self._stable_status())]
        if command == "TA":
            return [self._tare_preset(argument) if argument else self._weight_line("TA", "A", self.tare_g)]
        if command == "TAC":
            self.tare_g = 0.0
            return ["TAC A"]
        raise AssertionError(f"MtSicsEmulator lists {command!r} but does not implement it")

    # -- the model -------------------------------------------------------------

    def _now(self) -> float:
        """Simulated seconds."""
        return self._clock() * self.time_scale

    def _stable_status(self) -> str:
        return "S" if self._now() >= self._settled_at else "D"

    def _when_stable(self, reply_id: str, answer: Callable[[], str]) -> list[str]:
        """Answer now if settled; otherwise schedule the answer (or ``<ID> I``) [F16 (4)]."""
        wait = self._settled_at - self._now()
        if wait <= 0:
            return [answer()]
        if wait > self.stability_timeout_s:
            self._schedule(self.stability_timeout_s, f"{reply_id} I")
            return []
        # Decided now, from the load as it is now, but done - like the reply - only
        # when the load has settled: until then '@' cancels both [F12].
        before = (self.zero_g, self.tare_g)
        line = answer()
        after = (self.zero_g, self.tare_g)
        self.zero_g, self.tare_g = before
        self._schedule(wait, line, then=after)
        return []

    def _schedule(self, simulated_s: float, line: str, then: tuple[float, float] | None = None) -> None:
        due = time.monotonic() + simulated_s / self.time_scale
        self._scheduled.append(_Scheduled(due, self._line(line), then))

    def _range(self, reply_id: str) -> str | None:
        gross = self.load_g - self.zero_g
        if gross > self.capacity_g:
            return f"{reply_id} +"
        if gross < -self.zero_range_fraction * self.capacity_g:
            return f"{reply_id} -"
        return None

    def _zero(self, reply_id: str) -> str | None:
        limit = self.zero_range_fraction * self.capacity_g  # UNVERIFIED size [F15 (f)]
        if self.load_g > limit:
            return f"{reply_id} +"
        if self.load_g < -limit:
            return f"{reply_id} -"
        self.zero_g = self.load_g
        if self.zero_clears_tare:
            self.tare_g = 0.0
        return None

    def _tare(self, reply_id: str, status: str) -> str:
        gross = self.load_g - self.zero_g
        if gross > self.capacity_g:
            return f"{reply_id} +"
        if gross < 0:
            # 'T -' is recollection only [F15 (d)]; the switch offers the other candidates.
            status = self.negative_tare_status
            return "EL" if status == "EL" else f"{reply_id} {status}"
        self.tare_g = gross
        return self._weight_line(reply_id, status, gross)

    def _tare_preset(self, argument: str) -> str:
        value, _, unit = argument.partition(" ")
        try:
            grams = float(value) / self._per_gram(unit)
        except (ValueError, KeyError):
            return "TA L"
        if not 0 <= grams <= self.capacity_g or "e" in value.lower():
            return "TA L"
        self.tare_g = grams
        return self._weight_line("TA", "A", grams)

    def _per_gram(self, unit: str) -> float:
        return {"g": 1.0, "mg": 1000.0, "kg": 0.001}[unit]

    def _in_unit(self, grams: float) -> str:
        return f"{grams * self._per_gram(self.unit):.{self.decimals}f}"

    def _weight_line(self, reply_id: str, status: str, grams: float | None = None) -> str:
        """``<ID> <status> <value right-aligned in 10> <unit>`` [F11, F16 (3)]."""
        if grams is None:
            grams = self.load_g - self.zero_g - self.tare_g
        value = self._in_unit(grams)
        coarse = self.delta_range_above_g is not None and abs(grams) > self.delta_range_above_g
        if coarse and self.decimals > 0:
            # DeltaRange, outside the fine range: "the last decimal is a space" [F11].
            in_unit = round(grams * self._per_gram(self.unit), self.decimals - 1)
            value = f"{in_unit:.{self.decimals}f}"[:-1] + " "
        return f"{reply_id} {status} {value:>10} {self.unit.ljust(self.unit_width)}"

    def _line(self, text: str) -> bytes:
        data = text.encode("ascii") + b"\r\n"
        if self.xonxoff_noise:
            data = b"\x13" + data[:2] + b"\x11" + data[2:]
        return data


class MtSicsEmulatedTransport(EmulatedTransport):
    """An :class:`EmulatedTransport` that also delivers the emulator's scheduled replies on time.

    A plain ``EmulatedTransport`` works too, but hands a scheduled reply over
    only with the next command - this one makes a slow ``S`` really take its
    time, and a late reply really arrive late.
    """

    emulator: MtSicsEmulator

    def __init__(self, emulator: MtSicsEmulator, **settings: Any) -> None:
        settings = {"write_termination": "\r\n", "read_termination": "\r\n", **settings}
        super().__init__(emulator, **settings)

    def _deliver_due(self) -> None:
        due = self.emulator.due_output()
        if due:
            self.inject(due)

    async def _discard_input(self) -> None:
        self._deliver_due()  # what is due has arrived, so it is discarded too
        await super()._discard_input()

    async def _resync(self) -> None:
        """Wait for the replies due within ``resync_settle_s``, then discard everything.

        The plain ``EmulatedTransport`` only empties its buffer, because its
        emulator speaks only while it is written to.  This one delivers late
        replies by itself, so - like a real line, where the base transport
        listens until it has been quiet for ``resync_settle_s`` - it lets
        every reply arrive that is due within that time of the last one.  A
        reply due later is what the driver's own catch-up is for.
        """
        while (wait := self.emulator.seconds_to_next_reply()) is not None and wait <= self.resync_settle_s:
            await asyncio.sleep(wait)
            self._deliver_due()
        await self._discard_input()

    async def _read_until(self, terminator: bytes) -> bytes:
        while True:
            self._deliver_due()
            wait = self.emulator.seconds_to_next_reply()
            if wait is None:
                return await super()._read_until(terminator)
            try:
                async with asyncio.timeout(wait + 0.001):
                    return await super()._read_until(terminator)
            except TimeoutError:
                continue
