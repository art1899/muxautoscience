"""Pipetting on a deck."""

from __future__ import annotations

from typing import Annotated, Literal, NotRequired

from typing_extensions import TypedDict

from labmux.capabilities.types import Name, Wells
from labmux.capability import Capability, Q, command, prop, result_type
from labmux.model import Risk

__all__ = ["DeckEntry", "LiquidHandling", "TransferResult"]

_DECK_CHECKS = (
    "The deck really holds what has been declared, slot by slot",
    "Nothing is in the way of the pipetting head",
)


@result_type
class DeckEntry(TypedDict):
    """What one deck slot is declared to hold."""

    slot: Annotated[str, Q(description="The slot, as named in deck_slots.")]
    labware_type: Annotated[str, Q(description="The kind of labware, as named in labware_types.")]
    labware_id: NotRequired[
        Annotated[str | None, Q(description="The lab's own name or barcode for this piece of labware.")]
    ]


@result_type
class TransferResult(TypedDict):
    """What a transfer did."""

    transfer_count: Annotated[int, Q(description="Number of source-to-destination transfers carried out.")]
    tips_used_count: Annotated[int, Q(description="Number of tips consumed.")]


class LiquidHandling(Capability):
    """Move liquid between labware on a deck with one or more pipetting channels.

    The robot only knows what it has been told is on its deck: declare every
    piece of labware with ``load_labware`` before using it, and keep the
    declarations true.  ``aspirate`` and ``dispense`` are single strokes of the
    pipetting head; ``transfer`` is the whole job - tips, aspirate, dispense,
    for many wells - and what most requests want.

    Driver authors: publish the fixed vocabulary (``deck_slots``,
    ``labware_types``) and narrow the matching parameters with ``allowed``;
    narrow ``volume_ul`` to the mounted pipette; check wells against the
    declared labware (``labmux.capabilities.types.check_wells``).  Raise the
    risk of the motion commands on an open deck that people can reach into.
    """

    capability_id = "liquid_handling"

    @command(risk=Risk.LOW, idempotent=True)
    async def load_labware(
        self,
        slot: Annotated[Name, Q(description="Deck slot, as named in deck_slots.")],
        labware_type: Annotated[Name, Q(description="Kind of labware, as named in labware_types.")],
        labware_id: Annotated[
            Name | None, Q(description="The lab's own name or barcode for this piece of labware.")
        ] = None,
    ) -> None:
        """Declare what a deck slot holds. Nothing moves: this only tells the robot what is there."""

    @command(risk=Risk.LOW, idempotent=True)
    async def remove_labware(
        self,
        slot: Annotated[Name, Q(description="Deck slot to declare empty.")],
    ) -> None:
        """Declare a deck slot empty. Nothing moves."""

    @command(risk=Risk.MODERATE, long_running=True, checks=_DECK_CHECKS)
    async def pick_up_tips(
        self,
        slot: Annotated[Name, Q(description="Slot holding the tip rack.")],
        wells: Annotated[
            Wells | None,
            Q(description="Tip positions to pick up, one per channel. Omit to take the next unused tips."),
        ] = None,
    ) -> None:
        """Pick up fresh tips. Refused while tips are attached."""

    @command(risk=Risk.MODERATE, long_running=True, checks=_DECK_CHECKS)
    async def drop_tips(
        self,
        slot: Annotated[
            Name | None,
            Q(description="Slot of a tip rack to return the tips to. Omit to drop them into the waste."),
        ] = None,
        wells: Annotated[
            Wells | None, Q(description="Rack positions to return the tips to, one per channel.")
        ] = None,
    ) -> None:
        """Drop the attached tips into the waste, or return them to a rack."""

    @command(risk=Risk.MODERATE, long_running=True, checks=_DECK_CHECKS)
    async def aspirate(
        self,
        slot: Annotated[Name, Q(description="Slot of the labware to aspirate from.")],
        wells: Annotated[Wells, Q(description="Wells to aspirate from in one stroke, one per channel.")],
        volume_ul: Annotated[float, Q(gt=0, le=10_000, description="Volume to draw into each tip.")],
        flow_rate_ul_s: Annotated[
            float | None, Q(gt=0, le=10_000, description="Aspiration speed. Omit for the pipette's default.")
        ] = None,
        height_from_bottom_mm: Annotated[
            float | None,
            Q(ge=0, le=500, description="Tip height above the well bottom. Omit for the default."),
        ] = None,
    ) -> None:
        """Draw liquid into the attached tips. Needs tips; refused without them."""

    @command(risk=Risk.MODERATE, long_running=True, checks=_DECK_CHECKS)
    async def dispense(
        self,
        slot: Annotated[Name, Q(description="Slot of the labware to dispense into.")],
        wells: Annotated[Wells, Q(description="Wells to dispense into in one stroke, one per channel.")],
        volume_ul: Annotated[float, Q(gt=0, le=10_000, description="Volume to deliver from each tip.")],
        flow_rate_ul_s: Annotated[
            float | None, Q(gt=0, le=10_000, description="Dispensing speed. Omit for the pipette's default.")
        ] = None,
        height_from_bottom_mm: Annotated[
            float | None,
            Q(ge=0, le=500, description="Tip height above the well bottom. Omit for the default."),
        ] = None,
        blow_out: Annotated[
            bool, Q(description="Push out the last droplet with an extra stroke of air.")
        ] = False,
    ) -> None:
        """Deliver liquid from the attached tips."""

    @command(risk=Risk.MODERATE, long_running=True, checks=_DECK_CHECKS)
    async def transfer(
        self,
        source_slot: Annotated[Name, Q(description="Slot of the labware to take liquid from.")],
        source_wells: Annotated[
            Wells,
            Q(
                description="Source wells. One well serves every destination; otherwise give as many as there are destinations."
            ),
        ],
        dest_slot: Annotated[Name, Q(description="Slot of the labware to deliver into.")],
        dest_wells: Annotated[
            Wells, Q(description="Destination wells, paired in order with the source wells.")
        ],
        volume_ul: Annotated[
            float, Q(gt=0, le=10_000, description="Volume moved into each destination well.")
        ],
        new_tip: Annotated[
            Literal["always", "once", "never"],
            Q(
                description="'always': fresh tips for every transfer; 'once': one set for the whole job; 'never': use the tips already attached."
            ),
        ] = "always",
        mix_after_count: Annotated[
            int, Q(ge=0, le=50, description="Times to mix in the destination well after dispensing.")
        ] = 0,
    ) -> TransferResult:
        """Transfer liquid from source wells to destination wells, handling tips along the way.

        A volume larger than the tips hold is moved in several equal strokes
        with the same tips, or refused by an instrument that cannot split it; it
        is never rounded. Cancelling stops between two transfers; what has been
        moved stays moved.
        """

    @command(risk=Risk.LOW, stop=True)
    async def stop_pipetting(self) -> None:
        """Halt the pipetting head where it is. Liquid already in the tips stays there."""

    @prop
    async def deck_slots(self) -> list[str]:
        """Names of all deck slots, whether occupied or not."""

    @prop
    async def deck(self) -> list[DeckEntry]:
        """What each occupied slot is declared to hold."""

    @prop
    async def tips_attached(self) -> bool:
        """Whether tips are on the pipetting head."""

    @prop(optional=True)
    async def labware_types(self) -> list[str]:
        """The kinds of labware this robot knows, as accepted by load_labware."""

    @prop(optional=True)
    async def pipette_channel_count(self) -> int:
        """Number of pipetting channels that work in one stroke."""
