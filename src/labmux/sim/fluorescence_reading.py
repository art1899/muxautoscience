"""Simulated fluorescence plate reader.

The wells hold one dye (fluorescein-like by default: excitation peak 490 nm,
emission peak 515 nm), in amounts drawn from the seeded generator as a
two-fold dilution series along every row.  The signal of a well is its dye
amount times how well the excitation and emission wavelengths hit the dye's
bands, times the detector gain, plus the plate's autofluorescence and the
excitation light that leaks through when the two wavelengths are close.

Two things change and are kept as state, not computed from the clock: the dye
left in each well, which every read bleaches a little in proportion to the
light it received, and the run counter by which a read under way notices that
``stop()`` - or another read - has ended it.  A read waits on the simulated
clock for each well, so ``time_scale`` speeds it up like every other simulated
process; it is laid out on the clock when it starts and every wait aims at its
point on that timeline, so that timers firing late in real time (very late in
simulated time when ``time_scale`` is large) do not add up well after well.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from labmux.capabilities.fluorescence_reading import FluorescenceReading, FluorescenceResult
from labmux.capabilities.types import check_wells, plate_wells, well_position
from labmux.errors import CommandStoppedError, InterlockError, InvalidParametersError
from labmux.jobs import report_progress
from labmux.sim.limits import driver_param

if TYPE_CHECKING:
    import random

    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimFluorescenceReading"]

_ROWS, _COLUMNS = 32, 48
#: A read looks this often (simulated seconds) whether something else has stopped it.
_POLL_S = 1.0
#: Highest gain the capability's parameter takes; the ceiling where nothing narrower is known.
_GAIN_SCALE_MAX = 65535.0
# Focal height (mm above the carrier) at which the optics collect the most light.
_BEST_FOCUS_MM = {"top": 9.0, "bottom": 2.0}
# Bottom optics look through the plate bottom and collect less light.
_OPTICS_EFFICIENCY = {"top": 1.0, "bottom": 0.7}


def _band(wavelength_nm: float, peak_nm: float, sigma_nm: float) -> float:
    """Height of a Gaussian band at ``wavelength_nm`` (1 at its peak)."""
    return math.exp(-0.5 * ((wavelength_nm - peak_nm) / sigma_nm) ** 2)


class SimFluorescenceReading(FluorescenceReading):
    """Simulated dual-monochromator fluorescence intensity microplate reader.

    Reads one well after the other, each in ``reader_well_move_s`` plus
    ``flash_count`` flashes of ``fluorescence_flash_s``.  RFU grow in
    proportion to the gain (100 is the reference) and saturate at
    ``fluorescence_max_rfu``, the 16-bit range of the detector's converter;
    a saturated well is reported as null.  When ``gain`` is omitted the
    reader chooses it, as most readers' "optimal gain" does: a quick pre-read
    of the chosen wells puts the brightest at 80 percent of the range; the
    result reports the gain used either way.  The highest gain the detector
    takes is ``fluorescence_max_gain``: a higher one is refused.  Without that
    option only the device's published ``limits`` apply (the core enforces
    them before a command gets here), so that a generic twin accepts exactly
    what the driver it stands in for accepts; the gain the reader chooses
    stays within either.  Monochromators cannot separate wavelengths closer
    than ``fluorescence_min_separation_nm`` (refused); an emission shorter
    than the excitation measures only background.  Every read bleaches the
    dye by ``fluorescence_bleach_per_flash`` per flash, scaled by how strongly
    the excitation light is absorbed; the wells that a cancelled or stopped
    read had got to stay bleached.  The focal height (default: the best one
    for the optics) matters: away from the best height less light is
    collected.  The reader tells whether a plate is on its carrier and
    refuses to read without one; a tray that is open is the composed
    instrument's ``door_control``.  ``stop()`` and cancelling abort the read;
    the plate stays inside.  A read that ``stop()`` - or another read started
    on the same reader - ends raises ``CommandStoppedError`` within a
    simulated second.  The reader is set up for ``plate_format``; where the device
    publishes the formats it takes (``allowed``) and that is not one of them,
    for the first of those.

    Simulation state:
        sim_reader_plate_present: whether a plate is on the carrier (shared with the other
            plate-reader mixins, so that a multimode reader has one plate).
        sim_reader_plate_format: format the reader is set up for (shared likewise).
        sim_fluorescence_dye: rows x columns grid (32 x 48) of each well's dye, in RFU at gain 100
            with both wavelengths on the dye's peaks.
        sim_fluorescence_left: same grid, fraction of the dye not yet bleached (starts at 1).
        sim_fluorescence_ex_peak_nm, sim_fluorescence_em_peak_nm: the dye's band centres.
        sim_fluorescence_run: incremented by every read and every stop; a read whose number is no
            longer current has been ended.
        sim_fluorescence_last_gain: gain of the latest completed read, or None.

    Options:
        plate_format (96): plate format the reader is set up for.
        reader_well_move_s (0.1): time to bring the next well under the optics.
        fluorescence_flash_count (25): default flashes per well.
        fluorescence_flash_s (0.01): time per flash.
        fluorescence_max_rfu (65535): detector range; values at or above it are null.
        fluorescence_max_gain (none): highest gain the detector takes; without it, the published limit.
        fluorescence_min_separation_nm (20): closest excitation and emission the optics separate.
        fluorescence_bleach_per_flash (0.0002): fraction of the dye bleached per flash at the peak.
        fluorescence_noise_rfu (5.0): read noise at 25 flashes (shot noise is added on top).
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel
        rng: random.Random

        def noise(self, sigma: float) -> float: ...

    def sim_init(self) -> None:
        self.sim_reader_plate_present = True
        self.sim_reader_plate_format = int(getattr(self.options, "plate_format", 96))
        self.sim_fluorescence_ex_peak_nm = 490.0
        self.sim_fluorescence_em_peak_nm = 515.0
        tops = [10 ** self.rng.uniform(3.0, 5.0) for _ in range(_ROWS)]
        self.sim_fluorescence_dye = [
            [top * 0.5**column * (1.0 + self.rng.gauss(0.0, 0.03)) for column in range(_COLUMNS)]
            for top in tops
        ]
        self.sim_fluorescence_left = [[1.0] * _COLUMNS for _ in range(_ROWS)]
        self.sim_fluorescence_run = 0
        self.sim_fluorescence_last_gain: float | None = None

    async def sim_stop(self) -> None:
        self.sim_fluorescence_run += 1

    async def sim_connect(self) -> None:
        takes = driver_param(self, "read_fluorescence", "plate_format").get("enum")
        if takes and self.sim_reader_plate_format not in takes:
            self.sim_reader_plate_format = int(takes[0])

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        # The required wavelengths are always there once the parameters were validated.
        if command == "read_fluorescence" and "excitation_nm" in params and "emission_nm" in params:
            self._sim_fluorescence_check(params)

    def _sim_fluorescence_check(self, params: Mapping[str, Any]) -> list[str]:
        """Refuse what the reader cannot do now; return the wells to read."""
        excitation, emission = float(params["excitation_nm"]), float(params["emission_nm"])
        separation = float(getattr(self.options, "fluorescence_min_separation_nm", 20.0))
        if abs(emission - excitation) < separation:
            raise InvalidParametersError(
                f"excitation {excitation:g} nm and emission {emission:g} nm are too close for the "
                f"monochromators to separate (at least {separation:g} nm apart)",
                hint=f"Choose an emission at least {separation:g} nm longer than the excitation, "
                "e.g. excitation 485 nm and emission 525 nm for fluorescein.",
            )
        gain = params.get("gain")
        max_gain = getattr(self.options, "fluorescence_max_gain", None)
        if gain is not None and max_gain is not None and gain > max_gain:
            raise InvalidParametersError(
                f"gain {gain:g} is above this detector's maximum of {max_gain:g}",
                hint=f"Use a gain between 0 and {max_gain:g}, or omit it to let the reader choose.",
            )
        if not self.sim_reader_plate_present:
            raise InterlockError(
                "there is no plate in the reader",
                hint="Put the plate on the reader's carrier and close the tray, then read again.",
            )
        plate_format = params.get("plate_format")
        fmt = plate_format if plate_format is not None else self.sim_reader_plate_format
        wells = params.get("wells")
        # A well listed twice is read - and bleached - once.
        return list(dict.fromkeys(check_wells(wells, fmt))) if wells is not None else plate_wells(fmt)

    def _sim_fluorescence_gain_range(self) -> tuple[float, float]:
        """Lowest and highest gain the reader may choose by itself: the option, else the published limits."""
        published = driver_param(self, "read_fluorescence", "gain")
        low = max(1.0, float(published.get("minimum", 1.0)))
        high = float(published.get("maximum", _GAIN_SCALE_MAX))
        max_gain = getattr(self.options, "fluorescence_max_gain", None)
        if max_gain is not None:
            high = min(high, float(max_gain))
        return min(low, high), high

    def sim_fluorescence_true_rfu(
        self, well: str, excitation_nm: float, emission_nm: float, gain: float, optics: str, focal_mm: float
    ) -> float:
        """Noise-free signal of ``well`` with these settings, before saturation."""
        row, column = well_position(well)
        excitation = _band(excitation_nm, self.sim_fluorescence_ex_peak_nm, 15.0)
        # Fluorescence is emitted only at wavelengths longer than the excitation.
        emission = (
            _band(emission_nm, self.sim_fluorescence_em_peak_nm, 20.0) if emission_nm > excitation_nm else 0.0
        )
        collected = _OPTICS_EFFICIENCY[optics] * math.exp(-(((focal_mm - _BEST_FOCUS_MM[optics]) / 5.0) ** 2))
        dye = self.sim_fluorescence_dye[row][column] * self.sim_fluorescence_left[row][column]
        leak = 2.0e4 * math.exp(-abs(emission_nm - excitation_nm) / 8.0)
        background = 50.0 + leak
        return (dye * excitation * emission * collected + background) * gain / 100.0

    async def read_fluorescence(
        self,
        excitation_nm: float,
        emission_nm: float,
        plate_format: int | None = None,
        wells: list[str] | None = None,
        gain: float | None = None,
        optics: str | None = None,
        focal_height_mm: float | None = None,
        flash_count: int | None = None,
    ) -> FluorescenceResult:
        """Read every chosen well at one excitation/emission pair."""
        chosen = self._sim_fluorescence_check(
            {
                "excitation_nm": excitation_nm,
                "emission_nm": emission_nm,
                "plate_format": plate_format,
                "wells": wells,
                "gain": gain,
            }
        )
        side = optics if optics is not None else "top"
        focal_mm = focal_height_mm if focal_height_mm is not None else _BEST_FOCUS_MM[side]
        flashes = (
            flash_count
            if flash_count is not None
            else max(1, int(getattr(self.options, "fluorescence_flash_count", 25)))
        )
        well_s = float(getattr(self.options, "reader_well_move_s", 0.1)) + flashes * float(
            getattr(self.options, "fluorescence_flash_s", 0.01)
        )
        max_rfu = float(getattr(self.options, "fluorescence_max_rfu", 65535.0))
        read_noise = float(getattr(self.options, "fluorescence_noise_rfu", 5.0)) * math.sqrt(25.0 / flashes)
        bleach = float(getattr(self.options, "fluorescence_bleach_per_flash", 0.0002)) * flashes
        bleach = min(1.0, bleach * _band(excitation_nm, self.sim_fluorescence_ex_peak_nm, 15.0))
        self.sim_fluorescence_run += 1
        run = self.sim_fluorescence_run
        due = self.clock.now()  # the read's timeline: each step ends at a point on the simulated clock
        if gain is None:
            # Optimal gain: a quick pre-read of the chosen wells puts the brightest at 80 % of the range.
            report_progress(0.0, "adjusting the gain")
            due += 1.0
            await self._sim_fluorescence_wait_until(
                run, due, f"0 of {len(chosen)} wells (adjusting the gain)"
            )
            brightest = max(
                self.sim_fluorescence_true_rfu(w, excitation_nm, emission_nm, 100.0, side, focal_mm)
                for w in chosen
            )
            lowest, highest = self._sim_fluorescence_gain_range()
            gain = min(highest, max(lowest, float(round(100.0 * 0.8 * max_rfu / brightest))))
        gain = float(gain)
        values: dict[str, float | None] = {}
        for count, well in enumerate(chosen):
            due += well_s
            await self._sim_fluorescence_wait_until(run, due, f"{count} of {len(chosen)} wells")
            signal = self.sim_fluorescence_true_rfu(well, excitation_nm, emission_nm, gain, side, focal_mm)
            # Shot noise grows with the square root of the signal; read noise is fixed.
            value = signal + self.noise(math.hypot(read_noise, math.sqrt(signal) * math.sqrt(25.0 / flashes)))
            values[well] = None if value >= max_rfu else round(max(0.0, value), 1)
            row, column = well_position(well)
            self.sim_fluorescence_left[row][column] *= 1.0 - bleach
            report_progress((count + 1) / len(chosen), f"{count + 1} of {len(chosen)} wells")
        self.sim_fluorescence_last_gain = gain
        return {
            "excitation_nm": float(excitation_nm),
            "emission_nm": float(emission_nm),
            "fluorescence_rfu": values,
            "gain": gain,
        }

    async def _sim_fluorescence_wait_until(self, run: int, due: float, done: str) -> None:
        """Wait until the simulated clock reads ``due``; raise if the read is stopped before that.

        ``done`` says how far the read has got ("12 of 96 wells").
        """
        waited = False
        while True:
            if self.sim_fluorescence_run != run:
                raise CommandStoppedError(
                    f"the fluorescence read was stopped after {done}",
                    hint="Something stopped the reader (a stop, or another read started on it). No values "
                    "were kept. The plate is still in the reader; read again when ready.",
                )
            left = due - self.clock.now()
            if left <= 0 and waited:
                return
            # In short stretches, so that a stop ends the command within a second however long the step.
            # Once even when the timeline is already behind the clock (a very large time_scale):
            # waiting is where a cancellation or a stop gets its turn.
            await self.clock.sleep(max(0.0, min(left, _POLL_S)))
            waited = True
