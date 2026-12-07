"""Simulated programmable DC power supply driving a resistive load.

The terminal voltage is one number brought up to date from the simulated
clock whenever it is read or the output changes: it slews to the operating
point when the output is on and bleeds away when it is off.  The operating
point - constant voltage or constant current - follows from the setpoints and
the load by Ohm's law.  No background task runs, and reading the output twice
does not move it.

Helpers are named ``_sim_psu_...``: mixins end up in one class with the
mixins of other capabilities, where a shorter name (``_advance``) would
silently replace, or be replaced by, another mixin's helper of the same name.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from typing import Any, Literal

from labmux.capabilities.power_supply import PowerSupply
from labmux.errors import InterlockError, InvalidParametersError
from labmux.sim.base import SimClock
from labmux.sim.limits import driver_limit

__all__ = ["SimPowerSupply"]


def _first_number(*candidates: object) -> float:
    """The first of ``candidates`` that is a number; the last one is the default and must be one."""
    for candidate in candidates:
        if isinstance(candidate, int | float) and not isinstance(candidate, bool):
            return float(candidate)
    raise TypeError("no number among the candidates")


class SimPowerSupply(PowerSupply):
    """Simulated single-output 30 V / 5 A bench supply, unipolar, with a 100 ohm resistor as its load.

    While the output is on, the terminal voltage settles to the operating
    point within milliseconds (time constant ``slew_time_constant_s``): the
    voltage setpoint if the load draws less than the current limit ("cv"),
    otherwise limit x resistance ("cc").  ``disable_output`` (and ``stop()``)
    opens the output: the measured current drops to zero at once, but the
    output capacitors discharge through the bleeder only gradually
    (``discharge_time_constant_s``, taken as the same for every load), so
    ``output_voltage_v`` falls over a few seconds, as the capability warns.
    Setpoints are kept when the output is switched off.

    As the capability asks, ``enable_output`` is refused (``sim_precheck`` and
    the command itself) until ``set_output`` has been called since the device
    was last connected: setpoints from before a reconnect stay in the
    instrument and can be read, but have to be given again before they may
    reach the load.  Setpoints beyond the ratings are refused; by default the
    output is unipolar, so negative voltages are refused too.

    Simulation state:

    * ``sim_voltage_set_v``, ``sim_current_limit_a`` - the setpoints.
    * ``sim_output_on`` - whether the output is switched on.
    * ``sim_setpoints_given`` - whether set_output has been called since connecting;
      enable_output needs it.
    * ``sim_load_ohm`` - resistance of the load, or None for open terminals; set it to
      change the load (takes effect from the last update of the voltage).
    * ``sim_output_v`` - true terminal voltage at ``sim_output_at`` (simulated seconds).
    * ``sim_output_at`` - simulated time of that value.

    Options: ``max_voltage_v`` (30), ``min_voltage_v`` (0) and
    ``max_current_a`` (5) - without the option, what the device's ``limits``
    allow for ``set_output``, so that a generic twin has its driver's ratings
    and polarity; ``load_resistance_ohm`` (100), ``slew_time_constant_s``
    (0.02), ``discharge_time_constant_s`` (2).
    """

    # Provided by SimDevice.
    clock: SimClock
    options: Any
    noise: Callable[[float], float]

    def sim_init(self) -> None:
        self.sim_voltage_set_v = 0.0
        self.sim_current_limit_a = 0.0
        self.sim_output_on = False
        self.sim_setpoints_given = False
        load = getattr(self.options, "load_resistance_ohm", 100.0)
        self.sim_load_ohm: float | None = None if load is None else float(load)
        self.sim_output_v = 0.0
        self.sim_output_at = self.clock.now()

    async def sim_connect(self) -> None:
        # Whatever is in the instrument now was set before this connection - "by an earlier
        # user", as far as the capability is concerned - and must be given again to be applied.
        self.sim_setpoints_given = False

    async def sim_stop(self) -> None:
        self._sim_psu_switch(False)

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command == "set_output":
            self._sim_psu_check_setpoints(params.get("voltage_v"), params.get("current_limit_a"))
        elif command == "enable_output":
            self._sim_psu_check_enable()

    def _sim_psu_ratings(self) -> tuple[float, float, float]:
        """Lowest and highest voltage, and highest current limit, the output takes."""
        volts = driver_limit(self, "set_output", "voltage_v")
        amps = driver_limit(self, "set_output", "current_limit_a")
        return (
            _first_number(getattr(self.options, "min_voltage_v", None), volts.get("min"), 0.0),
            _first_number(getattr(self.options, "max_voltage_v", None), volts.get("max"), 30.0),
            _first_number(getattr(self.options, "max_current_a", None), amps.get("max"), 5.0),
        )

    def _sim_psu_check_setpoints(self, voltage_v: float | None, current_limit_a: float | None) -> None:
        """Refuse setpoints beyond the ratings; changes nothing (shared with ``sim_precheck``)."""
        min_v, max_v, max_a = self._sim_psu_ratings()
        if voltage_v is not None and not min_v <= voltage_v <= max_v:
            unipolar = min_v >= 0
            raise InvalidParametersError(
                f"{voltage_v:g} V is outside the output's range ({min_v:g} to {max_v:g} V"
                + ("; it is unipolar)" if unipolar else ")"),
                hint=f"Choose a voltage between {min_v:g} and {max_v:g} V"
                + ("; for reversed polarity, rewire the load." if unipolar else "."),
            )
        if current_limit_a is not None and current_limit_a > max_a:
            raise InvalidParametersError(
                f"a current limit of {current_limit_a:g} A is above the output's rating ({max_a:g} A)",
                hint=f"Choose a current limit between 0 and {max_a:g} A.",
            )

    def _sim_psu_check_enable(self) -> None:
        """Refuse to energise setpoints nobody has given on this connection; changes nothing."""
        if not self.sim_setpoints_given:
            raise InterlockError(
                "the output cannot be switched on before its setpoints have been given on this connection",
                hint="Call set_output with the voltage and current limit the load needs, then "
                "enable_output. Setpoints left in the instrument from earlier are not applied unseen.",
            )

    def _sim_psu_operating_point(self) -> tuple[float, Literal["off", "cv", "cc"]]:
        """Terminal voltage the output settles at, and the mode it settles in."""
        if not self.sim_output_on:
            return 0.0, "off"
        if self.sim_load_ohm is None:
            return self.sim_voltage_set_v, "cv"
        limited = self.sim_current_limit_a * max(0.0, self.sim_load_ohm)
        if abs(self.sim_voltage_set_v) <= limited:
            return self.sim_voltage_set_v, "cv"
        return math.copysign(limited, self.sim_voltage_set_v), "cc"

    def _sim_psu_advance(self) -> None:
        """Bring ``sim_output_v`` up to the present."""
        now = self.clock.now()
        target, _ = self._sim_psu_operating_point()
        name, default = (
            ("slew_time_constant_s", 0.02) if self.sim_output_on else ("discharge_time_constant_s", 2.0)
        )
        tau = float(getattr(self.options, name, default))
        dt = now - self.sim_output_at
        if dt > 0:
            # A time constant of 0 is an output that settles at once.
            decay = math.exp(-dt / tau) if tau > 0 else 0.0
            self.sim_output_v = target + (self.sim_output_v - target) * decay
        self.sim_output_at = now

    def _sim_psu_switch(self, on: bool) -> None:
        self._sim_psu_advance()
        self.sim_output_on = on

    async def set_output(self, voltage_v: float, current_limit_a: float) -> None:
        self._sim_psu_check_setpoints(voltage_v, current_limit_a)
        self._sim_psu_advance()
        self.sim_voltage_set_v = float(voltage_v)
        self.sim_current_limit_a = float(current_limit_a)
        self.sim_setpoints_given = True

    async def enable_output(self) -> None:
        self._sim_psu_check_enable()
        self._sim_psu_switch(True)

    async def disable_output(self) -> None:
        self._sim_psu_switch(False)

    async def output_enabled(self) -> bool:
        return self.sim_output_on

    async def output_voltage_v(self) -> float:
        self._sim_psu_advance()
        return self.sim_output_v + self.noise(0.001)

    async def output_current_a(self) -> float:
        self._sim_psu_advance()
        if not self.sim_output_on or self.sim_load_ohm is None:
            return 0.0
        if self.sim_load_ohm <= 0:
            # A short circuit: the supply delivers its limit at 0 V - and nothing at a setpoint of 0 V.
            shorted = 0.0 if self.sim_voltage_set_v == 0 else self.sim_current_limit_a
            return math.copysign(shorted, self.sim_voltage_set_v) + self.noise(0.0002)
        return self.sim_output_v / self.sim_load_ohm + self.noise(0.0002)

    async def target_voltage_v(self) -> float:
        return self.sim_voltage_set_v

    async def current_limit_a(self) -> float:
        return self.sim_current_limit_a

    async def output_mode(self) -> Literal["off", "cv", "cc"]:
        return self._sim_psu_operating_point()[1]
