"""Simulated centrifuge: a rotor that takes time to spin up and to brake.

Rotor speed changes linearly at the run-up or braking rate in force at the
moment (a centrifuge's drive accelerates and brakes at a roughly constant
torque), and is computed in closed form from the simulated clock whenever it
is read or changed.  A run is run-up, ``duration_s`` at speed, then braking;
``spin`` returns when the rotor is at rest again, and the progress it reports
counts all three.

A run is laid out when it starts, as the instrument's own program would run
it: the drive starts braking by itself at ``sim_rotor_brake_at``, a point on
the simulated clock, whenever the command that waits for it happens to wake
up.  A timer that fires a little late in real time is very late in simulated
time when ``time_scale`` is large; with the brake on the clock, the samples
see exactly the run that was asked for at any ``time_scale``.

Force and speed are related through the installed rotor's radius,
RCF = 1.118e-5 * r[cm] * rpm^2, which only the instrument knows - here the
option ``rotor_radius_cm``.

A stop (``stop_spin``, a stop of the device) while a run is in progress
brakes the rotor and makes the running ``spin`` raise
:class:`~labmux.errors.CommandStoppedError`, which says how far the run had
got: it never reports a run it did not complete, and under a lab its job ends
as cancelled, as the capability asks.  Cancelling ``spin`` brakes the rotor
and re-raises at once, without waiting for rest.  Each start, and each stop that stops something, increments
``sim_rotor_run``, which is how the running command notices.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from labmux.capabilities.centrifugation import Centrifugation, SpinResult
from labmux.errors import (
    CommandStoppedError,
    DeviceBusyError,
    DeviceError,
    InterlockError,
    InvalidParametersError,
)
from labmux.jobs import report_progress

if TYPE_CHECKING:
    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimCentrifugation"]

_RCF_PER_CM_RPM2 = 1.118e-5
#: ``present_bucket`` turns the rotor at this crawl for this long: at most two thirds of a turn.
_POSITIONING_RPM = 20.0
_POSITIONING_S = 2.0
#: Bounds for rates taken from the options: a zero must not divide, and an infinite one (a
#: rotor that is at speed, or at rest, at once) must not turn a speed into "not a number".
_TINY = 1e-6
_FASTEST = 1e12
#: A running command looks this often (simulated seconds) whether something else stopped the rotor.
_POLL_S = 1.0


def _about(seconds: float) -> str:
    """A duration for a hint: 'about 40 s', or 'under a second'."""
    return "under a second" if seconds < 1 else f"about {seconds:.0f} s"


class SimCentrifugation(Centrifugation):
    """Simulated benchtop centrifuge with a swing-out rotor.

    Runs up at ``acceleration_pct`` of ``max_accel_rpm_s``, holds speed for
    ``duration_s``, then brakes at ``brake_pct`` of ``max_brake_rpm_s`` (0
    coasts at ``coast_rpm_s``, as on real instruments, and takes minutes).
    ``stop_spin`` and ``stop()`` start braking - with the running program's
    brake setting, as a centrifuge's stop key does - and return at once:
    ``rotor_at_rest`` turns true when the rotor has stopped, and a composed
    instrument keeps its lid locked until then.  A new run, and turning the
    rotor to a bucket, are refused while the rotor still turns - when the
    request is made (``sim_precheck``) and again in the command.
    ``present_bucket`` turns the rotor at a crawl for two seconds, during which
    it is not at rest either.  An unbalanced load (``sim_rotor_imbalance``, looked at
    when a run starts) is detected during run-up: the rotor brakes and ``spin``
    fails with a device error, as the imbalance switch of a real centrifuge
    does.  A run, or a turn to a bucket, that ``stop_spin`` or ``stop()``
    ends early raises ``CommandStoppedError``.  The chamber temperature
    requested with ``temperature_c`` is recorded only.  ``rotor_at_rest``
    draws no noise and changes nothing, so a composed instrument's
    ``precheck`` may read it.

    With ``max_speed_rpm`` set, a run that needs a faster rotor is refused.
    Without it only the device's published ``limits`` apply, so that a generic
    twin accepts exactly what the driver it stands in for accepts.

    Simulation state:
        sim_rotor_rpm: rotor speed at time ``sim_rotor_at`` (rpm).
        sim_rotor_at: simulated time of that value (s).
        sim_rotor_setpoint_rpm: speed the drive is heading for as of ``sim_rotor_at``;
            0 when braking or at rest.
        sim_rotor_brake_at: simulated time at which the run in progress starts braking
            by itself, or None.  ``rotor_at_rest`` and ``rotor_speed_rpm`` bring all
            four up to date.
        sim_rotor_accel_rpm_s: run-up rate of the current run.
        sim_rotor_brake_rpm_s: braking rate of the current run.
        sim_rotor_run: incremented by every start and by every stop that stops something.
        sim_rotor_imbalance: set True to simulate an unbalanced rotor.
        sim_rotor_chamber_target_c: chamber temperature requested by the last run, or None.
        sim_bucket_at_loading: bucket at the loading position (counting from 1), or None
            once the rotor has turned away from it.

    Options:
        rotor_radius_cm (8.0): radius at which force is computed.
        max_speed_rpm (none): fastest the installed rotor may turn; a faster run is refused.
        max_accel_rpm_s (1000.0), max_brake_rpm_s (1000.0), coast_rpm_s (50.0): rates.
        bucket_count (4): bucket positions of the installed rotor.
        rotor_noise_rpm (5.0): standard deviation of a speed reading while turning.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel

        def noise(self, sigma: float) -> float: ...

    def sim_init(self) -> None:
        self.sim_rotor_rpm = 0.0
        self.sim_rotor_at = self.clock.now()
        self.sim_rotor_setpoint_rpm = 0.0
        self.sim_rotor_brake_at: float | None = None
        self.sim_rotor_accel_rpm_s = self._sim_rotor_rate("max_accel_rpm_s", 1000.0)
        self.sim_rotor_brake_rpm_s = self._sim_rotor_rate("max_brake_rpm_s", 1000.0)
        self.sim_rotor_run = 0
        self.sim_rotor_imbalance = False
        self.sim_rotor_chamber_target_c: float | None = None
        self.sim_bucket_at_loading: int | None = None

    async def sim_stop(self) -> None:
        self._sim_brake_rotor()

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command == "spin":
            self._sim_check_spin(params.get("rcf_xg"), params.get("speed_rpm"))
        elif command == "present_bucket" and params.get("bucket_index") is not None:
            self._sim_check_bucket(int(params["bucket_index"]))

    # -- the model ------------------------------------------------------------

    def _sim_rotor_rate(self, option: str, default: float) -> float:
        return min(max(float(getattr(self.options, option, default)), _TINY), _FASTEST)

    def _sim_rotor_radius_cm(self) -> float:
        return max(float(getattr(self.options, "rotor_radius_cm", 8.0)), _TINY)

    def _sim_rotor_ramp(self, speed: float, goal: float, seconds: float) -> float:
        """``speed`` after heading for ``goal`` for ``seconds`` at the current run's rates."""
        gap = goal - speed
        rate = self.sim_rotor_accel_rpm_s if gap > 0 else self.sim_rotor_brake_rpm_s
        step = rate * max(0.0, seconds)
        return goal if abs(gap) <= step else speed + math.copysign(step, gap)

    def _sim_rotor_state(self, now: float) -> tuple[float, float]:
        """(rotor speed, speed the drive heads for) at simulated time ``now``; changes nothing."""
        speed, since, goal = self.sim_rotor_rpm, self.sim_rotor_at, self.sim_rotor_setpoint_rpm
        brake_at = self.sim_rotor_brake_at
        if brake_at is not None and now >= brake_at:  # the run has started braking by itself
            speed, since, goal = self._sim_rotor_ramp(speed, goal, brake_at - since), brake_at, 0.0
        return self._sim_rotor_ramp(speed, goal, now - since), goal

    def _sim_advance_rotor(self) -> float:
        """Bring the simulation state up to the present and return the rotor speed."""
        now = self.clock.now()
        self.sim_rotor_rpm, self.sim_rotor_setpoint_rpm = self._sim_rotor_state(now)
        if self.sim_rotor_brake_at is not None and now >= self.sim_rotor_brake_at:
            self.sim_rotor_brake_at = None
        self.sim_rotor_at = now
        return self.sim_rotor_rpm

    def _sim_drive_rotor(self, speed_rpm: float, brake_after_s: float) -> tuple[int, float]:
        """Head for ``speed_rpm`` from now on and brake ``brake_after_s`` later.

        Returns the run's number and the simulated time at which it started.
        """
        self._sim_advance_rotor()
        started = self.sim_rotor_at
        self.sim_rotor_setpoint_rpm = speed_rpm
        self.sim_rotor_brake_at = started + brake_after_s
        self.sim_bucket_at_loading = None  # the rotor turns away from wherever it stood
        self.sim_rotor_run += 1
        return self.sim_rotor_run, started

    def _sim_brake_rotor(self) -> None:
        """Start braking; a rotor that brakes already, or is at rest, is left alone."""
        self._sim_advance_rotor()
        if self.sim_rotor_setpoint_rpm != 0 or self.sim_rotor_brake_at is not None:
            self.sim_rotor_setpoint_rpm = 0.0
            self.sim_rotor_brake_at = None
            self.sim_rotor_run += 1

    async def _sim_wait_for_rotor_rest(self) -> None:
        # A loop, because a timer may fire a hair early and leave the rotor barely turning.
        while (speed := self._sim_advance_rotor()) > 0 and self.sim_rotor_setpoint_rpm == 0:
            await self.clock.sleep(speed / self.sim_rotor_brake_rpm_s + 0.001)

    # -- checks, shared by sim_precheck and the commands ------------------------

    def sim_rotor_outlook(self) -> tuple[float, float | None, float]:
        """(rotor speed now, seconds until the drive brakes by itself, seconds of braking after that).

        The second is None while nothing drives the rotor - it brakes or is at
        rest - and ``math.inf`` for a drive without a set end.  Lets a refusal
        tell a run in progress from a rotor that is coming to rest.  Changes
        nothing.
        """
        now = self.clock.now()
        speed, heading_for = self._sim_rotor_state(now)
        brake_rate = max(self.sim_rotor_brake_rpm_s, _TINY)
        if heading_for <= 0:
            return speed, None, speed / brake_rate
        brake_at = self.sim_rotor_brake_at
        until_brake = math.inf if brake_at is None else max(0.0, brake_at - now)
        return speed, until_brake, heading_for / brake_rate

    def _sim_require_rotor_rest(self, what: str) -> None:
        speed, until_brake, braking_s = self.sim_rotor_outlook()
        if until_brake is not None:
            # Driven: a spin or a turn to a bucket is in progress, nothing brakes yet.
            when = "" if math.isinf(until_brake) else f", and brakes by itself in {_about(until_brake)}"
            raise DeviceBusyError(
                f"the rotor is still turning ({speed:.0f} rpm): a command is driving it{when}; cannot {what}",
                hint="Wait for the command that drives it to return, or end it with stop_spin; braking then "
                f"takes {_about(braking_s)}, and rotor_at_rest turns true when the rotor has stopped.",
            )
        if speed > 0:
            raise InterlockError(
                f"the rotor is still turning ({speed:.0f} rpm) and braking; cannot {what}",
                hint=f"Wait until rotor_at_rest is true ({_about(braking_s)} more), then try again.",
            )

    def _sim_check_spin(self, rcf_xg: float | None, speed_rpm: float | None) -> float:
        """Refuse a run that cannot start now; return the rotor speed it asks for (rpm)."""
        radius = self._sim_rotor_radius_cm()
        if speed_rpm is not None and rcf_xg is None:
            target = float(speed_rpm)
        elif rcf_xg is not None and speed_rpm is None:
            target = math.sqrt(float(rcf_xg) / (_RCF_PER_CM_RPM2 * radius))
        else:
            raise InvalidParametersError(
                "a run is specified by rcf_xg or by speed_rpm, not by both or neither",
                hint="Give exactly one of rcf_xg and speed_rpm.",
            )
        max_rpm = getattr(self.options, "max_speed_rpm", None)
        if max_rpm is not None and target > float(max_rpm):
            max_rcf = _RCF_PER_CM_RPM2 * radius * float(max_rpm) ** 2
            raise InvalidParametersError(
                f"the installed rotor is rated for at most {max_rpm:.0f} rpm ({max_rcf:.0f} x g); "
                f"this run needs {target:.0f} rpm",
                hint=f"Ask for at most {max_rpm:.0f} rpm or {max_rcf:.0f} x g.",
            )
        self._sim_require_rotor_rest("start a run")
        return target

    def _sim_check_bucket(self, bucket_index: int) -> None:
        count = int(getattr(self.options, "bucket_count", 4))
        if not 1 <= bucket_index <= count:
            raise InvalidParametersError(
                f"the installed rotor has {count} buckets; there is no bucket {bucket_index}",
                hint=f"Choose a bucket between 1 and {count} (see bucket_count).",
            )
        self._sim_require_rotor_rest("turn to a bucket")

    # -- the capability ---------------------------------------------------------

    async def spin(
        self,
        duration_s: float,
        rcf_xg: float | None = None,
        speed_rpm: float | None = None,
        temperature_c: float | None = None,
        acceleration_pct: float | None = None,
        brake_pct: float | None = None,
    ) -> SpinResult:
        """Run up, hold speed for ``duration_s``, brake, and return at rest."""
        target = self._sim_check_spin(rcf_xg, speed_rpm)
        max_accel = self._sim_rotor_rate("max_accel_rpm_s", 1000.0)
        max_brake = self._sim_rotor_rate("max_brake_rpm_s", 1000.0)
        coast = self._sim_rotor_rate("coast_rpm_s", 50.0)
        brake = 100.0 if brake_pct is None else brake_pct
        self._sim_advance_rotor()  # the last run's rates applied until now
        self.sim_rotor_accel_rpm_s = max(
            max_accel * (100.0 if acceleration_pct is None else acceleration_pct) / 100, _TINY
        )
        self.sim_rotor_brake_rpm_s = max(coast + (max_brake - coast) * brake / 100, _TINY)
        self.sim_rotor_chamber_target_c = temperature_c
        runup_s = target / self.sim_rotor_accel_rpm_s
        brake_after_s = runup_s + duration_s
        # Progress counts the whole command, braking included: coasting down takes minutes.
        total_s = brake_after_s + target / self.sim_rotor_brake_rpm_s
        unbalanced = self.sim_rotor_imbalance
        # An unbalanced rotor trips the imbalance switch a quarter of the way up.
        run, started = self._sim_drive_rotor(target, runup_s / 4 if unbalanced else brake_after_s)
        report_every_s = max(1.0, total_s / 200)
        report_at = started + report_every_s

        def report(what: str) -> None:
            # Always from the clock, so that the fraction never steps back between two phases.
            done_s = min(total_s, self.clock.now() - started)
            report_progress(done_s / total_s, f"{what}, {total_s - done_s:.0f} s left")

        async def wait_until(due: float, what: str) -> None:
            """Wait for a point on the simulated clock, reporting progress; fail if the run was stopped."""
            nonlocal report_at
            while True:
                if self.sim_rotor_run != run:
                    at_speed = min(max(0.0, self.clock.now() - started - runup_s), float(duration_s))
                    raise CommandStoppedError(
                        f"the run was stopped while {what}, after {at_speed:.0f} s of {duration_s:.0f} s "
                        "at speed; the rotor is braking",
                        hint="Something stopped the centrifuge (stop_spin or a lab stop). Wait for "
                        "rotor_at_rest, check the samples, and spin again for the rest if needed.",
                    )
                now = self.clock.now()
                if now >= report_at and total_s > 0:
                    report(what)
                    report_at = now + report_every_s
                if now >= due:
                    return
                # In short stretches, so that a stop ends the command within a second.
                await self.clock.sleep(min(due - now, _POLL_S))

        try:
            if unbalanced:
                await wait_until(started + runup_s / 4, "running up")
                raise DeviceError(
                    "imbalance detected during run-up; the rotor is braking",
                    device_code="IMBALANCE",
                    hint="Wait for rotor_at_rest, open the lid, load opposite positions with equal "
                    "weights, and start the run again.",
                )
            await wait_until(started + runup_s, "running up")
            await wait_until(started + brake_after_s, "at speed")
        finally:
            if self.sim_rotor_run == run:  # also when cancelled: never leave the rotor driven
                self._sim_brake_rotor()
        # The run is complete; what is left is the rotor running down, which nothing can hurry.
        while (speed := self._sim_advance_rotor()) > 0 and self.sim_rotor_setpoint_rpm == 0:
            report("braking")
            # A hair longer than it takes, because a timer may fire a hair early.
            await self.clock.sleep(min(speed / self.sim_rotor_brake_rpm_s + 0.001, report_every_s))
        report_progress(1.0, "at rest")
        return SpinResult(
            elapsed_s=round(float(duration_s), 3),
            reached_speed_rpm=round(target, 1),
            reached_rcf_xg=round(_RCF_PER_CM_RPM2 * self._sim_rotor_radius_cm() * target**2, 1),
        )

    async def stop_spin(self) -> None:
        """Start braking with the run's brake setting; returns at once (watch rotor_at_rest)."""
        self._sim_brake_rotor()

    async def present_bucket(self, bucket_index: int) -> None:
        """Turn the rotor at a crawl until the bucket is at the loading position."""
        self._sim_check_bucket(bucket_index)
        run, started = self._sim_drive_rotor(_POSITIONING_RPM, _POSITIONING_S)
        try:
            while self.sim_rotor_run == run and (left := started + _POSITIONING_S - self.clock.now()) > 0:
                await self.clock.sleep(min(left, _POLL_S))
        finally:
            stopped = self.sim_rotor_run != run
            if not stopped:  # arrived, or cancelled: never leave the rotor driven
                self._sim_brake_rotor()
        if stopped:
            raise CommandStoppedError(
                f"the rotor was stopped before bucket {bucket_index} reached the loading position",
                hint="Something stopped the centrifuge (stop_spin or a lab stop). Wait for "
                "rotor_at_rest, then call present_bucket again.",
            )
        await self._sim_wait_for_rotor_rest()
        self.sim_bucket_at_loading = bucket_index

    async def rotor_speed_rpm(self) -> float:
        """Measured rotor speed; exactly 0 at rest."""
        speed = self._sim_advance_rotor()
        # Drawn at rest as well, so that the noise of later readings does not depend on
        # whether the rotor happened to have stopped by now.
        noise = self.noise(float(getattr(self.options, "rotor_noise_rpm", 5.0)))
        return 0.0 if speed == 0 else round(max(0.0, speed + noise), 0)

    async def rotor_at_rest(self) -> bool:
        """Whether the rotor has stopped and nothing drives it; draws no noise, changes nothing."""
        speed, heading_for = self._sim_rotor_state(self.clock.now())
        return speed == 0 and heading_for == 0

    async def rotor_rcf_xg(self) -> float:
        """Force at the rotor radius, from the true speed."""
        return round(_RCF_PER_CM_RPM2 * self._sim_rotor_radius_cm() * self._sim_advance_rotor() ** 2, 1)

    async def bucket_count(self) -> int:
        """Number of bucket positions of the installed rotor."""
        return int(getattr(self.options, "bucket_count", 4))
