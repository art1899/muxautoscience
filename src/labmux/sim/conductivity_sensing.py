"""Simulated conductivity meter.

The probe follows the liquid it is in as a first-order lag (mostly the
temperature sensor in the probe coming to equilibrium).  What it senses at
any simulated time follows in closed form from what it sensed when it last
changed liquid, so reading the meter changes nothing: a reading is a function
of the simulated clock alone, and the readings that follow are the same
whether or not it was taken.  The meter measures the conductance between the
probe's electrodes, multiplies it by the cell constant it has been given and
converts the result to 25 degC with a linear 2 %/degC compensation.  The
probe's true cell constant differs a little from the nominal one the meter
starts with, so an uncalibrated meter reads a few percent off, as a real one
does.

``sim_cond_liquid_ms_cm`` is what the probe is in.  Setting it is the moment
the probe goes into the new liquid: the settling curve starts then, whether or
not anything reads the meter meanwhile.

What the meter waits for - a settled reading, a calibration - is taken at the
simulated time at which the model says the wait is over, not at the moment a
timer of the machine happens to fire.  A late timer (very late in simulated
time when ``time_scale`` is large) then changes neither the value nor whether
a wait ends in a reading or in a timeout.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from labmux.capabilities.conductivity_sensing import (
    ConductivityCalibration,
    ConductivityReading,
    ConductivitySensing,
)
from labmux.errors import CommandStoppedError, CommandTimeoutError, DeviceError
from labmux.jobs import report_progress

if TYPE_CHECKING:
    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimConductivitySensing"]

# Temperature coefficient of typical aqueous solutions, per degC.
_ALPHA_PER_C = 0.02
# Top of the meter's measuring range, mS/cm.
_RANGE_MAX_MS_CM = 2000.0
# Range of the meter's temperature sensor and compensation, degC.
_RANGE_C = (-5.0, 105.0)
# Noise of a reading: this fraction of the value, and never less than this many mS/cm.
_NOISE_REL = 0.001
_NOISE_MS_CM = 0.0002
#: A waiting command looks this often (simulated seconds) at what has changed meanwhile.
_POLL_S = 1.0


class SimConductivitySensing(ConductivitySensing):
    """Simulated benchtop conductivity meter with a two-electrode probe and temperature sensor.

    The probe settles with time constant ``conductivity_response_tau_s``; the
    meter calls the reading stable within 0.2 % (and at least 0.001 mS/cm) of
    where it is heading - about 25 s after a change from 0.5 to 12.9 mS/cm.
    The meter starts with the probe's nominal cell constant
    (``conductivity_nominal_constant_per_cm``), while the probe's true one is
    ``conductivity_probe_constant_per_cm``, and reports uncalibrated readings
    with calibration_valid false.  Readings are referred to 25 degC and carry
    0.1 % noise; a probe in air reads 0, give or take a fraction of a uS/cm.
    A settled reading that had to be waited for is the one the meter showed at
    the moment it settled.

    Calibration takes the approved check to hold - the person really put the
    probe into the stated standard: ``sim_cond_liquid_ms_cm`` becomes
    ``standard_ms_cm`` when the command starts (set
    ``sim_cond_standard_as_stated`` to False to leave the probe where it is,
    as with a wrong or forgotten standard).  The meter watches the signal for
    at least ``conductivity_calibration_min_s``, waits for the reading to
    settle (within ``conductivity_calibration_timeout_s``) and sets the cell
    constant so that the reading matches the standard.  As on most meters, a
    cell constant outside 0.01 to 100 /cm is refused and nothing is stored.  A
    calibration is valid for ``conductivity_calibration_valid_s``.  ``stop()``
    abandons a calibration being measured, within a simulated second
    (``CommandStoppedError``); it does not interrupt a reading.  The probe stays in the standard afterwards.

    Simulation state:
        sim_cond_liquid_ms_cm: true conductivity at 25 degC of the liquid the probe is in; setting
            it moves the probe into another liquid at that moment.
        sim_cond_temperature_c: temperature of that liquid (degC).
        sim_cond_probe, sim_cond_probe_at: what the probe senses (mS/cm at 25 degC) at the
            simulated time (s) of its last change of liquid.
        sim_cond_heading: the liquid the probe is settling towards (what sim_cond_liquid_ms_cm reads).
        sim_cond_probe_constant_per_cm: the probe's true cell constant.
        sim_cond_cell_constant_per_cm: the cell constant the meter computes with, or None when unset
            (the meter then uses the nominal one and reports calibration_valid false).
        sim_cond_standard_as_stated: whether a calibration finds the probe in the stated standard.
        sim_cond_calibrated_at: simulated time of the last calibration, or None.
        sim_cond_run: incremented by every calibration started and every stop.

    Options:
        conductivity_response_tau_s (4.0): time constant of the probe.
        conductivity_probe_constant_per_cm (1.03): the probe's true cell constant.
        conductivity_nominal_constant_per_cm (1.0): the cell constant set at the meter at start.
        conductivity_calibration_min_s (5.0): how long the meter watches the signal before it
            accepts a calibration.
        conductivity_calibration_timeout_s (120.0): longest wait for a calibration to settle.
        conductivity_calibration_valid_s (2592000.0): how long a calibration stays valid (30 days).
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel

        def noise(self, sigma: float) -> float: ...

    def sim_init(self) -> None:
        self.sim_cond_probe = 0.5
        self.sim_cond_probe_at = self.clock.now()
        self.sim_cond_heading = 0.5
        self.sim_cond_temperature_c = 25.0
        self.sim_cond_probe_constant_per_cm = float(
            getattr(self.options, "conductivity_probe_constant_per_cm", 1.03)
        )
        self.sim_cond_cell_constant_per_cm: float | None = float(
            getattr(self.options, "conductivity_nominal_constant_per_cm", 1.0)
        )
        self.sim_cond_standard_as_stated = True
        self.sim_cond_calibrated_at: float | None = None
        self.sim_cond_run = 0

    async def sim_stop(self) -> None:
        self.sim_cond_run += 1

    # -- the model -------------------------------------------------------------

    @property
    def sim_cond_liquid_ms_cm(self) -> float:
        """True conductivity at 25 degC of the liquid the probe is in (mS/cm)."""
        return self.sim_cond_heading

    @sim_cond_liquid_ms_cm.setter
    def sim_cond_liquid_ms_cm(self, conductivity_ms_cm: float) -> None:
        # The probe goes into another liquid now: the curve so far ends here, a new one starts.
        now = self.clock.now()
        self.sim_cond_probe = self._sim_cond_probe_value(now)
        self.sim_cond_probe_at = now
        self.sim_cond_heading = max(0.0, float(conductivity_ms_cm))

    def _sim_cond_tau_s(self) -> float:
        return max(1e-6, float(getattr(self.options, "conductivity_response_tau_s", 4.0)))

    def _sim_cond_probe_value(self, at: float) -> float:
        """What the probe senses at simulated time ``at`` (mS/cm at 25 degC); changes nothing."""
        heading = self.sim_cond_heading
        elapsed = max(0.0, at - self.sim_cond_probe_at)
        return heading + (self.sim_cond_probe - heading) * math.exp(-elapsed / self._sim_cond_tau_s())

    def _sim_cond_settled_at(self) -> float:
        """Simulated time from which the reading counts as settled in the present liquid."""
        gap = abs(self.sim_cond_probe - self.sim_cond_heading)
        band = max(0.001, 0.002 * self.sim_cond_heading)
        if gap <= band:
            return self.sim_cond_probe_at
        return self.sim_cond_probe_at + self._sim_cond_tau_s() * math.log(gap / band)

    def _sim_cond_temperature(self) -> float:
        """Temperature of the liquid as the probe's sensor reads it; DeviceError outside its range."""
        temperature_c = self.sim_cond_temperature_c
        if not _RANGE_C[0] <= temperature_c <= _RANGE_C[1]:
            raise DeviceError(
                f"the probe's temperature sensor reads outside the meter's range ({_RANGE_C[0]:g} to "
                f"{_RANGE_C[1]:g} degC)",
                hint="Check that the probe is connected and immersed in the sample.",
            )
        return temperature_c

    def _sim_cond_meter(self, at: float, noise: float) -> float:
        """One compensated reading (mS/cm) of the probe as it was at ``at``.

        ``noise`` is a draw from the standard normal distribution, scaled here to the reading.
        Callers draw it before anything can fail, so that what the device reads later does not
        depend on whether this reading was in range.  DeviceError above the measuring range.
        """
        nominal = float(getattr(self.options, "conductivity_nominal_constant_per_cm", 1.0))
        cell = self.sim_cond_cell_constant_per_cm or nominal
        # The liquid conducts better when warm; the meter takes that out again (both 2 %/degC).
        warm = 1 + _ALPHA_PER_C * (self._sim_cond_temperature() - 25)
        conductance_ms = self._sim_cond_probe_value(at) * warm / self.sim_cond_probe_constant_per_cm
        value = conductance_ms * cell / warm
        if value > _RANGE_MAX_MS_CM:
            raise DeviceError(
                f"the conductivity is above the meter's range ({_RANGE_MAX_MS_CM:g} mS/cm)",
                hint="Dilute the sample by a known factor, or use a probe with a larger cell constant.",
            )
        return max(0.0, value + noise * (_NOISE_REL * value + _NOISE_MS_CM))

    def _sim_cond_reading(self, at: float, stable: bool) -> ConductivityReading:
        noise = self.noise(1.0)
        temperature_noise = self.noise(0.05)
        valid_s = float(getattr(self.options, "conductivity_calibration_valid_s", 2592000.0))
        return {
            "conductivity_ms_cm": round(self._sim_cond_meter(at, noise), 4),
            "is_stable": stable,
            "temperature_c": round(self._sim_cond_temperature() + temperature_noise, 1),
            "calibration_valid": self.sim_cond_cell_constant_per_cm is not None
            and self.sim_cond_calibrated_at is not None
            and self.clock.now() - self.sim_cond_calibrated_at <= valid_s,
        }

    def _sim_cond_check_run(self, run: int, started: float) -> None:
        if self.sim_cond_run != run:
            raise CommandStoppedError(
                f"the calibration was stopped after {self.clock.now() - started:.0f} s of measuring, "
                "before the cell constant was stored",
                hint="A stop arrived while the standard was being measured. The cell constant in use "
                "is unchanged; calibrate again if needed.",
            )

    # -- commands and properties ----------------------------------------------

    async def read_conductivity(
        self, stable_only: bool = True, timeout_s: float = 60.0
    ) -> ConductivityReading:
        """A reading; by default waits for it to settle."""
        started = self.clock.now()
        if not stable_only:
            return self._sim_cond_reading(started, started >= self._sim_cond_settled_at())
        deadline = started + timeout_s
        while True:
            settled_at = self._sim_cond_settled_at()  # looked up each time: the liquid may change
            now = self.clock.now()
            due = min(settled_at, deadline)
            if now >= due:
                break
            await self.clock.sleep(min(due - now, _POLL_S))
        if settled_at > deadline:
            raise CommandTimeoutError(
                f"the conductivity reading did not settle within {timeout_s:g} s",
                hint="Give it longer (timeout_s), check that the probe is immersed past its vent "
                "hole, or read with stable_only false to see the drifting value.",
            )
        # The reading of the moment it settled - or of now, if it was settled all along.
        return self._sim_cond_reading(max(settled_at, started), True)

    async def calibrate_conductivity(self, standard_ms_cm: float) -> ConductivityCalibration:
        """Measure the standard and set the cell constant from it."""
        watch_s = max(0.0, float(getattr(self.options, "conductivity_calibration_min_s", 5.0)))
        timeout_s = float(getattr(self.options, "conductivity_calibration_timeout_s", 120.0))
        self.sim_cond_run += 1
        run = self.sim_cond_run
        if self.sim_cond_standard_as_stated:
            self.sim_cond_liquid_ms_cm = standard_ms_cm  # the approved check holds: the probe is in it
        started = self.clock.now()
        deadline = started + timeout_s
        while True:
            self._sim_cond_check_run(run, started)
            accept_at = max(self._sim_cond_settled_at(), started + watch_s)
            now = self.clock.now()
            due = min(accept_at, deadline)
            if now >= due:
                break
            report_progress(min(0.99, (now - started) / (due - started)), "waiting for the reading to settle")
            await self.clock.sleep(min(due - now, _POLL_S))
        if accept_at > deadline:
            raise CommandTimeoutError(
                f"the probe did not settle in the standard within {timeout_s:g} s; nothing was stored",
                hint="Rinse the probe, check the standard and calibrate again.",
            )
        # The reading of the moment the meter accepted it, with the cell constant in use so far.
        measured = self._sim_cond_meter(accept_at, self.noise(1.0))
        nominal = float(getattr(self.options, "conductivity_nominal_constant_per_cm", 1.0))
        cell = self.sim_cond_cell_constant_per_cm or nominal
        new_cell = cell * standard_ms_cm / measured if measured > 0 else math.inf
        if not 0.01 <= new_cell <= 100:
            raise DeviceError(
                f"the standard gives an implausible cell constant ({new_cell:.3g} /cm); nothing was stored",
                hint="Check that the probe is immersed in the stated standard and that its value is in "
                "mS/cm (1413 uS/cm is 1.413).",
            )
        self.sim_cond_cell_constant_per_cm = round(new_cell, 4)
        self.sim_cond_calibrated_at = self.clock.now()
        report_progress(1.0, "cell constant stored")
        return {"cell_constant_per_cm": self.sim_cond_cell_constant_per_cm}

    async def conductivity_ms_cm(self) -> float:
        """The live reading, settled or not."""
        noise = self.noise(1.0)
        return round(self._sim_cond_meter(self.clock.now(), noise), 4)

    async def conductivity_stable(self) -> bool:
        """Whether the live reading is settled."""
        return self.clock.now() >= self._sim_cond_settled_at()

    async def cell_constant_per_cm(self) -> float | None:
        """The cell constant readings are computed with, or None when unset."""
        return self.sim_cond_cell_constant_per_cm
