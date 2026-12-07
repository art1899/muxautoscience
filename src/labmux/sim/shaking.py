"""Simulated shaker with a plate clamp.

The platform's speed ramps linearly towards the commanded speed (a stepper or
BLDC drive with a fixed acceleration), computed in closed form from the
simulated clock whenever it is read or changed.

A timed shake is laid out when it starts: the drive stops by itself at
``sim_shaking_until``, a point on the simulated clock, whenever the command
that waits for it happens to wake up.  A timer that fires a little late in
real time is very late in simulated time when ``time_scale`` is large; with
the end on the clock, the plate is shaken for exactly the time asked at any
``time_scale``, and only the command's return is as late as its last timer.
The command itself is ``run_for``, with waits that aim at points on the clock
as well, so that late timers do not add up.

A timed shake that something else ends early (``stop_shaking``, a stop of
the device, a new ``start_shaking`` on a device used without a lab) never
reports success, as the capability requires: its command raises
:class:`~labmux.errors.CommandStoppedError`, which says how far it had got,
and under a lab its job ends as cancelled.  Each start, and each stop that
stops something, increments ``sim_shaking_run``, which is how the running
command notices.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from labmux.capabilities.shaking import Shaking
from labmux.errors import CommandStoppedError, InterlockError
from labmux.jobs import run_for

if TYPE_CHECKING:
    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimShaking"]

#: Bounds for the acceleration taken from the options: a zero must not divide, and an infinite
#: one (a drive that is at speed at once) must not turn a speed into "not a number".
_TINY = 1e-9
_FASTEST = 1e12
#: A timed command looks this often (simulated seconds) whether something else stopped the drive.
_POLL_S = 1.0


def _ramp(speed: float, goal: float, step: float) -> float:
    """``speed`` after it has moved towards ``goal`` by at most ``step``."""
    gap = goal - speed
    return goal if abs(gap) <= step else speed + math.copysign(step, gap)


class SimShaking(Shaking):
    """Simulated orbital shaker with a plate clamp.

    The platform accelerates and decelerates at ``shaking_accel_rpm_s``;
    ``shaking_speed_rpm`` reports the measured speed, with a little noise while
    it moves and exactly 0 at rest.  ``start_shaking`` without a duration
    returns as soon as the motor has been started; with a duration it lasts that
    long, stops the shaker and returns once the platform is at rest, so that the
    plate can be unclamped right after it; ended early by anything else, it
    raises ``CommandStoppedError``.  ``stop_shaking`` returns when the
    platform is at rest (about a second).  ``stop()`` and a cancelled timed
    shake only command the stop and do not wait for it: the platform is at rest
    a moment later (watch ``shaking_speed_rpm``).

    Like most clamping shakers, it refuses to shake with the clamp open and to
    open the clamp while a speed is commanded or the platform still moves -
    when the request is made (``sim_precheck``) and again in the command.  The
    clamp starts closed, so that a twin of a shaker that has no clamp commands
    shakes freely.

    Simulation state:
        sim_shaking_rpm: platform speed at time ``sim_shaking_at`` (rpm).
        sim_shaking_at: simulated time of that value (s).
        sim_shaking_setpoint_rpm: commanded speed as of ``sim_shaking_at``; 0 when stopped.
        sim_shaking_until: simulated time at which the timed shake in progress stops
            by itself, or None.  ``shaking_speed_rpm`` brings all four up to date.
        sim_shaking_run: incremented by every start and by every stop that stops something.
        sim_plate_locked: whether the clamp is closed.
        sim_shaking_moving(): whether the platform turns or a speed is commanded; draws no
            noise and changes nothing, for a neighbour's ``precheck``.

    Options:
        shaking_accel_rpm_s (1000.0): acceleration and deceleration of the platform.
        shaking_noise_rpm (2.0): standard deviation of a speed reading while moving.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel

        def noise(self, sigma: float) -> float: ...

    def sim_init(self) -> None:
        self.sim_shaking_rpm = 0.0
        self.sim_shaking_at = self.clock.now()
        self.sim_shaking_setpoint_rpm = 0.0
        self.sim_shaking_until: float | None = None
        self.sim_shaking_run = 0
        self.sim_plate_locked = True

    async def sim_stop(self) -> None:
        self._sim_halt_shaking()

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        self._sim_check_shaking(command)

    # -- the model ------------------------------------------------------------

    def _sim_shaking_accel(self) -> float:
        return min(max(float(getattr(self.options, "shaking_accel_rpm_s", 1000.0)), _TINY), _FASTEST)

    def _sim_shaking_state(self, now: float) -> tuple[float, float]:
        """(platform speed, commanded speed) at simulated time ``now``; changes nothing."""
        accel = self._sim_shaking_accel()
        speed, since, goal = self.sim_shaking_rpm, self.sim_shaking_at, self.sim_shaking_setpoint_rpm
        until = self.sim_shaking_until
        if until is not None and now >= until:  # the timed shake has ended by itself
            speed, since, goal = _ramp(speed, goal, accel * max(0.0, until - since)), until, 0.0
        return _ramp(speed, goal, accel * max(0.0, now - since)), goal

    def _sim_advance_shaking(self) -> float:
        """Bring the simulation state up to the present and return the platform speed."""
        now = self.clock.now()
        self.sim_shaking_rpm, self.sim_shaking_setpoint_rpm = self._sim_shaking_state(now)
        if self.sim_shaking_until is not None and now >= self.sim_shaking_until:
            self.sim_shaking_until = None
        self.sim_shaking_at = now
        return self.sim_shaking_rpm

    def _sim_drive_shaking(self, speed_rpm: float, duration_s: float | None = None) -> int:
        """Head for ``speed_rpm`` from now on, for ``duration_s`` if given; returns the run's number."""
        self._sim_advance_shaking()
        self.sim_shaking_setpoint_rpm = speed_rpm
        self.sim_shaking_until = None if duration_s is None else self.sim_shaking_at + duration_s
        self.sim_shaking_run += 1
        return self.sim_shaking_run

    def _sim_halt_shaking(self) -> None:
        """Command the stop; a shaker that is stopped already, or has ended its run, is left alone."""
        self._sim_advance_shaking()
        if self.sim_shaking_setpoint_rpm != 0 or self.sim_shaking_until is not None:
            self.sim_shaking_setpoint_rpm = 0.0
            self.sim_shaking_until = None
            self.sim_shaking_run += 1

    def _sim_check_shaking(self, command: str) -> None:
        """Raise if the clamp interlock forbids ``command`` now; changes nothing."""
        if command == "start_shaking" and not self.sim_plate_locked:
            raise InterlockError(
                "the plate clamp is open; shaking now could throw the labware off the platform",
                hint="Close the clamp with lock_plate, then start shaking again.",
            )
        if command == "unlock_plate" and self.sim_shaking_moving():
            raise InterlockError(
                "the platform is still moving; the clamp stays closed while shaking",
                hint="Call stop_shaking (it returns when the platform is at rest), then unlock_plate.",
            )

    def sim_shaking_moving(self) -> bool:
        """Whether the platform turns or a speed is commanded; no noise drawn, nothing changed."""
        speed, commanded = self._sim_shaking_state(self.clock.now())
        return speed > 0 or commanded > 0

    async def _sim_wait_for_shaking_rest(self) -> None:
        # A loop, because a timer may fire a hair early and leave the platform barely moving.
        while (speed := self._sim_advance_shaking()) > 0 and self.sim_shaking_setpoint_rpm == 0:
            await self.clock.sleep(speed / self._sim_shaking_accel() + 0.001)

    # -- the capability ---------------------------------------------------------

    async def start_shaking(self, speed_rpm: float, duration_s: float | None = None) -> None:
        """Start shaking; with ``duration_s``, shake that long and stop."""
        self._sim_check_shaking("start_shaking")
        run = self._sim_drive_shaking(float(speed_rpm), duration_s)
        if duration_s is None:
            return
        started = due = self.sim_shaking_at  # the simulated time this run started

        async def sleep(seconds: float) -> None:
            # Until a point on the simulated clock: a late timer shortens the next wait
            # instead of adding to the length of the command.  In short stretches, so that
            # a stop from elsewhere ends the command within a second, however long the shake.
            nonlocal due
            due += seconds
            while True:
                if self.sim_shaking_run != run:
                    # "A timed shake that is ended early ... never reports success."
                    ran = min(self.clock.now() - started, float(duration_s))
                    raise CommandStoppedError(
                        f"shaking was stopped after {ran:.0f} s of {duration_s:.0f} s (stop_shaking, "
                        "a stop of the device or a new start_shaking)",
                        hint="Read shaking_speed_rpm to see whether the platform still moves; call "
                        f"start_shaking again for the remaining {duration_s - ran:.0f} s if the plate "
                        "still needs it.",
                    )
                left = due - self.clock.now()
                if left <= 0:
                    return
                await self.clock.sleep(min(left, _POLL_S))

        async def end() -> None:
            # Runs when the time is up - the drive has stopped by itself then - and when the
            # command is cancelled.  It only commands the stop, so that a cancellation is not
            # held up while the platform runs down.
            if self.sim_shaking_run == run:  # do not stop a newer run
                self._sim_halt_shaking()

        await run_for(duration_s, then=end, sleep=sleep, what="shaking")
        await self._sim_wait_for_shaking_rest()

    async def stop_shaking(self) -> None:
        """Stop the motor and return when the platform is at rest."""
        self._sim_halt_shaking()
        await self._sim_wait_for_shaking_rest()

    async def lock_plate(self) -> None:
        """Close the plate clamp."""
        self.sim_plate_locked = True

    async def unlock_plate(self) -> None:
        """Open the plate clamp; refused while the platform moves."""
        self._sim_check_shaking("unlock_plate")
        self.sim_plate_locked = False

    async def shaking_speed_rpm(self) -> float:
        """Measured platform speed; exactly 0 at rest."""
        speed = self._sim_advance_shaking()
        # Drawn at rest as well, so that the noise of later readings does not depend on
        # whether the platform happened to have stopped by now.
        noise = self.noise(float(getattr(self.options, "shaking_noise_rpm", 2.0)))
        return 0.0 if speed == 0 else round(max(0.0, speed + noise), 1)

    async def plate_locked(self) -> bool:
        """Whether the plate clamp is closed."""
        return self.sim_plate_locked
