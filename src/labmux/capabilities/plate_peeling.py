"""Removing the seal from microplates."""

from __future__ import annotations

from typing import Annotated

from labmux.capability import Capability, Q, command, prop
from labmux.model import Risk

__all__ = ["PlatePeeling"]


class PlatePeeling(Capability):
    """Remove the seal from a sealed microplate.

    ``peel_plate`` is one complete cycle: the peeler takes in the sealed
    plate on its stage, presses adhesive tape onto the seal, pulls tape and
    seal off together and brings the open plate back out.  A cycle cannot be
    interrupted once it has started.  Afterwards the wells are open - their
    contents can evaporate, spill or be contaminated - and the old seal is
    waste: closing the plate again takes a new seal (``plate_sealing``) or a
    lid.  A seal does not always come off; where the peeler checks, one that
    stayed on the plate makes the command fail.

    Driver authors: narrow ``adhesion_time_s`` to the settings the peeler has
    (``limits``, or ``allowed`` for fixed steps), or drop it
    (``unsupported_params``).  Refuse - in ``precheck`` - to peel when the
    instrument reports an empty stage, no tape left or a full take-up spool.
    Report a seal that stayed on the plate as a ``DeviceError``, never as a
    finished peel.  ``stop()`` halts the mechanism where it is; a plate left
    inside half-peeled then needs a person: refuse further cycles until an
    operator has cleared the instrument and reconnected the device.
    """

    capability_id = "plate_peeling"

    @command(
        risk=Risk.MODERATE,
        long_running=True,
        cancellable=False,
        checks=("A sealed plate is on the stage",),
    )
    async def peel_plate(
        self,
        adhesion_time_s: Annotated[
            float | None,
            Q(
                ge=0,
                le=60,
                description="How long the tape is pressed onto the seal before the pull, to let it stick; longer for seals that are hard to lift. Omit for the instrument's default.",
            ),
        ] = None,
    ) -> None:
        """Run one peeling cycle: pull the seal off the plate on the stage with adhesive tape.

        Returns when the cycle is over and the open plate can be taken from the
        stage. Once started, the cycle cannot be cancelled. It fails, where the
        peeler can tell, if the seal stays on the plate. Refused when the
        instrument reports an empty stage, no tape left or a full take-up spool.
        """

    @prop(optional=True)
    async def peel_tape_remaining_pct(self) -> float | None:
        """Adhesive tape left on the supply roll, as a percentage of a full roll; null when the instrument cannot tell."""
