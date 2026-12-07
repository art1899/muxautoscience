"""The agent loop: one conversation between a person and the lab, with a model in between.

The model proposes, this loop disposes.  A reply of the model is a request -
"run these tools" - and nothing more; whether and how a request reaches an
instrument is decided here and, below this module, by the lab's safety
pipeline.  The loop is deliberately small and strict, because it sits next to
real hardware:

1. Tools run only when a reply stopped *for* tool calls.  A reply that was cut
   off, refused, failed, or ended in a way this code does not know runs
   nothing, whatever it contains.
2. The calls of one reply run one at a time, in the order given - the lab is
   physical and order matters.  When a call fails, the rest of that reply is
   not run: each remaining call is answered with an error that says so, and
   the model decides again with the failure in front of it.  (A failed
   aspirate must not be followed by a blind dispense.)  The same holds for
   the *actions* after a call whose job has not ended when the call returns -
   it waits for a human's approval, or it is still under way: run now, they
   would overtake it at the bench.  Reads and requests to stop still run.
3. Every call goes through ``Toolset.call`` with the identity of this
   conversation and the tool-call id as the lab's idempotency key, so a call
   that is delivered twice acts once.
4. Arguments are passed on exactly as the model gave them.  Checking them is
   the toolset's job; "repairing" them is nobody's.
5. A turn has limits (:class:`AgentLimits`).  When one is reached, what was
   not run is answered as such, the turn ends, and the person decides.  Two
   refusals end the turn in the same way, because they are about the lab or
   the session and not about the call: the lab is shutting down
   (``shutting_down``), or it has stopped looking at this conversation's
   requests for a while (``rate_limited`` with ``details.scope ==
   "refusals"``).  Tool results themselves are passed on unchanged.
6. A turn can be interrupted at any point - the person stops listening, the
   task is cancelled.  The conversation stays usable: every open call gets an
   answer that says what is and is not known.  Interrupting cancels nothing
   in the lab: jobs belong to the lab and keep running.
7. A reply that did not complete ends the turn with a notice that says what
   happened; the next turn works.
8. What the person asked is written to the lab's audit log, next to what was
   done about it.  What the model said is not.
9. One turn at a time.
10. The loop cannot approve anything.  It hands the front end's ``approver``
    - a channel to a human - to the lab, says with every call how far that
    channel is to be trusted, and never answers on its behalf.

Two things go beyond the letter of rule 2, both in favour of stopping.  A
request to stop - ``emergency_stop``, ``stop_device``, ``cancel_job``, a
device's own stop command - is never withheld: not because an earlier call
failed, not because a limit was reached.  And an ``emergency_stop`` runs
before the other calls of its reply, so that it cannot be left waiting behind
a call that waits for a human or a slow instrument.  Once begun, a stop is
carried through even if the turn is interrupted.

One thing the loop says itself, whatever the model goes on to say.  When the
lab's answer to a call tells that an instrument did not confirm its safe state
(``... DID NOT CONFIRM A SAFE STATE``, or an ``error.details.device_stop`` that
is not a confirmed stop), an error notice with the lab's own words, unchanged,
follows the result of that call.  A front end shows it where it cannot be
missed; the result itself is passed on whole in any case.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import json
import logging
import uuid
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal

from labmux.agent.backend import STOP_REASONS, ModelBackend, ModelReply, ToolCall, ToolOutcome, redact
from labmux.context import Approver, CallContext
from labmux.errors import ConfigurationError, InvalidParametersError, LabmuxError, error_to_dict
from labmux.jobs import Job, JobState
from labmux.tools import ToolResult, Toolset, ToolSpec

__all__ = [
    "DEFAULT_LIMITS",
    "Agent",
    "AgentBusyError",
    "AgentEvent",
    "AgentLimits",
    "Notice",
    "ReplyDiscarded",
    "TextDelta",
    "ThinkingDelta",
    "ToolFinished",
    "ToolStarted",
    "TurnFinished",
]

log = logging.getLogger(__name__)

#: Longest user message kept in the audit log; longer ones are cut and their length noted.
MAX_RECORDED_CHARS = 2000

_STOP_TOOLS = ("stop_device", "cancel_job")
#: The toolset's tools whose ``dry_run`` only checks a request.  Anywhere else - a device command
#: offered as a tool of its own, say - a parameter of that name is an ordinary parameter.
_DRY_RUN_TOOLS = frozenset({"execute_command", "run_protocol"})
_EXPANDED_SEPARATOR = "__"
#: How the lab says that an instrument did not confirm its safe state.  It says it in capitals so
#: that nobody reads past it; :func:`_stop_alert` makes sure nobody can.
_NOT_CONFIRMED = ("DID NOT CONFIRM A SAFE STATE", "NOT ALL DEVICES CONFIRMED A SAFE STATE")
#: Failures the lab itself calls temporary without anything having been started ("the device is
#: being stopped", "the device is busy with ..."): making the call again is what its hint says.
_TRY_AGAIN = frozenset({"device_busy"})
#: The fields of a :class:`ModelReply` the loop reads, and what they must be.  A backend's reply is
#: checked against this, not taken on trust.
_REPLY_FIELDS: tuple[tuple[str, type | tuple[type, ...]], ...] = (
    ("text", str),
    ("detail", str),
    ("model", str),
    ("tool_calls", (list, tuple)),
    ("usage", Mapping),
)


# -- events ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class AgentEvent:
    """Something that happened during a turn.  Front ends render these; the web console sends them as JSON."""

    type: ClassVar[str] = "event"

    def to_dict(self) -> dict[str, Any]:
        """A JSON-compatible dict: the ``type`` and the event's fields."""
        fields = {f.name: getattr(self, f.name) for f in dataclasses.fields(self)}
        return {"type": self.type, **fields}


@dataclass(frozen=True)
class TextDelta(AgentEvent):
    """The next piece of what the model says."""

    type: ClassVar[str] = "text_delta"
    text: str


