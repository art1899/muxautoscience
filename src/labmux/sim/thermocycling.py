"""Simulated thermal cycler: a block that runs a staged temperature profile.

When ``run_profile`` starts, the whole run is laid out as a schedule - a
linear ramp to each step's temperature at the step's ramp rate (or the block's
fastest), then the hold, which counts from when the temperature is reached, as
on real cyclers.  The block temperature, the running stage and cycle and the
remaining time are all read off that schedule in closed form from the
simulated clock; nothing runs in the background, and the run ends at its
point on the simulated clock however late the command that waits for it
wakes up.  After the run, or when it is aborted, block and lid heating are off
and the block drifts towards ambient as a first-order system.

The schedule is kept per stage, not per cycle: all cycles of a stage after
the first are alike, so a profile of 50 stages of 999 cycles costs no more to
lay out, to check or to read than one of 50 cycles.

A stop (``stop_profile``, a stop of the device) while a profile runs aborts
it and makes the running ``run_profile`` raise
:class:`~labmux.errors.CommandStoppedError`, which says how far the run had
got, instead of letting it report a finished profile; under a lab its job
ends as cancelled, as the capability asks.
"""

from __future__ import annotations

import bisect
import dataclasses
import math
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from labmux.capabilities.thermocycling import ProfileResult, ProfileStage, Thermocycling
from labmux.errors import CommandStoppedError, DeviceBusyError, InvalidParametersError
from labmux.jobs import report_progress

if TYPE_CHECKING:
    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimThermocycling"]

#: Floor for rates and time constants taken from the options, so that a zero cannot divide.
_TINY = 1e-9
#: A running profile looks this often (simulated seconds) whether something else aborted it.
_POLL_S = 1.0


@dataclasses.dataclass(frozen=True)
class _Step:
    """One ramp-and-hold, in seconds from the start of its cycle."""

    start_s: float
    reached_s: float  # end of the ramp
    end_s: float  # end of the hold
    from_c: float
    to_c: float


@dataclasses.dataclass(frozen=True)
class _Cycles:
    """Cycles of one stage that are all alike and follow each other."""

    start_s: float  # from the start of the run
    cycle_s: float  # length of one of them
    count: int
    stage: int  # counting from 1
    first_cycle: int  # number of the first of them within the stage, counting from 1
    steps: tuple[_Step, ...]


@dataclasses.dataclass
class _Schedule:
    """A whole run, laid out when it starts."""

    cycles: list[_Cycles]
    ends_s: list[float]  # when each entry of ``cycles`` is over, from the start of the run
    total_s: float
    final_c: float  # block temperature at the end of the run
    #: Seconds into the run at which it was aborted; tells the ``run_profile`` that waits for it.
    aborted_s: float | None = None

    def at(self, t: float) -> tuple[int, int, float] | None:
        """(stage, cycle, block temperature) ``t`` seconds into the run; None once it is over."""
        t = max(t, 0.0)
        index = bisect.bisect_right(self.ends_s, t)
        if index >= len(self.cycles):
            return None
        group = self.cycles[index]  # its end lies after t, so its cycles have a length
        since = t - group.start_s
        done = min(group.count - 1, int(since / group.cycle_s))
        into = max(0.0, since - done * group.cycle_s)
        step = group.steps[-1]
        for candidate in group.steps:
            if into < candidate.end_s:
                step = candidate
                break
        if into >= step.reached_s:
            temperature = step.to_c
        else:
            ramped = (into - step.start_s) / (step.reached_s - step.start_s)
            temperature = step.from_c + (step.to_c - step.from_c) * ramped
        return group.stage, group.first_cycle + done, temperature


