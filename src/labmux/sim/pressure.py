"""Simulated pressure gauge and pressure controller.

The model keeps one number, the true absolute pressure of the volume, and the
moment it was last brought up to date.  Everything else - the reading in the
device's own reference, the approach to a setpoint, the slow leak after
control ends, a vent - is worked out in closed form from the simulated clock
whenever the pressure is read or a command changes what drives it.  Nothing
runs in the background, so a paused test or a huge ``time_scale`` changes
nothing about the physics, and reading the pressure twice does not move it.

Helpers are named ``_sim_pressure_...``: mixins end up in one class with the
mixins of other capabilities, where a shorter name (``_advance``) would
silently replace, or be replaced by, another mixin's helper of the same name.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from typing import Any, Literal

from labmux.capabilities.pressure import PressureControl, PressureSensing
from labmux.errors import ConfigurationError, DeviceError, InterlockError, InvalidParametersError
from labmux.jobs import report_progress
from labmux.sim.base import SimClock
from labmux.sim.limits import driver_limit

__all__ = ["SimPressureControl", "SimPressureSensing"]

#: Within this many mbar of ambient a vent counts as finished.
_VENT_TOLERANCE_MBAR = 1.0
#: No pump leaves less than this in a volume (mbar absolute), whatever range a driver declares.
_BEST_VACUUM_MBAR = 0.001


def _lag(value: float, target: float, dt: float, tau: float) -> float:
    """``value`` after ``dt`` seconds of a first-order approach to ``target``; a time constant of 0 is instant."""
    if dt <= 0:
        return value
    if tau <= 0:
        return target
    return target + (value - target) * math.exp(-dt / tau)


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


class SimPressureSensing(PressureSensing):
    """Simulated pressure gauge: a capacitance (diaphragm) gauge reading a closed volume.

    The volume sits at ambient pressure until something changes it; a reading
    carries the noise of a good diaphragm gauge (0.02 mbar plus 0.01 % of the
    reading).  Like a real gauge it has a measuring range, and a pressure
    outside it is reported as a ``DeviceError`` (overrange / underrange), never
    as a clipped number.

    Simulation state:

    * ``sim_pressure_mbar`` - true absolute pressure of the volume (mbar) at
      ``sim_pressure_at``; set both to inject a pressure.
    * ``sim_pressure_at`` - simulated time of that value.
    * ``sim_pressure_reference`` - ``"absolute"`` or ``"gauge"``: the zero point
      of readings and setpoints.

    Options: ``pressure_reference`` ("absolute"; without the option, the one
    reference that the device's ``limits`` allow for ``set_pressure``, so that
    the generic twin of a driver reads in that driver's reference),
    ``ambient_mbar`` (1013.25), ``sensor_min_mbar`` (0.1) and
    ``sensor_max_mbar`` (7000), the measuring range of the gauge in absolute
    mbar.  An unknown ``pressure_reference`` is a ``ConfigurationError`` when
    the device is created.
    """

    # Provided by SimDevice.
    clock: SimClock
    options: Any
    noise: Callable[[float], float]

    def sim_init(self) -> None:
        self.sim_pressure_reference: Literal["absolute", "gauge"] = self._sim_pressure_configured_reference()
        self.sim_pressure_mbar = self._sim_pressure_ambient()
        self.sim_pressure_at = self.clock.now()

    def _sim_pressure_configured_reference(self) -> Literal["absolute", "gauge"]:
        reference = getattr(self.options, "pressure_reference", None)
        if reference is None:
            pinned = driver_limit(self, "set_pressure", "reference").get("allowed")
            reference = pinned[0] if isinstance(pinned, list) and len(pinned) == 1 else "absolute"
        if reference == "gauge":
            return "gauge"
        if reference == "absolute":
            return "absolute"
        raise ConfigurationError(
            f"pressure_reference must be 'absolute' or 'gauge', not {reference!r}",
            hint="Say which zero point the simulated gauge reads from: 'absolute' (a perfect vacuum) "
            "or 'gauge' (ambient pressure).",
        )

    def _sim_pressure_ambient(self) -> float:
        return float(getattr(self.options, "ambient_mbar", 1013.25))

    def _sim_pressure_offset(self) -> float:
        """What to subtract from an absolute pressure to express it in the device's reference."""
        return self._sim_pressure_ambient() if self.sim_pressure_reference == "gauge" else 0.0

    def _sim_pressure_gauge_range(self) -> tuple[float, float]:
        """Measuring range of the gauge, in absolute mbar."""
        low = getattr(self.options, "sensor_min_mbar", None)
        high = getattr(self.options, "sensor_max_mbar", None)
        return (0.1 if low is None else float(low), 7000.0 if high is None else float(high))

    def _sim_pressure_now(self) -> float:
        """True absolute pressure right now; a gauge alone has nothing that changes it."""
        return self.sim_pressure_mbar

    async def pressure_mbar(self) -> float:
        true = self._sim_pressure_now()
        low, high = self._sim_pressure_gauge_range()
        if not low <= true <= high:
            side = "underrange" if true < low else "overrange"
            raise DeviceError(
                f"pressure gauge {side}: the pressure is outside its measuring range "
                f"({low:g} to {high:g} mbar absolute)",
                device_code=side,
                hint="The true pressure is unknown. Do not rely on this volume's pressure; check the "
                "gauge and the volume, and use a gauge with a suitable range.",
            )
        reading = true + self.noise(0.02 + 0.0001 * true)
        return reading - self._sim_pressure_offset()

    async def pressure_reference(self) -> Literal["absolute", "gauge"]:
        return self.sim_pressure_reference


class SimPressureControl(SimPressureSensing, PressureControl):
    """Simulated pressure controller: a diaphragm vacuum pump and a gas supply on one volume, with a vent valve.

    While a setpoint is active the pressure approaches it as a first-order lag
    (time constant ``pressure_time_constant_s``).  A ramp rate limits how fast
    it moves: the pressure follows a straight line at that rate until the lag
    alone would be slower, and eases into the target from there - so a ramp
    never makes the hardware faster than it is without one.  The pump cannot
    get below its ultimate pressure and the supply cannot push above its own
    pressure, so an unreachable setpoint is approached as far as the hardware
    allows and no further, as on a real controller.

    ``stop_pressure_control`` (and ``stop()``) stops pumping and closes the
    supply: the volume keeps its pressure and only leaks slowly back towards
    ambient (time constant ``leak_time_constant_s``).  ``vent`` opens the vent
    valve: the pressure returns to ambient (time constant
    ``vent_time_constant_s``) and the command returns once it is within 1 mbar
    of ambient, after which the valve closes.  A vent cannot be cancelled: the
    venting is part of the volume's state, not of the waiting command, so it
    runs to completion even if the command is cancelled or the device is
    stopped - stopping halfway would leave the volume at an unknown pressure.
    A new setpoint is refused while it lasts (``sim_precheck`` and
    ``set_pressure`` itself), as is a setpoint in the other reference.

    Simulation state (besides that of ``SimPressureSensing``):

    * ``sim_pressure_mode`` - ``"hold"`` (no control, leaking), ``"control"`` or ``"vent"``.
    * ``sim_pressure_target_abs_mbar`` - the setpoint in absolute mbar, or None.
    * ``sim_pressure_ramp_mbar_s`` - the rate limit of the approach, or None.
    * ``sim_vent_until`` - simulated time at which the running vent reaches ambient.

    Options: ``pressure_time_constant_s`` (15), ``ultimate_pressure_mbar`` (2,
    absolute) and ``supply_pressure_mbar`` (6000, absolute) - without the
    option, the pump gets at least as low and the supply at least as high as
    the setpoints the device's ``limits`` allow, so that a generic twin reaches
    what its driver accepts; ``leak_time_constant_s`` (1800),
    ``vent_time_constant_s`` (4), and those of ``SimPressureSensing`` (without
    ``sensor_min_mbar`` / ``sensor_max_mbar`` the gauge covers what the pump
    and the supply can produce).
    """

    def sim_init(self) -> None:
        self.sim_pressure_mode: Literal["hold", "control", "vent"] = "hold"
        self.sim_pressure_target_abs_mbar: float | None = None
        self.sim_pressure_ramp_mbar_s: float | None = None
        self.sim_vent_until = 0.0

    async def sim_stop(self) -> None:
        self._sim_pressure_end_control()

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command == "set_pressure":
            self._sim_pressure_check_setpoint(params.get("pressure_mbar"), params.get("reference"))

    def _sim_pressure_reach(self) -> tuple[float, float]:
        """Lowest and highest absolute pressure that the pump and the supply can produce."""
        accepted = driver_limit(self, "set_pressure", "pressure_mbar")
        offset = self._sim_pressure_offset()
        low: Any = getattr(self.options, "ultimate_pressure_mbar", None)
        if low is None:
            bottom: Any = accepted.get("min")
            low = min(2.0, max(_BEST_VACUUM_MBAR, bottom + offset)) if _is_number(bottom) else 2.0
        high: Any = getattr(self.options, "supply_pressure_mbar", None)
        if high is None:
            top: Any = accepted.get("max")
            high = max(6000.0, top + offset) if _is_number(top) else 6000.0
        return float(low), float(high)

    def _sim_pressure_gauge_range(self) -> tuple[float, float]:
        low, high = super()._sim_pressure_gauge_range()
        # A controller's gauge is chosen for what the controller can produce.
        reach_low, reach_high = self._sim_pressure_reach()
        if getattr(self.options, "sensor_min_mbar", None) is None:
            low = min(low, reach_low / 2)
        if getattr(self.options, "sensor_max_mbar", None) is None:
            high = max(high, reach_high + 1000.0)
        return low, high

    def _sim_pressure_evolve(self, pressure: float, dt: float) -> float:
        """Pressure after ``dt`` seconds in the current mode, starting from ``pressure``."""
        if dt <= 0:
            return pressure
        ambient = self._sim_pressure_ambient()
        if self.sim_pressure_mode == "vent":
            return _lag(pressure, ambient, dt, float(getattr(self.options, "vent_time_constant_s", 4.0)))
        if self.sim_pressure_mode != "control" or self.sim_pressure_target_abs_mbar is None:
            return _lag(pressure, ambient, dt, float(getattr(self.options, "leak_time_constant_s", 1800.0)))
        low, high = self._sim_pressure_reach()
        target = min(max(self.sim_pressure_target_abs_mbar, low), high)
        tau = max(0.0, float(getattr(self.options, "pressure_time_constant_s", 15.0)))
        rate = self.sim_pressure_ramp_mbar_s
        gap = target - pressure
        if rate is not None and abs(gap) > rate * tau:
            if rate <= 0:
                # The schema only lets positive rates through; a rate of nothing (a direct call,
                # injected state) is a pressure that does not move, not a division by zero.
                return pressure
            # Far from the target the lag would be faster than the ramp allows: a straight line at
            # the ramp rate, up to the point where the lag is exactly that fast.
            linear_s = (abs(gap) - rate * tau) / rate
            if dt <= linear_s:
                return pressure + math.copysign(rate * dt, gap)
            pressure = target - math.copysign(rate * tau, gap)
            dt -= linear_s
        return _lag(pressure, target, dt, tau)

    def _sim_pressure_advance(self) -> None:
        """Bring ``sim_pressure_mbar`` up to the present, ending a vent that is over."""
        now = self.clock.now()
        if self.sim_pressure_mode == "vent" and now >= self.sim_vent_until:
            # The valve closed when ambient was reached, not when somebody next looked.
            if float(getattr(self.options, "vent_time_constant_s", 4.0)) <= 0:
                self.sim_pressure_mbar = self._sim_pressure_ambient()  # an instant vent takes no time
            else:
                self.sim_pressure_mbar = self._sim_pressure_evolve(
                    self.sim_pressure_mbar, self.sim_vent_until - self.sim_pressure_at
                )
            self.sim_pressure_at = max(self.sim_pressure_at, self.sim_vent_until)
            self.sim_pressure_mode = "hold"
        self.sim_pressure_mbar = self._sim_pressure_evolve(self.sim_pressure_mbar, now - self.sim_pressure_at)
        self.sim_pressure_at = now

    def _sim_pressure_now(self) -> float:
        self._sim_pressure_advance()
        return self.sim_pressure_mbar

    def _sim_pressure_check_setpoint(self, pressure_mbar: float | None, reference: str | None) -> None:
        """Refuse a setpoint the controller cannot take now; changes nothing (shared with ``sim_precheck``)."""
        own = self.sim_pressure_reference
        if reference is not None and reference != own:
            raise InvalidParametersError(
                f"this device measures {own} pressure; a setpoint in {reference} pressure is refused, "
                "not converted",
                hint=f"Give the setpoint as {own} pressure, with reference='{own}' "
                "(gauge = absolute - ambient, about 1013 mbar).",
            )
        if pressure_mbar is not None and pressure_mbar + self._sim_pressure_offset() < 0:
            raise InvalidParametersError(
                f"{pressure_mbar:g} mbar {own} is below a perfect vacuum",
                hint="A vacuum cannot be lower than 0 mbar absolute (about -1013 mbar gauge).",
            )
        if self.sim_pressure_mode == "vent" and self.clock.now() < self.sim_vent_until:
            raise InterlockError(
                "the volume is being vented; a new setpoint is refused until the vent has finished",
                hint="Wait for vent to finish (pressure_mbar back at ambient), then set the pressure again.",
            )

    def _sim_pressure_end_control(self) -> None:
        """Stop the pump and close the supply; a vent that is under way runs on."""
        self._sim_pressure_advance()
        if self.sim_pressure_mode == "control":
            self.sim_pressure_mode = "hold"
        self.sim_pressure_target_abs_mbar = None
        self.sim_pressure_ramp_mbar_s = None

    async def set_pressure(
        self,
        pressure_mbar: float,
        reference: Literal["absolute", "gauge"],
        ramp_rate_mbar_s: float | None = None,
    ) -> None:
        self._sim_pressure_check_setpoint(pressure_mbar, reference)
        self._sim_pressure_advance()
        self.sim_pressure_mode = "control"
        self.sim_pressure_target_abs_mbar = pressure_mbar + self._sim_pressure_offset()
        self.sim_pressure_ramp_mbar_s = None if ramp_rate_mbar_s is None else float(ramp_rate_mbar_s)

    async def vent(self) -> None:
        self._sim_pressure_advance()
        if self.sim_pressure_mode != "vent":
            distance = abs(self.sim_pressure_mbar - self._sim_pressure_ambient())
            tau = max(0.0, float(getattr(self.options, "vent_time_constant_s", 4.0)))
            duration = (
                tau * math.log(distance / _VENT_TOLERANCE_MBAR) if distance > _VENT_TOLERANCE_MBAR else 0.0
            )
            self.sim_pressure_mode = "vent"
            self.sim_pressure_target_abs_mbar = None
            self.sim_pressure_ramp_mbar_s = None
            self.sim_vent_until = self.clock.now() + duration
        # Wait for the end of the vent, whoever started it.  Cancelling this wait leaves the
        # valve open: the vent is over when its time is up, not when the command gives up.
        total = max(self.sim_vent_until - self.clock.now(), 1e-9)
        while (left := self.sim_vent_until - self.clock.now()) > 0:
            await self.clock.sleep(min(1.0, left))
            left = max(0.0, self.sim_vent_until - self.clock.now())
            report_progress(1.0 - left / total, f"venting: {left:.0f} s remaining")
        self._sim_pressure_advance()

    async def stop_pressure_control(self) -> None:
        self._sim_pressure_end_control()

    async def target_pressure_mbar(self) -> float | None:
        if self.sim_pressure_target_abs_mbar is None:
            return None
        # Rounded far below any gauge's resolution, so that the setpoint reads back exactly as it
        # was given although it is kept in absolute mbar (-333.3 gauge, not -333.29999999999995).
        return round(self.sim_pressure_target_abs_mbar - self._sim_pressure_offset(), 9)
