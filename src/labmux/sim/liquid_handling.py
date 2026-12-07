"""Simulated pipetting robot: a deck of declared labware and a head that moves, picks up tips and pipettes.

The robot knows only what has been declared on its deck, as a real one does.
Time passes in the head's motions (``pipette_move_s`` per move,
``pipette_tip_s`` to press on or eject tips) and in its plunger strokes, which
move liquid at the flow rate.  A stroke under way is kept as ``sim_pipette_stroke`` and
evaluated in closed form - volume moved = flow rate * time since the stroke
began, up to the stroke's volume - whenever the robot is read, halted or the
stroke ends, so that a halted or cancelled stroke leaves exactly what it had
moved in the tips.

What the robot has moved is recorded per well (``sim_pipette_well_change_ul``: net
uL added, negative where liquid was taken), not what the wells hold: like
most pipetting robots it has no liquid-level sensing, so it cannot tell a
full well from an empty one and aspirates air from an empty well.

A halt from elsewhere (``stop_pipetting``, the lab's emergency stop) ends a
running command with :class:`~labmux.errors.CommandStoppedError`, saying how
far it had got.  Each command and halt
increments ``sim_pipette_run``, which is how the running command notices.

A generic twin stands in for a robot with its own deck and labware.  Where the
device's ``limits`` name the slots and the labware types its driver accepts
(``allowed``), the simulated robot has that deck and that vocabulary instead
of its own, and works out what an unfamiliar type is from its name.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from labmux.capabilities.liquid_handling import DeckEntry, LiquidHandling, TransferResult
from labmux.capabilities.types import PLATE_LAYOUTS, check_wells, row_label
from labmux.errors import CommandStoppedError, InterlockError, InvalidParametersError, LabmuxError
from labmux.jobs import report_progress
from labmux.sim.limits import driver_limit

if TYPE_CHECKING:
    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimLiquidHandling"]

_EPS_UL = 1e-6
#: Working volume of one well of an ordinary plate of each format (uL), for labware known by name only.
_USUAL_WELL_UL: dict[int, float] = {
    6: 16_800.0,
    12: 6_900.0,
    24: 3_400.0,
    48: 1_600.0,
    96: 360.0,
    384: 112.0,
    1536: 12.5,
}
#: A volume in a labware name: "300ul", "2ml", "1.5mL".
_NAME_VOLUME = re.compile(r"(\d+(?:\.\d+)?)\s*(ul|ml)(?![a-z])")
#: A bare number in a labware name - not part of a volume - which may be its well count.
_NAME_COUNT = re.compile(r"(?<![\d.])(\d+)(?![\d.]|\s*(?:ul|ml)(?![a-z]))")


@dataclass(frozen=True)
class _Labware:
    """A kind of labware the robot knows."""

    well_count: int
    #: Working volume of one well, or the volume one tip holds.
    capacity_ul: float
    tiprack: bool = False


_LABWARE: dict[str, _Labware] = {
    "tiprack_96_20ul": _Labware(96, 20.0, tiprack=True),
    "tiprack_96_300ul": _Labware(96, 300.0, tiprack=True),
    "tiprack_96_1000ul": _Labware(96, 1000.0, tiprack=True),
    "plate_96_flat_360ul": _Labware(96, 360.0),
    "plate_96_deepwell_2000ul": _Labware(96, 2000.0),
    "plate_384_flat_112ul": _Labware(384, 112.0),
    "tuberack_24_1500ul": _Labware(24, 1500.0),
}


@dataclass
class _Stroke:
    """A plunger stroke under way: ``rate_ul_s`` per tip, positive while aspirating."""

    slot: str
    wells: list[str]
    rate_ul_s: float
    volume_ul: float
    started_at: float
    done_ul: float = 0.0


def _guess_labware(name: str, tip_ul: float) -> _Labware:
    """Describe a labware type known by name only, from what the name says.

    A twin has nothing else to go by: "tip" in the name makes it a tip rack, a
    bare plate format (96, 384 ...) its well count, a volume ("300ul", "2ml")
    what a tip or well holds.  What the name does not say is assumed: 96
    positions, tips of ``tip_ul``, wells of the usual volume for the format.
    """
    lowered = name.lower()
    tiprack = "tip" in lowered
    counts = [int(n) for n in _NAME_COUNT.findall(lowered) if int(n) in PLATE_LAYOUTS]
    well_count = counts[0] if counts else 96
    volume = _NAME_VOLUME.search(lowered)
    if volume is not None and float(volume.group(1)) > 0:
        capacity = float(volume.group(1)) * (1000.0 if volume.group(2) == "ml" else 1.0)
    else:
        capacity = tip_ul if tiprack else _USUAL_WELL_UL[well_count]
    return _Labware(well_count, capacity, tiprack)


def _tip_order(well_count: int) -> list[str]:
    """Rack positions in the order a robot takes tips: down each column, then the next column."""
    rows, columns = PLATE_LAYOUTS[well_count]
    return [f"{row_label(r)}{c + 1}" for c in range(columns) for r in range(rows)]


class SimLiquidHandling(LiquidHandling):
    """Simulated single-channel pipetting robot with an eleven-slot deck.

    Labware is declared from a fixed vocabulary (``labware_types``); declaring a
    slot again with the same labware changes nothing, with other labware it is
    refused until the slot is declared empty - a new declaration of a tip rack
    is a full rack.  Tips are taken from racks in column order, A1, B1 ... H1,
    A2.  ``drop_tips`` without tips on the head does nothing, and returning tips
    to a rack without naming positions puts them back where they came from.  A
    tip that has been returned is a used tip: it can be picked up again by
    naming its position, but it is never handed out as "the next unused tip"
    and ``transfer`` never takes it as a fresh one.
    ``aspirate`` refuses more than the tips or the pipette hold, ``dispense``
    more than the tips hold, and both a well count that differs from the
    number of tips on the head; ``blow_out`` empties the tips into the wells.
    The tip height is accepted and not modelled.  ``transfer`` splits a volume
    larger than the tips hold into several equal strokes, as pipetting robots
    do, mixes with the transfer volume, and on cancellation finishes the
    transfer under way (tips dropped with ``new_tip`` 'always') before it
    stops.  It takes each set of fresh tips from one rack, as pipetting
    software does: among the racks that still have enough, the one with the
    smallest tips that take the transfer volume in one stroke (ties: the
    lowest slot); if no tips take it in one stroke, the one whose tips need
    the fewest.  It is refused before anything moves if the racks cannot
    supply every set.  ``pick_up_tips`` takes from the rack it is given.  ``stop_pipetting`` and ``stop()`` halt the head at once; what
    is in the tips stays there and the tips stay on, and the command they
    halted raises ``CommandStoppedError``.

    Simulation state:
        sim_pipette_deck: declared labware, ``{slot: (labware_type, labware_id)}``.
        sim_pipette_labware: the labware types the robot knows, ``{name: description}``.
        sim_pipette_tips_used: rack positions without a tip, ``{slot: set of wells}``.
        sim_pipette_tips_returned: rack positions holding a used tip that was put back, ``{slot: set of wells}``.
        sim_pipette_tips: liquid in each tip on the head (uL), one entry per tip; empty without tips.
        sim_pipette_tip_ul: what one tip on the head holds (uL).
        sim_pipette_tip_origin: ``(slot, wells)`` the tips on the head came from, or None.
        sim_pipette_well_change_ul: net liquid moved into each well, ``{slot: {well: uL}}``.
        sim_pipette_stroke: the plunger stroke under way, or None.
        sim_pipette_run: incremented by every command and halt.

    Options:
        deck_slots ("1" to "11"): names of the deck slots.  Without the option, the slots the
            device's ``limits`` allow for ``load_labware``, so that a generic twin has its
            driver's deck.
        pipette_channel_count (1): channels of the mounted pipette.
        pipette_max_volume_ul (none): largest volume the pipette draws in one stroke.  Without
            the option, the largest ``volume_ul`` the device's ``limits`` allow for
            ``aspirate``; without that either, whatever the tips on the head hold.
        pipette_flow_rate_ul_s (100.0): default plunger flow rate.
        pipette_move_s (1.0): time for one move of the head across the deck.
        pipette_tip_s (2.0): time to press tips on or eject them.

    The labware vocabulary is the built-in one (three tip racks, three plates, a tube rack)
    unless the device's ``limits`` name the types ``load_labware`` accepts: then it is those,
    each described from its name where it is not a built-in type.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel

    def sim_init(self) -> None:
        self.sim_pipette_deck: dict[str, tuple[str, str | None]] = {}
        self.sim_pipette_labware: dict[str, _Labware] = self._sim_pipette_vocabulary()
        self.sim_pipette_tips_used: dict[str, set[str]] = {}
        self.sim_pipette_tips_returned: dict[str, set[str]] = {}
        self.sim_pipette_tips: list[float] = []
        self.sim_pipette_tip_ul = 0.0
        self.sim_pipette_tip_origin: tuple[str, list[str]] | None = None
        self.sim_pipette_well_change_ul: dict[str, dict[str, float]] = {}
        self.sim_pipette_stroke: _Stroke | None = None
        self.sim_pipette_run = 0

    async def sim_stop(self) -> None:
        self._sim_pipette_halt()

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        p = params
        if command == "load_labware":
            self._sim_pipette_check_load(p["slot"], p["labware_type"], p.get("labware_id"))
        elif command == "remove_labware":
            self._sim_pipette_check_slot(p["slot"])
        elif command == "pick_up_tips":
            self._sim_pipette_check_pick(p["slot"], p.get("wells"))
        elif command == "drop_tips":
            self._sim_pipette_check_drop(p.get("slot"), p.get("wells"))
        elif command in ("aspirate", "dispense"):
            self._sim_pipette_check_stroke(command, p["slot"], p["wells"], float(p["volume_ul"]))
        elif command == "transfer":
            self._sim_pipette_plan_transfer(
                p["source_slot"],
                p["source_wells"],
                p["dest_slot"],
                p["dest_wells"],
                float(p["volume_ul"]),
                p.get("new_tip", "always"),
            )

    # -- configuration -------------------------------------------------------

    def _sim_pipette_slots(self) -> list[str]:
        slots = getattr(self.options, "deck_slots", None)
        if slots is None:
            slots = driver_limit(self, "load_labware", "slot").get("allowed")
        if isinstance(slots, str) or not isinstance(slots, list | tuple) or not slots:
            slots = [str(i) for i in range(1, 12)]
        return [str(s) for s in slots]

    def _sim_pipette_vocabulary(self) -> dict[str, _Labware]:
        names = driver_limit(self, "load_labware", "labware_type").get("allowed")
        if isinstance(names, str) or not isinstance(names, list | tuple) or not names:
            return dict(_LABWARE)
        tip_ul = self._sim_pipette_top_ul() or 300.0
        return {str(n): _LABWARE.get(str(n)) or _guess_labware(str(n), tip_ul) for n in names}

    def _sim_pipette_channels(self) -> int:
        return max(1, int(getattr(self.options, "pipette_channel_count", 1)))

    def _sim_pipette_top_ul(self) -> float | None:
        """The largest stroke of the mounted pipette, or None where only the tips limit it."""
        top = getattr(self.options, "pipette_max_volume_ul", None)
        if top is None:
            top = driver_limit(self, "aspirate", "volume_ul").get("max")
        if isinstance(top, bool) or not isinstance(top, int | float) or top <= 0:
            return None
        return float(top)

    def _sim_pipette_stroke_max(self, tip_ul: float) -> float:
        """The largest single stroke with tips of ``tip_ul``: what the tips and the pipette both hold."""
        top = self._sim_pipette_top_ul()
        return tip_ul if top is None else min(tip_ul, top)

    def _sim_pipette_flow(self, flow_rate_ul_s: float | None) -> float:
        return flow_rate_ul_s or float(getattr(self.options, "pipette_flow_rate_ul_s", 100.0))

    # -- the model -----------------------------------------------------------

    def _sim_pipette_advance_stroke(self, complete: bool = False) -> None:
        """Move the liquid of the stroke under way up to the present (all of it with ``complete``)."""
        stroke = self.sim_pipette_stroke
        if stroke is None:
            return
        reached = abs(stroke.rate_ul_s) * (self.clock.now() - stroke.started_at)
        amount = (stroke.volume_ul if complete else min(stroke.volume_ul, reached)) - stroke.done_ul
        if amount <= 0:
            return
        sign = 1.0 if stroke.rate_ul_s > 0 else -1.0
        changes = self.sim_pipette_well_change_ul.setdefault(stroke.slot, {})
        for index, well in enumerate(stroke.wells):
            self.sim_pipette_tips[index] += sign * amount
            changes[well] = changes.get(well, 0.0) - sign * amount
        stroke.done_ul += amount

    def _sim_pipette_halt(self) -> None:
        self._sim_pipette_advance_stroke()
        self.sim_pipette_stroke = None
        self.sim_pipette_run += 1

    def _sim_pipette_begin(self) -> int:
        """Start a command: a stroke left from an interrupted one is over; return the run id."""
        self._sim_pipette_halt()
        return self.sim_pipette_run

    async def _sim_pipette_wait(self, run: int, seconds: float, doing: str) -> None:
        await self.clock.sleep(seconds)
        if self.sim_pipette_run != run:
            raise CommandStoppedError(
                f"the pipetting head was stopped while {doing}",
                hint="Something stopped the robot (stop_pipetting or a lab stop). Read tips_attached "
                "and check the deck before deciding what to do next; liquid in the tips stays there.",
            )

    def _sim_pipette_labware(self, slot: str, *, tiprack: bool, what: str) -> _Labware:
        self._sim_pipette_check_slot(slot)
        if slot not in self.sim_pipette_deck:
            raise InvalidParametersError(
                f"nothing is declared in slot {slot!r}",
                hint="Declare the labware with load_labware first; the robot only knows what it has "
                "been told is on its deck.",
            )
        labware = self._sim_pipette_kind(slot)
        if labware.tiprack != tiprack:
            raise InvalidParametersError(
                f"slot {slot!r} holds {self.sim_pipette_deck[slot][0]}, which cannot be used to {what}",
                hint="Use a slot holding a tip rack for tips and a plate or tube rack for liquid (see deck).",
            )
        return labware

    def _sim_pipette_kind(self, slot: str) -> _Labware:
        """What the labware declared in ``slot`` is (the slot must be occupied)."""
        name = self.sim_pipette_deck[slot][0]
        known = self.sim_pipette_labware.get(name) or _LABWARE.get(name)
        # A declaration injected into sim_pipette_deck under a name nobody described: go by the name.
        return known if known is not None else _guess_labware(name, self._sim_pipette_top_ul() or 300.0)

    def _sim_pipette_fresh_tips(self, slot: str) -> list[str]:
        """Rack positions holding an unused tip, in the order the robot takes them."""
        gone = self.sim_pipette_tips_used.get(slot, set()) | self.sim_pipette_tips_returned.get(slot, set())
        return [w for w in _tip_order(self._sim_pipette_kind(slot).well_count) if w not in gone]

    def _sim_pipette_rack_for(self, racks: Sequence[str], volume_ul: float) -> str | None:
        """Of ``racks`` (in slot order), the one whose tips suit strokes of ``volume_ul``, or None.

        The smallest tips that take the volume in one stroke; if none do, those that take most.
        """

        def preference(slot: str) -> tuple[float, ...]:
            tip_ul = self._sim_pipette_kind(slot).capacity_ul
            stroke_ul = self._sim_pipette_stroke_max(tip_ul)
            return (0.0, tip_ul) if stroke_ul >= volume_ul - _EPS_UL else (1.0, -stroke_ul, tip_ul)

        return min(racks, key=preference, default=None)  # min keeps the first of equals: slot order

    def _sim_pipette_tip_racks(self) -> list[str]:
        return [
            s
            for s in self._sim_pipette_slots()
            if s in self.sim_pipette_deck and self._sim_pipette_kind(s).tiprack
        ]

    # -- checks, shared by sim_precheck and the commands -----------------------

    def _sim_pipette_check_slot(self, slot: str) -> None:
        if slot not in self._sim_pipette_slots():
            raise InvalidParametersError(
                f"the deck has no slot {slot!r}",
                hint=f"Deck slots: {', '.join(self._sim_pipette_slots())} (see deck_slots).",
            )

    def _sim_pipette_check_load(self, slot: str, labware_type: str, labware_id: str | None) -> None:
        self._sim_pipette_check_slot(slot)
        if labware_type not in self.sim_pipette_labware:
            raise InvalidParametersError(
                f"unknown labware type {labware_type!r}",
                hint=f"Known types: {', '.join(sorted(self.sim_pipette_labware))} (see labware_types).",
            )
        current = self.sim_pipette_deck.get(slot)
        if current is not None and current != (labware_type, labware_id):
            raise InvalidParametersError(
                f"slot {slot!r} is already declared to hold {current[0]}",
                hint="If the labware has been replaced, declare the slot empty with remove_labware first.",
            )

    def _sim_pipette_check_tip_count(self, wells: Sequence[str], what: str) -> None:
        if len(wells) != len(self.sim_pipette_tips):
            raise InvalidParametersError(
                f"{len(wells)} well(s) given for {what}, but {len(self.sim_pipette_tips)} tip(s) are on the head",
                hint="Give one well per tip on the head, in channel order.",
            )

    def _sim_pipette_check_pick(self, slot: str, wells: Sequence[str] | None) -> None:
        if self.sim_pipette_tips:
            raise InterlockError(
                "tips are already on the pipetting head",
                hint="Drop them first with drop_tips (into the waste, or back into a rack).",
            )
        labware = self._sim_pipette_labware(slot, tiprack=True, what="pick up tips")
        if wells is None:
            fresh = self._sim_pipette_fresh_tips(slot)
            if len(fresh) < self._sim_pipette_channels():
                raise InvalidParametersError(
                    f"the tip rack in slot {slot!r} has {len(fresh)} unused tip(s) left; "
                    f"{self._sim_pipette_channels()} are needed",
                    hint="Pick up from another rack, or replace this one: remove_labware, then load_labware.",
                )
            return
        if len(wells) > self._sim_pipette_channels():
            raise InvalidParametersError(
                f"the pipette has {self._sim_pipette_channels()} channel(s); {len(wells)} tips cannot be picked up",
                hint="Give at most one tip position per channel.",
            )
        check_wells(wells, labware.well_count)
        if len(set(wells)) != len(wells):
            raise InvalidParametersError(
                "the same tip position was given more than once",
                hint="Give each tip position once, one per channel.",
            )
        # A position named outright may hold a tip that was returned: the caller asked for that one.
        missing = [w for w in wells if w in self.sim_pipette_tips_used.get(slot, set())]
        if missing:
            raise InvalidParametersError(
                f"no tip at {', '.join(missing)} in the rack in slot {slot!r}",
                hint="Omit wells to take the next unused tips.",
            )

    def _sim_pipette_check_drop(self, slot: str | None, wells: Sequence[str] | None) -> None:
        if not self.sim_pipette_tips:
            return  # nothing to drop: nothing happens
        if slot is None:
            if wells is not None:
                raise InvalidParametersError(
                    "rack positions were given without the slot of the rack",
                    hint="Give slot as well to return the tips to a rack, or neither to drop them into the waste.",
                )
            return
        labware = self._sim_pipette_labware(slot, tiprack=True, what="return tips to")
        if wells is None:
            if self.sim_pipette_tip_origin is None or self.sim_pipette_tip_origin[0] != slot:
                raise InvalidParametersError(
                    f"the tips on the head did not come from slot {slot!r}",
                    hint="Give the rack positions to return them to, or omit slot to drop them into the waste.",
                )
            return
        self._sim_pipette_check_tip_count(wells, "returning tips")
        check_wells(wells, labware.well_count)
        if len(set(wells)) != len(wells):
            raise InvalidParametersError(
                "the same rack position was given more than once",
                hint="Give each tip its own empty rack position.",
            )
        taken = [w for w in wells if w not in self.sim_pipette_tips_used.get(slot, set())]
        if taken:
            raise InvalidParametersError(
                f"rack positions {', '.join(taken)} in slot {slot!r} still hold a tip",
                hint="Return the tips to empty positions, or drop them into the waste.",
            )

    def _sim_pipette_check_stroke(
        self, command: str, slot: str, wells: Sequence[str], volume_ul: float
    ) -> None:
        if not self.sim_pipette_tips:
            raise InterlockError(
                f"no tips on the pipetting head; cannot {command}",
                hint="Pick up tips first with pick_up_tips.",
            )
        labware = self._sim_pipette_labware(slot, tiprack=False, what=command)
        self._sim_pipette_check_tip_count(wells, command)
        check_wells(wells, labware.well_count)
        if command == "aspirate":
            room = self._sim_pipette_stroke_max(self.sim_pipette_tip_ul) - max(self.sim_pipette_tips)
            if volume_ul > room + _EPS_UL:
                raise InvalidParametersError(
                    f"{volume_ul:g} uL does not fit: the tips can take {max(room, 0.0):g} uL more",
                    hint="Aspirate less, or dispense first; transfer splits large volumes by itself.",
                )
            if volume_ul > labware.capacity_ul:
                raise InvalidParametersError(
                    f"a well of {self.sim_pipette_deck[slot][0]} holds at most {labware.capacity_ul:g} uL",
                    hint="Aspirate at most what a well holds.",
                )
        else:
            held = min(self.sim_pipette_tips)
            if volume_ul > held + _EPS_UL:
                raise InvalidParametersError(
                    f"the tips hold {held:g} uL; {volume_ul:g} uL cannot be dispensed",
                    hint="Dispense at most what the tips hold, or aspirate more first.",
                )
            if volume_ul > labware.capacity_ul:
                raise InvalidParametersError(
                    f"a well of {self.sim_pipette_deck[slot][0]} holds at most {labware.capacity_ul:g} uL",
                    hint="Dispense at most what a well holds.",
                )

    def _sim_pipette_plan_transfer(
        self,
        source_slot: str,
        source_wells: Sequence[str],
        dest_slot: str,
        dest_wells: Sequence[str],
        volume_ul: float,
        new_tip: str,
    ) -> tuple[list[list[tuple[str, str]]], int, list[tuple[str, list[str]]]]:
        """Check a transfer and plan it.

        Returns the (source, destination) pairs in the sets the head handles in
        one go, the strokes each set takes, and the tips to pick up as
        ``(slot, rack positions)`` - one entry per set with ``new_tip`` 'always',
        one in all with 'once', none with 'never'.
        """
        source = self._sim_pipette_labware(source_slot, tiprack=False, what="transfer from")
        dest = self._sim_pipette_labware(dest_slot, tiprack=False, what="transfer into")
        check_wells(source_wells, source.well_count)
        check_wells(dest_wells, dest.well_count)
        if len(source_wells) not in (1, len(dest_wells)):
            raise InvalidParametersError(
                f"{len(source_wells)} source wells cannot be paired with {len(dest_wells)} destination wells",
                hint="Give one source well for all destinations, or as many source wells as destinations.",
            )
        if volume_ul > dest.capacity_ul:
            raise InvalidParametersError(
                f"a well of {self.sim_pipette_deck[dest_slot][0]} holds at most {dest.capacity_ul:g} uL",
                hint="Transfer at most what a destination well holds.",
            )
        sources = list(source_wells) * len(dest_wells) if len(source_wells) == 1 else list(source_wells)
        pairs = list(zip(sources, dest_wells, strict=True))
        picks: list[tuple[str, list[str]]] = []
        if new_tip == "never":
            if not self.sim_pipette_tips:
                raise InterlockError(
                    "new_tip 'never' needs tips on the head, and there are none",
                    hint="Pick up tips first, or use new_tip 'once' or 'always'.",
                )
            per_set = len(self.sim_pipette_tips)
            # What is already in the tips stays there and takes up room.
            stroke_max = self._sim_pipette_stroke_max(self.sim_pipette_tip_ul) - max(self.sim_pipette_tips)
            if stroke_max <= _EPS_UL:
                raise InvalidParametersError(
                    "the tips on the head are full; there is no room to transfer with them",
                    hint="Dispense what they hold first, or use new_tip 'once' or 'always' after drop_tips.",
                )
        else:
            if self.sim_pipette_tips:
                raise InterlockError(
                    "tips are already on the pipetting head",
                    hint="Drop them first with drop_tips, or use new_tip 'never' to transfer with them.",
                )
            per_set = min(self._sim_pipette_channels(), len(pairs))
        sets = [pairs[start : start + per_set] for start in range(0, len(pairs), per_set)]
        if new_tip != "never":
            # Every set of tips comes from one rack: the one with the smallest tips that take the volume.
            racks = self._sim_pipette_tip_racks()
            fresh = {slot: self._sim_pipette_fresh_tips(slot) for slot in racks}
            for count in [len(chunk) for chunk in sets] if new_tip == "always" else [per_set]:
                slot = self._sim_pipette_rack_for([s for s in racks if len(fresh[s]) >= count], volume_ul)
                if slot is None:
                    left = sum(len(tips) for tips in fresh.values())
                    raise InvalidParametersError(
                        f"this transfer needs another {count} fresh tip(s) from one rack; the declared "
                        f"racks cannot supply them ({left} unused tip(s) would be left over)",
                        hint="Declare a fresh tip rack (load_labware), transfer to fewer wells, or use "
                        "new_tip 'once'.",
                    )
                picks.append((slot, fresh[slot][:count]))
                del fresh[slot][:count]
            # Strokes are sized for the smallest tips the plan uses, so that none is overfilled.
            stroke_max = min(
                self._sim_pipette_stroke_max(self._sim_pipette_kind(slot).capacity_ul) for slot, _ in picks
            )
        return sets, math.ceil(volume_ul / stroke_max - 1e-9), picks

    # -- motions -------------------------------------------------------------

    async def _sim_pipette_pick(self, run: int, slot: str, wells: Sequence[str] | None) -> int:
        fresh = self._sim_pipette_fresh_tips(slot)
        chosen = list(wells) if wells is not None else fresh[: self._sim_pipette_channels()]
        doing = f"picking up tips in slot {slot}"
        await self._sim_pipette_wait(run, float(getattr(self.options, "pipette_move_s", 1.0)), doing)
        await self._sim_pipette_wait(run, float(getattr(self.options, "pipette_tip_s", 2.0)), doing)
        self.sim_pipette_tips_used.setdefault(slot, set()).update(chosen)
        self.sim_pipette_tips_returned.get(slot, set()).difference_update(chosen)
        self.sim_pipette_tips = [0.0] * len(chosen)
        self.sim_pipette_tip_ul = self._sim_pipette_kind(slot).capacity_ul
        self.sim_pipette_tip_origin = (slot, chosen)
        return len(chosen)

    async def _sim_pipette_drop(self, run: int, slot: str | None, wells: Sequence[str] | None) -> None:
        if not self.sim_pipette_tips:
            return
        doing = "dropping tips" if slot is None else f"returning tips to slot {slot}"
        await self._sim_pipette_wait(run, float(getattr(self.options, "pipette_move_s", 1.0)), doing)
        await self._sim_pipette_wait(run, float(getattr(self.options, "pipette_tip_s", 2.0)), doing)
        if slot is not None:
            back = list(wells) if wells is not None else (self.sim_pipette_tip_origin or (slot, []))[1]
            self.sim_pipette_tips_used.get(slot, set()).difference_update(back)
            self.sim_pipette_tips_returned.setdefault(slot, set()).update(back)  # in the rack again, but used
        self.sim_pipette_tips = []
        self.sim_pipette_tip_origin = None

    async def _sim_pipette_plunge(
        self, run: int, slot: str, wells: Sequence[str], volume_ul: float, flow_ul_s: float, aspirate: bool
    ) -> None:
        """Move the head to ``wells`` and run one plunger stroke there."""
        what = "aspirate" if aspirate else "dispense"
        doing = f"moving to slot {slot} to {what}"
        await self._sim_pipette_wait(run, float(getattr(self.options, "pipette_move_s", 1.0)), doing)
        stroke = _Stroke(
            slot, list(wells), flow_ul_s if aspirate else -flow_ul_s, volume_ul, self.clock.now()
        )
        self.sim_pipette_stroke = stroke
        try:
            await self._sim_pipette_wait(run, volume_ul / flow_ul_s, f"{what[:-1]}ing")
            self._sim_pipette_advance_stroke(complete=True)  # a timer can fire a hair early
        except CommandStoppedError as stopped:
            # The halt has brought the stroke up to the moment it stopped.
            raise CommandStoppedError(
                f"the {what} in slot {slot} was stopped after {stroke.done_ul:.1f} of {volume_ul:g} uL "
                "per tip",
                hint=stopped.hint,
            ) from None
        finally:
            if self.sim_pipette_stroke is stroke:  # also when cancelled: the plunger stops where it is
                self._sim_pipette_advance_stroke()
                self.sim_pipette_stroke = None

    async def _sim_pipette_blow_out(self, run: int, slot: str, wells: Sequence[str]) -> None:
        await self._sim_pipette_wait(run, 0.5, "blowing out")
        changes = self.sim_pipette_well_change_ul.setdefault(slot, {})
        for index, well in enumerate(wells):
            changes[well] = changes.get(well, 0.0) + self.sim_pipette_tips[index]
            self.sim_pipette_tips[index] = 0.0

    def _sim_pipette_forget(self, slot: str) -> None:
        """Drop what was known about the labware that stood in ``slot``."""
        self.sim_pipette_tips_used.pop(slot, None)
        self.sim_pipette_tips_returned.pop(slot, None)
        self.sim_pipette_well_change_ul.pop(slot, None)
        if self.sim_pipette_tip_origin is not None and self.sim_pipette_tip_origin[0] == slot:
            self.sim_pipette_tip_origin = (
                None  # the rack the tips came from is gone: they cannot go back "there"
            )

    # -- the capability ----------------------------------------------------

    async def load_labware(self, slot: str, labware_type: str, labware_id: str | None = None) -> None:
        """Declare what a slot holds; a newly declared tip rack is full."""
        self._sim_pipette_check_load(slot, labware_type, labware_id)
        if self.sim_pipette_deck.get(slot) != (labware_type, labware_id):
            self.sim_pipette_deck[slot] = (labware_type, labware_id)
            self._sim_pipette_forget(slot)

    async def remove_labware(self, slot: str) -> None:
        """Declare a slot empty."""
        self._sim_pipette_check_slot(slot)
        self.sim_pipette_deck.pop(slot, None)
        self._sim_pipette_forget(slot)

    async def pick_up_tips(self, slot: str, wells: list[str] | None = None) -> None:
        """Press on tips from a rack; refused while tips are attached."""
        self._sim_pipette_check_pick(slot, wells)
        await self._sim_pipette_pick(self._sim_pipette_begin(), slot, wells)

    async def drop_tips(self, slot: str | None = None, wells: list[str] | None = None) -> None:
        """Eject the tips into the waste or back into a rack; nothing happens without tips."""
        self._sim_pipette_check_drop(slot, wells)
        await self._sim_pipette_drop(self._sim_pipette_begin(), slot, wells)

    async def aspirate(
        self,
        slot: str,
        wells: list[str],
        volume_ul: float,
        flow_rate_ul_s: float | None = None,
        height_from_bottom_mm: float | None = None,
    ) -> None:
        """Draw ``volume_ul`` into each tip."""
        self._sim_pipette_check_stroke("aspirate", slot, wells, volume_ul)
        run = self._sim_pipette_begin()
        await self._sim_pipette_plunge(
            run, slot, wells, volume_ul, self._sim_pipette_flow(flow_rate_ul_s), aspirate=True
        )

    async def dispense(
        self,
        slot: str,
        wells: list[str],
        volume_ul: float,
        flow_rate_ul_s: float | None = None,
        height_from_bottom_mm: float | None = None,
        blow_out: bool = False,
    ) -> None:
        """Deliver ``volume_ul`` from each tip; with ``blow_out``, empty the tips completely."""
        self._sim_pipette_check_stroke("dispense", slot, wells, volume_ul)
        run = self._sim_pipette_begin()
        await self._sim_pipette_plunge(
            run, slot, wells, volume_ul, self._sim_pipette_flow(flow_rate_ul_s), aspirate=False
        )
        if blow_out:
            await self._sim_pipette_blow_out(run, slot, wells)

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
        """Move ``volume_ul`` into each destination well; cancelling finishes the transfer under way."""
        sets, strokes, picks = self._sim_pipette_plan_transfer(
            source_slot, source_wells, dest_slot, dest_wells, volume_ul, new_tip
        )
        run = self._sim_pipette_begin()
        flow = self._sim_pipette_flow(None)
        total = sum(len(chunk) for chunk in sets)
        result = TransferResult(transfer_count=0, tips_used_count=0)

        async def one_set(index: int, chunk: list[tuple[str, str]]) -> None:
            if new_tip == "always" or (new_tip == "once" and index == 0):
                slot, positions = picks[index]
                result["tips_used_count"] += await self._sim_pipette_pick(run, slot, positions)
            sources, dests = [s for s, _ in chunk], [d for _, d in chunk]
            for _ in range(strokes):
                await self._sim_pipette_plunge(
                    run, source_slot, sources, volume_ul / strokes, flow, aspirate=True
                )
                await self._sim_pipette_plunge(
                    run, dest_slot, dests, volume_ul / strokes, flow, aspirate=False
                )
            for _ in range(mix_after_count):
                room = self._sim_pipette_stroke_max(self.sim_pipette_tip_ul) - max(self.sim_pipette_tips)
                mix_ul = min(volume_ul, room)
                await self._sim_pipette_plunge(run, dest_slot, dests, mix_ul, flow, aspirate=True)
                await self._sim_pipette_plunge(run, dest_slot, dests, mix_ul, flow, aspirate=False)
            if new_tip == "always":
                await self._sim_pipette_drop(run, None, None)
            result["transfer_count"] += len(chunk)

        for index, chunk in enumerate(sets):
            task = asyncio.ensure_future(one_set(index, chunk))
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # Stop between two transfers: finish this one (unless the head is halted meanwhile).
                with contextlib.suppress(LabmuxError):
                    await task
                raise
            except CommandStoppedError as stopped:
                raise CommandStoppedError(
                    f"the transfer was stopped after {result['transfer_count']} of {total} well(s): "
                    f"{stopped.message}",
                    hint=stopped.hint,
                ) from None
            report_progress(result["transfer_count"] / total, f"{result['transfer_count']} transferred")
        if new_tip == "once":
            await self._sim_pipette_drop(run, None, None)
        return result

    async def stop_pipetting(self) -> None:
        """Halt the head where it is; liquid in the tips stays there."""
        self._sim_pipette_halt()

    async def deck_slots(self) -> list[str]:
        """Names of all deck slots."""
        return self._sim_pipette_slots()

    async def deck(self) -> list[DeckEntry]:
        """The declared labware, in slot order."""
        return [
            DeckEntry(
                slot=slot,
                labware_type=self.sim_pipette_deck[slot][0],
                labware_id=self.sim_pipette_deck[slot][1],
            )
            for slot in self._sim_pipette_slots()
            if slot in self.sim_pipette_deck
        ]

    async def tips_attached(self) -> bool:
        """Whether tips are on the head."""
        return bool(self.sim_pipette_tips)

    async def labware_types(self) -> list[str]:
        """The labware types load_labware accepts."""
        return sorted(self.sim_pipette_labware)

    async def pipette_channel_count(self) -> int:
        """Channels of the mounted pipette."""
        return self._sim_pipette_channels()
