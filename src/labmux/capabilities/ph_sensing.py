"""pH measurement."""

from __future__ import annotations

from typing import Annotated, NotRequired

from typing_extensions import TypedDict

from labmux.capability import Capability, Q, command, prop, result_type
from labmux.model import Risk

__all__ = ["PhCalibration", "PhReading", "PhSensing"]


@result_type
class PhReading(TypedDict):
    """One reading of a pH meter."""

    ph: Annotated[float, Q("pH", description="The pH measured.")]
    is_stable: Annotated[bool, Q(description="Whether the meter considered the reading settled.")]
    temperature_c: NotRequired[
        Annotated[
            float | None,
            Q(description="Temperature of the liquid at the electrode, if the meter measures it."),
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
class PhCalibration(TypedDict):
    """What the calibration of a pH electrode has arrived at."""

    slope_pct: NotRequired[
        Annotated[
            float | None,
            Q(
                description="Slope of the electrode as a percentage of the ideal (Nernst) slope, if the meter reports it; a single point does not determine one."
            ),
        ]
    ]
    offset_mv: NotRequired[
        Annotated[
            float | None,
            Q(
                description="Voltage of the electrode at pH 7, where an ideal electrode gives 0, if the meter reports it."
            ),
        ]
    ]


class PhSensing(Capability):
    """Read the pH from an electrode and manage its calibration.

    ``read_ph`` is the reading to record: by default it waits for the
    electrode to settle, which after a change of liquid takes from seconds to
    a few minutes.  The ``ph`` property is the live value, settled or not,
    for watching a pH change.  The meter cannot tell what its electrode is
    in: dry, or in the wrong vessel, it still shows a number.

    Every reading is computed from the calibration, and ``calibrate_ph``
    replaces it: one call per buffer of known pH, usually two or three, with
    the electrode rinsed and moved to the next buffer in between.  A healthy
    electrode then has a slope between 95 and 105 % and an offset within
    about 30 mV of 0; values outside mean a worn or dirty electrode, or a
    wrong buffer.

    Driver authors: report a signal outside the meter's range as a
    ``DeviceError``, never as a clipped number, and a reading that does not
    settle in time as a ``CommandTimeoutError``.  Implement ``calibrate_ph``
    only where the meter can be calibrated remotely.  Then narrow
    ``buffer_ph`` to the buffers it accepts (``limits``, or ``allowed`` for a
    fixed set) and ``point_index`` to the number of points it takes; refuse -
    in ``precheck`` - a point that is neither the first nor the next; and
    store a point only when its reading has settled, so that a failed or
    cancelled call changes nothing.  ``stop()`` abandons a point that is
    being measured.
    """

    capability_id = "ph_sensing"
    capability_title = "pH Sensing"

    @command(risk=Risk.SAFE, cancellable=True)
    async def read_ph(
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
    ) -> PhReading:
        """Measure the pH of the liquid the electrode is in.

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
        checks=("The electrode is rinsed and immersed in the stated buffer",),
    )
    async def calibrate_ph(
        self,
        buffer_ph: Annotated[
            float,
            Q(ge=0, le=14, description="pH of the buffer the electrode is in, as stated on its label."),
        ],
        point_index: Annotated[
            int,
            Q(
                ge=1,
                le=5,
                description="Which point of the calibration this buffer is, counting from 1. 1 starts a new calibration; later points follow in order.",
            ),
        ] = 1,
    ) -> PhCalibration:
        """Measure the buffer the electrode is in and store it as one calibration point, taking buffer_ph as its true pH.

        A calibration is one call per buffer: point_index 1 starts a new
        calibration, which replaces the one in use, and each further point adds
        a buffer to it. All later readings are computed from it, so a wrong
        buffer_ph makes every one of them wrong. Returns when the reading has
        settled and the point is stored. If the command is cancelled or fails -
        a reading may never settle - nothing is stored and the calibration stays
        as it was. Refused when point_index is neither 1 nor the next point
        after those stored. A calibration of one point corrects the offset only
        and assumes the ideal slope.
        """

    @prop(unit="pH")
    async def ph(self) -> float:
        """The live pH reading, settled or not."""

    @prop(optional=True)
    async def ph_stable(self) -> bool:
        """Whether the live reading is settled."""

    @prop(optional=True)
    async def ph_slope_pct(self) -> float | None:
        """Slope of the electrode from the calibration in use, as a percentage of the ideal (Nernst) slope; null when no calibration has determined it."""

    @prop(optional=True)
    async def ph_offset_mv(self) -> float | None:
        """Voltage of the electrode at pH 7 from the calibration in use, ideally 0; null when it has not been calibrated."""
