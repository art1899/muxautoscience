"""Thermal cycling (PCR)."""

from __future__ import annotations

from typing import Annotated, NotRequired

from typing_extensions import TypedDict

from labmux.capability import Capability, Q, command, param_type, prop, result_type
from labmux.model import Risk

__all__ = ["ProfileResult", "ProfileStage", "ProfileStep", "Thermocycling"]


@param_type
class ProfileStep(TypedDict):
    """One block temperature and how long to hold it."""

    temperature_c: Annotated[float, Q(ge=0, le=120, description="Block temperature to reach and hold.")]
    hold_s: Annotated[
        float,
        Q(
            ge=0,
            le=86_400,
            description="Time to stay at the temperature, counted from when it is reached; 0 moves on at once.",
        ),
    ]
    ramp_rate_c_s: NotRequired[
        Annotated[
            float | None,
            Q(
                gt=0,
                le=20,
                description="Approach the temperature at this rate. Omit to go as fast as the instrument can.",
            ),
        ]
    ]


@param_type
class ProfileStage(TypedDict):
    """A group of steps that runs one or more times in a row."""

    steps: Annotated[
        list[ProfileStep],
        Q(min_items=1, max_items=20, description="The steps of one cycle, in the order they run."),
    ]
    repeat_count: Annotated[
        int,
        Q(
            ge=1,
            le=999,
            description="How many times the steps run in a row (the number of cycles); 1 runs them once.",
        ),
    ]


@result_type
class ProfileResult(TypedDict):
    """What a profile run did."""

    elapsed_s: Annotated[float, Q(description="How long the run took.")]
    completed_cycle_count: Annotated[
        int,
        Q(description="Cycles finished, summed over all stages; a stage that runs once counts as one."),
    ]


class Thermocycling(Capability):
    """Run a staged temperature profile, such as a PCR, on the block of a thermal cycler.

    A profile is a list of stages, and a stage is a short list of steps - each
    a block temperature and a hold time - that runs ``repeat_count`` times in
    a row.  A typical PCR is three stages: one denaturation step, run once;
    denaturation, annealing and extension, repeated 25 to 40 times; one final
    extension step, run once.  ``run_profile`` lasts as long as the profile
    does and leaves block and lid heating switched off; on instruments that
    report it, ``profile_stage_index``, ``profile_cycle_index`` and
    ``profile_remaining_s`` show how far it has got.  Holding the block at
    one temperature without a profile is ``temperature_control``; opening and
    closing the lid is ``door_control``.

    Driver authors: narrow ``lid_temperature_c`` and ``sample_volume_ul`` to
    the installed block (``limits``), or drop them (``unsupported_params``).
    ``limits`` do not reach into ``stages``, so use ``precheck`` to check
    every step against what the block can do - a profile should be refused
    before it starts, not fail halfway - and to refuse a start with the lid
    open.  While a profile runs, refuse static setpoints
    (``set_temperature``) and opening the lid.  ``stop()``, and a cancelled
    ``run_profile``, should abort the run and switch block and lid heating
    off.  Offer ``temperature_sensing`` too, with the block's temperature as
    ``temperature_c``, and publish ``lid_temperature_c``: after a stop they
    are how a caller confirms that the heating is off and sees when block and
    lid are safe to touch.
    """

    capability_id = "thermocycling"

    @command(
        risk=Risk.MODERATE,
        long_running=True,
        checks=(
            "The plate or tubes are seated and sealed",
            "The lid is closed",
        ),
    )
    async def run_profile(
        self,
        stages: Annotated[
            list[ProfileStage],
            Q(min_items=1, max_items=50, description="The stages of the profile, in the order they run."),
        ],
        lid_temperature_c: Annotated[
            float | None,
            Q(
                ge=30,
                le=130,
                description="Temperature of the heated lid, which keeps liquid from condensing under the seal. Omit for the instrument's default.",
            ),
        ] = None,
        sample_volume_ul: Annotated[
            float | None,
            Q(
                gt=0,
                le=500,
                description="Liquid volume in each well, which the cycler uses to estimate the sample temperature. Omit for the instrument's default.",
            ),
        ] = None,
    ) -> ProfileResult:
        """Take the block through a temperature profile: the stages in order, each stage's steps repeat_count times.

        The command lasts as long as the profile, often more than an hour, and returns
        when the last hold is over. Block and lid heating are then switched off: follow
        with set_temperature, where the device has it, if the samples must stay cold.
        Cancelling aborts the run and switches the heating off; an aborted run cannot be
        resumed, and the reaction in the block is usually lost. A run that is ended
        early by the capability's stop command or by a stop of the device never reports
        success: under a lab its job ends as cancelled. Refused while the lid is open,
        where the instrument can tell.
        """

    @command(risk=Risk.LOW, stop=True)
    async def stop_profile(self) -> None:
        """Abort the running profile and switch block and lid heating off. The block then drifts towards ambient."""

    @prop(optional=True)
    async def profile_stage_index(self) -> int | None:
        """The stage that is running, counting from 1; null while no profile runs."""

    @prop(optional=True)
    async def profile_cycle_index(self) -> int | None:
        """Which repetition of the running stage is in progress, counting from 1; null while no profile runs."""

    @prop(optional=True)
    async def profile_remaining_s(self) -> float | None:
        """Estimated time until the running profile ends; null while no profile runs."""

    @prop(optional=True)
    async def lid_temperature_c(self) -> float:
        """The temperature of the heated lid now; it cools towards room temperature once its heating is off."""