@dataclass(frozen=True)
class ThinkingDelta(AgentEvent):
    """The next piece of the model's reasoning, where the provider shows it."""

    type: ClassVar[str] = "thinking_delta"
    text: str


@dataclass(frozen=True)
class ReplyDiscarded(AgentEvent):
    """What was streamed for the current reply is void: it failed, or the model is being asked again."""

    type: ClassVar[str] = "reply_discarded"
    reason: str


@dataclass(frozen=True)
class ToolStarted(AgentEvent):
    """A tool call is being handed to the lab."""

    type: ClassVar[str] = "tool_started"
    call_id: str
    name: str
    arguments: Any


@dataclass(frozen=True)
class ToolFinished(AgentEvent):
    """A tool call has its outcome.

    ``data`` is ``ToolResult.data``.  A call that was not run at all (skipped
    after a failure, refused by a limit) also finishes - with an error that
    says why - but never starts.
    """

    type: ClassVar[str] = "tool_finished"
    call_id: str
    name: str
    is_error: bool
    data: dict[str, Any]


@dataclass(frozen=True)
class Notice(AgentEvent):
    """Something the person must be told that the model did not say: a limit, a refusal, a cut-off, an error."""

    type: ClassVar[str] = "notice"
    level: Literal["info", "warning", "error"]
    text: str


@dataclass(frozen=True)
class TurnFinished(AgentEvent):
    """The turn is over and the person has the floor again.  Always the last event of a turn.

    ``stop`` is how the last reply ended (``end``, ``max_tokens``,
    ``refusal``, ``context_full``, ``error``) or ``limit`` when the loop
    itself ended the turn.  ``usage`` adds up the token counts of the turn.
    """

    type: ClassVar[str] = "turn_finished"
    stop: str
    usage: dict[str, int]
    model: str


# -- limits ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class AgentLimits:
    """How much a model may do in one user turn before control returns to the person.

    The limits are a brake on a model that has lost the plot, not a safety
    mechanism in themselves - that is the lab's policy.  Requests to stop are
    counted but never refused.
    """

    #: Tool calls of any kind.
    max_tool_calls_per_turn: int = 50
    #: Tool calls that are not read-only (``ToolSpec.read_only`` is false), dry runs excluded -
    #: the ``dry_run`` of ``execute_command`` and ``run_protocol``; a device command's own
    #: parameter of that name is no dry run.
    max_actions_per_turn: int = 25
    #: The same call failing the same way this many times in a row ends the turn.  A call the
    #: lab turned away because its device is busy or being stopped (``device_busy``: nothing was
    #: started, and the lab says to try again) is not counted; the other two limits bound it.
    max_repeated_failures: int = 3

    def __post_init__(self) -> None:
        if self.max_tool_calls_per_turn < 0 or self.max_actions_per_turn < 0:
            raise ConfigurationError(
                "the limits on tool calls and actions per turn cannot be negative",
                hint="Use 0 to allow none, or a positive number.",
            )
        if self.max_repeated_failures < 1:
            raise ConfigurationError(
                "max_repeated_failures must be at least 1",
                hint="1 ends the turn at the first failure; the default is 3.",
            )


DEFAULT_LIMITS = AgentLimits()


class AgentBusyError(LabmuxError):
    """The agent is in the middle of a turn; it takes one at a time."""

    code = "agent_busy"
    retryable = True


class _ConversationClosedError(LabmuxError):
    """The conversation was closed while a turn was in progress; raised to the consumer of that turn."""

    code = "conversation_closed"


# -- the loop --------------------------------------------------------------------------------------


@dataclass
class _Turn:
    """What the loop knows about the turn in progress - also what is needed to wind it up if interrupted."""

    phase: Literal["idle", "model", "tools", "settled"] = "idle"
    #: The calls of the reply being worked on, and the outcomes they have so far.
    calls: list[ToolCall] = field(default_factory=list)
    outcomes: dict[str, ToolOutcome] = field(default_factory=dict)
    #: The call that is inside ``Toolset.call`` right now.
    in_flight: str | None = None
    #: Requests to stop that were begun for this reply, by call id.
    stops: dict[str, asyncio.Task[ToolResult]] = field(default_factory=dict)
    #: The calls of this reply that were answered without being run.
    refused: list[ToolCall] = field(default_factory=list)
    #: What the lab said about instruments that may not be safe and no consumer was shown yet.
    alerts: list[str] = field(default_factory=list)
    #: The model call in progress.
    generating: asyncio.Task[ModelReply] | None = None
    tool_calls_run: int = 0
    actions_run: int = 0
    #: Per call (name and arguments): how it failed last, and how many times in a row.
    failures: dict[str, tuple[str, int]] = field(default_factory=dict)
    #: Set when a limit was reached: the sentence that says which.
    limit: str = ""
    usage: dict[str, int] = field(default_factory=dict)
    model: str = ""
    #: The turn was wound up from outside (interrupted, or the agent was closed).
    dead: bool = False


class _QueueSink:
    """Turns what a backend streams into events for the consumer of the turn."""

    def __init__(self, queue: asyncio.Queue[AgentEvent | None]) -> None:
        self._queue = queue

    def text(self, delta: str) -> None:
        self._queue.put_nowait(TextDelta(delta))

    def thinking(self, delta: str) -> None:
        self._queue.put_nowait(ThinkingDelta(delta))

    def discard(self, reason: str) -> None:
        self._queue.put_nowait(ReplyDiscarded(reason))


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _error_outcome(asked: ToolCall, code: str, message: str, hint: str) -> tuple[ToolOutcome, dict[str, Any]]:
    """The answer to a call that was not carried out, in the shape of the toolset's own errors."""
    data = {"error": {"code": code, "message": message, "retryable": False, "hint": hint}}
    return ToolOutcome(asked.id, json.dumps(data, separators=(",", ":")), is_error=True), data


