"""Simulated reagent dispenser: peristaltic lines that must be primed, and a head that fills plates column by column.

Each reagent line is a length of tubing whose liquid content is modelled in
closed form: while the pump primes (forward) or purges (reverse) a line, the
liquid in its tubing changes linearly with time, capped at the tubing volume
and at empty, and is brought up to the present whenever it is read or the
pump changes.  The pump counts what it has pumped, so an operation that runs
to its end has moved exactly its volume, whatever the resolution of the clock.
A line is primed once its tubing is full; purging un-primes it at once,
because the pump draws the liquid back from the nozzles first.

A plate is filled one column at a time: the head moves over the column and
its nozzles dispense in as many passes as the plate has rows per nozzle.
``sim_dispenser_wells_ul`` records what went into each well of the plate in place,
which is how tests see that a cancelled run leaves the plate partly filled.

A stop from elsewhere (``stop_dispensing``, the lab's emergency stop) halts
the pump and the head at once and ends a running command with
:class:`~labmux.errors.CommandStoppedError`, saying how far it had got.  Each operation, and each stop that finds the dispenser at work,
increments ``sim_dispenser_run``, which is how the running command notices.
A stop that arrives after the pump has finished by itself changes nothing.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from labmux.capabilities.bulk_dispensing import BulkDispensing
from labmux.capabilities.types import PLATE_LAYOUTS, row_label
from labmux.errors import CommandStoppedError, InterlockError, InvalidParametersError
from labmux.jobs import report_progress, run_for
from labmux.sim.limits import driver_limit

if TYPE_CHECKING:
    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimBulkDispensing"]

#: The largest working volume of one well among the plates made in each format (uL) - deep-well
#: plates where they exist.  The dispenser cannot see which plate is in place, only be told its format.
_WELL_CAPACITY_UL: dict[int, float] = {
    6: 16_800.0,
    12: 6_900.0,
    24: 10_000.0,
    48: 5_000.0,
    96: 2_000.0,
    384: 240.0,
    1536: 12.5,
}
#: Tubing contents are compared to a nanolitre.
_EPS_UL = 1e-6


class SimBulkDispensing(BulkDispensing):
    """Simulated peristaltic reagent dispenser with four lines and an eight-nozzle head.

    ``prime_dispenser`` pumps the volume asked for through a line at
    ``dispenser_prime_rate_ul_s``; the line is primed once its tubing
    (``dispenser_tubing_ul``) is full, and the rest goes to the priming trough.
    ``purge_dispenser`` pumps the tubing back into the bottle at the same rate.
    ``dispense_plate`` takes ``dispenser_column_move_s`` to move to a column plus
    the dispensing time of each pass of the nozzles, and returns when the last
    column is filled.  Like dispensers that sense liquid in their lines, it
    refuses to dispense from a line that is not primed rather than fill the
    first wells with air; it also refuses a column the stated plate does not
    have, a volume larger than any well of that format holds (it cannot tell a
    deep-well plate from a shallow one), and a line it does not have.
    ``stop_dispensing`` and ``stop()`` halt the pump and the head at once: a
    column being filled at that moment counts as not filled, and a line being
    primed or purged keeps what is in its tubing; the command they cut short
    raises ``CommandStoppedError``.

    Simulation state:
        sim_dispenser_fill_ul: liquid in each line's tubing (uL), line 1 first.
        sim_dispenser_primed: whether each line is primed, line 1 first.
        sim_dispenser_reagent_used_ul: reagent taken from each line's bottle so far (uL).
        sim_dispenser_wells_ul: what has been dispensed into each well of the plate in place (uL).
        sim_dispenser_line: line (counting from 0) being primed or purged; None when none is.
        sim_dispenser_rate_ul_s: pump rate of that operation, negative while purging.
        sim_dispenser_at: simulated time the tubing contents were last brought up to date (s).
        sim_dispenser_end_at: simulated time the priming or purging ends by itself (s).
        sim_dispenser_todo_ul: volume the priming or purging under way has still to pump (uL).
        sim_dispenser_head_busy: whether ``dispense_plate`` is filling a plate.
        sim_dispenser_run: incremented by every operation and by every stop that finds the
            dispenser at work.

    Options:
        dispenser_channel_count (4): number of reagent lines.  Without the option, the highest
            ``channel_index`` the device's ``limits`` allow for ``dispense_plate``, so that a
            generic twin has its driver's lines.
        dispenser_tubing_ul (5000.0): liquid volume of one line's tubing.
        dispenser_prime_rate_ul_s (1000.0): pump rate while priming and purging.
        dispenser_nozzle_count (8): nozzles of the dispensing head.
        dispenser_nozzle_rate_ul_s (250.0): flow out of one nozzle.
        dispenser_column_move_s (0.2): time to move the head to a column.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel

    def sim_init(self) -> None:
        lines = self._sim_dispenser_line_count()
        self.sim_dispenser_fill_ul = [0.0] * lines
        self.sim_dispenser_primed = [False] * lines
        self.sim_dispenser_reagent_used_ul = [0.0] * lines
        self.sim_dispenser_wells_ul: dict[str, float] = {}
        self.sim_dispenser_line: int | None = None
        self.sim_dispenser_rate_ul_s = 0.0
        self.sim_dispenser_at = self.clock.now()
        self.sim_dispenser_end_at = self.sim_dispenser_at
        self.sim_dispenser_todo_ul = 0.0
        self.sim_dispenser_head_busy = False
        self.sim_dispenser_run = 0

    async def sim_stop(self) -> None:
        self._sim_dispenser_halt()

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        channel = int(params.get("channel_index", 1))
        if command == "dispense_plate":
            self._sim_dispenser_check_dispense(
                float(params["volume_ul"]), int(params["plate_format"]), params.get("columns"), channel
            )
        elif command in ("prime_dispenser", "purge_dispenser"):
            self._sim_dispenser_check_line(channel)

    # -- the model -----------------------------------------------------------

    def _sim_dispenser_line_count(self) -> int:
        lines = getattr(self.options, "dispenser_channel_count", None)
        if lines is None:
            lines = driver_limit(self, "dispense_plate", "channel_index").get("max")
        if isinstance(lines, bool) or not isinstance(lines, int | float) or lines < 1:
            return 4
        return int(lines)

    def _sim_dispenser_tubing_ul(self) -> float:
        return float(getattr(self.options, "dispenser_tubing_ul", 5000.0))

    def _sim_dispenser_prime_rate(self) -> float:
        return float(getattr(self.options, "dispenser_prime_rate_ul_s", 1000.0))

    def _sim_dispenser_advance(self) -> None:
        """Bring the tubing contents of the line being primed or purged up to the present."""
        line = self.sim_dispenser_line
        now = self.clock.now()
        if line is None:
            return
        if now >= self.sim_dispenser_end_at:
            pumped = self.sim_dispenser_todo_ul  # ran to its end: the pump counted the whole volume
        else:
            elapsed = max(0.0, now - self.sim_dispenser_at)
            pumped = min(self.sim_dispenser_todo_ul, abs(self.sim_dispenser_rate_ul_s) * elapsed)
        self.sim_dispenser_at = min(now, self.sim_dispenser_end_at)
        if pumped <= 0:
            return
        self.sim_dispenser_todo_ul -= pumped
        fill = self.sim_dispenser_fill_ul[line]
        tubing = self._sim_dispenser_tubing_ul()
        if self.sim_dispenser_rate_ul_s > 0:
            # Priming: the tubing fills, the excess goes to the trough; all of it is used up.
            self.sim_dispenser_reagent_used_ul[line] += pumped
            fill += pumped
            if fill >= tubing - _EPS_UL:
                fill = tubing
                self.sim_dispenser_primed[line] = True
            self.sim_dispenser_fill_ul[line] = fill
        else:  # purging: the tubing empties back into the bottle
            returned = fill if pumped >= fill - _EPS_UL else pumped
            self.sim_dispenser_fill_ul[line] = fill - returned
            self.sim_dispenser_reagent_used_ul[line] -= returned

    def _sim_dispenser_pumping(self) -> bool:
        return self.sim_dispenser_line is not None and self.clock.now() < self.sim_dispenser_end_at

    def _sim_dispenser_halt(self) -> None:
        """Stop the pump and the head now; nothing changes if the dispenser is idle."""
        self._sim_dispenser_advance()
        if self._sim_dispenser_pumping() or self.sim_dispenser_head_busy:
            self.sim_dispenser_run += 1
        self.sim_dispenser_line = None
        self.sim_dispenser_todo_ul = 0.0
        self.sim_dispenser_head_busy = False
        self.sim_dispenser_end_at = min(self.sim_dispenser_end_at, self.clock.now())

    def _sim_dispenser_check_line(self, channel_index: int) -> None:
        lines = len(self.sim_dispenser_fill_ul)
        if not 1 <= channel_index <= lines:
            raise InvalidParametersError(
                f"the dispenser has {lines} reagent line(s); there is no line {channel_index}",
                hint=f"Choose a channel_index from 1 to {lines} (see dispenser_channel_count).",
            )

    def _sim_dispenser_check_dispense(
        self, volume_ul: float, plate_format: int, columns: list[int] | None, channel_index: int
    ) -> None:
        self._sim_dispenser_check_line(channel_index)
        if plate_format not in PLATE_LAYOUTS:
            raise InvalidParametersError(
                f"{plate_format!r} is not a plate format the dispenser knows",
                hint=f"Supported formats: {', '.join(str(f) for f in PLATE_LAYOUTS)}.",
            )
        plate_columns = PLATE_LAYOUTS[plate_format][1]
        outside = sorted({c for c in columns or () if not 1 <= c <= plate_columns})
        if outside:
            raise InvalidParametersError(
                f"a {plate_format}-well plate has no column {', '.join(str(c) for c in outside)}",
                hint=f"It has columns 1 to {plate_columns}.",
            )
        capacity = _WELL_CAPACITY_UL[plate_format]
        if volume_ul > capacity:
            raise InvalidParametersError(
                f"{volume_ul:g} uL does not fit into a well of any {plate_format}-well plate "
                f"(at most about {capacity:g} uL)",
                hint=f"Dispense at most {capacity:g} uL per well - less into a shallow plate - or use "
                "a plate with larger wells.",
            )
        self._sim_dispenser_advance()
        if not self.sim_dispenser_primed[channel_index - 1]:
            raise InterlockError(
                f"reagent line {channel_index} is not primed; the first wells would get air",
                hint=f"Run prime_dispenser with channel_index {channel_index} and at least "
                f"{self._sim_dispenser_tubing_ul():g} uL, then dispense again.",
            )

    async def _sim_dispenser_pump_line(
        self, line: int, rate_ul_s: float, volume_ul: float, what: str
    ) -> None:
        """Prime or purge ``line`` by ``volume_ul``; the pump stops by itself at the end."""
        self._sim_dispenser_halt()
        now = self.clock.now()
        duration_s = volume_ul / abs(rate_ul_s)
        self.sim_dispenser_line = line
        self.sim_dispenser_rate_ul_s = rate_ul_s
        self.sim_dispenser_at = now
        self.sim_dispenser_end_at = now + duration_s
        self.sim_dispenser_todo_ul = volume_ul
        self.sim_dispenser_run += 1
        run = self.sim_dispenser_run

        async def sleep(seconds: float) -> None:
            await self.clock.sleep(seconds)
            if self.sim_dispenser_run != run:
                fill, tubing = self.sim_dispenser_fill_ul[line], self._sim_dispenser_tubing_ul()
                raise CommandStoppedError(
                    f"{what} of line {line + 1} was stopped part-way; its tubing holds {fill:.0f} of "
                    f"{tubing:g} uL",
                    hint="Something stopped the dispenser (stop_dispensing or a lab stop). Read "
                    "dispenser_primed and prime the line again before dispensing.",
                )

        try:
            await run_for(duration_s, sleep=sleep, what=what)
            # A timer can fire a hair early; the pump stops by itself at its end time, so wait for that.
            while (left := self.sim_dispenser_end_at - self.clock.now()) > 0:
                await sleep(left + 1e-6)
        finally:
            if self.sim_dispenser_run == run:  # also when cancelled; never stop a newer operation
                self._sim_dispenser_halt()

    # -- the capability ----------------------------------------------------

    async def dispense_plate(
        self,
        volume_ul: float,
        plate_format: int,
        columns: list[int] | None = None,
        channel_index: int = 1,
    ) -> None:
        """Fill the chosen columns column by column; return when the last is filled."""
        self._sim_dispenser_check_dispense(volume_ul, plate_format, columns, channel_index)
        rows, plate_columns = PLATE_LAYOUTS[plate_format]
        chosen = list(columns) if columns else list(range(1, plate_columns + 1))
        nozzles = max(1, int(getattr(self.options, "dispenser_nozzle_count", 8)))
        passes = math.ceil(rows / nozzles)
        column_s = float(getattr(self.options, "dispenser_column_move_s", 0.2)) + passes * volume_ul / float(
            getattr(self.options, "dispenser_nozzle_rate_ul_s", 250.0)
        )
        self._sim_dispenser_halt()
        self.sim_dispenser_run += 1
        run = self.sim_dispenser_run
        self.sim_dispenser_head_busy = True
        try:
            for done, column in enumerate(chosen):
                await self.clock.sleep(column_s)
                if self.sim_dispenser_run != run:
                    raise CommandStoppedError(
                        f"dispensing was stopped after {done} of {len(chosen)} column(s)",
                        hint="Something stopped the dispenser (stop_dispensing or a lab stop). The filled "
                        "columns stay filled; dispense the remaining columns if still wanted.",
                    )
                for row in range(rows):
                    well = f"{row_label(row)}{column}"
                    self.sim_dispenser_wells_ul[well] = self.sim_dispenser_wells_ul.get(well, 0.0) + volume_ul
                self.sim_dispenser_reagent_used_ul[channel_index - 1] += volume_ul * rows
                report_progress((done + 1) / len(chosen), f"column {column} filled")
        finally:
            if self.sim_dispenser_run == run:  # also when cancelled: the head stops where it is
                self.sim_dispenser_head_busy = False

    async def prime_dispenser(self, volume_ul: float, channel_index: int = 1) -> None:
        """Pump ``volume_ul`` through the line into the trough."""
        self._sim_dispenser_check_line(channel_index)
        rate = self._sim_dispenser_prime_rate()
        await self._sim_dispenser_pump_line(channel_index - 1, rate, volume_ul, "priming")

    async def purge_dispenser(self, channel_index: int = 1) -> None:
        """Pump the line's tubing back into the bottle; the line is no longer primed."""
        self._sim_dispenser_check_line(channel_index)
        line = channel_index - 1
        self._sim_dispenser_halt()
        self.sim_dispenser_primed[line] = False
        rate = self._sim_dispenser_prime_rate()
        await self._sim_dispenser_pump_line(line, -rate, self.sim_dispenser_fill_ul[line], "purging")

    async def stop_dispensing(self) -> None:
        """Halt the pump and the head at once."""
        self._sim_dispenser_halt()

    async def dispenser_primed(self) -> bool:
        """Whether every line is primed."""
        self._sim_dispenser_advance()
        return all(self.sim_dispenser_primed)

    async def dispenser_channel_count(self) -> int:
        """Number of reagent lines."""
        return len(self.sim_dispenser_fill_ul)
