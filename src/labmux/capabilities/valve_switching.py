"""Valve switching."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

from labmux.capability import Capability, command, prop
from labmux.model import Risk

__all__ = ["ValveSwitching"]


class ValveSwitching(Capability):
    """Select the position of a rotary, selector or solenoid valve.

    A valve has a fixed set of named positions (``valve_positions``), and
    ``set_valve_position`` turns it to one of them.  What a position connects
    is plumbing that labmux cannot see: the names, and the operator's notes on
    the device, are all there is to go by.  Whatever is flowing is redirected
    the moment the valve moves, and a rotary valve passes over the ports in
    between on its way - stop the pumps first where that matters.

    Driver authors: narrow ``position`` with ``allowed`` to the names in
    ``valve_positions``, and choose names that say where the flow goes
    ("waste", "column_1", "bottle_to_syringe") rather than port numbers.
    Report ``valve_position`` as null when the instrument does not know it -
    never guess.  ``stop()`` halts a rotor that is turning (``valve_position``
    then reads null until the valve is set again) and otherwise leaves the valve
    where it is, unless the site has configured a safe position to return to.
    """

    capability_id = "valve_switching"

    @command(risk=Risk.MODERATE, idempotent=True)
    async def set_valve_position(
        self,
        position: Annotated[
            str,
            Field(
                min_length=1,
                max_length=64,
                description="Position to switch to, exactly as named in valve_positions.",
            ),
        ],
    ) -> None:
        """Turn the valve to the named position, which redirects whatever flows through it.

        Returns when the valve has arrived. A rotary valve passes over the ports
        in between on its way, so stop the flow first where that matters. Asking
        for the position it is already in changes nothing. Refused for a name
        that valve_positions does not list.
        """

    @prop
    async def valve_position(self) -> str | None:
        """The position the valve is in, or null when it is unknown (for example after a fault)."""

    @prop
    async def valve_positions(self) -> list[str]:
        """Every position the valve can take, as accepted by set_valve_position."""
