"""New Era NE-1000 family syringe pumps over RS-232 (Basic mode).

The NE-1000 speaks a small ASCII protocol, described in section 10 of the
manufacturer's manual (NE-1000 Multi-Phaser user manual, publication
#1200-01, firmware V3.923, 2016).  Everything the driver sends and accepts is
written down here with the section it comes from, so that the first person to
connect a real pump can compare a serial log with this file line by line.
Where the manual is silent, the text cites a finding (F24-F28, F35): the
section "Protocol notes" of ``docs/drivers/newera-ne1000.md`` says what each
says and what it rests on.

The wire, in brief (manual sec. 10.2.2 and 10.2.4)::

    request:  <address><command><CR>               e.g. b"0RAT20.00MM\\r"
    reply:    <STX><address><status>[<data>]<ETX>    e.g. b"\\x0200S\\x03"

``<status>`` is one letter - ``I`` infusing, ``W`` withdrawing, ``S``
stopped, ``P`` paused, ``T`` timed pause, ``U`` waiting for a trigger, ``X``
purging - or an alarm ``A?<type>``.  An error is the data field ``?``,
``?NA``, ``?OOR``, ``?COM`` or ``?IGN`` after the status (sec. 10.3).  A
reply does not repeat the command it answers, so the driver checks the *shape*
of each reply against what that command can return (a status-only reply, a
number, a number with units, ...) and treats anything else as a line that is
out of step.

Design decisions, each one a reaction to something the pump cannot do:

* **One stroke is one fixed program.**  RUN starts the pump's stored
  *pumping program* at phase 1, and when phase 1 has delivered its volume
  the program goes on to phase 2 - which, after someone used the keypad, can
  be anything.  The manual's own troubleshooting note ("Pump doesn't stop
  after dispensing a set volume", sec. 12.4) says that phase 2 must be a
  stop function.  On connect the driver therefore programs phase 2 as STP
  and phase 1 as a rate phase; this overwrites any program stored in the
  pump.  It does so before it asks for anything that belongs to a phase:
  ``RAT`` and ``VOL`` are "applicable only with Rate Data Functions"
  (sec. 10.4.1), so on a pump whose selected phase is a stop or a pause even
  the query is refused.
* **RAT, VOL and DIR go to the selected phase, RUN runs phase 1.**  "During
  a Pumping Program's operation, the currently selected Phase can change
  automatically" (sec. 10.4.1), and the keypad can select another phase too.
  Settings sent to another phase would read back correctly while RUN ran
  phase 1 with whatever it still held.  Before each stroke the driver
  therefore asks which phase is selected (``PHN``) and selects phase 1 if it
  is another one.
* **The diameter is asked before every stroke, too.**  The pump turns
  volumes into plunger travel with the syringe diameter it was given, and
  the keypad can change that whenever the program is not operating
  (sec. 7.1).  A stroke is refused if ``DIA`` no longer answers what the
  configuration says; only a reconnect writes it again.
* **The pump does not know where its plunger is.**  It counts what it has
  pumped since the counters were cleared (``DIS``).  The driver clears the
  counter before each stroke, reads it while the stroke runs (progress) and
  afterwards (the stroke's result), and keeps its own count of the syringe's
  contents from a level an operator declared.  That count becomes unknown
  (``null``) on every alarm, after any failed stroke, and on every
  reconnect, because someone may have used the keypad in between.
* **The counters are also the only witness of the keypad.**  The Start/Stop
  key runs the stored program - the last stroke - once more (sec. 6.9), and
  nothing on the wire says so.  But the counters move with the plunger: a
  stroke begins by comparing them with what the driver read last - during
  the stroke before, at the end of connect, or when an operator declared
  the contents - and is refused, with the level unknown, if they differ.
* **A stroke is judged by that counter, in both directions.**  Status ``S``
  with less than the volume counted is a stroke that someone stopped; a
  counter above the volume is a pump that runs on (the volume was taken as
  0 = continuous pumping, sec. 6.7.1, or phase 2 no longer stops it): the
  driver stops it at the next poll instead of waiting for the time limit.
  RUN is not sent unless the counter reads zero after ``CLD``, and the
  driver never sends a volume of 0.
* **Numbers are at most four digits and a point** (sec. 10.2.1).  The driver
  picks the rate unit (``UM``, ``MM``, ``UH``, ``MH``) and the volume unit
  (``UL`` below a 1 mL syringe, ``ML`` otherwise) so that every number it
  sends is below 1000 and has four significant digits; how the pump *prints*
  values of 1000 and more is not documented (finding F27), so the driver
  never needs it.  A value that would be rounded by more than 0.5 % is
  refused, not rounded, and rounding never takes a rate outside the range
  of the syringe (sec. 12.7).
* **A setting is sent only if the pump does not hold it, and read back
  before RUN.**  "All data changed from RS-232 is stored in the
  non-volatile memory" (sec. 10.4), so finding F28 says not to re-send
  unchanged settings in loops: the driver asks for ``RAT``, ``VOL`` and
  ``DIR`` first and sends what differs.  After any set all three are
  queried again, which proves that the pump holds the values that were
  sent.  Together with the shape check it also protects
  against a late reply: the transport drops stale input before each request,
  and after an exchange that was cut short it waits until the line has been
  silent for ``resync_settle_s`` before it writes again.  So a reply that
  arrives after its exchange gave up is mistaken for the reply to the *next*
  request only if it comes later than that - and is caught there unless both
  are status-only, which carry the same meaning.
* **No retries of motion, but STP is repeated.**  An alarm reply means the
  command was not carried out (the reading of NESP-Lib, LabMCP and finding
  F24; the manual says only that an alarm "must be acknowledged before any
  data is changed or the pump is started", sec. 10.3).  The driver reports
  it and never sends RUN again on its own.  After a timeout of RUN, nobody
  knows whether the pump started: the driver sends STP and reports the fill
  level as unknown.  STP itself is sent until a reply shows status ``S`` or
  ``P`` (at most three times): the pump "will not accept any further
  communications until the current command has been processed"
  (sec. 10.2), so an STP that follows a request whose reply is late can be
  lost, with the late reply arriving in its place.  A stroke that failed
  and whose stop the pump did not confirm is reported as exactly that.
  No failure after RUN is reported as retryable, time-outs included: the
  same request would pump the volume again.
* **A stop wins over a stroke that has not started.**  While a stroke's
  settings are sent the pump is at rest and confirms an STP; the RUN that
  follows would start the plunger after a stop that someone was told had
  worked.  A stroke therefore does not send RUN if stop() was called since
  it began, and fails saying so.
* **Safe mode (length + CRC-16 framing, communications watchdog) is not
  implemented.**  Doing it properly needs a heartbeat task and a reader for
  unsolicited alarm packets, which the transport layer does not offer yet.
  A pump that was left in Safe mode either stays silent (the time-out hint
  names this cause, as the manual's troubleshooting section does) or
  answers in Safe framing, which is recognised and refused with
  instructions.

Nobody has run this driver against a pump.  It was written from the manual
and tested against :class:`Ne1000Emulator`, which was written from the same
manual - see ``docs/drivers/newera-ne1000.md``, "Before you trust this
driver", for what the first person with the hardware has to check.
"""

from __future__ import annotations

import asyncio
import binascii
import math
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, ClassVar, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from labmux.capabilities.syringe_pumping import SyringePumping, SyringeResult
from labmux.capability import Q, command
from labmux.device import Device
from labmux.errors import (
    CommandStoppedError,
    CommandTimeoutError,
    CommunicationError,
    ConfigurationError,
    DeviceError,
    DriverError,
    InterlockError,
    InvalidParametersError,
    LabmuxError,
    OutcomeUnknownError,
)
from labmux.jobs import report_progress
from labmux.model import Maturity, Risk
from labmux.transports.base import BaseTransport, StreamTransport
from labmux.transports.emulated import EmulatedTransport, Emulator

__all__ = ["Ne1000Emulator", "Ne1000Options", "Ne1000SyringePump"]

STX = 0x02
ETX = 0x03
CR = 0x0D

# Manual sec. 12.5: the pusher block moves at 0.004205 cm/hr to 5.1005 cm/min.
# Rate limits for a syringe are its cross-section times these speeds; this
# reproduces the manual's table in sec. 12.7 (finding F27).
_MIN_SPEED_MM_PER_MIN = 0.04205 / 60
_MAX_SPEED_MM_PER_MIN = 51.005
# Largest syringe diameter the pump accepts (sec. 7.1) and largest syringe (sec. 12.5).
_MAX_DIAMETER_MM = 50.0
_MAX_SYRINGE_ML = 140.0
# A number the pump is sent may differ from what was asked by at most this much.
_MAX_ROUNDING = 0.005
# How often stop() sends STP before it gives up (see its docstring).
_STOP_ATTEMPTS = 3
# A repeated STP is not sent with less than this left of the stop's time (seconds).
_STOP_LEAST_S = 0.05
# The driver's own arithmetic on volumes is kept to this many decimals of a mL,
# far below the pump's resolution, so that 0.1 + 0.2 reads 0.3.
_ML_DECIMALS = 9


def _flow_range_ml_min(diameter_mm: float) -> tuple[float, float]:
    """Slowest and fastest flow rate (mL/min) of a syringe with this inside diameter."""
    area_mm2 = math.pi * (diameter_mm / 2) ** 2
    return area_mm2 * _MIN_SPEED_MM_PER_MIN / 1000, area_mm2 * _MAX_SPEED_MM_PER_MIN / 1000


def _wire_number(value: float) -> str | None:
    """``value`` as the pump's ``<float>``, or ``None`` if it cannot be written below 1000.

    Manual sec. 10.2.1: "Maximum of 4 digits plus 1 decimal point.  Maximum
    of 3 digits to the right of the decimal point."  The driver always sends
    a decimal point and as many decimals as fit (``5`` -> ``5.000``,
    ``26.59`` -> ``26.59``, ``100`` -> ``100.0``), which is what finding F27
    shows (``0VOL5.000``, ``0RAT20.00MM``).  Values that would need a fifth
    digit (999.95 and up) give ``None``: their printed form is not documented.
    """
    if not (math.isfinite(value) and value >= 0):
        return None
    for decimals in (3, 2, 1):
        text = f"{value:.{decimals}f}"
        if len(text) - 1 <= 4:  # digits, not counting the point
            return text
    return None


# ---------------------------------------------------------------------------
# options


