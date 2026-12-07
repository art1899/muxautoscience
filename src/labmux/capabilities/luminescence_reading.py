"""Luminescence of microplate wells."""

from __future__ import annotations

from typing import Annotated, NotRequired

from typing_extensions import TypedDict

from labmux.capabilities.types import PlateFormat, Well, Wells
from labmux.capability import Capability, Q, command, result_type
from labmux.model import Risk

__all__ = ["LuminescenceReading", "LuminescenceResult"]


@result_type
class LuminescenceResult(TypedDict):
    """What a luminescence read measured."""

    integration_time_s: Annotated[float, Q(description="Time the detector collected light from each well.")]
    luminescence_rlu: Annotated[
        dict[Well, float | None],
        Q(
            description="Light collected from each well that was read, by well name, in the instrument's relative units. Null for a well that saturated the detector: read it again with a shorter integration time or, on a photon-counting detector, with a diluted sample."
        ),
    ]
    artifact_uri: NotRequired[
        Annotated[
            str | None, Q(description="Where the instrument stored the raw data of this read, if it did.")
        ]
    ]


class LuminescenceReading(Capability):
    """Measure luminescence of microplate wells.

    Luminescence is light that the samples make themselves - a luciferase
    reaction, a chemiluminescent substrate - so the reader shines nothing on
    them: it brings one well after the other to its detector and collects
    light from each for ``integration_time_s``.  ``read_luminescence`` reads
    the chosen wells of the plate in the reader, the whole plate unless
    ``wells`` is given.  The wells are not read at the same moment: a reaction
    whose glow fades within minutes is weaker in the wells read last.  The
    values are relative light units.  They depend on the instrument and on the
    integration time, so compare only wells read with the same settings.
    Getting the plate in and out is not part of a read: the tray is
    ``door_control`` where it is motorised, and it must be closed, with the
    plate on it, before a read.

    Driver authors: narrow ``integration_time_s`` and ``focal_height_mm`` to
    the instrument's own ranges (``limits``) and ``plate_format`` to the
    plates the reader takes (``allowed``); drop ``focal_height_mm`` where
    there is no focus to set (``unsupported_params``).  Check ``wells``
    against the plate (``labmux.capabilities.types.check_wells``), and refuse
    - in ``precheck`` - to read while the reader is open or holds no plate,
    where the instrument can tell.  Report a well that saturates the detector
    as null, never as a clipped number.  ``stop()``, and a cancelled
    ``read_luminescence``, should abort the read and leave the plate inside.
    """

    capability_id = "luminescence_reading"

    @command(risk=Risk.LOW, long_running=True)
    async def read_luminescence(
        self,
        integration_time_s: Annotated[
            float,
            Q(
                gt=0,
                le=600,
                description="Time the detector collects light from each well; longer steadies the value of a dim well and slows the read.",
            ),
        ] = 1.0,
        plate_format: Annotated[
            PlateFormat | None,
            Q(
                description="Number of wells of the plate in the reader, which tells it where the wells are; it applies to this read only. Omit for the format the instrument is set up for."
            ),
        ] = None,
        wells: Annotated[
            Wells | None,
            Q(description="Wells to read; a well listed twice is read once. Omit to read the whole plate."),
        ] = None,
        focal_height_mm: Annotated[
            float | None,
            Q(
                ge=0,
                le=50,
                description="Height at which the optics focus, measured up from the surface the plate stands on. Omit for the instrument's default.",
            ),
        ] = None,
    ) -> LuminescenceResult:
        """Collect the light that each chosen well gives off by itself, one well after the other.

        The plate must already be in the reader, which moves it from well to well.
        Nothing is shone on the samples, and they are not changed. The read lasts
        at least integration_time_s for every well and returns when the last one
        is done. The values are relative: they depend on the instrument and on the
        integration time, so compare only reads taken with the same settings.
        Cancelling aborts the read and returns no values. Refused for wells that
        the plate does not have and, where the instrument can tell, while the
        reader is open or holds no plate.
        """
