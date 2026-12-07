"""Stirring of vessels."""

from __future__ import annotations

from typing import Annotated

from labmux.capability import Capability, Q, command, prop
from labmux.model import Escalation, Risk

__all__ = ["Stirring"]


class Stirring(Capability):
    """Stir the contents of a vessel with a magnetic stir bar or an overhead stirrer.

    Stirring is either timed (``duration_s`` given: the command runs that long
    and stops the stirrer at the end) or open-ended (it keeps stirring until
    ``stop_stirring``).  A magnetic stirrer turns a magnet under the vessel
    and usually cannot tell whether the stir bar follows it: driven too fast
    for the liquid, the bar breaks away and stops stirring while the reported
    speed stays the same.

    The heating of a hotplate stirrer is ``temperature_control`` on the same
    device, and these commands leave it alone.  Liquid that is heated without
    stirring can boil over suddenly, so switch the heating off before the
    stirrer.

    Driver authors: narrow ``speed_rpm`` to the instrument's range
    (``limits``), and raise the risk of ``start_stirring`` (``risks``) for an
    overhead stirrer whose shaft and impeller are within reach.  ``stop()``
    should stop the stirrer, and on a hotplate stirrer the heating with it.
    ``labmux.run_for`` implements the timed variant in one line.
    """

    capability_id = "stirring"

    @command(
        risk=Risk.LOW,
        long_running=True,
        escalations=[
            Escalation(
                "speed_rpm",
                Risk.MODERATE,
                above=1500,
                reason="splashing and stir-bar decoupling hazard (above 1500 rpm)",
            ),
        ],
    )
    async def start_stirring(
        self,
        speed_rpm: Annotated[float, Q(gt=0, le=10_000, description="Stirring speed.")],
        duration_s: Annotated[
            float | None,
            Q(
                gt=0,
                le=604_800,
                description="Stir for this long, then stop. Omit to stir until stop_stirring.",
            ),
        ] = None,
    ) -> None:
        """Start stirring at the given speed.

        With duration_s the command lasts that long and stops the stirrer when the
        time is up; cancelling it stops the stirrer early. Without duration_s it
        returns as soon as the stirrer runs, and stirring continues until stop_stirring.
        A timed run that is ended early by stop_stirring or by a stop of the device
        never reports success: under a lab its job ends as cancelled.
        """

    @command(risk=Risk.LOW, stop=True)
    async def stop_stirring(self) -> None:
        """Stop the stirrer. Heating on the same device, if there is any, stays as it is."""

    @prop
    async def stirring_speed_rpm(self) -> float:
        """Current stirring speed; 0 at rest. The commanded speed where the instrument does not measure it."""