def _signature(asked: ToolCall) -> str:
    """What makes two calls "the same call" for the count of repeated failures.

    The arguments are the model's and may be nested deeper than the JSON
    encoder goes (on Python 3.11 about 1000 levels): they are cut to a bounded
    depth first (:func:`labmux.schema.json_safe`), so that writing the
    signature can never end the turn.  Two calls that differ only below that
    depth count as the same.
    """
    from labmux.schema import json_safe

    try:
        return json.dumps(json_safe([asked.name, asked.arguments]), sort_keys=True, default=repr)
    except (TypeError, ValueError, RecursionError):
        return f"{asked.name}:{type(asked.arguments).__name__}"


def _ends_the_turn(error: Mapping[str, Any]) -> str:
    """Why a refusal means that no further call of this turn can succeed, or ``""``.

    Two refusals are about the lab or the session as a whole, not about the
    call: the lab is closing (``shutting_down``: it takes no new request), or
    it has stopped looking at this session's requests for a while because too
    many were refused (``rate_limited`` with ``details.scope == "refusals"``).
    Asking again in the same turn only adds refusals; the person gets the floor.
    A request to stop is still carried out in both cases - the lab never
    refuses one, and the loop never withholds one.
    """
    code = error.get("code")
    if code == "shutting_down":
        return "the lab is shutting down and takes no new requests"
    details = error.get("details")
    if code == "rate_limited" and isinstance(details, Mapping) and details.get("scope") == "refusals":
        wait = details.get("retry_after_s")
        later = (
            f" for about {wait} s" if isinstance(wait, (int, float)) and not isinstance(wait, bool) else ""
        )
        return f"the lab does not look at this conversation's requests{later}, because too many were refused"
    return ""


def _label(asked: ToolCall) -> str:
    return f"{asked.name} ({asked.id})"


def _stop_alert(asked: ToolCall, data: object) -> str:
    """What a tool result says about instruments that may not be in their safe state, or ``""``.

    The lab's own words, whole and unchanged, plus every ``device_stop`` entry
    (``error.details.device_stop`` of an interrupted command) that is not a
    confirmed stop.  The loop turns this into a notice of its own: what the
    model makes of the result must not decide whether a person hears of it.
    """
    said: list[str] = []
    stops: list[str] = []
    stack: list[object] = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if any(mark in item for mark in _NOT_CONFIRMED) and item not in said:
                said.append(item)
        elif isinstance(item, Mapping):
            stop = item.get("device_stop")
            if isinstance(stop, Mapping) and stop.get("outcome") != "stopped":
                entry = json.dumps(stop, sort_keys=True, default=repr)
                if entry not in stops:
                    stops.append(entry)
            stack.extend(reversed(list(item.values())))
        elif isinstance(item, (list, tuple)):
            stack.extend(reversed(item))
    if not said and not stops:
        return ""
    parts = ["AN INSTRUMENT MAY NOT BE IN ITS SAFE STATE.", f"The lab's answer to {_label(asked)}:", *said]
    if stops:
        parts.append(f"Stop not confirmed: {'; '.join(stops)}.")
    parts.append("A person must check the instrument now.")
    return " ".join(parts)


