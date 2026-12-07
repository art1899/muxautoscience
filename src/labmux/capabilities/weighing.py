"""Weighing."""

from __future__ import annotations

from typing import Annotated

from typing_extensions import TypedDict

from labmux.capability import Capability, Q, command, prop, result_type
from labmux.model import Risk

__all__ = ["Weighing", "WeightReading"]


@result_type
class WeightReading(TypedDict):
    """One reading of a balance."""

    weight_g: Annotated[float, Q(description="Net weight: what is on the pan, minus the tare.")]
    is_stable: Annotated[bool, Q(description="Whether the balance considered the reading settled.")]


class Weighing(Capability):
    """Read a balance and manage its tare and zero.

    ``read_weight`` is the reading to record: by default it waits for the
    balance to settle.  The ``weight_g`` property is the live value, settled
    or not, for watching a weight change.

    Driver authors: report overload and underload as a ``DeviceError``, never
    as a clipped number.
    """

    capability_id = "weighing"

    @command(risk=Risk.SAFE, cancellable=True)
    async def read_weight(
        self,
        stable_only: Annotated[
            bool,
            Q(
                description="Wait for a settled reading. With false, the current value is returned at once, settled or not."
            ),
        ] = True,
        timeout_s: Annotated[
            float, Q(gt=0, le=600, description="Give up waiting for a settled reading after this long.")
        ] = 15.0,
    ) -> WeightReading:
        """Take a weight reading.

        Returns when the reading has settled, or at once with stable_only false.
        If it has not settled within timeout_s the command fails with a timeout
        error rather than return an unsettled value. Cancelling abandons the
        wait; nothing on the balance changes.
        """

    @command(risk=Risk.LOW, idempotent=True)
    async def tare(self) -> None:
        """Make the current load the new reference, so that the reading becomes 0 with the container on the pan. Waits for a settled reading and fails if the load does not settle."""

    @command(risk=Risk.LOW, idempotent=True)
    async def zero(self) -> None:
        """Re-zero the balance. The pan must be empty: a balance refuses a load outside its zero-setting range, but cannot tell a small forgotten load from an empty pan."""

    @prop
    async def weight_g(self) -> float:
        """The live net weight, settled or not."""

    @prop(optional=True)
    async def weight_stable(self) -> bool:
        """Whether the live reading is settled."""

    @prop(optional=True)
    async def tare_weight_g(self) -> float:
        """The weight currently subtracted as tare; 0 when none."""

    @prop(optional=True)
    async def capacity_g(self) -> float:
        """The largest load the balance can weigh."""

    @prop(optional=True)
    async def readability_g(self) -> float:
        """The smallest weight difference the balance displays."""
