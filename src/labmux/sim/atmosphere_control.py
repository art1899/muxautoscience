"""Simulated chamber atmosphere: CO2, oxygen and humidity of an incubator.

Each quantity relaxes as a first-order system, computed in closed form from
the simulated clock whenever it is read or a setpoint changes.  What it
relaxes towards, and how fast, depends on what the instrument can physically
do: a CO2 incubator can let CO2 in but not take it out, lowers oxygen by
letting nitrogen in, raises it only if it has an oxygen supply, and can
humidify from its water pan but not dry the chamber.  Moving the "wrong" way
therefore happens only as fast as the chamber leaks to room air.  With control
off, everything drifts towards room air at the leak rate.

The gases share one chamber, so they are not independent: CO2 that is let in
displaces oxygen along with the nitrogen.  The model therefore follows oxygen
as its share of the gas that is not CO2 - which CO2 leaves alone, nitrogen
lowers and oxygen raises - so that CO2 and oxygen can never add up to more
than 100 %.  At 5 % CO2 an incubator that does not regulate oxygen reads
19.9 % of it, not the 20.9 % of room air.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from labmux.capabilities.atmosphere_control import AtmosphereControl
from labmux.errors import InvalidParametersError

if TYPE_CHECKING:
    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimAtmosphereControl"]

#: Room air: CO2 %, O2 %, relative humidity %.
_ROOM = {"co2": 0.04, "o2": 20.9, "humidity": 45.0}
#: Time constants (s) of the active approach: CO2 injection recovers in minutes,
#: nitrogen purging takes longer, humidity from a water pan longer still.
_ACTIVE_TAU_S = {"co2": 300.0, "o2": 600.0, "humidity": 1800.0}
_NOISE = {"co2": 0.05, "o2": 0.1, "humidity": 0.5}
#: "Air has about 21 % oxygen": holding more than this takes an oxygen supply.
_AIR_O2_MAX_PCT = 21.0
#: Floor for time constants and for the gas that is not CO2, so that a zero cannot divide.
_TINY = 1e-6


def _relax(
    value: float,
    target: float | None,
    room: float,
    dt: float,
    active_tau_s: float,
    leak_tau_s: float,
    *,
    up: bool,
    down: bool,
) -> float:
    """Where a quantity is ``dt`` seconds on.

    Not regulated (``target`` None), it drifts towards ``room`` as the chamber
    leaks.  Regulated, what happens depends on which way the instrument can
    drive it (``up``, ``down``):

    * towards the setpoint, and it can hold the chamber there against the
      leak: a quick approach that ends on the setpoint;
    * towards the setpoint, but the leak pulls the same way and nothing pushes
      back (a humidifier asked for less than room humidity, from below): driven
      to the setpoint, then carried on to ``room`` by the leak;
    * not towards the setpoint: only the leak moves it, and where the leak
      carries it to the setpoint the controller holds it there, if it can.

    Each case is a closed form, and so is the change from one to the next: the
    result does not depend on how the time is cut into steps.
    """
    drift = room + (value - room) * math.exp(-dt / leak_tau_s)
    if target is None:
        return drift
    towards = (value < target and up) or (value > target and down)
    holdable = target == room or (up if target > room else down)
    if towards and holdable:
        return target + (value - target) * math.exp(-dt / active_tau_s)
    if towards:
        # The setpoint lies between here and room air.  Drive and leak together would settle
        # beyond it, so it is reached after a finite time; from then on there is only the leak.
        pull = 1 / active_tau_s + 1 / leak_tau_s
        beyond = (target / active_tau_s + room / leak_tau_s) / pull
        gap = target - beyond  # none in a chamber so tight that it does not leak at all
        reached_s = math.log((value - beyond) / gap) / pull if gap else math.inf
        if dt < reached_s:
            return beyond + (value - beyond) * math.exp(-dt * pull)
        return room + (target - room) * math.exp(-(dt - reached_s) / leak_tau_s)
    if holdable and min(value, drift) <= target <= max(value, drift):
        return target  # the leak has carried it to the setpoint, or it was there already
    return drift


class SimAtmosphereControl(AtmosphereControl):
    """Simulated tri-gas incubator chamber (CO2, N2 for low oxygen, humidity pan).

    Setpoints take effect at once and are approached over minutes (CO2) to
    tens of minutes (humidity).  CO2 and humidity can only be driven up, and
    oxygen down; they go the other way only as fast as the chamber leaks
    (``atmosphere_leak_tau_s``), and no further than room air.

    CO2 displaces oxygen: with oxygen not regulated it reads
    20.9 % x (100 - CO2 %) / 100, and CO2 and oxygen never add up to more than
    100 %.  A regulated oxygen level settles on its setpoint when CO2 has
    settled on its own.

    Oxygen is driven up as well where the chamber has an oxygen supply.  With
    ``o2_max_pct`` given, that is where it is above 21.  Without the option -
    a generic twin - the chamber has a supply for the setpoints that need one:
    those that ask for more oxygen than air holds once CO2 has taken its share.
    The instrument has accepted such a setpoint, and its twin must get there,
    or a protocol that waits for the reading would never end.  Without a
    supply, such a setpoint is never reached: the reading stays at what air
    gives.

    Refused when the request is made (``sim_precheck``) and again in the
    command: CO2 and oxygen setpoints that add up to more than 100 %, and -
    with ``o2_max_pct`` set - an oxygen setpoint above it.  Without the option
    only the device's published ``limits`` apply, as a generic twin needs.

    ``stop_atmosphere_control`` closes the inlets and stops humidifying, and so
    does ``stop()`` unless the option ``atmosphere_hold_on_stop`` is set - the
    safe state of an incubator with cultures is to keep regulating.

    Simulation state:
        sim_co2_pct, sim_o2_pct, sim_humidity_pct: true values at ``sim_atmosphere_at``.
        sim_atmosphere_at: simulated time of those values (s).
        sim_target_co2_pct, sim_target_o2_pct, sim_target_humidity_pct: active
            setpoints, None where not regulated.

    Options:
        atmosphere_leak_tau_s (3600.0): time constant of the exchange with room air.
        o2_max_pct (none): highest oxygen setpoint; 21 for a chamber without an
            oxygen supply, more for one with it.
        atmosphere_hold_on_stop (False): keep regulating on ``stop()``.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel

        def noise(self, sigma: float) -> float: ...

    def sim_init(self) -> None:
        self.sim_co2_pct = _ROOM["co2"]
        self.sim_o2_pct = _ROOM["o2"]
        self.sim_humidity_pct = _ROOM["humidity"]
        self.sim_atmosphere_at = self.clock.now()
        self.sim_target_co2_pct: float | None = None
        self.sim_target_o2_pct: float | None = None
        self.sim_target_humidity_pct: float | None = None

    async def sim_stop(self) -> None:
        if not getattr(self.options, "atmosphere_hold_on_stop", False):
            await self.stop_atmosphere_control()

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command == "set_atmosphere":
            self._sim_check_atmosphere(params.get("co2_pct"), params.get("o2_pct"))

    # -- the model ------------------------------------------------------------

    def _sim_oxygen_supply(self, share_target: float | None) -> bool:
        """Whether the chamber can let oxygen in, and not only displace it."""
        highest = getattr(self.options, "o2_max_pct", None)
        if highest is not None:
            return bool(highest > _AIR_O2_MAX_PCT)
        # Not said: it has one where the setpoint that was accepted cannot be reached without.
        return share_target is not None and share_target > _ROOM["o2"]

    def _sim_advance_atmosphere(self) -> None:
        """Bring the chamber up to the present."""
        now = self.clock.now()
        dt = now - self.sim_atmosphere_at
        if dt <= 0:
            return
        leak_tau_s = max(float(getattr(self.options, "atmosphere_leak_tau_s", 3600.0)), _TINY)
        co2_target, o2_target = self.sim_target_co2_pct, self.sim_target_o2_pct
        rest = 100.0 - _ROOM["co2"]  # percent of room air that is not CO2
        # Oxygen as its share of the gas that is not CO2, scaled to read as percent in room air.
        share = min(self.sim_o2_pct * rest / max(100.0 - self.sim_co2_pct, _TINY), rest)
        share_target = None
        if o2_target is not None:
            # The share that gives the oxygen setpoint once CO2 has settled: on its setpoint, or
            # on room air where it is not regulated or the setpoint is below what the room holds.
            settled = _ROOM["co2"] if co2_target is None else max(co2_target, _ROOM["co2"])
            share_target = min(o2_target * rest / max(100.0 - settled, _TINY), rest)
        co2 = _relax(
            self.sim_co2_pct,
            co2_target,
            _ROOM["co2"],
            dt,
            _ACTIVE_TAU_S["co2"],
            leak_tau_s,
            up=True,
            down=False,
        )
        share = _relax(
            share,
            share_target,
            _ROOM["o2"],
            dt,
            _ACTIVE_TAU_S["o2"],
            leak_tau_s,
            up=self._sim_oxygen_supply(share_target),
            down=True,
        )
        self.sim_co2_pct = co2
        self.sim_o2_pct = share * max(100.0 - co2, _TINY) / rest
        self.sim_humidity_pct = _relax(
            self.sim_humidity_pct,
            self.sim_target_humidity_pct,
            _ROOM["humidity"],
            dt,
            _ACTIVE_TAU_S["humidity"],
            leak_tau_s,
            up=True,
            down=False,
        )
        self.sim_atmosphere_at = now

    def _sim_measure_atmosphere(self, name: str, value: float) -> float:
        return round(min(100.0, max(0.0, value + self.noise(_NOISE[name]))), 2)

    def _sim_check_atmosphere(self, co2_pct: float | None, o2_pct: float | None) -> None:
        """Raise if these setpoints cannot be accepted now; changes nothing."""
        highest = getattr(self.options, "o2_max_pct", None)
        if o2_pct is not None and highest is not None and o2_pct > highest:
            why = (
                "; it lowers oxygen with nitrogen and has no oxygen supply"
                if highest <= _AIR_O2_MAX_PCT
                else ""
            )
            raise InvalidParametersError(
                f"an oxygen setpoint of {o2_pct:g} % is above what this chamber can hold "
                f"({highest:g} %){why}",
                hint=f"Choose o2_pct of at most {highest:g}. No setpoint was changed.",
            )
        co2 = co2_pct if co2_pct is not None else self.sim_target_co2_pct
        o2 = o2_pct if o2_pct is not None else self.sim_target_o2_pct
        if co2 is not None and o2 is not None and co2 + o2 > 100:
            raise InvalidParametersError(
                f"CO2 {co2:g} % and oxygen {o2:g} % add up to more than 100 %",
                hint="Lower one of them, in this call if both are to change. No setpoint was changed.",
            )

    # -- the capability ---------------------------------------------------------

    async def set_atmosphere(
        self,
        co2_pct: float | None = None,
        o2_pct: float | None = None,
        humidity_pct: float | None = None,
    ) -> None:
        """Change the setpoints given; returns at once, the chamber follows over minutes."""
        self._sim_check_atmosphere(co2_pct, o2_pct)
        self._sim_advance_atmosphere()  # the old setpoints applied until now
        if co2_pct is not None:
            self.sim_target_co2_pct = float(co2_pct)
        if o2_pct is not None:
            self.sim_target_o2_pct = float(o2_pct)
        if humidity_pct is not None:
            self.sim_target_humidity_pct = float(humidity_pct)

    async def stop_atmosphere_control(self) -> None:
        """Close the gas inlets and stop humidifying; the chamber drifts towards room air."""
        self._sim_advance_atmosphere()
        self.sim_target_co2_pct = None
        self.sim_target_o2_pct = None
        self.sim_target_humidity_pct = None

    async def co2_pct(self) -> float:
        """Measured CO2 concentration."""
        self._sim_advance_atmosphere()
        return self._sim_measure_atmosphere("co2", self.sim_co2_pct)

    async def o2_pct(self) -> float:
        """Measured oxygen concentration."""
        self._sim_advance_atmosphere()
        return self._sim_measure_atmosphere("o2", self.sim_o2_pct)

    async def humidity_pct(self) -> float:
        """Measured relative humidity."""
        self._sim_advance_atmosphere()
        return self._sim_measure_atmosphere("humidity", self.sim_humidity_pct)

    async def target_co2_pct(self) -> float | None:
        """The active CO2 setpoint, or None."""
        return self.sim_target_co2_pct

    async def target_o2_pct(self) -> float | None:
        """The active oxygen setpoint, or None."""
        return self.sim_target_o2_pct

    async def target_humidity_pct(self) -> float | None:
        """The active humidity setpoint, or None."""
        return self.sim_target_humidity_pct