class Ne1000Options(BaseModel):
    """Options of :class:`Ne1000SyringePump` in the lab configuration."""

    model_config = ConfigDict(extra="forbid")

    address: int = Field(
        default=0,
        ge=0,
        le=99,
        description="Network address set on the pump (Setup, 'Ad:nn'; factory default 0). Sent with "
        "every command, also when it is 0, and checked in every reply.",
    )
    syringe_diameter_mm: float = Field(
        ge=0.1,
        le=_MAX_DIAMETER_MM,
        description="Inside diameter of the installed syringe, e.g. 26.59 for a B-D 60 mL syringe (manual "
        "sec. 12.7). Every volume and rate the pump delivers is computed from it: a wrong value means "
        "wrong volumes. Written to the pump on connect if it differs.",
    )
    syringe_volume_ml: float = Field(
        gt=0,
        le=_MAX_SYRINGE_ML,
        description="Capacity of the installed syringe. Strokes are checked against it.",
    )
    initial_contents_ml: float | None = Field(
        default=None,
        ge=0,
        description="What the syringe holds when the lab starts, if an operator knows it. Used once, by "
        "the first connect that succeeds (not if an earlier attempt found the pump running or in alarm); "
        "afterwards declare it with declare_syringe_contents. Unset: unknown.",
    )
    reply_timeout_s: float = Field(
        default=1.0,
        gt=0,
        le=10,
        description="How long to wait for each reply. Every NE-1000 command answers at once; the manual "
        "gives no figure, 1 s is finding F28's recommendation.",
    )
    poll_interval_s: float = Field(
        default=0.5,
        ge=0.2,
        le=10,
        description="Time between status polls while a stroke runs (finding F28: 5 Hz or slower).",
    )
    stroke_margin: float = Field(
        default=0.25,
        ge=0.05,
        le=5,
        description="A stroke may take this fraction longer than volume / rate before the driver stops "
        "the pump and fails it.",
    )
    stroke_margin_s: float = Field(
        default=10.0,
        ge=0,
        le=600,
        description="... plus this many seconds. Not scaled by time_scale.",
    )
    time_scale: float = Field(
        default=1.0,
        gt=0,
        le=100_000,
        description="Simulation only: how much faster than real time the emulated pump runs. Ignored "
        "when a real pump is connected.",
    )

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        text = _wire_number(self.syringe_diameter_mm)
        if text is None or not math.isclose(float(text), self.syringe_diameter_mm, abs_tol=1e-9):
            raise ValueError(
                f"syringe_diameter_mm={self.syringe_diameter_mm} cannot be sent to the pump unchanged: "
                "at most 4 digits and 3 decimals, e.g. 26.59 or 4.699"
            )
        if self.initial_contents_ml is not None and self.initial_contents_ml > self.syringe_volume_ml:
            raise ValueError("initial_contents_ml is larger than syringe_volume_ml")
        return self


# ---------------------------------------------------------------------------
# what the pump says


#: Status prompts (manual sec. 10.2.4).
_PROMPTS = {
    "I": "infusing",
    "W": "withdrawing",
    "S": "stopped",
    "P": "paused",
    "T": "in a timed pause phase",
    "U": "waiting for its operational trigger",
    "X": "purging",
}
#: Prompts that mean the plunger is not moving and the program is not running on its own.
_AT_REST = frozenset("SP")

_RESET_HINT = (
    "The pump lost power or restarted, so the driver no longer knows what the syringe holds. Check "
    "the syringe, then declare its contents with declare_syringe_contents and repeat the request."
)
#: Alarm types (sec. 10.2.4) with what the reader should do about them.
_ALARMS: dict[str, tuple[str, str]] = {
    "R": ("the pump was reset (power was interrupted)", _RESET_HINT),
    "S": (
        "the pump motor stalled",
        "Something is blocking the plunger: a closed valve or clamped line, a blocked needle, or the "
        "plunger at the end of the syringe. A person must find and remove the cause before the pump "
        "is used again; then declare the syringe contents (the driver no longer knows them).",
    ),
    "T": (
        "Safe-mode communications time-out",
        "The pump is in Safe mode, which this driver does not speak. Return it to Basic mode with the "
        "packet 02 08 53 41 46 30 55 43 03 (manual sec. 10.2.2) and reconnect.",
    ),
    "E": (
        "pumping program error",
        "The program stored in the pump is inconsistent. Reconnect the device: the driver then "
        "programs a single rate phase followed by a stop phase.",
    ),
    "O": (
        "pumping program phase out of range",
        "The program stored in the pump is inconsistent. Reconnect the device: the driver then "
        "programs a single rate phase followed by a stop phase.",
    ),
}
#: Command errors (sec. 10.3).
_ERRORS: dict[str, tuple[str, str]] = {
    "": (
        "command not recognised",
        "This pump's firmware does not know a command the driver uses (it was written for an NE-1000 "
        "with firmware V3.923). Report the model and firmware to the driver's maintainers.",
    ),
    "NA": (
        "command not currently applicable",
        "The pump refused because of its state: settings cannot change while it pumps, and rate and "
        "volume apply only to a phase with a rate function. Read the device state and stop it with "
        "stop_syringe if it is running; if it is stopped, someone may have changed its pumping program "
        "at the keypad - reconnect the device, which programs it again.",
    ),
    "OOR": (
        "command data out of range",
        "The pump refused the value. Check syringe_diameter_mm in the device options against the "
        "syringe that is installed, and the rate limits of that syringe.",
    ),
    "COM": (
        "invalid communications packet",
        "The pump received a garbled packet. Check the cable and the baud rate; repeat the request.",
    ),
    "IGN": (
        "command ignored because a new phase started at the same time",
        "Read the device state and repeat the request if it still makes sense.",
    ),
}

_OUT_OF_STEP_HINT = (
    "Request and reply are out of step (a late reply from an earlier exchange, a second program on "
    "the same port, or line noise). Nothing more was sent. Read the device state before repeating "
    "the request; if this recurs, check the cabling and that only labmux uses the port."
)

# The data field each command can answer with (sec. 10.4).
_FLOAT = r"(\d+\.?\d*|\.\d+)"
_STATUS_ONLY = re.compile(r"")
_DIAMETER = re.compile(_FLOAT)
_VOLUME = re.compile(_FLOAT + r"(UL|ML)")
_RATE = re.compile(_FLOAT + r"(UM|MM|UH|MH)")
_DIRECTION = re.compile(r"INF|WDR|STK")
_DISPENSED = re.compile(r"I" + _FLOAT + r"W" + _FLOAT + r"(UL|ML)")
# <phase data> is <n>[<n>], 1 to 41 (sec. 10.2.1); the FW-1X2 upgrade has 340 phases (sec. 12.3.8).
_PHASE = re.compile(r"\d{1,3}")
# "NE1000V3.923" (F26).  Pumps with a firmware upgrade (sec. 12.3.8: FW-1X, FW-1X2) put "X" or
# "X2" after the model: NESP-Lib, written against real pumps, parses NE<n>[X[<n>]]V<n>.<n>.
_VERSION = re.compile(r"(NE\d+)(X\d*)?V(\d+\.\d+)")

# Every command the driver builds: upper-case letters, digits and a point, nothing else (F35).
_SAFE_COMMAND = re.compile(r"[A-Z0-9.]*")
_REPLY_BODY = re.compile(r"(\d{1,2})(?:A\?([RSTEO])|([IWSPTUX]))(.*)", re.DOTALL)
# A whole reply, as bytes: enough to tell which pump on the line sent it.
_FOREIGN_REPLY = re.compile(rb"\x02(\d{1,2})(?:A\?[RSTEO]|[IWSPTUX])[\x20-\x7e]*\x03")

#: Factors from the pump's units to mL and mL/min.
_VOLUME_UNIT_ML = {"UL": 0.001, "ML": 1.0}
_RATE_UNIT_ML_MIN = {"UH": 0.001 / 60, "UM": 0.001, "MH": 1 / 60, "MM": 1.0}

Direction = Literal["INF", "WDR"]


@dataclass(frozen=True)
class _Reply:
    """One Basic-mode reply, split into its fields."""

    raw: bytes
    address: int
    #: Prompt letter (``S``, ``I``, ...) or ``A`` for an alarm.
    status: str
    alarm: str | None
    #: ``""``, ``"NA"``, ``"OOR"``, ... when the data field is an error, else ``None``.
    error: str | None
    data: str


@dataclass(frozen=True)
class _Plan:
    """The wire form of one stroke, worked out before anything is sent."""

    direction: Direction
    volume_ml: float
    volume_text: str
    rate_text: str
    rate_unit: str
    rate_ml_min: float
    #: The stroke counts as complete from this reading of the pump's counter (mL) ...
    least_ml: float
    #: ... and above this one the pump has moved more than it was told to.
    most_ml: float


class _StrokeTimeoutError(CommandTimeoutError):
    """A time-out that ended a stroke after RUN had been sent."""

    # "Retryable" promises that the same request may succeed unchanged.  This one has moved the
    # plunger - or may have - and the same request would move it once more.
    retryable = False


class _StrokeCommunicationError(CommunicationError):
    """A communication failure that ended a stroke after RUN had been sent."""

    retryable = False


# Added to such an error once the pump has confirmed the stop that follows it.
_STROKE_STARTED_HINT = (
    "The stroke had been started: do not repeat it as it was. The pump has confirmed the stop that "
    "followed; details.delivered_ml is what it had counted by then (null: unknown). Declare the "
    "syringe contents before the rest is pumped."
)


def _label(command: str) -> str:
    return repr(command) if command else "the status query"


# ---------------------------------------------------------------------------
# the driver


