"""Simulated mass flow controller.

The true flow is one number brought up to date from the simulated clock
whenever it is read or the setpoint changes: it follows the setpoint as a
first-order lag, the way the control loop of a thermal mass flow controller
settles within a second or two.  No background task runs, and reading the
flow twice does not move it.

Helpers are named ``_sim_mfc_...``: mixins end up in one class with the
mixins of other capabilities, where a shorter name (``_advance``) would
silently replace, or be replaced by, another mixin's helper of the same name.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from typing import Any

from labmux.capabilities.gas_flow_control import GasFlowControl
from labmux.errors import InvalidParametersError
from labmux.sim.base import SimClock
from labmux.sim.limits import driver_limit

__all__ = ["SimGasFlowControl"]


class SimGasFlowControl(GasFlowControl):
    """Simulated thermal mass flow controller with a 1000 sccm full scale, set up for nitrogen.

    After a new setpoint the measured flow settles towards it with a time
    constant of ``flow_time_constant_s`` (0.7 s: settled to 1 % in about three
    seconds).  The flow only follows while the supply delivers gas: with
    ``sim_supply_ok`` false (cylinder shut or empty) it falls to zero whatever
    the setpoint, which is exactly what ``flow_rate_sccm`` is for spotting.
    ``stop_flow`` (and ``stop()``) ends flow control and closes the control
    valve; a setpoint of 0 closes it too, and stays the active setpoint.  Like
    a real control valve it is not a tight shut-off, so a trace
    (``valve_leak_sccm``) keeps passing through the closed valve while the
    supply is on.  Readings carry noise of 0.1 % of full scale and, as on real
    controllers, can read slightly below zero.  A setpoint above full scale is
    refused (``sim_precheck`` and ``set_flow_rate`` itself), as the instrument
    cannot meter it.

    Simulation state:

    * ``sim_flow_target_sccm`` - the active setpoint, or None while control is off.
    * ``sim_flow_sccm`` - true flow at ``sim_flow_at`` (simulated seconds).
    * ``sim_flow_at`` - simulated time of that value.
    * ``sim_supply_ok`` - whether the gas supply delivers; set False to simulate an
      empty or shut cylinder (takes effect from the last update of the flow).

    Options: ``full_scale_sccm`` (1000; without the option, the highest
    ``flow_rate_sccm`` the device's ``limits`` allow, so that a generic twin
    has its driver's full scale), ``flow_time_constant_s`` (0.7),
    ``valve_leak_sccm`` (0.05 % of full scale: 0.5), ``gas_type`` ("N2").
    """

    # Provided by SimDevice.
    clock: SimClock
    options: Any
    noise: Callable[[float], float]

    def sim_init(self) -> None:
        self.sim_flow_target_sccm: float | None = None
        # At rest the closed valve passes its trace of gas.
        self.sim_flow_sccm = self._sim_mfc_leak()
        self.sim_flow_at = self.clock.now()
        self.sim_supply_ok = True

    async def sim_stop(self) -> None:
        self._sim_mfc_close()

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command == "set_flow_rate":
            self._sim_mfc_check_setpoint(params.get("flow_rate_sccm"))

    def _sim_mfc_full_scale(self) -> float:
        full_scale = getattr(self.options, "full_scale_sccm", None)
        if full_scale is None:
            full_scale = driver_limit(self, "set_flow_rate", "flow_rate_sccm").get("max")
        if isinstance(full_scale, bool) or not isinstance(full_scale, int | float) or full_scale <= 0:
            return 1000.0
        return float(full_scale)

    def _sim_mfc_leak(self) -> float:
        """Flow through the closed control valve while the supply is on."""
        leak = getattr(self.options, "valve_leak_sccm", None)
        return 0.0005 * self._sim_mfc_full_scale() if leak is None else float(leak)

    def _sim_mfc_advance(self) -> None:
        """Bring ``sim_flow_sccm`` up to the present."""
        now = self.clock.now()
        if not self.sim_supply_ok:
            heading = 0.0
        else:
            # A setpoint below what the closed valve lets through closes the valve, no more.
            heading = max(self.sim_flow_target_sccm or 0.0, self._sim_mfc_leak())
        tau = float(getattr(self.options, "flow_time_constant_s", 0.7))
        dt = now - self.sim_flow_at
        if dt > 0:
            # A time constant of 0 is a controller that settles at once.
            decay = math.exp(-dt / tau) if tau > 0 else 0.0
            self.sim_flow_sccm = heading + (self.sim_flow_sccm - heading) * decay
        self.sim_flow_at = now

    def _sim_mfc_check_setpoint(self, flow_rate_sccm: float | None) -> None:
        """Refuse a flow the controller cannot meter; changes nothing (shared with ``sim_precheck``)."""
        full_scale = self._sim_mfc_full_scale()
        if flow_rate_sccm is not None and flow_rate_sccm > full_scale:
            raise InvalidParametersError(
                f"{flow_rate_sccm:g} sccm is above the full scale of this controller ({full_scale:g} sccm)",
                hint=f"Choose a flow between 0 and {full_scale:g} sccm; a larger flow needs a larger controller.",
            )

    def _sim_mfc_close(self) -> None:
        """End flow control and close the valve."""
        self._sim_mfc_advance()
        self.sim_flow_target_sccm = None

    async def set_flow_rate(self, flow_rate_sccm: float) -> None:
        self._sim_mfc_check_setpoint(flow_rate_sccm)
        self._sim_mfc_advance()
        self.sim_flow_target_sccm = float(flow_rate_sccm)

    async def stop_flow(self) -> None:
        self._sim_mfc_close()

    async def flow_rate_sccm(self) -> float:
        self._sim_mfc_advance()
        return self.sim_flow_sccm + self.noise(0.001 * self._sim_mfc_full_scale())

    async def target_flow_rate_sccm(self) -> float | None:
        return self.sim_flow_target_sccm

    async def gas_type(self) -> str:
        return str(getattr(self.options, "gas_type", "N2"))