class Agent:
    """One conversation between a person and the lab, through a model.

    :param toolset: the lab as the model sees it.
    :param backend: the model (a fresh, unstarted :class:`~labmux.agent.backend.ModelBackend`).
    :param actor: who the lab is told is asking.  Default: ``model:<the backend's model name>``.
    :param source: the front end this conversation runs in (``chat``, ``web``, ...).
    :param session_id: identifies the conversation in the audit log and scopes
        the idempotency keys.  Default: a new random id.  Pass your own only
        if tool-call ids can never repeat within it.
    :param approver: the front end's channel to a human, for requests that
        need approval.  The agent passes it to the lab and never calls it.
        The lab cancels the coroutine when the job it asks about is cancelled
        or stopped; it must let ``CancelledError`` pass.
    :param approver_trust: how far that channel can be trusted to have put the
        question to a person; see :class:`~labmux.context.CallContext`.  The
        default is the careful one, ``"client"``: the lab lets such a channel
        approve only up to the risk its policy allows, and anything above
        waits for the operator console.  Only a front end that is itself
        labmux's own, authenticated prompt passes ``"operator"``.  The agent
        hands the value to the lab with every call and never relies on the
        lab's default.
    :param limits: how much the model may do in one turn.
    :param extra_instructions: appended to the lab's instructions for the model.
    :param record_messages: write each user message to the lab's audit log.

    Use::

        agent = Agent(toolset, backend, approver=ask_the_person)
        await agent.start()
        async with contextlib.aclosing(agent.ask("Heat the plate to 37 degC.")) as events:
            async for event in events:
                ...
        await agent.close()

    ``aclosing`` matters when the consumer may leave early (a closed window,
    an exception while rendering): it winds the turn up at once instead of
    whenever the generator happens to be collected.
    """

    def __init__(
        self,
        toolset: Toolset,
        backend: ModelBackend,
        *,
        actor: str | None = None,
        source: str = "chat",
        session_id: str | None = None,
        approver: Approver | None = None,
        approver_trust: Literal["operator", "client"] = "client",
        limits: AgentLimits = DEFAULT_LIMITS,
        extra_instructions: str = "",
        record_messages: bool = True,
    ) -> None:
        if approver_trust not in ("operator", "client"):
            raise ConfigurationError(
                f"approver_trust must be 'operator' or 'client', not {approver_trust!r}",
                hint="Use 'operator' only for labmux's own prompt, answered by a person it knows; "
                "'client' for every other channel.",
            )
        self.toolset = toolset
        self.backend = backend
        self.actor = actor or f"model:{backend.model or backend.name}"
        self.source = source
        self.session_id = session_id or f"chat-{uuid.uuid4().hex[:12]}"
        self.approver = approver
        self.approver_trust: Literal["operator", "client"] = approver_trust
        self.limits = limits
        self.extra_instructions = extra_instructions
        self.record_messages = record_messages
        self._started = False
        self._closed = False
        self._specs: dict[str, ToolSpec] = {}
        self._early_notes: list[str] = []
        self._notices: list[Notice] = []
        self._seen_ids: set[str] = set()
        self._current: _Turn | None = None
        self._background: set[asyncio.Task[ToolResult]] = set()
        self._closing: asyncio.Future[None] | None = None

    # -- life cycle --------------------------------------------------------------------------------

    @property
    def busy(self) -> bool:
        """True while a turn is in progress."""
        return self._current is not None

    async def start(self) -> None:
        """Give the model the lab's instructions and tools.  Call once before the first :meth:`ask`."""
        if self._started:
            return
        if self._closed:
            raise LabmuxError(
                "this conversation is closed", hint="Create a new Agent for a new conversation."
            )
        system = self.toolset.instructions()
        if self.extra_instructions.strip():
            system = f"{system}\n\n{self.extra_instructions.strip()}"
        specs = self.toolset.specs()
        await self.backend.start(system=system, tools=specs)
        self._specs = {spec.name: spec for spec in specs}
        self._started = True
        notes, self._early_notes = self._early_notes, []
        for text in notes:
            self.backend.add_note(text)

    async def close(self) -> None:
        """End the conversation.  Safe to call twice.

        A turn that is still in progress is wound up as if it had been
        interrupted: no further call of it is started, and whoever consumes
        its events gets a :class:`~labmux.errors.LabmuxError` instead of the
        next one.  Requests to stop that are still being carried out are
        waited for.  Jobs in the lab are not touched.

        The closing is carried through even if the caller stops waiting for
        it (a shutdown with a time limit): a stop is never cancelled for it,
        and a second ``close()`` waits for the first one to be done.
        """
        if self._closing is None:
            self._closed = True
            self._closing = asyncio.ensure_future(self._shut_down())
        await asyncio.shield(self._closing)

    async def _shut_down(self) -> None:
        turn = self._current
        if turn is not None:
            if turn.generating is not None and not turn.generating.done():
                turn.generating.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await turn.generating
            self._wind_up(turn, "interrupted")
        while stopping := [task for task in self._background if not task.done()]:
            # asyncio.wait, not gather: it never cancels what it waits for.
            await asyncio.wait(stopping)
        if self._started:
            await self.backend.close()

    def note(self, text: str) -> None:
        """Tell the model about something on the operator's side ("The emergency stop was engaged.").

        The note reaches the model with its next request.  It may be called at
        any time, also during a turn; after :meth:`close` it does nothing.
        """
        if self._closed or not text.strip():
            return
        if self._started:
            self.backend.add_note(text)
        else:
            self._early_notes.append(text)

    def take_notices(self) -> list[Notice]:
        """Notices that could not be delivered because the turn they belong to was interrupted.

        A front end that has just interrupted a turn calls this to tell the
        person what was in progress - and once more after :meth:`close`,
        which waits for stops that were still being carried out: if one of
        them left an instrument that did not confirm its safe state, this is
        where it says so.  Notices not taken are delivered with the next event
        of a turn in progress, or at the start of the next turn.
        """
        notices, self._notices = self._notices, []
        return notices

    # -- a turn ------------------------------------------------------------------------------------

    def ask(self, text: str) -> AsyncGenerator[AgentEvent, None]:
        """Take one turn: give the model what the person typed and follow it until it is done.

        Returns an async generator of :class:`AgentEvent`; the last one is
        always :class:`TurnFinished`.  Raises :class:`AgentBusyError` if a
        turn is already in progress - here, or at the first event if another
        turn began in between.
        """
        self._check_ready(text)
        return self._turn(text)

    def _check_ready(self, text: str) -> None:
        if self._closed:
            raise LabmuxError(
                "this conversation is closed", hint="Create a new Agent for a new conversation."
            )
        if not self._started:
            raise LabmuxError(
                "the agent has not been started", hint="Await agent.start() before the first ask()."
            )
        if self._current is not None:
            raise AgentBusyError(
                "a turn is still in progress: the agent takes one turn at a time",
                hint="Wait for the turn to finish, or interrupt it by closing its event stream, then ask again.",
            )
        if not text.strip():
            raise InvalidParametersError("the message is empty", hint="Type what you want the lab to do.")

    async def _turn(self, text: str) -> AsyncGenerator[AgentEvent, None]:
        self._check_ready(text)  # again: ask() may have been called a while ago
        turn = _Turn()
        self._current = turn
        try:
            # What an interrupted turn left behind comes first, so that the person reads it
            # before anything new happens.
            while self._notices:
                yield self._notices.pop(0)
                self._still_open(turn)
            self._answer_leftovers(turn)
            if self.record_messages:
                self._record_message(text)
            self.backend.add_user_text(text)
            turn.phase = "model"
            while True:
                # -- one reply of the model, streamed to the consumer as it arrives
                queue, generating = self._generate(turn)
                try:
                    while (event := await queue.get()) is not None:
                        yield event
                        self._still_open(turn)
                        # A stop left behind by an interrupted turn may end at any moment; what it
                        # says about an unsafe instrument is not held back until the next turn.
                        while self._notices:
                            yield self._notices.pop(0)
                            self._still_open(turn)
                finally:
                    if not generating.done():
                        generating.cancel()
                    # The backend must have let go of its history before anyone touches it again.
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await generating
                self._still_open(turn)
                closing = self._judge(turn, generating)
                turn.generating = None
                if closing is not None:
                    turn.phase = "settled"
                    while self._notices:
                        yield self._notices.pop(0)
                        self._still_open(turn)
                    for event in closing:
                        yield event
                    return
                # -- the reply stopped for tool calls: run them
                turn.phase = "tools"
                async with contextlib.aclosing(self._run_calls(turn)) as running:
                    async for event in running:
                        yield event
                        self._still_open(turn)
                        while self._notices:
                            yield self._notices.pop(0)
                            self._still_open(turn)
                self.backend.add_tool_results([turn.outcomes[asked.id] for asked in turn.calls])
                refused = turn.refused
                turn.calls, turn.outcomes, turn.stops, turn.refused = [], {}, {}, []
                if turn.limit:
                    turn.phase = "settled"
                    while self._notices:
                        yield self._notices.pop(0)
                        self._still_open(turn)
                    yield Notice("warning", self._limit_text(turn, refused))
                    yield self._finished(turn, "limit")
                    return
                turn.phase = "model"
        except (GeneratorExit, asyncio.CancelledError, _ConversationClosedError):
            self._wind_up(turn, "interrupted")
            raise
        except Exception:
            self._wind_up(turn, "failed")
            raise
        finally:
            if self._current is turn:
                self._current = None

    def _generate(self, turn: _Turn) -> tuple[asyncio.Queue[AgentEvent | None], asyncio.Task[ModelReply]]:
        """Start one model call.  What it streams arrives on the queue; ``None`` marks the end."""
        queue: asyncio.Queue[AgentEvent | None] = asyncio.Queue()
        generating = asyncio.ensure_future(self.backend.generate(_QueueSink(queue)))
        generating.add_done_callback(lambda _done: queue.put_nowait(None))
        turn.generating = generating
        return queue, generating

    def _still_open(self, turn: _Turn) -> None:
        """Called whenever something else had control: a turn of a closed conversation must not go on."""
        if turn.dead or self._closed:
            raise _ConversationClosedError(
                "the conversation was closed while this turn was in progress; nothing more of it is run",
                hint="What had been started in the lab goes on: see get_lab_status. Create a new Agent "
                "for a new conversation.",
            )

    def _record_message(self, text: str) -> None:
        cut = len(text) > MAX_RECORDED_CHARS
        self.toolset.lab.record(
            "chat.message",
            session=self.session_id,
            actor=self.actor,
            source=self.source,
            role="user",
            text=text[:MAX_RECORDED_CHARS],
            chars=len(text) if cut else None,
        )

    def _finished(self, turn: _Turn, stop: str) -> TurnFinished:
        return TurnFinished(stop=stop, usage=dict(turn.usage), model=turn.model or self.backend.model)

    # -- judging a reply ---------------------------------------------------------------------------

    def _judge(self, turn: _Turn, generating: asyncio.Future[Any]) -> list[AgentEvent] | None:
        """Look at what the backend returned (typed ``Any``: it is checked, not taken on trust).

        ``None`` means: the reply stopped for tool calls and they may run
        (they are in ``turn.calls``).  Otherwise the turn is over and the
        result is its closing events.
        """
        try:
            reply = generating.result()
        except asyncio.CancelledError:
            # Not this task being cancelled: the model call was, by something other than the loop.
            return self._backend_problem(turn, "its reply was cancelled")
        except Exception as exc:
            # A backend must not raise for the world's problems; this one did, or it has a bug.  What
            # it raised may quote a request (a URL with a key in it, a header): masked before it is
            # shown or logged, and logged without the traceback, which would repeat it unmasked.
            said = redact(f"{type(exc).__name__}: {exc}")
            log.error("the model backend %r failed in generate(): %s", self.backend.name, said)
            return self._backend_problem(turn, f"it failed unexpectedly ({said[:200]})")
        if not isinstance(reply, ModelReply):
            return self._backend_problem(turn, f"it returned {type(reply).__name__} instead of a reply")
        malformed = [name for name, kind in _REPLY_FIELDS if not isinstance(getattr(reply, name, None), kind)]
        if malformed:
            return self._backend_problem(
                turn, f"its reply has fields of the wrong type ({', '.join(malformed)})"
            )
        for name, count in reply.usage.items():
            if isinstance(count, int) and not isinstance(count, bool):
                turn.usage[name] = turn.usage.get(name, 0) + count
        turn.model = reply.model or turn.model
        if reply.stop not in STOP_REASONS:
            return self._backend_problem(
                turn, f"it reported a stop reason this loop does not know ({reply.stop!r})"
            )
        if reply.stop != "tool_calls":
            notice = self._closing_notice(turn, reply)
            return [*([notice] if notice else []), self._finished(turn, reply.stop)]
        calls = list(reply.tool_calls)
        pending = self._pending()
        if not calls:
            return self._backend_problem(turn, "it announced tool calls and gave none")
        if not all(isinstance(asked, ToolCall) and isinstance(asked.id, str) and asked.id for asked in calls):
            return self._backend_problem(turn, "it gave a tool call without an id")
        if len({asked.id for asked in calls}) != len(calls):
            return self._backend_problem(turn, "it gave two tool calls the same id")
        if [asked.id for asked in pending] != [asked.id for asked in calls]:
            # Running a call the backend's history does not hold would be acting behind the model's back.
            return self._backend_problem(
                turn, "the tool calls of its reply are not the ones it holds as pending"
            )
        turn.calls, turn.outcomes, turn.stops, turn.refused = calls, {}, {}, []
        return None

    def _backend_problem(self, turn: _Turn, problem: str) -> list[AgentEvent]:
        self._answer_leftovers(turn)
        text = (
            f"The turn was ended because of a problem with the model backend ({self.backend.name}): {problem}. "
            "Nothing from its last reply was run."
        )
        return [Notice("error", text + self._what_stands(turn)), self._finished(turn, "error")]

    def _closing_notice(self, turn: _Turn, reply: ModelReply) -> Notice | None:
        """What the person is told about a reply that ended the turn (rule 7)."""
        carried = len(reply.tool_calls)
        unrun = len(self._answer_leftovers(turn)) or carried
        detail = reply.detail.strip()
        notice: Notice | None = None
        if reply.stop == "end":
            if not reply.text.strip():
                notice = Notice("info", detail or "The model ended its turn without saying anything.")
        elif reply.stop == "max_tokens":
            text = "The model's reply was cut off before it was complete; nothing from it was run or kept."
            notice = Notice("warning", f"{text} {detail}".strip())
        elif reply.stop == "refusal":
            text = "The model declined to continue and gave no explanation."
            notice = Notice("warning", f"The model declined to continue: {detail}" if detail else text)
        elif reply.stop == "context_full":
            text = "This conversation has become too long for the model. Start a new conversation to go on."
            notice = Notice("error", f"{text} {detail}".strip())
        else:
            notice = Notice("error", detail or "The model's reply failed and the backend gave no details.")
        extra = ""
        if unrun:
            extra += f" The reply came with {_count(unrun, 'tool call')} that did not run."
        if reply.stop != "end":
            extra += self._what_stands(turn)
        if notice is None:
            return Notice("warning", extra.strip()) if unrun else None
        return Notice(notice.level, notice.text + extra)

    def _what_stands(self, turn: _Turn) -> str:
        if not turn.tool_calls_run:
            return ""
        return (
            f" Before that, {_count(turn.tool_calls_run, 'tool call')} of this turn had been carried out; "
            "that stands, and the results are part of the conversation."
        )

    def _limit_text(self, turn: _Turn, not_run: list[ToolCall]) -> str:
        left = f" Not run: {', '.join(_label(asked) for asked in not_run)}." if not_run else ""
        return (
            f"The turn was ended: {turn.limit}.{left} The model was not asked again; "
            "tell it how to go on, or ask something else."
        )

    def _pending(self) -> list[ToolCall]:
        try:
            return list(self.backend.pending_tool_calls())
        except Exception:
            log.exception("the model backend %r failed in pending_tool_calls()", self.backend.name)
            return []

    def _answer_leftovers(self, turn: _Turn) -> list[ToolCall]:
        """Answer calls the backend still holds although nothing will run them (it should hold none)."""
        pending = self._pending()
        if not pending:
            return []
        outcomes = []
        for asked in pending:
            done = turn.outcomes.get(asked.id)
            if done is None:
                done, _ = _error_outcome(
                    asked,
                    "not_run",
                    "Not run: the reply that asked for this call did not complete, so nothing of it was carried out.",
                    "Ask for it again if it is still wanted.",
                )
            outcomes.append(done)
        try:
            self.backend.add_tool_results(outcomes)
        except Exception:
            log.exception("the model backend %r did not take the outcomes of its calls", self.backend.name)
        return pending

    # -- running the calls of one reply ------------------------------------------------------------

    def _context(self, request_id: str | None) -> CallContext:
        return CallContext(
            actor=self.actor,
            source=self.source,
            session_id=self.session_id,
            request_id=request_id,
            approver=self.approver,
            approver_trust=self.approver_trust,
        )

    async def _call(self, asked: ToolCall, request_id: str | None) -> ToolResult:
        try:
            return await self.toolset.call(asked.name, asked.arguments, self._context(request_id))
        except Exception as exc:  # Toolset.call does not raise; a stand-in for it might
            log.exception("tool %s raised instead of returning a result", asked.name)
            return ToolResult({"error": error_to_dict(exc)}, is_error=True)

    @staticmethod
    def _outcome(asked: ToolCall, result: ToolResult) -> ToolOutcome:
        try:
            return ToolOutcome(asked.id, result.text, bool(result.is_error))
        except Exception:
            log.exception("the result of %s could not be turned into text", asked.name)
            outcome, _ = _error_outcome(
                asked,
                "internal_error",
                "The call was made, but its result could not be read.",
                "Check the state of the lab with get_lab_status before acting again.",
            )
            return outcome

    def _is_stop(self, asked: ToolCall) -> bool:
        """Is this call a request to stop something?  Those are never withheld."""
        if asked.name == "emergency_stop" or asked.name in _STOP_TOOLS:
            return True
        try:
            arguments = asked.arguments if isinstance(asked.arguments, Mapping) else {}
            if asked.name == "execute_command":
                if arguments.get("dry_run"):
                    return False
                device_id, command = arguments.get("device_id"), arguments.get("command")
            elif _EXPANDED_SEPARATOR in asked.name and asked.name in self._specs:
                device_id, command = asked.name.split(_EXPANDED_SEPARATOR, 1)
            else:
                return False
            if not isinstance(device_id, str) or not isinstance(command, str):
                return False
            device = self.toolset.lab.devices.get(device_id)
            spec = device.commands.get(command) if device is not None else None
            return bool(spec is not None and spec.stop)
        except Exception:
            log.exception("could not tell whether %s is a stop request", asked.name)
            return False

    def _is_action(self, asked: ToolCall) -> bool:
        spec = self._specs.get(asked.name)
        if spec is not None and spec.read_only:
            return False
        dry_run = (
            asked.name in _DRY_RUN_TOOLS
            and isinstance(asked.arguments, Mapping)
            and asked.arguments.get("dry_run") is True
        )
        return not dry_run

    @staticmethod
    def _unfinished(result: ToolResult) -> str:
        """``"job-1 (pending_approval)"`` if the call left a job that has not ended, else ``""``.

        Such a call did not fail, but what it asked for has not happened yet -
        it waits for a human, or it is still under way.
        """
        data = result.data
        if result.is_error or not isinstance(data, Mapping) or "job_id" not in data:
            return ""
        if data.get("finished") is True:
            return ""
        return f"{data.get('job_id')} ({data.get('status') or 'not finished'})"

    def _refusal(
        self,
        turn: _Turn,
        asked: ToolCall,
        failed: ToolCall | None,
        waiting: tuple[ToolCall, str] | None = None,
    ) -> tuple[str, str, str] | None:
        """Why this call must not run - as (code, message, hint) - or ``None`` if it may.

        ``failed`` is the first call of this reply that failed; ``waiting`` the
        first one that left a job that has not ended, with that job.  The
        first reason that applies wins.  May set ``turn.limit``.
        """
        if asked.id in self._seen_ids:
            return (
                "duplicate_call_id",
                f"Not run: the tool-call id {asked.id!r} was used before in this conversation, so the lab "
                "would take this call for a repetition of the earlier one and do nothing.",
                "This is a fault of the model backend, not of the request. Make the call again.",
            )
        limit_hint = (
            "The turn has ended and the person has the floor. When they continue, say what was done "
            "and what was not; do not repeat calls without looking at the lab first."
        )
        if turn.limit:
            return ("limit_reached", f"Not run: {turn.limit}.", limit_hint)
        if failed is not None:
            return (
                "skipped",
                f"Not run: an earlier call in the same reply failed ({_label(failed)}).",
                "Look at that failure, and at the lab if needed, then decide again what to do with the "
                "new information. Do not assume that this call happened.",
            )
        if waiting is not None and self._is_action(asked):
            earlier, job = waiting
            return (
                "skipped",
                f"Not run: an earlier call in the same reply ({_label(earlier)}) has not finished - its job "
                f"{job} - so running this one now could make things happen at the bench in another "
                "order than the one asked for.",
                "Follow that job with get_job (with wait_s) until it has ended, then make this call again "
                "if it is still wanted. Do not assume that this call happened.",
            )
        limits = self.limits
        if turn.tool_calls_run >= limits.max_tool_calls_per_turn:
            turn.limit = (
                f"the limit of {_count(limits.max_tool_calls_per_turn, 'tool call')} per turn was reached"
            )
        elif self._is_action(asked) and turn.actions_run >= limits.max_actions_per_turn:
            turn.limit = f"the limit of {_count(limits.max_actions_per_turn, 'action')} per turn was reached"
        if turn.limit:
            return ("limit_reached", f"Not run: {turn.limit}.", limit_hint)
        return None

    def _note_result(self, turn: _Turn, asked: ToolCall, result: ToolResult) -> None:
        """Count the call, and keep track of calls that fail the same way again and again."""
        turn.tool_calls_run += 1
        if self._is_action(asked):
            turn.actions_run += 1
        limits = self.limits
        # Only a request to stop gets past a limit (it is never refused).  Once one has, the turn
        # ends after this reply: a model that does nothing but ask for stops still hands back control.
        if not turn.limit and turn.tool_calls_run > limits.max_tool_calls_per_turn:
            turn.limit = (
                f"the limit of {_count(limits.max_tool_calls_per_turn, 'tool call')} per turn was reached"
            )
        elif not turn.limit and turn.actions_run > limits.max_actions_per_turn:
            turn.limit = f"the limit of {_count(limits.max_actions_per_turn, 'action')} per turn was reached"
        signature = _signature(asked)
        if not result.is_error:
            turn.failures.pop(signature, None)
            return
        error = result.data.get("error") if isinstance(result.data, Mapping) else None
        kind = str((error.get("code") if isinstance(error, Mapping) else None) or "error")
        ends = _ends_the_turn(error) if isinstance(error, Mapping) else ""
        if ends and not turn.limit:
            turn.limit = ends
        if kind in _TRY_AGAIN:
            return
        before, times = turn.failures.get(signature, ("", 0))
        times = times + 1 if before == kind else 1
        turn.failures[signature] = (kind, times)
        if times >= self.limits.max_repeated_failures and not turn.limit:
            turn.limit = f"the same call failed the same way {times} times in a row ({asked.name}: {kind})"

    async def _run_calls(self, turn: _Turn) -> AsyncGenerator[AgentEvent, None]:
        """Run the calls in ``turn.calls``; afterwards ``turn.outcomes`` has one outcome for each."""
        calls = turn.calls
        # An emergency stop goes first, whatever its place in the reply (see the module docstring).
        order = [asked for asked in calls if asked.name == "emergency_stop"]
        order += [asked for asked in calls if asked.name != "emergency_stop"]
        failed: ToolCall | None = None
        waiting: tuple[ToolCall, str] | None = None
        for asked in order:
            if self._is_stop(asked):
                # Never withheld, and begun before anybody is told about it.
                request_id = None if asked.id in self._seen_ids else asked.id
                self._seen_ids.add(asked.id)
                stopping = asyncio.ensure_future(self._call(asked, request_id))
                self._background.add(stopping)
                stopping.add_done_callback(self._background.discard)
                turn.stops[asked.id] = stopping
                await asyncio.sleep(0)
                yield ToolStarted(asked.id, asked.name, asked.arguments)
                # Shielded: an interruption of the turn must not interrupt a stop.
                result = await asyncio.shield(stopping)
            else:
                refusal = self._refusal(turn, asked, failed, waiting)
                if refusal is not None:
                    outcome, data = _error_outcome(asked, *refusal)
                    turn.outcomes[asked.id] = outcome
                    turn.refused.append(asked)
                    failed = failed or (asked if refusal[0] == "duplicate_call_id" else None)
                    yield ToolFinished(asked.id, asked.name, True, data)
                    continue
                yield ToolStarted(asked.id, asked.name, asked.arguments)
                self._seen_ids.add(asked.id)
                turn.in_flight = asked.id
                result = await self._call(asked, asked.id)
                turn.in_flight = None
            turn.outcomes[asked.id] = self._outcome(asked, result)
            self._note_result(turn, asked, result)
            if result.is_error:
                failed = failed or asked
            unfinished = self._unfinished(result) if self._is_action(asked) else ""
            if unfinished and waiting is None:
                # Did not fail, but has not happened yet either (it waits for a human, or it is still
                # under way): the actions after it in this reply would overtake it.
                waiting = (asked, unfinished)
            alert = _stop_alert(asked, result.data)
            if alert and turn.dead:
                # The agent was closed while this call was under way, so the turn was wound up
                # without this result and nothing after the event below reaches the consumer.  A
                # stop's result is announced by the callback _settle gave it; any other is kept here.
                if asked.id not in turn.stops:
                    self._notices.append(Notice("error", alert))
                alert = ""
            if alert:
                turn.alerts.append(alert)  # kept for the person even if the consumer leaves right now
            yield ToolFinished(asked.id, asked.name, bool(result.is_error), result.data)
            if alert:
                turn.alerts.remove(alert)
                yield Notice("error", alert)

    # -- winding up a turn that did not finish -----------------------------------------------------

    def _wind_up(self, turn: _Turn, why: Literal["interrupted", "failed"]) -> None:
        """Leave the conversation usable after a turn that stopped half-way.  Never raises, never waits."""
        if turn.dead:
            return
        turn.dead = True
        if self._current is turn:
            self._current = None
        if turn.phase in ("idle", "settled"):
            return  # nothing was in progress: the turn had not begun, or it was complete
        try:
            self._settle(turn, why)
        except Exception:
            log.exception("could not wind up the turn that was %s", why)
        finally:
            # Whatever else went wrong: what the lab said about an instrument that may not be safe
            # and nobody was shown yet is kept for the person.
            self._notices += [Notice("error", alert) for alert in turn.alerts]
            turn.alerts = []

    def _started_here(self, job: Job) -> bool:
        """Was ``job`` started by this conversation?  By session: other conversations may share the actor.

        A job names its owner as the lab spells it (``"session:<id>"``, see
        :meth:`labmux.history.RequestHistory.owner`).
        """
        from labmux.history import RequestHistory

        session = getattr(job, "session", None)
        return session == RequestHistory.owner(self._context(None)) if session else job.actor == self.actor

    def _stop_ended_late(self, asked: ToolCall, stopping: asyncio.Future[ToolResult]) -> None:
        """A stop that outlived its turn has ended; what it says about unsafe instruments is kept."""
        if stopping.cancelled() or stopping.exception() is not None:
            return
        alert = _stop_alert(asked, stopping.result().data)
        if alert:
            self._notices.append(Notice("error", alert))

    def _settle(self, turn: _Turn, why: Literal["interrupted", "failed"]) -> None:
        by_person = "The turn ended with an internal error in labmux"
        if why == "interrupted":
            by_person = "The turn was interrupted by the person"
        look_first = "Call get_lab_status (and get_job for the jobs it lists) before acting again."
        in_flight: list[ToolCall] = []
        not_run: list[ToolCall] = []
        outcomes: list[ToolOutcome] = []
        pending = self._pending()
        for asked in pending:
            done = turn.outcomes.get(asked.id)
            stopping = turn.stops.get(asked.id)
            if done is None and stopping is not None and stopping.done() and not stopping.cancelled():
                # The stop ended in the moment of the interruption: nobody was told its result yet.
                done = self._outcome(asked, stopping.result())
                alert = _stop_alert(asked, stopping.result().data)
                if alert:
                    turn.alerts.append(alert)
            if done is not None:
                outcomes.append(done)
            elif stopping is not None:
                in_flight.append(asked)
                stopping.add_done_callback(functools.partial(self._stop_ended_late, asked))
                outcomes.append(
                    _error_outcome(
                        asked,
                        "interrupted",
                        f"{by_person} while this request to stop was still being carried out. It was not "
                        "cancelled and goes on in the background; its result is not known yet.",
                        look_first,
                    )[0]
                )
            elif asked.id == turn.in_flight:
                in_flight.append(asked)
                outcomes.append(
                    _error_outcome(
                        asked,
                        "interrupted",
                        f"{by_person} while this call was in progress. A command that was already sent "
                        "may still be running, and a job it started was not cancelled.",
                        f"{look_first} Do not simply make this call again: it may have taken effect.",
                    )[0]
                )
            else:
                not_run.append(asked)
                outcomes.append(
                    _error_outcome(
                        asked,
                        "interrupted",
                        f"Not run: {by_person.lower()} before this call started.",
                        f"{look_first} Then ask the person what they want now.",
                    )[0]
                )
        if pending:
            self.backend.add_tool_results(outcomes)

        lab = self.toolset.lab
        lines = [f"{by_person}."]
        model_call = turn.generating
        if model_call is not None and not (model_call.done() and not model_call.cancelled()):
            lines.append("The model had not finished its reply; nothing of that reply was kept or run.")
        if in_flight:
            names = ", ".join(_label(asked) for asked in in_flight)
            lines.append(
                f"In progress at that moment: {names} - what was already sent may still be taking effect."
            )
        if not_run:
            lines.append(f"Not run: {', '.join(_label(asked) for asked in not_run)}.")
        unstopped = [asked for asked in not_run if self._is_stop(asked)]
        if unstopped:
            names = ", ".join(_label(asked) for asked in unstopped)
            lines.append(
                f"A STOP THE MODEL ASKED FOR WAS NOT CARRIED OUT: {names}. Stop it yourself if it is needed."
            )
        lines.append("An interruption cancels nothing: jobs belong to the lab and keep running.")
        active = [job for job in lab.jobs.active() if self._started_here(job)]
        if active:
            described = []
            for job in active:
                what = f"{job.device_id}.{job.command}" if job.command else (job.title or job.kind)
                state = "waiting for approval" if job.state is JobState.PENDING_APPROVAL else job.state.value
                described.append(f"{job.id} ({what}, {state})")
            lines.append(
                f"Still active from this conversation: {'; '.join(described)}. Cancel or stop them if that "
                "is what you want."
            )
        self._notices.append(Notice("warning" if why == "interrupted" else "error", " ".join(lines)))
        lab.record(
            f"chat.{why}",
            session=self.session_id,
            actor=self.actor,
            source=self.source,
            in_progress=[_label(asked) for asked in in_flight] or None,
            not_run=[_label(asked) for asked in not_run] or None,
        )
