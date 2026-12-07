"""The ``acme_uv_exposure`` capability: timed UV exposure in a closed chamber.

A capability is the contract that every driver of its kind implements and
that a language model reads.  This one is new - labmux has no UV chamber in
its standard library - so it is defined here, in a third-party package, and
registered under the ``labmux.capabilities`` entry-point group (see
``pyproject.toml``).  Its id starts with ``acme_`` because capability ids are
global: a prefix the author owns keeps two packages from defining the same
id with different meanings.

The method bodies are empty on purpose: a capability declares, a driver
implements.  Signatures and docstrings are the contract - the type hints
become the JSON Schema callers are shown, the docstrings what a model reads.
"""

from __future__ import annotations

from typing import Annotated

from labmux.capability import Capability, Q, command, prop, result_type
from labmux.model import Escalation, Risk
from typing_extensions import TypedDict

__all__ = ["AcmeUvExposure", "UvExposureResult"]


@result_type
class UvExposureResult(TypedDict):
    """What a finished exposure delivered."""

    exposed_s: Annotated[float, Q(description="How long the lamp was on.")]
    intensity_pct: Annotated[
        float, Q(description="Lamp power during the exposure, in percent of full power.")
    ]


class AcmeUvExposure(Capability):
    """Expose the samples in a closed chamber to ultraviolet light for a set time.

    A UV chamber (a crosslinker, a curing chamber) switches a lamp on for a
    given time at a given power and switches it off at the end.  UV-C light
    injures eyes and skin, so the lamp may only be on while the chamber door
    is closed; ``door_closed`` reports the door, and a driver refuses to start
    an exposure while it is open.  The exposure also warms the chamber and
    degrades some reagents: what is inside is the operator's responsibility.

    Driver authors: narrow ``intensity_pct`` to the powers the lamp really
    runs at and ``duration_s`` to what the instrument accepts (``limits``).
    ``stop()`` switches the lamp off; it does not open the door.
    """

    capability_id = "acme_uv_exposure"
    capability_version = "1.0"
    capability_title = "ACME UV exposure"

    @command(
        risk=Risk.MODERATE,
        long_running=True,
        checks=("Only the samples meant for this exposure are in the chamber",),
        escalations=[
            Escalation(
                "duration_s",
                Risk.HIGH,
                above=900,
                reason="exposures longer than 15 minutes heat the chamber and its contents",
            ),
        ],
    )
    async def expose_uv(
        self,
        intensity_pct: Annotated[float, Q(ge=1, le=100, description="Lamp power, in percent of full power.")],
        duration_s: Annotated[float, Q(gt=0, le=7200, description="How long the lamp stays on.")],
    ) -> UvExposureResult:
        """Switch the lamp on at the given power, keep it on for duration_s, then switch it off.

        Refused while the door is open. The command lasts as long as the exposure;
        cancelling it switches the lamp off early. An exposure that is ended early
        by stop_uv_exposure or by a stop of the device never reports success: under
        a lab its job ends as cancelled.
        """

    @command(risk=Risk.LOW, stop=True)
    async def stop_uv_exposure(self) -> None:
        """Switch the lamp off now. The door stays as it is."""

    @prop
    async def uv_lamp_on(self) -> bool:
        """True while the lamp is on."""

    @prop
    async def door_closed(self) -> bool:
        """True while the chamber door is closed."""
