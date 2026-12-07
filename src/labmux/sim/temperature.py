"""Simulated temperature sensing and control.

The simulated block (or bath, or chamber) is a single thermal mass.  Its
temperature is never stepped by a background task: it is computed in closed
form from the last known value and the simulated time since then, every time
it is read or the setpoint changes.

The model is the one a regulated heater/cooler shows from outside: while the
temperature is far from the goal the heater runs flat out, so it changes at a
constant maximum rate (or at the requested ramp rate, if slower); close to the
goal the controller backs off and the temperature approaches it as a first
order system.  With control off the mass drifts towards ambient by Newton
cooling, more slowly.  The two regimes join smoothly where the exponential's
slope equals the rate limit, so the result does not depend on how often it is
read.

The mixin itself refuses no setpoint unless it is told the instrument's range
(options ``min_temperature_c`` / ``max_temperature_c``).  What an instrument
can reach is published through its ``limits``, which the core enforces before
a command gets here; a generic twin has no options of its own and must accept
exactly what the driver it stands in for accepts - a 310 degC hotplate as
much as a -80 degC freezer.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from labmux.capabilities.temperature import TemperatureControl, TemperatureSensing
from labmux.errors import InvalidParametersError

if TYPE_CHECKING:
    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimTemperatureControl", "SimTemperatureSensing"]

#: Floor for time constants and rates taken from the options, so that a zero cannot divide.
_TINY = 1e-9


def _approach(start: float, goal: float, dt: float, tau_s: float, rate_c_s: float) -> float:
    """Temperature after ``dt`` seconds of moving from ``start`` towards ``goal``.

    First-order with time constant ``tau_s``, but never faster than
    ``rate_c_s`` (degrees per second; ``math.inf`` for no limit).
    """
    if dt <= 0:
        return start
    tau_s = max(tau_s, _TINY)
    rate_c_s = max(rate_c_s, _TINY)
    gap = goal - start
    knee = rate_c_s * tau_s  # beyond this distance the rate limit governs
    if abs(gap) > knee:
        linear_s = (abs(gap) - knee) / rate_c_s
        if dt <= linear_s:
            return start + math.copysign(rate_c_s * dt, gap)
        start = goal - math.copysign(knee, gap)
        dt -= linear_s
    return goal + (start - goal) * math.exp(-dt / tau_s)


class SimTemperatureSensing(TemperatureSensing):
    """Simulated temperature probe on a thermal mass that drifts towards ambient.

    On its own the mass sits at ambient; set ``sim_temperature_c`` (and
    ``sim_temperature_at`` to ``self.clock.now()``) to put something warm or
    cold on it, and it relaxes back to ambient with ``cooling_tau_s``.

    Simulation state:
        sim_temperature_c: true temperature at time ``sim_temperature_at`` (degC).
        sim_temperature_at: simulated time of that value (s, ``self.clock.now()``).
        sim_temperature_ambient_c: room temperature the mass drifts towards (degC).

    Options:
        ambient_c (22.0): initial ambient temperature.
        cooling_tau_s (600.0): time constant of the drift towards ambient.
        temperature_noise_c (0.05): standard deviation of a reading, a typical
            Pt100 resolution.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel

        def noise(self, sigma: float) -> float: ...

    def sim_init(self) -> None:
        self.sim_temperature_ambient_c = float(getattr(self.options, "ambient_c", 22.0))
        self.sim_temperature_c = self.sim_temperature_ambient_c
        self.sim_temperature_at = self.clock.now()

    def _sim_thermal_goal(self) -> tuple[float, float, float, float | None]:
        """Where the temperature is heading.

        (goal degC, time constant s, rate limit degC/s, temperature it is held at when it
        gets there on its way to the goal - or None).
        """
        drift_tau_s = float(getattr(self.options, "cooling_tau_s", 600.0))
        return self.sim_temperature_ambient_c, drift_tau_s, math.inf, None

    def _sim_advance_temperature(self) -> float:
        """Bring ``sim_temperature_c`` up to the present and return it."""
        now = self.clock.now()
        goal, tau_s, rate, held_at = self._sim_thermal_goal()
        value = _approach(self.sim_temperature_c, goal, now - self.sim_temperature_at, tau_s, rate)
        self.sim_temperature_c = value if held_at is None else max(value, held_at)
        self.sim_temperature_at = now
        return self.sim_temperature_c

    async def temperature_c(self) -> float:
        """The temperature measured right now, with probe noise."""
        noise = float(getattr(self.options, "temperature_noise_c", 0.05))
        return round(self._sim_advance_temperature() + self.noise(noise), 3)


