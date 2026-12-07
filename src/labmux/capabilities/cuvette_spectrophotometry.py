"""UV-Vis absorbance of a sample in a cuvette."""

from __future__ import annotations

from typing import Annotated, NotRequired

from typing_extensions import TypedDict

from labmux.capability import Capability, Q, command, prop, result_type
from labmux.model import Risk

__all__ = ["CuvetteSpectrophotometry", "Spectrum"]


@result_type
class Spectrum(TypedDict):
    """The absorbance of one sample at a list of wavelengths."""

    wavelengths_nm: Annotated[
        list[float],
        Q(description="Wavelengths measured at: in the order asked, or ascending for a scan."),
    ]
    absorbance_au: Annotated[
        list[float | None],
        Q(
            description="Absorbance at each of them: same length and order as wavelengths_nm. Null where the reading was out of the photometric range."
        ),
    ]
    blank_valid: NotRequired[
        Annotated[
            bool | None,
            Q(
                description="Whether the values were computed against a current blank, if the instrument can tell. False means there is none: measure a blank and repeat."
            ),
        ]
    ]
    artifact_uri: NotRequired[
        Annotated[str | None, Q(description="Where the instrument stored the raw data, if it did.")]
    ]


class CuvetteSpectrophotometry(Capability):
    """Measure UV-Vis absorbance of a cuvette, a cell-changer position or a micro-volume pedestal.

    A spectrophotometer compares the light that passes through a sample with
    the light that passed through a blank: the same kind of cell holding the
    solvent alone.  So the order of work is ``measure_blank`` with the blank
    in the cell, then - with the sample in the cell - ``measure_absorbance``
    for a few wavelengths or ``measure_spectrum`` for a scan.  There is one
    stored blank.  It is the reference for every later measurement, in any
    cell position, until the next ``measure_blank`` replaces it or the
    instrument discards it (a restart, a new lamp); measure a new one whenever
    the solvent changes.  A measurement without a current blank is not
    refused: its result says ``blank_valid`` false, and its values are not to
    be used.  On a cell changer, ``cell_index`` picks the position that is
    moved into the beam, so the blank and several samples can be loaded
    together.  A lamp that is still warming up gives drifting values, so
    nothing is measured until ``lamp_ready``.

    Driver authors: narrow the wavelength parameters to the instrument's range
    and ``step_nm`` to what it resolves (``limits``), and ``cell_index`` to
    the number of cell positions.  Take the blank over the whole wavelength
    range, so that it serves any later measurement.  Without a current blank,
    measure all the same and return ``blank_valid`` false.  Refuse - in
    ``precheck`` - to measure while the lamp is not ready and, where the
    instrument can tell, with the sample compartment open; refuse a scan whose
    ``end_nm`` is not above ``start_nm``.  Report a reading that the
    instrument flags as out of range as null, never as a clipped number.
    ``stop()``, and a cancelled measurement, should abort it and leave the
    lamp on.
    """

    capability_id = "cuvette_spectrophotometry"

    @command(risk=Risk.LOW, long_running=True)
    async def measure_blank(
        self,
        cell_index: Annotated[
            int,
            Q(
                ge=1,
                le=64,
                description="Which cell position holds the blank, counting from 1; a cell changer moves it into the beam.",
            ),
        ] = 1,
    ) -> None:
        """Measure the blank in the cell and store it as the reference for later measurements.

        The cell must hold the solvent alone: every later value is computed
        against what is measured now, in whichever cell position, until the next
        blank replaces it. Returns when the blank is stored, which on a scanning
        instrument can take a minute; a cancelled blank stores nothing and keeps
        the previous one. Refused while the lamp is not ready (lamp_ready).
        """

    @command(risk=Risk.LOW, long_running=True)
    async def measure_absorbance(
        self,
        wavelengths_nm: Annotated[
            list[Annotated[float, Q(ge=100, le=3500)]],
            Q(min_items=1, max_items=64, description="Wavelengths to measure the sample at."),
        ],
        cell_index: Annotated[
            int,
            Q(
                ge=1,
                le=64,
                description="Which cell position holds the sample, counting from 1; a cell changer moves it into the beam.",
            ),
        ] = 1,
    ) -> Spectrum:
        """Measure the absorbance of the sample in the cell at each of the given wavelengths.

        Returns the values in the order asked, computed against the stored blank.
        Without a current blank it measures all the same and reports blank_valid
        false: do not use such values. Cancelling abandons the measurement and
        returns nothing. Refused while the lamp is not ready (lamp_ready).
        """

    @command(risk=Risk.LOW, long_running=True)
    async def measure_spectrum(
        self,
        start_nm: Annotated[float, Q(ge=100, le=3500, description="Wavelength the scan starts at.")],
        end_nm: Annotated[
            float, Q(ge=100, le=3500, description="Wavelength the scan runs up to; must be above start_nm.")
        ],
        step_nm: Annotated[
            float, Q(gt=0, le=100, description="Distance between two neighbouring points of the scan.")
        ] = 1.0,
        cell_index: Annotated[
            int,
            Q(
                ge=1,
                le=64,
                description="Which cell position holds the sample, counting from 1; a cell changer moves it into the beam.",
            ),
        ] = 1,
    ) -> Spectrum:
        """Scan the absorbance of the sample in the cell from start_nm up to end_nm, one point every step_nm.

        The last point is the highest start_nm + n * step_nm that does not exceed
        end_nm. An instrument refuses a scan of more points than it can take in
        one run; ask for a coarser step or a shorter range then.

        Returns when the scan is complete, with the wavelengths in ascending
        order. The values are computed against the stored blank: check
        blank_valid, as for measure_absorbance. Cancelling aborts the scan and
        returns no spectrum. Refused when end_nm is not above start_nm, and while
        the lamp is not ready (lamp_ready).
        """

    @prop(optional=True)
    async def lamp_ready(self) -> bool:
        """Whether the lamp is lit and warmed up, so that measurements can be taken."""

    @prop(optional=True)
    async def cuvette_cell_count(self) -> int:
        """Number of cell positions; cell_index counts them from 1."""

    @prop(optional=True)
    async def path_length_mm(self) -> float:
        """Light path through the sample that the absorbance values refer to; 10 for a standard cuvette."""
