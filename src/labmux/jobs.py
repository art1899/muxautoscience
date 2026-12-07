"""Jobs: every command runs as one.

Instruments are slow and people are slower - a centrifuge run takes minutes, a
human approval can take longer - so nothing in labmux assumes a command
finishes within one request.  ``Lab.submit`` returns a :class:`Job` at once;
callers wait for as long as suits them and poll or cancel after that.
"""

from __future__ import annotations

import asyncio
import contextvars
import copy
import enum
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from labmux.errors import JobNotFoundError, LabmuxError
from labmux.events import EventBus

__all__ = ["Job", "JobManager", "JobState", "report_progress", "run_for"]


class JobState(enum.StrEnum):
    """Where a job is in its life: waiting for a person, queued, running, or finished (and how)."""

    #: Waiting for a human to approve.
    PENDING_APPROVAL = "pending_approval"
    #: Approved (or needing no approval), waiting for the device to be free.
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    #: A human said no, or nobody answered in time.  Nothing was executed.
    DENIED = "denied"

    @property
    def finished(self) -> bool:
        return self in _FINISHED


_FINISHED = frozenset({JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED, JobState.DENIED})


@dataclass
class Job:
    """A command or a protocol the lab has accepted, from the request to its outcome.

    Every request that may act becomes a job, so that a caller can follow it
    (``get_job``, ``wait``), cancel it, and read what happened - including
    whether anything was sent to an instrument at all.
    """

    id: str
    #: ``"command"`` or ``"protocol"``.
    kind: str
    actor: str
    source: str
    #: Whose job this is: the session that created it (the actor where the
    #: caller has no session), as ``RequestHistory.owner`` spells it -
    #: ``"session:<id>"`` or ``"actor:<name>"``.  A job is cancelled by its
    #: own session or by an operator; stopping a device or the lab is open to
    #: everyone.
    session: str = ""
    #: Identity of the request behind the job - same session, same content -
    #: so that an identical request sent again while this one still waits is
    #: answered with this job instead of being stacked on top of it.
    request_key: str = ""
    device_id: str | None = None
    #: Ids of the devices that what is left of this job touches: the device of
    #: a command; for a protocol the devices of every step that has not
    #: finished, waits on a property and readings included.  It only shrinks.
    #: Stopping a device cancels every unfinished job that has it in this set.
    devices: frozenset[str] = frozenset()
    command: str | None = None
    #: Resolved parameters (defaults filled in).  A record for whoever looks
    #: at the job - a copy of what the request holds, not the object that is
    #: executed: changing it changes nothing about what runs.
    params: dict[str, Any] = field(default_factory=dict)
    #: Effective risk label of the request.
    risk: str = "safe"
    state: JobState = JobState.QUEUED
    #: Fraction complete in ``[0, 1]`` when the driver reports it.
    progress: float | None = None
    message: str = ""
    result: Any = None
    error: dict[str, Any] | None = None
    #: What came of stopping the device when a command of this job was cut
    #: short - interrupted while it ran, or past its time limit:
    #: ``{"device_id": ..., "outcome": "stopped" | "failed" | "not_connected"}``,
    #: with an ``error`` text if the device did not confirm.  ``None`` if
    #: nothing was cut short.  Callers find it under ``error.details.device_stop``.
    device_stop: dict[str, Any] | None = None
    approval_id: str | None = None
    cancellable: bool = False
    #: For protocols: one record per step.
    steps: list[dict[str, Any]] = field(default_factory=list)
    #: For protocols: the steps as ``run_protocol`` took them (checked and
    #: normalised), so that what ran can be saved and submitted again.
    #: Not part of :meth:`snapshot`; the step records above say what happened.
    protocol_steps: list[dict[str, Any]] = field(default_factory=list)
    title: str = ""
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None

    def __post_init__(self) -> None:
        self._done = asyncio.Event()
        self._decided = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    @property
    def finished(self) -> bool:
        return self.state.finished

    async def wait(self, timeout_s: float | None = None) -> bool:
        """Wait until the job finishes; ``False`` if ``timeout_s`` elapses first."""
        if self.finished:
            return True
        try:
            async with asyncio.timeout(timeout_s):
                await self._done.wait()
        except TimeoutError:
            return False
        return True

    async def wait_decided(self, timeout_s: float | None = None) -> bool:
        """Wait until the job is no longer pending human approval."""
        if self.state is not JobState.PENDING_APPROVAL:
            return True
        try:
            async with asyncio.timeout(timeout_s):
                await self._decided.wait()
        except TimeoutError:
            return False
        return True

    def cancellation(self, message: str, *, code: str = "cancelled") -> dict[str, Any]:
        """The error a cancelled job ends with.

        ``message`` says what cancelled it.  ``code`` is ``"cancelled"``, or
        ``"stopped"`` for a job whose process was stopped from elsewhere - by
        a stop command of the same capability, by the stop key on the
        instrument (see :class:`~labmux.errors.CommandStoppedError`).  If a
        command was interrupted while it ran, the error also says what became
        of the instrument (``details.device_stop``) - loudly when the device
        did not confirm its safe state: "cancelled" must never read as "safe"
        when it is not.
        """
        error: dict[str, Any] = {"code": code, "message": message, "retryable": False}
        stop = self.device_stop
        if stop is None:
            return error
        error["details"] = {"device_stop": stop}
        if stop["outcome"] != "stopped":
            error["message"] = f"{message}; {stop['device_id']} DID NOT CONFIRM A SAFE STATE"
            error["hint"] = (
                "The command was interrupted, but the instrument did not confirm that it stopped "
                "and may still be running. A person must check it now; use emergency_stop or the "
                "instrument's own stop or power switch if in doubt."
            )
        return error

    def snapshot(self) -> dict[str, Any]:
        """JSON-compatible view of the job, as returned to callers.

        ``elapsed_s`` is how long the job has run, from the moment it started
        (absent until then); ``waiting_s``, in its place before that, how long
        it has waited - for a person's approval, for its device.  Both are
        real seconds (``Toolset`` gives them in lab time, in a simulated lab
        that runs faster).

        Nothing in it is live state: parameters, result, error and the step
        records are deep copies.  What a caller or an event listener does
        with a snapshot stays with it, and a snapshot taken now still says
        what was true now when it is read later.
        """
        out: dict[str, Any] = {
            "job_id": self.id,
            "kind": self.kind,
            "status": self.state.value,
            "finished": self.finished,
        }
        if self.title:
            out["title"] = self.title
        if self.device_id:
            out["device_id"] = self.device_id
        if self.command:
            out["command"] = self.command
            out["params"] = copy.deepcopy(self.params)
        out["risk"] = self.risk
        if self.progress is not None:
            out["progress"] = round(self.progress, 4)
        if self.message:
            out["message"] = self.message
        if self.state is JobState.SUCCEEDED:
            out["result"] = copy.deepcopy(self.result)
        if self.error is not None:
            out["error"] = copy.deepcopy(self.error)
            # After a failure the first question is whether anything happened.
            out["started"] = self.started_at is not None
        if self.approval_id and self.state is JobState.PENDING_APPROVAL:
            out["approval_id"] = self.approval_id
        if self.steps:
            out["steps"] = copy.deepcopy(self.steps)
        if not self.finished:
            out["cancellable"] = self.cancellable
        # One meaning per key: how long it has run (or ran) once it started; before
        # that, how long it has waited - for a person, for its device.
        end = self.finished_at or time.time()
        if self.started_at is not None:
            out["elapsed_s"] = round(end - self.started_at, 3)
        else:
            out["waiting_s"] = round(end - self.created_at, 3)
        return out


