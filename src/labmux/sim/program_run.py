"""Simulated instrument with stored programs (a plate washer and a small HPLC in one).

A run is kept as "this program started at that time and takes this long", so
whether something is running, and for how long still, is read off the
simulated clock; ``start_program`` merely waits for the end of its own run.
That is also how a run started at the front panel is simulated: set the
``sim_`` state and the device is busy, with no command waiting for it.

An abort is written down per run (``sim_runs_aborted``) instead of being
inferred from the state of the instrument: by the time a waiting
``start_program`` looks again, the instrument may already be running
something else, and a run that finished must not be reported as aborted
because of that.

Helpers are named ``_sim_program_...``: mixins end up in one class with the
mixins of other capabilities, where a shorter name (``_running``) would
silently replace, or be replaced by, another mixin's helper of the same name.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Mapping
from typing import Any

from labmux.capabilities.program_run import ProgramInfo, ProgramResult, ProgramRun, Sample
from labmux.errors import (
    CommandStoppedError,
    ConfigurationError,
    DeviceBusyError,
    InvalidParametersError,
)
from labmux.jobs import report_progress
from labmux.sim.base import SimClock
from labmux.sim.limits import driver_limit

__all__ = ["SimProgramRun"]

#: The stored programs: what ``programs`` lists, plus what the simulation needs to run them.
_DEFAULT_PROGRAMS: list[dict[str, Any]] = [
    {
        "program_name": "prime",
        "description": "Prime the wash and dispense lines with wash buffer (bottle A). No parameters.",
        "duration_s": 30.0,
        "parameters": {},
        "takes_samples": False,
    },
    {
        "program_name": "wash_96_3x",
        "description": "Wash a 96-well plate three times with wash buffer and aspirate dry. "
        "Parameters: cycles (int, default 3), dispense_volume_ul (default 300).",
        "duration_s": 120.0,
        "parameters": {"cycles": 3, "dispense_volume_ul": 300.0},
        "takes_samples": False,
    },
    {
        "program_name": "hplc_gradient_10min",
        "description": "Reversed-phase gradient, 5-95 % acetonitrile in 10 min, UV 254 nm; one injection "
        "per sample, 600 s each. Takes a sample list (position = vial, volume_ul = injection volume, "
        "default 10). Parameters: flow_ml_min (default 1.0), column_temperature_c (default 30).",
        "duration_s": 600.0,
        "parameters": {"flow_ml_min": 1.0, "column_temperature_c": 30.0},
        "takes_samples": True,
    },
]


#: What a program is, as far as a twin can tell, when all that is known of it is its name.
_STAND_IN = (
    "Stand-in for the program of this name on the real instrument: what it does, how long it "
    "takes and which settings it has are not simulated."
)


def _unsupported(device: object, command: str) -> frozenset[str]:
    """The parameters of a command that the device's class says its instrument cannot take.

    A generic twin inherits ``unsupported_params`` from its driver, and its
    interface lacks those parameters; the simulated instrument must not ask
    for one of them.
    """
    declared = getattr(type(device), "unsupported_params", None)
    names = declared.get(command) if isinstance(declared, Mapping) else None
    return frozenset(names) if isinstance(names, list | tuple | set | frozenset) else frozenset()


def _file_name(text: str) -> str:
    """``text`` made safe to use as one part of a path."""
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", text).strip(".") or "_"


def _program(spec: Any) -> dict[str, Any]:
    """One configured program as a dict of its own."""
    program: dict[str, Any] = dict(spec) if isinstance(spec, Mapping) else {}
    duration = program.get("duration_s")
    parameters = program.get("parameters")
    if (
        not isinstance(program.get("program_name"), str)
        or isinstance(duration, bool)
        or not isinstance(duration, int | float)
        or duration < 0
        or not (parameters is None or isinstance(parameters, Mapping))
    ):
        raise ConfigurationError(
            f"programs: {spec!r} does not describe a stored program",
            hint="Each entry needs 'program_name' and 'duration_s' (seconds), and may have 'description', "
            "'parameters' ({name: stored value}) and 'takes_samples'.",
        )
    # What is not said is not there: no settings to override, no sample list.
    program["parameters"] = dict(parameters or {})
    program["takes_samples"] = bool(program.get("takes_samples", False))
    return program


def _suits(value: object, default: object) -> bool:
    """Whether ``value`` can stand in for a stored setting whose stored value is ``default``."""
    if isinstance(default, bool) or not isinstance(default, int | float):
        return isinstance(value, type(default))
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    # A whole number stays whole: 2.5 wash cycles are not a setting.
    return not isinstance(default, int) or float(value).is_integer()


class SimProgramRun(ProgramRun):
    """Simulated instrument with three stored programs: a line prime, a plate wash and an HPLC gradient.

    A run takes the program's stored duration (per sample, for a program that
    takes a sample list); ``start_program`` reports progress while it waits
    and returns the run's identifier, its elapsed time and one data file per
    sample (or one per run).  Like a real instrument it refuses a program it
    does not have, parameters the program does not take or of the wrong type,
    a sample list for a program that takes none (and the lack of one for a
    program that needs it), and a start while anything is running - also a
    run started at the front panel.  All of that is refused before the command
    runs (``sim_precheck``) and by ``start_program`` itself.  Parameters are
    recorded (``sim_run_parameters``); they do not change the simulated
    duration.

    ``stop_program`` (and ``stop()``) aborts the run at once and leaves the
    instrument idle, its safe state; the ``start_program`` waiting for that
    run then raises ``CommandStoppedError``, saying how long the run had
    lasted.  Cancelling
    ``start_program`` aborts the run the same way.  A stop that comes after
    the run's time is up does not turn the finished run into an aborted one.

    Simulation state:

    * ``sim_active_program`` - name of the program of the run under way, or None; a run
      is over, whatever this says, once its time is up.
    * ``sim_run_started_at`` / ``sim_run_duration_s`` - when the run started (simulated
      seconds) and how long it takes; the run is over at their sum.
    * ``sim_run_id`` - identifier of the run under way if start_program started it, else None.
    * ``sim_run_parameters`` - the settings of the last run started by start_program: the
      program's stored values with the overrides that were given.
    * ``sim_run_count`` - number of runs started through start_program (numbers run ids).
    * ``sim_runs_aborted`` - ``{run id: seconds it lasted}`` of aborted runs whose
      start_program has not reported the abort yet.

    To simulate a front-panel run, set ``sim_active_program``, ``sim_run_started_at =
    device.clock.now()``, ``sim_run_duration_s`` and ``sim_run_id = None``.

    Options: ``programs`` (list of dicts with ``program_name``, ``description``,
    ``duration_s``, ``parameters`` - names and stored values - and ``takes_samples``);
    a list that does not describe programs is a ``ConfigurationError`` when the
    device is created.  Without the option, a device whose ``limits`` pin
    ``program_name`` to a list of names - the generic twin of such a driver -
    has a stand-in of 60 s for each of those names instead of the three
    programs above; nothing being known about them, a stand-in takes any
    parameters, with or without samples.  And a device whose ``start_program``
    takes no ``samples`` (``unsupported_params``) does not have the gradient,
    the one program that cannot be started without them.
    """

    # Provided by SimDevice.
    clock: SimClock
    options: Any
    noise: Callable[[float], float]
    id: str

    def sim_init(self) -> None:
        self.sim_active_program: str | None = None
        self.sim_run_started_at = 0.0
        self.sim_run_duration_s = 0.0
        self.sim_run_id: str | None = None
        self.sim_run_parameters: dict[str, Any] = {}
        self.sim_run_count = 0
        self.sim_runs_aborted: dict[str, float] = {}
        self._sim_program_stored()  # refuses a malformed list now, not at the first start

    async def sim_stop(self) -> None:
        self._sim_program_abort()

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command == "start_program" and params.get("program_name") is not None:
            self._sim_program_check(
                str(params["program_name"]), params.get("parameters"), params.get("samples")
            )

    def _sim_program_stored(self) -> list[dict[str, Any]]:
        """The stored programs, each as a dict of its own."""
        stored: Any = getattr(self.options, "programs", None)
        if stored is None:
            pinned = driver_limit(self, "start_program", "program_name").get("allowed")
            if isinstance(pinned, list) and pinned:
                return [
                    {
                        "program_name": str(name),
                        "description": _STAND_IN,
                        "duration_s": 60.0,
                        "parameters": None,  # not known: nothing can be checked
                        "takes_samples": None,
                    }
                    for name in pinned
                ]
            programs = [dict(program) for program in _DEFAULT_PROGRAMS]
            if "samples" in _unsupported(self, "start_program"):
                # An instrument whose start_program takes no sample list has no program that
                # needs one: listing it would offer a program that can never be started.
                programs = [program for program in programs if not program["takes_samples"]]
            return programs
        if not isinstance(stored, list | tuple):
            raise ConfigurationError(
                f"programs must be a list of stored programs, not {stored!r}",
                hint="Give one entry per program: {'program_name': ..., 'duration_s': ...}.",
            )
        return [_program(spec) for spec in stored]

    def _sim_program_running(self) -> str | None:
        """The program running now; a run whose time is up is over.  Changes nothing."""
        if self.sim_active_program is None:
            return None
        if self.clock.now() >= self.sim_run_started_at + self.sim_run_duration_s:
            return None
        return self.sim_active_program

    def _sim_program_check(
        self, program_name: str, parameters: Mapping[str, Any] | None, samples: Any
    ) -> dict[str, Any]:
        """The stored program of that name, if this request can start it now; refuse otherwise.

        Changes nothing (shared with ``sim_precheck``).
        """
        stored = self._sim_program_stored()
        program = next((p for p in stored if p["program_name"] == program_name), None)
        if program is None:
            names = ", ".join(str(p["program_name"]) for p in stored)
            raise InvalidParametersError(
                f"there is no program {program_name!r} on this instrument",
                hint=f"Choose one listed in programs, by its description: {names}.",
            )
        known = program.get("parameters") is not None
        takes: dict[str, Any] = dict(program.get("parameters") or {})
        for key, value in (parameters or {}).items() if known else ():
            if key not in takes:
                raise InvalidParametersError(
                    f"program {program_name!r} has no parameter {key!r}",
                    hint=f"It takes: {', '.join(sorted(takes)) or 'no parameters'}; see its description.",
                )
            if not _suits(value, takes[key]):
                raise InvalidParametersError(
                    f"parameter {key!r} of program {program_name!r} must be like {takes[key]!r}, got {value!r}",
                    hint="Give the value in the program's own type and units, as in its description.",
                )
        takes_samples = program.get("takes_samples", False)
        if samples and takes_samples is False:
            raise InvalidParametersError(
                f"program {program_name!r} takes no sample list",
                hint="Omit samples for this program.",
            )
        if not samples and takes_samples is True:
            raise InvalidParametersError(
                f"program {program_name!r} needs a sample list",
                hint='Give samples: at least one {"sample_id": ..., "position": ...}.',
            )
        running = self._sim_program_running()
        if running is not None:
            raise DeviceBusyError(
                f"program {running!r} is already running on this instrument",
                hint="Wait until active_program is null (see program_remaining_s), or stop_program "
                "to abort it - the aborted run cannot be resumed.",
            )
        return program

    def _sim_program_abort(self) -> None:
        """Abort the run under way, if there is one; the instrument is idle afterwards."""
        if self._sim_program_running() is None:
            return
        # The run ends here: it is recorded as having lasted until now, shorter than planned.
        ran = max(0.0, self.clock.now() - self.sim_run_started_at)
        self.sim_run_duration_s = ran
        if self.sim_run_id is not None:
            self.sim_runs_aborted[self.sim_run_id] = ran
        self.sim_active_program = None
        self.sim_run_id = None

    async def start_program(
        self,
        program_name: str,
        parameters: dict[str, Any] | None = None,
        samples: list[Sample] | None = None,
        run_label: str | None = None,
    ) -> ProgramResult:
        program = self._sim_program_check(program_name, parameters, samples)
        self.sim_run_count += 1
        run_id = f"run-{self.sim_run_count:04d}"
        duration = float(program["duration_s"]) * (len(samples) if samples else 1)
        started = self.clock.now()
        self.sim_active_program = program_name
        self.sim_run_started_at = started
        self.sim_run_duration_s = duration
        self.sim_run_id = run_id
        self.sim_run_parameters = {**(program.get("parameters") or {}), **(parameters or {})}
        # Like a driver polling its instrument, the command looks once a (simulated) second, so
        # that an abort ends it within a second however long the run - it holds the device until
        # then.  Progress is passed on about 200 times a run, not at every look.
        report_every = max(1.0, duration / 200)
        reported_at = started
        try:
            while run_id not in self.sim_runs_aborted:
                left = started + duration - self.clock.now()
                if left <= 0:
                    break
                await self.clock.sleep(min(left, 1.0))
                now = self.clock.now()
                left = max(0.0, started + duration - now)
                due = left == 0 or now - reported_at >= report_every * (1 - 1e-9)
                if due and run_id not in self.sim_runs_aborted:
                    reported_at = now
                    report_progress(1.0 - left / duration, f"{program_name}: {left:.0f} s remaining")
        except asyncio.CancelledError:
            # Cancelling aborts the program - unless that run is over and the instrument has moved on.
            if self.sim_run_id == run_id:
                self._sim_program_abort()
            raise
        finally:
            ran = self.sim_runs_aborted.pop(run_id, None)
            if self.sim_run_id == run_id and self._sim_program_running() is None:
                # The run's time is up: the instrument is idle again.
                self.sim_active_program = None
                self.sim_run_id = None
        if ran is not None:
            raise CommandStoppedError(
                f"program {program_name!r} ({run_id}) was stopped after {ran:.0f} s of {duration:.0f} s",
                hint="The run was aborted and cannot be resumed; check what was being processed, then "
                "start the program again if needed.",
            )
        folder = f"sim://{self.id}/runs/{run_id}" + (f"-{_file_name(run_label)}" if run_label else "")
        if samples:
            files = [f"{folder}/{_file_name(sample['sample_id'])}.csv" for sample in samples]
        else:
            files = [f"{folder}/data.csv"]
        return ProgramResult(run_id=run_id, elapsed_s=duration, artifact_uris=files)

    async def stop_program(self) -> None:
        self._sim_program_abort()

    async def programs(self) -> list[ProgramInfo]:
        return [
            ProgramInfo(
                program_name=str(p["program_name"]),
                description=None if p.get("description") is None else str(p["description"]),
                estimated_duration_s=float(p["duration_s"]),
            )
            for p in self._sim_program_stored()
        ]

    async def active_program(self) -> str | None:
        return self._sim_program_running()

    async def program_remaining_s(self) -> float | None:
        if self._sim_program_running() is None:
            return None
        return max(0.0, self.sim_run_started_at + self.sim_run_duration_s - self.clock.now())
