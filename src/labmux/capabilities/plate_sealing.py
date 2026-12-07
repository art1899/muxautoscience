"""Sealing of microplates."""

from __future__ import annotations

from typing import Annotated

from labmux.capability import Capability, Q, command, prop
from labmux.model import Risk

__all__ = ["PlateSealing"]


class PlateSealing(Capability):
    """Apply a heat or adhesive seal to a microplate.

    ``seal_plate`` is one complete cycle: the sealer takes in the plate on
    its stage, presses a piece of film or foil onto it - with a heated head,
    on a heat sealer - and brings the sealed plate back out.  A cycle uses up
    one seal and cannot be interrupted once it has started; the seal comes
    off again only by peeling (``plate_peeling``, or by hand).  Few sealers
    can see what is on their stage: it has to be a plate without a lid and
    without a seal, so the approver is asked to look.

    Temperature and time have to suit the seal material and the plate - too
    little and the seal does not hold, too much and the plate deforms.  Leave
    both out to use the instrument's own settings unless the protocol gives
    them.

    Driver authors: narrow ``temperature_c`` and ``duration_s`` to what the
    sealer can do (``limits``), or drop them where there is nothing to set -
    an adhesive sealer has no heat (``unsupported_params``).  Refuse - in
    ``precheck`` - to seal when the instrument reports that its stage is
    empty or that it is out of seal material.  ``stop()`` must not leave the
    hot sealing head pressed onto a plate: lift it, then switch its heating
    off.
    """

    capability_id = "plate_sealing"

    @command(
        risk=Risk.MODERATE,
        long_running=True,
        cancellable=False,
        checks=("An unsealed plate without a lid is on the stage",),
    )
    async def seal_plate(
        self,
        temperature_c: Annotated[
            float | None,
            Q(
                ge=20,
                le=250,
                description="Temperature of the sealing head that presses the seal on (heat sealers). Omit for the instrument's default.",
            ),
        ] = None,
        duration_s: Annotated[
            float | None,
            Q(
                gt=0,
                le=60,
                description="How long the seal is pressed onto the plate. Omit for the instrument's default.",
            ),
        ] = None,
    ) -> None:
        """Run one sealing cycle: press a fresh seal onto the plate on the stage, with heat on a heat sealer.

        Returns when the cycle is over and the sealed plate can be taken from
        the stage; a heat sealer that first has to reach the sealing
        temperature takes minutes longer. Once started, the cycle cannot be
        cancelled, and it uses up one seal. Refused when the instrument reports
        an empty stage or no seal material left.
        """

    @prop(optional=True)
    async def seals_remaining_count(self) -> int | None:
        """Seals left before the instrument has to be reloaded; null when it cannot tell, as after a change of roll."""