def cancel_message(exc: BaseException) -> str:
    """The reason a ``CancelledError`` carries (``task.cancel(msg)``), or ``""``.

    The lab cancels a job with the reason as the message, so that the reason
    survives wherever the bookkeeping of reasons does not reach.
    """
    if isinstance(exc, asyncio.CancelledError) and exc.args and isinstance(exc.args[0], str):
        return exc.args[0]
    return ""


#: The job :func:`report_progress` reports to, its event bus, and the share of
#: the job's progress that the code running now covers: ``(job, bus, base, span)``.
_current_job: contextvars.ContextVar[tuple[Job, EventBus, float, float] | None] = contextvars.ContextVar(
    "labmux_current_job", default=None
)


def report_progress(fraction: float | None = None, message: str | None = None) -> None:
    """Report progress from inside a long-running command.

    Drivers call this freely; outside a job it does nothing::

        async def spin(self, speed_xg, duration_s):
            ...
            report_progress(elapsed / duration_s, f"{remaining:.0f} s remaining")

    Inside step ``n`` of a protocol of ``N`` steps, ``fraction`` is the
    progress of the step: the protocol's job shows ``(n - 1 + fraction) / N``,
    and its progress never runs backwards.
    """
    current = _current_job.get()
    if current is None:
        return
    job, events, base, span = current
    if fraction is not None:
        share = min(1.0, max(0.0, float(fraction)))
        if span >= 1.0 and base == 0.0:
            job.progress = share
        else:  # a part of the job: mapped onto it, and never backwards
            job.progress = max(job.progress or 0.0, min(1.0, base + share * span))
    if message is not None:
        job.message = message
    events.publish("job.progress", {"job_id": job.id, "progress": job.progress, "message": job.message})


