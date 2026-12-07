"""Simulated heat sealer.

The sealing head is a block of metal with a heater and no cooling.  With the
heater on it approaches the setpoint from below as a first-order lag
(``sealer_heat_tau_s``); above the setpoint, or with the heater off, it only
loses its warmth to the room (``sealer_cool_tau_s``, many times slower), down
to the setpoint - where the heater catches it - or to ambient.  Its
temperature is computed in closed form from the simulated clock whenever it
is read or the heater is changed.

A cycle first waits for the head to come within reach of the sealing
temperature - minutes from cold, nothing when it is already there - then runs
its timed phases: stage in, press, lift, stage out.  The whole cycle is laid
out on the simulated clock when it starts and each wait aims at the point
where its phase ends, so that timers that fire late (very late in simulated
time when ``time_scale`` is large) do not add up: the seal is pressed for the
time asked, give or take one timer.

A cycle cannot be cancelled, but the lab's emergency stop can still end it:
``stop()`` lifts the head and switches the heater off, and the running cycle -
which waits in short stretches - raises
:class:`~labmux.errors.CommandStoppedError` within a simulated second, saying
in which phase it was stopped, instead of reporting a sealed plate.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from labmux.capabilities.plate_sealing import PlateSealing
from labmux.errors import CommandStoppedError, InterlockError
from labmux.jobs import report_progress

if TYPE_CHECKING:
    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimPlateSealing"]

# The head counts as at temperature within this many degC of the setpoint.
_READY_BAND_C = 2.0
#: A cycle looks this often (simulated seconds) whether a stop has ended it.
_POLL_S = 1.0


def _within(device: object, command: str, param: str, value: float) -> float:
    """``value`` brought into what the device's class allows for one parameter of a command.

    A driver narrows ``temperature_c`` and ``duration_s`` with ``limits`` to
    what its sealer can do, and a generic twin inherits that.  The simulated
    sealer's own defaults must then lie inside those limits, or the twin
    would do by default what its interface refuses to be asked for.
    """
    limits = getattr(type(device), "limits", None)
    per_command = limits.get(command) if isinstance(limits, Mapping) else None
    limit = per_command.get(param) if isinstance(per_command, Mapping) else None
    if not isinstance(limit, Mapping):
        return value
    allowed = [float(v) for v in limit.get("allowed") or () if isinstance(v, int | float)]
    if allowed:
        return min(allowed, key=lambda v: abs(v - value))
    low, high = limit.get("min"), limit.get("max")
    if isinstance(low, int | float) and value < low:
        return float(low)
    if isinstance(high, int | float) and value > high:
        return float(high)
    return value


def _has_param(device: object, command: str, param: str) -> bool:
    """Whether the device's class offers ``param`` of ``command`` (not in ``unsupported_params``)."""
    declared = getattr(type(device), "unsupported_params", None)
    names = declared.get(command) if isinstance(declared, Mapping) else None
    return not (isinstance(names, list | tuple | set | frozenset) and param in names)


