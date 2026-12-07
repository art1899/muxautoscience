"""Fluorescence of microplate wells."""

from __future__ import annotations

from typing import Annotated, Literal, NotRequired

from typing_extensions import TypedDict

from labmux.capabilities.types import PlateFormat, Well, Wells
from labmux.capability import Capability, Q, command, result_type
from labmux.model import Risk

__all__ = ["FluorescenceReading", "FluorescenceResult"]


@result_type
class FluorescenceResult(TypedDict):
    """What a fluorescence read measured."""

    excitation_nm: Annotated[float, Q(description="Excitation wavelength used.")]
    emission_nm: Annotated[float, Q(description="Emission wavelength used.")]
    fluorescence_rfu: Annotated[
        dict[Well, float | None],
        Q(
            description="Fluorescence of each well that was read, by well name, in the instrument's relative units. Null for a well that saturated the detector: read it again with a lower gain."
        ),
    ]
    gain: NotRequired[
        Annotated[
            float | None,
            Q(description="Detector gain the read was taken with, if the instrument reports it."),
        ]
    ]
    artifact_uri: NotRequired[
        Annotated[
            str | None, Q(description="Where the instrument stored the raw data of this read, if it did.")
        ]
    ]


class FluorescenceReading(Capability):
    """Measure fluorescence intensity of microplate wells.

    ``read_fluorescence`` reads the chosen wells of the plate in the reader -
    the whole plate unless ``wells`` is given - at one pair of wavelengths:
    light of ``excitation_nm`` excites the dye, and the light it gives off is
    measured at ``emission_nm``.  For several dyes, read once per pair.  The
    values are relative fluorescence units.  They depend on the instrument, on
    its optics and above all on the gain, so compare only wells read with the
    same settings; where a result reports the gain it was taken with, passing
    that as ``gain`` makes a later read comparable.  Getting the plate in and
    out is not part of a read: the tray is ``door_control`` where it is
    motorised, and it must be closed, with the plate on it, before a read.

    Driver authors: narrow ``excitation_nm`` and ``emission_nm`` to the range
    of the monochromators (``limits``) or to the installed filters
    (``allowed``), ``gain`` and ``focal_height_mm`` to the instrument's own
    ranges, and ``plate_format`` to the plates the reader takes; drop
    ``optics``, ``focal_height_mm`` or ``flash_count`` where there is nothing
    to set (``unsupported_params``).  Check ``wells`` against the plate
    (``labmux.capabilities.types.check_wells``), and refuse - in ``precheck``
    - a pair of wavelengths that the optics cannot separate, and a read while
    the reader is open or holds no plate, where the instrument can tell.
    Return the gain that was used, most of all when the instrument chose it,
    and report a well that saturates the detector as null, never as a clipped
    number.  ``stop()``, and a cancelled ``read_fluorescence``, should abort
    the read and leave the plate inside.
    """

    capability_id = "fluorescence_reading"

    @command(risk=Risk.LOW, long_running=True)
    async def read_fluorescence(
        self,
        excitation_nm: Annotated[
            float, Q(ge=200, le=1100, description="Wavelength of the light that excites the samples.")
        ],
        emission_nm: Annotated[
            float,
            Q(
                ge=200,
                le=1100,
                description="Wavelength at which the light the samples give off is measured; normally longer than excitation_nm; a shorter one is allowed where the optics can do it.",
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
        gain: Annotated[
            float | None,
            Q(
                ge=0,
                le=65535,
                description="Detector sensitivity, on the instrument's own scale: higher lifts dim wells and saturates bright ones sooner. Omit for the instrument's default or automatic gain.",
            ),
        ] = None,
        optics: Annotated[
            Literal["top", "bottom"] | None,
            Q(
                description="'top' measures from above the well; 'bottom' from below, through a clear plate bottom. Omit for the instrument's default."
            ),
        ] = None,
        focal_height_mm: Annotated[
            float | None,
            Q(
                ge=0,
                le=50,
                description="Height at which the optics focus, measured up from the surface the plate stands on. Omit for the instrument's default.",
            ),
        ] = None,
        flash_count: Annotated[
            int | None,
            Q(
                ge=1,
                le=1000,
                description="Lamp flashes averaged for each well; more give a steadier value and a slower read. Omit for the instrument's default.",
            ),
        ] = None,
    ) -> FluorescenceResult:
        """Excite each chosen well with light of one wavelength and measure the light it gives off at another.

        The plate must already be in the reader, which moves it from well to well.
        The excitation light bleaches sensitive dyes a little with every read.
        Returns when the last well has been read. The values are relative: they
        depend on the instrument and on the gain, so compare only reads taken with
        the same settings. Cancelling aborts the read and returns no values.
        Refused when the two wavelengths are too close together for the instrument
        to separate (the refusal says how far apart they must be), for wells that the plate does not have and, where the
        instrument can tell, while the reader is open or holds no plate.
        """
