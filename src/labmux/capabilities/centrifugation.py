"""Centrifugation."""

from __future__ import annotations

from typing import Annotated, NotRequired

from typing_extensions import TypedDict

from labmux.capability import Capability, Q, command, prop, result_type
from labmux.model import Escalation, ExactlyOneOf, Risk

__all__ = ["Centrifugation", "SpinResult"]


@result_type
class SpinResult(TypedDict):
    """What a centrifuge run reached."""

    elapsed_s: Annotated[float, Q(description="Time spent at speed.")]
    reached_rcf_xg: NotRequired[
        Annotated[float | None, Q(description="Highest force reached, if the instrument reports it.")]
    ]
    reached_speed_rpm: NotRequired[
        Annotated[float | None, Q(description="Highest rotor speed reached, if the instrument reports it.")]
    ]


class Centrifugation(Capability):
    """Spin tubes or plates at a set force or speed for a set time.

    A run is specified by relative centrifugal force (``rcf_xg``) *or* by rotor
    speed (``speed_rpm``) - never both, because converting between them needs
    the rotor radius, which only the instrument knows.

    Nothing in software can see whether a rotor is balanced or whether the
    tubes survive the force, so every run reminds the approver to check.

    Driver authors: narrow force, speed and time to the installed rotor
    (``limits``); refuse - in ``precheck`` - to spin with the lid open; make
    ``stop()`` brake the rotor and keep the lid locked until ``rotor_at_rest``.
    Drop the parameters the instrument lacks (``unsupported_params``).
    """

    capability_id = "centrifugation"

    @command(
        risk=Risk.MODERATE,
        long_running=True,
        constraints=[ExactlyOneOf("rcf_xg", "speed_rpm")],
        escalations=[
            Escalation("rcf_xg", Risk.HIGH, above=6000, reason="high-energy run (above 6000 x g)"),
            Escalation("speed_rpm", Risk.HIGH, above=8000, reason="high-energy run (above 8000 rpm)"),
        ],
        checks=(
            "The rotor is loaded symmetrically (balanced)",
            "Tubes or plates are rated for this force",
            "The lid is closed and nothing is loose in the chamber",
        ),
    )
    async def spin(
        self,
        duration_s: Annotated[
            float, Q(gt=0, le=86_400, description="Time at speed, not counting run-up and braking.")
        ],
        rcf_xg: Annotated[
            float | None,
            Q(gt=0, le=1_000_000, description="Relative centrifugal force. Give this or speed_rpm."),
        ] = None,
        speed_rpm: Annotated[
            float | None, Q(gt=0, le=150_000, description="Rotor speed. Give this or rcf_xg.")
        ] = None,
        temperature_c: Annotated[
            float | None,
            Q(ge=-20, le=60, description="Chamber temperature during the run (refrigerated centrifuges)."),
        ] = None,
        acceleration_pct: Annotated[
            float | None, Q(gt=0, le=100, description="Run-up rate as a percentage of the fastest.")
        ] = None,
        brake_pct: Annotated[
            float | None,
            Q(
                ge=0,
                le=100,
                description="Braking strength as a percentage of the strongest; 0 coasts to rest.",
            ),
        ] = None,
    ) -> SpinResult:
        """Run the centrifuge and return when the rotor is at rest again.

        Cancelling the command brakes the rotor. A run that is ended early by
        stop_spin or by a stop of the device never reports success: under a lab
        its job ends as cancelled.
        """

    @command(risk=Risk.LOW, stop=True)
    async def stop_spin(self) -> None:
        """Start braking the rotor and return at once: braking can take minutes, and rotor_at_rest tells when it is over. The lid stays locked until then."""

    @command(risk=Risk.LOW, optional=True)
    async def present_bucket(
        self,
        bucket_index: Annotated[
            int, Q(ge=1, le=64, description="Which bucket to bring to the loading position, counting from 1.")
        ],
    ) -> None:
        """Turn the rotor slowly until a bucket is at the loading position (for robotic loading)."""

    @prop
    async def rotor_speed_rpm(self) -> float:
        """Current rotor speed; 0 at rest."""

    @prop
    async def rotor_at_rest(self) -> bool:
        """Whether the rotor has stopped, so that the lid may be opened."""

    @prop(optional=True)
    async def rotor_rcf_xg(self) -> float:
        """Current relative centrifugal force at the installed rotor's radius."""

    @prop(optional=True)
    async def bucket_count(self) -> int:
        """Number of bucket positions of the installed rotor."""
