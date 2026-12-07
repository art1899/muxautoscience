"""Simulated luminescence plate reader.

The wells hold a glow-type luciferase reaction that started when the
substrate was added (``sim_luminescence_started_at``) and fades
exponentially with a half-life of ``luminescence_half_life_s``.  The light a
well gives off is its starting rate times that decay; the counts collected in
one integration window are the exact integral of the decaying rate over the
window, computed in closed form.  So the wells read last - and every well of
a later read - are dimmer, as the capability says.

A read is laid out on the simulated clock when it starts: well *n* is
integrated from a fixed point of that timeline, whenever the command that
waits for it happens to wake up.  A timer that fires a little late in real
time is very late in simulated time when ``time_scale`` is large; were each
window taken from the moment the command woke up, the glow would seem to fade
faster the faster the simulation runs.  With the windows on the timeline the
values depend on when the read started and on nothing else, at any
``time_scale``.

Starting rates are drawn from the seeded generator as a two-fold dilution
series along each row.  The noise is photon counting noise (the square root
of the counts) plus the detector's dark counts.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from labmux.capabilities.luminescence_reading import LuminescenceReading, LuminescenceResult
from labmux.capabilities.types import check_wells, plate_wells, well_position
from labmux.errors import CommandStoppedError, InterlockError
from labmux.jobs import report_progress
from labmux.sim.limits import driver_param

if TYPE_CHECKING:
    import random

    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimLuminescenceReading"]

_ROWS, _COLUMNS = 32, 48
#: A read looks this often (simulated seconds) whether something else has stopped it.
_POLL_S = 1.0
#: Floor for the half-life taken from the options, so that a zero cannot divide.
_TINY = 1e-9
# Focal height (mm above the carrier) at which the detector collects the most light.
_BEST_FOCUS_MM = 9.0


class SimLuminescenceReading(LuminescenceReading):
    """Simulated photon-counting luminescence microplate reader.

    Each well is brought to the detector in ``reader_well_move_s`` and its
    light collected for ``integration_time_s``; the reported RLU are the
    counts collected in that time (so they grow with the integration time),
    including ``luminescence_dark_cps`` dark counts per second.  A well whose
    counts reach ``luminescence_saturation_counts`` saturates the counter and
    is reported as null.  The focal height changes how much light reaches the
    detector, a little: the best is 9 mm, and the default.  The reader tells
    whether a plate is on its carrier and refuses to read without one; a tray
    that is open is the composed instrument's ``door_control``.  ``stop()``
    and cancelling abort the read; the plate stays inside.  A read that
    ``stop()`` - or another read started on the same reader - ends raises
    ``CommandStoppedError`` within a simulated second.  Nothing is shone on the
    wells, so reading does not change them - only time does.  The reader is
    set up for ``plate_format``; where the device publishes the formats it
    takes (``allowed``) and that is not one of them, for the first of those.

    Simulation state:
        sim_reader_plate_present: whether a plate is on the carrier (shared with the other
            plate-reader mixins, so that a multimode reader has one plate).
        sim_reader_plate_format: format the reader is set up for (shared likewise).
        sim_luminescence_rate_cps: rows x columns grid (32 x 48) of each well's light at the start
            of the reaction, in counts per second at the detector.
        sim_luminescence_started_at: simulated time the reaction started (s); set it to "add substrate".
        sim_luminescence_run: incremented by every read and every stop; a read whose number is no
            longer current has been ended.

    Options:
        plate_format (96): plate format the reader is set up for.
        reader_well_move_s (0.1): time to bring the next well to the detector.
        luminescence_half_life_s (1800.0): half-life of the glow (a flash assay is seconds).
        luminescence_dark_cps (20.0): dark counts per second of the detector.
        luminescence_saturation_counts (1e8): counts at which the counter saturates.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel
        rng: random.Random

        def noise(self, sigma: float) -> float: ...

    def sim_init(self) -> None:
        self.sim_reader_plate_present = True
        self.sim_reader_plate_format = int(getattr(self.options, "plate_format", 96))
        tops = [10 ** self.rng.uniform(3.0, 6.3) for _ in range(_ROWS)]
        self.sim_luminescence_rate_cps = [
            [top * 0.5**column * (1.0 + self.rng.gauss(0.0, 0.03)) for column in range(_COLUMNS)]
            for top in tops
        ]
        self.sim_luminescence_started_at = self.clock.now()
        self.sim_luminescence_run = 0

    async def sim_stop(self) -> None:
        self.sim_luminescence_run += 1

    async def sim_connect(self) -> None:
        takes = driver_param(self, "read_luminescence", "plate_format").get("enum")
        if takes and self.sim_reader_plate_format not in takes:
            self.sim_reader_plate_format = int(takes[0])

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command == "read_luminescence":
            self._sim_luminescence_wells(params.get("plate_format"), params.get("wells"))

    def _sim_luminescence_wells(self, plate_format: int | None, wells: list[str] | None) -> list[str]:
        if not self.sim_reader_plate_present:
            raise InterlockError(
                "there is no plate in the reader",
                hint="Put the plate on the reader's carrier and close the tray, then read again.",
            )
        fmt = plate_format if plate_format is not None else self.sim_reader_plate_format
        # A well listed twice is read once.
        return list(dict.fromkeys(check_wells(wells, fmt))) if wells is not None else plate_wells(fmt)

    def sim_luminescence_true_counts(
        self, well: str, start: float, integration_s: float, focal_mm: float = _BEST_FOCUS_MM
    ) -> float:
        """Noise-free counts from ``well`` collected from simulated time ``start`` for ``integration_s``."""
        row, column = well_position(well)
        k = math.log(2.0) / max(_TINY, float(getattr(self.options, "luminescence_half_life_s", 1800.0)))
        age = max(0.0, start - self.sim_luminescence_started_at)
        # Integral of rate * exp(-k t) over [age, age + integration_s]; expm1 keeps it exact where
        # the glow hardly fades within the window (a difference of two exponentials would cancel).
        emitted = (
            self.sim_luminescence_rate_cps[row][column]
            * math.exp(-k * age)
            * -math.expm1(-k * integration_s)
            / k
        )
        collected = math.exp(-(((focal_mm - _BEST_FOCUS_MM) / 8.0) ** 2))
        dark = float(getattr(self.options, "luminescence_dark_cps", 20.0)) * integration_s
        return emitted * collected + dark

    async def read_luminescence(
        self,
        integration_time_s: float = 1.0,
        plate_format: int | None = None,
        wells: list[str] | None = None,
        focal_height_mm: float | None = None,
    ) -> LuminescenceResult:
        """Collect light from every chosen well in turn for ``integration_time_s``."""
        chosen = self._sim_luminescence_wells(plate_format, wells)
        focal_mm = focal_height_mm if focal_height_mm is not None else _BEST_FOCUS_MM
        move_s = float(getattr(self.options, "reader_well_move_s", 0.1))
        saturation = float(getattr(self.options, "luminescence_saturation_counts", 1e8))
        self.sim_luminescence_run += 1
        run = self.sim_luminescence_run
        values: dict[str, float | None] = {}
        due = self.clock.now()  # the read's timeline: each step ends at a point on the simulated clock
        for count, well in enumerate(chosen):
            due += move_s
            await self._sim_luminescence_wait_until(run, due, f"{count} of {len(chosen)} wells")
            start = due  # the window is where the timeline puts it, however late this task woke up
            due += integration_time_s
            await self._sim_luminescence_wait_until(run, due, f"{count} of {len(chosen)} wells")
            counts = self.sim_luminescence_true_counts(well, start, integration_time_s, focal_mm)
            value = counts + self.noise(math.sqrt(counts))
            values[well] = None if value >= saturation else round(max(0.0, value), 1)
            report_progress((count + 1) / len(chosen), f"{count + 1} of {len(chosen)} wells")
        return {"integration_time_s": float(integration_time_s), "luminescence_rlu": values}

    async def _sim_luminescence_wait_until(self, run: int, due: float, done: str) -> None:
        """Wait until the simulated clock reads ``due``; raise if the read is stopped before that.

        ``done`` says how far the read has got ("12 of 96 wells").
        """
        waited = False
        while True:
            if self.sim_luminescence_run != run:
                raise CommandStoppedError(
                    f"the luminescence read was stopped after {done}",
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