class SimPlateSealing(PlateSealing):
    """Simulated heat sealer for microplates, with a roll of seal and a plate sensor on the stage.

    A cycle brings the head to ``temperature_c`` (default
    ``sealer_default_c``), then moves the stage in (``sealer_stage_s``),
    presses for ``duration_s`` (default ``sealer_default_s``), lifts and moves
    the stage out.  With the head at temperature a cycle takes about ten
    seconds; from cold, the heat-up adds four to five minutes.  As on typical
    sealers, the head stays at the last sealing temperature between cycles, so
    the next plate need not wait - unless it is to be sealed cooler: the head
    has no cooling, and losing 20 degC takes it about two minutes.  A
    temperature below ambient cannot be reached; the cycle then seals with
    the head as cool as it gets.  The seal is used up when the head presses
    it on.  The stage sensor sees whether a plate is there but not whether it
    already has a seal or a lid.  ``stop()`` lifts the head and switches its
    heater off; a cycle under way then raises ``CommandStoppedError``.

    Where the device's class drops ``temperature_c`` (``unsupported_params``:
    an adhesive sealer, or a generic twin of one) there is no heated head and
    nothing to wait for; where it narrows ``temperature_c`` or ``duration_s``
    (``limits``), the defaults are brought inside what it allows.

    Simulation state:
        sim_sealer_plate_present: whether the stage sensor sees a plate.
        sim_sealer_seals_remaining: seals left on the roll, or None when the sealer cannot tell.
        sim_sealer_head_c, sim_sealer_head_at: head temperature (degC) at the simulated time (s)
            the heater was last changed.
        sim_sealer_setpoint_c: what the head heater regulates to, or None when it is off.
        sim_sealer_head_down: whether the head presses on the stage.
        sim_sealer_cycles: completed sealing cycles.
        sim_sealer_run: incremented by every cycle and every stop.
        sim_sealer_head_temperature_c(): method returning the head temperature now.

    Options:
        sealer_seals_per_roll (500): seals on a fresh roll.
        sealer_default_c (170.0), sealer_default_s (2.0): settings used when a command leaves them out.
        sealer_stage_s (4.0): time for the stage to move in or out.
        sealer_heat_tau_s (60.0): time constant of the head heating up.
        sealer_cool_tau_s (900.0): time constant of the head cooling down, which nothing speeds up.
        ambient_c (22.0): temperature of the room, and of a head whose heater has long been off.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel

    def sim_init(self) -> None:
        self.sim_sealer_plate_present = True
        self.sim_sealer_seals_remaining: int | None = int(getattr(self.options, "sealer_seals_per_roll", 500))
        self.sim_sealer_head_c = float(getattr(self.options, "ambient_c", 22.0))
        self.sim_sealer_head_at = self.clock.now()
        self.sim_sealer_setpoint_c: float | None = None
        self.sim_sealer_head_down = False
        self.sim_sealer_cycles = 0
        self.sim_sealer_run = 0

    async def sim_stop(self) -> None:
        # Lift first, then switch the heat off: the hot head must not rest on a plate.
        self.sim_sealer_head_down = False
        self._sim_sealer_set_head(None)
        self.sim_sealer_run += 1

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command == "seal_plate":
            self._sim_sealer_check()

    # -- the model -------------------------------------------------------------

    def sim_sealer_head_temperature_c(self, at: float | None = None) -> float:
        """Head temperature (degC) now, or at the simulated time ``at``; changes nothing."""
        ambient = float(getattr(self.options, "ambient_c", 22.0))
        elapsed = max(0.0, (self.clock.now() if at is None else at) - self.sim_sealer_head_at)
        head = self.sim_sealer_head_c
        setpoint = self.sim_sealer_setpoint_c
        if setpoint is not None and head <= setpoint:
            # The heater drives the head up to the setpoint.
            tau_s = max(1e-6, float(getattr(self.options, "sealer_heat_tau_s", 60.0)))
            return setpoint + (head - setpoint) * math.exp(-elapsed / tau_s)
        # Nothing cools the head: it loses its warmth to the room, down to the setpoint (where the
        # heater catches it) or, with the heater off, to ambient.
        tau_s = max(1e-6, float(getattr(self.options, "sealer_cool_tau_s", 900.0)))
        drifted = ambient + (head - ambient) * math.exp(-elapsed / tau_s)
        return drifted if setpoint is None else max(setpoint, drifted)

    def _sim_sealer_set_head(self, setpoint_c: float | None) -> None:
        self.sim_sealer_head_c = self.sim_sealer_head_temperature_c()
        self.sim_sealer_head_at = self.clock.now()
        self.sim_sealer_setpoint_c = setpoint_c

    def _sim_sealer_ready_in_s(self) -> float:
        """Simulated seconds from the last change of the heater until the head is ready to seal.

        Ready is within the band of the setpoint - or, for a setpoint the room is too warm for,
        as cool as the head gets.
        """
        setpoint = self.sim_sealer_setpoint_c
        if setpoint is None:
            return 0.0
        ambient = float(getattr(self.options, "ambient_c", 22.0))
        head = self.sim_sealer_head_c
        if head < setpoint - _READY_BAND_C:
            tau_s = max(1e-6, float(getattr(self.options, "sealer_heat_tau_s", 60.0)))
            return tau_s * math.log((setpoint - head) / _READY_BAND_C)
        ceiling = max(setpoint, ambient) + _READY_BAND_C
        if head > ceiling:
            tau_s = max(1e-6, float(getattr(self.options, "sealer_cool_tau_s", 900.0)))
            return tau_s * math.log((head - ambient) / (ceiling - ambient))
        return 0.0

    def _sim_sealer_check(self) -> None:
        if not self.sim_sealer_plate_present:
            raise InterlockError(
                "the sealer's stage is empty",
                hint="Put an unsealed plate without a lid on the stage, then seal again.",
            )
        if self.sim_sealer_seals_remaining is not None and self.sim_sealer_seals_remaining <= 0:
            raise InterlockError(
                "the sealer is out of seal material",
                hint="Ask a person to load a new roll of seal, then seal again.",
            )

    def _sim_sealer_check_run(self, run: int, phase: str) -> None:
        if self.sim_sealer_run != run:
            raise CommandStoppedError(
                f"the sealing cycle was stopped while {phase}",
                hint="The plate may be partly sealed. Have a person check the plate on the stage before "
                "it is used; a seal that was pressed on counts as used.",
            )

    async def _sim_sealer_wait(self, run: int, due: float, phase: str, tell: Callable[[], None]) -> None:
        """Wait until the simulated clock reads ``due``; raise if a stop ends the cycle meanwhile.

        ``tell`` reports the progress, at the start and after every stretch of the wait.
        """
        self._sim_sealer_check_run(run, phase)
        tell()
        while (left := due - self.clock.now()) > 0:
            await self.clock.sleep(min(left, _POLL_S))
            self._sim_sealer_check_run(run, phase)
            tell()

    # -- commands and properties ----------------------------------------------

    async def seal_plate(self, temperature_c: float | None = None, duration_s: float | None = None) -> None:
        """Run one sealing cycle; waits for the head to reach temperature first."""
        self._sim_sealer_check()
        target: float | None = None  # an adhesive sealer has no heated head
        if _has_param(self, "seal_plate", "temperature_c"):
            target = float(
                temperature_c
                if temperature_c is not None
                else _within(
                    self,
                    "seal_plate",
                    "temperature_c",
                    float(getattr(self.options, "sealer_default_c", 170.0)),
                )
            )
        press_s = float(
            duration_s
            if duration_s is not None
            else _within(
                self, "seal_plate", "duration_s", float(getattr(self.options, "sealer_default_s", 2.0))
            )
        )
        stage_s = float(getattr(self.options, "sealer_stage_s", 4.0))
        self.sim_sealer_run += 1
        run = self.sim_sealer_run
        heat_s = 0.0
        if target is not None:
            self._sim_sealer_set_head(target)
            heat_s = self._sim_sealer_ready_in_s()
        # The cycle is laid out on the simulated clock from here: late timers do not add up.
        started = self.clock.now()
        due = started
        total = heat_s + 2 * stage_s + press_s or 1.0

        def progress(doing: str) -> None:
            report_progress(min(0.99, (self.clock.now() - started) / total), doing)

        def heating() -> None:
            progress(f"sealing head at {self.sim_sealer_head_temperature_c():.0f} of {target:.0f} degC")

        try:
            if heat_s > 0:
                due += heat_s
                await self._sim_sealer_wait(run, due, "the head heated up", heating)
            due += stage_s
            await self._sim_sealer_wait(run, due, "the plate went in", lambda: progress("plate going in"))
            self.sim_sealer_head_down = True
            if self.sim_sealer_seals_remaining is not None:
                self.sim_sealer_seals_remaining = max(0, self.sim_sealer_seals_remaining - 1)
            due += press_s
            await self._sim_sealer_wait(
                run, due, "the seal was pressed on", lambda: progress("pressing the seal on")
            )
            self.sim_sealer_head_down = False
            due += stage_s
            await self._sim_sealer_wait(run, due, "the plate came out", lambda: progress("plate coming out"))
        finally:
            self.sim_sealer_head_down = False  # whatever happened, the head does not stay down
        self.sim_sealer_cycles += 1
        report_progress(1.0, "sealed")

    async def seals_remaining_count(self) -> int | None:
        """Seals left on the roll, or None when unknown."""
        return self.sim_sealer_seals_remaining
