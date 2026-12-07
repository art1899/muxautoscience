"""Simulated pH meter with a glass electrode.

The electrode follows the liquid it is in as a first-order lag: after a
change of liquid its pH-equivalent approaches the new value with time
constant ``ph_response_tau_s``.  Where it is at any simulated time follows in
closed form from where it was when it last changed liquid, so reading the
meter changes nothing: a reading is a function of the simulated clock alone,
and the readings that follow are the same whether or not it was taken.  The
electrode turns its pH-equivalent into a voltage with its own (imperfect)
slope and offset, and the meter turns the voltage back into a pH with the
calibration in use - so a meter that has not been calibrated, or was
calibrated with a wrong buffer, reads off by exactly as much as a real one
would.

``sim_ph_liquid`` is what the electrode is in.  Setting it is the moment the
electrode goes into the new liquid: the settling curve starts then, whether
or not anything reads the meter meanwhile.

What the meter waits for - a settled reading, a calibration point - is taken
at the simulated time at which the model says the wait is over, not at the
moment a timer of the machine happens to fire.  A late timer (very late in
simulated time when ``time_scale`` is large) then changes neither the value
nor whether a wait ends in a reading or in a timeout.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from labmux.capabilities.ph_sensing import PhCalibration, PhReading, PhSensing
from labmux.errors import CommandStoppedError, CommandTimeoutError, DeviceError, InvalidParametersError
from labmux.jobs import report_progress

if TYPE_CHECKING:
    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimPhSensing"]

# Nernst slope at 25 degC, mV per pH unit.
_NERNST_25_MV = 59.16
# The reading counts as settled within this many pH units of where the electrode is heading.
_STABLE_BAND_PH = 0.005
# Range of the meter's pH display.
_RANGE_PH = (-2.0, 16.0)
# Range of the meter's temperature probe and compensation, degC.
_RANGE_C = (-5.0, 105.0)
#: A waiting command looks this often (simulated seconds) at what has changed meanwhile.
_POLL_S = 1.0


def _nernst_mv(temperature_c: float) -> float:
    """Ideal electrode slope at ``temperature_c``, mV per pH unit."""
    return _NERNST_25_MV * (temperature_c + 273.15) / 298.15


def _fit(points: Sequence[tuple[float, float, float]]) -> tuple[float | None, float | None]:
    """Slope (% of ideal) and offset (mV at pH 7) of a calibration; (None, None) without points.

    A point is (buffer pH, electrode voltage in mV, temperature in degC).  As a
    meter with temperature compensation does, the line is fitted against the
    distance from pH 7 in units of the ideal slope at each point's temperature.
    One point gives the offset alone, with the ideal slope taken for granted.
    """
    if not points:
        return None, None
    xs = [(buffer_ph - 7) * _nernst_mv(temperature_c) for buffer_ph, _, temperature_c in points]
    ys = [mv for _, mv, _ in points]
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    sxx = sum((x - mean_x) ** 2 for x in xs)
    if len(points) == 1 or sxx < 1e-9:  # nothing to tell a slope from
        return None, mean_y + mean_x
    b = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True)) / sxx
    return -100 * b, mean_y - b * mean_x


class SimPhSensing(PhSensing):
    """Simulated benchtop pH meter with a combination glass electrode and temperature probe.

    The electrode settles with time constant ``ph_response_tau_s``: from pH 7
    into pH 4 it takes about 40 s to be within 0.005 pH, which is when the
    meter calls the reading stable.  The electrode is a little worn (slope
    ``ph_electrode_slope_pct``, offset ``ph_electrode_offset_mv``), and the
    meter starts uncalibrated, computing with the ideal slope and no offset,
    so its first readings are off by a few hundredths to tenths of a pH.
    Readings are temperature-compensated (ATC) and carry a little noise.  A
    settled reading that had to be waited for is the one the meter showed at
    the moment it settled (its auto-read), so it lies within 0.005 pH of the
    liquid on the side the electrode came from.

    Calibration follows the usual benchtop procedure.  The simulation takes
    the approved check to hold - the person really put the electrode into the
    stated buffer: ``sim_ph_liquid`` becomes ``buffer_ph`` when the command
    starts (set ``sim_ph_buffer_as_stated`` to False to leave the electrode
    where it is, as with a wrong or forgotten buffer).  The meter watches the
    signal for at least ``ph_calibration_min_s`` and takes the point once the
    reading has settled, within ``ph_calibration_timeout_s``.  One point sets
    the offset (with the ideal slope; ``slope_pct`` is null), two or more set
    slope and offset by a least-squares line.  As on most meters, a point
    within 1 pH of one already stored is refused, and so is a calibration
    whose slope falls outside 80 to 120 % or whose offset is beyond 60 mV;
    then nothing is stored.  A calibration is valid for
    ``ph_calibration_valid_s``.  ``stop()`` abandons a point being measured,
    within a simulated second (``CommandStoppedError``); it does not interrupt
    a plain reading.  The electrode stays in the buffer afterwards.

    Simulation state:
        sim_ph_liquid: true pH of the liquid the electrode is in; setting it moves the electrode
            into another liquid at that moment.
        sim_ph_temperature_c: temperature of that liquid (degC); it starts at ``ambient_c``.
        sim_ph_electrode, sim_ph_electrode_at: pH-equivalent of the electrode at the simulated
            time (s) of its last change of liquid.
        sim_ph_heading: the liquid the electrode is settling towards (what sim_ph_liquid reads).
        sim_ph_slope_pct, sim_ph_offset_mv: the electrode's true slope and offset.
        sim_ph_buffer_as_stated: whether a calibration finds the electrode in the stated buffer.
        sim_ph_points: stored calibration points, as (buffer pH, electrode mV, temperature degC).
        sim_ph_calibrated_at: simulated time of the last stored point, or None.
        sim_ph_run: incremented by every calibration point started and every stop.

    Options:
        ambient_c (22.0): room temperature, which the liquid has at the start.
        ph_response_tau_s (6.0): time constant of the electrode.
        ph_noise (0.002): standard deviation of a reading (pH).
        ph_electrode_slope_pct (97.0), ph_electrode_offset_mv (8.0): the electrode's true behaviour.
        ph_calibration_min_s (5.0): how long the meter watches the signal before it accepts a point.
        ph_calibration_timeout_s (120.0): longest wait for a calibration point to settle.
        ph_calibration_valid_s (604800.0): how long a calibration stays valid (one week).
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel

        def noise(self, sigma: float) -> float: ...

    def sim_init(self) -> None:
        self.sim_ph_electrode = 7.0
        self.sim_ph_electrode_at = self.clock.now()
        self.sim_ph_heading = 7.0
        self.sim_ph_temperature_c = float(getattr(self.options, "ambient_c", 22.0))
        self.sim_ph_slope_pct = float(getattr(self.options, "ph_electrode_slope_pct", 97.0))
        self.sim_ph_offset_mv = float(getattr(self.options, "ph_electrode_offset_mv", 8.0))
        self.sim_ph_buffer_as_stated = True
        self.sim_ph_points: list[tuple[float, float, float]] = []
        self.sim_ph_calibrated_at: float | None = None
        self.sim_ph_run = 0

    async def sim_stop(self) -> None:
        self.sim_ph_run += 1

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command == "calibrate_ph":
            self._sim_ph_check_point(params.get("buffer_ph"), int(params.get("point_index", 1)))

    # -- the model -------------------------------------------------------------

    @property
    def sim_ph_liquid(self) -> float:
        """True pH of the liquid the electrode is in."""
        return self.sim_ph_heading

    @sim_ph_liquid.setter
    def sim_ph_liquid(self, ph: float) -> None:
        # The electrode goes into another liquid now: the curve so far ends here, a new one starts.
        now = self.clock.now()
        self.sim_ph_electrode = self._sim_ph_electrode_value(now)
        self.sim_ph_electrode_at = now
        self.sim_ph_heading = float(ph)

    def _sim_ph_tau_s(self) -> float:
        return max(1e-6, float(getattr(self.options, "ph_response_tau_s", 6.0)))

    def _sim_ph_electrode_value(self, at: float) -> float:
        """pH-equivalent of the electrode at simulated time ``at``; changes nothing."""
        heading = self.sim_ph_heading
        elapsed = max(0.0, at - self.sim_ph_electrode_at)
        return heading + (self.sim_ph_electrode - heading) * math.exp(-elapsed / self._sim_ph_tau_s())

    def _sim_ph_settled_at(self) -> float:
        """Simulated time from which the reading counts as settled in the present liquid."""
        gap = abs(self.sim_ph_electrode - self.sim_ph_heading)
        if gap <= _STABLE_BAND_PH:
            return self.sim_ph_electrode_at
        return self.sim_ph_electrode_at + self._sim_ph_tau_s() * math.log(gap / _STABLE_BAND_PH)

    def _sim_ph_temperature(self) -> float:
        """Temperature of the liquid as the meter's probe senses it; DeviceError outside its range."""
        temperature_c = self.sim_ph_temperature_c
        if not _RANGE_C[0] <= temperature_c <= _RANGE_C[1]:
            raise DeviceError(
                f"the temperature probe reads outside the meter's range ({_RANGE_C[0]:g} to "
                f"{_RANGE_C[1]:g} degC)",
                hint="Check that the temperature probe is connected and immersed with the electrode.",
            )
        return temperature_c

    def _sim_ph_electrode_mv(self, at: float) -> float:
        """Voltage of the electrode at ``at`` (mV), from its true slope and offset."""
        return self.sim_ph_offset_mv - self.sim_ph_slope_pct / 100 * _nernst_mv(
            self._sim_ph_temperature()
        ) * (self._sim_ph_electrode_value(at) - 7)

    def _sim_ph_meter(self, at: float) -> float:
        """What the meter shows at ``at``, without noise; DeviceError outside its range."""
        slope, offset = _fit(self.sim_ph_points)
        mv_per_ph = (slope or 100.0) / 100 * _nernst_mv(self._sim_ph_temperature())
        ph = 7 - (self._sim_ph_electrode_mv(at) - (offset or 0.0)) / mv_per_ph
        if not _RANGE_PH[0] <= ph <= _RANGE_PH[1]:
            raise DeviceError(
                f"the electrode signal is outside the meter's range (pH {_RANGE_PH[0]:g} to {_RANGE_PH[1]:g})",
                hint="Check that the electrode is connected and immersed in an aqueous sample.",
            )
        return ph

    def _sim_ph_reading(self, at: float, stable: bool) -> PhReading:
        # The noise is drawn first, whatever the reading turns out to be, so that what the device
        # reads later does not depend on whether this reading was in range.
        ph_noise = self.noise(float(getattr(self.options, "ph_noise", 0.002)))
        temperature_noise = self.noise(0.05)
        valid_s = float(getattr(self.options, "ph_calibration_valid_s", 604800.0))
        return {
            "ph": round(self._sim_ph_meter(at) + ph_noise, 3),
            "is_stable": stable,
            "temperature_c": round(self._sim_ph_temperature() + temperature_noise, 1),
            "calibration_valid": self.sim_ph_calibrated_at is not None
            and self.clock.now() - self.sim_ph_calibrated_at <= valid_s,
        }

    def _sim_ph_check_point(self, buffer_ph: float | None, point_index: int) -> None:
        """Raise if this calibration point may not be measured now; changes nothing."""
        expected = len(self.sim_ph_points) + 1
        if point_index not in (1, expected):
            raise InvalidParametersError(
                f"point_index {point_index} is neither 1 (a new calibration) nor the next point, {expected}",
                hint=f"Use point_index {expected} to add a buffer, or 1 to start the calibration again.",
            )
        if (
            point_index > 1
            and buffer_ph is not None
            and any(abs(buffer_ph - stored) < 1.0 for stored, _, _ in self.sim_ph_points)
        ):
            raise InvalidParametersError(
                f"a buffer within 1 pH of {buffer_ph:g} is already part of this calibration",
                hint="Use a buffer at least 1 pH away from those stored (pH 4, 7 and 10 are usual).",
            )

    def _sim_ph_check_run(self, run: int, started: float) -> None:
        if self.sim_ph_run != run:
            raise CommandStoppedError(
                f"the calibration point was stopped after {self.clock.now() - started:.0f} s of "
                "measuring, before it was stored",
                hint="A stop arrived while the point was being measured. The calibration in use is "
                "unchanged; measure the point again if needed.",
            )

    # -- commands and properties ----------------------------------------------

    async def read_ph(self, stable_only: bool = True, timeout_s: float = 60.0) -> PhReading:
        """A reading; by default waits for it to settle."""
        started = self.clock.now()
        if not stable_only:
            return self._sim_ph_reading(started, started >= self._sim_ph_settled_at())
        deadline = started + timeout_s
        while True:
            settled_at = self._sim_ph_settled_at()  # looked up each time: the liquid may change meanwhile
            now = self.clock.now()
            due = min(settled_at, deadline)
            if now >= due:
                break
            await self.clock.sleep(min(due - now, _POLL_S))
        if settled_at > deadline:
            raise CommandTimeoutError(
                f"the pH reading did not settle within {timeout_s:g} s",
                hint="Give it longer (timeout_s), check that the electrode is immersed, or read with "
                "stable_only false to see the drifting value.",
            )
        # The reading of the moment it settled - or of now, if it was settled all along.
        return self._sim_ph_reading(max(settled_at, started), True)

    async def calibrate_ph(self, buffer_ph: float, point_index: int = 1) -> PhCalibration:
        """Measure the buffer and store it as one calibration point."""
        self._sim_ph_check_point(buffer_ph, point_index)
        watch_s = max(0.0, float(getattr(self.options, "ph_calibration_min_s", 5.0)))
        timeout_s = float(getattr(self.options, "ph_calibration_timeout_s", 120.0))
        self.sim_ph_run += 1
        run = self.sim_ph_run
        if self.sim_ph_buffer_as_stated:
            self.sim_ph_liquid = buffer_ph  # the approved check holds: the electrode is in this buffer
        started = self.clock.now()
        deadline = started + timeout_s
        while True:
            self._sim_ph_check_run(run, started)
            accept_at = max(self._sim_ph_settled_at(), started + watch_s)
            now = self.clock.now()
            due = min(accept_at, deadline)
            if now >= due:
                break
            report_progress(min(0.99, (now - started) / (due - started)), "waiting for the reading to settle")
            await self.clock.sleep(min(due - now, _POLL_S))
        if accept_at > deadline:
            raise CommandTimeoutError(
                f"the electrode did not settle in the buffer within {timeout_s:g} s; nothing was stored",
                hint="Rinse the electrode, check the buffer and try the point again.",
            )
        # The point is the voltage of the moment the meter accepted it.
        noise_mv = self.noise(0.1)
        point = (
            float(buffer_ph),
            self._sim_ph_electrode_mv(accept_at) + noise_mv,
            self._sim_ph_temperature(),
        )
        points = [point] if point_index == 1 else [*self.sim_ph_points, point]
        slope, offset = _fit(points)
        if (slope is not None and not 80 <= slope <= 120) or (offset is not None and abs(offset) > 60):
            found = (
                f"offset {offset:.1f} mV" if slope is None else f"slope {slope:.1f} %, offset {offset:.1f} mV"
            )
            raise DeviceError(
                f"the electrode is out of specification for this calibration ({found}); nothing was stored",
                hint="Check the buffers' labels, clean or replace the electrode, and calibrate from point 1.",
            )
        self.sim_ph_points = points
        self.sim_ph_calibrated_at = self.clock.now()
        report_progress(1.0, "point stored")
        return {
            "slope_pct": None if slope is None else round(slope, 1),
            "offset_mv": None if offset is None else round(offset, 1),
        }

    async def ph(self) -> float:
        """The live reading, settled or not."""
        noise = self.noise(float(getattr(self.options, "ph_noise", 0.002)))
        return round(self._sim_ph_meter(self.clock.now()) + noise, 3)

    async def ph_stable(self) -> bool:
        """Whether the live reading is settled."""
        return self.clock.now() >= self._sim_ph_settled_at()

    async def ph_slope_pct(self) -> float | None:
        """Slope of the calibration in use; None unless two or more points determined it."""
        slope, _ = _fit(self.sim_ph_points)
        return None if slope is None else round(slope, 1)

    async def ph_offset_mv(self) -> float | None:
        """Offset of the calibration in use; None when not calibrated."""
        _, offset = _fit(self.sim_ph_points)
        return None if offset is None else round(offset, 1)
