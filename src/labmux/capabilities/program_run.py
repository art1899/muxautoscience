"""Running programs stored on an instrument."""

from __future__ import annotations

from typing import Annotated, NotRequired

from typing_extensions import TypedDict

from labmux.capabilities.types import Label, Name, ProgramSettings
from labmux.capability import Capability, Q, command, param_type, prop, result_type
from labmux.model import Risk

__all__ = ["ProgramInfo", "ProgramResult", "ProgramRun", "Sample"]


@result_type
class ProgramInfo(TypedDict):
    """One program stored on the instrument."""

    program_name: Annotated[str, Q(description="Name of the program, as start_program accepts it.")]
    description: NotRequired[
        Annotated[
            str | None,
            Q(
                description="What the program does and which parameters it takes, as the instrument or the lab has recorded it."
            ),
        ]
    ]
    estimated_duration_s: NotRequired[
        Annotated[float | None, Q(description="How long a run of the program usually takes.")]
    ]


@param_type
class Sample(TypedDict):
    """One sample for a program to process."""

    sample_id: Annotated[
        Name, Q(description="The lab's name or barcode for the sample; the run's data is filed under it.")
    ]
    position: NotRequired[
        Annotated[
            Name | None,
            Q(
                description="Where the sample sits, as the instrument names it: a vial, a tray slot, a well. Omit if the program needs none."
            ),
        ]
    ]
    volume_ul: NotRequired[
        Annotated[
            float | None,
            Q(
                gt=0,
                le=1_000_000,
                description="Volume to take from the sample, such as the injection volume. Omit for the program's own.",
            ),
        ]
    ]


@result_type
class ProgramResult(TypedDict):
    """What a finished program run left behind."""

    run_id: NotRequired[Annotated[str | None, Q(description="The instrument's own identifier for the run.")]]
    elapsed_s: NotRequired[Annotated[float | None, Q(description="How long the program ran.")]]
    artifact_uris: NotRequired[
        Annotated[list[str], Q(description="Where the instrument stored the data of the run.")]
    ]


class ProgramRun(Capability):
    """Run a method stored on the instrument (chromatography runs, plate-washer programs, vendor methods).

    ``programs`` lists what is stored on the instrument; ``start_program`` runs
    one of them by name, from start to finish.  What a program does is known
    to the instrument and to whoever wrote it, not to labmux: its steps are
    not checked against any limit, and all that shows from outside is that it
    runs, how long it has left and what data it leaves behind.  Choose a
    program by its description, never by a guess at its name.  One program
    runs at a time.

    Driver authors: list in ``programs`` only what callers are meant to run,
    not service or calibration routines, and drop ``parameters``, ``samples``
    or ``run_label`` where the instrument has no use for them
    (``unsupported_params``).  Refuse - in ``precheck`` - a name that is not
    listed, parameters the program does not take, and a start while the
    instrument is already running something, also something started at its
    front panel.  Where a program does what would be high risk as a command of
    its own, raise the risk of ``start_program`` (``risks``), or of that
    program alone with ``escalations`` on ``program_name``.  ``stop()`` aborts
    the running program and leaves the instrument in the vendor's safe state.
    """

    capability_id = "program_run"

    @command(
        risk=Risk.MODERATE,
        long_running=True,
        checks=("Consumables, reagents and samples for this program are loaded",),
    )
    async def start_program(
        self,
        program_name: Annotated[Label, Q(description="Program to run, exactly as named in programs.")],
        parameters: Annotated[
            ProgramSettings | None,
            Q(
                description="Settings of the program to override, under its own names and in its own units. Omit to run it as stored."
            ),
        ] = None,
        samples: Annotated[
            list[Sample] | None,
            Q(
                min_items=1,
                max_items=1000,
                description="Samples to process, in this order. Omit for a program that takes no sample list.",
            ),
        ] = None,
        run_label: Annotated[
            Label | None,
            Q(
                description="A name for this run, to find it again in the instrument's records. Omit to let the instrument name it."
            ),
        ] = None,
    ) -> ProgramResult:
        """Run one of the instrument's stored programs from start to finish.

        labmux cannot see or limit what the steps of a program do: its
        description in programs is all there is to go by. Returns when the
        program has finished, which can take hours. Cancelling aborts the
        program: the instrument goes to its own safe state, and what was being
        processed may be lost. Refused for a name that programs does not list,
        and while another program is running. If the run is aborted from
        elsewhere - stop_program, the instrument's front panel - the command
        ends without a result: it never reports a run as finished that was not.
        """

    @command(risk=Risk.LOW, stop=True)
    async def stop_program(self) -> None:
        """Abort the running program. The instrument goes to its own safe state; the run cannot be resumed."""

    @prop
    async def programs(self) -> list[ProgramInfo]:
        """The programs stored on the instrument that start_program can run."""

    @prop
    async def active_program(self) -> str | None:
        """Name of the program that is running, or null when none is."""

    @prop(optional=True)
    async def program_remaining_s(self) -> float | None:
        """Estimated time until the running program finishes, or null when none is running."""
