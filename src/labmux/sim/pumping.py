"""Simulated peristaltic pump.

The pump head is driven by a stepper that reaches its speed within
milliseconds, so the flow is modelled as starting and stopping at once and
the pumped volume grows linearly while the pump runs:
volume = rate * (min(now, end) - start).  A metered or timed run has a known
end time, kept by the pump itself (``sim_pump_end_at``, as the pump's firmware
counts steps), so the volume comes out exact even if the command that waits
for it wakes late; an open-ended run has no end until something stops it.

A stop that arrives from elsewhere while a metered or timed run is under way
(``stop_pumping``, the lab's emergency stop, a new start) ends that command
with :class:`~labmux.errors.CommandStoppedError` saying how much was moved,
instead of letting it report the full amount.
Each start, and each stop that finds the pump running, increments
``sim_pump_run``, which is how the running command notices.  A stop that
arrives after the run has ended by itself changes nothing: the command still
reports the whole volume, because the whole volume was moved.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from labmux.capabilities.pumping import Pumping, PumpingResult
from labmux.errors import CommandStoppedError, InvalidParametersError
from labmux.jobs import run_for

if TYPE_CHECKING:
    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimPumping"]


class SimPumping(Pumping):
    """Simulated peristaltic pump with a reversible head.

    Flow rates and volumes are worked out from the head speed, as on a real
    peristaltic pump; ``pump_flow_rate_ml_min`` is the commanded rate while the
    pump runs and 0 when it is stopped.  ``start_pumping`` with a volume or a
    duration returns when the pump has stopped by itself, with the volume
    moved; without either it returns at once and the pump runs until
    ``stop_pumping`` or ``stop()``.  Starting while the pump runs starts a new
    run at the new rate and direction (the volume count starts again from 0).
    A metered or timed run ended early by any of these raises
    ``CommandStoppedError``.
    The rollers pinch the tubing shut, so nothing siphons through a stopped
    pump.  With ``max_flow_rate_ml_min`` set - what the head does with the
    installed tubing - faster rates are refused.  Without it only the device's
    published ``limits`` apply, so that a generic twin accepts exactly what
    the driver it stands in for accepts.

    Simulation state:
        sim_pump_rate_ml_min: flow rate of the current or last run (ml/min).
        sim_pump_direction: "forward" or "reverse".
        sim_pump_started_at: simulated time the current or last run started (s).
        sim_pump_end_at: simulated time the run ends or ended (s); None while it runs open-ended.
        sim_pump_target_ml: volume a metered or timed run moves in full (ml); None for an
            open-ended run and once a run has been cut short.
        sim_pump_run: incremented by every start and by every stop that stops a running pump.

    Options:
        max_flow_rate_ml_min (none): fastest flow of the head with its tubing; faster is refused.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel

    def sim_init(self) -> None:
        now = self.clock.now()
        self.sim_pump_rate_ml_min = 0.0
        self.sim_pump_direction = "forward"
        self.sim_pump_started_at = now
        self.sim_pump_end_at: float | None = now
        self.sim_pump_target_ml: float | None = None
        self.sim_pump_run = 0

    async def sim_stop(self) -> None:
        self._sim_pump_halt()

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command == "start_pumping":
            self._sim_pump_check_start(
                params.get("flow_rate_ml_min"), params.get("volume_ml"), params.get("duration_s")
            )

    def _sim_pump_check_start(self, flow_rate_ml_min: Any, volume_ml: Any, duration_s: Any) -> None:
        top = getattr(self.options, "max_flow_rate_ml_min", None)
        if top is not None and flow_rate_ml_min is not None and float(flow_rate_ml_min) > float(top):
            raise InvalidParametersError(
                f"the pump head delivers at most {float(top):g} ml/min with its tubing",
                hint=f"Ask for at most {float(top):g} ml/min, or pump for longer at a lower rate.",
            )
        if volume_ml is not None and duration_s is not None:
            raise InvalidParametersError(
                "give volume_ml or duration_s, not both",
                hint="Give volume_ml for a metered amount, duration_s for a timed run, or neither to "
                "pump until stop_pumping.",
            )

    def _sim_pump_running(self) -> bool:
        return self.sim_pump_end_at is None or self.clock.now() < self.sim_pump_end_at

    def _sim_pump_moved_ml(self) -> float:
        """Volume moved by the current or last run, up to the present."""
        end = self.sim_pump_end_at
        if end is None or self.clock.now() < end:
            end = self.clock.now()
        elif self.sim_pump_target_ml is not None:
            return self.sim_pump_target_ml  # the run ended by itself: the pump counted its steps
        return max(0.0, end - self.sim_pump_started_at) * self.sim_pump_rate_ml_min / 60

    def _sim_pump_halt(self) -> None:
        """Stop the pump head now; nothing changes if it has already stopped."""
        if self._sim_pump_running():
            self.sim_pump_end_at = self.clock.now()
            self.sim_pump_target_ml = None
            self.sim_pump_run += 1

    async def start_pumping(
        self,
        flow_rate_ml_min: float,
        direction: str = "forward",
        volume_ml: float | None = None,
        duration_s: float | None = None,
    ) -> PumpingResult:
        """Start the pump; with a volume or duration, wait until it has stopped by itself."""
        self._sim_pump_check_start(flow_rate_ml_min, volume_ml, duration_s)
        run_s = duration_s if volume_ml is None else volume_ml / (flow_rate_ml_min / 60)
        now = self.clock.now()
        self.sim_pump_rate_ml_min = float(flow_rate_ml_min)
        self.sim_pump_direction = direction
        self.sim_pump_started_at = now
        self.sim_pump_end_at = None if run_s is None else now + run_s
        if run_s is None:
            self.sim_pump_target_ml = None
        else:
            self.sim_pump_target_ml = (
                float(volume_ml) if volume_ml is not None else run_s * flow_rate_ml_min / 60
            )
        self.sim_pump_run += 1
        run, planned_ml = self.sim_pump_run, self.sim_pump_target_ml
        if run_s is None:
            return PumpingResult(pumped_volume_ml=0.0)

        async def sleep(seconds: float) -> None:
            await self.clock.sleep(seconds)
            if self.sim_pump_run == run:
                return
            halted = self.sim_pump_run == run + 1 and not self._sim_pump_running()
            if not halted or self.sim_pump_started_at != now:  # the state describes a newer run
                raise CommandStoppedError(
                    f"pumping was stopped by a new start before all {planned_ml:g} ml of this run were moved",
                    hint="Read pump_flow_rate_ml_min and pumped_volume_ml: they describe the newer run.",
                )
            raise CommandStoppedError(
                f"pumping was stopped after {self._sim_pump_moved_ml():.3f} ml of {planned_ml:g} ml",
                hint="Something stopped the pump (stop_pumping or a lab stop). Read "
                "pumped_volume_ml and pump the rest if it is still wanted.",
            )

        try:
            await run_for(run_s, sleep=sleep, what="pumping")
            # A timer can fire a hair early; the pump stops by itself at its end time, so wait for that.
            while self._sim_pump_running():
                await sleep(max(0.0, (self.sim_pump_end_at or 0.0) - self.clock.now()) + 1e-6)
        finally:
            if self.sim_pump_run == run:  # also when cancelled; but never stop a newer run
                self._sim_pump_halt()
        return PumpingResult(pumped_volume_ml=round(self._sim_pump_moved_ml(), 6))

    async def stop_pumping(self) -> None:
        """Stop the pump head; returns at once."""
        self._sim_pump_halt()

    async def pump_flow_rate_ml_min(self) -> float:
        """The commanded rate while running; 0 when stopped."""
        return self.sim_pump_rate_ml_min if self._sim_pump_running() else 0.0

    async def pumped_volume_ml(self) -> float:
        """Volume moved since the last start."""
        return round(self._sim_pump_moved_ml(), 6)
