"""Bulk dispensing of a reagent into plates."""

from __future__ import annotations

from typing import Annotated

from labmux.capabilities.types import PlateFormat
from labmux.capability import Capability, Q, command, prop
from labmux.model import Risk

__all__ = ["BulkDispensing"]


class BulkDispensing(Capability):
    """Dispense one reagent into many wells of a plate (peristaltic or valve-based reagent dispenser).

    A reagent line delivers the volume asked for only while its tubing is full
    of liquid.  The usual sequence is therefore ``prime_dispenser`` (pump
    reagent through the line until the air is out), ``dispense_plate`` for each
    plate, and ``purge_dispenser`` at the end to return what is left in the
    tubing to the bottle.  The dispenser cannot see the plate: it dispenses
    where a plate of the stated format would have its wells, so the approver
    is asked to look.

    Driver authors: narrow ``volume_ul`` and ``channel_index`` to the installed
    cassette and the number of lines (``limits``) and ``plate_format`` to the
    plates the instrument takes (``allowed``); drop ``columns`` on an
    instrument that fills whole plates only (``unsupported_params``).  The
    volume of ``prime_dispenser`` is the total for the line: divide it where
    the instrument counts per nozzle.  Refuse - in ``precheck`` - a column the
    stated format does not have (``PLATE_LAYOUTS`` in
    ``labmux.capabilities.types`` has the numbers) and, where the instrument
    knows it, a line that is not primed.  ``stop()`` halts the pump and the
    dispensing head at once.
    """

    capability_id = "bulk_dispensing"

    @command(
        risk=Risk.MODERATE,
        long_running=True,
        checks=(
            "An uncovered plate of the stated format is in place",
            "The reagent bottle holds enough",
        ),
    )
    async def dispense_plate(
        self,
        volume_ul: Annotated[
            float,
            Q(
                gt=0,
                le=10_000,
                description="Volume delivered into each well; it must fit what a well of this plate holds.",
            ),
        ],
        plate_format: Annotated[
            PlateFormat,
            Q(
                description="Number of wells of the plate in place. The dispenser cannot see the plate and positions itself by this."
            ),
        ],
        columns: Annotated[
            list[Annotated[int, Q("1", ge=1, le=48)]] | None,
            Q(
                min_items=1,
                max_items=48,
                description="Plate columns to fill, numbered from 1 as in well names (3 is A3, B3, ...). Omit for every column.",
            ),
        ] = None,
        channel_index: Annotated[
            int, Q(ge=1, le=64, description="Which reagent line to dispense from, counting from 1.")
        ] = 1,
    ) -> None:
        """Deliver the same volume of one reagent into every well of the chosen columns of a plate.

        Returns when the last well is filled. Cancelling stops the dispenser at
        once and leaves the plate partly filled: what is in the wells stays
        there. Prime the line first (prime_dispenser): from tubing that is not
        full of liquid, the first wells get air. Refused for a column that a
        plate of the stated format does not have and, where the instrument can
        tell, for a line that is not primed.
        """

    @command(risk=Risk.MODERATE, long_running=True, checks=("The priming trough or waste is in place",))
    async def prime_dispenser(
        self,
        volume_ul: Annotated[
            float,
            Q(
                gt=0,
                le=100_000,
                description="Total volume of reagent to pump through the line; priming takes at least the volume of its tubing.",
            ),
        ],
        channel_index: Annotated[
            int, Q(ge=1, le=64, description="Which reagent line to prime, counting from 1.")
        ] = 1,
    ) -> None:
        """Pump reagent through a line into the priming trough or waste, to fill its tubing and drive out air.

        The reagent that comes out is used up. Returns when the volume has been
        pumped; cancelling stops the pump, and the line may then be only partly
        primed.
        """

    @command(risk=Risk.LOW, long_running=True)
    async def purge_dispenser(
        self,
        channel_index: Annotated[
            int, Q(ge=1, le=64, description="Which reagent line to empty, counting from 1.")
        ] = 1,
    ) -> None:
        """Empty the tubing of a line back into its reagent source. Nothing is dispensed.

        Returns when the tubing is empty; cancelling stops part-way. Either way
        the line is no longer primed: prime it again before the next dispense.
        """

    @command(risk=Risk.LOW, stop=True)
    async def stop_dispensing(self) -> None:
        """Stop dispensing, priming or purging at once. Wells already filled stay filled."""

    @prop(optional=True)
    async def dispenser_primed(self) -> bool:
        """Whether the reagent tubing is full of liquid up to the nozzles; with several lines, whether all are."""

    @prop(optional=True)
    async def dispenser_channel_count(self) -> int:
        """Number of reagent lines; channel_index counts them from 1."""
