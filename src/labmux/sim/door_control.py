"""Simulated motorised door with a lock.

The door takes ``door_travel_s`` to move between closed and open; where it is
is computed from the simulated clock whenever it is read, so ``door_state``
says 'moving' exactly while a move is under way.  A move that is halted - the
command cancelled, ``stop()`` - leaves the door between its end positions,
where neither end switch sees it, so the state becomes 'unknown' until the
door is moved again; the command that was moving it waits in short stretches,
notices within a fraction of a simulated second, and raises
:class:`~labmux.errors.CommandStoppedError`.  A stop also halts the bolt of
the lock: a lock or an unlock under way then ends the same way and the lock
is as it was, so that no stop ever ends with a door unlocked that was
locked before.  A door that a person moves by hand is simulated by setting
``sim_door_position``.

The door knows nothing of the instrument it belongs to.  ``sim_door_process``
names a process that runs behind it (a fault injection, or set by a composed
instrument, which can also say in ``sim_door_process_hint`` how that process
is ended); a composed instrument can instead add that interlock in its own
``precheck``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Literal

from labmux.capabilities.door_control import DoorControl
from labmux.errors import CommandStoppedError, InterlockError

if TYPE_CHECKING:
    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimDoorControl"]

DoorState = Literal["open", "closed", "locked", "moving", "unknown"]
#: A command that moves the door looks this often (simulated seconds) whether something halted it.
_POLL_S = 0.25
#: What the refusal to open says while a process runs behind the door, unless the instrument says better.
_PROCESS_HINT = "Wait for the process to finish, or stop it, then try again."


class SimDoorControl(DoorControl):
    """Simulated motorised door, lid or tray with an electric lock.

    ``open_door`` and ``close_door`` take ``door_travel_s`` from end to end (a
    full travel also from an unknown position, as a door driven against its end
    switches does) and return when the door has arrived; on a door already at
    the target nothing moves, and on one already on its way there the command
    waits for that move to end.  ``lock_door`` and ``unlock_door`` take
    ``door_lock_s`` for the bolt to move.  As on most instruments, the lock
    holds against ``open_door``: a locked door is refused, not unlocked on the
    way.  Opening and unlocking are refused while ``sim_door_process`` names a
    running process; locking is refused unless the door is closed.  ``stop()``
    halts a moving door where it is ('unknown' afterwards) and a bolt under
    way (the lock stays as it was); it never opens or unlocks, and the command
    that was moving the door or the bolt then raises ``CommandStoppedError``.
    The door starts closed and unlocked.

    Simulation state:
        sim_door_position: where the door rests: 'open', 'closed' or 'unknown'.
        sim_door_locked: whether the lock is engaged (the bolt holds whatever the end switches say).
        sim_door_moving_to: 'open' or 'closed' while a move is under way, else None.
        sim_door_arrives_at: simulated time at which that move ends (s).
        sim_door_process: what runs behind the door ("the rotor is turning"), or None.
        sim_door_process_hint: what the refusal to open or unlock tells the caller to do
            while ``sim_door_process`` runs; set it with the process to name the command
            that ends it (the default says to wait for the process or stop it).
        sim_door_run: incremented by every move and every stop.
        sim_door_run_at: simulated time of the last change of ``sim_door_run`` (s); a bolt
            whose travel had ended by then has engaged or released, whatever came after.
        sim_door_state(): the door state now, as ``door_state`` reads it; changes nothing,
            for a neighbour's ``precheck``.

    Options:
        door_travel_s (3.0): time for a full open or close.
        door_lock_s (0.5): time for the lock to engage or release.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel

    def sim_init(self) -> None:
        self.sim_door_position = "closed"
        self.sim_door_locked = False
        self.sim_door_moving_to: str | None = None
        self.sim_door_arrives_at = 0.0
        self.sim_door_process: str | None = None
        self.sim_door_process_hint: str | None = _PROCESS_HINT
        self.sim_door_run = 0
        self.sim_door_run_at = 0.0

    async def sim_stop(self) -> None:
        self._sim_door_halt()

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        self._sim_door_check(command)

    # -- the model -------------------------------------------------------------

    def sim_door_state(self) -> DoorState:
        """The door state now, as ``door_state`` reads it; changes nothing."""
        position = self.sim_door_position
        if self.sim_door_moving_to is not None:
            if self.clock.now() < self.sim_door_arrives_at:
                return "moving"
            position = self.sim_door_moving_to  # the move has ended
        if self.sim_door_locked and position == "closed":
            return "locked"
        if position == "open":
            return "open"
        if position == "closed":
            return "closed"
        return "unknown"

    def _sim_door_advance(self) -> DoorState:
        """Finish a move whose time is up and return the door state now."""
        if self.sim_door_moving_to is not None and self.clock.now() >= self.sim_door_arrives_at:
            self.sim_door_position = self.sim_door_moving_to
            self.sim_door_moving_to = None
        return self.sim_door_state()

    def _sim_door_halt(self) -> None:
        """Halt the door's drives: a move under way ends between the end positions."""
        self.sim_door_run += 1  # whatever waits for the door or the bolt sees that it was halted
        self.sim_door_run_at = self.clock.now()
        if self._sim_door_advance() == "moving":
            self.sim_door_moving_to = None
            self.sim_door_position = "unknown"

    def _sim_door_check(self, command: str) -> None:
        """Raise if ``command`` may not run in the door's present state; changes nothing."""
        state = self.sim_door_state()
        if command in ("open_door", "unlock_door") and self.sim_door_process is not None:
            raise InterlockError(
                f"the door stays shut while the process behind it runs ({self.sim_door_process})",
                hint=self.sim_door_process_hint or _PROCESS_HINT,
            )
        # The bolt holds whether or not the end switches see the door.
        if command == "open_door" and self.sim_door_locked:
            raise InterlockError(
                "the door is locked",
                hint="Call unlock_door first, then open_door.",
            )
        if command == "lock_door" and state not in ("closed", "locked"):
            raise InterlockError(
                f"only a closed door can be locked; the door is {state}",
                hint="Call close_door (it returns when the door is shut), then lock_door.",
            )

    async def _sim_door_move(self, target: str) -> None:
        moving = self._sim_door_advance() == "moving"
        if not moving and self.sim_door_position == target:
            return  # already there (a locked door is closed): nothing moves
        if moving and self.sim_door_moving_to == target:
            # Already on its way there: this command waits for the same move to end, rather than
            # start it again from the beginning and fail the command that started it.
            run = self.sim_door_run
        else:
            travel = float(getattr(self.options, "door_travel_s", 3.0))
            self.sim_door_run += 1
            self.sim_door_run_at = self.clock.now()
            run = self.sim_door_run
            self.sim_door_moving_to = target
            self.sim_door_arrives_at = self.clock.now() + travel
        try:
            # Until the door's arrival on the simulated clock, in short stretches, so that a
            # halt from elsewhere ends the command promptly.  A hair past the arrival, because
            # a timer may fire a hair early.
            while self.sim_door_run == run and self._sim_door_advance() == "moving":
                left = self.sim_door_arrives_at - self.clock.now()
                await self.clock.sleep(min(left + 0.001, _POLL_S))
        except BaseException:
            if self.sim_door_run == run:
                self._sim_door_halt()
            raise
        state = self._sim_door_advance()
        if state == "moving" or self.sim_door_position != target:
            raise CommandStoppedError(
                f"the door was stopped before it was {target}; door_state now reads {state!r}",
                hint="Something stopped the door while it moved (a stop, or a move the other way). "
                "Have a person look if it is 'unknown', or move it again with open_door or close_door.",
            )

    async def _sim_door_bolt(self, what: str) -> None:
        """Wait for the bolt of the lock to travel; fail if a stop halts it meanwhile."""
        run = self.sim_door_run
        due = self.clock.now() + float(getattr(self.options, "door_lock_s", 0.5))
        while self.sim_door_run == run and (left := due - self.clock.now()) > 0:
            await self.clock.sleep(min(left, _POLL_S))
        # A stop that came after the bolt had arrived (its timer fired late) did not stop it.
        if self.sim_door_run != run and self.sim_door_run_at < due:
            raise CommandStoppedError(
                f"the lock was stopped before it had {what}",
                hint="Something stopped the instrument while the lock moved. The lock is as it was "
                "before: read door_state, then lock or unlock again.",
            )

    # -- commands and properties ----------------------------------------------

    async def open_door(self) -> None:
        """Open the door; refused while it is locked or a process runs behind it."""
        self._sim_door_check("open_door")
        await self._sim_door_move("open")

    async def close_door(self) -> None:
        """Close the door; it closes on whatever is in its way."""
        await self._sim_door_move("closed")

    async def lock_door(self) -> None:
        """Engage the lock of the closed door."""
        self._sim_door_check("lock_door")
        if self.sim_door_locked:
            return
        await self._sim_door_bolt("engaged")
        self._sim_door_check("lock_door")  # a person may have opened it meanwhile
        self.sim_door_locked = True

    async def unlock_door(self) -> None:
        """Release the lock; the door stays closed."""
        self._sim_door_check("unlock_door")
        if not self.sim_door_locked:
            return
        await self._sim_door_bolt("released")
        self._sim_door_check("unlock_door")  # the process behind the door may have started meanwhile
        self.sim_door_locked = False

    async def door_state(self) -> DoorState:
        """Where the door is, as its end switches see it."""
        return self._sim_door_advance()
