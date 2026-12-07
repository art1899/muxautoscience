"""Simulated syringe pump: a plunger that moves at a set rate between two end stops.

The plunger's position is kept as the volume it encloses and is computed in
closed form: during a stroke the volume changes linearly from
``sim_syringe_level_ml`` at ``sim_syringe_at`` at ``sim_syringe_rate_ml_s``
(positive while withdrawing) until ``sim_syringe_end_at``, when the stroke ends
by itself at exactly the level it was heading for - the pump's firmware counts
steps, so a completed stroke has moved the volume asked for, not that volume
give or take the resolution of a clock.  A stroke that would run past an end
stop (possible only while the pump does not know its fill level) or against a
blocked outlet ends early: the plunger stalls, the command fails with a device
error, and the fill level is unknown from then on.

A stop that arrives from elsewhere while a stroke is under way
(``stop_syringe``, the lab's emergency stop) halts the plunger and makes the
running command raise :class:`~labmux.errors.CommandStoppedError`, saying
how much of the stroke was done.  Each stroke, and each stop
that finds the plunger moving, increments ``sim_syringe_run``, which is how
the running command notices.  A stop that arrives after the stroke has ended
by itself changes nothing: the command still reports the completed stroke.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from labmux.capabilities.syringe_pumping import SyringePumping, SyringeResult
from labmux.errors import CommandStoppedError, DeviceError, InvalidParametersError
from labmux.jobs import report_progress
from labmux.sim.limits import driver_limit

if TYPE_CHECKING:
    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimSyringePumping"]

#: Volumes are compared and reported to a nanolitre: below what any syringe pump resolves.
_EPS_ML = 1e-6
#: How long a plunger pushes against a blocked outlet before the pump detects the stall.
_BLOCKED_TRAVEL_S = 0.5


class SimSyringePumping(SyringePumping):
    """Simulated syringe pump with a position-counting stepper drive (5 ml syringe by default).

    ``withdraw`` and ``infuse`` move the plunger at the requested rate and
    return when the stroke is complete, with the new fill level.  A stroke that
    does not fit is refused, never shortened.  The pump counts its steps from a
    known starting level (``syringe_start_ml``; give None for a pump whose fill
    level is unknown at power-up): while the level is unknown it reports null,
    checks strokes against the capacity only, and a stroke can run the plunger
    into its end stop, which stalls it.  ``home_syringe`` drives the plunger to
    its zero position at ``syringe_home_rate_ml_min``, expelling the contents,
    and makes the level known again.  ``stop_syringe`` and ``stop()`` halt the
    plunger where it is; the syringe keeps what it holds, and a stroke they
    cut short raises ``CommandStoppedError``.  With
    ``syringe_max_flow_ml_min`` set, faster strokes are refused; without it only
    the device's published ``limits`` apply.

    Simulation state:
        sim_syringe_level_ml: true volume enclosed by the plunger at ``sim_syringe_at`` (ml).
        sim_syringe_at: simulated time of that value (s).
        sim_syringe_rate_ml_s: plunger speed of the stroke under way, positive while withdrawing.
        sim_syringe_end_at: simulated time the stroke under way ends (s).
        sim_syringe_target_ml: level at which the stroke under way ends by itself (ml); None
            when no stroke is under way.
        sim_syringe_known: whether the pump knows its fill level.
        sim_syringe_stalled: whether the stroke under way ends in a stall.
        sim_syringe_blocked: set True to block the outlet: every infuse and homing stalls.
        sim_syringe_run: incremented by every stroke and by every stop that halts a moving plunger.
        sim_syringe_moving(): whether the plunger moves now; changes nothing, for a
            neighbour's ``precheck``.

    Options:
        syringe_volume_ml (5.0): capacity of the installed syringe.  Without the option, the
            largest ``volume_ml`` the device's ``limits`` allow for ``withdraw``, so that a
            generic twin has its driver's syringe.
        syringe_start_ml (0.0): fill level at power-up; None when the pump cannot know it.
        syringe_max_flow_ml_min (none): fastest plunger speed for this syringe; faster is refused.
        syringe_home_rate_ml_min (25.0): plunger speed while homing.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel

    def sim_init(self) -> None:
        start = getattr(self.options, "syringe_start_ml", 0.0)
        now = self.clock.now()
        level = 0.0 if start is None else float(start)
        self.sim_syringe_level_ml = min(max(level, 0.0), self._sim_syringe_capacity())
        self.sim_syringe_at = now
        self.sim_syringe_rate_ml_s = 0.0
        self.sim_syringe_end_at = now
        self.sim_syringe_target_ml: float | None = None
        self.sim_syringe_known = start is not None
        self.sim_syringe_stalled = False
        self.sim_syringe_blocked = False
        self.sim_syringe_run = 0

    async def sim_stop(self) -> None:
        self._sim_syringe_halt()

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command in ("withdraw", "infuse"):
            self._sim_syringe_check(command, float(params["volume_ml"]), float(params["flow_rate_ml_min"]))

    # -- the model -----------------------------------------------------------

    def _sim_syringe_capacity(self) -> float:
        capacity = getattr(self.options, "syringe_volume_ml", None)
        if capacity is None:
            capacity = driver_limit(self, "withdraw", "volume_ml").get("max")
        if isinstance(capacity, bool) or not isinstance(capacity, int | float) or capacity <= 0:
            return 5.0
        return float(capacity)

    def sim_syringe_moving(self) -> bool:
        """Whether the plunger moves now; changes nothing."""
        return self.clock.now() < self.sim_syringe_end_at

    def _sim_syringe_advance(self) -> float:
        """Bring ``sim_syringe_level_ml`` up to the present and return it."""
        now = self.clock.now()
        if now >= self.sim_syringe_end_at:
            if self.sim_syringe_target_ml is not None:  # the stroke ended by itself, where it was heading
                self.sim_syringe_level_ml = self.sim_syringe_target_ml
                self.sim_syringe_target_ml = None
                self.sim_syringe_at = self.sim_syringe_end_at
        elif now > self.sim_syringe_at:
            self.sim_syringe_level_ml += self.sim_syringe_rate_ml_s * (now - self.sim_syringe_at)
            self.sim_syringe_at = now
        return self.sim_syringe_level_ml

    def _sim_syringe_halt(self) -> None:
        """Halt the plunger where it is; nothing changes if it is not moving."""
        self._sim_syringe_advance()
        if self.sim_syringe_moving():
            self.sim_syringe_end_at = self.clock.now()
            self.sim_syringe_target_ml = None
            self.sim_syringe_stalled = False
            self.sim_syringe_run += 1
        self.sim_syringe_rate_ml_s = 0.0

    def _sim_syringe_contents(self) -> float | None:
        return round(self._sim_syringe_advance(), 6) if self.sim_syringe_known else None

    def _sim_syringe_check(self, command: str, volume_ml: float, flow_rate_ml_min: float) -> None:
        top = getattr(self.options, "syringe_max_flow_ml_min", None)
        if top is not None and flow_rate_ml_min > float(top):
            raise InvalidParametersError(
                f"the installed syringe takes at most {float(top):g} ml/min",
                hint=f"Ask for at most {float(top):g} ml/min.",
            )
        capacity = self._sim_syringe_capacity()
        contents = self._sim_syringe_contents()
        if command == "withdraw":
            free = capacity if contents is None else capacity - contents
            if volume_ml > free + _EPS_ML:
                raise InvalidParametersError(
                    f"{volume_ml:g} ml does not fit: the syringe has {free:g} ml free "
                    f"(capacity {capacity:g} ml)",
                    hint="Infuse first, or withdraw at most the free volume and alternate withdraw and "
                    "infuse to move more.",
                )
        else:
            holds = capacity if contents is None else contents
            if volume_ml > holds + _EPS_ML:
                raise InvalidParametersError(
                    f"the syringe holds {holds:g} ml; it cannot deliver {volume_ml:g} ml",
                    hint="Infuse at most syringe_contents_ml, or withdraw more first.",
                )

    async def _sim_syringe_stroke(self, rate_ml_s: float, volume_ml: float, what: str) -> None:
        """Move the plunger ``volume_ml`` at ``rate_ml_s`` (signed); return when it is done."""
        self._sim_syringe_halt()
        level = self.sim_syringe_level_ml
        capacity = self._sim_syringe_capacity()
        speed = abs(rate_ml_s)
        duration = volume_ml / speed
        # The end stops are where they are, whatever the pump believes.
        room = (capacity - level) if rate_ml_s > 0 else level
        target = level + volume_ml if rate_ml_s > 0 else level - volume_ml
        stall_s: float | None = None
        if volume_ml > room + _EPS_ML:
            stall_s = max(0.0, room) / speed
            target = capacity if rate_ml_s > 0 else 0.0
        if rate_ml_s < 0 and self.sim_syringe_blocked:
            stall_s = min(_BLOCKED_TRAVEL_S, duration if stall_s is None else stall_s)
            target = level - speed * stall_s
        now = self.clock.now()
        total = duration if stall_s is None else stall_s
        self.sim_syringe_at = now
        self.sim_syringe_rate_ml_s = rate_ml_s
        self.sim_syringe_end_at = now + total
        self.sim_syringe_target_ml = min(max(target, 0.0), capacity)
        self.sim_syringe_stalled = stall_s is not None
        self.sim_syringe_run += 1
        run = self.sim_syringe_run
        try:
            while (left := self.sim_syringe_end_at - self.clock.now()) > 0:
                await self.clock.sleep(min(left, max(1.0, total / 100)) + 1e-9)
                if self.sim_syringe_run != run:
                    moved = abs(self._sim_syringe_advance() - level)
                    raise CommandStoppedError(
                        f"the {what} was stopped after {moved:.3f} ml of {volume_ml:g} ml",
                        hint="Something stopped the pump (stop_syringe or a lab stop). Read "
                        "syringe_contents_ml, then move the rest if it is still wanted.",
                    )
                left = max(0.0, self.sim_syringe_end_at - self.clock.now())
                report_progress(1.0 if total <= 0 else 1 - left / total, what)
        finally:
            if self.sim_syringe_run == run:  # also when cancelled: halt where it is
                stalled = self.sim_syringe_stalled and not self.sim_syringe_moving()
                self._sim_syringe_halt()
                self.sim_syringe_stalled = stalled
        if self.sim_syringe_stalled:
            self.sim_syringe_stalled = False
            self.sim_syringe_known = False
            raise DeviceError(
                f"the plunger stalled during the {what}; the fill level is now unknown",
                device_code="STALL",
                hint="Check that the outlet is open and the syringe is not at its end stop, then run "
                "home_syringe to make the fill level known again.",
            )

    # -- the capability ----------------------------------------------------

    async def withdraw(self, volume_ml: float, flow_rate_ml_min: float) -> SyringeResult:
        """Draw ``volume_ml`` into the syringe; refused if it does not fit."""
        self._sim_syringe_check("withdraw", volume_ml, flow_rate_ml_min)
        await self._sim_syringe_stroke(flow_rate_ml_min / 60, volume_ml, "withdraw")
        return SyringeResult(syringe_contents_ml=self._sim_syringe_contents())

    async def infuse(self, volume_ml: float, flow_rate_ml_min: float) -> SyringeResult:
        """Deliver ``volume_ml`` from the syringe; refused if it holds less."""
        self._sim_syringe_check("infuse", volume_ml, flow_rate_ml_min)
        await self._sim_syringe_stroke(-flow_rate_ml_min / 60, volume_ml, "infuse")
        return SyringeResult(syringe_contents_ml=self._sim_syringe_contents())

    async def home_syringe(self) -> None:
        """Drive the plunger to zero, expelling the contents; the level is known afterwards."""
        rate = float(getattr(self.options, "syringe_home_rate_ml_min", 25.0)) / 60
        self._sim_syringe_halt()
        level = self.sim_syringe_level_ml
        if level > _EPS_ML:
            # Homing runs to the end stop, so it moves the true volume, known or not.
            await self._sim_syringe_stroke(-rate, level, "homing")
        self.sim_syringe_level_ml = 0.0
        self.sim_syringe_known = True

    async def stop_syringe(self) -> None:
        """Halt the plunger where it is."""
        self._sim_syringe_halt()

    async def syringe_volume_ml(self) -> float:
        """Capacity of the installed syringe."""
        return self._sim_syringe_capacity()

    async def syringe_contents_ml(self) -> float | None:
        """Volume enclosed by the plunger; null while the level is unknown."""
        return self._sim_syringe_contents()
