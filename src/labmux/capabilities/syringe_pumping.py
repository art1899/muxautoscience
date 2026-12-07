"""Syringe pumps."""

from __future__ import annotations

from typing import Annotated

from typing_extensions import TypedDict

from labmux.capability import Capability, Q, command, prop, result_type
from labmux.model import Risk

__all__ = ["SyringePumping", "SyringeResult"]


@result_type
class SyringeResult(TypedDict):
    """The state of the syringe after a stroke."""

    syringe_contents_ml: Annotated[
        float | None,
        Q(description="What the syringe holds afterwards; null when the pump does not know its fill level."),
    ]


class SyringePumping(Capability):
    """Withdraw and infuse metered volumes with a syringe of finite volume (syringe pump).

    ``withdraw`` pulls the plunger back and fills the syringe; ``infuse``
    pushes it forward and delivers.  A syringe is finite: a withdraw has to
    fit into what is free (``syringe_volume_ml`` minus ``syringe_contents_ml``)
    and an infuse cannot deliver more than the syringe holds.  A stroke that
    does not fit is refused, never shortened - to move more than the syringe
    holds, alternate the two.

    ``syringe_contents_ml`` is null while the fill level is unknown: on a pump
    without a position sensor after power-up, and on any pump after a stall.
    A stroke is then checked against the capacity of the syringe only, and
    the plunger can run into its end stop; ``home_syringe``, where the pump
    has it, makes the level known again.

    The pump does not know whether it draws liquid or air, nor where its
    ports lead.  A pump with a built-in distribution valve
    offers that valve as ``valve_switching``: set it before the stroke.

    Driver authors: take the syringe size from the driver's options, never
    from a caller, and narrow ``volume_ml`` and ``flow_rate_ml_min`` to it
    (``limits``).  Refuse - in ``precheck`` - a withdraw that does not fit and
    an infuse of more than the syringe holds.  Where the pump cannot sense
    its plunger, count the strokes from a starting level given in the
    driver's options and report null until that level is known.  Report a stalled plunger as a
    ``DeviceError``, never as a completed stroke, and implement
    ``home_syringe`` if the pump can find its home position again.  ``stop()``
    halts the plunger where it is.
    """

    capability_id = "syringe_pumping"

    @command(
        risk=Risk.MODERATE,
        long_running=True,
        checks=("The inlet is connected to the intended liquid",),
    )
    async def withdraw(
        self,
        volume_ml: Annotated[float, Q(gt=0, le=1000, description="Volume to draw into the syringe.")],
        flow_rate_ml_min: Annotated[
            float, Q(gt=0, le=10_000, description="Rate at which the plunger draws liquid in.")
        ],
    ) -> SyringeResult:
        """Pull the plunger back to draw the given volume into the syringe.

        Returns when the stroke is complete. Cancelling stops the plunger; what
        has been drawn in so far stays in the syringe. Refused when the volume
        does not fit into what is free: syringe_volume_ml minus
        syringe_contents_ml.
        """

    @command(
        risk=Risk.MODERATE,
        long_running=True,
        checks=("The outlet is open and the receiving vessel can take the volume",),
    )
    async def infuse(
        self,
        volume_ml: Annotated[float, Q(gt=0, le=1000, description="Volume to deliver from the syringe.")],
        flow_rate_ml_min: Annotated[
            float, Q(gt=0, le=10_000, description="Rate at which the plunger pushes liquid out.")
        ],
    ) -> SyringeResult:
        """Push the plunger forward to deliver the given volume from the syringe.

        Returns when the stroke is complete. Cancelling stops the plunger; what
        has been delivered so far stays delivered. Refused when the syringe
        holds less than the volume (syringe_contents_ml).
        """

    @command(
        risk=Risk.MODERATE,
        long_running=True,
        optional=True,
        checks=("The outlet leads somewhere that can take the contents of the syringe",),
    )
    async def home_syringe(self) -> None:
        """Drive the plunger to its home position; whatever is in the syringe is expelled.

        Returns when the plunger is home and the syringe empty; cancelling stops
        it part-way. For initialising the pump after power-up or a stall.
        """

    @command(risk=Risk.LOW, stop=True)
    async def stop_syringe(self) -> None:
        """Halt the plunger where it is. The syringe keeps what it holds."""

    @prop
    async def syringe_volume_ml(self) -> float:
        """Capacity of the installed syringe."""

    @prop
    async def syringe_contents_ml(self) -> float | None:
        """Volume in the syringe now, as given by the plunger position (the pump cannot tell liquid from air); null while the fill level is unknown."""
