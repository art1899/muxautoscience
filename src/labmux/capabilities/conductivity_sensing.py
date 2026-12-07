"""Conductivity measurement."""

from __future__ import annotations

from typing import Annotated, NotRequired

from typing_extensions import TypedDict

from labmux.capability import Capability, Q, command, prop, result_type
from labmux.model import Risk

__all__ = ["ConductivityCalibration", "ConductivityReading", "ConductivitySensing"]


@result_type
class ConductivityReading(TypedDict):
    """One reading of a conductivity meter."""

    conductivity_ms_cm: Annotated[
        float,
        Q(
            description="The conductivity measured; converted to the meter's reference temperature, usually 25 degC, where the meter compensates."
        ),
    ]
    is_stable: Annotated[bool, Q(description="Whether the meter considered the reading settled.")]
    temperature_c: NotRequired[
        Annotated[
            float | None, Q(description="Temperature of the liquid at the probe, if the meter measures it.")
        ]
    ]
    calibration_valid: NotRequired[
        Annotated[
            bool | None,
            Q(
                description="Whether the meter's calibration is still valid, if it keeps track; false when it is missing or has expired."
            ),
        ]
    ]


@result_type
class ConductivityCalibration(TypedDict):
    """What the calibration of a conductivity probe has arrived at."""

    cell_constant_per_cm: NotRequired[
        Annotated[
            float | None,
            Q(description="The new cell constant of the probe, if the meter reports it."),
        ]
    ]


class ConductivitySensing(Capability):
    """Read the conductivity of a liquid from a probe and manage its calibration.

    ``read_conductivity`` is the reading to record: by default it waits for
    the probe to settle.  The ``conductivity_ms_cm`` property is the live
    value, settled or not, for watching a conductivity change.  Everything
    here is in mS/cm, while meters and bottles of standard are often labelled
    in uS/cm: 1413 uS/cm is 1.413 mS/cm.  Conductivity rises by about 2 % per
    degC, so most meters convert what they measure to a reference
    temperature, usually 25 degC, and report that.  The meter cannot tell
    what its probe is in: hanging in air, it reads close to 0.

    Every reading is computed with the probe's cell constant, and
    ``calibrate_conductivity`` replaces it, from a measurement of a standard
    solution of known conductivity.

    Driver authors: convert whatever unit the instrument reports to mS/cm -
    many change between uS/cm and mS/cm with the range - and report a reading
    outside the measuring range as a ``DeviceError``, never as a clipped
    number, and one that does not settle in time as a
    ``CommandTimeoutError``.  Implement ``calibrate_conductivity`` only where
    the meter can be calibrated remotely.  Then narrow ``standard_ms_cm`` to
    the standards it accepts (``limits``, or ``allowed`` for a fixed set),
    and store the new cell constant only when the reading has settled, so
    that a failed or cancelled call changes nothing.  ``stop()`` abandons a
    calibration that is being measured.
    """

    capability_id = "conductivity_sensing"

    @command(risk=Risk.SAFE, cancellable=True)
    async def read_conductivity(
        self,
        stable_only: Annotated[
            bool,
            Q(
                description="Wait for a settled reading. With false, the current value is returned at once, settled or not."
            ),
        ] = True,
        timeout_s: Annotated[
            float, Q(gt=0, le=600, description="Give up waiting for a settled reading after this long.")
        ] = 60.0,
    ) -> ConductivityReading:
        """Measure the conductivity of the liquid the probe is in.

        Returns when the reading has settled, or at once with stable_only false.
        If it has not settled within timeout_s the command fails with a timeout
        error rather than return an unsettled value. Cancelling abandons the
        wait. A missing or expired calibration does not prevent the reading:
        where the meter keeps track, the result then has calibration_valid
        false.
        """

    @command(
        risk=Risk.MODERATE,
        long_running=True,
        optional=True,
        checks=("The probe is rinsed and immersed in the stated standard",),
    )
    async def calibrate_conductivity(
        self,
        standard_ms_cm: Annotated[
            float,
            Q(
                gt=0,
                le=2000,
                description="Conductivity of the standard the probe is in, as stated on its label for the meter's reference temperature (usually 25 degC); 1413 uS/cm is 1.413.",
            ),
        ],
    ) -> ConductivityCalibration:
        """Measure the standard the probe is in and set the cell constant from it, taking standard_ms_cm as its true conductivity.

        The new cell constant replaces the one in use. All later readings are
        computed with it, so a wrong standard_ms_cm makes every one of them
        wrong. Returns when the reading has settled and the cell constant is
        stored. If the command is cancelled or fails - a reading may never
        settle - nothing is stored and the calibration stays as it was.
        """

    @prop
    async def conductivity_ms_cm(self) -> float:
        """The live conductivity reading, settled or not."""

    @prop(optional=True)
    async def conductivity_stable(self) -> bool:
        """Whether the live reading is settled."""

    @prop(optional=True)
    async def cell_constant_per_cm(self) -> float | None:
        """Cell constant that readings are computed with, from the last calibration or as set at the meter; null when none is set."""
