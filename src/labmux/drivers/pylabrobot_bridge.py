"""Bridge to PyLabRobot liquid handlers (Hamilton STAR / Vantage, Tecan EVO, ...): ``liquid_handling``.

PyLabRobot (https://github.com/PyLabRobot/pylabrobot, MIT) drives liquid
handlers at firmware level through a front end (``LiquidHandler``), a back end
per instrument and a tree of resources (deck, carriers, plates, tip racks)
whose *trackers* know which tip spots hold tips and how much liquid each well
holds.  This module puts that behind the standard ``liquid_handling``
capability.  labmux did not write the back ends and cannot inspect them, so the
bridge is deliberately narrower than PyLabRobot:

* **The configuration decides everything that reaches PyLabRobot.**  The back
  end (a name from :data:`BACKENDS` or ``module:Class``) and its constructor
  arguments, the deck, the carriers and the labware definitions a caller may
  declare all come from the lab configuration.  A caller names a slot and a
  labware type from those lists (both are published as ``enum`` in the
  command schemas) and wells; nothing a caller sends reaches a constructor or
  a ``**backend_kwargs``, and PyLabRobot resource names are made up by the
  driver, never taken from a caller.  A built-in back end is accepted only
  with the deck of its own robot.
* **Every request is checked before a stroke is sent.**  Tip and volume
  tracking are switched on (they are *process-wide* switches in PyLabRobot,
  so they are switched on again before every stroke), and the driver checks
  each request against the trackers itself - wells on the labware, liquid
  present, room in the well, room in the tip, a tip on the head, a tip the
  back end can pick up - in :meth:`PlrLiquidHandler.precheck` and again in the
  command.  The trackers know only what they were told: liquid placed by a
  person is declared with ``declare_volume``.
* **One channel.**  Channel 0 does all the work; several wells are several
  strokes, in order.  Slow, simple and predictable.
* **A failed stroke has an unknown outcome.**  When PyLabRobot or the back end
  raises during a call - or gives no answer within ``stroke_timeout_s`` - the
  robot may have moved, picked up or drawn liquid, and it may still be moving:
  PyLabRobot's Hamilton back ends raise ``TimeoutError`` when a firmware
  command outlasts their read time-out, and send nothing that would stop it.  The
  driver therefore refuses every further motion, and ``stop()`` refuses to
  confirm that the robot is at rest, until an operator has checked the deck
  and reconnected the device; a reconnect starts with an empty deck.
* **A stroke under way cannot be halted.**  PyLabRobot has no abort for a
  firmware command in flight, and the back end's ``stop()`` closes the
  connection.  ``stop()`` ends what the driver composes (a ``transfer`` ends
  before its next stroke) and waits ``stroke_wait_s`` for a stroke in flight;
  if it is still running then, ``stop()`` raises: the robot is finishing it.
  A PyLabRobot call is never cancelled: a cancelled command waits for the
  stroke under way to end and then gives way.  The capability's own
  descriptions promise more ("halt the pipetting head where it is"), so the
  driver appends what is true of this robot to every description concerned
  (:data:`DEVICE_NOTES`).
* **Connecting is not passive.**  ``on_connect`` runs the back end's
  ``setup()``, which initialises and moves a robot (see the documentation
  page).  What can be known without the robot - the PyLabRobot version, the
  back end's class - is compared with the configured identity *before*
  that, and a set-up that fails or is cut short closes what it opened.

With ``simulated=True`` the configured back end is replaced by
:class:`RecordingBackend` (made by :func:`recording_backend`), a PyLabRobot
back end that records calls and prints nothing: PyLabRobot's chatterbox back
ends print to stdout, which would corrupt an MCP stdio stream.  The deck,
carriers, labware and trackers are PyLabRobot's own, so a simulation rehearses
the call sequence and the bookkeeping - not the robot.  It accepts every tip
and never fails, which the configured back end may not.

Run against: PyLabRobot 0.2.2 (Python 3.13) with :class:`RecordingBackend`
and PyLabRobot's ``LiquidHandlerChatterboxBackend``; the Hamilton STAR, Vantage
and Tecan EVO back ends were constructed and failed at ``setup()`` for want of
``pylabrobot[usb]`` - nothing more.  What is said here about those back ends
(time-outs, what ``setup()`` does, which tips they take) was read in the
PyLabRobot 0.2.2 sources and is exercised in the tests with stand-ins written
from them.  No robot was ever connected.  See ``docs/drivers/pylabrobot.md``
for what a person must check before trusting it.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import importlib
import importlib.util
import inspect
import re
import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field
from typing_extensions import TypedDict

from labmux.capabilities.liquid_handling import DeckEntry, LiquidHandling, TransferResult
from labmux.capabilities.types import Name, Wells, row_label
from labmux.capability import Q, command, result_type
from labmux.device import Device
from labmux.errors import (
    CommandStoppedError,
    CommunicationError,
    ConfigurationError,
    DeviceBusyError,
    DeviceError,
    DeviceNotConnectedError,
    InterlockError,
    InvalidParametersError,
    LabmuxError,
    OutcomeUnknownError,
)
from labmux.jobs import report_progress
from labmux.model import Maturity, Risk

__all__ = [
    "BACKENDS",
    "DECKS",
    "DEVICE_NOTES",
    "CarrierOptions",
    "PlrLiquidHandler",
    "PlrOptions",
    "WellVolume",
    "recording_backend",
]

_INSTALL = "pip install 'labmux[pylabrobot]'"

#: Back ends verified to exist in PyLabRobot 0.2.2:
#: ``name -> (path under pylabrobot, hardware extra, deck class in pylabrobot.resources it drives)``.
#: A back end computes positions from the deck it is given and (Nimbus apart) does not check that it
#: is its own robot's deck, so the bridge does: a built-in back end is refused with another deck.
BACKENDS: dict[str, tuple[str, str | None, str]] = {
    "hamilton_star": (
        "liquid_handling.backends.hamilton.STAR_backend:STARBackend",
        "usb",
        "HamiltonSTARDeck",
    ),
    "hamilton_vantage": (
        "liquid_handling.backends.hamilton.vantage_backend:VantageBackend",
        "usb",
        "VantageDeck",
    ),
    "tecan_evo": ("liquid_handling.backends.tecan.EVO_backend:EVOBackend", "usb", "TecanDeck"),
    "hamilton_nimbus": (
        "liquid_handling.backends.hamilton.nimbus_backend:NimbusBackend",
        None,
        "NimbusDeck",
    ),
}

#: Decks with a trash area in PyLabRobot 0.2.2: ``name -> (path under pylabrobot, constructor arguments)``.
#: The Tecan EVO and Hamilton Nimbus decks of 0.2.2 have no trash area and are therefore not listed.
#: ``opentrons_ot2`` goes with no built-in back end: it needs one given as ``module:Class``.
DECKS: dict[str, tuple[str, dict[str, Any]]] = {
    "hamilton_starlet": ("resources:STARLetDeck", {}),
    "hamilton_star": ("resources:STARDeck", {}),
    "hamilton_vantage_1_3m": ("resources:VantageDeck", {"size": 1.3}),
    "opentrons_ot2": ("resources:OTDeck", {}),
}

#: Constructor arguments the bridge sets unless ``backend_options`` says otherwise.  PyLabRobot's Nimbus
#: back end is created with ``auto_reconnect=True``: it then reconnects and runs its set-up again by
#: itself when it finds its connection gone, in the middle of whatever it was asked to do.  Through
#: this bridge a lost connection ends the stroke with an unknown outcome instead.
_BACKEND_DEFAULTS: dict[str, dict[str, str | int | float | bool | None]] = {
    "hamilton_nimbus": {"auto_reconnect": False},
}

#: Modules a PyLabRobot hardware extra provides (``pylabrobot.io.usb`` needs both of these).
_EXTRA_MODULES: dict[str, tuple[str, ...]] = {"usb": ("usb", "libusb_package")}

_HALT_NOTE = (
    "On this robot a stroke that is under way cannot be halted from software: stopping or "
    "cancelling takes effect when the stroke has ended."
)

#: What is true of this robot where the ``liquid_handling`` capability's own descriptions promise
#: something else.  Appended to the descriptions callers are shown (commands, then properties).
DEVICE_NOTES: dict[str, str] = {
    "pick_up_tips": f"One tip, on one channel: give at most one position. {_HALT_NOTE}",
    "drop_tips": f"One tip, on one channel. {_HALT_NOTE}",
    "aspirate": (
        f"One channel: every well is a stroke of its own into the same tip, in the order given. {_HALT_NOTE}"
    ),
    "dispense": (
        f"One channel: every well is a stroke of its own from the same tip, in the order given. {_HALT_NOTE}"
    ),
    "transfer": (
        "One channel, one destination well at a time, at most one tip's volume per well. On this robot "
        "a stroke that is under way cannot be halted from software: a stop ends the job before its next "
        "stroke; cancelling lets the transfer under way finish, and cancelling a second time ends the "
        "job before its next stroke."
    ),
    "stop_pipetting": (
        "On this robot the head CANNOT be halted where it is: the stroke under way finishes, and the "
        "job ends before its next stroke. The command fails if the stroke has not ended after the "
        "configured wait, or if an earlier stroke ended in a way that leaves open whether the robot "
        "is at rest - then only the robot's own emergency stop button helps."
    ),
    "tips_attached": (
        "On this robot: what PyLabRobot's tip tracker has on record for the one channel in use - "
        "not a sensor reading. After a reconnect it reads false whatever is on the head."
    ),
}

_UNKNOWN_HINT = (
    "The robot may have moved, picked up a tip or drawn liquid, and it may still be finishing the "
    "stroke: PyLabRobot stops waiting for the firmware without stopping it. Its tip and volume records "
    "may no longer match the robot. Nothing more is sent: a person must look at the robot (and use its "
    "own emergency stop button if anything is at risk), check the deck and take any tip off the head; "
    "an operator then reconnects the device."
)

_NAME = r"^[a-z][a-z0-9_]{0,31}$"
_REF = re.compile(r"^[A-Za-z_][\w.]*:[A-Za-z_]\w*$")
_EPS = 1e-6
#: How long a PyLabRobot ``stop()`` (closing the connection) may take before the bridge stops waiting.
#: PyLabRobot's Hamilton back ends join their reader thread for up to 10 s when they close.
_CLOSE_WAIT_S = 15.0


def _text(value: object, limit: int = 300) -> str:
    """Text that came from PyLabRobot or a back end, made safe to show.

    One line of printable characters, bounded: no control characters, no
    terminal escapes, no invisible or direction-changing Unicode.
    """
    try:
        raw = str(value)
    except Exception:
        raw = f"<{type(value).__name__} that cannot be shown>"
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in raw[: 8 * limit]).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _seen(task: asyncio.Future[Any]) -> None:
    """Done-callback for work nobody may be waiting for any more: its outcome counts as retrieved."""
    if not task.cancelled():
        task.exception()


def _plr() -> Any:
    """``pylabrobot.resources``, or a ConfigurationError naming the extra to install."""
    try:
        return importlib.import_module("pylabrobot.resources")
    except ImportError as exc:
        raise ConfigurationError(
            f"PyLabRobot is not installed ({_text(exc)})", hint=f"Install it with {_INSTALL}."
        ) from exc
    except Exception as exc:
        # Importing PyLabRobot runs code: it reads a configuration file of its own and sets up its log.
        raise ConfigurationError(
            f"PyLabRobot could not be imported: {type(exc).__name__}: {_text(exc)}",
            hint="When it is imported, PyLabRobot reads 'pylabrobot.ini' or 'pylabrobot.json' from the "
            "working directory or one of its parents and fails on a file it cannot load: check for "
            "such a file where labmux is started.",
        ) from exc


def _resolve(ref: str, *, builtin: bool) -> Any:
    """The attribute ``module:Name`` names; built-in refs try ``pylabrobot.legacy`` (1.0 betas) first."""
    module_name, _, attr = ref.partition(":")
    candidates = (
        [f"pylabrobot.legacy.{module_name}", f"pylabrobot.{module_name}"] if builtin else [module_name]
    )
    problem: Exception | None = None
    for candidate in candidates:
        try:
            module = importlib.import_module(candidate)
        except ImportError as exc:
            problem = exc
            continue
        except Exception as exc:  # a module that fails while it is imported (PyLabRobot has such)
            raise ConfigurationError(
                f"cannot import {ref!r}: {type(exc).__name__}: {_text(exc)}",
                hint="The module raised while it was imported; name another one.",
            ) from exc
        if hasattr(module, attr):
            return getattr(module, attr)
    raise ConfigurationError(
        f"cannot import {ref!r}: {_text(problem) if problem else 'no such attribute'}",
        hint=f"Check the name, and that PyLabRobot is installed ({_INSTALL}).",
    )


class CarrierOptions(BaseModel):
    """One carrier on a rail-based deck."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=_NAME, description="The lab's name for the carrier; slots are '<name>/<site>'.")
    type: str = Field(pattern=r"^[A-Za-z_]\w*$", description="A carrier definition in pylabrobot.resources.")
    rails: int = Field(ge=1, le=100, description="Rail (Tecan: grid position) the carrier stands on.")


