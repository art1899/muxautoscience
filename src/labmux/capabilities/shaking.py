"""Shaking of plates and vessels."""

from __future__ import annotations

from typing import Annotated

from labmux.capability import Capability, Q, command, prop
from labmux.model import Escalation, Risk

__all__ = ["Shaking"]


class Shaking(Capability):
    """Shake labware on a nest or platform (orbital, linear or vortex motion).

    Shaking is either timed (``duration_s`` given: the command runs that long
    and stops the shaker at the end) or open-ended (it keeps shaking until
    ``stop_shaking``).  A timed shake that is ended early - by
    ``stop_shaking``, by a stop of the device - never reports success: under a
    lab its job ends as cancelled.

    Driver authors: narrow ``speed_rpm`` to the instrument's range.  If the
    instrument has a plate clamp, implement ``lock_plate`` / ``unlock_plate``
    and refuse - in ``precheck`` - to shake with the clamp open and to open
    the clamp while shaking.  ``labmux.run_for`` implements the timed variant
    in one line.
    """

    capability_id = "shaking"

    @command(
        risk=Risk.LOW,
        long_running=True,
        escalations=[
            Escalation(
                "speed_rpm",
                Risk.MODERATE,
                above=2000,
                reason="spill and labware-ejection hazard (above 2000 rpm)",
            ),
        ],
    )
    async def start_shaking(
        self,
        speed_rpm: Annotated[float, Q(gt=0, le=5000, description="Shaking speed.")],
        duration_s: Annotated[
            float | None,
            Q(
                gt=0,
                le=604_800,
                description="Shake for this long, then stop. Omit to shake until stop_shaking.",
            ),
        ] = None,
    ) -> None:
        """Start shaking at the given speed.

        With duration_s the command lasts that long and stops the shaker when the
        time is up; cancelling it stops the shaker early. Without duration_s it
        returns as soon as the shaker runs, and shaking continues until stop_shaking.
        """

    @command(risk=Risk.LOW, stop=True)
    async def stop_shaking(self) -> None:
        """Stop shaking and bring the platform to rest."""

    @command(risk=Risk.LOW, idempotent=True, optional=True)
    async def lock_plate(self) -> None:
        """Close the plate clamp so that the labware cannot move."""

    @command(risk=Risk.LOW, idempotent=True, optional=True)
    async def unlock_plate(self) -> None:
        """Open the plate clamp so that the labware can be removed. Refused while shaking."""

    @prop
    async def shaking_speed_rpm(self) -> float:
        """Current shaking speed; 0 at rest. The commanded speed where the instrument does not measure it."""

    @prop(optional=True)
    async def plate_locked(self) -> bool:
        """Whether the plate clamp is closed."""