class Ne1000SyringePump(SyringePumping, Device):
    """New Era NE-1000 family syringe pump over RS-232. EXPERIMENTAL: never run against a real pump.

    Withdraws and infuses metered volumes at a given rate, one stroke at a
    time, and tracks what the syringe holds from a level an operator
    declared - the pump itself cannot sense its plunger, so that level is
    unknown (null) until declared and again after any alarm, failed stroke
    or reconnect, and when a stroke finds that someone ran the pump from its
    keypad meanwhile. There is no homing. On connect the driver writes the
    syringe diameter and replaces the pump's stored pumping program with a
    single rate phase followed by a stop phase.

    Written from the manufacturer's manual (firmware V3.923) and tested
    against an emulator written from the same manual; see
    docs/drivers/newera-ne1000.md for the open points to check on the bench.
    """

    driver = "newera.ne1000"
    vendor = "New Era Pump Systems"
    model = "NE-1000"
    maturity = Maturity.EXPERIMENTAL
    transport_kind = "stream"
    Options = Ne1000Options
    #: What on_connect does to the pump, shown before anyone connects (describe_device).
    connect_effects: ClassVar[str] = (
        "acknowledges the pump's power-up alarm, cancels a paused program (STP), writes the syringe "
        "diameter if it differs (which clears the volume counters) and a two-phase program (rate, then "
        "stop), and may clear the volume counters to set the volume unit; the pump stores these settings"
    )
    #: Line settings from manual sec. 10.2 (8N1, no flow control).  19200 baud is
    #: what sec. 8.9 calls the default; many pumps in the field run at 9600
    #: (finding F24): set ``baudrate`` in the lab configuration if yours does.
    transport_defaults: ClassVar[Mapping[str, Any]] = {
        "baudrate": 19200,
        "bytesize": 8,
        "parity": "N",
        "stopbits": 1,
        "xonxoff": False,
        "rtscts": False,
        "write_termination": "\r",
        "read_termination": "\x03",
        "timeout_s": 1.0,
    }
    # The physical range of the pump with any syringe; setup() narrows it to the
    # syringe in the options.
    limits = {
        "withdraw": {
            "volume_ml": {"max": _MAX_SYRINGE_ML},
            "flow_rate_ml_min": {"max": math.ceil(_flow_range_ml_min(_MAX_DIAMETER_MM)[1])},
        },
        "infuse": {
            "volume_ml": {"max": _MAX_SYRINGE_ML},
            "flow_rate_ml_min": {"max": math.ceil(_flow_range_ml_min(_MAX_DIAMETER_MM)[1])},
        },
    }

    options: Ne1000Options

    def setup(self) -> None:
        opts = self.options
        slowest, fastest = _flow_range_ml_min(opts.syringe_diameter_mm)
        per_stroke = {
            "volume_ml": {"max": opts.syringe_volume_ml},
            "flow_rate_ml_min": {"min": slowest, "max": fastest},
        }
        self.apply_overrides(
            limits={
                "withdraw": per_stroke,
                "infuse": per_stroke,
                "declare_syringe_contents": {"contents_ml": {"max": opts.syringe_volume_ml}},
            },
            source=f"driver {self.driver_name!r} (syringe in the options)",
        )
        #: The flow rates (mL/min) this syringe allows: no number sent may lie outside them.
        self._flow_range = (slowest, fastest)
        # Below 1 mL every volume fits under 1000 uL; above, mL with 3 decimals resolve 1 uL.
        self._volume_unit = "UL" if opts.syringe_volume_ml < 1.0 else "ML"
        #: What the syringe holds (mL) by the driver's count; None while unknown.
        self._contents: float | None = None
        #: Whether initial_contents_ml still stands: until a connect has succeeded, unless an
        #: attempt before that found the pump running or in alarm.
        self._initial_level_stands = True
        #: Alarms seen so far; a stop that saw one cannot vouch for the count.
        self._alarms = 0
        #: Calls of stop() so far; a stroke that sees one arrive while it prepares does not start.
        self._stops = 0
        #: The pump's two counters (infused, withdrawn; mL) as the driver last read them, None
        #: while it has not.  They change only when the plunger moves, so another reading at
        #: the start of the next stroke means that someone else moved it.
        self._counters: tuple[float, float] | None = None
        self._identity: dict[str, Any] = {}

    @classmethod
    def simulator(cls, options: BaseModel) -> BaseTransport | None:
        assert isinstance(options, Ne1000Options)
        emulator = Ne1000Emulator(address=options.address, time_scale=options.time_scale)
        return EmulatedTransport(
            emulator, timeout_s=options.reply_timeout_s, write_termination="\r", read_termination="\x03"
        )

    # -- time -------------------------------------------------------------

    def _real_seconds(self, seconds: float) -> float:
        """Modelled time in real seconds: an emulated pump may run faster than real time."""
        return seconds / self.options.time_scale if self.simulated else seconds

    # -- one exchange -----------------------------------------------------

    def _stream(self) -> StreamTransport:
        if not isinstance(self.transport, StreamTransport):
            raise ConfigurationError(f"device {self.id!r}: the NE-1000 driver needs a stream transport")
        return self.transport

    async def _exchange(self, command: str, limit_s: float | None = None) -> _Reply:
        """Send one command and return its reply, checked for framing and address only.

        ``transport.query`` holds the transport for the write and the read and
        drops whatever arrived unasked before writing (after an exchange that
        was cut short it first waits for the line to fall silent), so a reply
        that turns up after an earlier exchange gave up is not read as this
        one's.  ``limit_s`` is the time allowed for the reply (default: the
        ``reply_timeout_s`` option).

        Up to 100 pumps can share the line, and each answers under its own
        address (sec. 10.2).  A reply from another address is therefore not
        the answer to this request: another pump sent it late, to a request
        of its own driver that had given up waiting.  It is skipped, and this
        pump's reply awaited for the rest of the time limit; if none comes,
        the foreign reply is reported as the error it then is.
        """
        if not _SAFE_COMMAND.fullmatch(command):
            raise DriverError(f"refusing to send {command!r}: not a command this driver builds")
        packet = f"{self.options.address}{command}".encode("ascii") + bytes([CR])
        stream = self._stream()
        limit = self.options.reply_timeout_s if limit_s is None else limit_s
        try:
            async with stream.exclusive():
                started = time.monotonic()
                raw = await stream.query(packet, terminator=bytes([ETX]), timeout_s=limit)
                while self._from_another_pump(raw):
                    left = limit - (time.monotonic() - started)
                    if left <= 0:
                        break
                    try:
                        raw = await stream.read_until(bytes([ETX]), timeout_s=left)
                    except CommandTimeoutError:
                        break  # _parse reports the foreign reply
        except CommandTimeoutError as exc:
            # The last sentence is the manual's own troubleshooting advice (sec. 12.4): what a
            # pump in Safe mode does with a Basic-mode packet is not documented, silence is likely.
            raise CommandTimeoutError(
                f"{self.id}: no reply from the pump at address {self.options.address} to "
                f"{_label(command)} within {limit:g} s",
                hint="Check that the pump is powered, that the cable goes into its 'To Computer' socket, "
                "and that the baud rate and address in the configuration match the pump's Setup "
                "('Ad:nn', baud). A pump at another address stays silent, and so may a pump that was "
                "left in Safe mode: send it the packet 02 08 53 41 46 30 55 43 03 (manual sec. 10.2.2) "
                "from a terminal program to return it to Basic mode. While someone changes settings at "
                "the keypad the pump answers late.",
            ) from exc
        return self._parse(command, raw)

    def _from_another_pump(self, raw: bytes) -> bool:
        """Whether ``raw`` is a well-formed Basic-mode reply that carries another pump's address."""
        found = _FOREIGN_REPLY.fullmatch(raw)
        return found is not None and int(found.group(1)) != self.options.address

    def _parse(self, command: str, raw: bytes) -> _Reply:
        """Split ``<STX><address><status>[<data>]<ETX>`` (sec. 10.2.2) into its fields."""
        if raw[:1] != bytes([STX]):
            raise CommunicationError(
                f"{self.id}: the reply to {_label(command)} does not start with STX: {raw!r}",
                hint=_OUT_OF_STEP_HINT,
            )
        # Safe mode (sec. 10.2.3) puts a binary length byte where Basic mode has the address.
        if len(raw) >= 5 and raw[1] < 0x20:
            raise CommunicationError(
                f"{self.id}: the reply to {_label(command)} is not a Basic-mode packet: {raw!r}",
                hint="A length byte after STX means the pump is in Safe mode (kept in its memory), which "
                "this driver does not speak. Send it the packet 02 08 53 41 46 30 55 43 03 ('SAF0' in Safe "
                "framing, manual sec. 10.2.2) from a terminal program, then reconnect. Otherwise suspect "
                "the baud rate.",
            )
        body = raw[1:-1]
        match = None
        if all(0x20 <= byte < 0x7F for byte in body):
            match = _REPLY_BODY.fullmatch(body.decode("ascii"))
        if match is None:
            raise CommunicationError(
                f"{self.id}: cannot read the reply to {_label(command)}: {raw!r}",
                hint="Garbled replies usually mean a wrong baud rate or a noisy line. " + _OUT_OF_STEP_HINT,
            )
        address, alarm, prompt, data = match.groups()
        if int(address) != self.options.address:
            raise CommunicationError(
                f"{self.id}: the reply to {_label(command)} comes from address {int(address)}, "
                f"not {self.options.address}: {raw!r}",
                hint="Another pump on this line answered, and this one did not answer in time. Check that "
                "this pump is powered and that the configured address is the one in its Setup ('Ad:nn'); "
                "every pump on the line needs an address of its own.",
            )
        error = None
        if alarm is None and data.startswith("?"):
            error = data[1:]
            if error not in _ERRORS:
                raise CommunicationError(
                    f"{self.id}: the pump answered {_label(command)} with an unknown error {data!r}: {raw!r}",
                    hint=_OUT_OF_STEP_HINT,
                )
        return _Reply(raw, int(address), "A" if alarm else prompt, alarm, error, data)

    def _alarm_error(self, command: str, reply: _Reply) -> DeviceError:
        assert reply.alarm is not None
        # Any alarm may mean the plunger moved, or did not move, without the driver counting it.
        self._contents, self._initial_level_stands = None, False
        self._alarms += 1
        meaning, hint = _ALARMS[reply.alarm]
        # "Taken as": that an alarm reply means the command was not carried out is the reading of
        # other drivers (F24), not a sentence of the manual.  Nothing the driver does depends on it.
        return DeviceError(
            f"{self.id}: alarm - {meaning}. The pump reported it in answer to {_label(command)}, which is "
            "taken as not carried out.",
            device_code=f"A?{reply.alarm}",
            hint=hint,
            details={"reply": reply.raw.decode("ascii", "replace")},
        )

    async def _ask(self, command: str, expect: re.Pattern[str] = _STATUS_ONLY) -> tuple[str, re.Match[str]]:
        """Send ``command``; return the status prompt and the data matched against ``expect``.

        An alarm or an error is a :class:`DeviceError`; data of the wrong shape
        is a reply to something else (:class:`CommunicationError`).
        """
        reply = await self._exchange(command)
        if reply.alarm is not None:
            raise self._alarm_error(command, reply)
        if reply.error is not None:
            meaning, hint = _ERRORS[reply.error]
            raise DeviceError(
                f"{self.id}: the pump refused {_label(command)}: {meaning}",
                device_code=reply.data,
                hint=hint,
                details={"reply": reply.raw.decode("ascii", "replace")},
            )
        found = expect.fullmatch(reply.data)
        if found is None:
            raise CommunicationError(
                f"{self.id}: {reply.raw!r} is not a reply to {_label(command)}",
                hint=_OUT_OF_STEP_HINT,
            )
        return reply.status, found

    # -- connect ----------------------------------------------------------

    async def on_connect(self) -> None:
        """Wake the pump, identify it, write the syringe diameter and the one-stroke program.

        Sequence (finding F28): status query (the first reply after power-up
        is the reset alarm ``A?R``, which that reply acknowledges), status
        again, ``VER`` - and the configured identity is checked here, before
        anything is changed (``check_identity``) - then ``STP`` if the pump
        holds a paused program, ``DIA`` (set only if it differs: every set is
        written to the pump's non-volatile memory), ``PHN2 FUNSTP PHN1 FUNRAT``
        (sec. 10.4.1 and 12.4) and only then ``VOL`` for the volume unit:
        ``VOL`` is "applicable only with Rate Data Functions", and until the
        program is written nobody knows what function the selected phase has.
        Last comes ``DIS``: the counters as they are now, against which the
        first stroke checks that nobody has moved the plunger since.
        """
        # The configured level is that of the first connect that succeeds.  An attempt that got
        # no answer - the pump was switched off - has learnt nothing that speaks against it;
        # one that found the pump running or in alarm has (here and in _alarm_error).
        self._contents = self.options.initial_contents_ml if self._initial_level_stands else None
        self._counters = None
        status = await self._wake()
        if status in ("S", "P"):
            # Which pump answers is checked before anything is changed on it: everything below
            # writes to whatever pump is on this port and address (Device.check_identity).
            _, version = await self._ask("VER", _VERSION)
            self._identity = {"model": version.group(1), "firmware": version.group(3)}
            if version.group(2):
                self._identity["firmware_upgrade"] = version.group(2)
            self.check_identity(self._identity)
        if status == "P":
            # A paused program would resume where it stopped (sec. 7.7); STP while paused
            # cancels the pause and resets it to phase 1 (sec. 10.4.2).
            status, _ = await self._ask("STP")
        if status != "S":
            self._contents, self._initial_level_stands = None, False
            raise DeviceError(
                f"{self.id}: the pump is {_PROMPTS.get(status, status)}; the driver will not take it over",
                hint="Someone is running the pump from its keypad or another program, or the pump "
                "restarted its program by itself after a power cut (Power Failure mode, Setup 'PF', "
                "manual sec. 8.1). Stop it at the pump, then reconnect the device.",
            )

        diameter = self.options.syringe_diameter_mm
        _, found = await self._ask("DIA", _DIAMETER)
        if not math.isclose(float(found.group(1)), diameter, abs_tol=0.0005):
            # Setting the diameter also clears the dispensed-volume counters (sec. 7.6).
            await self._ask(f"DIA{_wire_number(diameter)}")
            _, found = await self._ask("DIA", _DIAMETER)
            if not math.isclose(float(found.group(1)), diameter, abs_tol=0.0005):
                raise DeviceError(
                    f"{self.id}: the pump reports a syringe diameter of {found.group(1)} mm after being "
                    f"set to {_wire_number(diameter)} mm",
                    hint="Check the diameter on the pump's display and in the configuration.",
                )

        for step in ("PHN2", "FUNSTP", "PHN1", "FUNRAT"):
            await self._ask(step)

        _, found = await self._ask("VOL", _VOLUME)
        if found.group(2) != self._volume_unit:
            # At the keypad the units change only while "Volume Dispensed" reads zero (sec. 7.1.2).
            # Whether VOL UL / VOL ML insists on that too is not documented; the driver clears the
            # counter before every stroke anyway, so it clears both here first.
            for step in ("CLDINF", "CLDWDR", f"VOL{self._volume_unit}"):
                await self._ask(step)
            _, found = await self._ask("VOL", _VOLUME)
            if found.group(2) != self._volume_unit:
                raise DeviceError(
                    f"{self.id}: the pump keeps volume units {found.group(2)} after being set to "
                    f"{self._volume_unit}",
                    hint="Report this, with a serial log, to the driver's maintainers.",
                )

        # The level the configuration gives (initial_contents_ml) holds from now on: whoever
        # presses the Start/Stop key before the first stroke changes these counters (sec. 6.9).
        await self._read_counters()
        self._initial_level_stands = False  # used: a reconnect starts from an unknown level

    async def _wake(self) -> str:
        """The first status query after power-up answers with the reset alarm: ask twice."""
        reply = await self._exchange("")
        if reply.alarm == "R":
            reply = await self._exchange("")
        if reply.alarm is not None:
            # Already acknowledged by this reply.  Report it rather than clear it silently (F28).
            raise self._alarm_error("", reply)
        if reply.error is not None or reply.data:
            raise CommunicationError(
                f"{self.id}: {reply.raw!r} is not a status reply", hint=_OUT_OF_STEP_HINT
            )
        return reply.status

    async def identify(self) -> dict[str, Any]:
        """Model and firmware from ``VER``.  The protocol offers no serial number."""
        return dict(self._identity)

    # -- stopping -----------------------------------------------------------

    async def stop(self) -> None:
        """Send ``STP`` until a reply shows that the plunger is not moving (at most three times).

        STP while pumping pauses the program (reply status ``P``); while
        paused it resets the program (``S``).  What a stopped pump answers is
        not documented (finding F28): a status-only reply and ``?NA`` are both
        accepted, as long as the status says the pump is at rest.

        Any other answer does not confirm the stop, and STP is sent again:

        * An alarm: that reply acknowledged the alarm, and STP itself is
          taken as not carried out.
        * A status that says the pump is moving, or a refusal such as
          ``?IGN`` ("ignored due to a simultaneous new Phase start",
          sec. 10.3) or ``?COM``.  A moving status is also what arrives when
          STP reaches a pump that is still busy with the request before - it
          "will not accept any further communications until the current
          command has been processed" (sec. 10.2) - and that request's late
          reply turns up where STP's reply is expected.  stop() is called at
          exactly such moments: after a time-out, or after a cancellation
          that left a request without its reply.
        * No reply in time, or one that cannot be read.

        Repeating STP is safe: the second one finds the pump paused and resets
        its program, a third finds it stopped.  If no reply confirms the
        stop, the last failure is raised.

        The attempts share nine tenths of the time the lab gives a stop
        (:attr:`~labmux.device.Device.stop_timeout_s`): an STP waits for its
        reply at most for what is left of it, and none is sent once it is used
        up, so that stop() reports its own failure instead of being cancelled
        by the lab.  After an attempt that was not answered the transport
        first waits for the line to fall silent (its ``resync_settle_s``)
        before it writes the next STP; that wait is taken off what is left
        before the next attempt's time limit is set.

        A stroke that is still being prepared when stop() is called - its
        settings are on their way, RUN is not - does not start: the pump
        would confirm this STP, being at rest, and then be started by the RUN
        that follows it.
        """
        self._stops += 1
        problem: LabmuxError | None = None
        deadline = time.monotonic() + 0.9 * self.stop_timeout_s
        settle = 0.0  # how long the transport waits for silence before the next STP goes out
        for attempt in range(_STOP_ATTEMPTS):
            left = deadline - time.monotonic() - settle
            if attempt and left < _STOP_LEAST_S:
                assert problem is not None
                problem.message = (
                    f"{problem.message} (STP was sent {attempt} time(s); the time the lab gives a stop, "
                    f"{self.stop_timeout_s:g} s, does not allow another attempt)"
                )
                break
            limit = min(self.options.reply_timeout_s, max(left, _STOP_LEAST_S))
            try:
                reply = await self._exchange("STP", limit)
            except CommunicationError as exc:  # also a time-out: nothing confirmed, try again
                problem = exc
                # An exchange cut short leaves the line out of step: the transport resynchronises
                # (waits for silence) before it writes again, and that is not part of `limit`.
                settle = self._stream().resync_settle_s
                continue
            settle = 0.0
            if reply.alarm is not None:
                self._contents, self._initial_level_stands = None, False
                self._alarms += 1
                problem = DeviceError(
                    f"{self.id}: the pump answered STP with an alarm ({_ALARMS[reply.alarm][0]}); it "
                    "did not confirm that it stopped",
                    device_code=f"A?{reply.alarm}",
                    hint="Check the pump now and use its Start/Stop key if it is moving.",
                )
            elif reply.status not in _AT_REST:
                answer = f" and answers {reply.data}" if reply.data else ""
                problem = DeviceError(
                    f"{self.id}: after STP the pump reports that it is {_PROMPTS[reply.status]}{answer}",
                    device_code=reply.data if reply.error is not None else None,
                    hint="It may still be running. Use the Start/Stop key on the pump, or switch it off.",
                )
            elif reply.data in ("", "?NA"):
                return
            elif reply.error is not None:
                problem = DeviceError(
                    f"{self.id}: the pump refused STP: {_ERRORS[reply.error][0]}",
                    device_code=reply.data,
                    hint="Its status says it is not moving, but it did not accept STP. Check the pump, "
                    "the cable and the baud rate.",
                )
            else:
                problem = CommunicationError(
                    f"{self.id}: {reply.raw!r} is not a reply to 'STP'", hint=_OUT_OF_STEP_HINT
                )
        assert problem is not None
        raise problem

    async def stop_syringe(self) -> None:
        await self.stop()

    # -- properties ----------------------------------------------------------

    async def syringe_volume_ml(self) -> float:
        return self.options.syringe_volume_ml

    async def syringe_contents_ml(self) -> float | None:
        return self._contents

    @command(
        risk=Risk.MODERATE,
        checks=("The syringe holds the declared volume now (read it off the barrel)",),
    )
    async def declare_syringe_contents(
        self,
        contents_ml: Annotated[
            float,
            Q(ge=0, le=_MAX_SYRINGE_ML, description="Volume the syringe holds now, read off its barrel."),
        ],
    ) -> SyringeResult:
        """Tell the driver how much the syringe holds now, after a syringe change or a refill by hand.

        The pump cannot sense its plunger, so every later stroke is checked
        against this number. A wrong value lets a withdraw pull the plunger out
        of the barrel, or an infuse drive it into the end of the syringe until
        the motor stalls. Nothing in the pump is changed: the driver only asks
        it for its counters (DIS), so that it notices if the plunger is moved
        at the keypad between this moment and the next stroke.
        """
        # Whatever the plunger did before this moment is covered by the declaration, so the
        # counters are read now.  Read first: if the pump does not answer, or answers with an
        # alarm, nothing has been declared.
        await self._read_counters()
        self._contents = contents_ml
        return {"syringe_contents_ml": contents_ml}

    # -- strokes --------------------------------------------------------------

    async def precheck(self, command: str, params: Mapping[str, Any]) -> None:
        """Refuse strokes that do not fit the syringe, or that the pump's number format cannot express.

        No I/O: a status query here would acknowledge a pending alarm, and a
        precheck must not change anything.
        """
        if command not in ("withdraw", "infuse"):
            return
        self._check_fit(self._plan(command, float(params["volume_ml"]), float(params["flow_rate_ml_min"])))

    def _check_fit(self, plan: _Plan) -> None:
        """Refuse a stroke that the syringe, by the driver's count, cannot take or cannot give.

        Called by :meth:`precheck`, which the lab runs before it asks anyone
        for approval and again just before the command, and by the stroke
        itself: ``Device.invoke`` - a script without a lab - runs no precheck.
        """
        contents = self._contents
        if contents is None:
            return  # unknown level: the schema has already checked the syringe's capacity
        if plan.direction == "WDR" and contents + plan.volume_ml > self.options.syringe_volume_ml + 1e-9:
            free = self.options.syringe_volume_ml - contents
            raise InterlockError(
                f"{self.id}: withdrawing {plan.volume_ml:g} mL does not fit: the syringe holds "
                f"{contents:g} of {self.options.syringe_volume_ml:g} mL ({free:g} mL free)",
                hint="Infuse first, or withdraw at most the free volume. If the count is wrong, an operator "
                "can correct it with declare_syringe_contents.",
            )
        if plan.direction == "INF" and plan.volume_ml > contents + 1e-9:
            raise InterlockError(
                f"{self.id}: cannot infuse {plan.volume_ml:g} mL: the syringe holds {contents:g} mL",
                hint="Withdraw first, or infuse at most what the syringe holds. If the count is wrong, an "
                "operator can correct it with declare_syringe_contents.",
            )

    def _plan(self, command: str, volume_ml: float, rate_ml_min: float) -> _Plan:
        """Choose units and the wire text of volume and rate; refuse what cannot be sent faithfully."""
        direction: Direction = "WDR" if command == "withdraw" else "INF"
        if not (
            math.isfinite(volume_ml) and volume_ml > 0 and math.isfinite(rate_ml_min) and rate_ml_min > 0
        ):
            # The schema of the capability refuses these as well, but a volume of 0.0 must not
            # depend on it: to the pump it means "pump continuously" (sec. 6.7.1).
            raise InvalidParametersError(
                f"{self.id}: a stroke needs a volume and a flow rate above zero, not {volume_ml:g} mL at "
                f"{rate_ml_min:g} mL/min",
                hint="Give the volume in mL and the flow rate in mL/min, both greater than 0.",
            )
        unit_ml = _VOLUME_UNIT_ML[self._volume_unit]
        volume_text = _wire_number(volume_ml / unit_ml)
        if volume_text is None or abs(float(volume_text) * unit_ml - volume_ml) > _MAX_ROUNDING * volume_ml:
            raise InvalidParametersError(
                f"{self.id}: {volume_ml:g} mL cannot be sent to the pump without rounding it by more than "
                f"{_MAX_ROUNDING:.1%} (at most 4 digits and 3 decimals in {self._volume_unit})",
                hint="Use a volume with fewer significant digits, or a larger one.",
            )
        # The unit that gives the largest number below 1000 keeps the most significant digits.
        slowest, fastest = self._flow_range
        best: tuple[float, str, str] | None = None
        for unit, factor in _RATE_UNIT_ML_MIN.items():
            text = _wire_number(rate_ml_min / factor)
            if text is None:
                continue
            # Rounding to four digits must not leave the syringe's range: at its top 500.48 mL/hr
            # (B-D 10 mL) would be sent as 500.5, which the pump refuses - the table in sec. 12.7
            # gives 500.4.  Take the next number inside instead.
            last_digit = 10.0 ** -len(text.partition(".")[2])
            if float(text) * factor > fastest:
                text = _wire_number(float(text) - last_digit)
            elif float(text) * factor < slowest:
                text = _wire_number(float(text) + last_digit)
            if text is not None and (best is None or float(text) > best[0]):
                best = (float(text), text, unit)
        if (
            best is None
            or abs(best[0] * _RATE_UNIT_ML_MIN[best[2]] - rate_ml_min) > _MAX_ROUNDING * rate_ml_min
        ):
            raise InvalidParametersError(
                f"{self.id}: a flow rate of {rate_ml_min:g} mL/min cannot be sent to the pump without "
                f"rounding it by more than {_MAX_ROUNDING:.1%}",
                hint="Use a rate with fewer significant digits.",
            )
        _, rate_text, rate_unit = best
        # What the pump's counter must show for the stroke to count as done, and what it must
        # not exceed: the volume as sent, give or take the rounding the driver itself allows,
        # and the last digit of the number (half of it below, all of it above).
        sent_ml = float(volume_text) * unit_ml
        digit_ml = 10.0 ** -len(volume_text.partition(".")[2]) * unit_ml
        return _Plan(
            direction,
            volume_ml,
            volume_text,
            rate_text,
            rate_unit,
            rate_ml_min,
            least_ml=sent_ml * (1 - _MAX_ROUNDING) - digit_ml / 2,
            most_ml=sent_ml * (1 + _MAX_ROUNDING) + digit_ml,
        )

    async def withdraw(self, volume_ml: float, flow_rate_ml_min: float) -> SyringeResult:
        return await self._stroke(self._plan("withdraw", volume_ml, flow_rate_ml_min))

    async def infuse(self, volume_ml: float, flow_rate_ml_min: float) -> SyringeResult:
        return await self._stroke(self._plan("infuse", volume_ml, flow_rate_ml_min))

    async def _stroke(self, plan: _Plan) -> SyringeResult:
        """Program one stroke, run it, poll it to its end and count what it moved."""
        self._check_fit(plan)
        stops = self._stops
        await self._prepare(plan)
        moving = "I" if plan.direction == "INF" else "W"
        expected_s = plan.volume_ml / plan.rate_ml_min * 60
        deadline_s = (
            self._real_seconds(expected_s * (1 + self.options.stroke_margin)) + self.options.stroke_margin_s
        )
        poll_s = self._real_seconds(self.options.poll_interval_s)
        verb = "infusing" if plan.direction == "INF" else "withdrawing"
        before = self._contents
        if self._stops != stops:
            # stop_syringe, or a stop of the device, while the settings were on their way.  The
            # pump was at rest and confirmed it; RUN now would start the plunger after a stop
            # that someone was told had worked.  Nothing awaits between this check and RUN: a
            # stop that comes later puts its STP on the line behind RUN, and the poll sees it.
            raise CommandStoppedError(
                f"{self.id}: the pump was told to stop while the stroke was being prepared. "
                "RUN was not sent.",
                hint="stop_syringe or a stop of the device arrived before the plunger moved: nothing "
                "was pumped and the syringe holds what it held. Repeat the request if the stroke is "
                "still wanted.",
            )
        started = time.monotonic()
        delivered = 0.0
        try:
            # From here on the plunger may move.  Nothing is ever repeated: on any doubt,
            # stop the pump and report the level as unknown.
            status, _ = await self._ask("RUN")
            # The reply to RUN carries the new status (F27: 00I).  S is accepted as well - a
            # very short stroke may be over already, and the counter decides below - but not
            # the other direction, or a program that is doing something else.
            if status not in (moving, "S"):
                raise DeviceError(
                    f"{self.id}: after RUN the pump reports that it is {_PROMPTS[status]}, not {verb}",
                    hint="The pump is not doing what the stroke asked for; its keypad or the inputs "
                    "of its TTL connector may have intervened. The driver sends STP when it sees this "
                    "(details.pump_stopped says whether the pump confirmed). Check the pump and declare "
                    "the syringe contents.",
                )
            while True:
                await asyncio.sleep(poll_s)
                status, _ = await self._ask("")
                _, delivered = await self._dispensed(plan.direction)
                report_progress(
                    delivered / plan.volume_ml, f"{verb}: {delivered:.4g} of {plan.volume_ml:g} mL"
                )
                if delivered > plan.most_ml:
                    # Volume 0 means "pump continuously" (sec. 6.7.1), and after phase 1 the
                    # program goes on to whatever phase 2 is (sec. 12.4): do not wait for the
                    # time limit while the plunger travels on.
                    raise DeviceError(
                        f"{self.id}: the pump has moved {delivered:g} mL in a stroke of {plan.volume_ml:g} mL",
                        hint="The pump runs past the volume it was sent: its pumping program may have "
                        "been changed at the keypad (reconnect the device, which programs it again), or "
                        "its counter was not cleared. The driver sends STP when it sees this "
                        "(details.pump_stopped says whether the pump confirmed). Check the syringe and "
                        "declare its contents.",
                    )
                if status == "S":
                    break
                if status == "P":
                    # STP while pumping pauses the program (F27): the stroke was stopped.
                    raise CommandStoppedError(
                        f"{self.id}: the pump became {_PROMPTS[status]} during the stroke: it was stopped "
                        f"after {delivered:g} of {plan.volume_ml:g} mL",
                        hint="Someone stopped the stroke: at the pump's keypad, or with stop_syringe or a "
                        "stop of the device in labmux. Check the pump and the syringe, declare the syringe "
                        "contents, and repeat what is still needed.",
                    )
                if status != moving:
                    raise DeviceError(
                        f"{self.id}: the pump became {_PROMPTS[status]} during the stroke",
                        hint="Someone changed the stroke at the pump's keypad or from another program. "
                        "Check the pump and the syringe, declare the syringe contents, and repeat what is "
                        "still needed.",
                    )
                if time.monotonic() - started > deadline_s:
                    raise CommandTimeoutError(
                        f"{self.id}: the stroke did not finish within {deadline_s:.1f} s "
                        f"(expected {self._real_seconds(expected_s):.1f} s)",
                        hint="The driver sends STP when the time is up (details.pump_stopped says whether "
                        "the pump confirmed). Check the syringe size in the options against the "
                        "installed syringe, and the pump itself. If details.delivered_ml is the whole "
                        "volume, the pump's program did not stop after the stroke: reconnect the device, "
                        "which programs it again.",
                    )
            if delivered < plan.least_ml:
                raise CommandStoppedError(
                    f"{self.id}: the pump stopped after {delivered:g} of {plan.volume_ml:g} mL",
                    hint="Someone stopped the pump before the stroke was complete: at its keypad, or "
                    "with stop_syringe or a stop of the device in labmux. Check the syringe, declare its "
                    "contents, and repeat what is still needed.",
                )
        except asyncio.CancelledError:
            # Interrupted: stop the plunger and count what it moved.  Shielded so that a
            # second cancellation cannot cut the stop short; the lab calls stop() as well,
            # and takes the device out of service if that one is not confirmed either.
            self._contents = None
            _, counted = await asyncio.shield(asyncio.ensure_future(self._halt(plan.direction)))
            self._contents = self._counted(before, plan.direction, counted)
            raise
        except LabmuxError as exc:
            self._contents = None
            unconfirmed, counted = await asyncio.shield(asyncio.ensure_future(self._halt(plan.direction)))
            outcome = {
                "delivered_ml": counted,
                "requested_ml": plan.volume_ml,
                "syringe_contents_ml": None,
                "pump_stopped": unconfirmed is None,
            }
            if unconfirmed is not None:
                # A failed stroke with a pump that may still be moving must not look like any
                # other failed stroke: its outcome is unknown, and the lab takes the device out
                # of service until an operator has reconnected it.
                raise OutcomeUnknownError(
                    f"{exc.message.rstrip('.')}. The pump did not confirm that it stopped: "
                    f"{unconfirmed.message.removeprefix(f'{self.id}: ')}",
                    hint="The pump may still be moving. A person must look at it now and stop it with its "
                    "Start/Stop key or its power switch. Afterwards an operator reconnects the device and "
                    "declares the syringe contents.",
                    details={
                        **exc.details,
                        **outcome,
                        "stroke_error": exc.code,
                        "stop_error": unconfirmed.code,
                    },
                ) from exc
            for key, value in outcome.items():
                exc.details.setdefault(key, value)
            if exc.retryable:
                # A time-out or a reply that could not be read: retryable where it happens to a
                # request by itself, but not as the end of a stroke that had begun.
                kind = (
                    _StrokeTimeoutError if isinstance(exc, CommandTimeoutError) else _StrokeCommunicationError
                )
                raise kind(
                    exc.message, hint=f"{exc.hint or ''} {_STROKE_STARTED_HINT}".strip(), details=exc.details
                ) from exc
            raise
        except Exception:
            # Neither the pump nor the line: a fault in the driver or in something it calls.
            # RUN may have been sent all the same, so the plunger is stopped before the fault
            # is passed on, and the level is unknown.
            self._contents = None
            await asyncio.shield(asyncio.ensure_future(self._halt(plan.direction)))
            raise
        self._contents = self._counted(before, plan.direction, delivered)
        return {"syringe_contents_ml": self._contents, "delivered_ml": delivered}  # type: ignore[typeddict-unknown-key]

    async def _prepare(self, plan: _Plan) -> None:
        """Before RUN: pump at rest, diameter and counters as expected, phase 1, cleared, set, read back."""
        status, _ = await self._ask("")
        if status == "P":
            # RUN would resume the paused program (sec. 7.7); STP cancels the pause (sec. 10.4.2).
            status, _ = await self._ask("STP")
        if status != "S":
            # Whoever runs the pump moves the plunger: the driver's count is no longer the level.
            self._contents = None
            raise InterlockError(
                f"{self.id}: the pump is {_PROMPTS.get(status, status)}; it must be stopped before a stroke",
                hint="Someone is running the pump from its keypad, so the fill level is unknown now. Stop "
                "it there, or with stop_syringe; then check the syringe and declare its contents.",
            )
        # The diameter decides how far the plunger travels for a volume, and the keypad can change
        # it whenever the program is not operating (sec. 7.1): having checked it at connect is not
        # enough.  A query writes nothing to the pump's memory.
        _, found = await self._ask("DIA", _DIAMETER)
        if not math.isclose(float(found.group(1)), self.options.syringe_diameter_mm, abs_tol=0.0005):
            self._contents = None  # another diameter usually means another syringe
            raise InterlockError(
                f"{self.id}: the pump is set to a syringe diameter of {found.group(1)} mm, the "
                f"configuration says {_wire_number(self.options.syringe_diameter_mm)} mm. RUN was not sent.",
                hint="Someone changed the diameter at the pump's keypad since the device was connected, "
                "probably together with the syringe. Check which syringe is installed. If it changed, "
                "correct syringe_diameter_mm and syringe_volume_ml in the configuration. Then reconnect "
                "the device, which writes the configured diameter to the pump, and declare the syringe "
                "contents.",
            )
        # The counters change only when the plunger moves.  If they no longer read what the
        # driver last read, someone moved it meanwhile - the Start/Stop key runs the program
        # again, which is the last stroke (sec. 6.9) - and the fill level the caller relied on
        # is wrong by that much.
        seen = self._counters
        _, now = await self._read_counters()
        if (
            self._contents is not None
            and seen is not None
            and not all(
                math.isclose(a, b, rel_tol=1e-3, abs_tol=1e-6) for a, b in zip(seen, now, strict=True)
            )
        ):
            self._contents = None
            raise InterlockError(
                f"{self.id}: the pump's counters have changed since the driver last read them (infused "
                f"{seen[0]:g} -> {now[0]:g} mL, withdrawn {seen[1]:g} -> {now[1]:g} mL): someone used "
                "the pump without the driver. RUN was not sent.",
                hint="The pump was run from its keypad (the Start/Stop key repeats the last stroke) or "
                "from another program, or its counters were cleared there: the fill level is unknown "
                "now. Check the syringe, declare its contents with declare_syringe_contents, and repeat "
                "the request if it still fits.",
            )
        await self._select_phase_1()
        self._counters = None  # until CLD has answered, nobody knows what the counter reads
        await self._ask(f"CLD{plan.direction}")
        self._counters = (0.0, now[1]) if plan.direction == "INF" else (now[0], 0.0)
        # Ask what phase 1 holds, and send only what differs: "do not re-send unchanged settings
        # in loops because every set is written to non-volatile memory" (F28; sec. 10.4).  A
        # dosing loop of equal strokes then writes nothing at all.
        wrong = await self._differences(plan, exact=True)
        if wrong:
            for step in wrong:
                await self._ask(step)
            # Read back: proves the values and that replies are in step (module docstring).
            wrong = await self._differences(plan, exact=False)
        # The stroke is judged by its counter, which therefore has to start at zero; and the
        # last reply before RUN shows once more that nobody has started the pump meanwhile.
        status, counted = await self._dispensed(plan.direction)
        if status != "S":
            self._contents = None  # started at the keypad meanwhile: the plunger has moved
            raise InterlockError(
                f"{self.id}: the pump became {_PROMPTS[status]} while the stroke was being prepared. "
                "RUN was not sent.",
                hint="Someone is using the pump's keypad. Stop it there, or with stop_syringe, check the "
                "syringe and declare its contents before the next stroke.",
            )
        problems = list(wrong.values())
        if counted != 0:
            problems.append(f"counter at {counted:g} mL after CLD{plan.direction}")
        if problems:
            raise DeviceError(
                f"{self.id}: the pump does not hold the settings it was sent: {'; '.join(problems)}. "
                "RUN was not sent.",
                hint="Someone may be changing settings at the keypad, or the firmware formats values "
                "differently. Repeat the request once; if it fails again, report it with a serial log.",
            )

    async def _differences(self, plan: _Plan, *, exact: bool) -> dict[str, str]:
        """Ask phase 1 for rate, volume and direction; return what is not as ``plan`` needs it.

        The keys are the commands that set it right, in the order they are
        sent (direction, rate with its unit, volume); the values say what was
        found instead.  ``exact``: a number counts as held only if it is the
        very number the driver would send; otherwise it may be printed
        differently, within 0.1 % - the check after a set.
        """
        _, rate = await self._ask("RAT", _RATE)
        _, volume = await self._ask("VOL", _VOLUME)
        _, direction = await self._ask("DIR", _DIRECTION)
        if volume.group(2) != self._volume_unit:
            # The keypad can change the volume units (sec. 7.1.2).  A volume is sent as a bare
            # number, which the pump would take in its own units - 5.000 as 5 uL - so none is
            # sent.  Only connect sets the units: it clears both counters first.
            raise InterlockError(
                f"{self.id}: the pump counts volumes in {volume.group(2)}; the driver set it to "
                f"{self._volume_unit} when it connected. RUN was not sent.",
                hint="Someone changed the volume units at the pump's keypad. Nothing was pumped and the "
                "syringe holds what it held. Reconnect the device, which sets the units again, then "
                "repeat the request.",
            )
        wrong: dict[str, str] = {}
        # STK ("Sticky Direction", sec. 6.8.1) is what a stopped pump answers when the direction
        # was left to its TTL input: not a direction the driver can run a stroke with.
        if direction.group(0) != plan.direction:
            wrong[f"DIR{plan.direction}"] = f"direction {direction.group(0)} instead of {plan.direction}"
        if rate.group(2) != plan.rate_unit or not _same(rate.group(1), plan.rate_text, exact=exact):
            wrong[f"RAT{plan.rate_text}{plan.rate_unit}"] = (
                f"rate {rate.group(0)} instead of {plan.rate_text}{plan.rate_unit}"
            )
        if not _same(volume.group(1), plan.volume_text, exact=exact):
            wrong[f"VOL{plan.volume_text}"] = (
                f"volume {volume.group(0)} instead of {plan.volume_text}{self._volume_unit}"
            )
        return wrong

    async def _select_phase_1(self) -> None:
        """Make phase 1 the phase that ``RAT``, ``VOL`` and ``DIR`` refer to (sec. 10.4.1).

        The manual: "During a Pumping Program's operation, the currently
        selected Phase can change automatically."  Whether it is back at 1
        when the program has stopped is not said, and the keypad can select
        any phase.  The query answers ``<n>[<n>]`` - ``1`` or ``01``.
        ``PHN1`` is sent only if needed, because every set is written to the
        pump's non-volatile memory.
        """
        _, selected = await self._ask("PHN", _PHASE)
        if int(selected.group(0)) == 1:
            return
        await self._ask("PHN1")
        _, selected = await self._ask("PHN", _PHASE)
        if int(selected.group(0)) != 1:
            raise DeviceError(
                f"{self.id}: the pump keeps phase {int(selected.group(0))} selected after PHN1. "
                "RUN was not sent.",
                hint="Someone may be using the pump's keypad (Program Entry Mode). Repeat the request "
                "once; if it fails again, report it with a serial log.",
            )

    async def _read_counters(self) -> tuple[str, tuple[float, float]]:
        """The status and the pump's two counters - infused, withdrawn - in mL (``DIS``, sec. 10.4.2)."""
        status, found = await self._ask("DIS", _DISPENSED)
        infused, withdrawn, unit = found.groups()
        factor = _VOLUME_UNIT_ML[unit]
        self._counters = (
            round(float(infused) * factor, _ML_DECIMALS),
            round(float(withdrawn) * factor, _ML_DECIMALS),
        )
        return status, self._counters

    async def _dispensed(self, direction: Direction) -> tuple[str, float]:
        """The status and the pump's counter for ``direction`` in mL."""
        status, counters = await self._read_counters()
        return status, counters[0 if direction == "INF" else 1]

    async def _halt(self, direction: Direction) -> tuple[LabmuxError | None, float | None]:
        """Stop the pump after a stroke went wrong; say whether it confirmed, and what it counted.

        Returns ``(None, mL)`` when the pump is at rest and its counter can be
        trusted, ``(None, None)`` when it is at rest but the counter could not
        be read or an alarm turned up, and ``(error, None)`` when the pump did
        not confirm that it stopped.

        The counter is read with ``DIS``, whose reply carries the status once
        more.  If that status says the pump is moving although a reply to STP
        said it was not - a late status-only reply can be taken for STP's -
        the pump is stopped again.
        """
        alarms = self._alarms
        doubt: LabmuxError | None = None
        for _ in range(2):
            try:
                await self.stop()
            except LabmuxError as exc:
                return exc, None
            try:
                status, moved = await self._dispensed(direction)
            except LabmuxError:
                return None, None
            if status in _AT_REST:
                return None, moved if self._alarms == alarms else None
            doubt = DeviceError(
                f"{self.id}: after a reply that confirmed STP the pump reports that it is {_PROMPTS[status]}",
                hint="It may still be running. Use the Start/Stop key on the pump, or switch it off.",
            )
        return doubt, None

    def _counted(self, before: float | None, direction: Direction, moved: float | None) -> float | None:
        """The syringe contents after a stroke moved ``moved`` mL from a level of ``before``."""
        if before is None or moved is None:
            return None
        change = moved if direction == "WDR" else -moved
        return round(min(self.options.syringe_volume_ml, max(0.0, before + change)), _ML_DECIMALS)


