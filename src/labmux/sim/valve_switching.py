"""Simulated rotary selector valve.

The rotor turns from port to port at a fixed time per port, the shorter way
round, so a move takes longer the further apart the two positions are.  The
model is closed form: ``sim_valve_position`` is where the valve is or is
heading, ``sim_valve_arrive_at`` when it gets there; until then the position
reads as unknown (null), because the rotor is between ports.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from labmux.capabilities.valve_switching import ValveSwitching
from labmux.errors import CommandStoppedError, ConfigurationError, InvalidParametersError
from labmux.sim.limits import driver_limit

if TYPE_CHECKING:
    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimValveSwitching"]

_DEFAULT_POSITIONS = ("waste", "sample", "reagent_a", "reagent_b", "buffer", "column")
#: The rotor counts as arrived this close to its arrival time: sums of floating-point seconds do not
#: always land on it exactly.
_ARRIVAL_S = 1e-9


class SimValveSwitching(ValveSwitching):
    """Simulated six-port rotary selector valve.

    A move takes ``valve_port_s`` per port passed, the shorter way round, plus
    ``valve_settle_s`` to seat the rotor; asking for the position the valve is
    already in returns at once.  While the rotor turns, ``valve_position`` is
    null.  The valve starts at the first position, as a valve that homes at
    power-up does.  From an unknown position (``sim_valve_position`` None, for
    example after an interrupted move) the valve homes first, which takes a
    full turn.  An interrupted move leaves the position unknown: a stepper
    stopped between ports is nowhere in particular.  ``stop()`` leaves the
    valve where it is - it halts a turning rotor, which ends the move that
    was waiting for it with ``CommandStoppedError`` and leaves the position
    unknown - unless
    ``valve_safe_position`` is set: then it sends
    the valve there and returns at once, as a stop must - ``valve_position``
    is null until the rotor has arrived.  A safe position the valve does not
    have is a configuration error when the device is created, not a surprise
    at the first emergency stop.

    Simulation state:
        sim_valve_position: the position the valve is in or heading for; None when unknown.
        sim_valve_arrive_at: simulated time the rotor arrives there (s).

    Options:
        valve_positions (waste, sample, reagent_a, reagent_b, buffer, column): position names, in
            port order round the valve.  Without the option, the names the device's ``limits``
            allow for ``set_valve_position``, so that a generic twin has its driver's positions.
        valve_port_s (0.15): time to pass one port.
        valve_settle_s (0.1): time to seat the rotor after a move.
        valve_safe_position (None): where ``stop()`` turns the valve; None leaves it where it is.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel

    def sim_init(self) -> None:
        positions = self._sim_valve_names()
        safe = getattr(self.options, "valve_safe_position", None)
        if safe is not None and str(safe) not in positions:
            raise ConfigurationError(
                f"valve_safe_position {safe!r} is not a position of the valve",
                hint=f"Choose one of: {', '.join(positions)}; or leave it out to keep the valve where "
                "it is on a stop.",
            )
        self.sim_valve_position: str | None = positions[0]
        self.sim_valve_arrive_at = self.clock.now()

    async def sim_stop(self) -> None:
        safe = getattr(self.options, "valve_safe_position", None)
        if safe is not None:
            self._sim_valve_turn(str(safe))
        elif not self._sim_valve_arrived():
            # A stop halts a turning rotor between ports, where it is nowhere in particular; a
            # rotor at rest stays where it is.
            self.sim_valve_position = None
            self.sim_valve_arrive_at = self.clock.now()

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command == "set_valve_position":
            self._sim_valve_check_name(str(params.get("position")))

    def _sim_valve_names(self) -> list[str]:
        names = getattr(self.options, "valve_positions", None)
        if names is None:
            names = driver_limit(self, "set_valve_position", "position").get("allowed")
        if isinstance(names, str) or not isinstance(names, list | tuple) or not names:
            names = _DEFAULT_POSITIONS
        return [str(name) for name in names]

    def _sim_valve_check_name(self, position: str) -> None:
        positions = self._sim_valve_names()
        if position not in positions:
            raise InvalidParametersError(
                f"the valve has no position {position!r}",
                hint=f"Choose one of: {', '.join(positions)} (see valve_positions).",
            )

    def _sim_valve_arrived(self) -> bool:
        return self.clock.now() >= self.sim_valve_arrive_at - _ARRIVAL_S

    def _sim_valve_travel_s(self, start: str | None, target: str) -> float:
        positions = self._sim_valve_names()
        port_s = float(getattr(self.options, "valve_port_s", 0.15))
        settle_s = float(getattr(self.options, "valve_settle_s", 0.1))
        if start is None or start not in positions:
            return len(positions) * port_s + settle_s  # homing: one full turn
        steps = abs(positions.index(target) - positions.index(start))
        return min(steps, len(positions) - steps) * port_s + settle_s

    def _sim_valve_turn(self, position: str) -> None:
        """Send the rotor to ``position``, unless it is there or on its way; it arrives at ``sim_valve_arrive_at``."""
        if self.sim_valve_position == position:
            return
        start = self.sim_valve_position if self._sim_valve_arrived() else None
        self.sim_valve_arrive_at = self.clock.now() + self._sim_valve_travel_s(start, position)
        self.sim_valve_position = position

    async def set_valve_position(self, position: str) -> None:
        """Turn to ``position``; return when the rotor has arrived."""
        self._sim_valve_check_name(position)
        self._sim_valve_turn(position)
        try:
            # A loop: a timer can fire a hair early, and "returns when the valve has arrived" is a promise.
            while self.sim_valve_position == position and not self._sim_valve_arrived():
                await self.clock.sleep(max(self.sim_valve_arrive_at - self.clock.now(), 1e-6))
        except asyncio.CancelledError:
            if self.sim_valve_position == position and not self._sim_valve_arrived():
                self.sim_valve_position = None  # stopped between ports
                self.sim_valve_arrive_at = self.clock.now()
            raise
        if self.sim_valve_position is None:
            raise CommandStoppedError(
                f"the valve was stopped between ports before it reached {position!r}; its position is unknown",
                hint="Something stopped the valve (a lab stop). Set the position again if it is still "
                "wanted; the valve homes first.",
            )
        if self.sim_valve_position != position:
            raise CommandStoppedError(
                f"the move to {position!r} was stopped: the valve was sent to {self.sim_valve_position!r} "
                "before it got there",
                hint="Something else moved the valve meanwhile (a stop that returns it to its safe "
                "position). Read valve_position and set it again if that is still wanted.",
            )

    async def valve_position(self) -> str | None:
        """The position the rotor is seated in; null while it turns or when unknown."""
        return self.sim_valve_position if self._sim_valve_arrived() else None

    async def valve_positions(self) -> list[str]:
        """Every position, in port order round the valve."""
        return self._sim_valve_names()
