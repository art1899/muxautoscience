"""Continuous and metered pumping."""

from __future__ import annotations

from typing import Annotated, Literal

from typing_extensions import TypedDict

from labmux.capability import Capability, Q, command, prop, result_type
from labmux.model import AtMostOneOf, Risk

__all__ = ["Pumping", "PumpingResult"]


@result_type
class PumpingResult(TypedDict):
    """What a pumping command moved."""

    pumped_volume_ml: Annotated[
        float, Q(description="Volume moved by this command; 0 when the pump was left running.")
    ]


class Pumping(Capability):
    """Pump liquid continuously or in metered amounts with a peristaltic or other continuous-flow pump.

    Pumping is metered (``volume_ml`` given: the command runs until that much
    has been moved and stops the pump), timed (``duration_s``) or open-ended
    (neither: the pump keeps running until ``stop_pumping``).  Give a volume or
    a duration whenever the amount is known - an open-ended run ends only when
    something stops it.

    The pump knows nothing about what its tubing connects.  It cannot tell an
    empty source, a full vessel or a closed valve, so the approver is asked to
    check the flow path.  Most pumps do not measure flow either: rates and
    volumes are worked out from the speed of the pump head, and are only as
    good as its tubing calibration.

    Driver authors: narrow ``flow_rate_ml_min`` to what the pump head and
    tubing deliver (``limits``), and convert it to pump speed with the tubing
    calibration from the driver's options - calibration is configuration,
    never a command.  Drop ``direction`` on a pump that cannot reverse
    (``unsupported_params``).  ``labmux.run_for`` implements the timed variant
    in one line.  ``stop()`` stops the pump head.
    """

    capability_id = "pumping"

    @command(
        risk=Risk.MODERATE,
        long_running=True,
        constraints=[AtMostOneOf("volume_ml", "duration_s")],
        checks=(
            "The flow path is open from source to destination",
            "The receiving vessel can take the volume",
        ),
    )
    async def start_pumping(
        self,
        flow_rate_ml_min: Annotated[float, Q(gt=0, le=100_000, description="Flow rate to pump at.")],
        direction: Annotated[
            Literal["forward", "reverse"],
            Q(
                description="'forward' pumps the normal way, from source to destination; 'reverse' pumps back towards the source."
            ),
        ] = "forward",
        volume_ml: Annotated[
            float | None,
            Q(
                gt=0,
                le=1_000_000,
                description="Pump this volume, then stop. Not together with duration_s; omit both to pump until stop_pumping.",
            ),
        ] = None,
        duration_s: Annotated[
            float | None,
            Q(
                gt=0,
                le=604_800,
                description="Pump for this long, then stop. Not together with volume_ml; omit both to pump until stop_pumping.",
            ),
        ] = None,
    ) -> PumpingResult:
        """Start the pump, moving liquid through its tubing at the given flow rate.

        With volume_ml or duration_s the command lasts until that volume or time
        is reached and then stops the pump; cancelling it stops the pump early.
        With neither it returns as soon as the pump runs, and pumping continues
        until stop_pumping. Refused when both are given. Starting while the pump
        runs replaces the run: new rate and direction, and pumped_volume_ml counts
        from 0 again. A metered or timed run that is ended early - by stop_pumping,
        by a stop of the device, by a new start - never reports success: under a
        lab its job ends as cancelled.
        """

    @command(risk=Risk.LOW, stop=True)
    async def stop_pumping(self) -> None:
        """Stop the pump. What it has moved stays moved; liquid can still siphon through a pump that does not pinch its tubing shut."""

    @prop
    async def pump_flow_rate_ml_min(self) -> float:
        """Current flow rate, in either direction; 0 while stopped. The commanded rate where the pump does not measure it."""

    @prop(optional=True)
    async def pumped_volume_ml(self) -> float:
        """Volume moved since the pump was last started; it keeps its value after the pump stops."""