class SimThermocycling(Thermocycling):
    """Simulated 96-well thermal cycler (Peltier block and heated lid).

    The block ramps linearly at up to ``block_max_ramp_c_s`` (a typical
    silver or aluminium block does 3 to 5 degC/s) and holds each step for
    ``hold_s`` after reaching it.  ``profile_stage_index``,
    ``profile_cycle_index`` and ``profile_remaining_s`` follow the schedule.
    When the profile ends, is cancelled or is stopped, block and lid heating
    switch off and the block drifts back to ambient; a run stopped from
    elsewhere (``stop_profile``, ``stop()``) raises ``CommandStoppedError``.

    Refused when the request is made (``sim_precheck``) and again in the
    command, so that a profile never fails halfway: a start while a profile is
    running, and - with ``block_min_c`` / ``block_max_c`` set - a step outside
    what the block can reach.  ``limits`` do not reach into ``stages``, so
    these two options are how a composed instrument states its block's range;
    without them every step the capability allows is accepted, as a generic
    twin must.

    The lid is ``door_control``: a composed instrument refuses, in its
    ``precheck``, a start with the lid open, and static setpoints and opening
    the lid while a profile runs (``profile_stage_index`` is not null; it
    draws no noise and changes nothing, so a ``precheck`` may read it).

    Simulation state:
        sim_profile: the schedule of the profile that was started last and has not
            been cleared away (a private object), or None.
        sim_profile_started_at: simulated time at which that profile started, or None.
        sim_block_c, sim_block_at: block temperature (degC) at a simulated time,
            the starting point of the drift while no profile is installed.
        sim_cycler_lid_target_c: lid temperature of the profile that is installed, else None.
        sim_lid_c, sim_lid_at: lid temperature (degC) at a simulated time; the lid heats
            towards sim_cycler_lid_target_c while that profile runs and cools towards ambient
            otherwise (lid_temperature_c).
        sim_cycler_sample_volume_ul: sample volume of the last run.
        sim_block_temperature_c(): method returning the block temperature now.

    Options:
        block_max_ramp_c_s (4.0): fastest ramp of the block.
        block_min_c (none), block_max_c (none): what the block can reach; a step
            outside it is refused.
        lid_default_c (105.0): lid temperature when none is given.
        ambient_c (22.0): where the block drifts with heating off.
        block_cooling_tau_s (120.0): time constant of that drift.
        lid_heating_tau_s (30.0), lid_cooling_tau_s (300.0): time constants of the lid
            heating towards its setpoint and of its drift to ambient.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel

        def noise(self, sigma: float) -> float: ...

    def sim_init(self) -> None:
        self.sim_profile: _Schedule | None = None
        self.sim_profile_started_at: float | None = None
        self.sim_block_c = float(getattr(self.options, "ambient_c", 22.0))
        self.sim_block_at = self.clock.now()
        self.sim_cycler_lid_target_c: float | None = None
        self.sim_lid_c = self.sim_block_c
        self.sim_lid_at = self.sim_block_at
        self.sim_cycler_sample_volume_ul = 20.0

    async def sim_stop(self) -> None:
        await self.stop_profile()

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command == "run_profile":
            self._sim_check_profile(params.get("stages") or ())

    # -- the model ------------------------------------------------------------

    def _sim_block_c_at(self, now: float) -> float:
        """The block temperature at simulated time ``now`` (degC); changes nothing."""
        value, since = self.sim_block_c, self.sim_block_at
        schedule, started = self.sim_profile, self.sim_profile_started_at
        if schedule is not None and started is not None:
            position = schedule.at(now - started)
            if position is not None:
                return position[2]
            # Its time is up: heating went off when the last hold ended, and the block has drifted since.
            value, since = schedule.final_c, started + schedule.total_s
        ambient = float(getattr(self.options, "ambient_c", 22.0))
        tau_s = max(float(getattr(self.options, "block_cooling_tau_s", 120.0)), _TINY)
        return ambient + (value - ambient) * math.exp(-max(0.0, now - since) / tau_s)

    def _sim_lid_c_at(self, now: float) -> float:
        """The lid temperature at simulated time ``now`` (degC); changes nothing."""
        value, since = self.sim_lid_c, self.sim_lid_at
        target = self.sim_cycler_lid_target_c
        schedule, started = self.sim_profile, self.sim_profile_started_at
        if target is not None and schedule is not None and started is not None:
            # Heated from the start of the run until it ended (or until now), then left to cool.
            heated_until = min(now, started + schedule.total_s)
            if heated_until > since:
                tau_s = max(float(getattr(self.options, "lid_heating_tau_s", 30.0)), _TINY)
                value = target + (value - target) * math.exp(-(heated_until - since) / tau_s)
                since = heated_until
        ambient = float(getattr(self.options, "ambient_c", 22.0))
        tau_s = max(float(getattr(self.options, "lid_cooling_tau_s", 300.0)), _TINY)
        return ambient + (value - ambient) * math.exp(-max(0.0, now - since) / tau_s)

    def sim_block_temperature_c(self) -> float:
        """The block temperature right now (degC), from the schedule or the drift."""
        return self._sim_block_c_at(self.clock.now())

    def _sim_profile_running(self, now: float) -> tuple[_Schedule, float, tuple[int, int, float]] | None:
        """The profile running at ``now``: its schedule, the seconds into it, (stage, cycle, degC)."""
        schedule, started = self.sim_profile, self.sim_profile_started_at
        if schedule is None or started is None:
            return None
        position = schedule.at(now - started)
        return None if position is None else (schedule, now - started, position)

    def _sim_cycler_heating_off(self) -> None:
        """Block and lid heating are off from now on; whatever profile was installed is cleared away."""
        now = self.clock.now()
        self.sim_block_c = self._sim_block_c_at(now)
        self.sim_block_at = now
        self.sim_lid_c = self._sim_lid_c_at(now)
        self.sim_lid_at = now
        self.sim_profile = None
        self.sim_profile_started_at = None
        self.sim_cycler_lid_target_c = None

    def _sim_profile_schedule(self, stages: Sequence[ProfileStage], from_c: float) -> _Schedule:
        """Lay out a run that starts with the block at ``from_c``."""
        fastest = max(float(getattr(self.options, "block_max_ramp_c_s", 4.0)), _TINY)
        temperature, t = from_c, 0.0
        cycles: list[_Cycles] = []
        ends: list[float] = []
        for stage_index, stage in enumerate(stages, start=1):
            # The first cycle starts from wherever the block is; the others from the stage's last step.
            for first_cycle, count in ((1, 1), (2, int(stage["repeat_count"]) - 1)):
                if count < 1 or not stage["steps"]:
                    continue
                steps: list[_Step] = []
                into = 0.0
                for step in stage["steps"]:
                    rate = min(fastest, step.get("ramp_rate_c_s") or fastest)
                    target = float(step["temperature_c"])
                    reached = into + abs(target - temperature) / rate
                    end = reached + float(step["hold_s"])
                    steps.append(_Step(into, reached, end, temperature, target))
                    temperature, into = target, end
                cycles.append(_Cycles(t, into, count, stage_index, first_cycle, tuple(steps)))
                t += into * count
                ends.append(t)
        return _Schedule(cycles, ends, t, temperature)

    def _sim_check_profile(self, stages: Sequence[Mapping[str, Any]]) -> None:
        """Raise if this profile cannot start now; changes nothing."""
        low = getattr(self.options, "block_min_c", None)
        high = getattr(self.options, "block_max_c", None)
        for stage_index, stage in enumerate(stages, start=1):
            for step_index, step in enumerate(stage["steps"], start=1):
                wanted = float(step["temperature_c"])
                if (low is None or wanted >= low) and (high is None or wanted <= high):
                    continue
                if low is not None and high is not None:
                    reach = f"between {low:g} and {high:g} degC"
                elif low is not None:
                    reach = f"at or above {low:g} degC"
                else:
                    reach = f"at or below {high:g} degC"
                raise InvalidParametersError(
                    f"stage {stage_index}, step {step_index}: {wanted:g} degC is outside what the "
                    f"block can reach (it holds temperatures {reach})",
                    hint=f"Keep every step {reach}. Nothing was started.",
                )
        running = self._sim_profile_running(self.clock.now())
        if running is not None:
            schedule, t, _ = running
            raise DeviceBusyError(
                f"a profile is already running on this block ({schedule.total_s - t:.0f} s remaining)",
                hint="Wait until profile_remaining_s is null, or abort the run with stop_profile - an "
                "aborted run cannot be resumed.",
            )

    # -- the capability ---------------------------------------------------------

    async def run_profile(
        self,
        stages: list[ProfileStage],
        lid_temperature_c: float | None = None,
        sample_volume_ul: float | None = None,
    ) -> ProfileResult:
        """Run the profile to its end, then switch block and lid heating off."""
        self._sim_check_profile(stages)  # refuses before anything starts
        self._sim_cycler_heating_off()  # clears away a finished run, and fixes the block temperature at now
        started = self.sim_block_at
        schedule = self._sim_profile_schedule(stages, self.sim_block_c)
        total_s = schedule.total_s
        self.sim_profile = schedule
        self.sim_profile_started_at = started
        self.sim_cycler_lid_target_c = (
            float(getattr(self.options, "lid_default_c", 105.0))
            if lid_temperature_c is None
            else float(lid_temperature_c)
        )
        if sample_volume_ul is not None:
            self.sim_cycler_sample_volume_ul = float(sample_volume_ul)
        report_every_s = max(1.0, total_s / 500)
        report_at = started + report_every_s
        try:
            while True:
                if schedule.aborted_s is not None:
                    position = schedule.at(schedule.aborted_s)
                    where = "" if position is None else f" (stage {position[0]}, cycle {position[1]})"
                    raise CommandStoppedError(
                        f"the profile was stopped after {schedule.aborted_s:.0f} s of {total_s:.0f} s"
                        f"{where}; block and lid heating are off",
                        hint="Something stopped the cycler (stop_profile or a lab stop). A stopped run "
                        "cannot be resumed and the reaction is probably lost: check the samples, then "
                        "start a new run_profile if needed.",
                    )
                now = self.clock.now()
                if now >= report_at and total_s > 0:
                    done_s = min(total_s, now - started)
                    position = schedule.at(done_s)
                    where = "" if position is None else f"stage {position[0]}, cycle {position[1]}: "
                    report_progress(done_s / total_s, f"{where}{total_s - done_s:.0f} s remaining")
                    report_at = now + report_every_s
                # The run ends at a point on the simulated clock, however late a timer fires.
                left = started + total_s - now
                if left <= 0:
                    break
                # In short stretches, so that an abort ends the command within a second.
                await self.clock.sleep(min(left, _POLL_S))
        finally:
            # Finished or cancelled: switch the heating off.  A stop has done that already, and
            # after it another run may have started that must be left alone.
            if self.sim_profile is schedule:
                self._sim_cycler_heating_off()
        report_progress(1.0, "finished; block and lid heating are off")
        return ProfileResult(
            elapsed_s=round(total_s, 3),
            completed_cycle_count=sum(int(stage["repeat_count"]) for stage in stages),
        )

    async def stop_profile(self) -> None:
        """Abort the running profile, if any, and switch block and lid heating off."""
        running = self._sim_profile_running(self.clock.now())
        if running is not None:
            schedule, t, _ = running
            schedule.aborted_s = t
        self._sim_cycler_heating_off()

    async def profile_stage_index(self) -> int | None:
        """The running stage, counting from 1; None while no profile runs."""
        running = self._sim_profile_running(self.clock.now())
        return None if running is None else running[2][0]

    async def profile_cycle_index(self) -> int | None:
        """The running repetition of the stage, counting from 1; None while no profile runs."""
        running = self._sim_profile_running(self.clock.now())
        return None if running is None else running[2][1]

    async def profile_remaining_s(self) -> float | None:
        """Time until the running profile ends; None while no profile runs."""
        running = self._sim_profile_running(self.clock.now())
        return None if running is None else round(max(0.0, running[0].total_s - running[1]), 1)

    async def lid_temperature_c(self) -> float:
        """The heated lid's temperature: towards its setpoint while a profile runs, towards ambient after."""
        return round(self._sim_lid_c_at(self.clock.now()) + self.noise(0.1), 2)