def _same(received: str, sent: str, *, exact: bool = False) -> bool:
    """Whether a number the pump answers is the one the driver sends (it may print it differently).

    The tolerance is relative only: with an absolute one a read-back of
    ``0.000`` - no volume, which the pump takes as "pump continuously"
    (sec. 6.7.1) - would pass for a ``0.001`` that was sent.  ``exact``
    allows another notation (``5.`` for ``5.000``) but no other value.
    """
    if exact:
        return float(received) == float(sent)
    return math.isclose(float(received), float(sent), rel_tol=1e-3, abs_tol=0.0)


# ---------------------------------------------------------------------------
# the emulator


@dataclass
class _EmulatedPhase:
    """The data of one phase of the emulated pumping program (sec. 10.4)."""

    rate: float = 0.0
    rate_units: str = "MH"
    #: "Volume to be Dispensed" in the pump's volume units; 0 = pump continuously.
    target: float = 0.0
    direction: str = "INF"


class Ne1000Emulator(Emulator):
    """The pump's side of the wire in Basic mode, written from the manual for tests and simulation.

    Deliberately shares no parsing or formatting code with the driver, so that
    a mistake in one is not hidden by the same mistake in the other.  It
    models what the driver relies on (sec. 7, 10 and 12 of the manual): the
    address filter and the stripping of spaces and control characters; the
    reset alarm on the first command after power-up, reported once with the
    command not carried out; ``DIA`` with its volume-unit rule and counter
    reset; a pumping program whose phases each hold a rate, a volume and a
    direction, with ``PHN`` selecting the phase that ``RAT``, ``VOL``,
    ``DIR`` and ``FUN`` refer to (only rate and stop functions are acted
    upon; ``RAT`` and ``VOL`` are "applicable only with Rate Data
    Functions"); ``RAT`` with the rate limits of the syringe; ``RUN`` (start
    phase 1, or resume when paused), ``STP`` (pause, then reset), ``PUR``,
    ``DIS``, ``CLD`` and ``VER``; ``?NA`` for settings while the program is
    active; and dispensing in time, which stops at the target volume if
    phase 2 is a stop function - and otherwise pumps on, the hazard of the
    manual's troubleshooting note (sec. 12.4).

    Time is ``clock() * time_scale``: the state is brought up to date
    whenever a command arrives, without background tasks.

    Switches for what the research could not settle (finding F28, and the
    review of this driver) - the driver's tests run against every setting:

    :param stop_when_stopped: reply to ``STP`` when already stopped:
        ``"status"`` (``00S``) or ``"not_applicable"`` (``00S?NA``).
    :param large_numbers: how values of 1000 and more are printed:
        ``"integer"`` (``1500``) or ``"trailing_point"`` (``1500.``).
    :param alarm_data: an alarm reply to a query also carries the data the
        query would have returned (``00A?RNE1000V3.923``).
    :param address_digits: ``2`` (``00S``, what every log shows) or ``1``
        (``0S``, what the grammar allows) for addresses below 10.
    :param power_up_alarm: report ``A?R`` on the first command after power-up.
    :param alarm_blocks_command: ``True`` - the command that is answered
        with an alarm is not carried out, the reading of NESP-Lib, LabMCP
        and finding F24 - or ``False`` - it is carried out all the same.
        The manual says only that an alarm "must be acknowledged before any
        data is changed or the pump is started" (sec. 10.3).
    :param settings_while_paused: whether a paused program counts as
        "operating", in which case sets are refused: ``"refused"``
        (``?NA``) or ``"accepted"`` - the set is carried out and the paused
        program is reset, as the description of ``RAT`` suggests ("the
        Pumping Program would re-start from Phase 1 after the rate is
        changed while paused", sec. 10.4.1).
    :param safe_mode: the pump was left in Safe mode.
    :param safe_mode_basic_packets: what a pump in Safe mode does with a
        Basic-mode packet, which the manual does not say: ``"com_error"`` -
        it answers ``?COM`` in Safe framing
        (``<STX><length><data><CRC-16><ETX>``) - or ``"ignored"`` - it
        stays silent.
    :param selected_phase_follows_program: "During a Pumping Program's
        operation, the currently selected Phase can change automatically"
        (sec. 10.4.1).  ``True``: the selected phase moves with the program
        and stays where the program ended (phase 2 after one stroke).
        ``False``: it is phase 1 again whenever the program is stopped.
    :param settings_on_any_phase: what ``RAT`` and ``VOL`` do on a phase
        whose function is not a rate function: ``False`` - ``?NA``, as
        "applicable only with Rate Data Functions" suggests - or ``True`` -
        the phase stores and returns them all the same.
    :param phase_digits: the reply to the ``PHN`` query: ``2`` (``01``, as
        on the display) or ``1`` (``1``); the grammar allows both.
    :param commands_while_busy: what happens to a command that arrives
        while the reply to the one before is still outstanding (see
        ``withhold_replies``): ``"carried_out_late"`` or ``"dropped"`` - the
        pump "will not accept any further communications until the current
        command has been processed" (sec. 10.2).  Either way the late reply
        arrives where the reply to the new command is expected.
    :param units_need_cleared_counters: ``VOL UL`` / ``VOL ML`` answer
        ``?NA`` unless both dispensed counters are zero, as the keypad
        procedure of sec. 7.1.2 demands.

    Test hooks: ``received`` and ``sent`` hold every packet (``dropped``
    those the busy pump lost); ``stall_at_ml`` stalls the next stroke after
    that many mL (alarm ``A?S``, program paused); :meth:`raise_alarm` makes
    an alarm occur at a given command; ``withhold_replies`` keeps the next
    replies back and lets each arrive just before the following reply, as a
    late reply would; :meth:`replace_next_reply` puts other bytes on the
    wire instead of the next reply (the command is still carried out).
    ``rate``, ``rate_units``, ``target`` and ``direction`` are those of the
    selected phase.
    """

    TOP_SPEED_MM_MIN = 51.005  # sec. 12.5
    LOW_SPEED_MM_HR = 0.04205
    RATE_UNITS_ML_MIN = {"UM": 0.001, "MM": 1.0, "UH": 0.001 / 60, "MH": 1 / 60}
    RATE_FUNCTIONS = ("RAT", "FIL", "INC", "DEC")  # sec. 10.4.1, "Rate Data Functions"

    def __init__(
        self,
        *,
        address: int = 0,
        time_scale: float = 1.0,
        stop_when_stopped: Literal["status", "not_applicable"] = "status",
        large_numbers: Literal["integer", "trailing_point"] = "integer",
        alarm_data: bool = False,
        address_digits: Literal[1, 2] = 2,
        power_up_alarm: bool = True,
        alarm_blocks_command: bool = True,
        settings_while_paused: Literal["refused", "accepted"] = "refused",
        safe_mode: bool = False,
        safe_mode_basic_packets: Literal["com_error", "ignored"] = "com_error",
        selected_phase_follows_program: bool = False,
        settings_on_any_phase: bool = False,
        phase_digits: Literal[1, 2] = 2,
        commands_while_busy: Literal["carried_out_late", "dropped"] = "carried_out_late",
        units_need_cleared_counters: bool = False,
        firmware: str = "NE1000V3.923",
        diameter_mm: float = 14.43,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.address = address
        self.time_scale = time_scale
        self.stop_when_stopped = stop_when_stopped
        self.large_numbers = large_numbers
        self.alarm_data = alarm_data
        self.address_digits = address_digits
        self.power_up_alarm = power_up_alarm
        self.alarm_blocks_command = alarm_blocks_command
        self.settings_while_paused = settings_while_paused
        self.safe_mode = safe_mode
        self.safe_mode_basic_packets = safe_mode_basic_packets
        self.selected_phase_follows_program = selected_phase_follows_program
        self.settings_on_any_phase = settings_on_any_phase
        self.phase_digits = phase_digits
        self.commands_while_busy = commands_while_busy
        self.units_need_cleared_counters = units_need_cleared_counters
        self.firmware = firmware
        self.clock = clock
        # Kept in non-volatile memory: survives reset().
        self.diameter_mm = diameter_mm
        self.volume_units = "UL" if diameter_mm <= 14.0 else "ML"
        self.units_override = False
        #: The selected phase: the one RAT, VOL, DIR and FUN refer to.
        self.phase = 1
        self.phases: dict[int, _EmulatedPhase] = {}
        # Phase 2 is not a stop: a pump fresh from someone else's program does not stop.
        self.functions: dict[int, str] = {1: "RAT", 2: "RAT"}
        # Test hooks.
        self.received: list[bytes] = []
        self.sent: list[bytes] = []
        self.dropped: list[bytes] = []
        self.stall_at_ml: float | None = None
        self.withhold_replies = 0
        self._held: list[bytes] = []
        self._replacements: list[bytes] = []
        self._alarm_on: tuple[str, str] | None = None
        self.reset()

    def reset(self) -> None:
        """Power-up: the program is stopped, the counters are zero, the reset alarm is pending."""
        self.state = "S"
        self.alarm: str | None = "R" if self.power_up_alarm else None
        self.infused_ml = 0.0
        self.withdrawn_ml = 0.0
        self.run_ml = 0.0  # delivered since the current phase started
        self.continuous = False
        self._pending = b""
        self._held = []
        self._last = self._now()

    def raise_alarm(self, alarm: str, *, on_command: str) -> None:
        """Make alarm ``alarm`` (``R``, ``S``, ``T``, ``E``, ``O``) occur just before ``on_command`` arrives."""
        self._alarm_on = (on_command, alarm)

    def release_withheld(self) -> bytes:
        """Hand over the replies kept back by ``withhold_replies`` (to inject them by hand)."""
        held, self._held = b"".join(self._held), []
        return held

    def replace_next_reply(self, raw: bytes) -> None:
        """Send ``raw`` instead of the next reply (the command is carried out all the same)."""
        self._replacements.append(raw)

    # -- the program ------------------------------------------------------------

    def _data(self, number: int) -> _EmulatedPhase:
        return self.phases.setdefault(number, _EmulatedPhase())

    @property
    def rate(self) -> float:
        return self._data(self.phase).rate

    @rate.setter
    def rate(self, value: float) -> None:
        self._data(self.phase).rate = value

    @property
    def rate_units(self) -> str:
        return self._data(self.phase).rate_units

    @rate_units.setter
    def rate_units(self, value: str) -> None:
        self._data(self.phase).rate_units = value

    @property
    def target(self) -> float:
        return self._data(self.phase).target

    @target.setter
    def target(self, value: float) -> None:
        self._data(self.phase).target = value

    @property
    def direction(self) -> str:
        return self._data(self.phase).direction

    @direction.setter
    def direction(self, value: str) -> None:
        self._data(self.phase).direction = value

    def _takes_rate_data(self) -> bool:
        """Whether RAT and VOL apply to the selected phase (sec. 10.4.1)."""
        return self.settings_on_any_phase or self.functions.get(self.phase, "RAT") in self.RATE_FUNCTIONS

    # -- time -----------------------------------------------------------------

    def _now(self) -> float:
        return self.clock() * self.time_scale

    def _area_mm2(self) -> float:
        return math.pi * self.diameter_mm**2 / 4

    def _advance(self) -> None:
        now = self._now()
        minutes, self._last = (now - self._last) / 60, now
        if self.state not in ("I", "W", "X"):
            return
        running = self._data(1)  # RUN starts phase 1; phase 2 is a stop or "pump on" (below)
        if self.state == "X":
            ml_min = self._area_mm2() * self.TOP_SPEED_MM_MIN / 1000
        else:
            ml_min = running.rate * self.RATE_UNITS_ML_MIN[running.rate_units]
        moved = ml_min * minutes
        finished = False
        target_ml = running.target * (0.001 if self.volume_units == "UL" else 1.0)
        if self.state != "X" and not self.continuous and target_ml > 0 and self.run_ml + moved >= target_ml:
            moved, finished = target_ml - self.run_ml, True
        if self.stall_at_ml is not None and self.run_ml + moved >= self.stall_at_ml:
            # Sec. 7.8: the pump stops, pausing the program, and raises the stall alarm.
            moved, finished = max(0.0, self.stall_at_ml - self.run_ml), False
            self.state, self.alarm, self.stall_at_ml = "P", "S", None
        self.run_ml += moved
        if running.direction == "WDR":
            self.withdrawn_ml += moved
        else:
            self.infused_ml += moved
        if finished:
            if self.selected_phase_follows_program:
                self.phase = 2
            if self.functions.get(2) == "STP":
                self.state, self.run_ml = "S", 0.0
            else:
                self.continuous = True  # on to phase 2, modelled as pumping on at the same rate

    # -- the wire ---------------------------------------------------------------

    def receive(self, data: bytes) -> bytes:
        self._pending += data
        out = b""
        while b"\r" in self._pending:
            line, self._pending = self._pending.split(b"\r", 1)
            out += self._answer(line)
        return out

    def _answer(self, line: bytes) -> bytes:
        self.received.append(line + b"\r")
        if self.safe_mode and self.safe_mode_basic_packets == "ignored":
            return b""
        # Sec. 10.2.2: spaces and control characters are stripped, text is upper-cased.
        text = "".join(ch for ch in line.decode("latin-1") if " " < ch <= "~").upper()
        prefix = re.match(r"\*|\d{1,2}", text)
        command = text[prefix.end() :] if prefix else text
        system = prefix is not None and prefix.group() == "*"
        # Sec. 10.2: no address means address 0; other addresses are ignored.
        if not system and int(prefix.group() if prefix else "0") != self.address:
            return b""
        if self._held and self.commands_while_busy == "dropped":
            # Sec. 10.2: nothing is accepted until the command before has been processed.  This
            # command is lost, and the reply that was outstanding arrives where its own would be.
            self.dropped.append(line + b"\r")
            late, self._held = b"".join(self._held), []
            self.sent.append(late)
            return late
        self._advance()
        if self._alarm_on is not None and self._alarm_on[0] == command:
            self.alarm, self._alarm_on = self._alarm_on[1], None
        head = f"{self.address:02d}" if self.address_digits == 2 else str(self.address)
        if self.safe_mode:
            body = f"{head}{self.state}?COM"
        elif system:
            body = f"{head}{self.state}?"  # system commands are not modelled
        elif self.alarm is not None:
            # Sec. 10.3: reporting the alarm acknowledges it.  That the command is not carried
            # out is how other drivers read the manual (F24), hence the switch.
            body = f"{head}A?{self.alarm}"
            self.alarm = None
            if self.alarm_data and command in ("VER", "DIA", "VOL", "RAT", "DIR", "DIS"):
                body += self._execute(command)
            elif not self.alarm_blocks_command:
                self._execute(command)
        else:
            data = self._execute(command)
            self._advance()
            body = f"{head}{self.state}{data}"
        reply = self._frame(body)
        if self._replacements:
            reply = self._replacements.pop(0)
        if self.withhold_replies > 0:
            self.withhold_replies -= 1
            self._held.append(reply)
            return b""
        reply, self._held = b"".join(self._held) + reply, []
        self.sent.append(reply)
        return reply

    def _frame(self, body: str) -> bytes:
        payload = body.encode("ascii")
        if self.safe_mode:  # sec. 10.2.3: length counts itself, the data, the CRC and ETX
            crc = binascii.crc_hqx(payload, 0)
            return bytes([0x02, len(payload) + 4]) + payload + crc.to_bytes(2, "big") + b"\x03"
        return b"\x02" + payload + b"\x03"

    def _number(self, text: str) -> float | None:
        """A ``<float>`` as the pump reads it: 4 digits and a point at most, 3 decimals at most."""
        if not re.fullmatch(r"\d*\.?\d*", text) or not re.search(r"\d", text):
            return None
        if len(text.replace(".", "")) > 4 or len(text.partition(".")[2]) > 3:
            return None
        return float(text)

    def _print(self, value: float) -> str:
        """A number as the pump prints it: four significant digits (F27: ``0.000``, ``20.00``)."""
        if value >= 999.95:
            whole = str(round(value))
            return whole if self.large_numbers == "integer" else whole + "."
        for decimals in (3, 2, 1):
            out = f"{value:.{decimals}f}"
            if len(out) <= 5:
                return out
        return f"{value:.1f}"

    def _rate_fits(self, value: float, units: str) -> bool:
        ml_min = value * self.RATE_UNITS_ML_MIN[units]
        top = self._area_mm2() * self.TOP_SPEED_MM_MIN / 1000
        low = self._area_mm2() * self.LOW_SPEED_MM_HR / 60 / 1000
        return low * (1 - 1e-6) <= ml_min <= top * (1 + 1e-6)

    def _execute(self, command: str) -> str:
        """Carry out one command (sec. 10.4); return the data field of the reply."""
        data = self._carry_out(command)
        is_set = data == "" and command not in ("", "STP", "RUN", "PUR")
        if is_set and self.state == "P" and self.settings_while_paused == "accepted":
            self.state, self.run_ml = "S", 0.0  # a set while paused resets the program
        return data

    def _carry_out(self, command: str) -> str:
        # "Set is only valid when the Pumping Program is not operating": whether a paused
        # program is operating is not said in one place, hence the switch.
        active = self.state != "S" and not (self.state == "P" and self.settings_while_paused == "accepted")
        name, arg = command[:3], command[3:]
        unit = 1000.0 if self.volume_units == "UL" else 1.0
        selected = self._data(self.phase)
        if command == "":
            return ""
        if command == "VER":
            return self.firmware
        if name == "DIA":
            if not arg:
                return self._print(self.diameter_mm)
            value = self._number(arg)
            if active:
                return "?NA"
            if value is None or not 0.1 <= value <= 50.0:
                return "?OOR"
            self.diameter_mm = value
            self.infused_ml = self.withdrawn_ml = 0.0  # sec. 7.6 C
            if not self.units_override:
                self.volume_units = "UL" if value <= 14.0 else "ML"  # sec. 7.1.1
            return ""
        if name == "VOL":
            if arg in ("UL", "ML"):  # all volumes of the pump, not phase data (sec. 7.1.2)
                if active:
                    return "?NA"
                if self.units_need_cleared_counters and (self.infused_ml > 0 or self.withdrawn_ml > 0):
                    return "?NA"
                self.volume_units, self.units_override = arg, True
                return ""
            if not self._takes_rate_data():
                return "?NA"  # sec. 10.4.1: "Applicable only with Rate Data Functions"
            if not arg:
                return self._print(selected.target) + self.volume_units
            if active:
                return "?NA"
            value = self._number(arg)
            if value is None:
                return "?OOR"
            selected.target = value
            return ""
        if name == "RAT":
            if not self._takes_rate_data():
                return "?NA"  # sec. 10.4.1: "Applicable only with Rate Data Functions"
            if not arg:
                return self._print(selected.rate) + selected.rate_units
            found = re.fullmatch(r"([0-9.]+)(UM|MM|UH|MH)?", arg)
            if found is None:
                return "?"
            value, units = self._number(found.group(1)), found.group(2)
            if self.state in ("I", "W") and units:
                return "?NA"  # sec. 10.4.1: no unit change while pumping
            if value is None or not self._rate_fits(value, units or selected.rate_units):
                return "?OOR"
            selected.rate, selected.rate_units = value, units or selected.rate_units
            return ""
        if name == "DIR":  # "Applicable with all Program Phase functions"
            if not arg:
                return selected.direction
            if active and selected.target > 0:
                return "?NA"
            if arg == "REV":
                arg = "WDR" if selected.direction == "INF" else "INF"
            if arg not in ("INF", "WDR"):
                return "?"
            selected.direction = arg
            return ""
        if command == "RUN":
            if self.state in ("I", "W", "X"):
                return "?NA"
            first = self._data(1)  # sec. 10.4.2: "Otherwise, the Pumping Program starts from Phase 1"
            if self.functions.get(1, "RAT") not in self.RATE_FUNCTIONS:
                return ""  # a program that begins with a stop ends at once
            if first.rate <= 0:
                return "?OOR"  # unverified: the manual does not say
            if self.state != "P":
                self.run_ml, self.continuous = 0.0, False
                if self.selected_phase_follows_program:
                    self.phase = 1
            self.state = "I" if first.direction == "INF" else "W"
            return ""
        if command == "PUR":
            self.state = "X"
            return ""
        if command == "STP":
            if self.state in ("I", "W", "T", "U"):
                self.state = "P"
            elif self.state in ("X", "P"):
                self.state, self.run_ml = "S", 0.0
            elif self.stop_when_stopped == "not_applicable":
                return "?NA"
            return ""
        if command == "DIS":
            units = self.volume_units
            return f"I{self._print(self.infused_ml * unit)}W{self._print(self.withdrawn_ml * unit)}{units}"
        if command in ("CLDINF", "CLDWDR"):
            if active:
                return "?NA"
            if command == "CLDINF":
                self.infused_ml = 0.0
            else:
                self.withdrawn_ml = 0.0
            return ""
        if name == "PHN":
            if not arg:
                return f"{self.phase:0{self.phase_digits}d}"
            if active:
                return "?NA"
            if not arg.isdigit() or not 1 <= int(arg) <= 41:
                return "?OOR"
            self.phase = int(arg)
            return ""
        if name == "FUN":
            if not arg:
                return self.functions.get(self.phase, "RAT")
            if active:
                return "?NA"
            if not arg.isalpha():
                return "?"
            self.functions[self.phase] = arg
            return ""
        return "?"
