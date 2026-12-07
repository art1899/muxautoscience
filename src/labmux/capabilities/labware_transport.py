"""Moving labware between locations."""

from __future__ import annotations

from typing import Annotated

from labmux.capabilities.types import Name
from labmux.capability import Capability, Q, command, prop
from labmux.model import Risk

__all__ = ["LabwareTransport"]

_PATH_CLEAR = "Nothing and nobody is in the path of the arm"


class LabwareTransport(Capability):
    """Move labware between locations with a robot arm, plate mover, stacker or storage carousel.

    A location is a place the device has been taught to reach - a nest, a
    hotel shelf, a stack, the tray of a reader - and ``locations`` lists
    their names.  ``move_labware`` is the whole transfer: pick up at the
    source, carry, set down at the destination.  ``pick_up_labware`` and
    ``place_labware`` are its two halves, on devices that can hold labware in
    between.

    The device does not know what the instruments around it are doing:
    before a transfer, make sure the one at each end is ready to hand over -
    door or tray open, clamp released, nothing shaking or spinning.  A
    transfer that is stopped or fails half-way leaves the labware where it
    was at that moment: at the source, in the gripper (``holding_labware``)
    or already set down.  Unless it is clear which, have a person look before
    anything else moves.

    Driver authors: narrow ``source`` and ``destination`` with ``allowed`` to
    the names in ``locations``, and name each location after what stands
    there ("reader_tray", "hotel_1_shelf_5").  Narrow ``labware_type`` to the
    kinds the gripper has been taught and list them in ``gripper_labware_types``, or
    drop it (``unsupported_params``).  Where nest sensors can tell, publish
    ``occupied_locations``, so that a caller can see where labware stands
    before it asks for a move.
    Refuse - in ``precheck`` - a pick while the gripper holds something, a
    place while it holds nothing and, where sensors can tell, an empty source
    or an occupied destination.  Report a grip that closed on nothing or
    labware lost on the way as a ``DeviceError``, and a move cut short by
    ``stop_transport`` or a stop of the device as a ``CommandStoppedError`` -
    never as a finished move.  ``stop()`` halts motion at
    once and must not open the gripper.  Raise the risk of the motion
    commands to HIGH (``risks``) for an arm that can reach people.
    """

    capability_id = "labware_transport"

    @command(
        risk=Risk.MODERATE,
        long_running=True,
        checks=("The source holds the labware and the destination is free", _PATH_CLEAR),
    )
    async def move_labware(
        self,
        source: Annotated[
            Name, Q(description="Location to pick the labware up from, as named in locations.")
        ],
        destination: Annotated[
            Name, Q(description="Location to set the labware down at, as named in locations.")
        ],
        labware_type: Annotated[
            Name | None,
            Q(
                description="Kind of labware to move, by the name the device knows it under; it sets how the gripper grips. Omit for the instrument's default."
            ),
        ] = None,
    ) -> None:
        """Pick the labware up at source, carry it to destination, set it down there and let go.

        Returns when the labware stands at the destination and the arm has drawn
        back from it. Cancelling halts the arm at once, wherever it is; the
        gripper does not open, so the labware may then still be in it (read
        holding_labware). Refused for a name that is not in locations, while
        the gripper already holds something and, where the device can tell,
        when the source is empty or the destination occupied.
        """

    @command(
        risk=Risk.MODERATE,
        long_running=True,
        optional=True,
        checks=("The source holds the labware and the gripper is empty", _PATH_CLEAR),
    )
    async def pick_up_labware(
        self,
        source: Annotated[
            Name, Q(description="Location to pick the labware up from, as named in locations.")
        ],
        labware_type: Annotated[
            Name | None,
            Q(
                description="Kind of labware to pick up, by the name the device knows it under; it sets how the gripper grips. Omit for the instrument's default."
            ),
        ] = None,
    ) -> None:
        """Grip the labware at source and lift it out. The device then holds it until place_labware.

        Returns when the gripper has the labware and the arm has drawn back from
        the location. Cancelling halts the arm at once; read holding_labware to
        see whether it had already gripped. Refused for a name that is not in
        locations, while the gripper already holds something and, where the
        device can tell, when the source is empty.
        """

    @command(
        risk=Risk.MODERATE,
        long_running=True,
        optional=True,
        checks=("The destination is free", _PATH_CLEAR),
    )
    async def place_labware(
        self,
        destination: Annotated[
            Name, Q(description="Location to set the labware down at, as named in locations.")
        ],
    ) -> None:
        """Set the labware in the gripper down at destination and let go of it.

        Returns when the labware stands at the destination and the arm has drawn
        back from it. Cancelling halts the arm at once; read holding_labware to
        see whether it had already let go. Refused for a name that is not in
        locations, while the gripper holds nothing and, where the device can
        tell, when the destination is occupied.
        """

    @command(risk=Risk.MODERATE, long_running=True, optional=True, checks=(_PATH_CLEAR,))
    async def move_to_safe_position(self) -> None:
        """Move the arm to its safe position: drawn back, clear of the instruments around it.

        The gripper does not open, so labware in it stays held. Returns when the
        arm has arrived; cancelling halts it at once. Use it to clear the way
        before a door or tray nearby moves, and to recover after a stop.
        """

    @command(risk=Risk.LOW, stop=True)
    async def stop_transport(self) -> None:
        """Halt all motion at once. A transfer under way is abandoned and its command fails; the gripper does not open, so labware in it stays held."""

    @prop
    async def locations(self) -> list[str]:
        """Names of all locations this device can reach, as the commands accept them."""

    @prop
    async def holding_labware(self) -> bool:
        """Whether the gripper holds labware: sensed where the device can, otherwise what its last pick or place left."""

    @prop(optional=True)
    async def occupied_locations(self) -> list[str] | None:
        """The locations whose sensor sees labware there, as named in locations; null where the device has no sensors to tell."""

    @prop(optional=True)
    async def gripper_labware_types(self) -> list[str]:
        """Kinds of labware the gripper has been taught, by the names labware_type accepts."""
