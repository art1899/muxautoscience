"""The Lab: the one place where requests meet hardware.

A command - from a Python script, the chat agent, the MCP server or the web
console - goes through :meth:`Lab.submit` (:meth:`Lab.execute` submits and
waits), which runs the same sequence every time:

1. resolve the device and the command (unknown names are rejected with suggestions);
2. validate the parameters against the command's effective schema (limits included);
3. work out the effective risk for these parameters;
4. run the safety rules (emergency stop, deny list, rate limit, interlocks, risk);
5. check that the device is connected and its own interlocks are satisfied;
6. obtain a human's approval when the rules ask for one;
7. take the device (one action at a time per device), check once more
   whatever depends on the lab's state at that moment - a request may have
   waited its turn while the state it was admitted in went away - and run the
   command as a job;
8. record every step of the above in the audit log.

The other paths to an instrument do not go through :meth:`Lab.submit`:

* a protocol (:meth:`Lab.run_protocol`, implemented in :mod:`labmux.protocol`)
  is validated as a whole - steps 1 to 4 for every command step, leaving
  what depends on the lab's state at the moment for when the step runs -
  and approved once, then runs as one job: ``protocol._run_step`` puts each
  command step through :meth:`Lab._admit` (steps 4 and 5, against the lab's
  state when the step's turn comes), through the repeat and cool-down checks
  of the session's history that a single command meets in its safety rules
  (``protocol._history_check``) and through :meth:`Lab._perform` (step 7),
  the same code a submitted command runs through;
* reading properties - :meth:`Lab.read`, and a protocol's ``read`` steps -
  needs no approval and passes no safety rule: a reading acts on nothing.  A
  protocol's ``wait_until`` reads its property from the device directly;
* the stops - :meth:`Lab.stop_device` and :meth:`Lab.emergency_stop` - are
  never held back by anything: no rule, no approval, no busy device.

Nothing above this layer can skip a step, and nothing below it needs to know
that a model is involved.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import copy
import dataclasses
import difflib
import logging
import os
import shutil
import time
import weakref
from collections import OrderedDict, deque
from collections.abc import Collection, Coroutine, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import Any

from labmux.audit import AuditLog
from labmux.capability import class_interface
from labmux.context import CallContext
from labmux.device import Device
from labmux.errors import (
    ApprovalDeniedError,
    ApprovalTimeoutError,
    ApprovalUnavailableError,
    AuditError,
    CommandStoppedError,
    CommandTimeoutError,
    CommunicationError,
    ConfigurationError,
    DeviceBusyError,
    DeviceNotConnectedError,
    DriverError,
    EmergencyStopActiveError,
    LabmuxError,
    NotCancellableError,
    OutcomeUnknownError,
    RateLimitedError,
    SafetyViolationError,
    ShuttingDownError,
    UnknownDeviceError,
    error_to_dict,
)
from labmux.events import EventBus
from labmux.history import RequestHistory, fingerprint
from labmux.jobs import Job, JobManager, JobState, cancel_message
from labmux.model import DeviceState, Escalation, Risk
from labmux.safety.approval import ApprovalBroker, ApprovalItem, ApprovalRequest, one_line, plain
from labmux.safety.estop import EmergencyStop
from labmux.safety.lock import ProcessLock, exposure
from labmux.safety.policy import SafetyPolicy
from labmux.safety.rules import (
    CommandRequest,
    Decision,
    SafetyPipeline,
    SafetyRule,
    Verdict,
    driver_maturity,
    emergency_stop_error,
)
from labmux.schema import value_excerpt

__all__ = ["Lab", "Preflight", "connect_effects_line"]

log = logging.getLogger(__name__)

_DEFAULT_CONTEXT = CallContext()
_APPROVAL_ERRORS = (ApprovalDeniedError, ApprovalTimeoutError, ApprovalUnavailableError)

#: Longest reason kept for a stop, in characters.
_MAX_REASON_CHARS = 500
#: How many unfinished jobs the lab's status lists in full; the rest are counted.
_STATUS_JOBS = 20
#: How many of the lab's warnings its status repeats.
_STATUS_WARNINGS = 20
#: How much longer than the approval time-out a caller waits for an approval
#: to be decided, in seconds: the broker ends every request by then.
_DECISION_MARGIN_S = 5.0
#: Longest connect time-out a device may be given (an hour: a liquid handler that initialises).
_MAX_CONNECT_TIMEOUT_S = 3600.0
#: How long a driver's ``approval_context`` hook is given, in seconds.
_CONTEXT_TIMEOUT_S = 2.0
#: At most this many lines of at most this many characters from it are shown.
_CONTEXT_LINES = 10
_CONTEXT_CHARS = 200
#: The status of a device that is not connected because the emergency stop is engaged.
_NOT_CONNECTED_LATCHED = "not connected: the emergency stop is engaged"
#: How a device out of service is connected again.  No front end of 0.1 reconnects a single device
#: (the console, the command line and the chat have no such step), so the texts that send a person to
#: reconnect one say what does it.
_RECONNECT_HOW = (
    "no front end reconnects a single device: restart labmux, which connects every device as it "
    "starts (a lab driven from Python: Lab.connect_device)"
)
_OUT_OF_SERVICE = f"The device is out of service until it is reconnected ({_RECONNECT_HOW})."
#: What a held-back device's line says when its driver declares nothing about connecting.
_NO_CONNECT_EFFECTS = "its driver declares no effect of connecting (it may still initialise the instrument)"
#: What the emergency stop reports when every device's ``stop()`` returned
#: normally.  That means the instruments accepted the stop - not that all of
#: them are at rest.
_ALL_ACCEPTED = (
    "Every device accepted the stop. Parts that were moving may still be coming to rest, and what was "
    "hot is still hot: read each device's properties (read_properties: speeds, temperatures, outputs) "
    "before anyone reaches in - a device's 'state' only says whether a labmux job holds it."
)


def _out_of_service(hint: str) -> str:
    """A driver's hint for a device the lab has just taken out of service, followed by how it comes back.

    Drivers and transports say "reconnect the device"; no front end of 0.1 has that step.
    """
    return f"{hint} {_OUT_OF_SERVICE}".strip() if _OUT_OF_SERVICE not in hint else hint


def connect_effects_line(device_id: str, effects: str | None) -> str:
    """One line for a confirmation that connects a device: ``"<id> - <what its driver declares>"``.

    ``effects`` is the driver's ``connect_effects`` (see :meth:`Lab.held_back_effects`); without one
    the line says that the driver declares nothing - which does not prove that connecting only reads.
    The three confirmations of a reset of the emergency stop (``labmux estop reset``, ``/reset`` in
    the chat, the console) use these words, so that they cannot disagree.
    """
    return f"{device_id} - {plain(effects, 300) if effects else _NO_CONNECT_EFFECTS}"


def _not_connected_after_reset(device_id: str) -> str:
    """How the lab's warning about a device the reset could not connect begins.

    :meth:`Lab.connect_device` withdraws the warning once the device is connected.
    """
    return f"Device {device_id} could not be connected after the emergency stop was reset: "


def _stop_reason(reason: object) -> str:
    """Whatever was given as the reason of a stop, as one bounded, printable line.

    Never raises.  A stop goes ahead whatever its caller put into this field:
    nothing at all, a number, a megabyte of text, an object that cannot be
    printed.
    """
    try:
        text = plain("" if reason is None else str(reason)[: 8 * _MAX_REASON_CHARS], _MAX_REASON_CHARS)
    except Exception:
        text = ""
    return text or "no reason given"


def _cancel_requests() -> int:
    """How many times the current task has been asked to cancel (``asyncio.Task.cancelling``).

    What a coroutine makes of being interrupted - pass the ``CancelledError``
    on, swallow it, turn it into an error of its own - is its own business.
    That its task was asked to give way remains on record here.
    """
    task = asyncio.current_task()
    return task.cancelling() if task is not None else 0


def _outcome_seen(task: asyncio.Future[Any]) -> None:
    """Done-callback for a task nobody waits for any more: keeps asyncio from reporting how it ended."""
    if not task.cancelled():
        task.exception()


@dataclass(frozen=True)
class _Halt:
    """What came of cancelling jobs and stopping devices (see ``Lab._halt``)."""

    #: ``{device id: {"outcome": "stopped" | "failed" | "not_connected", ...}}``;
    #: for a device that was stopped twice, the answer to the second stop.
    devices: dict[str, dict[str, Any]]
    #: Ids of the jobs that were cancelled.
    cancelled: list[str]
    #: Those of them whose tasks had not ended when the wait for them was over.
    still_running: list[str]
    #: Ids of the devices that were stopped a second time.
    stopped_again: list[str]


@dataclass(frozen=True)
class Preflight:
    """The outcome of checking a request without running it."""

    request: CommandRequest
    decision: Decision

    @property
    def needs_approval(self) -> bool:
        return self.decision.verdict is Verdict.CONFIRM

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "device_id": self.request.device.id,
            "command": self.request.spec.name,
            "params": copy.deepcopy(self.request.params),
            "risk": self.request.risk.label,
            "needs_approval": self.needs_approval,
            "reasons": list(self.decision.reasons),
        }
        if self.request.device.simulated:
            out["simulated"] = True
        return out


class Lab:
    """A set of devices behind one safety pipeline, one job table and one audit log.

    Use it as an async context manager::

        async with Lab.from_config("lab.yaml") as lab:
            job = await lab.execute("shaker_1", "start_shaking", {"speed_rpm": 300})

    :param name: shown to operators and to the model.
    :param description: free text about the lab, shown to the model.
    :param policy: the safety policy; defaults are conservative.
    :param audit: the audit log; in-memory if omitted.
    :param state_dir: where the emergency-stop latch is persisted.  Without it
        the latch does not survive a restart.  The lab locks this directory
        from :meth:`start` to :meth:`close`: one lab is operated by one
        process, and a second one on the same directory is refused.
    :param rules: extra safety rules, evaluated after the built-in ones.

    One lab, one event loop.  From :meth:`start` to :meth:`close` the lab
    belongs to the loop that started it: its device locks, job tasks and
    approval futures live there.  Code in another thread - a stop button, a
    GUI, a watchdog - uses :meth:`call_threadsafe`,
    :meth:`emergency_stop_threadsafe` and ``approvals.resolve_threadsafe``;
    the lab's coroutines refuse to be entered from elsewhere (the two stops
    excepted, which are handed to the lab's loop and carried out there).
    """

    def __init__(
        self,
        name: str = "lab",
        *,
        description: str = "",
        policy: SafetyPolicy | None = None,
        audit: AuditLog | None = None,
        state_dir: str | os.PathLike[str] | None = None,
        rules: Sequence[SafetyRule] | None = None,
    ) -> None:
        self.name = name
        self.description = description
        self.policy = policy or SafetyPolicy()
        self.events = EventBus()
        self.audit = audit or AuditLog(None)
        #: Directory for state that must survive a restart, if the lab has one.
        self.state_dir: Path | None = Path(state_dir) if state_dir else None
        self.estop = EmergencyStop(self.state_dir / "estop.json" if self.state_dir else None)
        #: Held from start() to close(), so that no second process operates this lab.
        self._state_lock = ProcessLock(self.state_dir / "lab.lock") if self.state_dir else None
        self.jobs = JobManager(self.events)
        client_cap = self.policy.client_approval_max_risk
        self.approvals = ApprovalBroker(
            self.events,
            timeout_s=self.policy.approval_timeout_s,
            client_max_risk=client_cap.label if client_cap is not None else None,
            record=lambda event, **fields: self.record(event, **fields),
        )
        #: Recent requests: idempotency keys, duplicate detection, denial cool-down.
        self.history = RequestHistory(request_id_ttl_s=self.policy.request_id_ttl_s)
        #: Per session, when its most recent refusals happened (``max_refusals_per_minute``).
        self._refusals: OrderedDict[str, deque[float]] = OrderedDict()
        #: When the free space of the state directory's volume was last asked, and the answer
        #: in bytes (``None``: it could not be found out); see :meth:`_low_on_space`.
        self._free_space: tuple[float, int | None] | None = None
        #: Refusals already counted and recorded, so that no layer counts one twice.
        self._recorded: weakref.WeakSet[LabmuxError] = weakref.WeakSet()
        self.safety = SafetyPipeline.default(self.policy, list(rules or []))
        #: Non-fatal problems found while assembling the lab; shown to operators.
        #: Also what goes wrong later and must not stop the lab: an audit record
        #: of an outcome that could not be written, audit anchors that cannot be
        #: written ("audit anchors cannot be written to ...: ...").
        self.warnings: list[str] = []
        self.audit.on_anchor_problem = self._warn
        anchors = self.audit.anchor_path
        if self.audit.path is not None and anchors is not None and self.audit.head["seq"]:
            # A log with records always has anchors (the first record is anchored at once):
            # whoever cut records off the end of the log may have deleted them too - or emptied
            # the file, which says no more than a deleted one.
            try:
                lost = "" if anchors.stat().st_size else f"its anchor file {anchors} is empty"
            except OSError:
                lost = f"no anchor file at {anchors}"
            if lost:
                self._warn(
                    f"The audit log {self.audit.path} has {self.audit.head['seq']} record(s) but {lost}: "
                    "records removed from the end of the log would not be noticed. If it was deleted or "
                    "emptied, find out why; from now on the lab writes a new one."
                )
        self._restore_latch()
        #: The speed-up asked for (see :attr:`time_scale`).
        self._time_scale: float = 1.0
        self._devices: dict[str, Device] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        #: Devices with a connect time-out of their own (``add_device(connect_timeout_s=...)``).
        self._connect_timeouts: dict[str, float] = {}
        #: Devices that start() did not connect because the emergency stop was
        #: engaged; reset_emergency_stop() connects them.
        self._held_back: set[str] = set()
        #: The stop that is engaged now was engaged when the lab started, and this process has
        #: carried out no stop since (see status()).  Cleared by the reset and by an emergency stop.
        self._engaged_at_start = False
        #: The connection of those devices after a reset, while it is under way:
        #: close() waits for it before it disconnects anything.
        self._connecting_held_back: asyncio.Task[dict[str, dict[str, Any] | None]] | None = None
        self._running: dict[str, Job] = {}
        self._cancel_reasons: dict[str, str] = {}
        #: Jobs being interrupted by a stop: these do not get to finish a step
        #: that would otherwise be allowed to run to its end.
        self._forced: set[str] = set()
        #: Jobs that nothing but the shutdown of the lab has cancelled.  Closing
        #: is not a stop: their devices are left as they are (see ``close``).
        #: A job that somebody cancels or stops is taken out of this set.
        self._let_go: set[str] = set()
        #: Stop sequences under way, each with the ids of the devices it stops.
        #: They run in tasks of the lab's own, so that a caller who goes away
        #: cannot take the stop with it.
        self._stop_tasks: dict[asyncio.Task[dict[str, Any]], frozenset[str]] = {}
        #: Per device, the commands that act and are running on it now, by job
        #: id: a stop command ends those of its own capability (see
        #: ``_end_what_was_stopped``).
        self._in_progress: dict[str, dict[str, tuple[Job, CommandRequest]]] = {}
        #: Jobs being ended because a stop command stopped what they were
        #: running, with the reason.  The stop command was the stop: their
        #: devices are not stopped once more on their way out.
        self._stopped_by: dict[str, str] = {}
        #: Set while close() is under way: no new request is accepted.
        self._closing = False
        #: Jobs that close() gave up waiting for; their tasks may still end later.
        self._abandoned: set[str] = set()
        #: The event loop the lab runs in, from start() to close(): one lab, one loop.
        self._loop: asyncio.AbstractEventLoop | None = None
        #: The start under way, if one is: a second start() waits for it.
        self._starting: asyncio.Future[dict[str, dict[str, Any] | None] | None] | None = None
        self._started = False

    # ------------------------------------------------------------------
    # construction

    @classmethod
    def from_config(
        cls,
        source: str | os.PathLike[str] | Mapping[str, Any],
        *,
        simulate: bool = False,
    ) -> Lab:
        """Build a lab from a YAML file or an already-parsed mapping.

        With ``simulate=True`` every device is replaced by a simulated twin and
        no hardware is touched.
        """
        from labmux.config import build_lab

        return build_lab(source, simulate=simulate)

    def add_device(
        self,
        device: Device,
        *,
        limits: Mapping[str, Mapping[str, Mapping[str, Any]]] | None = None,
        risks: Mapping[str, Risk | str] | None = None,
        escalations: Mapping[str, Sequence[Escalation]] | None = None,
        enable: Sequence[str] = (),
        connect_timeout_s: float | None = None,
    ) -> Device:
        """Register a device, optionally tightening its interface for this site.

        :param enable: opt-in commands to switch on for this device (raw
            passthrough and the like); everything else about the arguments
            can only make the device more restricted.
        :param connect_timeout_s: how long connecting this device may take, at
            :meth:`start` and on :meth:`connect_device`, in place of the lab's
            ``safety.connect_timeout_s`` (more than 0, at most 3600 s): for an
            instrument that initialises itself on connect.

        The device's :attr:`~labmux.device.Device.stop_timeout_s` is set to the
        lab's ``safety.stop_timeout_s``.
        """
        if device.id in self._devices:
            raise ConfigurationError(f"duplicate device id {device.id!r}")
        if connect_timeout_s is not None and (
            isinstance(connect_timeout_s, bool)
            or not isinstance(connect_timeout_s, (int, float))
            or not 0 < connect_timeout_s <= _MAX_CONNECT_TIMEOUT_S
        ):
            raise ConfigurationError(
                f"device {device.id!r}: connect_timeout_s must be a number of seconds above 0 and at most "
                f"{_MAX_CONNECT_TIMEOUT_S:g}, not {connect_timeout_s!r}"
            )
        device.enable_commands(enable, source="lab configuration")
        self.warnings += device.apply_overrides(
            limits=limits, risks=risks, escalations=escalations, source="lab configuration"
        )
        device.stop_timeout_s = self.policy.stop_timeout_s
        self._devices[device.id] = device
        self._locks[device.id] = asyncio.Lock()
        if connect_timeout_s is not None:
            self._connect_timeouts[device.id] = float(connect_timeout_s)
        return device

    def connect_timeout_s(self, device_id: str) -> float:
        """How long connecting ``device_id`` may take (its own limit, else the lab's)."""
        return self._connect_timeouts.get(device_id, self.policy.connect_timeout_s)

    @property
    def devices(self) -> Mapping[str, Device]:
        return MappingProxyType(self._devices)

    @property
    def simulated(self) -> bool:
        """``True`` when every device is simulated: nothing here can touch hardware."""
        return bool(self._devices) and all(d.simulated for d in self._devices.values())

    @property
    def time_scale(self) -> float:
        """How much faster than real time waits run.

        A fully simulated lab may be sped up for rehearsals; set this to the
        speed-up wanted.  Whatever was set, it reads 1 as long as one device
        of the lab is not simulated (``Device.simulated``, which labmux sets
        from how it built the device): real hardware keeps real time.
        """
        return self._time_scale if self.simulated else 1.0

    @time_scale.setter
    def time_scale(self, value: float) -> None:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < float("inf"):
            raise ConfigurationError(f"time_scale must be a positive number, not {value!r}")
        self._time_scale = float(value)

    async def sleep(self, seconds: float) -> None:
        """Wait ``seconds`` of lab time (shorter in a sped-up simulated lab)."""
        await asyncio.sleep(max(0.0, seconds) / self.time_scale)

    def device(self, device_id: str) -> Device:
        try:
            return self._devices[device_id]
        except KeyError:
            known = sorted(self._devices)
            close = difflib.get_close_matches(str(device_id), known, n=3, cutoff=0.5)
            hint = (
                f"did you mean {' or '.join(repr(c) for c in close)}?"
                if close
                else f"devices in this lab: {', '.join(known) or '(none)'}"
            )
            raise UnknownDeviceError(f"no device with id {value_excerpt(device_id)}", hint=hint) from None

    # ------------------------------------------------------------------
    # lifecycle

    async def start(self) -> dict[str, dict[str, Any] | None]:
        """Connect every device.  Returns ``{device id: error or None}``.

        A device that fails to connect does not stop the lab from starting: it
        is left in the ``error`` state and its commands are refused until an
        operator fixes and reconnects it.

        Unless the emergency stop is engaged - restored from the lab's state
        directory, or engaged before the start.  Then no device is connected:
        connecting initialises an instrument, and for some that acts (a robot
        that homes its axes, a pump that is sent its settings).  Every device
        stays ``disconnected``; its error here, and the ``connection`` entry
        of :meth:`status`, :meth:`describe` and :meth:`describe_device`, say
        why: "not connected: the emergency stop is engaged".  An operator's
        :meth:`reset_emergency_stop` connects them; until then
        :meth:`connect_device` is refused, and reads and stop commands answer
        as for any device that is not connected.

        A lab with a state directory first takes the lock on it and keeps it
        until :meth:`close`.  If another process holds it - the lab is
        already being operated - :class:`ConfigurationError` is raised and
        nothing is connected.  A start that is cancelled while the devices
        connect disconnects them again - waiting for that at most
        ``stop_timeout_s`` - and gives the lock back.

        A second call while a start is under way waits for it and returns
        its outcome; once the lab is started, a call returns at once.

        One lab, one event loop: the loop that starts the lab is the one its
        public coroutines must be called in until :meth:`close`.  Code in
        another thread uses :meth:`call_threadsafe`,
        :meth:`emergency_stop_threadsafe` and
        ``approvals.resolve_threadsafe``; a coroutine of the lab entered from
        another loop or thread raises :class:`LabmuxError` - except the two
        stops, which are handed to the lab's loop and carried out there.
        """
        self._require_loop("Lab.start()")
        if self._starting is not None and not self._starting.done():
            outcome = await asyncio.shield(self._starting)
            if outcome is None:
                raise LabmuxError(
                    "the start of the lab that was under way did not complete",
                    hint="Start the lab again; see the log for why the first attempt ended.",
                )
            return dict(outcome)
        if self._started:
            return {d.id: self._connect_outcome(d) for d in self._devices.values()}
        self._loop = asyncio.get_running_loop()
        self.approvals.bind_loop(self._loop)
        self._starting = self._loop.create_future()
        try:
            outcome = await self._start()
        except BaseException:
            if not self._starting.done():
                self._starting.set_result(None)
            if not self._started:
                self._loop = None
                self.approvals.bind_loop(None)
            raise
        if not self._starting.done():
            self._starting.set_result(outcome)
        return outcome

    async def _start(self) -> dict[str, dict[str, Any] | None]:
        # Before anything is touched: no other process operates this lab.
        self._take_state_dir()
        self._started = True
        # A lab put together in code has not been through build_lab's checks:
        # what its policy does not do is at least said (see review()).
        for problem in self.review():
            self._warn(problem)
        floor = self._space_floor()
        free = self._free_bytes() if floor else None
        if free is not None and free < 4 * floor:
            self._warn(
                f"Only {_mb(free)} MB are free on the volume of the state directory {self.state_dir}. "
                f"Below {_mb(floor)} MB (safety.min_free_state_mb) every request that is not a stop is "
                "refused, so that stops can still be saved and recorded: free space there, or move "
                "state_dir to a larger volume."
            )
        # No instrument is initialised while the emergency stop is engaged (the latch as
        # _take_state_dir has just established it); reset_emergency_stop connects them.
        self._held_back = set(self._devices) if self.estop.engaged else set()
        self._engaged_at_start = self.estop.engaged
        connecting = [d for d in self._devices.values() if d.id not in self._held_back]
        try:
            await asyncio.gather(*(self._connect_one(d) for d in connecting))
        except BaseException:
            # Given up half-way (cancelled, interrupted).  Nobody closes a lab whose start did
            # not return, so nothing may stay connected and the state directory is freed.
            self._started = False
            try:  # bounded: a driver whose on_disconnect hangs must not hang the start
                async with asyncio.timeout(self.policy.stop_timeout_s):
                    await asyncio.gather(*(d.disconnect() for d in self._devices.values()))
            except TimeoutError:
                log.error(
                    "devices did not disconnect within %g s after the start was given up",
                    self.policy.stop_timeout_s,
                )
            finally:  # also if this wait is interrupted in its turn
                self._release_state_dir()
            raise
        outcome = {d.id: self._connect_outcome(d) for d in self._devices.values()}
        self.record(
            "lab.started",
            lab=self.name,
            devices={
                d.id: {
                    "driver": d.driver_name,
                    "state": d.state.value,
                    "simulated": d.simulated,
                    "identity": d.identity or None,
                    "opt_in_enabled": sorted(n for n, c in d.commands.items() if c.opt_in) or None,
                }
                for d in self._devices.values()
            },
            estop=self.estop.to_dict(),
        )
        self.events.publish("lab.started", {"lab": self.name, "failed": [k for k, v in outcome.items() if v]})
        return outcome

    async def _connect_one(self, device: Device) -> None:
        """Connect one device the way :meth:`start` does.

        Bounded by the device's connect time-out; a device that fails or runs
        out of time is left in the ``error`` state, with the reason in its
        ``last_error``.  Raises nothing of the driver's.
        """
        limit = self.connect_timeout_s(device.id)
        try:
            async with asyncio.timeout(limit):
                await device.connect()
        except TimeoutError:
            device.state = DeviceState.ERROR
            device.last_error = CommandTimeoutError(
                f"device {device.id!r} did not connect within {limit:g} s"
            ).to_dict()
        except LabmuxError as exc:
            device.last_error = exc.to_dict()

    def _connect_outcome(self, device: Device) -> dict[str, Any] | None:
        """What :meth:`start` reports for ``device``: why it is not connected, or ``None``."""
        held_back = self._held_back_error(device)
        return held_back.to_dict() if held_back is not None else device.last_error

    def _held_back_error(self, device: Device) -> DeviceNotConnectedError | None:
        """The answer for a device that :meth:`start` left out because of the emergency stop; else ``None``.

        Not retryable: nothing can be read from the device or sent to it until
        a person has reset the stop, however often it is asked.
        """
        if (
            device.id not in self._held_back
            or not self.estop.engaged
            or device.state is not DeviceState.DISCONNECTED
        ):
            return None
        return _LatchedNotConnectedError(
            f"device {device.id!r} is {_NOT_CONNECTED_LATCHED}",
            hint="The lab started while the emergency stop was engaged, so labmux has not connected "
            "it: connecting initialises an instrument, and that can make it move. Nothing can be read "
            "from it or sent to it until an operator resets the emergency stop, which connects it; "
            "asking again before that does not help. Tell the user.",
        )

    @property
    def held_back(self) -> list[str]:
        """Ids of the devices that are not connected because the lab started with the emergency stop engaged."""
        return sorted(d.id for d in self._devices.values() if self._held_back_error(d) is not None)

    def held_back_effects(self) -> dict[str, str | None]:
        """What the reset of the emergency stop will do, device by device.

        ``{device id: its driver's connect_effects, or None}`` for the devices
        of :attr:`held_back` - exactly the ones a reset connects.  Connecting
        can initialise or move an instrument (a robot that homes its axes, a
        pump that is sent its program); ``None`` means that the driver
        declares nothing, not that connecting only reads.  The front ends show
        it before a person confirms a reset (:func:`connect_effects_line`);
        :meth:`status` carries it under ``emergency_stop.held_back``.
        """
        return {
            device_id: (type(self._devices[device_id]).connect_effects.strip() or None)
            for device_id in self.held_back
        }

    async def connect_device(self, device_id: str, *, operator: str) -> None:
        """Reconnect one device.  An operator action.

        Refused with :class:`EmergencyStopActiveError` while the emergency
        stop is engaged - connecting initialises the instrument, and that can
        make it move (see :meth:`start`); with :class:`DeviceBusyError` while
        a job is running on the device or a stop of it is under way -
        reconnecting re-initialises the instrument, which must not happen in
        the middle of a command or of its stop.  Bounded by the device's
        connect time-out like the connection at :meth:`start`
        (:meth:`connect_timeout_s`).
        """
        self._require_loop("Lab.connect_device()")
        self._refuse_while_closing(f"reconnecting {device_id!r}")
        device = self.device(device_id)
        if self.estop.engaged:
            raise EmergencyStopActiveError(
                f"device {device_id!r} is not connected while the emergency stop is engaged: "
                "connecting initialises the instrument, and that can make it move",
                hint="An operator resets the emergency stop first, after checking the lab. The reset "
                "connects the devices that were not connected because of it; reconnect the others "
                "after it.",
                details=self.estop.to_dict(),
            )
        self._held_back.discard(device.id)
        if self._being_stopped(device):
            raise DeviceBusyError(
                f"device {device_id!r} is being stopped; it is not reconnected under its stop",
                hint="Wait until the stop has been carried out (a few seconds at most), then reconnect it.",
            )
        holder = self._running.get(device.id)
        acting = self._in_progress.get(device.id)
        if holder is not None or acting:
            busy = holder or next(job for job, _ in acting.values())  # type: ignore[union-attr]
            raise DeviceBusyError(
                f"device {device_id!r} is busy with {busy.id}; it is not reconnected under a running job",
                hint="Wait for the job to end, or stop the device (stop_device), then reconnect it.",
                details={"job_id": busy.id},
            )
        self.record("device.reconnect", device=device_id, actor=operator)
        if device.state is not DeviceState.DISCONNECTED:
            await device.disconnect()
        limit = self.connect_timeout_s(device.id)
        try:
            async with asyncio.timeout(limit):
                await device.connect()
        except TimeoutError:
            await device.disconnect()
            device.state = DeviceState.ERROR
            error = CommandTimeoutError(
                f"device {device.id!r} did not connect within {limit:g} s",
                hint="Check power and cabling, then call Lab.connect_device again (or restart labmux, "
                "which connects every device as it starts).",
            )
            device.last_error = error.to_dict()
            raise error from None
        finally:
            self.events.publish("device.state", {"device_id": device_id, "state": device.state.value})
        # Connected now: a warning that the reset of the emergency stop could not connect it is over.
        stale = _not_connected_after_reset(device.id)
        self.warnings[:] = [w for w in self.warnings if not w.startswith(stale)]

    async def close(self, *, timeout_s: float | None = None) -> None:
        """Cancel the unfinished jobs and disconnect every device.

        Closing must end.  From the moment it begins, new requests are refused
        (:class:`ShuttingDownError`); stop commands, :meth:`stop_device` and
        :meth:`emergency_stop` stay possible until the devices are
        disconnected.  The cancelled jobs are waited for at most ``timeout_s``
        (default: twice ``stop_timeout_s`` - time to give way, and time for a
        device stop that somebody asked for meanwhile).  A job that has not
        ended by then - a handler that swallows its cancellation, a step that
        cannot be interrupted - is abandoned: it is logged, closed as
        cancelled with a record that says it did not give way, and the
        devices are disconnected all the same.

        Devices are *not* stopped: closing the software must not switch off
        an incubator.  That includes a device whose command the shutdown
        interrupts - the one case in which a command that is cut short does
        not end with the driver's ``stop()``.  The instrument is left as it
        is, and whatever it does by itself it goes on doing.  To leave
        everything at rest, call :meth:`emergency_stop` before closing.

        What somebody asked for is seen through all the same: a stop that is
        still being carried out is waited for - nothing is disconnected under
        it - and a job that anything but the shutdown cancelled or stopped,
        before it or during it, ends the way such jobs end: with the stop of
        its device.

        Last of all the lock on the state directory is given back: another
        process may then operate the lab.
        """
        self._require_loop("Lab.close()")
        self._closing = True
        try:
            limit = 2 * self.policy.stop_timeout_s if timeout_s is None else max(0.0, float(timeout_s))
            await self._stops_finished()
            active = [job for job in self.jobs.active() if job._task and not job._task.done()]
            for job in active:
                assert job._task is not None
                if job.id not in self._cancel_reasons:  # else it is on its way out already
                    self._cancel_reasons[job.id] = "the lab is shutting down"
                    self._let_go.add(job.id)
                job._task.cancel(self._cancel_reasons[job.id])
            tasks = [job._task for job in active if job._task is not None]
            if tasks:
                await asyncio.wait(tasks, timeout=limit)
            abandoned = [job for job in active if job._task is not None and not job._task.done()]
            for job in abandoned:
                self._abandon(job, limit)
            await self._stops_finished()  # one may have been asked for in the meantime
            connecting = self._connecting_held_back
            if connecting is not None:
                # A reset is connecting devices: nothing is disconnected under a connect, and
                # none stays connected after the lab has closed.  Each is bounded by its time-out.
                await asyncio.wait([connecting])
            await asyncio.gather(*(d.disconnect() for d in self._devices.values()))
            if self._started:
                self.record(
                    "lab.stopped",
                    lab=self.name,
                    cancelled_jobs=[j.id for j in active],
                    abandoned_jobs=[j.id for j in abandoned] or None,
                )
            self._started = False
            self._held_back.clear()
            self._publish_safely("lab.stopped", {"lab": self.name})
            self.events.close()  # every subscription ends here
            self.audit.close()
            self._release_state_dir()
            self._loop = None
            self.approvals.bind_loop(None)
        finally:
            self._closing = False

    def _abandon(self, job: Job, waited_s: float) -> None:
        """Give up on a job that did not end when the lab closed; close it as cancelled."""
        log.warning(
            "closing the lab: %s did not give way within %g s and is abandoned; its device is "
            "disconnected under it",
            job.id,
            waited_s,
        )
        self._abandoned.add(job.id)
        reason = self._cancel_reasons.get(job.id) or "the lab is shutting down"
        message = (
            f"{reason}; the job did not give way within {waited_s:g} s and was abandoned when the lab closed"
        )
        job.error = job.cancellation(message)
        job.error.setdefault(
            "hint",
            "The command may still have been acting on the instrument when labmux let go of it. A "
            "person must check the device.",
        )
        for step in job.steps:
            if step["status"] in ("pending", "running"):
                step["status"] = "not_run" if step["status"] == "pending" else "cancelled"
        self.jobs.transition(job, JobState.CANCELLED, message=message)
        self.record(f"{job.kind}.cancelled", job=job.id, reason=message, abandoned=True)

    def _require_loop(self, what: str) -> None:
        """One lab, one event loop: refuse a call from any other loop or thread."""
        loop = self._loop
        if loop is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not loop:
            raise LabmuxError(
                f"{what} was called from another thread or event loop than the one this lab runs in",
                hint="One lab, one event loop. From another thread use lab.call_threadsafe(coroutine), "
                "lab.approvals.resolve_threadsafe(...) or lab.emergency_stop_threadsafe(reason, actor=...).",
            )

    def _foreign_loop(self) -> bool:
        """Whether the caller runs in another loop or thread than the lab (which is started)."""
        if self._loop is None:
            return False
        try:
            return asyncio.get_running_loop() is not self._loop
        except RuntimeError:
            return True

    def call_threadsafe(self, coro: Coroutine[Any, Any, Any]) -> concurrent.futures.Future[Any]:
        """Run ``coro`` - a coroutine of this lab - on the lab's event loop, from another thread.

        Returns a :class:`concurrent.futures.Future` with its outcome.  Do not
        wait for it on the lab's own loop thread: that would wait for ever.
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            coro.close()
            raise LabmuxError(
                "the lab is not running, so nothing can be handed to its event loop",
                hint="Start the lab first (in the thread that runs its event loop).",
            )
        return asyncio.run_coroutine_threadsafe(coro, loop)

    def emergency_stop_threadsafe(
        self, reason: object = "", *, actor: str = "operator"
    ) -> concurrent.futures.Future[dict[str, Any]]:
        """The emergency stop, from any thread - a stop button, a watchdog.

        The latch is set at once, in the calling thread: from that moment
        nothing that acts is started.  The rest of the stop - every device
        told to stop, every job cancelled, the records - is scheduled on the
        lab's event loop; the returned :class:`concurrent.futures.Future` gets
        its summary.  On a lab that is not running only the latch is set
        (with a ``warning`` if another process operates the lab).
        """
        text = _stop_reason(reason)
        who = one_line(actor, 80) if isinstance(actor, str) and actor.strip() else "operator"
        newly = self.estop.engage(text, who, persist=False)
        loop = self._loop
        if loop is None or loop.is_closed():
            self.estop.persist()
            summary: dict[str, Any] = {
                "emergency_stop": self.estop.to_dict(),
                "devices": {},
                "cancelled_jobs": [],
            }
            elsewhere = self._operated_elsewhere()
            if elsewhere is not None:
                summary["warning"] = elsewhere
            done: concurrent.futures.Future[dict[str, Any]] = concurrent.futures.Future()
            done.set_result(summary)
            return done
        ctx = CallContext(actor=who, source="thread")

        async def carry_out() -> dict[str, Any]:
            return await self._emergency_stop_engaged(text, ctx, newly)

        return asyncio.run_coroutine_threadsafe(carry_out(), loop)

    def _refuse_while_closing(self, what: str) -> None:
        """New requests are not taken once the lab has begun to close."""
        if self._closing:
            raise ShuttingDownError(
                f"the lab is shutting down; {what} was not accepted",
                hint="Nothing new is started while labmux closes. Stop commands, stop_device and "
                "emergency_stop still work until the devices are disconnected.",
            )

    async def _stops_finished(self) -> None:
        """Wait until no stop sequence is under way."""
        # Asks the tasks themselves.  A task that has just ended is still in
        # the set until its done-callback has run, and waiting for it again
        # would return at once, without ever giving that callback a turn.
        while under_way := [task for task in self._stop_tasks if not task.done()]:
            await asyncio.wait(under_way)

    async def __aenter__(self) -> Lab:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    # ------------------------------------------------------------------
    # looking

    def _device_brief(self, device: Device) -> dict[str, Any]:
        cls = type(device)
        out: dict[str, Any] = {
            "id": device.id,
            "name": device.name,
            "state": device.state.value,
            "capabilities": sorted(device.capabilities),
            "commands": sorted(device.commands),
            "properties": sorted(device.properties),
            "driver": device.driver_name,
            # Never "simulated" for a device that is not: that is how labmux built it, not a class claim.
            "maturity": (cls.maturity if device.simulated else driver_maturity(device)).value,
            "simulated": device.simulated,
        }
        stand_in = device.stands_in_for()
        if stand_in is not None:  # which driver a simulation stands for, and how mature that one is
            out["stands_in_for"] = stand_in
        if device.notes:
            out["notes"] = device.notes
        job = self._running.get(device.id)
        if job is not None:
            out["busy_with"] = job.id
        if device.state is DeviceState.ERROR and device.last_error:
            out["error"] = device.last_error
        out.update(self._connection(device))
        return out

    def _connection(self, device: Device) -> dict[str, str]:
        """``{"connection": why}`` for a device that is not connected because of the emergency stop."""
        return {"connection": _NOT_CONNECTED_LATCHED} if self._held_back_error(device) is not None else {}

    def describe(self) -> dict[str, Any]:
        """The inventory: every device with its capabilities and current state.

        ``emergency_stop`` is the same as in :meth:`status`.
        """
        out: dict[str, Any] = {
            "lab": self.name,
            "description": self.description,
            "emergency_stop": self._estop_status(),
            "devices": [self._device_brief(d) for d in self._devices.values()],
        }
        if self.simulated:
            out["simulated"] = self._simulation_note()
        return out

    def _simulation_note(self) -> str:
        note = "Every device in this lab is simulated; nothing touches real hardware."
        if self.time_scale != 1.0:
            note += f" Simulated time runs {self.time_scale:g}x faster than real time."
        return note

    def describe_device(self, device_id: str) -> dict[str, Any]:
        """One device's full interface plus its live state."""
        device = self.device(device_id)
        out = device.descriptor().to_dict()
        out["state"] = device.state.value
        if device.identity:
            out["identity"] = device.identity
        job = self._running.get(device.id)
        if job is not None:
            out["busy_with"] = job.id
        if device.state is DeviceState.ERROR and device.last_error:
            out["error"] = device.last_error
        out.update(self._connection(device))
        return out

    @property
    def persistent(self) -> bool:
        """Whether the lab keeps its emergency-stop latch and its audit log on disk."""
        return self.state_dir is not None and self.audit.path is not None

    def review(self) -> list[str]:
        """Look at the assembled lab for protections that do not protect.

        Adds to :attr:`warnings` whatever does less, or more, than it reads
        as doing - a deny rule or interlock that matches a stop command, a
        catch-all standing approval, approvals switched off on real devices,
        a lab that keeps nothing on disk - and returns the entries of the
        policy that match nothing at all, for the caller to decide what to
        make of them: a lab built from a configuration is refused, a lab put
        together in code is warned when it starts.  Asking again adds nothing
        twice.
        """
        from labmux.safety.review import review_policy

        found = review_policy(self.policy, self._devices)
        for warning in found.warnings:
            self._warn(warning)
        if not self.persistent:
            kept_in_memory = [
                *(["the emergency-stop latch"] if self.state_dir is None else []),
                *(["the audit log"] if self.audit.path is None else []),
            ]
            missing = "no state directory" if self.state_dir is None else "no audit file"
            self._warn(
                f"This lab has {missing}: {' and '.join(kept_in_memory)} "
                f"{'are' if len(kept_in_memory) > 1 else 'is'} kept in memory only and will not "
                "survive a restart of labmux. Give the lab a state directory (state_dir) before it "
                "is used with real hardware."
            )
        return found.errors

    def status(self) -> dict[str, Any]:
        """What is going on right now: stop state, jobs, approvals, device states.

        A device's ``state`` is labmux's view of it - ``idle`` or ``busy``
        (a job of the lab holds it), ``error``, ``disconnected`` - not the
        instrument's: a rotor that spins down after a stop, a hotplate that
        holds its temperature, a shaker started by a command that has
        returned are all ``idle``.  What the instrument does is in its
        properties (:meth:`read`).

        Also what an operator should not have to go looking for: the lab's
        standing warnings, ``"persistent": False`` if nothing it records
        survives a restart, ``pending_approval_count``, how many requests
        of all sessions wait for a person (``max_pending_approvals``), and,
        for a device that is not connected because the lab started with the
        emergency stop engaged, ``"connection": "not connected: the emergency
        stop is engaged"`` (see :meth:`start`).

        While the stop that is engaged was already engaged when the lab
        started (restored from the state directory, or engaged with ``labmux
        estop engage`` while no labmux process ran), ``emergency_stop`` also
        has ``"held_back"``, what the reset will connect
        (:meth:`held_back_effects`), and - until an emergency stop is carried
        out by this process - ``"engaged_before_start": true``: no device was
        stopped by this process, and none was connected.
        """
        return {
            "lab": self.name,
            **({"simulated": self._simulation_note()} if self.simulated else {}),
            **({} if self.persistent else {"persistent": False}),
            **({"warnings": self.warnings[:_STATUS_WARNINGS]} if self.warnings else {}),
            "emergency_stop": self._estop_status(),
            "devices": {
                d.id: {
                    "state": d.state.value,
                    **({"busy_with": self._running[d.id].id} if d.id in self._running else {}),
                    **({"error": d.last_error} if d.state is DeviceState.ERROR and d.last_error else {}),
                    **self._connection(d),
                }
                for d in self._devices.values()
            },
            **self._active_jobs(),
            "pending_approvals": [r.to_dict() for r in self.approvals.pending()],
            # Requests of all sessions waiting for a person (see max_pending_approvals).
            "pending_approval_count": self.pending_approval_count,
        }

    def _estop_status(self) -> dict[str, Any]:
        """The latch for :meth:`status`, with what a reset would connect when the lab started under it."""
        latch = self.estop.to_dict()
        if latch.get("engaged"):
            if self._engaged_at_start:
                latch["engaged_before_start"] = True
            held = self.held_back_effects()
            if held:
                latch["held_back"] = held
        return latch

    def _active_jobs(self) -> dict[str, Any]:
        """The unfinished jobs for :meth:`status`: the oldest few in full, and how many there are."""
        active = self.jobs.active()
        out: dict[str, Any] = {
            "active_jobs": [job.snapshot() for job in active[:_STATUS_JOBS]],
            "active_job_count": len(active),
        }
        if len(active) > _STATUS_JOBS:
            out["active_jobs_note"] = (
                f"Only the {_STATUS_JOBS} oldest of {len(active)} unfinished jobs are listed "
                f"({len(active) - _STATUS_JOBS} more); use get_job for a particular one."
            )
        return out

    async def read(self, device_id: str, names: Sequence[str] | None = None) -> dict[str, dict[str, Any]]:
        """Read properties of a device (all of them by default).

        Reading never needs approval and works during an emergency stop -
        on a device that is connected: a lab that starts with the stop
        engaged connects none until the stop is reset (see :meth:`start`).
        """
        self._require_loop("Lab.read()")
        device = self.device(device_id)
        held_back = self._held_back_error(device)
        if held_back is not None:
            raise held_back
        if device.state is DeviceState.DISCONNECTED:
            raise DeviceNotConnectedError(
                f"device {device_id!r} is not connected",
                hint=f"An operator must reconnect it before it can be read ({_RECONNECT_HOW}).",
            )
        return await device.read_all(names)

    # ------------------------------------------------------------------
    # checking

    def _context(self, ctx: CallContext | None) -> CallContext:
        return ctx if ctx is not None else _DEFAULT_CONTEXT

    def _build_request(
        self,
        device_id: str,
        command: str,
        params: Mapping[str, Any] | None,
        ctx: CallContext,
        *,
        in_protocol: bool = False,
        dry_run: bool = False,
        planning: bool = False,
    ) -> CommandRequest:
        device = self.device(device_id)
        spec = device.command_spec(command)
        # The request's own: nothing the caller still holds, and nothing that
        # is handed out later (approval items, job records, audit records are
        # copies), is the object that will be executed.
        resolved = copy.deepcopy(device.resolve(command, params))
        risk, reasons = spec.effective_risk(resolved)
        return CommandRequest(
            device=device,
            spec=spec,
            params=resolved,
            risk=risk,
            risk_reasons=tuple(reasons),
            ctx=ctx,
            in_protocol=in_protocol,
            dry_run=dry_run,
            planning=planning,
        )

    async def _admit(self, request: CommandRequest) -> Decision:
        """Steps 4 and 5: safety rules, connectivity, the device's own interlocks."""
        decision = await self.safety.evaluate(request, self)
        if decision.verdict is Verdict.DENY:
            raise decision.refusal()
        device = request.device
        self._require_usable(device, stop=request.spec.stop)
        # The driver's own interlocks - for commands that start or change
        # something.  A stop command is not put to them: nothing holds it back.
        if not request.planning and not request.spec.stop:
            await self._precheck(request)
        self._checked_params(request)  # whoever looked at the request must have left it alone
        return decision

    @staticmethod
    def _checked_params(request: CommandRequest, covered: str | None = None) -> dict[str, Any]:
        """The parameters to run: a copy of exactly what was checked - and approved.

        A request's parameters are checked, classified, shown to a person and
        recorded when the request is built.  Everything in between and the
        moment of execution only has to read them: safety rules, the driver's
        ``precheck``, approval channels.  If the parameters are no longer the
        ones the request was built with, or not the ones the approval covered
        (``covered``: the fingerprint of the approved item), the request is
        refused - what would run is not what was checked.
        """
        actual = request.fingerprint()
        if actual != request.sealed:
            raise SafetyViolationError(
                f"the parameters of {request.label} changed after they were checked; nothing was "
                "sent to the instrument",
                hint="Something that should only read a request has modified it - a driver's "
                "precheck, a safety rule or a front end. That is a defect to report. Submit the "
                "request again.",
            )
        if covered is not None and covered != actual:
            raise SafetyViolationError(
                f"the parameters of {request.label} are not the ones that were approved; nothing "
                "was sent to the instrument",
                hint="The approval covers the request exactly as it was shown. Submit the request "
                "again to have it approved as it is.",
            )
        return copy.deepcopy(request.params)

    def _require_usable(self, device: Device, *, stop: bool = False) -> None:
        """Refuse to send anything to a device that is disconnected or in an error state.

        A stop command (``stop``) is sent to a device in the error state: that
        state means the instrument may still be acting, which is when a stop
        is wanted most - :meth:`stop_device` reaches it too.
        """
        held_back = self._held_back_error(device)
        if held_back is not None:
            raise held_back
        if device.state is DeviceState.DISCONNECTED:
            raise DeviceNotConnectedError(
                f"device {device.id!r} is not connected",
                hint=f"An operator must check power and cabling, then reconnect it ({_RECONNECT_HOW}).",
            )
        if device.state is DeviceState.ERROR and not stop:
            # Why it is out of service, and what fixes that (a missing extra, a cable), first.
            last = device.last_error or {}
            cause = plain(str(last.get("message") or ""), 300)
            # The lab's own sentence on how it comes back follows; it is not repeated.
            fix = plain(str(last.get("hint") or "").replace(_OUT_OF_SERVICE, ""), 300)
            raise DeviceNotConnectedError(
                f"device {device.id!r} is in an error state and must be reconnected by an operator"
                + (f": {cause}" if cause else ""),
                hint=(f"{fix} " if fix else "")
                + "Its state is uncertain: reading its properties still works. Nothing that acts "
                f"is sent to it until an operator has checked it and reconnected it ({_RECONNECT_HOW}); "
                "its stop commands, stop_device and emergency_stop still reach it.",
                details={"last_error": device.last_error},
            )

    async def _recheck(self, request: CommandRequest, *, approved: bool) -> None:
        """Step 7, the second look: is the request still admissible right now?

        Called by :meth:`_perform` at the moment of execution - for a command
        that takes the device, directly after its lock has been acquired.
        Between admission and this point the request may have waited (for the
        device, for a person), and what admission saw may no longer hold: the
        command ahead of it opened a lid, or failed and left the device in an
        error state.  So, once more:

        * the device must be connected and - unless this is a stop command -
          not in an error state;

        and, unless this is a stop command, which nothing holds back:

        * the emergency-stop latch;
        * no stop of the device may be under way (:meth:`stop_device`, or an
          emergency stop whose latch was reset before it was over) - a command
          that acts would otherwise start between the first ``stop()`` of
          that sequence and its last;
        * every *state-dependent* safety rule (configured interlocks, custom
          rules that declare ``state_dependent``), as a dry run.  The rules
          that consume quota or look at the request history are not asked
          again: they would count, or find, this very request;
        * the driver's own interlocks (``Device.precheck``).

        A refusal here fails the job before anything is sent to the instrument.
        A state-dependent rule that now asks for a person's confirmation is
        satisfied only if a person approved this request (``approved``).

        What remains open: these checks hold the lock of the device that acts,
        not of the devices a rule reads.  A condition on *another* device can
        still change after this check, while the command runs.
        """
        device, spec = request.device, request.spec
        self._require_usable(device, stop=spec.stop)
        if spec.stop:
            return
        if self.estop.engaged and not request.read_only:
            raise emergency_stop_error(self)
        if self._being_stopped(device) and not request.read_only:
            raise DeviceBusyError(
                f"device {device.id!r} is being stopped",
                hint="Nothing is started on a device while it is being stopped. Retry once the "
                "stop has been carried out.",
            )
        decision = await self.safety.evaluate(
            dataclasses.replace(request, dry_run=True), self, only_state_dependent=True
        )
        if decision.verdict is Verdict.DENY:
            raise decision.refusal()
        if decision.verdict is Verdict.CONFIRM and not approved:
            raise ApprovalUnavailableError(
                f"{request.label} now needs a person's approval, which it did not need when it was "
                f"requested: {'; '.join(decision.reasons)}",
                hint="The state of the lab changed while the request waited. Nothing was sent to "
                "the instrument. Send the request again to have it put to a person.",
            )
        await self._precheck(request)

    @staticmethod
    async def _precheck(request: CommandRequest) -> None:
        """The driver's ``precheck``, failing closed whatever it does.

        A precheck that raises something other than a labmux error - a reply
        it could not parse, a bug - cannot vouch for the request: it is
        refused with a :class:`DriverError` that says so, which is recorded
        like every refusal.
        """
        device = request.device
        try:
            await device.precheck(request.spec.name, request.params)
        except LabmuxError:
            raise
        except Exception as exc:
            raise DriverError(
                f"the interlock check (precheck) of driver {device.driver_name!r} failed for "
                f"{request.label}: {type(exc).__name__}: {exc}; the request is refused",
                hint="Nothing was sent to the instrument. Read the device's properties to see its "
                "state; if this repeats, it is a defect to report to the driver's author.",
                details={"device_id": device.id, "check": "precheck"},
            ) from exc
        if not request.intact():
            raise SafetyViolationError(
                f"the parameters of {request.label} changed after they were checked: the interlock "
                f"check (precheck) of driver {device.driver_name!r} changed them; nothing was sent "
                "to the instrument",
                hint="A driver's precheck must only read the parameters it is given. That is a defect "
                "to report to the driver's author.",
                details={"device_id": device.id, "check": "precheck"},
            )

    async def preflight(
        self,
        device_id: str,
        command: str,
        params: Mapping[str, Any] | None = None,
        *,
        ctx: CallContext | None = None,
        planning: bool = False,
    ) -> Preflight:
        """Check a request completely without running it or asking anyone.

        Raises the same errors :meth:`submit` would raise; otherwise tells you
        the effective risk and whether a human would be asked.

        With ``planning=True`` the request is checked as a future step of a
        protocol: everything that depends on the lab's momentary state (device
        interlocks, configured interlocks) is left for when the step runs.

        A session over its ``max_refusals_per_minute`` is refused here as in
        :meth:`submit` (stop commands excepted): a check runs the driver's
        ``precheck``, which may ask the instrument.  (A protocol is held back
        once, as a whole, before its steps are checked.)
        """
        self._require_loop("Lab.preflight()")
        ctx = self._context(ctx)
        if not planning and not self._names_a_stop(device_id, command):
            self.check_refusals(ctx)
        request = self._build_request(
            device_id,
            command,
            params,
            ctx,
            in_protocol=planning,
            dry_run=True,
            planning=planning,
        )
        return Preflight(request, await self._admit(request))

    # ------------------------------------------------------------------
    # acting

    def _audit_fields(self, request: CommandRequest) -> dict[str, Any]:
        ctx = request.ctx
        return {
            "device": request.device.id,
            "command": request.spec.name,
            "params": copy.deepcopy(request.params),
            "risk": request.risk.label,
            "actor": ctx.actor,
            "source": ctx.source,
            "session": ctx.session_id,
            "request_id": ctx.request_id,
            "simulated": request.device.simulated or None,
        }

    def approval_item(
        self,
        request: CommandRequest,
        decision: Decision,
        *,
        step: int | None = None,
        earliest_start_s: float = 0.0,
        latest_start_s: float = 0.0,
        instrument_notes: Sequence[str] = (),
    ) -> ApprovalItem:
        """Everything a person needs to see to judge one command, from labmux's own data.

        For a step of a protocol: its number, and when it can start counted
        from the approval (see :class:`~labmux.safety.approval.ApprovalItem`).
        ``instrument_notes``: what the driver says about it (see
        :meth:`instrument_context`).
        """
        spec = request.spec
        asked = decision.verdict is Verdict.CONFIRM
        return ApprovalItem(
            device_id=request.device.id,
            device_name=request.device.name,
            command=spec.name,
            params=copy.deepcopy(request.params),  # the approver's copy; see _checked_params
            risk=request.risk.label,
            reasons=decision.reasons if asked else (),
            units=spec.units(),
            # Of alternatives, only the one given: next to a spin given as rcf_xg, the range of
            # speed_rpm (not set) would read as a bound on the run (fix list M3).
            ranges={
                name: text
                for name, text in spec.ranges().items()
                if name in request.params
                and (request.params[name] is not None or not any(name in c.params for c in spec.constraints))
            },
            checks=spec.checks if asked else (),
            simulated=request.device.simulated,
            maturity=driver_maturity(request.device).value,
            summary=spec.description.split("\n")[0],
            step=step,
            earliest_start_s=earliest_start_s,
            latest_start_s=latest_start_s,
            instrument_notes=tuple(instrument_notes),
        )

    async def instrument_context(self, request: CommandRequest) -> tuple[str, ...]:
        """What the driver says a person approving ``request`` should read (``Device.approval_context``).

        Bounded and made safe to show: at most 10 lines of at most 200
        printable characters (hidden characters as escapes).  The hook gets
        2 seconds; one that raises or takes longer gives one line saying so -
        it never holds the request up or fails it.
        """
        device = request.device
        if type(device).approval_context is Device.approval_context:
            return ()
        asking: asyncio.Future[Any] | None = None
        try:
            # In a task of its own, so that a hook that ignores being told its time is up
            # cannot hold the request up either: it is let go, not waited for.
            asking = asyncio.ensure_future(
                device.approval_context(request.spec.name, copy.deepcopy(request.params))
            )
            try:
                done, _ = await asyncio.wait([asking], timeout=_CONTEXT_TIMEOUT_S)
            finally:
                if not asking.done():  # out of time, or the request itself was withdrawn
                    asking.add_done_callback(_outcome_seen)
                    asking.cancel()
            if not done:
                raise TimeoutError
            if asking.cancelled():
                raise RuntimeError("approval_context() was cancelled from within the driver")
            given: Any = asking.result()
            if isinstance(given, str):
                given = [given]
            lines: list[str] = []
            for line in given:
                if len(lines) == _CONTEXT_LINES:
                    break
                lines.append(one_line(line, _CONTEXT_CHARS))
            return tuple(line for line in lines if line)
        except Exception as exc:  # TimeoutError included
            log.warning("approval_context of %s failed: %r", device.id, exc)
            what = "did not answer in time" if isinstance(exc, TimeoutError) else "failed"
            return (
                f"(the instrument's own description of this command could not be read: the driver {what})",
            )

    async def submit(
        self,
        device_id: str,
        command: str,
        params: Mapping[str, Any] | None = None,
        *,
        ctx: CallContext | None = None,
        notes: dict[str, Any] | None = None,
    ) -> Job:
        """Check a request and, if it passes, start it as a job.

        Returns immediately with the job, which may still be waiting for a
        human's approval.  Requests that fail a check raise instead - an
        invalid or forbidden request never becomes a job.

        Requests are not stacked.  If the same session has sent the identical
        request before and that job has not started - it waits for approval
        or for its device - that job is returned and no second one is made
        (stop commands and readings excepted: those always run).  A session
        also has budgets: how many of its requests may wait for approval, and
        how many unfinished jobs it may have (``SafetyPolicy``); beyond them a
        request is refused with :class:`RateLimitedError`.

        A request with a ``request_id`` that this session used before for
        the same request gets that request's job back (a replay, recorded as
        ``command.replayed``; ``notes["replayed"]``); the same id for another
        request is a conflict (``request.conflict``).  The id is reserved
        before anything is checked: a retry that arrives while the first
        attempt is still being checked waits for it and gets the same job or
        the same refusal.

        Refusals are bounded: what was refused is recorded with a summary of
        its parameters, and a session that has had ``max_refusals_per_minute``
        requests refused within a minute is refused up front for the rest of
        it (stop commands excepted).

        :param notes: if given, filled with what the caller should know about
            how the returned job came about: ``{"duplicate_of_pending": True}``
            when it is the job of an earlier, identical request;
            ``{"replayed": True}`` when it is the job of an earlier request
            with the same ``request_id``.
        """
        self._require_loop("Lab.submit()")
        ctx = self._context(ctx)
        # Looked up before any check that depends on the lab's state, so that
        # the retry of a request that already ran gets its job back instead of
        # a "device busy" or "already running" refusal.
        content = fingerprint("command", device_id, command, dict(params or {}))
        earlier = await self._reserved(ctx, content, "command", notes)
        if earlier is not None:
            return earlier
        try:
            job = await self._submit(device_id, command, params, ctx, content, notes)
        except LabmuxError as exc:
            self.history.release(ctx, exc)
            raise
        except BaseException:
            self.history.release(ctx, None)
            raise
        self.history.resolve(ctx, content, job)
        return job

    async def _reserved(
        self, ctx: CallContext, content: str, kind: str, notes: dict[str, Any] | None
    ) -> Job | None:
        """Reserve the ``request_id`` of a request; the earlier job if it is a replay.

        ``None``: the caller holds the reservation and must resolve or release
        it (see :meth:`RequestHistory.reserve`).  A request that arrives while
        one with the same id and content is being checked waits for that one,
        and gets its job - or raises its refusal.
        """
        while True:
            try:
                claim = self.history.reserve(ctx, content)
            except LabmuxError as exc:
                self.refused(
                    ctx,
                    exc,
                    "request.conflict",
                    kind=kind,
                    job=exc.details.get("job_id"),
                    request_id=ctx.request_id,
                    error=exc.to_dict(),
                )
                raise
            if claim is None:
                return None
            if isinstance(claim, Job):
                earlier = claim
                break
            outcome = await asyncio.shield(claim)
            if isinstance(outcome, LabmuxError):
                raise outcome  # the same refusal; it was recorded where it happened
            if outcome is not None:
                earlier = outcome
                break
            # The first attempt went away without a job or a refusal: claim again.
        self.record(
            f"{kind}.replayed",
            job=earlier.id,
            actor=ctx.actor,
            source=ctx.source,
            session=ctx.session_id,
            request_id=ctx.request_id,
        )
        if notes is not None:
            notes["replayed"] = True
        return earlier

    async def _submit(
        self,
        device_id: str,
        command: str,
        params: Mapping[str, Any] | None,
        ctx: CallContext,
        content: str,
        notes: dict[str, Any] | None,
    ) -> Job:
        """:meth:`submit` once the ``request_id`` is reserved: check, then create the job."""
        try:
            if not self._names_a_stop(device_id, command):  # nothing holds back a stop command
                self.check_refusals(ctx)
                self.check_space(f"{one_line(str(device_id), 80)}.{one_line(str(command), 80)}")
            request = self._build_request(device_id, command, params, ctx)
            if not request.spec.stop:  # a stop command is possible until the devices are disconnected
                self._refuse_while_closing(request.label)
            decision = await self._admit(request)
            # From here to the creation of the job nothing else gets a turn.
            if not request.spec.stop:  # the lab may have begun to close while the checks ran
                self._refuse_while_closing(request.label)
            key = "" if request.read_only or request.spec.stop else self._history_key(request)
            waiting = self._waiting(key)
            if waiting is None and not request.spec.stop:  # a stop command is never held back
                self.check_budget(ctx, needs_approval=decision.verdict is Verdict.CONFIRM)
        except LabmuxError as exc:
            self.refused(
                ctx,
                exc,
                "command.rejected",
                device=_summarise(device_id, 200),  # names the caller made up are bounded too
                command=_summarise(command, 200),
                params=_summarise(dict(params or {}) if isinstance(params, Mapping) else params),
                request_id=ctx.request_id,
                error=exc.to_dict(),
            )
            raise
        if waiting is not None:
            self.record("command.duplicate", job=waiting.id, **self._audit_fields(request))
            if notes is not None:
                notes["duplicate_of_pending"] = True
            return waiting

        job = self.jobs.create(
            kind="command",
            actor=ctx.actor,
            source=ctx.source,
            session=self.history.owner(ctx),
            request_key=key,
            device_id=request.device.id,
            devices=frozenset({request.device.id}),
            command=request.spec.name,
            params=copy.deepcopy(request.params),
            risk=request.risk.label,
            cancellable=True,  # until it starts running, any job can be withdrawn
            state=JobState.PENDING_APPROVAL if decision.verdict is Verdict.CONFIRM else JobState.QUEUED,
        )
        try:
            self.record(
                "command.requested",
                # A stop command goes ahead even if it cannot be recorded first.
                intent=not request.spec.stop,
                job=job.id,
                **self._audit_fields(request),
                needs_approval=decision.verdict is Verdict.CONFIRM,
                reasons=list(decision.reasons) or None,
                notes=list(decision.notes) or None,
            )
        except AuditError as exc:
            self.fail_unrecorded(job, exc)
            raise
        if key:
            # Registered as soon as it exists, so that an identical request sent while this
            # one still waits is seen as the repeat it is (see RepeatRule).
            self.history.started(key, job.id)
        self._start_job(job, self._run_command(job, request, decision), **self._audit_fields(request))
        return job

    def check_space(self, what: str) -> None:
        """Refuse a request that is not a stop while the state directory's volume is nearly full.

        Below ``SafetyPolicy.min_free_state_mb`` the space that is left is
        kept for stops: an emergency stop must still be saved (the latch) and
        recorded (the audit log), and a model's requests - readings too -
        must not be able to use that space up.  Not called for stop commands,
        ``stop_device``, ``emergency_stop``, ``cancel_job``, answers to
        approvals and the reset of the emergency stop.  A lab without a state
        directory, or with the floor set to 0, has no such check.

        :param what: the request, as the refusal names it.
        :raises AuditError: (``audit_unavailable``) with what is free and the floor.
        """
        floor = self._space_floor()
        free = self._free_bytes() if floor else None
        if free is None or free >= floor:
            return
        raise AuditError(
            f"{_mb(free)} MB are free on the volume of the state directory {self.state_dir}, less than "
            f"the {_mb(floor)} MB kept for stops; {what} was not run, so that stops can still be saved "
            "and recorded",
            hint="An operator must free space on that volume, or move state_dir to a larger one "
            "(safety.min_free_state_mb sets the floor). Stops - emergency_stop, stop_device, stop "
            "commands - cancelling jobs and answers to approvals still work.",
            details={"free_bytes": free, "floor_bytes": floor},
        )

    def _space_floor(self) -> int:
        """``safety.min_free_state_mb`` in bytes; 0 when there is no check (no floor, no state directory)."""
        if self.state_dir is None:
            return 0
        return int(self.policy.min_free_state_mb * 1024 * 1024)

    def _free_bytes(self) -> int | None:
        """Free bytes on the state directory's volume; ``None`` if that cannot be found out.

        The file system's answer is kept for a second: this is asked for
        every request.  A volume whose free space cannot be found out is not
        held to the floor (writing to it will tell).
        """
        now = time.monotonic()
        if self.state_dir is not None and (self._free_space is None or now - self._free_space[0] >= 1.0):
            where = self.state_dir
            while not where.exists() and where.parent != where:  # not created yet: its volume
                where = where.parent
            try:
                found: int | None = shutil.disk_usage(where).free
            except OSError:
                found = None
            self._free_space = (now, found)
        return self._free_space[1] if self._free_space is not None else None

    def _names_a_stop(self, device_id: object, command: object) -> bool:
        """Whether ``device_id`` and ``command`` name a stop command of a device of this lab."""
        device = self._devices.get(device_id) if isinstance(device_id, str) else None
        spec = device.commands.get(command) if device is not None and isinstance(command, str) else None
        return spec is not None and spec.stop

    def check_refusals(self, ctx: CallContext) -> None:
        """Refuse every request of a session that has had too many refused lately.

        ``SafetyPolicy.max_refusals_per_minute``: a model in a loop of invalid
        calls is stopped here, before its calls cost anything - not even a
        record each, not even a dry run.  Not called for stop commands,
        ``stop_device`` and ``emergency_stop``.

        :raises RateLimitedError: with ``details.scope == "refusals"``.
        """
        limit = self.policy.max_refusals_per_minute
        if limit is None:
            return
        times = self._recent_refusals(self.history.owner(ctx))
        if len(times) < limit:
            return
        wait = max(1, round(60.0 - (time.monotonic() - times[0])))
        error = RateLimitedError(
            f"{len(times)} requests of this session were refused within the last minute; the limit is "
            f"{limit}, so this request was not looked at",
            hint="Stop and read the errors those requests got: repeating a request that is refused "
            f"does not change the answer. Try again in about {wait} s, or ask the user how to "
            "proceed. stop_device and emergency_stop are not affected.",
            details={"scope": "refusals", "limit": limit, "retry_after_s": wait},
        )
        self._recorded.add(error)  # not counted as one more, and not recorded one by one
        raise error

    def refused(self, ctx: CallContext, exc: LabmuxError, event: str, **fields: Any) -> None:
        """Count a refused request against its session and record it, within bounds.

        Each refusal is counted once and recorded once, whichever layer sees
        it first (the lab, the tool layer).  A session over its
        ``max_refusals_per_minute`` gets one ``session.throttled`` record and
        then no further ones until the minute is over: what is refused can
        then not fill the disk.  ``fields`` go into the record; the caller
        keeps them bounded (a summary of parameters, never all of them).
        """
        if exc in self._recorded:
            return
        self._recorded.add(exc)
        owner = self.history.owner(ctx)
        limit = self.policy.max_refusals_per_minute
        if limit is not None:
            times = self._recent_refusals(owner)
            if len(times) >= limit:
                return
            times.append(time.monotonic())
            self._refusals[owner] = times
            self._refusals.move_to_end(owner)
            while len(self._refusals) > 2000:
                self._refusals.popitem(last=False)
        self.record(event, actor=ctx.actor, source=ctx.source, session=ctx.session_id, **fields)
        if limit is not None and len(self._refusals[owner]) == limit:
            self.record(
                "session.throttled",
                actor=ctx.actor,
                source=ctx.source,
                session=ctx.session_id,
                refusals=limit,
                note="further refused requests of this session are not recorded one by one for a minute",
            )

    def was_refused(self, exc: LabmuxError) -> bool:
        """Whether ``exc`` has been counted and recorded as a refusal already."""
        return exc in self._recorded

    def _recent_refusals(self, owner: str) -> deque[float]:
        times = self._refusals.get(owner) or deque()
        now = time.monotonic()
        while times and now - times[0] > 60.0:
            times.popleft()
        return times

    def fail_unrecorded(self, job: Job, exc: AuditError) -> None:
        """Close a job whose request could not be written to the audit log."""
        job.error = exc.to_dict()
        self.jobs.transition(job, JobState.FAILED, message=exc.message)

    def _waiting(self, key: str) -> Job | None:
        """The job of an identical request (``key``) that has not started yet, if there is one.

        "Not started": it waits for a person's approval or for its device.  A
        request that is already running is a different matter - sending it
        again would act twice, which the duplicate rule puts to a person.
        """
        if not key:
            return None
        for job in self.jobs.active():
            if (
                job.request_key == key
                and job.state in (JobState.PENDING_APPROVAL, JobState.QUEUED)
                and job.id not in self._cancel_reasons  # not one that is on its way out
            ):
                return job
        return None

    def check_budget(self, ctx: CallContext, *, needs_approval: bool) -> None:
        """Refuse a new job that would take its session, or the lab, over a budget.

        Two budgets per session (``SafetyPolicy``): how many unfinished jobs
        it may have - protocols that do nothing but wait included - and how
        many of its requests may wait for a person's approval at the same
        time.  The first keeps one session from filling the lab's job table,
        the second from burying the approver in prompts.  A third budget is
        the lab's: how many requests of all sessions together may wait for
        approval (``max_pending_approvals``), so that many sessions cannot do
        together what one may not.  Stop commands are never checked here.
        """
        owner = self.history.owner(ctx)
        mine = [job for job in self.jobs.active() if job.session == owner]
        limit = self.policy.max_active_jobs_per_session
        if len(mine) >= limit:
            raise RateLimitedError(
                f"this session already has {len(mine)} unfinished jobs; the limit is {limit}",
                hint="Wait for some of them to finish (get_job with wait_s), or cancel the ones "
                "that are no longer needed (cancel_job), before starting more. Stop commands, "
                "stop_device and emergency_stop are not affected.",
                details={"scope": "session", "limit": limit, "active_jobs": [job.id for job in mine]},
            )
        if not needs_approval:
            return
        pending = [job for job in mine if job.state is JobState.PENDING_APPROVAL]
        limit = self.policy.max_pending_approvals_per_session
        if len(pending) >= limit:
            raise RateLimitedError(
                f"{len(pending)} requests of this session are waiting for approval; the limit is {limit}",
                hint="Wait for a person to answer them (get_job with wait_s) before asking for "
                "anything else that needs approval. A person can only read so many requests; "
                "sending more does not speed them up.",
                details={"scope": "session", "limit": limit, "pending_jobs": [job.id for job in pending]},
            )
        waiting = self.pending_approval_count
        limit = self.policy.max_pending_approvals
        if waiting >= limit:
            raise RateLimitedError(
                f"{waiting} requests are waiting for approval in this lab; the limit is {limit}",
                hint="The operators have a backlog of requests to answer. Wait for it to shrink "
                "(get_lab_status shows how many are waiting) before asking for anything else that "
                "needs approval; tell the user it is queued behind other requests. Requests that "
                "need no approval, stop commands, stop_device and emergency_stop are not affected.",
                details={"scope": "lab", "limit": limit, "pending_approvals": waiting},
            )

    @property
    def pending_approval_count(self) -> int:
        """How many jobs of all sessions wait for a person's approval right now."""
        return sum(1 for job in self.jobs.active() if job.state is JobState.PENDING_APPROVAL)

    def _start_job(self, job: Job, work: Coroutine[Any, Any, None], **fields: Any) -> None:
        """Run ``work`` as the task of ``job``; whatever becomes of the task, the job gets closed.

        Normally the task closes its job itself.  It cannot when it is
        cancelled before it has run its first step - a request withdrawn, or
        the lab stopped, in the moment it was submitted: such a task never
        executes a line of its own, the lines that would note the cancellation
        included.  Without the callback added here that job would stay queued
        for ever, and whoever waits for it without a time limit would wait
        for ever.  ``fields`` go into the audit record written in that case.
        """
        task = asyncio.get_running_loop().create_task(work, name=f"labmux:{job.id}")
        job._task = task
        task.add_done_callback(lambda ended: self._close_job(job, ended, fields))

    def _close_job(self, job: Job, task: asyncio.Task[None], fields: dict[str, Any]) -> None:
        """Called when the task of ``job`` has ended, however it ended."""
        self._forced.discard(job.id)
        self._let_go.discard(job.id)
        stopped = self._stopped_by.pop(job.id, None) is not None
        reason = self._cancel_reasons.pop(job.id, None) or _task_cancel_message(task) or "cancelled"
        crash = None if task.cancelled() else task.exception()
        if job.request_key:
            # Its action is over.  One that never started did nothing a repeat would do again.
            if job.started_at is None:
                self.history.forget(job.request_key, job.id)
            else:
                self.history.finished(job.request_key, job.id, job.state is JobState.SUCCEEDED)
        if job.id in self._abandoned:
            # The lab closed without it; whatever it tried to report at the end came too late.
            self._abandoned.discard(job.id)
            log.warning("%s, abandoned when the lab closed, has ended now", job.id)
            return
        if crash is not None:
            log.error("the task of %s ended with an unexpected error", job.id, exc_info=crash)
        if job.finished:
            return
        for step in job.steps:
            if step["status"] == "pending":
                step["status"] = "not_run"
        if crash is not None:
            # Not a cancellation, so it is not reported as one.
            job.error = error_to_dict(crash)
            self.jobs.transition(job, JobState.FAILED, message=job.error["message"])
            self.record(f"{job.kind}.failed", job=job.id, error=job.error, **fields)
            return
        job.error = job.cancellation(reason, code="stopped" if stopped else "cancelled")
        self.jobs.transition(job, JobState.CANCELLED, message=job.error["message"])
        self.record(f"{job.kind}.cancelled", job=job.id, reason=reason, **fields)

    async def execute(
        self,
        device_id: str,
        command: str,
        params: Mapping[str, Any] | None = None,
        *,
        ctx: CallContext | None = None,
        wait_s: float | None = 30.0,
        notes: dict[str, Any] | None = None,
    ) -> Job:
        """:meth:`submit`, then wait up to ``wait_s`` for the job to finish.

        The returned job may still be running (or awaiting approval): check
        ``job.finished``.  When the caller has its own interactive approver
        and this call created the job, that approver is the one being asked,
        and the time a human takes to answer does not count against
        ``wait_s``.  A job that was handed back instead - the duplicate of a
        request still waiting, or the job of an earlier request with the same
        ``request_id`` - has an approval that belongs to whoever created it:
        this caller's approver is not asked, and the call returns after
        ``wait_s`` with the job as it then is.  ``notes`` is passed on to
        :meth:`submit`.
        """
        ctx = self._context(ctx)
        how: dict[str, Any] = {}
        job = await self.submit(device_id, command, params, ctx=ctx, notes=how)
        if notes is not None:
            notes.update(how)
        handed_back = how.get("duplicate_of_pending") or how.get("replayed")
        if ctx.approver is not None and not handed_back:
            await job.wait_decided(self.decision_wait_s)
        await job.wait(wait_s)
        return job

    @property
    def decision_wait_s(self) -> float:
        """The longest a caller with its own approver waits for an approval to be decided.

        The approval time-out plus a margin: the broker ends every request by
        then, so this bound only matters if something has gone wrong - and
        then the caller gets the job back, still pending, instead of hanging.
        """
        return self.policy.approval_timeout_s + _DECISION_MARGIN_S

    async def _run_command(self, job: Job, request: CommandRequest, decision: Decision) -> None:
        token = self.jobs.bind(job)
        fields = {"job": job.id, **self._audit_fields(request)}
        covered: str | None = None
        try:
            if decision.verdict is Verdict.CONFIRM:
                notes = await self.instrument_context(request)
                approval = ApprovalRequest.new(
                    kind="command",
                    title=request.label,
                    items=[self.approval_item(request, decision, instrument_notes=notes)],
                    actor=request.ctx.actor,
                    source=request.ctx.source,
                    job_id=job.id,
                    timeout_s=self.policy.approval_timeout_s,
                )
                job.approval_id = approval.id
                self.jobs.transition(job, JobState.PENDING_APPROVAL, message="waiting for a human to approve")
                self.record(
                    "approval.requested",
                    approval=approval.id,
                    digest=approval.digest,
                    reasons=list(decision.reasons),
                    **fields,
                )
                verdict = await self.approvals.request(
                    approval, approver=request.ctx.approver, trust=request.ctx.approver_trust
                )
                # An intent record: an approval that is not on record is not acted on.
                self.record(
                    "approval.granted",
                    intent=True,
                    approval=approval.id,
                    digest=approval.digest,
                    approver=verdict.approver,
                    channel=verdict.channel,
                    comment=verdict.comment or None,
                    **fields,
                )
                # What the approval covers: compared with what is about to run, in _perform.
                item = approval.items[0]
                covered = fingerprint(item.device_id, item.command, item.params)
                # Time has passed: the lab may have been stopped or an interlock opened.
                await self._admit(dataclasses.replace(request, dry_run=True))
            self.jobs.transition(job, JobState.QUEUED, message="")
            job.result = await self._perform(
                request, job, approved=decision.verdict is Verdict.CONFIRM, covered=covered
            )
        except asyncio.CancelledError as exc:
            stopped = self._stopped_by.pop(job.id, None) is not None
            reason = self._cancel_reasons.pop(job.id, None) or cancel_message(exc) or "cancelled"
            job.error = job.cancellation(reason, code="stopped" if stopped else "cancelled")
            self.jobs.transition(job, JobState.CANCELLED, message=job.error["message"])
            self.record("command.cancelled", reason=reason, device_stop=job.device_stop, **fields)
        except CommandStoppedError as exc:
            # The driver noticed that what it was waiting for was stopped from elsewhere: the
            # command did not fail, and the stop is what happened - nothing is stopped again.
            job.error = exc.to_dict()
            self.jobs.transition(job, JobState.CANCELLED, message=exc.message)
            self.record("command.cancelled", reason=exc.message, **fields)
        except _APPROVAL_ERRORS as exc:
            job.error = exc.to_dict()
            if isinstance(exc, ApprovalDeniedError):
                # The "no" covers the command on this device, not just these parameters.
                self.history.decline(
                    request.ctx,
                    [(request.device.id, request.spec.name)],
                    str(exc.details.get("approver", "a person")),
                )
            self.jobs.transition(job, JobState.DENIED, message=exc.message)
            self.record("approval.denied", error=exc.to_dict(), **fields)
        except Exception as exc:
            job.error = error_to_dict(exc)
            if not isinstance(exc, LabmuxError):
                log.exception("unexpected error in %s", request.label)
            self.jobs.transition(job, JobState.FAILED, message=job.error["message"])
            self.record("command.failed", error=job.error, **fields)
        else:
            self.jobs.transition(job, JobState.SUCCEEDED, message="")
            self.record("command.succeeded", result=_summarise(job.result), **fields)
        finally:
            self.jobs.unbind(token)

    def _history_key(self, request: CommandRequest) -> str:
        return self.history.key(request.ctx, request.device.id, request.spec.name, request.params)

    async def _perform(
        self, request: CommandRequest, job: Job, *, approved: bool = False, covered: str | None = None
    ) -> Any:
        """Step 7: take the device, check again, run the command.  Shared with protocols.

        A command that does not run to its end - it is cancelled while it
        runs, or it exceeds its time limit - ends with the driver's ``stop()``
        (see :meth:`_stop_cut_short`), sent while the device is still held.
        What its handler makes of being interrupted changes nothing about
        that: it may pass the interruption on, swallow it and return a
        result, or fail with an error of its own while it tidies up - the
        command was cut short, and its job ends as cancelled or timed out.
        Two kinds of cancelled command are the exception to the stop: one
        that only reads, because it started nothing that would need stopping,
        and one that nothing but the shutdown of the lab cancelled, because
        closing the software stops no device (see :meth:`close`).

        A job that has been asked to cancel starts no command, even if what
        was interrupted at that moment did not pass the request on.

        Three endings do not stop the device:

        * a request that only reads (its base and its effective risk are
          SAFE) and runs past its time limit fails with
          :class:`CommandTimeoutError` and nothing else - no ``stop()``, no
          cancellation of the job that holds the device, no error state.  A
          reading that times out must not end a two-hour incubation;
        * a command whose handler raises :class:`CommandStoppedError` - it
          noticed that what it waited for was stopped from elsewhere - ends
          as cancelled: the stop is what happened;
        * a command that a stop command of its own capability ended (see
          :meth:`_end_what_was_stopped`).

        What is handed to the driver is a copy of the request's parameters,
        taken after they have been compared once more with what was checked
        and, if a person was asked, with what that person was shown (see
        :meth:`_checked_params`).  A mismatch fails the job before anything
        is sent.

        :param approved: a person approved this very request.  Decides whether
            a confirmation that a state-dependent rule demands at the last
            moment is already covered (see :meth:`_recheck`).
        :param covered: fingerprint of the request as the approval showed it.
        """
        device, spec = request.device, request.spec
        # Whether the request is a reading is decided from the risk of its
        # actual parameters: a SAFE command that they escalate is an action.
        key = None if request.read_only or spec.stop else self._history_key(request)
        completed = False
        exclusive = not (request.read_only or spec.allowed_while_busy or spec.stop)
        lock = self._locks[device.id]
        # A command that waits for its device says for what (get_job), not just "queued".
        told_waiting = False
        if exclusive:
            holder = self._running.get(device.id)
            if lock.locked() and holder is not None and not request.in_protocol:
                what = holder.command or holder.title or holder.kind
                self.jobs.transition(
                    job,
                    job.state,
                    message=f"waiting for {device.id}: {holder.id} ({what}) holds it - wait for it or cancel it",
                )
                told_waiting = True
            try:
                async with asyncio.timeout(self.policy.busy_wait_s):
                    await lock.acquire()
            except TimeoutError:
                holder = self._running.get(device.id)
                what = f" with {holder.command} ({holder.id})" if holder else ""
                raise DeviceBusyError(
                    f"device {device.id!r} is busy{what}",
                    hint="Wait for that job to finish (get_job) or cancel it, then retry.",
                    details={"job_id": holder.id if holder else None},
                ) from None
            self._running[device.id] = job
            if device.state is DeviceState.IDLE:
                device.state = DeviceState.BUSY
                self.events.publish("device.state", {"device_id": device.id, "state": "busy"})
        try:
            # The request may have waited its turn: what admission saw can be gone.
            await self._recheck(request, approved=approved)
            if job.id in self._cancel_reasons:
                # Asked to give way while it waited - and whatever was interrupted
                # then (an approver, a driver's precheck, a reading in a protocol)
                # carried on as if nothing had happened.
                raise asyncio.CancelledError
            # What runs is what was checked, and what a person was shown.
            params = self._checked_params(request, covered)
            # An intent record: a command that acts is not sent unless it is on record first.
            # (A stop command goes ahead even if it cannot be recorded.)
            if request.in_protocol:
                self.record(
                    "command.started", intent=not spec.stop, job=job.id, **self._audit_fields(request)
                )
            else:
                self.record(
                    "command.started", intent=not spec.stop, job=job.id, device=device.id, command=spec.name
                )
            if not request.in_protocol:
                job.cancellable = spec.cancellable
            self.jobs.transition(job, JobState.RUNNING, message="" if told_waiting else None)
            if not (request.read_only or spec.stop):
                self._in_progress.setdefault(device.id, {})[job.id] = (job, request)
            if key is not None and request.in_protocol:
                # A single command was registered when its job was created (see submit).
                self.history.started(key, job.id)
            deadline = asyncio.timeout(spec.timeout_s)
            asked = _cancel_requests()
            failure: BaseException | None = None
            result: Any = None
            try:
                async with deadline:
                    result = await device.run_resolved(spec.name, params)
            except BaseException as exc:
                failure = exc
            # A command that was told to give way - its job cancelled, its time
            # limit reached - has not run to its end, whatever its handler made
            # of being interrupted: passed that on, swallowed it and returned,
            # or failed with an error of its own while it tidied up.
            cancelled = isinstance(failure, asyncio.CancelledError) or _cancel_requests() > asked
            timed_out = deadline.expired() and not cancelled
            if (
                (cancelled or timed_out)
                and isinstance(failure, Exception)
                and not isinstance(failure, TimeoutError)
            ):
                # Replaced below by what really ended the command; kept for whoever debugs the driver.
                log.warning("%s was cut short and then failed by itself: %r", request.label, failure)
            if cancelled:
                if not request.read_only and job.id not in self._let_go and job.id not in self._stopped_by:
                    await self._stop_cut_short(request, job, "was cancelled while running")
                raise failure if isinstance(failure, asyncio.CancelledError) else asyncio.CancelledError()
            if timed_out and request.read_only:
                # A reading that took too long: given up, and nothing else.  It started
                # nothing that would need stopping, and what runs on the device is left alone.
                raise CommandTimeoutError(
                    f"{request.label} did not finish within {spec.timeout_s:g} s and was given up; "
                    "it only reads, so nothing was stopped",
                    hint="Nothing on the instrument was changed or interrupted. Retry the reading; if "
                    "it keeps timing out, check the instrument's connection.",
                ) from None
            if timed_out:
                stop = await self._stop_cut_short(
                    request, job, f"exceeded its time limit of {spec.timeout_s:g} s"
                )
                if stop["outcome"] == "stopped":
                    stopped = "stop() was called on the device"
                    hint = (
                        "The instrument's state is uncertain. Read its properties before "
                        "doing anything else with it."
                    )
                else:
                    stopped = f"stop() also failed: {stop.get('error', 'the device is not connected')}"
                    hint = (
                        "The instrument did not confirm that it stopped and may still be running. "
                        "A person must check it now. Nothing that acts is sent to it until an operator "
                        f"has reconnected it ({_RECONNECT_HOW}); stop_device and emergency_stop still "
                        "reach it."
                    )
                raise _ActingTimeoutError(
                    f"{request.label} did not finish within {spec.timeout_s:g} s; {stopped}",
                    hint=hint + " Do not simply send the command again: it may have acted in part.",
                    details={"device_stop": stop, "outcome": "unknown"},
                ) from None
            if failure is None:
                completed = True
                if spec.stop:
                    self._end_what_was_stopped(request, job)
                return result
            if isinstance(failure, OutcomeUnknownError):
                raise self._outcome_unknown(request, failure) from failure
            if isinstance(failure, CommunicationError) and not isinstance(failure, CommandTimeoutError):
                device.state = DeviceState.ERROR
                failure.hint = _out_of_service(failure.hint or "")
                device.last_error = failure.to_dict()
            if isinstance(failure, CommandTimeoutError) and not (request.read_only or spec.stop):
                raise _acting_timeout(request.label, failure) from failure
            raise failure
        finally:
            running = self._in_progress.get(device.id)
            if running is not None and running.get(job.id, (None, None))[1] is request:
                del running[job.id]
            if key is not None:
                self.history.finished(key, job.id, completed)
            if exclusive:
                self._running.pop(device.id, None)
                if device.state is DeviceState.BUSY:
                    device.state = DeviceState.IDLE
                    self.events.publish("device.state", {"device_id": device.id, "state": "idle"})
                lock.release()

    def _outcome_unknown(self, request: CommandRequest, failure: OutcomeUnknownError) -> OutcomeUnknownError:
        """A command went out and its outcome is unknown: the device is taken out of service.

        As after a communication error, the device goes into the error state
        until an operator has checked it and reconnected it - and the job's
        error and the lab's status say in plain words why: the instrument may
        still be acting.  The driver's own hint is kept, ahead of the lab's.
        """
        device = request.device
        plain_words = (
            f"{device.id} may still be acting: whether {request.label} was carried out is unknown "
            f"({failure.message}). An operator must check the instrument before it is used again"
        )
        hint = (
            "Do not send the command again: it may already have acted. A person must look at the "
            "instrument now; nothing that acts is sent to it until an operator has checked it and "
            f"reconnected it ({_RECONNECT_HOW}). Its stop commands, stop_device and emergency_stop "
            "still reach it."
        )
        if failure.hint:
            # What the driver knows about its instrument (where its own stop button is) comes first.
            hint = f"{failure.hint} {hint}"
        details = {**failure.details, "device_state": "error"}
        device.state = DeviceState.ERROR
        device.last_error = OutcomeUnknownError(plain_words, hint=hint, details=details).to_dict()
        self._publish_safely("device.state", {"device_id": device.id, "state": device.state.value})
        return OutcomeUnknownError(plain_words, hint=hint, details=details)

    def _end_what_was_stopped(self, request: CommandRequest, stopper: Job) -> None:
        """A stop command succeeded: end the jobs whose process it stopped.

        A stop command ends the timed job it stops.  Every job running a
        command of the same capability on the device (``stop_shaking`` ends
        ``start_shaking(duration_s=600)``) is cancelled with the reason
        "<device>.<command> was stopped by <stop command> (job <id>)" and ends with error code
        ``"stopped"`` - not left to report progress on a shaker that stands
        still for the rest of its ten minutes and success at the end.  The
        device is not stopped a second time for it: the stop command was the
        stop.  A command that cannot otherwise be interrupted is ended all
        the same, as a stop of the device would end it.  Jobs running commands
        of other capabilities on the device are left alone, and so is a job
        that is already on its way out for another reason.  A capability that
        extends another counts as one with it: the stop command of the base
        ends a timed command that the extension adds, and the other way round
        (see :func:`_one_capability`).  The driver's own commands, which belong
        to no capability, count as one group: a stop command of the driver's
        own ends a timed command of the driver's own.

        What has not started is withdrawn the same way: a single command of
        the group that waits for the device (``QUEUED``: approved, or needing
        no approval) is cancelled with the reason "<device>.<command> was
        stopped by <stop command> (job <id>) before it started" and code
        ``"stopped"`` - otherwise "stop shaking" would be followed at once by
        the timed shake queued behind it.  A job still waiting for a
        person's approval is left alone: nobody has decided yet.
        """
        device, capability = request.device, request.spec.capability
        for job, running in list(self._in_progress.get(device.id, {}).values()):
            if (
                job is stopper
                or not _one_capability(device, running.spec.capability, capability)
                or job._task is None
                or job._task.done()
                or job.id in self._cancel_reasons
            ):
                continue
            reason = f"{running.label} was stopped by {request.spec.name} (job {stopper.id})"
            self._stopped_by[job.id] = reason
            self._cancel_reasons[job.id] = reason
            self._forced.add(job.id)  # also a step that could not otherwise be interrupted
            self._let_go.discard(job.id)
            job._task.cancel(reason)
        for job in self.jobs.active():
            spec = device.commands.get(job.command or "") if job.device_id == device.id else None
            if (
                spec is None
                or spec.stop
                or job is stopper
                or job.kind != "command"
                or job.state is not JobState.QUEUED
                or job.started_at is not None
                or not _one_capability(device, spec.capability, capability)
                or job._task is None
                or job._task.done()
                or job.id in self._cancel_reasons
            ):
                continue
            reason = (
                f"{device.id}.{job.command} was stopped by {request.spec.name} (job {stopper.id}) "
                "before it started"
            )
            self._stopped_by[job.id] = reason
            self._cancel_reasons[job.id] = reason
            self._let_go.discard(job.id)
            job._task.cancel(reason)

    async def cancel(self, job_id: str, *, ctx: CallContext | None = None) -> Job:
        """Cancel a job.  Idempotent for finished jobs.

        A job that is waiting (for approval, for a device) is withdrawn.  A
        running job is interrupted only if its command is cancellable;
        otherwise :class:`NotCancellableError` is raised and the caller must
        decide whether the situation warrants a stop.  A protocol ends at its
        current step: a cancellable step is interrupted, any other step
        finishes first - unless it has not begun and still waits for its
        device: then it is not started.  What the completed steps did is not
        undone.

        Interrupting a command that acts on hardware stops the instrument:
        before the device is released the lab calls the driver's ``stop()``
        and notes the outcome in the job (``error.details.device_stop``).  A
        device that does not confirm goes into the error state, and the job's
        error says so - a cancelled job is not by itself a stopped instrument.

        A job belongs to the session that created it.  A caller that comes
        with a context (``ctx``) cancels only jobs of its own session - unless
        it is an operator (``ctx.operator``).  Anybody else's job is refused
        with :class:`NotCancellableError`; what remains open to everyone is to
        *stop*: :meth:`stop_device` and :meth:`emergency_stop`.  Code that
        holds the lab itself and passes no context is not asked.

        Returns the job, which may still be on its way out (check
        ``job.finished``): the wait is bounded by ``stop_timeout_s`` for the
        command to give way plus as much for its device to confirm the stop.
        """
        self._require_loop("Lab.cancel()")
        anonymous = ctx is None
        ctx = self._context(ctx)
        job = self.jobs.get(job_id)
        if job.finished:
            return job
        if not anonymous and not ctx.operator and self.history.owner(ctx) != job.session:
            raise NotCancellableError(
                f"{job.id} belongs to another session; only that session or an operator can cancel it",
                hint="If what it is doing is unsafe, stop it: stop_device for the device concerned, "
                "or emergency_stop for the whole lab. Both are open to everyone and need no "
                "approval. Otherwise leave it alone, or ask the operator.",
            )
        if job.id in self._stopped_by:  # a stop command has ended it already; it is on its way out
            await job.wait(2 * self.policy.stop_timeout_s)
            return job
        if job.state is JobState.RUNNING and not job.cancellable:
            raise NotCancellableError(
                f"{job.id} is running {job.device_id}.{job.command}, which cannot be interrupted",
                hint="Wait for it to finish. If continuing is unsafe, use stop_device or emergency_stop.",
            )
        reason = f"cancelled by {ctx.actor}"
        self._cancel_reasons[job.id] = reason
        self._let_go.discard(job.id)
        if job._task is not None:
            job._task.cancel(reason)
        await job.wait(2 * self.policy.stop_timeout_s)
        return job

    async def _stop_cut_short(self, request: CommandRequest, job: Job, cause: str) -> dict[str, Any]:
        """Bring a device to its safe state because a command on it did not run to its end.

        This is where the lab keeps what ``Device.stop()`` promises - "called
        when a job is aborted" - whatever the driver's own handler did or did
        not do when it was interrupted.  :meth:`_perform` calls it while it
        still holds the device, so the stop is out before the next command
        gets its turn.

        The stop is seen through even if the job is cancelled again while it
        is under way, and it is bounded by ``stop_timeout_s``.  A device that
        does not confirm goes into the error state: nothing more is sent to
        it until an operator has looked at it and reconnected it.  The outcome
        is kept in ``job.device_stop`` and in the audit log.  Never raises.

        :param cause: how the command ended, completing "<device>.<command> ...".
        """
        device = request.device
        holder = self._running.get(device.id)
        if holder is not None and holder is not job and holder._task is not None and not holder._task.done():
            # The command that was cut short did not have the device to itself.
            # What the job holding the device was doing is about to be stopped
            # under it: that job must not carry on as if nothing had happened.
            self._cancel_reasons.setdefault(
                holder.id, f"device {device.id} was stopped: {request.label} {cause}"
            )
            self._forced.add(holder.id)
            self._let_go.discard(holder.id)
            holder._task.cancel(self._cancel_reasons[holder.id])
        stopping = asyncio.ensure_future(self._stop_one(device))
        while not stopping.done():
            try:
                await asyncio.wait([stopping])
            except asyncio.CancelledError:
                continue  # cancelled once more: the stop is seen through all the same
        if stopping.cancelled():  # the event loop itself is being torn down
            outcome: dict[str, Any] = {"outcome": "failed", "error": "the stop was interrupted"}
        else:
            outcome = stopping.result()
        if outcome["outcome"] == "failed":
            device.state = DeviceState.ERROR
            device.last_error = CommunicationError(
                f"{device.id} did not confirm its safe state after {request.label} {cause}: {outcome['error']}",
                hint="It may still be running. A person must check the instrument; an operator "
                f"reconnects it afterwards ({_RECONNECT_HOW}).",
            ).to_dict()
        job.device_stop = {"device_id": device.id, **outcome}
        self.record(
            "device.stopped",
            device=device.id,
            job=job.id,
            command=request.spec.name,
            cause=cause,
            reason=self._cancel_reasons.get(job.id),
            **outcome,
        )
        return job.device_stop

    # ------------------------------------------------------------------
    # stopping

    async def emergency_stop(self, reason: object = "", *, ctx: CallContext | None = None) -> dict[str, Any]:
        """Latch the lab in emergency stop and bring every device to its safe state.

        Nothing about the call can hold the stop back.  ``reason`` may be
        anything: it is reduced to one bounded, printable line, and nothing at
        all becomes "no reason given".  Setting the latch is the first thing
        that happens and the first that could fail - and it does not: a latch
        that cannot be saved still holds in memory.

        Everything after the latch runs in a task that belongs to the lab,
        not to the caller.  A caller that is cancelled while it waits - a
        client that gave up, a connection that closed - loses the reply, not
        the stop.  The sequence:

        1. every job is cancelled, including those in a step that would
           otherwise be allowed to finish;
        2. every device is told to stop - all of them at once, each with a
           time limit (``stop_timeout_s``), so that one unresponsive device
           cannot delay the others;
        3. the cancelled jobs are given up to ``stop_timeout_s`` to end.  A
           command that was interrupted while it acted on hardware ends with
           a ``stop()`` of its device (see :meth:`cancel`);
        4. a device that a job was still using when the device's ``stop()``
           returned is stopped once more: an interrupted command may have
           talked to the instrument after that first stop.  Not needed, and
           not done, where the job itself ended with a stop the device
           confirmed.

        The last word to an instrument is therefore a ``stop()``, and a
        driver must expect several in a row: for a device with a command in
        progress there are at least two.

        The summary lists what every device answered, the jobs that were
        cancelled and - under ``jobs_still_running`` - those of them that had
        not ended when it was written.  Only when every device accepted the
        stop - its ``stop()`` returned - and every job has ended does it say
        so, in ``message``: that every device accepted the stop, and that
        parts which were moving may still be coming to rest (a rotor that
        brakes, an arm that completes its deceleration), so the devices'
        properties are read before anyone reaches in - their ``state`` only
        says whether a job of the lab holds them.  A ``stop()`` that returned
        means the instrument took the stop, not that all of it is at rest.
        Safe to call repeatedly.

        Called on a lab object that does not operate the lab - one that was
        built but not started, while another process operates the lab - the
        stop is saved to the lab's state file but reaches nothing that runs;
        the summary's ``warning`` says so.
        """
        ctx = ctx if isinstance(ctx, CallContext) else _DEFAULT_CONTEXT
        text = _stop_reason(reason)
        if self._foreign_loop():
            # Called from another loop or thread: latched here and now, carried out on the
            # lab's own loop - a stop is never refused over where it came from.
            return await asyncio.wrap_future(self.emergency_stop_threadsafe(text, actor=ctx.actor))
        # In memory first: from here on nothing that acts is started.  The disk comes later.
        newly = self.estop.engage(text, ctx.actor, persist=False)
        return await self._emergency_stop_engaged(text, ctx, newly)

    async def _emergency_stop_engaged(self, text: str, ctx: CallContext, newly: bool) -> dict[str, Any]:
        """The emergency stop once its latch is set (in memory); runs on the lab's loop."""
        self._engaged_at_start = False  # from now on, this process has carried out a stop
        devices = list(self._devices.values())
        # The stop of every device is under way before anything waits for a disk: these
        # tasks get their turn before the record of the stop is written (the sequence's
        # first step) and before the cancelled jobs write theirs.
        first = {device.id: self._begin_stop(device) for device in devices}
        targets = [job for job in self.jobs.active() if job._task is not None and not job._task.done()]
        task = self._spawn_stop(self._emergency_stop(devices, targets, first, ctx, text, newly), devices)
        self._cancel_jobs(targets, "emergency stop")
        # Up to here nothing was awaited: the lab is latched, every device is being
        # stopped and every job is cancelled before anything else gets a turn.
        return await asyncio.shield(task)

    async def _emergency_stop(
        self,
        devices: list[Device],
        cancelled: list[Job],
        first: Mapping[str, asyncio.Task[None] | None],
        ctx: CallContext,
        text: str,
        newly: bool,
    ) -> dict[str, Any]:
        # Only now the disk: the latch file and the record of the stop.  Nothing on this
        # path may prevent the devices from being stopped - not a full disk, not a broken
        # audit log, not a misbehaving listener - so their failures are only reported.
        problems: list[str] = []
        if newly or self.estop.persist_error:
            self.estop.persist()
        if self.estop.persist_error:
            problems.append(f"the latch could not be saved to disk: {self.estop.persist_error}")
        self._record_safely(
            problems,
            "estop.engaged",
            actor=ctx.actor,
            source=ctx.source,
            session=ctx.session_id,
            reason=text,
            already_engaged=not newly,
        )
        self._publish_safely("estop.engaged", self.estop.to_dict())
        halt = await self._halt(devices, cancelled, first)
        failed = sorted(d for d, r in halt.devices.items() if r["outcome"] == "failed")
        unreachable = sorted(d for d, r in halt.devices.items() if r["outcome"] == "not_connected")
        self._record_safely(
            problems,
            "estop.completed",
            devices=halt.devices,
            cancelled_jobs=halt.cancelled,
            jobs_still_running=halt.still_running or None,
            stopped_again=halt.stopped_again or None,
        )
        summary: dict[str, Any] = {
            "emergency_stop": self.estop.to_dict(),
            "devices": halt.devices,
            "cancelled_jobs": halt.cancelled,
        }
        warnings: list[str] = []
        elsewhere = self._operated_elsewhere()
        if elsewhere is not None:
            warnings.append(elsewhere)
        if failed or unreachable:
            warnings.append(
                "NOT ALL DEVICES CONFIRMED A SAFE STATE: "
                + ", ".join(failed + unreachable)
                + ". A person must check them now and use the hardware emergency stop "
                "or power switch if needed."
            )
        if halt.still_running:
            summary["jobs_still_running"] = halt.still_running
            warnings.append(self._still_running(halt.still_running))
        if warnings:
            summary["warning"] = " ".join(warnings)
        elif self.estop.engaged:
            summary["message"] = f"{_ALL_ACCEPTED} The lab stays stopped until a human operator resets it."
        else:  # an operator was quicker than the stop
            summary["message"] = (
                f"{_ALL_ACCEPTED} The emergency stop was reset by an operator while it was being carried out."
            )
        if problems:
            summary["problems"] = problems
        return summary

    def _spawn_stop(
        self, sequence: Coroutine[Any, Any, dict[str, Any]], devices: Iterable[Device]
    ) -> asyncio.Task[dict[str, Any]]:
        """Carry out a stop sequence for ``devices`` in a task of the lab's own.

        The caller waits for it shielded: cancelling the caller cancels the
        wait, not the sequence.  :meth:`close` waits for these tasks before
        it disconnects anything, and until such a task has ended nothing new
        is started on its devices (see :meth:`_being_stopped`).
        """
        task = asyncio.get_running_loop().create_task(sequence, name="labmux:stop")
        self._stop_tasks[task] = frozenset(device.id for device in devices)
        task.add_done_callback(self._stop_ended)
        return task

    def _stop_ended(self, task: asyncio.Task[dict[str, Any]]) -> None:
        self._stop_tasks.pop(task, None)
        if not task.cancelled() and task.exception() is not None:
            # The caller may be gone; a stop that failed must not fail unnoticed.
            log.error("a stop sequence ended with an error", exc_info=task.exception())

    def _being_stopped(self, device: Device) -> bool:
        """Whether a stop sequence that includes ``device`` is still under way.

        A stop is not over when the device has answered its first ``stop()``:
        the jobs it cancelled are seen out, and the device may be stopped once
        more after them.  A command that started in between would have its
        device stopped under it without being told.
        """
        return any(device.id in ids and not task.done() for task, ids in self._stop_tasks.items())

    def _cancel_jobs(self, jobs: Sequence[Job], reason: str, *, spare: Collection[str] = ()) -> list[Job]:
        """Step 1 of a stop: cancel ``jobs`` for good; returns those that were still going.

        Forced: a step that would otherwise be allowed to finish is
        interrupted too - except in the jobs whose ids are in ``spare``.  Not
        a coroutine on purpose - between the decision to stop and the
        cancellation of the last job nothing else gets a turn.
        """
        cancelled: list[Job] = []
        for job in jobs:
            if job._task is None or job._task.done():
                continue
            self._cancel_reasons[job.id] = reason
            if job.id not in spare:
                self._forced.add(job.id)
            self._let_go.discard(job.id)
            # A stop of the device or of the lab is a stop of its own: whatever a stop command
            # was already ending ends with the stop of its device, as every job here does.
            self._stopped_by.pop(job.id, None)
            job._task.cancel(reason)
            cancelled.append(job)
        return cancelled

    async def _halt(
        self,
        devices: Sequence[Device],
        cancelled: Sequence[Job],
        first: Mapping[str, asyncio.Task[None] | None],
    ) -> _Halt:
        """Steps 2 to 4 of a stop: stop ``devices`` and see the ``cancelled`` jobs out.

        The sequence the emergency stop and :meth:`stop_device` share; see
        :meth:`emergency_stop` for its steps.  ``first``: the first stop of
        each device, already under way (see :meth:`_begin_stop`).  Never raises.
        """

        def running(job: Job) -> bool:
            return job._task is not None and not job._task.done()

        def stopped_it_itself(job: Job, device: Device) -> bool:
            # The job has ended, and the last thing it did to this device was a
            # stop() that the device confirmed (see _stop_cut_short).
            last = job.device_stop
            return (
                not running(job)
                and last is not None
                and last["device_id"] == device.id
                and last["outcome"] == "stopped"
            )

        # 2. Stop, noting for each device the jobs that outlived its stop().
        outlived: dict[str, list[Job]] = {}

        async def stop(device: Device) -> dict[str, Any]:
            outcome = await self._await_stop(device, first[device.id])
            outlived[device.id] = [job for job in cancelled if device.id in job.devices and running(job)]
            return outcome

        outcomes = dict(
            zip((d.id for d in devices), await asyncio.gather(*(stop(d) for d in devices)), strict=True)
        )
        # 3. Give the cancelled jobs time to end.
        tasks = [job._task for job in cancelled if job._task is not None and not job._task.done()]
        if tasks:
            await asyncio.wait(tasks, timeout=self.policy.stop_timeout_s)
        # 4. Whatever a job may have done to a device after its stop(): stop it
        #    again - unless that job ended with the stop itself.
        again = [
            device
            for device in devices
            if any(not stopped_it_itself(job, device) for job in outlived.get(device.id, ()))
        ]
        if again:
            second = await asyncio.gather(*(self._stop_one(d) for d in again))
            outcomes.update(zip((d.id for d in again), second, strict=True))
        return _Halt(
            devices=outcomes,
            cancelled=[job.id for job in cancelled],
            still_running=[job.id for job in cancelled if running(job)],
            stopped_again=[device.id for device in again],
        )

    def _still_running(self, job_ids: Sequence[str]) -> str:
        """The warning about cancelled jobs that have not ended."""
        jobs = [self.jobs.get(job_id) for job_id in job_ids]
        listing = ", ".join(
            f"{job.id} ({job.device_id}.{job.command})"
            if job.kind == "command"
            else f"{job.id} ({job.title})"
            for job in jobs
        )
        devices = ", ".join(sorted(set().union(*(job.devices for job in jobs)))) or "their devices"
        return (
            f"JOBS STILL RUNNING AFTER THE STOP: {listing}. They were cancelled but had not ended "
            f"after {self.policy.stop_timeout_s:g} s and may still be acting on {devices}. A person "
            "must check these devices now and use the hardware emergency stop or power switch "
            "if needed."
        )

    async def _stop_one(self, device: Device) -> dict[str, Any]:
        """Tell one device to reach its safe state; report what came of it.

        The driver's ``stop()`` runs in a task of its own and is given
        ``stop_timeout_s``.  Whatever it does with that - fail, give no
        answer, end in a cancellation of its own making, ignore that its time
        is up - this returns by then, and anything but a normal return is a
        stop the device did not confirm.  Raises nothing of the driver's.
        """
        return await self._await_stop(device, self._begin_stop(device))

    @staticmethod
    def _begin_stop(device: Device) -> asyncio.Task[None] | None:
        """Start the driver's ``stop()`` in a task of its own; ``None`` for a disconnected device.

        Not a coroutine: the task is created at once, and asyncio runs tasks
        in the order they were created - a stop begun here gets its first
        turn before whatever is scheduled after it.
        """
        if device.state is DeviceState.DISCONNECTED:
            return None

        async def stop() -> None:
            await device.stop()

        return asyncio.get_running_loop().create_task(stop(), name=f"labmux:stop:{device.id}")

    async def _await_stop(self, device: Device, stopping: asyncio.Task[None] | None) -> dict[str, Any]:
        """Wait, bounded by ``stop_timeout_s``, for a stop begun by :meth:`_begin_stop`; report it."""
        if stopping is None:
            if self._held_back_error(device) is not None:
                # Say why: labmux has not connected it since the lab started, so it sent it nothing.
                return {
                    "outcome": "not_connected",
                    "error": f"{_NOT_CONNECTED_LATCHED}; labmux has not connected it since the lab "
                    "started and could not stop it - check it at the instrument",
                }
            return {"outcome": "not_connected"}
        done, _ = await asyncio.wait([stopping], timeout=self.policy.stop_timeout_s)
        if not done:
            # It gets no more time.  Told to give way, it may or may not; the
            # lab does not wait to find out.
            stopping.add_done_callback(_outcome_seen)
            stopping.cancel()
            return {
                "outcome": "failed",
                "error": f"no confirmation within {self.policy.stop_timeout_s:g} s",
            }
        if stopping.cancelled():
            # stop() cancelled something of its own and let that escape -
            # before or after it told the instrument anything.
            return {"outcome": "failed", "error": "stop() was cancelled from within the driver"}
        error = stopping.exception()
        if error is not None:
            return {"outcome": "failed", "error": f"{type(error).__name__}: {error}"}
        return {"outcome": "stopped"}

    def _device_to_stop(self, device_id: object) -> Device:
        """The device a stop is meant for; if there is none, say how to stop without an id."""
        if isinstance(device_id, str) and device_id in self._devices:
            return self._devices[device_id]
        known = sorted(self._devices)
        if device_id is None or device_id == "":
            message = "no device id was given"
        else:
            message = f"no device with id {plain(repr(device_id), 80)}"
        close = (
            difflib.get_close_matches(device_id, known, n=3, cutoff=0.5) if isinstance(device_id, str) else []
        )
        raise UnknownDeviceError(
            message,
            hint=(f"Did you mean {' or '.join(repr(c) for c in close)}? " if close else "")
            + f"Devices in this lab: {', '.join(known) or '(none)'}. If something is unsafe and you "
            "are not sure which device to stop, use emergency_stop: it needs no device id and "
            "stops everything.",
        )

    async def stop_device(
        self, device_id: str, reason: object = "", *, ctx: CallContext | None = None
    ) -> dict[str, Any]:
        """Bring one device to its safe state and leave the rest of the lab running.

        Every unfinished job that still has the device ahead of it is
        cancelled (``Job.devices``): a command that is running on it, waiting
        for it, or waiting for a person's approval, and a protocol with a
        step on it that has not finished - a command, a wait on one of its
        properties, a reading.  A protocol ends as a whole, also when it is
        in a pause or busy with another device at this moment: otherwise it
        would come back and start the device again.  As with the emergency
        stop, a step that would otherwise be allowed to finish is interrupted
        - but not one that is under way on *another* device: nobody asked to
        stop that device, and a step that cannot be interrupted (an arm
        carrying a plate) is not cut short for it.  It finishes; the protocol
        ends after it and starts nothing more.  (A step on another device that
        can be interrupted is interrupted, and its device stopped, as when the
        protocol is cancelled.)  A protocol that is done with the device is
        left alone.

        Then the driver's ``stop()`` is called.  Like the emergency stop this
        needs no approval and is never held back, whatever state the lab is
        in; it follows the same sequence (see :meth:`emergency_stop`), limited
        to this device and its jobs, and it too is carried out even if the
        caller goes away.  The summary lists the cancelled jobs.  If the
        device did not accept the stop, or a cancelled job had not ended, it
        has a ``warning``.  ``outcome: "stopped"`` means that the device
        accepted the stop - parts that were moving may still be coming to
        rest: read the device's properties before anyone reaches in (its
        ``state`` only says whether a job of the lab holds it).  The
        ``stop_device`` tool adds those readings to what a model is told.

        Nothing is latched: the device accepts commands again once the stop
        has been carried out.  While it is under way, a command that would
        act on the device is refused (:class:`DeviceBusyError`): it could
        start after the first ``stop()`` and be stopped by the last.

        Only ``device_id`` is checked.  If it names no device of this lab,
        :class:`UnknownDeviceError` says which devices there are and that the
        emergency stop needs no id.  ``reason`` may be anything.
        """
        ctx = ctx if isinstance(ctx, CallContext) else _DEFAULT_CONTEXT
        if self._foreign_loop():
            # Carried out on the lab's own loop; a stop is never refused over where it came from.
            return await asyncio.wrap_future(
                self.call_threadsafe(self.stop_device(device_id, reason, ctx=ctx))
            )
        device = self._device_to_stop(device_id)
        # As in the emergency stop: the device's stop is under way before anything waits
        # for a disk, and the jobs are cancelled before anything else gets a turn.
        first = {device.id: self._begin_stop(device)}
        # Whatever its state - running, waiting for the device, waiting for a
        # person - and, should the two ever disagree, the job holding the device.
        holder = self._running.get(device.id)
        targets = [
            job
            for job in self.jobs.active()
            if (device.id in job.devices or job is holder) and job._task is not None and not job._task.done()
        ]
        # Nobody asked to stop any other device: a step that cannot be interrupted,
        # under way on another device, is not cut short and its device is not
        # stopped.  It finishes, and the job ends after it - it starts nothing more.
        elsewhere = {
            job.id
            for other, running in self._in_progress.items()
            if other != device.id
            for job, request in running.values()
            if not request.spec.cancellable
        }
        task = self._spawn_stop(
            self._stop_device(device, targets, first, ctx, _stop_reason(reason)), [device]
        )
        self._cancel_jobs(targets, f"device {device.id} was stopped by {ctx.actor}", spare=elsewhere)
        return await asyncio.shield(task)

    async def _stop_device(
        self,
        device: Device,
        cancelled: list[Job],
        first: Mapping[str, asyncio.Task[None] | None],
        ctx: CallContext,
        reason: str,
    ) -> dict[str, Any]:
        problems: list[str] = []
        self._record_safely(
            problems,
            "device.stop_requested",
            device=device.id,
            actor=ctx.actor,
            source=ctx.source,
            session=ctx.session_id,
            reason=reason,
        )
        halt = await self._halt([device], cancelled, first)
        outcome = halt.devices[device.id]
        self._record_safely(
            problems,
            "device.stopped",
            device=device.id,
            cancelled_jobs=halt.cancelled,
            jobs_still_running=halt.still_running or None,
            stopped_again=bool(halt.stopped_again) or None,
            **outcome,
        )
        summary: dict[str, Any] = {"device_id": device.id, **outcome, "cancelled_jobs": halt.cancelled}
        warnings: list[str] = []
        if outcome["outcome"] != "stopped":
            warnings.append(
                f"{device.id} DID NOT CONFIRM A SAFE STATE. A person must check it now; use "
                "emergency_stop or the instrument's own stop or power switch if in doubt."
            )
        if halt.still_running:
            summary["jobs_still_running"] = halt.still_running
            warnings.append(self._still_running(halt.still_running))
        if warnings:
            summary["warning"] = " ".join(warnings)
        if problems:
            summary["problems"] = problems
        return summary

    def _record_safely(self, problems: list[str], event: str, **fields: Any) -> None:
        try:
            self.audit.record(event, **fields)
        except Exception as exc:
            log.exception("could not write %s to the audit log", event)
            problems.append(f"the audit log could not be written ({event}): {type(exc).__name__}: {exc}")

    def record(self, event: str, *, intent: bool = False, **fields: Any) -> None:
        """Write one record to the audit log.

        Records of *intent* (a request about to be acted on) are mandatory:
        if one cannot be written, :class:`AuditError` is raised and the caller
        must not act.  Records of *outcomes* are best effort - the action has
        happened, and failing to note it must not leave a job hanging - so
        their failures are logged and collected in :attr:`warnings`.
        """
        try:
            self.audit.record(event, **fields)
        except Exception as exc:
            problem = f"audit log write failed ({event}): {type(exc).__name__}: {exc}"
            if intent:
                raise AuditError(
                    f"the audit log cannot be written, so nothing was executed: {type(exc).__name__}: {exc}",
                    hint="An operator must fix the audit log (disk full? permissions?) first.",
                ) from exc
            log.error(problem)
            if problem not in self.warnings:
                self.warnings.append(problem)

    def _publish_safely(self, event: str, data: dict[str, Any]) -> None:
        try:
            self.events.publish(event, data)
        except Exception:
            log.exception("could not publish %s", event)

    async def reset_emergency_stop(
        self, *, operator: str, note: str = ""
    ) -> dict[str, dict[str, Any] | None]:
        """Release the emergency-stop latch.  **For human operators only.**

        This method is deliberately not reachable from the model-facing tools.
        Front ends must call it only in response to a direct human action and
        must pass that human's identity as ``operator``.

        Releasing the latch does not cut a stop short.  One that is still
        being carried out is seen through, and until it is over no command
        that acts is started on its devices (:class:`DeviceBusyError`).

        Once the latch is released, the devices that :meth:`start` did not
        connect because the stop was engaged are connected, exactly as
        :meth:`start` would have connected them: all at once, each bounded by
        its connect time-out.  Returns ``{device id: error or None}`` for
        those devices - ``{}`` when there were none, or nothing to reset.  A
        device that fails to connect is left in the ``error`` state, its error
        is in the result and in :attr:`warnings`, and the reset stands: the
        operator fixes and reconnects that device (:meth:`connect_device`).
        If the call is cancelled while they connect, the devices not yet
        connected stay disconnected; the reset stands as well.  A
        :meth:`close` meanwhile waits for them to connect, then disconnects
        them.  A connect that is under way when the stop is engaged again
        is not interrupted: the stop reports that device as not connected.

        No release without a record: ``estop.reset`` is written to the audit
        log *before* the latch is released, and the latch file before the
        latch in memory.  If either cannot be written the latch stays engaged
        and the call fails - with :class:`AuditError` for the log, with
        :class:`LabmuxError` for the file.

        The lab must hold its state directory for this.  One that is not
        started takes the lock for the moment of the reset and reads the
        latch again under it; if another process operates the lab, the reset
        is refused with :class:`ConfigurationError` and has to be done there.
        """
        self._require_loop("Lab.reset_emergency_stop()")
        if not operator or not operator.strip():
            raise LabmuxError("resetting the emergency stop requires the operator's identity")
        borrowed = self._state_lock is not None and not self._state_lock.held
        if borrowed:
            self._take_state_dir()
        try:
            if not self.estop.engaged:
                return {}
            try:
                self.record("estop.reset", intent=True, actor=operator, note=note or None)
            except AuditError as exc:
                raise AuditError(
                    f"the emergency stop was not reset and stays engaged: {exc.message}", hint=exc.hint
                ) from exc
            try:
                self.estop.reset()
            except LabmuxError as exc:
                self.record("estop.reset_failed", actor=operator, error=exc.message)
                raise
            self._engaged_at_start = False
        finally:
            if borrowed:
                self._release_state_dir()
        self.events.publish("estop.reset", {"operator": operator})
        return await self._connect_held_back()

    async def _connect_held_back(self) -> dict[str, dict[str, Any] | None]:
        """After a reset: connect the devices :meth:`start` left out because of the stop."""
        devices = [d for d in self._devices.values() if d.id in self._held_back]
        self._held_back.clear()
        if not devices or not self._started or self._closing:
            return {}
        task = asyncio.get_running_loop().create_task(
            self._connect_after_reset(devices), name="labmux:connect-after-reset"
        )
        self._connecting_held_back = task
        try:
            return await task
        finally:
            if self._connecting_held_back is task:
                self._connecting_held_back = None

    async def _connect_after_reset(self, devices: list[Device]) -> dict[str, dict[str, Any] | None]:
        await asyncio.gather(*(self._connect_one(d) for d in devices))
        outcome = {d.id: d.last_error for d in devices}
        for device in devices:
            self._publish_safely("device.state", {"device_id": device.id, "state": device.state.value})
            error = outcome[device.id]
            if error:
                self._warn(
                    f"{_not_connected_after_reset(device.id)}{plain(str(error.get('message', '')), 500)}. "
                    f"An operator must fix it, then reconnect it ({_RECONNECT_HOW})."
                )
        self.record(
            "devices.connected",
            cause="estop.reset",
            devices={
                d.id: {
                    "state": d.state.value,
                    "identity": d.identity or None,
                    "error": (outcome[d.id] or {}).get("message"),
                }
                for d in devices
            },
        )
        return outcome

    # ------------------------------------------------------------------
    # the state directory: one lab, one process

    def _take_state_dir(self) -> None:
        """Take the lock on the state directory and read again what is kept there.

        Raises :class:`ConfigurationError` if another process operates this
        lab.  What the constructor read may be out of date by now - another
        process may have had the lab in between - so the latch is established
        again under the lock.  Then its file is written: from here on it is
        always there, engaged or not, and a missing one is an anomaly.  A lab
        without a state directory has nothing to take.  This is the first
        moment the lab creates anything on disk: the directory (``0700``) and
        its files (``0600``); building and describing a lab create nothing.
        A directory that others can write is reported as a warning (POSIX).
        """
        if self._state_lock is None or self._state_lock.held:
            return
        self._state_lock.acquire()  # creates the directory (0700) if it is not there
        exposed = exposure(self._state_lock.path.parent)
        if exposed:
            self._warn(exposed)
        self._restore_latch()
        self.estop.persist()
        if self.estop.persist_error:
            self._warn(
                f"The emergency-stop state cannot be saved in {self._state_lock.path.parent} "
                f"({self.estop.persist_error})"
                + ("." if self.estop.survives_restart else ": a stop would not survive a restart of labmux.")
            )

    def _release_state_dir(self) -> None:
        if self._state_lock is not None:
            self._state_lock.release()

    def _operated_elsewhere(self) -> str | None:
        """A warning for the summary of a stop, if another process operates this lab; else ``None``.

        For a lab that does not hold its state directory - built but not
        started, as a script may do to call :meth:`emergency_stop` - so that
        such a stop does not pass for one of the lab that is running.  It
        takes the lock for a moment to find out.
        """
        if self._state_lock is None or self._state_lock.held:
            return None
        try:
            self._state_lock.acquire()
        except ConfigurationError as exc:
            if "already being operated" not in exc.message:
                return None
            return (
                f"THIS LAB IS OPERATED BY ANOTHER LABMUX PROCESS ({exc.message}). That process does not "
                "see this emergency stop and goes on acting; its devices were not stopped. Engage the "
                "emergency stop there (its console or MCP endpoint), or use the instruments' own stop "
                "or power switches. Unless 'problems' says it could not be saved, the stop is in the "
                "lab's state file, and the lab comes up stopped the next time it is started."
            )
        except Exception:  # on the path of a stop: finding out must never be what fails
            log.exception("could not find out whether another process operates the lab")
            return None
        self._state_lock.release()
        return None

    def _restore_latch(self) -> None:
        """Establish the emergency-stop latch from its file, checked against the audit log.

        The file is read to fail safe (see :class:`EmergencyStop`); one that
        says the stop is engaged is believed.  A release is believed only if
        the audit log agrees, because the only way to release the stop is an
        operator's reset, and that writes ``estop.reset`` first.  So when the
        file is missing - an anomaly: the lab keeps it whether the stop is
        engaged or not - or says that the stop is released, and the newest of
        the log's ``estop.engaged`` / ``estop.reset`` / ``estop.reset_failed``
        records is not ``estop.reset``, the lab comes up stopped, with a
        warning.  That covers a file that somebody removed or rewrote, and a
        stop that could not be saved to the file when it was engaged.  A
        missing file and a log that cannot be read also mean stopped.  A lab
        that has never run - no file, nothing in the log - starts released,
        without a warning.
        """
        self.estop.load()
        if self.estop.engaged or self.state_dir is None:
            return
        missing = self.estop.file_missing
        file = self.state_dir / "estop.json"
        try:
            last = self.audit.last("estop.engaged", "estop.reset", "estop.reset_failed")
        except OSError as exc:
            if not missing:  # the file itself says released; the log could not be asked
                self._warn(
                    f"The audit log cannot be read ({type(exc).__name__}: {exc}), so it could not be "
                    f"checked that it agrees with the emergency-stop state file {file}, which says that "
                    "the stop is released."
                )
                return
            self.estop.restore("latch file missing, and the audit log cannot be read", "", None)
            self._warn(
                f"The emergency-stop state file {file} is missing and the audit log cannot be read "
                f"({type(exc).__name__}: {exc}), so the emergency stop is engaged to be safe. Only "
                "an operator can reset it."
            )
            return
        if last is not None and last.get("event") != "estop.reset":
            # A stop that no reset followed - or whose last reset failed - is still in force.
            engaged = last.get("event") == "estop.engaged"
            reason = str(last.get("reason") or "") if engaged else "its last reset failed"
            found = "latch file missing" if missing else "latch file says released"
            self.estop.restore(
                f"{found}; restored from the audit log" + (f": {reason}" if reason else ""),
                str(last.get("actor") or "") if engaged else "",
                _epoch(last.get("ts")) if engaged else None,
            )
            seen = (
                "is missing, although"
                if missing
                else "says that the emergency stop is released, but the stop could not be saved to it "
                "when it was engaged, or somebody changed it:"
            )
            self._warn(
                f"The emergency-stop state file {file} {seen} the audit log shows an emergency stop "
                f"that was never reset (record {last.get('seq')}). The stop is in force again; only an "
                "operator can reset it. Find out "
                + ("who removed the file." if missing else "what happened to the file.")
            )
        elif missing and (last is not None or self.audit.head["seq"] > 0):
            self._warn(
                f"The emergency-stop state file {file} is missing, although this lab has run before. "
                "The audit log shows no emergency stop in force, so the lab is not stopped. Find out "
                "who removed the file."
            )

    def _warn(self, problem: str) -> None:
        if problem not in self.warnings:
            self.warnings.append(problem)

    # ------------------------------------------------------------------
    # protocols (implemented in labmux.protocol to keep this file readable)

    async def run_protocol(
        self,
        steps: Sequence[Mapping[str, Any]],
        *,
        name: str = "protocol",
        ctx: CallContext | None = None,
        dry_run: bool = False,
        notes: dict[str, Any] | None = None,
    ) -> Job | dict[str, Any]:
        """Validate a multi-step protocol as a whole, get one approval, run it as one job.

        See :mod:`labmux.protocol` for the step format.  With ``dry_run=True``
        returns the validated plan instead of running it.  ``notes`` as for
        :meth:`submit`: an identical protocol of the same session that has
        not started yet is not stacked either.
        """
        from labmux.protocol import run_protocol

        self._require_loop("Lab.run_protocol()")
        return await run_protocol(
            self, steps, name=name, ctx=self._context(ctx), dry_run=dry_run, notes=notes
        )


class _LatchedNotConnectedError(DeviceNotConnectedError):
    """A device held back by the emergency stop: the same code, but retrying cannot help.

    Only a person's reset of the stop connects it (see :meth:`Lab.start`).
    """

    retryable = False


class _ActingTimeoutError(CommandTimeoutError):
    """A command that acts ran out of time: the same code, but not retryable as it is.

    The request may have reached the instrument; sending it again could act
    twice.  (A reading that times out keeps the ordinary, retryable error.)
    """

    retryable = False


def _acting_timeout(label: str, failure: CommandTimeoutError) -> CommandTimeoutError:
    """What a model is told when a command that acts timed out in its driver or transport."""
    if isinstance(failure, _ActingTimeoutError):
        return failure
    return _ActingTimeoutError(
        failure.message,
        hint="After a time-out the state of the instrument is unknown: the command may have reached "
        f"it and acted, in part or in full. Read the state of {label.split('.')[0]} back before "
        "deciding whether to send it again; do not simply repeat it."
        + (f" ({failure.hint})" if failure.hint else ""),
        details={**failure.details, "outcome": "unknown"},
    )


def _one_capability(device: Device, first: str | None, second: str | None) -> bool:
    """Whether two members of ``device`` belong to one capability as the device implements it.

    The same capability, or one that extends the other: ``stop_shaking``,
    declared by a capability, stops the timed command that a capability
    extending it adds.  ``None`` - the driver's own members - is a group of
    its own.  Capabilities added at run time (``add_capability``) declare no
    lineage: for them only the same id counts.
    """
    if first == second:
        return True
    if first is None or second is None:
        return False
    known = class_interface(type(device)).capabilities
    return (first in known and second in known[first].extends) or (
        second in known and first in known[second].extends
    )


def _task_cancel_message(task: asyncio.Task[Any]) -> str:
    """The message of the cancellation a task ended with, if it ended with one."""
    if not task.cancelled():
        return ""
    try:
        task.result()
    except asyncio.CancelledError as exc:
        return cancel_message(exc)
    return ""


def _epoch(timestamp: object) -> float | None:
    """An audit record's ``ts`` as seconds since the epoch, if it is a timestamp."""
    from datetime import datetime

    try:
        return datetime.fromisoformat(str(timestamp)).timestamp()
    except (ValueError, OverflowError):
        return None


def _mb(size: int) -> str:
    """Bytes as megabytes for a message: ``"3.2"``, ``"32"``."""
    return f"{round(size / (1024 * 1024), 1):g}"


def _summarise(value: Any, limit: int = 2000) -> Any:
    """Keep audit records bounded: large results are replaced by a note of their size."""
    import json

    try:
        text = json.dumps(value)
    except (TypeError, ValueError, RecursionError):
        try:
            return repr(value)[:limit]
        except RecursionError:  # the audit serialiser bounds depth itself; this is only the size
            return f"<{type(value).__name__} nested too deeply>"
    if len(text) <= limit:
        return value
    return {"truncated": True, "bytes": len(text), "head": text[:200]}