class SimTemperatureControl(SimTemperatureSensing, TemperatureControl):
    """Simulated heater/cooler (a Peltier block, a bath) holding one setpoint.

    Heats and cools at up to ``max_ramp_c_min`` (or the requested
    ``ramp_rate_c_min``, if slower), then settles on the setpoint as a first
    order system with ``temperature_tau_s``: a 60 degC setpoint from room
    temperature is reached in a few minutes, not at once.  Switched off, the
    block drifts back to ambient.  ``stop()`` switches heating and cooling off,
    as on a typical heater; set the option ``temperature_hold_on_stop`` for
    cold storage, whose safe state is to keep holding.

    An instrument that only heats (a hotplate, a heater-shaker, an incubator
    without a compressor) sets ``temperature_active_cooling`` to False: above
    its setpoint it then gives heat away only as fast as the room takes it
    (``cooling_tau_s``) and is held when it gets down to the setpoint, and a
    setpoint below room temperature is never reached - the block follows the
    room.

    With ``min_temperature_c`` / ``max_temperature_c`` set, setpoints outside
    them are refused, as the instrument's firmware would - when the request is
    made (``sim_precheck``), before anyone is asked to approve it.  Without
    them only the device's published ``limits`` apply.

    Simulation state (in addition to :class:`SimTemperatureSensing`):
        sim_target_temperature_c: active setpoint (degC), or None while off.
        sim_temperature_ramp_c_min: requested ramp rate, or None for full speed.

    Options:
        temperature_tau_s (30.0): settling time constant near the setpoint.
        max_ramp_c_min (30.0): fastest the block can heat or cool.
        temperature_active_cooling (True): whether it can take heat out as well.
        min_temperature_c (none), max_temperature_c (none): reachable range;
            a setpoint outside it is refused.
        temperature_hold_on_stop (False): keep the setpoint on ``stop()``.
    """

    def sim_init(self) -> None:
        self.sim_target_temperature_c: float | None = None
        self.sim_temperature_ramp_c_min: float | None = None

    async def sim_stop(self) -> None:
        if not getattr(self.options, "temperature_hold_on_stop", False):
            await self.stop_temperature_control()

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command == "set_temperature" and params.get("temperature_c") is not None:
            self._sim_check_temperature_setpoint(float(params["temperature_c"]))

    def _sim_check_temperature_setpoint(self, temperature_c: float) -> None:
        """Refuse a setpoint outside the range the options give this instrument."""
        low = getattr(self.options, "min_temperature_c", None)
        high = getattr(self.options, "max_temperature_c", None)
        if (low is None or temperature_c >= low) and (high is None or temperature_c <= high):
            return
        if low is not None and high is not None:
            reach = f"between {low:g} and {high:g} degC"
        elif low is not None:
            reach = f"of at least {low:g} degC"
        else:
            reach = f"of at most {high:g} degC"
        raise InvalidParametersError(
            f"a setpoint of {temperature_c:g} degC is outside what this instrument can reach "
            f"(it holds temperatures {reach})",
            hint=f"Choose a temperature {reach}. The setpoint was not changed.",
        )

    def _sim_thermal_goal(self) -> tuple[float, float, float, float | None]:
        target = self.sim_target_temperature_c
        if target is None:
            return super()._sim_thermal_goal()
        if not getattr(self.options, "temperature_active_cooling", True):
            ambient, drift_tau_s, unlimited, _ = super()._sim_thermal_goal()
            if target < ambient:
                # A heater cannot hold a block below the temperature of the room: it follows the room.
                return ambient, drift_tau_s, unlimited, None
            if self.sim_temperature_c > target:
                # Nothing takes heat out: the block cools as the room lets it, down to the setpoint.
                return ambient, drift_tau_s, unlimited, target
        rate_c_min = float(getattr(self.options, "max_ramp_c_min", 30.0))
        if self.sim_temperature_ramp_c_min is not None:
            rate_c_min = min(rate_c_min, self.sim_temperature_ramp_c_min)
        tau_s = float(getattr(self.options, "temperature_tau_s", 30.0))
        return target, tau_s, rate_c_min / 60.0, None

    async def set_temperature(self, temperature_c: float, ramp_rate_c_min: float | None = None) -> None:
        """Accept the setpoint and start regulating towards it; returns at once."""
        self._sim_check_temperature_setpoint(float(temperature_c))
        self._sim_advance_temperature()  # the old goal applied until now
        self.sim_target_temperature_c = float(temperature_c)
        self.sim_temperature_ramp_c_min = None if ramp_rate_c_min is None else float(ramp_rate_c_min)

    async def stop_temperature_control(self) -> None:
        """Switch heating and cooling off; the block drifts towards ambient."""
        self._sim_advance_temperature()
        self.sim_target_temperature_c = None
        self.sim_temperature_ramp_c_min = None

    async def target_temperature_c(self) -> float | None:
        """The active setpoint, or None while control is off."""
        return self.sim_target_temperature_c