class PlrOptions(BaseModel):
    """Options of :class:`PlrLiquidHandler`.  All of this is the operator's trusted configuration."""

    model_config = ConfigDict(extra="forbid")

    backend: str = Field(description="A name from BACKENDS, or 'module:Class' (a LiquidHandlerBackend).")
    backend_options: dict[str, str | int | float | bool | None] = Field(
        default_factory=dict, description="Keyword arguments for the back end's constructor."
    )
    deck: str = Field(
        description="A name from DECKS, or 'module:Class' (a PyLabRobot Deck with a trash area)."
    )
    carriers: list[CarrierOptions] = Field(
        default_factory=list, max_length=60, description="Carriers on a rail-based deck."
    )
    labware_types: list[str] = Field(
        min_length=1,
        max_length=100,
        description="Tip rack and plate definitions in pylabrobot.resources that load_labware accepts.",
    )
    stroke_wait_s: float = Field(
        default=5.0, gt=0, le=60, description="How long stop() waits for a stroke under way to end."
    )
    stroke_timeout_s: float = Field(
        default=600.0,
        gt=0,
        le=86_400,
        description="How long the bridge waits for one PyLabRobot call (one stroke) to answer. After "
        "that the call is left alone - it is never cancelled - and its outcome counts as unknown. "
        "Keep it above the back end's own read time-out (STAR: up to 300 s for a stroke).",
    )
    time_scale: float = Field(
        default=1.0, gt=0, le=100_000, description="Simulation only: how much faster than real time."
    )


@result_type
class WellVolume(TypedDict):
    """What the volume tracker says one well holds."""

    well: Annotated[str, Q(description="The well.")]
    volume_ul: Annotated[float, Q(description="Liquid the tracker counts in the well.")]


@dataclass
class _Slot:
    """A place on the deck labware can be declared in."""

    #: The carrier, or ``None`` for a slot of a slot-based deck.
    carrier: Any
    #: Site index on the carrier (from 0), or the deck's slot number.
    index: int
    #: ``"tip_rack"``, ``"plate"``, or ``None`` when the slot takes either.
    accepts: str | None


@dataclass
class _Declared:
    labware_type: str
    labware_id: str | None
    resource: Any


@dataclass(frozen=True)
class _LabwareInfo:
    kind: str  # "tip_rack" or "plate"
    #: Nominal volume of one tip, or the largest volume one well holds.
    capacity_ul: float


def recording_backend(stroke_s: float = 0.0) -> Any:
    """A :class:`RecordingBackend`: records every call, prints nothing; each operation takes ``stroke_s``.

    Tests may set ``backend.gate`` to an :class:`asyncio.Event` to hold every
    operation until it is set (a stroke that does not end by itself).
    """
    base = _resolve("liquid_handling.backends.backend:LiquidHandlerBackend", builtin=True)

    class RecordingBackend(base):  # type: ignore[misc,valid-type]
        """A PyLabRobot liquid-handler back end without hardware: records what it would send."""

        def __init__(self) -> None:
            super().__init__()
            self.calls: collections.deque[tuple[str, dict[str, Any]]] = collections.deque(maxlen=1000)
            self.gate: asyncio.Event | None = None

        @property
        def num_channels(self) -> int:
            return 8

        def can_pick_up_tip(self, channel_idx: int, tip: Any) -> bool:
            return True

        async def setup(self) -> None:
            await super().setup()
            self.calls.append(("setup", {}))

        async def stop(self) -> None:
            self.calls.append(("stop", {}))

        async def _op(self, name: str, ops: Sequence[Any], use_channels: Sequence[int]) -> None:
            self.calls.append(
                (
                    name,
                    {
                        "resources": [op.resource.name for op in ops],
                        "volumes": [getattr(op, "volume", None) for op in ops],
                        "flow_rates": [getattr(op, "flow_rate", None) for op in ops],
                        "channels": list(use_channels),
                    },
                )
            )
            if self.gate is not None:
                await self.gate.wait()
            await asyncio.sleep(stroke_s)

        async def pick_up_tips(self, ops: Any, use_channels: Any, **kwargs: Any) -> None:
            await self._op("pick_up_tips", ops, use_channels)

        async def drop_tips(self, ops: Any, use_channels: Any, **kwargs: Any) -> None:
            await self._op("drop_tips", ops, use_channels)

        async def aspirate(self, ops: Any, use_channels: Any, **kwargs: Any) -> None:
            await self._op("aspirate", ops, use_channels)

        async def dispense(self, ops: Any, use_channels: Any, **kwargs: Any) -> None:
            await self._op("dispense", ops, use_channels)

        async def _unused(self, *args: Any, **kwargs: Any) -> None:
            raise NotImplementedError("the labmux bridge does not use this operation")

        pick_up_tips96 = drop_tips96 = aspirate96 = dispense96 = _unused
        pick_up_resource = move_picked_up_resource = drop_resource = _unused

    return RecordingBackend()


