"""Simulated plate peeler.

A peel is a sequence of timed phases - stage in, press tape onto the seal and
let it stick, pull, stage out - and the model changes at phase boundaries:
tape is used when it is pressed on, the seal leaves the plate at the pull.
Whether a seal comes off is decided at the pull, from a fault injection or a
seeded chance; the peeler's seal sensor then reports a seal that stayed on.

The phases are laid out on the simulated clock and each wait aims at the point
where its phase ends, so that timers that fire late (very late in simulated
time when ``time_scale`` is large) do not add up.

A cycle cannot be cancelled, but the lab's emergency stop can still end it:
``stop()`` halts the mechanism with the plate inside, the running cycle -
which waits in short stretches - raises
:class:`~labmux.errors.CommandStoppedError` within a simulated second, and the
peeler then refuses to run until a person has cleared it
(``sim_peeler_jammed``).  No command clears it.  In the simulation the
person's part is to set ``sim_peeler_jammed`` back to False or to reconnect
the device, which in a lab only an operator does.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from labmux.capabilities.plate_peeling import PlatePeeling
from labmux.errors import CommandStoppedError, DeviceError, InterlockError
from labmux.jobs import report_progress

if TYPE_CHECKING:
    import random

    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimPlatePeeling"]

#: A cycle looks this often (simulated seconds) whether a stop has halted it.
_POLL_S = 1.0


def _within(device: object, value: float) -> float:
    """``value`` brought into what the device's class allows for ``adhesion_time_s`` of ``peel_plate``.

    A driver narrows ``adhesion_time_s`` with ``limits`` to the settings its
    peeler has, and a generic twin inherits that.  The simulated peeler's own
    default must then be one of those settings, or the twin would do by
    default what its interface refuses to be asked for.
    """
    limits = getattr(type(device), "limits", None)
    per_command = limits.get("peel_plate") if isinstance(limits, Mapping) else None
    limit = per_command.get("adhesion_time_s") if isinstance(per_command, Mapping) else None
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


class SimPlatePeeling(PlatePeeling):
    """Simulated automated plate peeler with a tape roll, a take-up spool and seal sensing.

    A cycle moves the stage in (``peeler_stage_s``), presses the tape onto the
    seal for ``adhesion_time_s`` (default ``peeler_default_adhesion_s``), pulls
    (``peeler_pull_s``) and moves the stage out: about 13 s with the
    defaults.  Each cycle uses ``peeler_tape_per_cycle_pct`` of the roll.  Like
    a typical peeler it checks for the seal after the pull: a seal that stayed
    on fails the command after the plate has come back out.  A plate without a
    seal goes through the cycle and comes out open.  It refuses an empty
    stage, an empty tape roll, a full take-up spool and, after a stop in
    mid-cycle, any further peel until a person has cleared it - here, until
    ``sim_peeler_jammed`` is set back or the device is reconnected.  ``stop()``
    halts the mechanism where it is; it does nothing when the peeler is idle.

    Simulation state:
        sim_peeler_plate_present: whether the stage sensor sees a plate.
        sim_peeler_seal_on: whether the plate on the stage has a seal.
        sim_peeler_tape_pct: tape left on the roll (%), or None when the peeler cannot tell.
        sim_peeler_spool_full: whether the take-up spool is full (fault injection).
        sim_peeler_seal_sticks: when True, every seal stays on the plate (fault injection).
        sim_peeler_busy: whether a cycle is under way.
        sim_peeler_jammed: a stop left a plate inside; set back to False when a person has cleared
            it, and by every reconnect.
        sim_peeler_cycles: completed peeling cycles.
        sim_peeler_run: incremented by every cycle and every stop that halts one.

    Options:
        peeler_default_adhesion_s (2.5): adhesion time when a command leaves it out (brought inside
            what the class's limits allow for adhesion_time_s, as a generic twin needs).
        peeler_stage_s (4.0): time for the stage to move in or out.
        peeler_pull_s (2.0): time for the pull.
        peeler_tape_per_cycle_pct (0.25): tape used per cycle (400 peels to a roll).
        peeler_failure_rate (0.0): chance that a seal stays on, drawn from the seeded generator.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel
        rng: random.Random

    def sim_init(self) -> None:
        self.sim_peeler_plate_present = True
        self.sim_peeler_seal_on = True
        self.sim_peeler_tape_pct: float | None = 100.0
        self.sim_peeler_spool_full = False
        self.sim_peeler_seal_sticks = False
        self.sim_peeler_busy = False
        self.sim_peeler_jammed = False
        self.sim_peeler_cycles = 0
        self.sim_peeler_run = 0

    async def sim_connect(self) -> None:
        # Switched on again by a person, who has taken out whatever a stop left inside.
        self.sim_peeler_jammed = False

    async def sim_stop(self) -> None:
        self._sim_peeler_halt()

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command == "peel_plate":
            self._sim_peeler_check()

    # -- the model -------------------------------------------------------------

    def _sim_peeler_halt(self) -> None:
        if self.sim_peeler_busy:
            self.sim_peeler_busy = False
            self.sim_peeler_jammed = True
            self.sim_peeler_run += 1

    def _sim_peeler_check(self) -> None:
        if self.sim_peeler_jammed:
            raise InterlockError(
                "a peel was stopped part-way and the plate is still inside the peeler",
                hint="Ask a person to take the plate out, check its seal and clear the peeler.",
            )
        if not self.sim_peeler_plate_present:
            raise InterlockError(
                "the peeler's stage is empty",
                hint="Put a sealed plate on the stage, then peel again.",
            )
        per_cycle = float(getattr(self.options, "peeler_tape_per_cycle_pct", 0.25))
        # A hair of tolerance: the roll is counted down in floating point.
        if self.sim_peeler_tape_pct is not None and self.sim_peeler_tape_pct < per_cycle - 1e-9:
            raise InterlockError(
                "the peeler is out of tape",
                hint="Ask a person to load a new roll of peeling tape.",
            )
        if self.sim_peeler_spool_full:
            raise InterlockError(
                "the take-up spool of used tape is full",
                hint="Ask a person to empty the take-up spool.",
            )

    def _sim_peeler_check_run(self, run: int, doing: str) -> None:
        if self.sim_peeler_run != run:
            raise CommandStoppedError(
                f"the peeling cycle was stopped with the {doing}; the plate is still inside",
                hint="Ask a person to take the plate out and check its seal (it may be half peeled) "
                "and clear the peeler; then peel again if needed.",
            )

    async def _sim_peeler_wait(self, run: int, due: float, doing: str) -> None:
        """Wait until the simulated clock reads ``due``; raise if a stop halts the cycle meanwhile."""
        self._sim_peeler_check_run(run, doing)
        while (left := due - self.clock.now()) > 0:
            await self.clock.sleep(min(left, _POLL_S))
            self._sim_peeler_check_run(run, doing)

    # -- commands and properties ----------------------------------------------

    async def peel_plate(self, adhesion_time_s: float | None = None) -> None:
        """Run one peeling cycle."""
        self._sim_peeler_check()
        adhesion_s = float(
            adhesion_time_s
            if adhesion_time_s is not None
            else _within(self, float(getattr(self.options, "peeler_default_adhesion_s", 2.5)))
        )
        stage_s = float(getattr(self.options, "peeler_stage_s", 4.0))
        pull_s = float(getattr(self.options, "peeler_pull_s", 2.0))
        per_cycle = float(getattr(self.options, "peeler_tape_per_cycle_pct", 0.25))
        failure_rate = float(getattr(self.options, "peeler_failure_rate", 0.0))
        total = 2 * stage_s + adhesion_s + pull_s or 1.0
        self.sim_peeler_run += 1
        run = self.sim_peeler_run
        self.sim_peeler_busy = True
        # The cycle is laid out on the simulated clock: late timers do not add up.
        started = self.clock.now()
        due = started
        try:
            report_progress(0.0, "plate going in")
            due += stage_s
            await self._sim_peeler_wait(run, due, "plate going in")
            if self.sim_peeler_tape_pct is not None:
                self.sim_peeler_tape_pct = max(0.0, self.sim_peeler_tape_pct - per_cycle)
            report_progress((due - started) / total, "pressing the tape onto the seal")
            due += adhesion_s
            await self._sim_peeler_wait(run, due, "tape pressed onto the seal")
            report_progress((due - started) / total, "pulling the seal off")
            due += pull_s
            await self._sim_peeler_wait(run, due, "seal being pulled off")
            # Drawn for every cycle with a failure rate, whatever is on the stage, so that the
            # seeded sequence does not depend on it.
            unlucky = failure_rate > 0 and self.rng.random() < failure_rate
            if self.sim_peeler_seal_on and not (self.sim_peeler_seal_sticks or unlucky):
                self.sim_peeler_seal_on = False
            report_progress((due - started) / total, "plate coming out")
            due += stage_s
            await self._sim_peeler_wait(run, due, "plate coming out")
        except BaseException:
            # Cancelled from outside (the cycle itself cannot be): halt as stop() would.
            if self.sim_peeler_run == run:
                self._sim_peeler_halt()
            raise
        self.sim_peeler_busy = False
        self.sim_peeler_cycles += 1
        if self.sim_peeler_seal_on:
            raise DeviceError(
                "the seal stayed on the plate",
                hint="Peel again with a longer adhesion_time_s, or have a person remove the seal by hand.",
            )
        report_progress(1.0, "peeled")

    async def peel_tape_remaining_pct(self) -> float | None:
        """Tape left on the roll (%), or None when unknown."""
        if self.sim_peeler_tape_pct is None:
            return None
        return round(self.sim_peeler_tape_pct, 2)
