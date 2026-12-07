"""Doors, lids, drawers and trays."""

from __future__ import annotations

from typing import Literal

from labmux.capability import Capability, command, prop
from labmux.model import Risk

__all__ = ["DoorControl"]


class DoorControl(Capability):
    """Open and close a door, lid, drawer, tray or cover, and lock it where it has a lock.

    The door is whatever gives access to the inside of the instrument: the
    lid of a centrifuge or a thermal cycler, the door of an incubator, the
    tray of a plate reader.  For a tray or drawer, open means out, where
    labware can be put on it, and closed means in.  ``door_state`` says where
    the door is.  A motorised door has ``open_door`` and ``close_door``, which
    move it and return when it has arrived; a door whose lock can be commanded
    has ``lock_door`` and ``unlock_door``.  A door that people move by hand
    has only the commands of its lock, or none at all: then ``door_state`` is
    all there is, and a person opens and closes it.

    Instruments guard their doors: a door does not open while it is locked,
    and it is neither opened nor unlocked while the process behind it runs -
    a turning rotor, a measurement, a thermal profile.  Wait for that to end,
    or stop it, first.  Closing has no such guard: a door closes on whatever
    is in its way, so draw grippers and pipetting heads back first.

    Driver authors: implement the commands the hardware has - motion, lock,
    both or neither.  On an instrument with several capabilities the door
    cannot see the process behind it: the instrument's own ``precheck`` is the
    place for that interlock.  Refuse - in ``precheck`` - to open or unlock while the
    process behind the door runs, to open a locked door, and to lock a door
    that is not closed.  Raise the risk of ``open_door`` and ``unlock_door``
    (``risks``) where opening exposes people to a hazard: heat, moving parts,
    laser light, a contained atmosphere.  Report ``door_state`` as sensed
    where the instrument senses it; a driver that only remembers its own
    commands reports 'unknown' until it has moved the door, and again after a
    fault; a door stopped part-way is 'unknown' as well.  'locked' is for a lock that holds against ``open_door``: a latch
    that opening releases by itself is 'closed'.  ``stop()`` halts a moving
    door where the instrument can; it must never open or unlock one.
    """

    capability_id = "door_control"

    @command(risk=Risk.LOW, idempotent=True, optional=True)
    async def open_door(self) -> None:
        """Open the door, lid or cover fully; a tray or drawer moves out to where it can be loaded.

        Returns when it is open; on a door that is already open nothing moves.
        Cancelling halts the door where it is (door_state then reads 'unknown').
        Refused while the door is locked and while the process behind it is
        running.
        """

    @command(risk=Risk.LOW, idempotent=True, optional=True)
    async def close_door(self) -> None:
        """Close the door, lid or cover fully; a tray or drawer moves in, with whatever is on it.

        Returns when it is closed; on a door that is already closed nothing
        moves. Cancelling halts the door where it is (door_state then reads
        'unknown'). Closing does not lock. The door closes on whatever is in its way,
        so anything that reaches in - a gripper, a pipetting head - has to be
        out first.
        """

    @command(risk=Risk.LOW, idempotent=True, optional=True)
    async def lock_door(self) -> None:
        """Lock the closed door, so that it cannot be opened by hand or by open_door until unlock_door.

        Returns when the lock has engaged; on a locked door nothing changes.
        Refused while the door is open, moving or in an unknown position.
        """

    @command(risk=Risk.LOW, idempotent=True, optional=True)
    async def unlock_door(self) -> None:
        """Release the lock. The door stays closed until it is opened, by open_door or by hand.

        Returns when the lock has released; on a door that is not locked nothing
        changes. Refused while the process behind the door is running.
        """

    @prop
    async def door_state(self) -> Literal["open", "closed", "locked", "moving", "unknown"]:
        """Where the door is: 'open', 'closed' (shut but not locked), 'locked' (shut and locked), 'moving', or 'unknown' when the instrument cannot tell."""