class PlrLiquidHandler(LiquidHandling, Device):
    """A liquid handler driven through PyLabRobot, one channel at a time; a stroke under way cannot be halted from software.

    Experimental bridge: the back end, deck, carriers and labware definitions
    come from the lab configuration.  Tips and volumes are checked against
    PyLabRobot's trackers before anything is sent, and they know only what has
    been declared (load_labware, declare_volume).  Stopping ends a job before
    its next stroke; the stroke under way finishes.  After a failed stroke the
    device refuses all motion, and does not confirm a stop, until an operator
    has checked the deck and reconnected it, which clears all declarations.
    """

    driver: ClassVar[str] = "pylabrobot.liquid_handler"
    vendor: ClassVar[str] = "PyLabRobot"
    model: ClassVar[str] = "liquid handler (via PyLabRobot 0.2)"
    maturity: ClassVar[Maturity] = Maturity.EXPERIMENTAL
    transport_kind: ClassVar[str | None] = None
    self_simulating: ClassVar[bool] = True
    #: What on_connect does to the robot, shown before anyone connects (describe_device).
    connect_effects: ClassVar[str] = (
        "initialises the robot through the PyLabRobot back end's setup(), and the robot moves: a Hamilton "
        "STAR, by PyLabRobot's source, raises its channels, discards tips found on them and parks its "
        "gripper and 96-head"
    )
    Options: ClassVar[type[BaseModel]] = PlrOptions
    #: A limit of this bridge: one stroke moves at most 1000 uL, whatever the tips hold (PyLabRobot also
    #: defines 4 and 5 mL tips, which its STAR and Vantage back ends refuse).  The configured tips narrow
    #: it further.
    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        name: {"volume_ul": {"max": 1000}} for name in ("aspirate", "dispense", "transfer")
    }
    #: PyLabRobot's ``liquid_height`` (the liquid level) and ``blow_out_air_volume`` do not mean what
    #: these parameters mean, so they are not offered rather than guessed.
    unsupported_params: ClassVar[Mapping[str, Sequence[str]]] = {
        "aspirate": ["height_from_bottom_mm"],
        "dispense": ["height_from_bottom_mm", "blow_out"],
    }

    options: PlrOptions

    # ------------------------------------------------------------------
    # configuration (runs in __init__, before anything is connected)

    def setup(self) -> None:
        resources = _plr()
        self._backend_cls, self._extra, self._deck_family = self._backend_class()
        self._labware = {name: self._inspect_labware(resources, name) for name in self.options.labware_types}
        kinds = {info.kind for info in self._labware.values()}
        if kinds != {"tip_rack", "plate"}:
            raise ConfigurationError(
                f"device {self.id!r}: labware_types must name at least one tip rack and one plate",
                hint="Add PyLabRobot definitions such as 'hamilton_96_tiprack_300uL_filter' and "
                "'cor_96_wellplate_360uL_Fb'.",
            )
        _, self._slots = self._build_deck(resources)
        slots = list(self._slots)
        tip_slots = [s for s, slot in self._slots.items() if slot.accepts in (None, "tip_rack")]
        plate_slots = [s for s, slot in self._slots.items() if slot.accepts in (None, "plate")]
        if not tip_slots or not plate_slots:
            raise ConfigurationError(
                f"device {self.id!r}: the deck needs slots for tip racks and for plates",
                hint="Add a tip carrier and a plate carrier under 'carriers'.",
            )
        max_tip = max(i.capacity_ul for i in self._labware.values() if i.kind == "tip_rack")
        max_well = max(i.capacity_ul for i in self._labware.values() if i.kind == "plate")
        plate = {"allowed": plate_slots}
        self.apply_overrides(
            limits={
                "load_labware": {
                    "slot": {"allowed": slots},
                    "labware_type": {"allowed": list(self._labware)},
                },
                "remove_labware": {"slot": {"allowed": slots}},
                "pick_up_tips": {"slot": {"allowed": tip_slots}},
                "drop_tips": {"slot": {"allowed": [*tip_slots, None]}},
                "aspirate": {"slot": plate, "volume_ul": {"max": max_tip}},
                "dispense": {"slot": plate, "volume_ul": {"max": max_tip}},
                "transfer": {"source_slot": plate, "dest_slot": plate, "volume_ul": {"max": max_tip}},
                "declare_volume": {"slot": plate, "volume_ul": {"max": max_well}},
                "read_volumes": {"slot": plate},
            },
            source=f"device {self.id!r}: configured deck",
        )
        self._annotate()
        self.plr: Any = None  # the PyLabRobot LiquidHandler while connected
        self._declared: dict[str, _Declared] = {}
        self._tip_from: tuple[str, str] | None = None  # (slot, rack position) of the tip on the head
        #: Rack positions a used tip was returned to: never handed out again as "the next unused tip".
        self._returned: dict[str, set[str]] = {}
        self._stroke: asyncio.Future[Any] | None = None
        self._halts = 0  # incremented by stop(); a composed command ends when it changes
        #: Why the trackers can no longer be trusted (a stroke that failed or got no answer), or None.
        #: A lab takes the device out of service after an OutcomeUnknownError, but not after a stroke
        #: the robot refused (a DeviceError), and a script without a lab has no such service at all:
        #: this latch refuses every further stroke until the device is reconnected, in all three cases.
        self._uncertain: str | None = None

    def _annotate(self) -> None:
        """Append :data:`DEVICE_NOTES` to the descriptions callers are shown.

        The descriptions of capability members are the capability's, not the
        docstrings in this class - and the capability says "halt the pipetting
        head where it is", which this robot cannot do.
        """
        for name, note in DEVICE_NOTES.items():
            self.annotate(name, note)

    def _backend_class(self) -> tuple[Any, str | None, str | None]:
        """The configured back end's class, its hardware extra and the deck class it drives (if known)."""
        name = self.options.backend
        family: str | None = None
        if name in BACKENDS:
            path, extra, family = BACKENDS[name]
            cls = _resolve(path, builtin=True)
        elif _REF.match(name):
            cls, extra = _resolve(name, builtin=False), None
        else:
            raise ConfigurationError(
                f"device {self.id!r}: unknown PyLabRobot back end {name!r}",
                hint=f"Use one of {', '.join(BACKENDS)}, or 'module:Class' for another back end.",
            )
        base = _resolve("liquid_handling.backends.backend:LiquidHandlerBackend", builtin=True)
        if not (isinstance(cls, type) and issubclass(cls, base)):
            raise ConfigurationError(
                f"device {self.id!r}: {name!r} is not a PyLabRobot liquid-handler back end"
            )
        return cls, extra, family

    def _definition(self, resources: Any, definition: str, name: str, what: str) -> Any:
        """Create the resource that ``pylabrobot.resources.<definition>`` defines; refuse deprecated ones."""
        factory = getattr(resources, definition, None) if re.match(r"^[A-Za-z_]\w*$", definition) else None
        if not callable(factory):
            raise ConfigurationError(
                f"device {self.id!r}: {definition!r} is not a {what} definition in pylabrobot.resources",
                hint="Names are case-sensitive, e.g. 'cor_96_wellplate_360uL_Fb' or 'TIP_CAR_480_A00'.",
            )
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)
            try:
                resource = factory(name=name)
            except Exception as exc:
                raise ConfigurationError(
                    f"device {self.id!r}: {what} definition {definition!r} cannot be used: {_text(exc)}"
                ) from exc
        deprecated = [w for w in caught if issubclass(w.category, DeprecationWarning)]
        for other in caught:
            if other not in deprecated:  # only deprecations are handled here; pass the rest on
                warnings.warn_explicit(other.message, other.category, other.filename, other.lineno)
        if deprecated:
            # A deprecated definition is about to change or disappear; refuse it now rather than later.
            raise ConfigurationError(
                f"device {self.id!r}: {what} definition {definition!r} is deprecated in this PyLabRobot version",
                hint=_text(deprecated[0].message),
            )
        return resource

    def _inspect_labware(self, resources: Any, name: str) -> _LabwareInfo:
        labware = self._definition(resources, name, "labmux_check", "labware")
        try:
            if isinstance(labware, resources.TipRack):
                info = _LabwareInfo("tip_rack", float(labware.get_item(0).get_tip().nominal_volume))
            elif isinstance(labware, resources.Plate):
                info = _LabwareInfo("plate", float(labware.get_item(0).max_volume))
            else:
                raise ConfigurationError(
                    f"device {self.id!r}: {name!r} is a {type(labware).__name__}; only tip racks and "
                    "plates are supported"
                )
        except ConfigurationError:
            raise
        except Exception as exc:  # a definition without tips, wells or volumes
            raise ConfigurationError(
                f"device {self.id!r}: labware definition {name!r} cannot be used: "
                f"{type(exc).__name__}: {_text(exc)}"
            ) from exc
        if not 0 < info.capacity_ul < float("inf"):
            raise ConfigurationError(
                f"device {self.id!r}: labware definition {name!r} gives no usable volume "
                f"({info.capacity_ul:g} uL)"
            )
        return info

    def _build_deck(self, resources: Any) -> tuple[Any, dict[str, _Slot]]:
        """A fresh PyLabRobot deck with the configured carriers, and its slots."""
        name = self.options.deck
        if name in DECKS:
            path, kwargs = DECKS[name]
            factory = _resolve(path, builtin=True)
        elif _REF.match(name):
            factory, kwargs = _resolve(name, builtin=False), {}
            # Nothing is called before it is known to make a deck: a Deck subclass, or one of
            # PyLabRobot's own deck functions (EVO150Deck and the like are functions, not classes).
            own = inspect.isfunction(factory) and str(factory.__module__).startswith("pylabrobot.")
            if not (own or (isinstance(factory, type) and issubclass(factory, resources.Deck))):
                raise ConfigurationError(
                    f"device {self.id!r}: {name!r} is not a PyLabRobot deck",
                    hint="Name a subclass of pylabrobot.resources.Deck.",
                )
        else:
            raise ConfigurationError(
                f"device {self.id!r}: unknown PyLabRobot deck {name!r}",
                hint=f"Use one of {', '.join(DECKS)}, or 'module:Class' for another deck.",
            )
        try:
            deck = factory(**kwargs)
        except Exception as exc:
            raise ConfigurationError(
                f"device {self.id!r}: deck {name!r} cannot be created: {type(exc).__name__}: {_text(exc)}",
                hint="A deck given as 'module:Class' is created without arguments; if it needs some, "
                "name a subclass of your own that supplies them.",
            ) from exc
        if not isinstance(deck, resources.Deck):
            raise ConfigurationError(f"device {self.id!r}: {name!r} is not a PyLabRobot deck")
        if self._deck_family is not None:
            family = getattr(resources, self._deck_family, None)
            if not isinstance(family, type):
                raise ConfigurationError(
                    f"device {self.id!r}: this PyLabRobot version has no deck class {self._deck_family}, "
                    f"which this bridge ties back end {self.options.backend!r} to",
                    hint="Use the PyLabRobot version the bridge was written for, or name the back end "
                    "as 'module:Class' and check yourself that the deck is its robot's.",
                )
            if not isinstance(deck, family):
                raise ConfigurationError(
                    f"device {self.id!r}: back end {self.options.backend!r} drives a {self._deck_family}, "
                    f"but deck {name!r} is a {type(deck).__name__}",
                    hint="Configure the deck of the robot the back end drives. Positions computed for "
                    "another robot's deck would send the head to the wrong places.",
                )
        try:
            deck.get_trash_area()
        except Exception as exc:  # PyLabRobot: ResourceNotFoundError
            raise ConfigurationError(
                f"device {self.id!r}: deck {name!r} has no trash area, where this bridge discards tips",
                hint="Use a deck definition with a trash area (see the driver's documentation).",
            ) from exc
        slot_based = hasattr(deck, "assign_child_at_slot")
        slots: dict[str, _Slot] = {}
        if slot_based:
            if self.options.carriers:
                raise ConfigurationError(
                    f"device {self.id!r}: deck {name!r} has slots; 'carriers' do not apply"
                )
            occupants = getattr(deck, "slots", None)
            if not isinstance(occupants, list):
                raise ConfigurationError(
                    f"device {self.id!r}: deck {name!r} does not list its slots the way PyLabRobot's "
                    "OTDeck does ('slots'); this bridge cannot use it"
                )
            for number, occupant in enumerate(occupants, start=1):
                if occupant is None:
                    slots[str(number)] = _Slot(None, number, None)
            return deck, slots
        # PyLabRobot 1.0 renames the deck's rails to tracks (and deprecates ``rails``); 0.2 knows only rails.
        position = "track" if "track" in inspect.signature(deck.assign_child_resource).parameters else "rails"
        for spec in self.options.carriers:
            if spec.name.startswith("labmux_"):
                # ``labmux_<n>`` are the names this driver gives the labware it declares.
                raise ConfigurationError(
                    f"device {self.id!r}: carrier name {spec.name!r} is reserved",
                    hint="Carrier names must not start with 'labmux_'.",
                )
            carrier = self._definition(resources, spec.type, spec.name, "carrier")
            if isinstance(carrier, resources.TipCarrier):
                accepts = "tip_rack"
            elif isinstance(carrier, resources.PlateCarrier):
                accepts = "plate"
            else:
                raise ConfigurationError(
                    f"device {self.id!r}: carrier type {spec.type!r} is not a tip or plate carrier "
                    "in pylabrobot.resources"
                )
            try:
                deck.assign_child_resource(carrier, **{position: spec.rails})
            except Exception as exc:
                raise ConfigurationError(
                    f"device {self.id!r}: carrier {spec.name!r} cannot stand on rail {spec.rails}: {_text(exc)}"
                ) from exc
            for index in sorted(carrier.sites):
                slots[f"{spec.name}/{index + 1}"] = _Slot(carrier, index, accepts)
        if not slots:
            raise ConfigurationError(
                f"device {self.id!r}: deck {name!r} is rail-based and no carriers are configured",
                hint="List the carriers under 'carriers' (name, type, rails).",
            )
        return deck, slots

    # ------------------------------------------------------------------
    # connection

    @staticmethod
    def _track(resources: Any) -> None:
        """Switch PyLabRobot's tip and volume tracking on.

        The switches are process-wide: every PyLabRobot resource in this
        process is tracked from then on, and anything else in the process can
        switch them off again - after which strokes would no longer be counted
        and the checks of this driver would run on stale numbers.
        """
        resources.set_tip_tracking(True)
        resources.set_volume_tracking(True)

    async def on_connect(self) -> None:
        """Build a fresh deck and set the back end up.  This initialises - and moves - a real robot."""
        resources = _plr()
        # A connection left from before (connect() without a disconnect in between) is closed first.
        # If that fails and it still holds the port, the set-up below says so.
        with contextlib.suppress(CommunicationError):
            await self._close()
        self._track(resources)
        deck, self._slots = self._build_deck(resources)
        self._declared, self._returned, self._tip_from = {}, {}, None
        self._uncertain, self._stroke = None, None
        # What this device reports about itself needs no robot, so it is compared with the configured
        # identity *before* the back end's setup() initialises and moves anything: a PyLabRobot version
        # nobody has checked the deck layout against must not get to drive the robot at all.
        self.identity = self._identity("RecordingBackend" if self.simulated else self._backend_cls.__name__)
        self.check_identity(self.identity)
        if self.simulated:
            backend = recording_backend(1.0 / self.options.time_scale)
        else:
            arguments = {**_BACKEND_DEFAULTS.get(self.options.backend, {}), **self.options.backend_options}
            try:
                backend = self._backend_cls(**arguments)
            except Exception as exc:
                raise ConfigurationError(
                    f"device {self.id!r}: the back end rejected its options: {_text(exc)}",
                    hint="Check 'backend_options' against the back end's constructor.",
                ) from exc
        lh_cls = _resolve("liquid_handling:LiquidHandler", builtin=True)
        handler = lh_cls(backend=backend, deck=deck)
        try:
            await handler.setup()
        except BaseException as exc:
            # setup() opens the connection before it talks to the robot.  When it then fails, or is cut
            # short (the lab's connect time-out cancels it), that connection must not stay open with
            # nobody owning it: no later connect could succeed.
            await self._abandon(backend)
            if not isinstance(exc, Exception):
                raise  # cancelled: the robot may still be initialising, which nothing here can halt
            modules = _EXTRA_MODULES.get(self._extra or "", ())
            missing = [m for m in modules if importlib.util.find_spec(m) is None]
            if missing or isinstance(exc, ImportError):
                absent = f" ({', '.join(missing)} cannot be imported)" if missing else ""
                if self._extra:
                    hint = f"Install PyLabRobot's hardware extra: pip install 'pylabrobot[{self._extra}]'."
                else:
                    hint = "Install the PyLabRobot extra that the back end's documentation names."
                raise ConfigurationError(
                    f"device {self.id!r}: the back end needs a package that is not installed{absent}: "
                    f"{_text(exc)}",
                    hint=hint,
                ) from exc
            raise CommunicationError(
                f"device {self.id!r}: PyLabRobot could not set up the back end: "
                f"{type(exc).__name__}: {_text(exc)}",
                hint="Check that the robot is on, connected and not in use by its vendor software. It may "
                "have started to initialise and moved before this error: look at it before reconnecting.",
            ) from exc
        self.plr = handler
        if 0 not in handler.head:
            with contextlib.suppress(CommunicationError):
                await self._close()
            raise CommunicationError(
                f"device {self.id!r}: the back end reports no pipetting channel",
                hint="This bridge pipettes with PyLabRobot's channel 0; a robot without single channels "
                "cannot be used through it.",
            )

    async def _abandon(self, backend: Any) -> None:
        """Have a back end whose ``setup()`` did not finish close what it opened.  Never raises."""
        try:
            closing = asyncio.ensure_future(backend.stop())
        except Exception:
            return
        closing.add_done_callback(_seen)  # it may well fail: there may be nothing to close
        # Interrupted (again) while tidying up: the close carries on by itself.
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait({closing}, timeout=_CLOSE_WAIT_S)

    async def _close(self) -> None:
        """Have PyLabRobot close the connection to the robot, if there is one."""
        handler, self.plr = self.plr, None
        if handler is None:
            return
        problem: str | None = None
        try:
            if handler.setup_finished:
                # LiquidHandler.stop() is the back end's stop(): it closes the connection.
                closing = asyncio.ensure_future(handler.stop())
                closing.add_done_callback(_seen)
                done, _ = await asyncio.wait({closing}, timeout=_CLOSE_WAIT_S)
                if not done:
                    problem = f"PyLabRobot did not finish closing it within {_CLOSE_WAIT_S:g} s"
                elif closing.cancelled():
                    problem = "closing it was interrupted"
                elif (exc := closing.exception()) is not None:
                    problem = f"{type(exc).__name__}: {_text(exc)}"
        finally:
            stroke = self._stroke
            if stroke is not None and not stroke.done():
                # The connection is gone: nothing more will come of waiting for this call.
                stroke.cancel()
        if problem is not None:
            raise CommunicationError(
                f"device {self.id!r}: the connection to the robot may still be open: {problem}",
                hint="If the device cannot be connected again, restart labmux.",
            )

    async def on_disconnect(self) -> None:
        """Close the connection.  A stroke under way is not halted by this: the robot finishes it."""
        await self._close()

    @staticmethod
    def _identity(backend: str | None) -> dict[str, Any]:
        version = getattr(importlib.import_module("pylabrobot"), "__version__", "unknown")
        return {
            "pylabrobot_version": _text(version, 40),
            "backend": None if backend is None else _text(backend, 80),
        }

    async def identify(self) -> dict[str, Any]:
        """What can be said without the robot: the PyLabRobot version and the back end's class.

        The robot itself is not asked for anything: PyLabRobot offers no
        identity query that every back end implements.
        """
        return self._identity(type(self.plr.backend).__name__ if self.plr is not None else None)

    # ------------------------------------------------------------------
    # stopping

    async def stop(self) -> None:
        """End what the driver is composing; wait briefly for a stroke under way, which cannot be aborted.

        Raises - the stop is then *not confirmed* - while a stroke is still
        under way after ``stroke_wait_s``, and from the moment a stroke ended
        with an unknown outcome until the device is reconnected: PyLabRobot
        then never confirmed the stroke, and the robot may still be carrying
        it out.
        """
        self._halts += 1
        stroke = self._stroke
        if stroke is not None and not stroke.done():
            done, _ = await asyncio.wait({stroke}, timeout=self.options.stroke_wait_s)
            if not done:
                raise DeviceError(
                    f"the robot is still finishing its current stroke after {self.options.stroke_wait_s:g} s; "
                    "PyLabRobot cannot halt a stroke from software",
                    hint="If anything is at risk, use the robot's own emergency stop button. Otherwise let it "
                    "finish, check the deck, and have an operator reconnect the device.",
                )
        if self._uncertain is not None:
            raise DeviceError(
                f"cannot confirm that the robot is at rest: {self._uncertain}",
                hint="That stroke did not end in a way PyLabRobot confirmed, so the robot may still be "
                "carrying it out, and it cannot be halted from software. A person must look at the robot "
                "now and use its own emergency stop button if anything is at risk; afterwards an operator "
                "reconnects the device.",
            )

    async def stop_pipetting(self) -> None:
        """End the job before its next stroke; a stroke under way finishes (it cannot be halted).

        What callers are shown is the capability's description with the
        ``stop_pipetting`` entry of :data:`DEVICE_NOTES` appended.
        """
        await self.stop()

    # ------------------------------------------------------------------
    # interlocks: everything is checked against the trackers before a stroke is sent

    async def precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command in ("read_volumes", "stop_pipetting") or self.plr is None:
            return
        self._check_usable()
        p = params
        if command == "load_labware":
            self._check_load(p["slot"], p["labware_type"], p.get("labware_id"))
        elif command == "pick_up_tips":
            self._pick_plan(p["slot"], p.get("wells"))
        elif command == "drop_tips":
            self._drop_plan(p.get("slot"), p.get("wells"))
        elif command in ("aspirate", "dispense"):
            self._stroke_plan(command, p["slot"], p["wells"], float(p["volume_ul"]), p.get("flow_rate_ul_s"))
        elif command == "transfer":
            self._transfer_plan(
                p["source_slot"], p["source_wells"], p["dest_slot"], p["dest_wells"], float(p["volume_ul"]),
                p.get("new_tip", "always"),
            )  # fmt: skip
        elif command == "declare_volume":
            self._declare_plan(p["slot"], p["wells"], float(p["volume_ul"]))

    def _lh(self) -> Any:
        if self.plr is None:
            raise DeviceNotConnectedError(
                f"device {self.id!r} is not connected", hint="An operator must connect it first."
            )
        return self.plr

    def _check_usable(self) -> None:
        if self._uncertain is not None:
            raise InterlockError(
                f"an earlier command failed on the robot and its outcome is unknown: {self._uncertain}",
                hint="Nothing more is sent. A person must check the deck and take any tip off the head; "
                "an operator then reconnects the device, which clears all declarations (declare the "
                "labware and the liquid again).",
            )

    def _check_idle(self) -> None:
        """Refuse to change what is declared while a stroke that relies on it is still under way."""
        if self._stroke is not None and not self._stroke.done():
            raise DeviceBusyError(
                "a stroke is still under way", hint="Wait for it to end, then declare again."
            )

    def _resource(self, slot: str, kind: str, what: str) -> Any:
        if slot not in self._slots:
            raise InvalidParametersError(
                f"the deck has no slot {slot!r}", hint=f"Deck slots: {', '.join(self._slots)}."
            )
        declared = self._declared.get(slot)
        if declared is None:
            raise InvalidParametersError(
                f"nothing is declared in slot {slot!r}",
                hint="Declare the labware with load_labware first; the robot only knows what it was told.",
            )
        if self._labware[declared.labware_type].kind != kind:
            raise InvalidParametersError(
                f"slot {slot!r} holds {declared.labware_type}, which cannot be used to {what}",
                hint="Use a slot holding a tip rack for tips and a plate for liquid (see deck).",
            )
        return declared.resource

    @staticmethod
    def _items(labware: Any, slot: str, wells: Sequence[str]) -> list[Any]:
        known = {item.get_identifier() for item in labware.get_all_items()}
        missing = [w for w in wells if w not in known]
        if missing:
            shown = _text(", ".join(missing[:8]), 80) + (" ..." if len(missing) > 8 else "")
            raise InvalidParametersError(
                f"the labware in slot {slot!r} has no well {shown}",
                hint=f"It has rows A to {row_label(labware.num_items_y - 1)} and columns 1 to "
                f"{labware.num_items_x}.",
            )
        return [labware.get_item(w) for w in wells]

    @staticmethod
    def _held(tracker: Any) -> Any:
        """The tip a PyLabRobot tip tracker holds for certain, or ``None``.

        ``has_tip`` answers from the tracker's pending state, ``get_tip()``
        from its confirmed one.  While a pick-up or a return is under way the
        two disagree and ``get_tip()`` raises (``NoTipError``): a tip counts
        here only once PyLabRobot has confirmed it, and until it has confirmed
        that it is gone.
        """
        try:
            return tracker.get_tip()
        except Exception:  # NoTipError; its home and its text differ between PyLabRobot versions
            return None

    def _head_tip(self) -> Any:
        return self._held(self._lh().head[0])

    def _check_pickable(self, tips: Sequence[tuple[str, Any]]) -> None:
        """Refuse tips the back end says its channel cannot pick up; the robot is not asked."""
        backend = self._lh().backend
        for slot, spot in tips:
            try:
                fits = bool(backend.can_pick_up_tip(0, spot.get_tip()))
            except Exception:
                fits = False
            if not fits:
                raise InvalidParametersError(
                    f"the robot cannot pick up the tips in slot {slot!r} "
                    f"({self._declared[slot].labware_type}): its back end refuses this kind of tip",
                    hint="Declare a tip rack the robot can use (PyLabRobot's STAR and Vantage back ends "
                    "take Hamilton tips up to 1000 uL, its EVO back end Tecan tips). If none of "
                    "labware_types fits, an operator must correct the configuration.",
                )

    def _check_load(self, slot: str, labware_type: str, labware_id: str | None) -> None:
        if slot not in self._slots:
            raise InvalidParametersError(
                f"the deck has no slot {slot!r}", hint=f"Deck slots: {', '.join(self._slots)}."
            )
        if labware_type not in self._labware:
            raise InvalidParametersError(
                f"labware type {labware_type!r} is not allowed on this robot",
                hint=f"Allowed types (labware_types): {', '.join(self._labware)}.",
            )
        if labware_id is not None and not (
            0 < len(labware_id) <= 64 and labware_id.isprintable() and labware_id.strip()
        ):
            # isprintable() also keeps out line breaks, invisible and direction-changing characters:
            # the id is shown back to people (deck, approval prompts) exactly as it was given.
            raise InvalidParametersError(
                "labware_id must be 1 to 64 printable characters",
                hint="Use the lab's name or barcode for the labware: visible characters and spaces only.",
            )
        accepts, kind = self._slots[slot].accepts, self._labware[labware_type].kind
        if accepts is not None and accepts != kind:
            raise InvalidParametersError(
                f"slot {slot!r} is a {accepts.replace('_', ' ')} site; a {kind.replace('_', ' ')} does not fit",
                hint="Choose a slot of the right kind (see deck_slots and the carriers in the configuration).",
            )
        current = self._declared.get(slot)
        if current is not None and (current.labware_type, current.labware_id) != (labware_type, labware_id):
            raise InvalidParametersError(
                f"slot {slot!r} is already declared to hold {current.labware_type}",
                hint="If the labware was replaced, declare the slot empty with remove_labware first.",
            )

    def _next_tips(self, count: int, racks: Sequence[str] | None = None) -> list[tuple[str, Any]]:
        """The next ``count`` unused tips, from the tip racks in declaration order.

        A tip that was returned to its rack has been used: it is not handed
        out here again (a caller can still name its position).
        """
        found: list[tuple[str, Any]] = []
        used = 0
        for slot, declared in self._declared.items():
            if self._labware[declared.labware_type].kind != "tip_rack" or (racks and slot not in racks):
                continue
            returned = self._returned.get(slot, set())
            for spot in declared.resource.get_all_items():
                if not spot.tracker.has_tip or self._held(spot.tracker) is None:
                    continue
                if spot.get_identifier() in returned:
                    used += 1
                    continue
                found.append((slot, spot))
            if len(found) >= count:
                self._check_pickable(found[:count])
                return found[:count]
        again = f" (not counting {used} used tip(s) that were returned to a rack)" if used else ""
        raise InvalidParametersError(
            f"{count} unused tip(s) needed; the declared tip racks have {len(found)}{again}",
            hint="Declare a fresh tip rack (remove_labware, then load_labware), or use fewer tips.",
        )

    def _pick_plan(self, slot: str, wells: Sequence[str] | None) -> Any:
        if self._head_tip() is not None:
            raise InterlockError(
                "a tip is already on the pipetting head", hint="Drop it first with drop_tips."
            )
        rack = self._resource(slot, "tip_rack", "pick up tips")
        if wells is None:
            return self._next_tips(1, [slot])[0][1]
        if len(wells) != 1:
            raise InvalidParametersError(
                f"this robot pipettes with one channel; {len(wells)} tip positions were given",
                hint="Give one tip position, or omit wells to take the next unused tip.",
            )
        spot = self._items(rack, slot, wells)[0]
        if not spot.tracker.has_tip or self._held(spot.tracker) is None:
            raise InvalidParametersError(
                f"there is no tip at {wells[0]} in slot {slot!r}",
                hint="Omit wells to take the next unused tip.",
            )
        self._check_pickable([(slot, spot)])
        return spot

    def _drop_plan(self, slot: str | None, wells: Sequence[str] | None) -> Any:
        """``None`` (nothing to drop), ``"trash"``, or the rack position to return the tip to."""
        tip = self._head_tip()
        if tip is None:
            return None
        if slot is None:
            if wells is not None:
                raise InvalidParametersError(
                    "rack positions were given without the slot of the rack",
                    hint="Give slot as well to return the tip, or neither to drop it into the waste.",
                )
            return "trash"
        rack = self._resource(slot, "tip_rack", "return tips to")
        if tip.tracker.get_used_volume() > _EPS:
            raise InterlockError(
                "the tip still holds liquid and cannot go back into a rack",
                hint="Dispense first, or drop it into the waste (omit slot).",
            )
        # A tip goes back only into a rack of its own kind: PyLabRobot would put any tip anywhere.
        origin = self._declared.get(self._tip_from[0]) if self._tip_from is not None else None
        if origin is None or origin.labware_type != self._declared[slot].labware_type:
            raise InvalidParametersError(
                f"the tip on the head does not belong into the rack in slot {slot!r} "
                f"({self._declared[slot].labware_type})"
                + (f": it came from a {origin.labware_type}" if origin is not None else ""),
                hint="Return a tip to a rack of the type it came from, or omit slot to drop it into "
                "the waste.",
            )
        if wells is None:
            if self._tip_from is None or self._tip_from[0] != slot:
                raise InvalidParametersError(
                    f"the tip on the head did not come from slot {slot!r}",
                    hint="Give the rack position, or omit slot to drop the tip into the waste.",
                )
            wells = [self._tip_from[1]]
        if len(wells) != 1:
            raise InvalidParametersError(
                "one channel: give exactly one rack position", hint="e.g. wells=['A1']."
            )
        spot = self._items(rack, slot, wells)[0]
        if spot.tracker.has_tip:
            raise InvalidParametersError(
                f"rack position {wells[0]} in slot {slot!r} still holds a tip",
                hint="Return the tip to an empty position, or drop it into the waste.",
            )
        return spot

    @staticmethod
    def _check_fill(steps: Sequence[tuple[Any, float]]) -> None:
        """Walk volume changes ``(well, +/- uL)`` in order against the volume tracker."""
        level: dict[str, float] = {}
        for well, change in steps:
            now = level.get(well.name, float(well.tracker.get_used_volume())) + change
            if now < -_EPS:
                raise InvalidParametersError(
                    f"well {well.get_identifier()} would run dry: the tracker counts "
                    f"{now - change:g} uL there and {-change:g} uL are to be drawn",
                    hint="The robot only knows declared liquid: declare_volume what a person filled in, "
                    "or draw less.",
                )
            if now > well.max_volume + _EPS:
                raise InvalidParametersError(
                    f"well {well.get_identifier()} would overflow: it holds at most {well.max_volume:g} uL "
                    f"and would get {now:g} uL",
                    hint="Deliver less, or into another well.",
                )
            level[well.name] = now

    def _stroke_plan(
        self,
        command: str,
        slot: str,
        wells: Sequence[str],
        volume_ul: float,
        flow_rate_ul_s: float | None = None,
    ) -> list[Any]:
        tip = self._head_tip()
        if tip is None:
            raise InterlockError(
                f"no tip on the pipetting head; cannot {command}", hint="Pick up a tip first."
            )
        limit = self.options.stroke_timeout_s
        if flow_rate_ul_s is not None and volume_ul > flow_rate_ul_s * limit:
            # Such a stroke could only end as "no answer in time, outcome unknown".
            raise InvalidParametersError(
                f"at {flow_rate_ul_s:g} uL/s a stroke of {volume_ul:g} uL takes longer than the "
                f"{limit:g} s this robot is given for one stroke",
                hint="Use a higher flow rate, or omit it for the robot's default.",
            )
        items = self._items(self._resource(slot, "plate", command), slot, wells)
        held, total = float(tip.tracker.get_used_volume()), volume_ul * len(items)
        if command == "aspirate":
            if held + total > tip.nominal_volume + _EPS:
                raise InvalidParametersError(
                    f"{total:g} uL do not fit: the tip holds {held:g} of {tip.nominal_volume:g} uL",
                    hint="Aspirate less, or dispense first (several wells are several strokes into one tip).",
                )
            self._check_fill([(w, -volume_ul) for w in items])
        else:
            if total > held + _EPS:
                raise InvalidParametersError(
                    f"the tip holds {held:g} uL; {total:g} uL cannot be dispensed",
                    hint="Dispense at most what the tip holds, or aspirate more first.",
                )
            self._check_fill([(w, volume_ul) for w in items])
        return items

    def _transfer_plan(
        self,
        source_slot: str,
        source_wells: Sequence[str],
        dest_slot: str,
        dest_wells: Sequence[str],
        volume_ul: float,
        new_tip: str,
    ) -> tuple[list[tuple[Any, Any]], list[tuple[str, Any]]]:
        """Check a transfer; return its (source, destination) well pairs and the tips it will take."""
        sources = self._items(
            self._resource(source_slot, "plate", "transfer from"), source_slot, source_wells
        )
        dests = self._items(self._resource(dest_slot, "plate", "transfer into"), dest_slot, dest_wells)
        if len(sources) not in (1, len(dests)):
            raise InvalidParametersError(
                f"{len(sources)} source wells cannot be paired with {len(dests)} destination wells",
                hint="Give one source well for all destinations, or as many source wells as destinations.",
            )
        pairs = list(zip(sources * len(dests) if len(sources) == 1 else sources, dests, strict=True))
        tip = self._head_tip()
        if new_tip == "never":
            if tip is None:
                raise InterlockError("new_tip 'never' needs a tip on the head", hint="Pick up a tip first.")
            if tip.tracker.get_used_volume() > _EPS:
                raise InterlockError("the tip on the head holds liquid", hint="Dispense or drop it first.")
            tips, capacities = [], [tip.nominal_volume]
        else:
            if tip is not None:
                raise InterlockError(
                    "a tip is already on the pipetting head",
                    hint="Drop it with drop_tips, or use new_tip 'never' to transfer with it.",
                )
            tips = self._next_tips(len(pairs) if new_tip == "always" else 1)
            capacities = [spot.get_tip().nominal_volume for _, spot in tips]
        if volume_ul > min(capacities) + _EPS:
            raise InvalidParametersError(
                f"{volume_ul:g} uL do not fit into a {min(capacities):g} uL tip",
                hint="This bridge does not split volumes: transfer at most one tip's volume per well.",
            )
        self._check_fill([step for s, d in pairs for step in ((s, -volume_ul), (d, volume_ul))])
        return pairs, tips

    def _declare_plan(self, slot: str, wells: Sequence[str], volume_ul: float) -> list[Any]:
        items = self._items(self._resource(slot, "plate", "declare liquid in"), slot, wells)
        largest = min(w.max_volume for w in items)
        if volume_ul > largest + _EPS:
            raise InvalidParametersError(
                f"a well of this labware holds at most {largest:g} uL",
                hint="Declare what the wells really hold.",
            )
        return items

    # ------------------------------------------------------------------
    # talking to PyLabRobot

    async def _call(self, what: str, method: Any, *args: Any, then: Any = None, **kwargs: Any) -> None:
        """One PyLabRobot call - one stroke.

        The call is never cancelled: PyLabRobot would leave its trackers half
        updated, and the robot finishes the stroke regardless.  A command that
        is cancelled sees the stroke out and gives way afterwards, however
        often it is asked.  The wait is bounded by ``stroke_timeout_s``: a call
        that has not answered by then is left alone - not cancelled - and its
        outcome counts as unknown.

        :param then: called when PyLabRobot confirmed the stroke, also if the
            command was cancelled meanwhile: bookkeeping that must follow the
            robot, not the fate of the command.
        """
        if self._stroke is not None and not self._stroke.done():
            raise DeviceBusyError("a stroke is still under way", hint="Wait for it to end, then try again.")
        self._check_usable()
        self._track(_plr())
        stroke = asyncio.ensure_future(method(*args, use_channels=[0], **kwargs))
        stroke.add_done_callback(lambda task: self._settled(what, task))
        self._stroke = stroke
        loop, limit = asyncio.get_running_loop(), self.options.stroke_timeout_s
        give_up_at = loop.time() + limit
        cancelled: asyncio.CancelledError | None = None
        while not stroke.done() and (left := give_up_at - loop.time()) > 0:
            try:
                await asyncio.wait({stroke}, timeout=left)
            except asyncio.CancelledError as exc:
                # Seen out first: the robot finishes the stroke whatever happens here.  The first
                # cancellation is passed on afterwards, with its reason.
                cancelled = cancelled or exc
        problem: LabmuxError | None = None
        cause: BaseException | None = None
        if not stroke.done():
            self._uncertain = f"{what} got no answer within {limit:g} s"
            problem = OutcomeUnknownError(
                f"{what}: PyLabRobot gave no answer within {limit:g} s; outcome unknown",
                hint=_UNKNOWN_HINT,
                details={"outcome": "unknown", "robot_may_still_be_moving": True},
            )
        elif stroke.cancelled():
            problem = OutcomeUnknownError(
                f"{what} was interrupted: the connection was closed under it; outcome unknown",
                hint=_UNKNOWN_HINT,
                details={"outcome": "unknown", "robot_may_still_be_moving": True},
            )
        elif (cause := stroke.exception()) is not None:
            problem = self._failure(what, cause)
        elif then is not None:
            then()
        if cancelled is not None:
            raise cancelled  # the latch and a stop that is not confirmed tell the rest
        if problem is not None:
            raise problem from cause

    def _settled(self, what: str, task: asyncio.Future[Any]) -> None:
        """Mark the trackers untrustworthy when a stroke did not end cleanly (also if nobody awaits it)."""
        if task.cancelled():
            self._uncertain = f"{what} was interrupted"
        elif (exc := task.exception()) is not None:
            self._uncertain = f"{what} failed ({_text(type(exc).__name__, 60)}: {_text(exc, 160)})"

    def _failure(self, what: str, exc: BaseException) -> LabmuxError:
        """A labmux error for an exception raised during a PyLabRobot call: the outcome is unknown.

        A time-out of the back end is an :class:`OutcomeUnknownError` - the robot may still be
        carrying the stroke out; any other exception is a :class:`DeviceError` (the robot or
        PyLabRobot reported a fault).  Either way the latch in :meth:`_check_usable` holds.
        """
        name = _text(type(exc).__name__, 60)
        per_channel = getattr(exc, "errors", None)
        details: dict[str, Any] = {"outcome": "unknown", "exception": name}
        if isinstance(per_channel, dict):
            details["channel_errors"] = {
                _text(k, 20): f"{_text(type(v).__name__, 60)}: {_text(v, 160)}"
                for k, v in list(per_channel.items())[:16]
            }
        kinds = {
            "NoTipError": "a tip was expected and was not there",
            "HasTipError": "a tip was found where none was expected",
            "TooLittleLiquidError": "there was too little liquid",
            "TooLittleVolumeError": "there was too little room for the liquid",
            "ResourceNotFoundError": "PyLabRobot did not find the labware",
            "ChannelizedError": "the robot reported errors per channel",
        }
        reason = kinds.get(type(exc).__name__, "it failed")
        if isinstance(exc, TimeoutError):
            # PyLabRobot's back ends stop waiting for the firmware; nothing tells the firmware to stop.
            reason = (
                "PyLabRobot got no answer from the robot in time - it may still be carrying the stroke out"
            )
            details["robot_may_still_be_moving"] = True
            return OutcomeUnknownError(
                f"{what}: {reason}; outcome unknown ({name}: {_text(exc)})",
                hint=_UNKNOWN_HINT,
                details=details,
            )
        return DeviceError(
            f"{what}: {reason}; outcome unknown ({name}: {_text(exc)})",
            hint=_UNKNOWN_HINT,
            details=details,
        )

    def _check_halt(self, halts: int, done: str) -> None:
        """End a composed command whose process was stopped (stop(), stop_pipetting) since it began."""
        if self._halts != halts:
            raise CommandStoppedError(
                f"halted by a stop after {done}",
                hint="Read tips_attached and read_volumes to see where things stand before continuing.",
            )

    # ------------------------------------------------------------------
    # the capability

    async def load_labware(self, slot: str, labware_type: str, labware_id: str | None = None) -> None:
        """Declare what a slot holds; a newly declared tip rack is full.  Nothing moves."""
        lh = self._lh()
        self._check_usable()
        self._check_idle()
        self._check_load(slot, labware_type, labware_id)
        if slot in self._declared:
            return  # the same declaration again
        place = self._slots[slot]
        resource = self._definition(
            _plr(), labware_type, f"labmux_{list(self._slots).index(slot)}", "labware"
        )
        try:
            if place.carrier is None:
                lh.deck.assign_child_at_slot(resource, place.index)
            else:
                place.carrier[place.index] = resource
        except Exception as exc:
            raise InvalidParametersError(
                f"PyLabRobot does not accept {labware_type} in slot {slot!r}: "
                f"{_text(type(exc).__name__, 60)}: {_text(exc)}",
                hint="Choose another slot or labware type. If it ought to fit, an operator must check "
                "the deck in the configuration.",
            ) from exc
        self._declared[slot] = _Declared(labware_type, labware_id, resource)

    async def remove_labware(self, slot: str) -> None:
        """Declare a slot empty.  Nothing moves."""
        self._lh()
        self._check_usable()
        self._check_idle()
        if slot not in self._slots:
            raise InvalidParametersError(
                f"the deck has no slot {slot!r}", hint=f"Deck slots: {', '.join(self._slots)}."
            )
        declared = self._declared.get(slot)
        if declared is None:
            return
        try:
            parent = declared.resource.parent
            if parent is not None:
                parent.unassign_child_resource(declared.resource)
        except Exception as exc:
            raise DeviceError(
                f"PyLabRobot could not take the labware off slot {slot!r}: "
                f"{_text(type(exc).__name__, 60)}: {_text(exc)}",
                hint="The slot is still declared. An operator can reconnect the device, which starts "
                "from an empty deck.",
            ) from exc
        del self._declared[slot]
        self._returned.pop(slot, None)
        if self._tip_from is not None and self._tip_from[0] == slot:
            self._tip_from = None

    async def pick_up_tips(self, slot: str, wells: list[str] | None = None) -> None:
        """Pick up one tip (one channel): the next unused one in the rack, or the position given."""
        self._check_usable()
        spot = self._pick_plan(slot, wells)

        def picked() -> None:
            self._tip_from = (slot, spot.get_identifier())

        await self._call("pick_up_tips", self._lh().pick_up_tips, [spot], then=picked)

    async def drop_tips(self, slot: str | None = None, wells: list[str] | None = None) -> None:
        """Drop the tip into the deck's trash, or return it to a rack position; nothing happens without a tip.

        A returned tip has been used: it is not handed out again as "the next
        unused tip", only when its position is named.
        """
        self._check_usable()
        target = self._drop_plan(slot, wells)
        if target is None:
            return

        def dropped() -> None:
            self._tip_from = None
            if slot is not None:
                self._returned.setdefault(slot, set()).add(target.get_identifier())

        if slot is None:
            await self._call("drop_tips", self._lh().discard_tips, then=dropped)
        else:
            await self._call("drop_tips", self._lh().drop_tips, [target], then=dropped)

    async def aspirate(
        self,
        slot: str,
        wells: list[str],
        volume_ul: float,
        flow_rate_ul_s: float | None = None,
        height_from_bottom_mm: float | None = None,  # not offered (unsupported_params): never passed
    ) -> None:
        """Draw ``volume_ul`` from each well into the one tip, a stroke per well, in order."""
        await self._strokes("aspirate", slot, wells, volume_ul, flow_rate_ul_s)

    async def dispense(
        self,
        slot: str,
        wells: list[str],
        volume_ul: float,
        flow_rate_ul_s: float | None = None,
        height_from_bottom_mm: float | None = None,  # not offered (unsupported_params): never passed
        blow_out: bool = False,  # not offered (unsupported_params): never passed
    ) -> None:
        """Deliver ``volume_ul`` from the one tip into each well, a stroke per well, in order."""
        await self._strokes("dispense", slot, wells, volume_ul, flow_rate_ul_s)

    async def _strokes(
        self, command: str, slot: str, wells: list[str], volume_ul: float, flow_rate_ul_s: float | None
    ) -> None:
        self._check_usable()
        items = self._stroke_plan(command, slot, wells, volume_ul, flow_rate_ul_s)
        method = getattr(self._lh(), command)
        flow = [flow_rate_ul_s] if flow_rate_ul_s is not None else None
        halts = self._halts
        for done, well in enumerate(items):
            step = f"{done} of {len(items)} strokes"
            self._check_halt(halts, step)
            what = f"{command} {well.get_identifier()}" + (f" (after {step})" if len(items) > 1 else "")
            await self._call(what, method, [well], vols=[volume_ul], flow_rates=flow)

    async def transfer(
        self,
        source_slot: str,
        source_wells: list[str],
        dest_slot: str,
        dest_wells: list[str],
        volume_ul: float,
        new_tip: str = "always",
        mix_after_count: int = 0,
    ) -> TransferResult:
        """Move ``volume_ul`` into each destination well, one well at a time.

        Cancelling finishes the transfer under way, then stops; cancelling
        again, or a stop, ends it before its next stroke.  The command returns
        only when the strokes it started have ended: nothing it composed goes
        on behind its back.
        """
        self._check_usable()
        pairs, tips = self._transfer_plan(
            source_slot, source_wells, dest_slot, dest_wells, volume_ul, new_tip
        )
        lh, halts = self._lh(), self._halts
        result = TransferResult(transfer_count=0, tips_used_count=0)
        fresh = iter(tips)

        def tip_gone() -> None:
            self._tip_from = None

        async def one(source: Any, dest: Any) -> None:
            step = f"{result['transfer_count']} of {len(pairs)} transfers"
            if self._head_tip() is None:
                slot, spot = next(fresh)
                self._check_halt(halts, step)
                await self._call(f"pick_up_tips (after {step})", lh.pick_up_tips, [spot])
                self._tip_from = (slot, spot.get_identifier())
                result["tips_used_count"] += 1
            mixing = [(lh.aspirate, dest), (lh.dispense, dest)] * mix_after_count
            moves = [(lh.aspirate, source), (lh.dispense, dest), *mixing]
            for method, well in moves:
                self._check_halt(halts, step)
                what = f"{method.__name__} {well.get_identifier()} (after {step})"
                await self._call(what, method, [well], vols=[volume_ul])
            if new_tip == "always":
                self._check_halt(halts, step)
                await self._call(f"drop_tips (after {step})", lh.discard_tips)
                self._tip_from = None
            result["transfer_count"] += 1

        for source, dest in pairs:
            # One transfer runs in a task of its own, so that a cancellation reaches it between two
            # transfers and not between an aspirate and its dispense.
            task = asyncio.ensure_future(one(source, dest))
            cancelled: asyncio.CancelledError | None = None
            while not task.done():
                try:
                    await asyncio.wait({task})
                except asyncio.CancelledError as exc:
                    if cancelled is not None:
                        self._halts += 1  # asked again: end before the next stroke, as a stop would
                    cancelled = cancelled or exc
            if cancelled is not None:
                if not task.cancelled():
                    task.exception()  # retrieved; the cancellation is what is reported
                raise cancelled
            task.result()  # raises what the transfer raised: a failed stroke, a halt
            report_progress(result["transfer_count"] / len(pairs), f"{result['transfer_count']} transferred")
        if new_tip == "once":
            self._check_halt(halts, f"{len(pairs)} transfers")
            await self._call(f"drop_tips (after {len(pairs)} transfers)", lh.discard_tips, then=tip_gone)
        return result

    async def deck_slots(self) -> list[str]:
        """Names of all deck slots: carrier sites ('<carrier>/<n>') or the deck's own slot numbers."""
        return list(self._slots)

    async def deck(self) -> list[DeckEntry]:
        """The declared labware, in slot order."""
        return [
            DeckEntry(
                slot=s, labware_type=self._declared[s].labware_type, labware_id=self._declared[s].labware_id
            )
            for s in self._slots
            if s in self._declared
        ]

    async def tips_attached(self) -> bool:
        """Whether PyLabRobot's tracker has a confirmed tip on the channel this bridge uses.

        A record, not a sensor reading: during a pick-up it stays false, and
        during a drop true, until PyLabRobot has confirmed the stroke; after a
        reconnect it is false whatever is on the head.
        """
        return self._head_tip() is not None

    async def labware_types(self) -> list[str]:
        """The PyLabRobot labware definitions load_labware accepts (from the configuration)."""
        return list(self._labware)

    async def pipette_channel_count(self) -> int:
        """Always 1: this bridge pipettes with one channel, whatever the head has."""
        return 1

    # ------------------------------------------------------------------
    # device-specific

    # MODERATE, not LOW: the declaration is what the tip and volume checks rely on, so a person confirms it.
    @command(risk=Risk.MODERATE, idempotent=True, checks=("The wells really hold this volume now",))
    async def declare_volume(
        self,
        slot: Annotated[Name, Q(description="Slot of the plate, as named in deck_slots.")],
        wells: Annotated[Wells, Q(description="Wells that hold the volume.")],
        volume_ul: Annotated[float, Q(ge=0, le=10_000, description="Liquid each well holds now.")],
    ) -> None:
        """Tell the volume tracker what a person put into wells.  Nothing moves.

        This changes what later commands are allowed to do: aspirating is refused
        from a well the tracker counts as empty, and dispensing into one it
        counts as full.  A wrong declaration lets the robot draw air or overflow
        a well, which is why it needs the same approval as a stroke.
        """
        self._lh()
        self._check_usable()
        self._check_idle()  # a stroke under way would be committed on top of the new number
        for well in self._declare_plan(slot, wells, volume_ul):
            well.tracker.set_volume(volume_ul)

    @command(risk=Risk.SAFE)
    async def read_volumes(
        self,
        slot: Annotated[Name, Q(description="Slot of the plate, as named in deck_slots.")],
        wells: Annotated[Wells, Q(description="Wells to read.")],
    ) -> list[WellVolume]:
        """What the volume tracker counts in each well: what was declared plus what the robot moved.

        Not a measurement: the robot has no liquid sensing through this bridge.
        While a stroke is under way the numbers already include it; after a
        stroke that failed they may be wrong.
        """
        items = self._items(self._resource(slot, "plate", "read volumes of"), slot, wells)
        return [
            WellVolume(well=w.get_identifier(), volume_ul=float(w.tracker.get_used_volume())) for w in items
        ]