async def run_for(
    duration_s: float,
    *,
    then: Callable[[], Awaitable[Any]] | None = None,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    what: str = "",
    tick_s: float = 1.0,
) -> float:
    """Let a timed operation run for ``duration_s``, then end it.

    The usual shape of a timed command in a driver::

        async def start_shaking(self, speed_rpm, duration_s=None):
            await self.transport.ask(f"SHAKE {speed_rpm:.0f}")
            if duration_s is not None:
                await run_for(duration_s, then=self.stop_shaking, what="shaking")

    Progress is reported while it waits.  ``then`` runs when the time is up
    *and* when the wait is cut short - the job is cancelled, the lab stops -
    so an interrupted command never leaves the instrument running.  When the
    job is cancelled or its device is stopped, the lab calls the device's
    ``stop()`` as well, after ``then``: whatever ``then`` and ``stop()`` do
    must be safe to do twice.  (When the capability's own stop command ended
    the job, the lab does not call ``stop()``: that stop command was the
    stop.)  Returns the seconds waited.

    :param sleep: the clock to wait on; simulated devices pass their own.
    :param what: a word for the progress message ("shaking", "spinning").
    """
    tick = max(tick_s, duration_s / 200)
    prefix = f"{what}: " if what else ""
    done = 0.0
    try:
        while done < duration_s:
            step = min(tick, duration_s - done)
            await sleep(step)
            done += step
            report_progress(done / duration_s, f"{prefix}{max(0.0, duration_s - done):.0f} s remaining")
    finally:
        if then is not None:
            # Shielded: a second cancellation must not interrupt the stop itself.
            await asyncio.shield(asyncio.ensure_future(then()))
    return done


class JobManager:
    """Registry of unfinished and recently finished jobs.

    The two are kept apart.  Finished jobs live in a store of their own that
    holds the newest ``history`` of them, so that however many jobs are
    waiting or running, the record of one that just ended can still be
    fetched.  Unfinished jobs are all kept - one that is running must never
    be forgotten; how many a session may have at a time is the lab's business
    (``SafetyPolicy.max_active_jobs_per_session``).
    """

    def __init__(self, events: EventBus, *, history: int = 500) -> None:
        self._events = events
        #: Unfinished jobs, in the order they were created.
        self._active: dict[str, Job] = {}
        #: Finished jobs, in the order they finished; at most ``history``.
        self._finished: OrderedDict[str, Job] = OrderedDict()
        self._history = history

    def create(self, **fields: Any) -> Job:
        job = Job(id=f"job-{uuid.uuid4().hex[:8]}", **fields)
        self._file(job)
        self._events.publish("job.created", job.snapshot())
        return job

    def _file(self, job: Job) -> None:
        """Keep ``job`` in the store its state belongs to."""
        if not job.finished:
            self._active[job.id] = job
            return
        self._active.pop(job.id, None)
        self._finished[job.id] = job
        self._finished.move_to_end(job.id)
        while len(self._finished) > self._history:
            self._finished.popitem(last=False)

    def get(self, job_id: str) -> Job:
        job = self._active.get(job_id) or self._finished.get(job_id)
        if job is None:
            raise JobNotFoundError(
                f"no job with id {job_id!r}",
                hint="Job ids look like 'job-1a2b3c4d'. Old finished jobs are evicted from "
                "history; the audit log keeps their record.",
            )
        return job

    def active(self) -> list[Job]:
        """Every unfinished job, oldest first."""
        return list(self._active.values())

    def recent(self, limit: int = 20) -> list[Job]:
        """The ``limit`` newest jobs, finished or not, in the order they were created."""
        jobs = sorted([*self._finished.values(), *self._active.values()], key=lambda job: job.created_at)
        return jobs[-limit:]

    def transition(self, job: Job, state: JobState, *, message: str | None = None) -> None:
        """Move a job to ``state`` and tell everyone who is waiting or watching.

        A job that has finished stays finished: moving it anywhere else - to
        another final state included - raises :class:`LabmuxError`.  What was
        reported as its outcome is never overwritten silently.
        """
        if job.state.finished:
            raise LabmuxError(
                f"{job.id} has already ended ({job.state.value}); it cannot become {state.value}",
                hint="This is a defect in labmux or in code that drives its jobs: an outcome that "
                "was reported is final.",
            )
        was_pending = job.state is JobState.PENDING_APPROVAL
        job.state = state
        if message is not None:
            job.message = message
        if state is JobState.RUNNING and job.started_at is None:
            job.started_at = time.time()
        if was_pending and state is not JobState.PENDING_APPROVAL:
            job._decided.set()
        if state.finished:
            job.finished_at = time.time()
            job._decided.set()
            job._done.set()
            self._file(job)
        self._events.publish("job.updated", job.snapshot())

    def bind(
        self, job: Job, *, base: float = 0.0, span: float = 1.0
    ) -> contextvars.Token[tuple[Job, EventBus, float, float] | None]:
        """Make ``job`` the target of :func:`report_progress` in the current context.

        ``base`` and ``span``: the part of the job's progress the code that
        runs now covers (step ``n`` of ``N``: ``(n - 1) / N`` and ``1 / N``).
        """
        return _current_job.set((job, self._events, base, span))

    @staticmethod
    def unbind(token: contextvars.Token[tuple[Job, EventBus, float, float] | None]) -> None:
        _current_job.reset(token)
