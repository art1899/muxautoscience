"""Simulated magnetic stirrer, stir bar included.

The drive magnet's speed ramps linearly towards the commanded speed, computed
in closed form from the simulated clock.  The stir bar follows the magnet
until the magnet turns faster than the bar can follow in the liquid
(``stir_bar_decouple_rpm``); then the bar breaks away and stays decoupled
until the stirrer is brought to rest, while the reported speed - the
magnet's - stays the same, exactly as the capability warns.

A timed stir stops by itself at a point on the simulated clock
(``sim_stirring_until``), its command waits for points on that clock, and a
stop that arrives from elsewhere while it runs ends the command with
:class:`~labmux.errors.CommandStoppedError` (under a lab its job ends as
cancelled) - all three for the reasons given in :mod:`labmux.sim.shaking`.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from labmux.capabilities.stirring import Stirring
from labmux.errors import CommandStoppedError
from labmux.jobs import run_for

if TYPE_CHECKING:
    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimStirring"]

#: Bounds for the acceleration taken from the options: a zero must not divide, and an infinite
#: one (a drive that is at speed at once) must not turn a speed into "not a number".
_TINY = 1e-9
_FASTEST = 1e12
#: A timed command looks this often (simulated seconds) whether something else stopped the drive.
_POLL_S = 1.0


class SimStirring(Stirring):
    """Simulated magnetic stirrer whose stir bar can decouple.

    The magnet accelerates and decelerates at ``stirring_accel_rpm_s``;
    ``stirring_speed_rpm`` is the magnet's measured speed, with a little noise
    while it turns and exactly 0 at rest.  ``start_stirring`` without a
    duration returns as soon as the motor has been started; with a duration it
    lasts that long, stops the stirrer and returns once it is at rest; ended
    early by anything else, it raises ``CommandStoppedError``.
    ``stop_stirring`` returns when the magnet is at rest (a second or two).
    ``stop()`` and a cancelled timed stir only command the stop and do not
    wait for it.  None of them touches heating, which is ``temperature_control``
    on the same device.

    Simulation state:
        sim_stirring_rpm: magnet speed at time ``sim_stirring_at`` (rpm).
        sim_stirring_at: simulated time of that value (s).
        sim_stirring_setpoint_rpm: commanded speed as of ``sim_stirring_at``; 0 when stopped.
        sim_stirring_until: simulated time at which the timed stir in progress stops
            by itself, or None.
        sim_stirring_run: incremented by every start and by every stop that stops something.
        sim_stir_bar_coupled: whether the bar follows the magnet, as of
            ``sim_stirring_at`` (False once it has broken away; set it while the
            stirrer turns to inject the fault).
        ``stirring_speed_rpm`` brings all of them up to date.
        sim_stirring_turning(): whether the magnet turns or a speed is commanded; draws no
            noise and changes nothing, for a neighbour's ``precheck``.

    Options:
        stirring_accel_rpm_s (500.0): acceleration and deceleration of the magnet.
        stir_bar_decouple_rpm (1500.0): magnet speed above which the bar breaks away.
        stirring_noise_rpm (3.0): standard deviation of a speed reading while turning.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel

        def noise(self, sigma: float) -> float: ...

    def sim_init(self) -> None:
        self.sim_stirring_rpm = 0.0
        self.sim_stirring_at = self.clock.now()
        self.sim_stirring_setpoint_rpm = 0.0
        self.sim_stirring_until: float | None = None
        self.sim_stirring_run = 0
        self.sim_stir_bar_coupled = True

    async def sim_stop(self) -> None:
        self._sim_halt_stirring()

    # -- the model ------------------------------------------------------------

    def _sim_stirring_accel(self) -> float:
        return min(max(float(getattr(self.options, "stirring_accel_rpm_s", 500.0)), _TINY), _FASTEST)

    def _sim_stir_on_to(self, when: float) -> None:
        """Move magnet and bar on to simulated time ``when``, with the commanded speed as it is."""
        step = self._sim_stirring_accel() * max(0.0, when - self.sim_stirring_at)
        gap = self.sim_stirring_setpoint_rpm - self.sim_stirring_rpm
        self.sim_stirring_rpm = (
            self.sim_stirring_setpoint_rpm
            if abs(gap) <= step
            else self.sim_stirring_rpm + math.copysign(step, gap)
        )
        self.sim_stirring_at = when
        # Over such a stretch the speed only rises or only falls, so looking at its end is enough.
        if self.sim_stirring_rpm > float(getattr(self.options, "stir_bar_decouple_rpm", 1500.0)):
            self.sim_stir_bar_coupled = False
        elif self.sim_stirring_rpm == 0:
            self.sim_stir_bar_coupled = True  # at rest the bar drops back onto the magnet

    def _sim_advance_stirring(self) -> float:
        """Bring the simulation state up to the present and return the magnet speed."""
        now = self.clock.now()
        until = self.sim_stirring_until
        if until is not None and now >= until:  # the timed stir has ended by itself
            self._sim_stir_on_to(until)
            self.sim_stirring_setpoint_rpm = 0.0
            self.sim_stirring_until = None
        self._sim_stir_on_to(now)
        return self.sim_stirring_rpm

    def _sim_drive_stirring(self, speed_rpm: float, duration_s: float | None = None) -> int:
        """Head for ``speed_rpm`` from now on, for ``duration_s`` if given; returns the run's number."""
        self._sim_advance_stirring()
        self.sim_stirring_setpoint_rpm = speed_rpm
        self.sim_stirring_until = None if duration_s is None else self.sim_stirring_at + duration_s
        self.sim_stirring_run += 1
        return self.sim_stirring_run

    def _sim_halt_stirring(self) -> None:
        """Command the stop; a stirrer that is stopped already, or has ended its run, is left alone."""
        self._sim_advance_stirring()
        if self.sim_stirring_setpoint_rpm != 0 or self.sim_stirring_until is not None:
            self.sim_stirring_setpoint_rpm = 0.0
            self.sim_stirring_until = None
            self.sim_stirring_run += 1

    def sim_stirring_turning(self) -> bool:
        """Whether the magnet turns or a speed is commanded; no noise drawn, nothing changed."""
        now, until = self.clock.now(), self.sim_stirring_until
        speed, since, goal = self.sim_stirring_rpm, self.sim_stirring_at, self.sim_stirring_setpoint_rpm
        if until is not None and now >= until:  # the timed stir has ended by itself: its speed then
            step = self._sim_stirring_accel() * max(0.0, until - since)
            speed = goal if abs(goal - speed) <= step else speed + math.copysign(step, goal - speed)
            since, goal = until, 0.0
        return goal > 0 or speed - self._sim_stirring_accel() * max(0.0, now - since) > 0

    async def _sim_wait_for_stirring_rest(self) -> None:
        # A loop, because a timer may fire a hair early and leave the magnet barely turning.
        while (speed := self._sim_advance_stirring()) > 0 and self.sim_stirring_setpoint_rpm == 0:
            await self.clock.sleep(speed / self._sim_stirring_accel() + 0.001)

    # -- the capability ---------------------------------------------------------

    async def start_stirring(self, speed_rpm: float, duration_s: float | None = None) -> None:
        """Start stirring; with ``duration_s``, stir that long and stop."""
        run = self._sim_drive_stirring(float(speed_rpm), duration_s)
        if duration_s is None:
            return
        started = due = self.sim_stirring_at  # the simulated time this run started

        async def sleep(seconds: float) -> None:
            # Until a point on the simulated clock: a late timer shortens the next wait
            # instead of adding to the length of the command.  In short stretches, so that
            # a stop from elsewhere ends the command within a second, however long the stir.
            nonlocal due
            due += seconds
            while True:
                if self.sim_stirring_run != run:
                    # Never reports success; under a lab the job ends as cancelled.
                    ran = min(self.clock.now() - started, float(duration_s))
                    raise CommandStoppedError(
                        f"stirring was stopped after {ran:.0f} s of {duration_s:.0f} s (stop_stirring, "
                        "a stop of the device or a new start_stirring)",
                        hint="Read stirring_speed_rpm to see whether the magnet still turns; call "
                        f"start_stirring again for the remaining {duration_s - ran:.0f} s if the "
                        "liquid still needs it.",
                    )
                left = due - self.clock.now()
                if left <= 0:
                    return
                await self.clock.sleep(min(left, _POLL_S))

        async def end() -> None:
            # Runs when the time is up - the drive has stopped by itself then - and when the
            # command is cancelled.  It only commands the stop, so that a cancellation is not
            # held up while the magnet runs down.
            if self.sim_stirring_run == run:  # do not stop a newer run
                self._sim_halt_stirring()

        await run_for(duration_s, then=end, sleep=sleep, what="stirring")
        await self._sim_wait_for_stirring_rest()

    async def stop_stirring(self) -> None:
        """Stop the motor and return when the magnet is at rest; heating is left alone."""
        self._sim_halt_stirring()
        await self._sim_wait_for_stirring_rest()

    async def stirring_speed_rpm(self) -> float:
        """Measured magnet speed; exactly 0 at rest.  A decoupled bar does not change it."""
        speed = self._sim_advance_stirring()
        # Drawn at rest as well, so that the noise of later readings does not depend on
        # whether the magnet happened to have stopped by now.
        noise = self.noise(float(getattr(self.options, "stirring_noise_rpm", 3.0)))
        return 0.0 if speed == 0 else round(max(0.0, speed + noise), 1)
