"""Simulated plate mover: a gripper arm that knows which nests hold labware.

A transfer is a sequence of timed phases - travel to the location, reach in
and close (or open) the gripper, draw back - and the model changes only at
phase boundaries: the labware leaves the source when the gripper closes on it
and arrives at the destination when the gripper lets go.  A transfer that is
halted part-way therefore leaves the labware exactly where the last completed
phase put it, which is what ``holding_labware`` and ``sim_transport_occupied``
then say (``occupied_locations`` shows the latter where the nests have sensors).

The phases of a command are laid out on the simulated clock when it starts,
and each wait aims at the point where its phase ends.  A timer that fires a
little late in real time is very late in simulated time when ``time_scale`` is
large; aimed at points on the clock, late timers do not add up, and a
transfer takes its nominal time at any ``time_scale``, give or take one timer.

A stop that arrives from elsewhere (``stop_transport``, the lab's emergency
stop) increments ``sim_transport_run``.  The command that was moving waits in
short stretches, notices within a fraction of a simulated second, and raises
:class:`~labmux.errors.CommandStoppedError` - saying what the arm was doing
and whether the gripper holds the labware - instead of carrying on or
claiming a finished move.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from labmux.capabilities.labware_transport import LabwareTransport
from labmux.errors import CommandStoppedError, DeviceError, InterlockError, InvalidParametersError
from labmux.jobs import report_progress
from labmux.sim.limits import driver_limit

if TYPE_CHECKING:
    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimLabwareTransport"]

_LOCATIONS = [
    "hotel_1_shelf_1",
    "hotel_1_shelf_2",
    "hotel_1_shelf_3",
    "hotel_1_shelf_4",
    "reader_tray",
    "sealer_stage",
    "peeler_stage",
    "shaker_nest",
]
_OCCUPIED = ["hotel_1_shelf_1", "hotel_1_shelf_2"]
_LABWARE_TYPES = ["plate_96", "plate_384", "deep_well_96", "plate_96_lidded"]
#: The parameters that name a location, per command.
_LOCATION_PARAMS = (
    ("move_labware", "source"),
    ("move_labware", "destination"),
    ("pick_up_labware", "source"),
    ("place_labware", "destination"),
)
#: A moving command looks this often (simulated seconds) whether something else halted the arm.
_POLL_S = 0.25


def _allowed(device: object, command: str, param: str) -> list[str]:
    """The names the device's class allows for one parameter of a command (empty if not narrowed).

    A driver narrows ``source``, ``destination`` and ``labware_type`` with
    ``limits`` to the names its arm has been taught, and a generic twin
    inherits that.  Where no option says otherwise the simulated arm knows
    those names, so that the twin does not refuse every name its own interface
    accepts.
    """
    allowed = driver_limit(device, command, param).get("allowed")
    if not isinstance(allowed, list | tuple):
        return []
    return [value for value in allowed if isinstance(value, str)]  # None stands for "left out"


class SimLabwareTransport(LabwareTransport):
    """Simulated plate-moving arm with a gripper, with or without plate sensors at its nests.

    Every move of the arm between two points takes ``transport_travel_s``;
    reaching into a location, closing or opening the gripper and drawing back
    takes ``transport_grip_s``.  ``move_labware`` is a pick and a place in one
    (about 10 s with the defaults), ``move_to_safe_position`` one travel.  It
    refuses a pick while the gripper holds something, a place while it holds
    nothing, and a location or labware type it has not been taught.  With
    nest sensors (``sim_transport_sensors``) it also refuses an empty source
    and an occupied destination (other than the source itself: re-seating a
    plate in its nest is a move); without them it cannot tell, attempts the
    move and takes it that the labware was there.  ``stop_transport`` and
    ``stop()`` halt the arm at once and never open the gripper; the arm is
    then somewhere between points (``sim_transport_arm`` None) until it next
    moves, and the command that was moving it raises ``CommandStoppedError``.
    A grip that closes on
    nothing (``sim_transport_grip_fails``) fails the command and leaves the
    labware at the source.  Labware that leaves the gripper on the way (set
    ``sim_transport_holding`` to False while the arm carries it) is noticed by
    the gripper's sensor within a fraction of a second: the arm halts, the
    command fails and nothing is claimed as delivered.

    Without options the arm has the eight locations and four labware types
    listed below, sensors at every nest and plates on two hotel shelves.  In
    a generic twin of a driver that narrows ``source`` and ``destination``
    (``limits``), the locations are the names the driver allows; nothing is
    known of what stands there, so that arm has no sensors.

    Simulation state:
        sim_transport_occupied: set of the locations that hold labware (as far as the model knows).
        sim_transport_sensors: whether the nests have plate sensors, so that an empty source and
            an occupied destination are refused.
        sim_transport_holding: whether the gripper holds labware.
        sim_transport_arm: where the arm is - a location, 'safe', or None between points.
        sim_transport_moving: whether a command is moving the arm.
        sim_transport_grip_fails: when True, every grip closes on nothing (fault injection).
        sim_transport_run: incremented by every command that moves and every halt.

    Options:
        transport_locations (the names the class's limits allow, else 8 names - hotel shelves and
            instrument nests): taught locations.
        transport_occupied (hotel_1_shelf_1 and _2 where the arm has them): locations holding
            labware at start.  Where it is neither given nor has a default, the arm has no sensors.
        transport_labware_types (what the class's limits allow, else plate_96, plate_384,
            deep_well_96, plate_96_lidded): taught kinds.
        transport_travel_s (3.0): one travel of the arm.
        transport_grip_s (1.5): reaching in, gripping or releasing, and drawing back.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel

    def sim_init(self) -> None:
        locations = self._sim_transport_locations()
        occupied = getattr(self.options, "transport_occupied", None)
        if occupied is None:
            occupied = [name for name in _OCCUPIED if name in locations]
            self.sim_transport_sensors = bool(occupied)
        else:
            self.sim_transport_sensors = True
        self.sim_transport_occupied: set[str] = set(occupied)
        self.sim_transport_holding = False
        self.sim_transport_arm: str | None = "safe"
        self.sim_transport_moving = False
        self.sim_transport_grip_fails = False
        self.sim_transport_run = 0

    async def sim_stop(self) -> None:
        self._sim_transport_halt()

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        self._sim_transport_check(command, params)

    # -- the model -------------------------------------------------------------

    def _sim_transport_locations(self) -> list[str]:
        configured = getattr(self.options, "transport_locations", None)
        if configured is not None:
            return [str(name) for name in configured]
        narrowed: list[str] = []
        for command, param in _LOCATION_PARAMS:
            narrowed.extend(name for name in _allowed(self, command, param) if name not in narrowed)
        return narrowed or list(_LOCATIONS)

    def _sim_transport_types(self) -> list[str]:
        configured = getattr(self.options, "transport_labware_types", None)
        if configured is not None:
            return [str(name) for name in configured]
        narrowed: list[str] = []
        for command in ("move_labware", "pick_up_labware"):
            narrowed.extend(name for name in _allowed(self, command, "labware_type") if name not in narrowed)
        return narrowed or list(_LABWARE_TYPES)

    def _sim_transport_halt(self) -> None:
        """Halt the arm where it is; the gripper stays as it is."""
        if self.sim_transport_moving:
            self.sim_transport_moving = False
            self.sim_transport_arm = None
            self.sim_transport_run += 1

    def _sim_transport_check(self, command: str, params: Mapping[str, Any]) -> None:
        """Raise if ``command`` with ``params`` may not run in the present state; changes nothing."""
        if command not in ("move_labware", "pick_up_labware", "place_labware"):
            return
        source = params.get("source")
        destination = params.get("destination")
        labware_type = params.get("labware_type")
        locations = self._sim_transport_locations()
        for name in (source, destination):
            if name is not None and name not in locations:
                raise InvalidParametersError(
                    f"{name!r} is not a location this arm has been taught",
                    hint=f"Use one of the names in the locations property: {', '.join(locations)}.",
                )
        types = self._sim_transport_types()
        if labware_type is not None and labware_type not in types:
            raise InvalidParametersError(
                f"the gripper has not been taught labware type {labware_type!r}",
                hint=f"Use one of {', '.join(types)}, or leave labware_type out for the default.",
            )
        if command != "place_labware" and self.sim_transport_holding:
            raise InterlockError(
                "the gripper already holds labware",
                hint="Set it down first with place_labware at a free location.",
            )
        if command == "place_labware" and not self.sim_transport_holding:
            raise InterlockError(
                "the gripper holds nothing to place",
                hint="Pick labware up first (pick_up_labware), or use move_labware for a whole transfer.",
            )
        if not self.sim_transport_sensors:
            return  # the arm cannot tell what stands at its locations
        if source is not None and source not in self.sim_transport_occupied:
            raise InterlockError(
                f"the sensor at {source!r} sees no labware there",
                hint="Read occupied_locations to see which locations hold labware; a person may have "
                "moved it.",
            )
        # Setting the labware back down where it was picked up (to re-seat it) is allowed.
        if destination is not None and destination != source and destination in self.sim_transport_occupied:
            raise InterlockError(
                f"the sensor at {destination!r} sees labware already there",
                hint="Choose a location that occupied_locations does not list, or clear this one first.",
            )

    def _sim_transport_check_run(self, run: int, doing: str) -> None:
        if self.sim_transport_run != run:
            holds = "holds" if self.sim_transport_holding else "does not hold"
            raise CommandStoppedError(
                f"the transfer was stopped while {doing}; the gripper {holds} labware",
                hint="Read holding_labware to see whether the gripper holds the labware, have a person "
                "check where it is, then call move_to_safe_position before moving anything else.",
            )

    def _sim_transport_check_grip(self, carrying: bool) -> None:
        if carrying and not self.sim_transport_holding:
            raise DeviceError(
                "the gripper no longer holds the labware: it was lost on the way",
                hint="Have a person find the labware and clear the arm's path, then call "
                "move_to_safe_position. Nothing was set down at the destination.",
            )

    async def _sim_transport_motion(self, pick: str | None, place: str | None) -> None:
        """Carry out one command's motion: a pick, a place, both, or (with neither) the way to safe."""
        travel = float(getattr(self.options, "transport_travel_s", 3.0))
        grip = float(getattr(self.options, "transport_grip_s", 1.5))
        # The phases, laid out before anything moves: (seconds, where the arm is, what it is doing,
        # what the gripper has done when the phase ends).
        phases: list[tuple[float, str | None, str, str]] = []
        at = self.sim_transport_arm
        for location, verb, effect in ((pick, "picking up", "grip"), (place, "placing", "release")):
            if location is None:
                continue
            if at != location:
                phases.append((travel, None, f"moving to {location}", ""))
            phases.append((grip / 2, location, f"{verb} at {location}", effect))
            phases.append((grip / 2, location, f"drawing back from {location}", ""))
            at = location
        if pick is None and place is None:
            phases.append((travel, None, "moving to the safe position", ""))
        total = sum(phase[0] for phase in phases) or 1.0

        self.sim_transport_run += 1
        run = self.sim_transport_run
        self.sim_transport_moving = True
        carrying = self.sim_transport_holding  # whether the gripper should be holding labware
        started = self.clock.now()
        due = started
        try:
            for seconds, arm, doing, effect in phases:
                self._sim_transport_check_run(run, doing)
                report_progress((due - started) / total, doing)
                self.sim_transport_arm = arm
                due += seconds
                # Until a point on the simulated clock, in short stretches: late timers do not
                # add up, and a halt from elsewhere ends the command promptly.
                self._sim_transport_check_grip(carrying)
                while (left := due - self.clock.now()) > 0:
                    await self.clock.sleep(min(left, _POLL_S))
                    self._sim_transport_check_run(run, doing)
                    self._sim_transport_check_grip(carrying)
                if effect == "grip":
                    if self.sim_transport_grip_fails:
                        self.sim_transport_moving = False  # the arm stops at the source, by itself
                        raise DeviceError(
                            f"the gripper closed on nothing at {arm!r}",
                            hint="The labware may sit askew or be of another type. Have a person look, "
                            "then call move_to_safe_position.",
                        )
                    self.sim_transport_occupied.discard(str(arm))
                    self.sim_transport_holding = True
                    carrying = True
                elif effect == "release":
                    self.sim_transport_holding = False
                    self.sim_transport_occupied.add(str(arm))
                    carrying = False
        except BaseException:
            # Cancelled, or failed: the arm halts where it is, unless a newer command has it.
            if self.sim_transport_run == run:
                self._sim_transport_halt()
            raise
        if pick is None and place is None:
            self.sim_transport_arm = "safe"
        self.sim_transport_moving = False
        report_progress(1.0, "done")

    # -- commands and properties ----------------------------------------------

    async def move_labware(self, source: str, destination: str, labware_type: str | None = None) -> None:
        """Pick the labware up at source and set it down at destination."""
        self._sim_transport_check(
            "move_labware", {"source": source, "destination": destination, "labware_type": labware_type}
        )
        await self._sim_transport_motion(source, destination)

    async def pick_up_labware(self, source: str, labware_type: str | None = None) -> None:
        """Grip the labware at source and lift it out."""
        self._sim_transport_check("pick_up_labware", {"source": source, "labware_type": labware_type})
        await self._sim_transport_motion(source, None)

    async def place_labware(self, destination: str) -> None:
        """Set the labware in the gripper down at destination."""
        self._sim_transport_check("place_labware", {"destination": destination})
        await self._sim_transport_motion(None, destination)

    async def move_to_safe_position(self) -> None:
        """Draw the arm back to its safe position; the gripper stays as it is."""
        if self.sim_transport_arm == "safe":
            return
        await self._sim_transport_motion(None, None)

    async def stop_transport(self) -> None:
        """Halt the arm at once; the gripper does not open."""
        self._sim_transport_halt()

    async def locations(self) -> list[str]:
        """The taught locations."""
        return self._sim_transport_locations()

    async def holding_labware(self) -> bool:
        """Whether the gripper holds labware."""
        return self.sim_transport_holding

    async def occupied_locations(self) -> list[str] | None:
        """The taught locations whose sensor sees labware; None without sensors."""
        if not self.sim_transport_sensors:
            return None
        return [name for name in self._sim_transport_locations() if name in self.sim_transport_occupied]

    async def gripper_labware_types(self) -> list[str]:
        """The kinds of labware the gripper has been taught."""
        return self._sim_transport_types()
