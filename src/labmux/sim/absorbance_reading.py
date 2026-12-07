"""Simulated absorbance plate reader.

The plate in the reader is a grid of wells, each holding a dye whose
absorbance band has the same shape in every well and a height drawn from the
seeded generator: every row is a two-fold dilution series from left to right,
starting at a different height, so a read shows the structure a real assay
plate has (not white noise).  The polystyrene of the plate absorbs strongly in
the UV and a little everywhere, and the water absorbs near 977 nm in
proportion to the depth of the liquid; both are part of every raw value, as
on a real reader.

A read visits the wells one after the other at each wavelength in turn,
waiting on the simulated clock for the plate to move, settle and be flashed.
The read is laid out on the simulated clock when it starts, and every wait
aims at its point on that timeline: a timer that fires a little late in real
time is very late in simulated time when ``time_scale`` is large, and waits
that each ran "for so many seconds" would add those delays up, well after
well.  Nothing evolves between reads, so the model needs no time integration;
the only state that changes is the run counter by which a read under way
notices that ``stop()`` - or another read - has ended it.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from labmux.capabilities.absorbance_reading import AbsorbanceReading, AbsorbanceReadout, AbsorbanceResult
from labmux.capabilities.types import check_wells, plate_wells, well_position
from labmux.errors import CommandStoppedError, InterlockError
from labmux.jobs import report_progress
from labmux.sim.limits import driver_param

if TYPE_CHECKING:
    import random

    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimAbsorbanceReading"]

# The largest plate (1536 wells) has 32 rows and 48 columns.
_ROWS, _COLUMNS = 32, 48
#: A read looks this often (simulated seconds) whether something else has stopped it.
_POLL_S = 1.0


def _plate_od(wavelength_nm: float) -> float:
    """Absorbance of an empty polystyrene plate bottom: flat in the visible, opaque deep in the UV."""
    return 0.045 + 3.0 * math.exp(-(wavelength_nm - 230.0) / 25.0)


def _water_od_per_mm(wavelength_nm: float) -> float:
    """Absorbance of one millimetre of water: the overtone band near 977 nm that readers use for path checks.

    Water absorbs about 0.18 per centimetre there (the constant of the usual path-length correction).
    """
    return 0.018 * math.exp(-(((wavelength_nm - 977.0) / 30.0) ** 2))


class SimAbsorbanceReading(AbsorbanceReading):
    """Simulated monochromator-based absorbance microplate reader.

    Each well is read in ``reader_well_move_s`` (move) plus the settle time
    plus ``flash_count`` flashes of ``absorbance_flash_s`` each; changing the
    wavelength takes ``absorbance_wavelength_change_s``.  With the defaults a
    96-well plate takes about half a minute per wavelength, typical of a
    filter or monochromator reader.  The dye's band peaks at
    ``sim_absorbance_peak_nm``; the value of a well at that peak, above the
    plate and the water, is ``sim_absorbance_od[row][column]``.  Noise is about
    0.002 OD plus 0.5 percent of the value at 25 flashes, and falls with the
    square root of the number of flashes.  A well above ``reader_max_od``
    total is reported as null, as readers flag over-range wells.  The reader
    tells whether a plate is on its carrier (``sim_reader_plate_present``)
    and refuses to read without one; a tray that is open is the composed
    instrument's ``door_control`` and its ``precheck``.  ``stop()`` and
    cancelling abort the read; the plate stays inside.  A read that
    ``stop()`` - or another read started on the same reader - ends raises
    ``CommandStoppedError`` within a simulated second.  The reader is set up for
    ``plate_format``; where the device publishes the formats it takes
    (``allowed``) and that is not one of them, for the first of those.

    Simulation state:
        sim_reader_plate_present: whether a plate is on the carrier (shared with the other
            plate-reader mixins, so that a multimode reader has one plate).
        sim_reader_plate_format: format the reader is set up for (shared likewise).
        sim_absorbance_od: rows x columns grid (32 x 48) of each well's dye absorbance at the peak.
        sim_absorbance_peak_nm, sim_absorbance_band_nm: centre and width (sigma) of the dye's band.
        sim_absorbance_run: incremented by every read and every stop; a read whose number is no
            longer current has been ended.
        sim_absorbance_reads: completed reads.

    Options:
        plate_format (96): plate format the reader is set up for.
        reader_well_move_s (0.1): time to bring the next well into the beam.
        reader_liquid_depth_mm (5.6): depth of liquid in the wells (200 uL in a 96-well plate).
        reader_max_od (4.0): photometric range; higher totals are reported as null.
        absorbance_flash_count (25), absorbance_settle_s (0.0): defaults of the read parameters.
        absorbance_flash_s (0.01): time per flash.
        absorbance_wavelength_change_s (0.5): time to move the monochromator.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel
        rng: random.Random

        def noise(self, sigma: float) -> float: ...

    def sim_init(self) -> None:
        self.sim_reader_plate_present = True
        self.sim_reader_plate_format = int(getattr(self.options, "plate_format", 96))
        self.sim_absorbance_peak_nm = 450.0
        self.sim_absorbance_band_nm = 40.0
        tops = [self.rng.uniform(0.4, 4.5) for _ in range(_ROWS)]
        # Two-fold dilution along each row, with a few percent of pipetting scatter per well.
        self.sim_absorbance_od = [
            [top * 0.5**column * (1.0 + self.rng.gauss(0.0, 0.03)) for column in range(_COLUMNS)]
            for top in tops
        ]
        self.sim_absorbance_run = 0
        self.sim_absorbance_reads = 0

    async def sim_stop(self) -> None:
        self.sim_absorbance_run += 1

    async def sim_connect(self) -> None:
        takes = driver_param(self, "read_absorbance", "plate_format").get("enum")
        if takes and self.sim_reader_plate_format not in takes:
            self.sim_reader_plate_format = int(takes[0])

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command == "read_absorbance":
            self._sim_absorbance_wells(params.get("plate_format"), params.get("wells"))

    def _sim_absorbance_wells(self, plate_format: int | None, wells: list[str] | None) -> list[str]:
        """The wells to read, after checking that there is a plate and that it has them."""
        if not self.sim_reader_plate_present:
            raise InterlockError(
                "there is no plate in the reader",
                hint="Put the plate on the reader's carrier and close the tray, then read again.",
            )
        fmt = plate_format if plate_format is not None else self.sim_reader_plate_format
        # A well listed twice is read once.
        return list(dict.fromkeys(check_wells(wells, fmt))) if wells is not None else plate_wells(fmt)

    def sim_absorbance_true_od(self, well: str, wavelength_nm: float) -> float:
        """Noise-free raw absorbance of ``well`` at ``wavelength_nm``: plate + water + dye."""
        row, column = well_position(well)
        depth_mm = float(getattr(self.options, "reader_liquid_depth_mm", 5.6))
        band = math.exp(
            -0.5 * ((wavelength_nm - self.sim_absorbance_peak_nm) / self.sim_absorbance_band_nm) ** 2
        )
        return (
            _plate_od(wavelength_nm)
            + _water_od_per_mm(wavelength_nm) * depth_mm
            + self.sim_absorbance_od[row][column] * band
        )

    async def read_absorbance(
        self,
        wavelengths_nm: list[float],
        plate_format: int | None = None,
        wells: list[str] | None = None,
        flash_count: int | None = None,
        settle_time_s: float | None = None,
    ) -> AbsorbanceResult:
        """Read every chosen well at each wavelength in turn."""
        chosen = self._sim_absorbance_wells(plate_format, wells)
        flashes = (
            flash_count
            if flash_count is not None
            else max(1, int(getattr(self.options, "absorbance_flash_count", 25)))
        )
        settle_s = (
            settle_time_s
            if settle_time_s is not None
            else float(getattr(self.options, "absorbance_settle_s", 0.0))
        )
        well_s = (
            float(getattr(self.options, "reader_well_move_s", 0.1))
            + settle_s
            + flashes * float(getattr(self.options, "absorbance_flash_s", 0.01))
        )
        change_s = float(getattr(self.options, "absorbance_wavelength_change_s", 0.5))
        max_od = float(getattr(self.options, "reader_max_od", 4.0))
        precision = math.sqrt(25.0 / flashes)
        self.sim_absorbance_run += 1
        run = self.sim_absorbance_run
        total = len(chosen) * len(wavelengths_nm)
        readings: list[AbsorbanceReadout] = []
        due = self.clock.now()  # the read's timeline: each step ends at a point on the simulated clock
        for index, wavelength in enumerate(wavelengths_nm):
            due += change_s
            await self._sim_absorbance_wait_until(run, due, f"{index * len(chosen)} of {total} readings")
            values: dict[str, float | None] = {}
            for count, well in enumerate(chosen):
                due += well_s
                done_s = f"{index * len(chosen) + count} of {total} readings"
                await self._sim_absorbance_wait_until(run, due, done_s)
                true_od = self.sim_absorbance_true_od(well, wavelength)
                value = true_od + self.noise((0.002 + 0.005 * true_od) * precision)
                values[well] = None if value > max_od else round(value, 4)
                done = index * len(chosen) + count + 1
                report_progress(done / total, f"{wavelength:g} nm: {count + 1} of {len(chosen)} wells")
            readings.append({"wavelength_nm": float(wavelength), "absorbance_au": values})
        self.sim_absorbance_reads += 1
        return {"readings": readings}

    async def _sim_absorbance_wait_until(self, run: int, due: float, done: str) -> None:
        """Wait until the simulated clock reads ``due``; raise if the read is stopped before that.

        ``done`` says how far the read has got ("12 of 96 wells").
        """
        waited = False
        while True:
            if self.sim_absorbance_run != run:
                raise CommandStoppedError(
                    f"the absorbance read was stopped after {done}",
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
