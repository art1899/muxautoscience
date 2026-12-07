"""Absorbance of microplate wells."""

from __future__ import annotations

from typing import Annotated, NotRequired

from typing_extensions import TypedDict

from labmux.capabilities.types import PlateFormat, Well, Wells
from labmux.capability import Capability, Q, command, result_type
from labmux.model import Risk

__all__ = ["AbsorbanceReading", "AbsorbanceReadout", "AbsorbanceResult"]


@result_type
class AbsorbanceReadout(TypedDict):
    """The absorbance of the wells at one wavelength."""

    wavelength_nm: Annotated[float, Q(description="Wavelength the wells were measured at.")]
    absorbance_au: Annotated[
        dict[Well, float | None],
        Q(
            description="Absorbance of each well that was read, by well name; raw, with no blank subtracted. Null for a well that was over the photometric range or gave no valid value."
        ),
    ]


@result_type
class AbsorbanceResult(TypedDict):
    """What an absorbance read measured."""

    readings: Annotated[
        list[AbsorbanceReadout], Q(description="One entry per wavelength asked for, in the same order.")
    ]
    artifact_uri: NotRequired[
        Annotated[
            str | None, Q(description="Where the instrument stored the raw data of this read, if it did.")
        ]
    ]


class AbsorbanceReading(Capability):
    """Measure absorbance (optical density) of microplate wells.

    ``read_absorbance`` reads the chosen wells of the plate in the reader -
    the whole plate unless ``wells`` is given - at each wavelength in turn.
    The values are raw optical densities.  Nothing is subtracted, so the plate
    and the solvent are part of every value: read blank wells too and subtract
    their values.  The light crosses the well vertically, so a value grows
    with the depth of the liquid and is not the absorbance over the 1 cm of a
    cuvette.  Getting the plate in and out is not part of a read: the tray is
    ``door_control`` where it is motorised, and it must be closed, with the
    plate on it, before a read.

    Driver authors: narrow ``wavelengths_nm`` to the range of the
    monochromator (``limits``) or to the installed filters, and
    ``plate_format`` to the plates the reader takes (``allowed``); drop
    ``flash_count`` and ``settle_time_s`` where the instrument has no such
    setting (``unsupported_params``).  Check ``wells`` against the plate
    (``labmux.capabilities.types.check_wells``), and refuse - in ``precheck``
    - to read while the reader is open or holds no plate, where the instrument
    can tell.  Switch the instrument's own blank and path-length corrections
    off, and report a well that it flags as over range as null, never as a
    clipped number.  ``stop()``, and a cancelled ``read_absorbance``, should
    abort the read and leave the plate inside.
    """

    capability_id = "absorbance_reading"

    @command(risk=Risk.LOW, long_running=True)
    async def read_absorbance(
        self,
        wavelengths_nm: Annotated[
            list[Annotated[float, Q(ge=100, le=2500)]],
            Q(
                min_items=1,
                max_items=16,
                description="Wavelengths to measure at; every chosen well is read at each of them.",
            ),
        ],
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
        flash_count: Annotated[
            int | None,
            Q(
                ge=1,
                le=1000,
                description="Lamp flashes averaged for each well; more give a steadier value and a slower read. Omit for the instrument's default.",
            ),
        ] = None,
        settle_time_s: Annotated[
            float | None,
            Q(
                ge=0,
                le=60,
                description="Pause after the plate has moved to a well, before it is measured, so that the liquid comes to rest. Omit for the instrument's default.",
            ),
        ] = None,
    ) -> AbsorbanceResult:
        """Shine light through each chosen well and measure how much of it is absorbed.

        The plate must already be in the reader, which moves it from well to well;
        the samples are not changed. Every chosen well is read at each wavelength,
        and the command returns when the last one is done. The values are raw
        optical densities: no blank is subtracted, and the light path is the depth
        of the liquid in the well, not 1 cm. Cancelling aborts the read and
        returns no values. Refused for wells that the plate does not have and,
        where the instrument can tell, while the reader is open or holds no plate.
        """
