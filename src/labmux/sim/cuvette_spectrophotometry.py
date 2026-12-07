"""Simulated UV-Vis spectrophotometer with a cell changer.

Each cell position holds a cuvette of the same solvent; cell 1 holds the
solvent alone (the blank) and the others a sample whose spectrum has the same
shape - a UV band at 260 nm and a visible band drawn from the seeded
generator - at heights drawn from the generator too.  The instrument measures
the attenuation of the beam by the cell, its windows and its contents
against the empty beam (``sim_cuvette_raw_au``), and reports the difference
between that and the stored blank, so a blank taken with a sample in the beam
shifts every later value exactly as on a real instrument.

The lamp's warm-up is computed from the simulated clock (it was lit at
``sim_cuvette_lamp_lit_at``); a measurement waits on the clock for the cell
changer, the grating and, for a scan, the scan speed.  It is laid out on the
clock when it starts and every wait aims at its point on that timeline, so
that timers firing late in real time (very late in simulated time when
``time_scale`` is large) do not add up over the points of a scan.  The stored
blank lives in the instrument: a restart (a new device) discards it, a
reconnect does not.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from labmux.capabilities.cuvette_spectrophotometry import CuvetteSpectrophotometry, Spectrum
from labmux.errors import CommandStoppedError, InterlockError, InvalidParametersError
from labmux.jobs import report_progress
from labmux.sim.limits import driver_param

if TYPE_CHECKING:
    import random

    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimCuvetteSpectrophotometry"]

# Absorbance of a quartz cell's windows and reflections, which only a blank removes.
_CELL_AU = 0.06
# Most points one scan may have.
_MAX_POINTS = 10_001
#: Floor for the scan speed taken from the options, so that a zero cannot divide.
_TINY = 1e-9
#: A measurement looks this often (simulated seconds) whether something else has stopped it.
_POLL_S = 1.0
#: Cell positions the capability's ``cell_index`` can name; the model has a cuvette for each.
_CELLS = 64
#: Positions of the cell changer where neither the options nor the published limits say.
_DEFAULT_CELLS = 8
#: Range that a blank is scanned over where the options name none: a deuterium/tungsten UV-Vis instrument.
_DEFAULT_RANGE_NM = (190.0, 1100.0)


def _solvent_au(wavelength_nm: float) -> float:
    """Absorbance of an aqueous buffer in a 10 mm cell: nothing in the visible, a steep UV cut-off."""
    return 0.04 * math.exp(-(wavelength_nm - 190.0) / 12.0)


def _band(wavelength_nm: float, peak_nm: float, sigma_nm: float) -> float:
    return math.exp(-0.5 * ((wavelength_nm - peak_nm) / sigma_nm) ** 2)


class SimCuvetteSpectrophotometry(CuvetteSpectrophotometry):
    """Simulated double-beam UV-Vis spectrophotometer with an eight-position cell changer.

    The deuterium/tungsten lamps were lit long before the session (labs leave
    them on), so ``lamp_ready`` is true from the start; with
    ``cuvette_cold_start`` the lamps light when the device is created and need
    ``cuvette_lamp_warmup_s`` (15 minutes, typical of a deuterium lamp) before
    anything is measured.  Measurements are refused until then.  Moving to
    another cell takes ``cuvette_cell_move_s``; each wavelength of
    ``measure_absorbance`` takes ``cuvette_point_s``; a scan runs at
    ``cuvette_scan_nm_s``.  ``measure_blank`` scans the whole range of the
    instrument, so it serves any later measurement, and takes about a minute
    and a half.  Values whose total attenuation is above ``cuvette_max_au``
    (stray-light limit) are reported as null, and so are values at
    wavelengths where the stored blank was above it.  Without a current blank the
    values are against the empty beam and include the cell and the solvent,
    and ``blank_valid`` is false.  Cell positions above the changer's count
    are refused, and so are wavelengths outside ``cuvette_min_nm`` to
    ``cuvette_max_nm`` where those options are given.  Without them only the
    device's published ``limits`` apply (the core enforces them before a
    command gets here), and without ``cuvette_cell_count`` the changer has as
    many positions as the published ``cell_index`` allows (8 where that was
    not narrowed) - so that a generic twin accepts exactly what the driver it
    stands in for accepts.  ``stop()`` and cancelling abort a measurement and
    leave the lamps on; an aborted blank keeps the previous one.  A
    measurement that ``stop()`` - or another measurement started on the same
    instrument - ends raises ``CommandStoppedError`` within a simulated second.
    A sample compartment that is open is the composed instrument's
    ``door_control`` and its ``precheck``.

    Simulation state:
        sim_cuvette_sample_au: per cell position that ``cell_index`` can name (64; index 0 is
            cell 1), height of the sample's UV band in a 10 mm cell (0: the solvent alone, as in
            cell 1); the values scale with ``cuvette_path_length_mm``, as Beer-Lambert says.
        sim_cuvette_visible_peak_nm, sim_cuvette_visible_ratio: the sample's visible band.
        sim_cuvette_blank_sample_au: what cell held when the blank was taken (its sample_au),
            or None when there is no current blank; set None to simulate a new lamp.
        sim_cuvette_lamp_lit_at: simulated time the lamps were lit (s).
        sim_cuvette_cell_in_beam: cell position in the beam, counting from 1.
        sim_cuvette_run: incremented by every measurement and every stop; a measurement whose
            number is no longer current has been ended.

    Options:
        cuvette_cell_count (none): positions of the cell changer; without it, what the published
            ``cell_index`` allows, or 8.
        cuvette_path_length_mm (10.0): path length of the cells.
        cuvette_min_nm (none), cuvette_max_nm (none): wavelength range of the lamps and detector;
            wavelengths outside are refused, and the blank is scanned over it (190 to 1100 nm
            where an end is not given).
        cuvette_lamp_warmup_s (900.0): warm-up time of the lamps.
        cuvette_cold_start (False): light the lamps when the device is created instead of long before.
        cuvette_cell_move_s (1.0), cuvette_point_s (0.5), cuvette_scan_nm_s (10.0): timing.
        cuvette_max_au (4.0): photometric range.
        cuvette_noise_au (0.0005): noise of a reading at low absorbance.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel
        rng: random.Random

        def noise(self, sigma: float) -> float: ...

    def sim_init(self) -> None:
        self.sim_cuvette_sample_au = [0.0] + [self.rng.uniform(0.1, 1.5) for _ in range(_CELLS - 1)]
        self.sim_cuvette_visible_peak_nm = self.rng.uniform(450.0, 650.0)
        self.sim_cuvette_visible_ratio = self.rng.uniform(0.2, 0.8)
        self.sim_cuvette_blank_sample_au: float | None = None
        warmup = float(getattr(self.options, "cuvette_lamp_warmup_s", 900.0))
        cold = bool(getattr(self.options, "cuvette_cold_start", False))
        self.sim_cuvette_lamp_lit_at = self.clock.now() - (0.0 if cold else warmup)
        self.sim_cuvette_cell_in_beam = 1
        self.sim_cuvette_run = 0

    async def sim_stop(self) -> None:
        # Abort whatever is under way; the lamps stay on.
        self.sim_cuvette_run += 1

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command == "measure_blank":
            self._sim_cuvette_check(params.get("cell_index", 1), [])
        elif command == "measure_absorbance":
            self._sim_cuvette_check(params.get("cell_index", 1), list(params.get("wavelengths_nm", [])))
        elif command == "measure_spectrum" and "start_nm" in params and "end_nm" in params:
            self._sim_cuvette_scan_points(params["start_nm"], params["end_nm"], params.get("step_nm", 1.0))
            self._sim_cuvette_check(params.get("cell_index", 1), [params["start_nm"], params["end_nm"]])

    # -- the model -------------------------------------------------------------

    def sim_cuvette_lamp_ready(self) -> bool:
        """Whether the lamps have warmed up."""
        warmup = float(getattr(self.options, "cuvette_lamp_warmup_s", 900.0))
        return self.clock.now() - self.sim_cuvette_lamp_lit_at >= warmup

    def sim_cuvette_raw_au(
        self, cell_index: int, wavelength_nm: float, sample_au: float | None = None
    ) -> float:
        """Noise-free attenuation of the beam by a cell and its contents, against the empty beam."""
        height = self.sim_cuvette_sample_au[cell_index - 1] if sample_au is None else sample_au
        shape = _band(wavelength_nm, 260.0, 20.0) + self.sim_cuvette_visible_ratio * _band(
            wavelength_nm, self.sim_cuvette_visible_peak_nm, 35.0
        )
        # Beer-Lambert: what the liquid absorbs grows with the path through it; the windows do not.
        path = float(getattr(self.options, "cuvette_path_length_mm", 10.0)) / 10.0
        return _CELL_AU + (_solvent_au(wavelength_nm) + height * shape) * path

    def _sim_cuvette_cells(self) -> int:
        """Number of positions of the cell changer: the option, else what the published limits allow."""
        given = getattr(self.options, "cuvette_cell_count", None)
        if given is not None:
            return max(1, min(_CELLS, int(given)))
        published = min(
            int(driver_param(self, command, "cell_index").get("maximum", _CELLS))
            for command in ("measure_blank", "measure_absorbance", "measure_spectrum")
        )
        return published if 1 <= published < _CELLS else _DEFAULT_CELLS

    def _sim_cuvette_range(self) -> tuple[float | None, float | None]:
        """The wavelength range the options give this instrument; None for an end they leave open."""
        low = getattr(self.options, "cuvette_min_nm", None)
        high = getattr(self.options, "cuvette_max_nm", None)
        return (None if low is None else float(low), None if high is None else float(high))

    def _sim_cuvette_check(self, cell_index: int, wavelengths_nm: list[float]) -> None:
        count = self._sim_cuvette_cells()
        if cell_index > count:
            raise InvalidParametersError(
                f"there is no cell position {cell_index}; the cell changer has {count}",
                hint=f"Use a cell_index from 1 to {count} (cuvette_cell_count).",
            )
        low, high = self._sim_cuvette_range()
        outside = [
            w for w in wavelengths_nm if (low is not None and w < low) or (high is not None and w > high)
        ]
        if outside:
            if low is not None and high is not None:
                reach = f"between {low:g} and {high:g} nm"
            elif low is not None:
                reach = f"at {low:g} nm or above"
            else:
                reach = f"at {high:g} nm or below"
            raise InvalidParametersError(
                f"{outside[0]:g} nm is outside this instrument's range: it measures {reach}",
                hint=f"Measure {reach}.",
            )
        if not self.sim_cuvette_lamp_ready():
            warmup = float(getattr(self.options, "cuvette_lamp_warmup_s", 900.0))
            left = self.sim_cuvette_lamp_lit_at + warmup - self.clock.now()
            raise InterlockError(
                f"the lamp is still warming up ({left:.0f} s to go)",
                hint="Wait until lamp_ready is true, then measure; values taken earlier would drift.",
            )

    def _sim_cuvette_scan_points(self, start_nm: float, end_nm: float, step_nm: float) -> list[float]:
        if end_nm <= start_nm:
            raise InvalidParametersError(
                f"a scan must run upwards: end_nm ({end_nm:g}) is not above start_nm ({start_nm:g})",
                hint="Give the shorter wavelength as start_nm and the longer as end_nm.",
            )
        count = math.floor((end_nm - start_nm) / step_nm + 1e-9) + 1
        if count > _MAX_POINTS:
            raise InvalidParametersError(
                f"a scan from {start_nm:g} to {end_nm:g} nm every {step_nm:g} nm has {count} points; "
                f"the instrument takes at most {_MAX_POINTS}",
                hint="Use a larger step_nm or a shorter range.",
            )
        return [round(start_nm + i * step_nm, 6) for i in range(count)]

    def _sim_cuvette_values(self, cell_index: int, wavelengths_nm: list[float]) -> Spectrum:
        """Readings of the cell at each wavelength, against the stored blank where there is one."""
        max_au = float(getattr(self.options, "cuvette_max_au", 4.0))
        sigma = float(getattr(self.options, "cuvette_noise_au", 0.0005))
        blank = self.sim_cuvette_blank_sample_au
        values: list[float | None] = []
        for wavelength in wavelengths_nm:
            raw = self.sim_cuvette_raw_au(cell_index, wavelength)
            reference = self.sim_cuvette_raw_au(cell_index, wavelength, blank) if blank is not None else 0.0
            # Too little light got through the sample - or got through the blank, which then is
            # no reference at this wavelength: out of the photometric range either way.
            if raw > max_au or reference > max_au:
                values.append(None)
                continue
            # Noise grows with the absorbance: less light reaches the detector.
            values.append(round(raw - reference + self.noise(sigma * 10 ** (raw / 2)), 5))
        return {
            "wavelengths_nm": [float(w) for w in wavelengths_nm],
            "absorbance_au": values,
            "blank_valid": blank is not None,
        }

    async def _sim_cuvette_wait_until(self, run: int, due: float, where: str) -> None:
        """Wait until the simulated clock reads ``due``; raise if the measurement is stopped before that.

        ``where`` says how far the measurement has got ("after 2 of 5 wavelengths").
        """
        waited = False
        while True:
            if self.sim_cuvette_run != run:
                raise CommandStoppedError(
                    f"the measurement was stopped {where}",
                    hint="Something stopped the instrument (a stop, or another measurement started on "
                    "it). Nothing was measured or stored; the lamp is still on. Measure again when ready.",
                )
            left = due - self.clock.now()
            if left <= 0 and waited:
                return
            # In short stretches, so that a stop ends the command within a second however long the step.
            # Once even when the timeline is already behind the clock (a very large time_scale):
            # waiting is where a cancellation or a stop gets its turn.
            await self.clock.sleep(max(0.0, min(left, _POLL_S)))
            waited = True

    async def _sim_cuvette_move_to(self, run: int, cell_index: int, due: float) -> float:
        """Bring ``cell_index`` into the beam; returns the point on the timeline at which it is there."""
        if cell_index != self.sim_cuvette_cell_in_beam:
            due += float(getattr(self.options, "cuvette_cell_move_s", 1.0))
            await self._sim_cuvette_wait_until(run, due, f"while cell {cell_index} moved into the beam")
            self.sim_cuvette_cell_in_beam = cell_index
        return due

    async def _sim_cuvette_scan(
        self, run: int, start_nm: float, end_nm: float, what: str, due: float
    ) -> None:
        """Wait for the grating to sweep from ``start_nm`` to ``end_nm``, reporting progress."""
        speed = max(_TINY, float(getattr(self.options, "cuvette_scan_nm_s", 10.0)))
        duration = (end_nm - start_nm) / speed
        steps = max(1, min(50, math.ceil(duration)))
        for step in range(steps):
            reached = start_nm + step / steps * (end_nm - start_nm)
            where = f"at {reached:.0f} nm of the {what} scan from {start_nm:g} to {end_nm:g} nm"
            await self._sim_cuvette_wait_until(run, due + duration * (step + 1) / steps, where)
            done = (step + 1) / steps
            report_progress(done, f"{what}: {start_nm + done * (end_nm - start_nm):.0f} nm")

    # -- commands and properties ----------------------------------------------

    async def measure_blank(self, cell_index: int = 1) -> None:
        """Scan the blank over the whole range and store it; an aborted blank stores nothing."""
        self._sim_cuvette_check(cell_index, [])
        self.sim_cuvette_run += 1
        run = self.sim_cuvette_run
        due = await self._sim_cuvette_move_to(run, cell_index, self.clock.now())
        low, high = self._sim_cuvette_range()
        low = _DEFAULT_RANGE_NM[0] if low is None else low
        high = max(low, _DEFAULT_RANGE_NM[1] if high is None else high)
        await self._sim_cuvette_scan(run, low, high, "blank", due)
        self.sim_cuvette_blank_sample_au = self.sim_cuvette_sample_au[cell_index - 1]

    async def measure_absorbance(self, wavelengths_nm: list[float], cell_index: int = 1) -> Spectrum:
        """Measure the cell at each wavelength, in the order asked."""
        self._sim_cuvette_check(cell_index, wavelengths_nm)
        self.sim_cuvette_run += 1
        run = self.sim_cuvette_run
        due = await self._sim_cuvette_move_to(run, cell_index, self.clock.now())
        point_s = float(getattr(self.options, "cuvette_point_s", 0.5))
        for count, wavelength in enumerate(wavelengths_nm):
            due += point_s
            await self._sim_cuvette_wait_until(
                run, due, f"after {count} of {len(wavelengths_nm)} wavelengths"
            )
            report_progress((count + 1) / len(wavelengths_nm), f"{wavelength:g} nm")
        return self._sim_cuvette_values(cell_index, wavelengths_nm)

    async def measure_spectrum(
        self, start_nm: float, end_nm: float, step_nm: float = 1.0, cell_index: int = 1
    ) -> Spectrum:
        """Scan the cell from ``start_nm`` up to ``end_nm``."""
        points = self._sim_cuvette_scan_points(start_nm, end_nm, step_nm)
        self._sim_cuvette_check(cell_index, [start_nm, end_nm])
        self.sim_cuvette_run += 1
        run = self.sim_cuvette_run
        due = await self._sim_cuvette_move_to(run, cell_index, self.clock.now())
        await self._sim_cuvette_scan(run, start_nm, end_nm, "spectrum", due)
        return self._sim_cuvette_values(cell_index, points)

    async def lamp_ready(self) -> bool:
        return self.sim_cuvette_lamp_ready()

    async def cuvette_cell_count(self) -> int:
        return self._sim_cuvette_cells()

    async def path_length_mm(self) -> float:
        return float(getattr(self.options, "cuvette_path_length_mm", 10.0))
