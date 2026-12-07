"""Browser chats: an :class:`~labmux.agent.Agent` per conversation, a transcript, and control of its turns.

A browser tab is not a place to keep a conversation with a lab: it reloads,
it closes, a second tablet joins.  So the conversation lives here, on the
server.  Each chat has one ``Agent`` (and through it one model backend), a
*transcript* - the numbered list of everything that happened in it - and at
most one turn in progress, which runs in a task of the server's own.  A page
follows a chat by reading the transcript from an index on; a reload starts
again from zero and sees the same conversation.

What a chat may and may not do:

* It cannot approve anything.  Its agent is given an approver that never
  answers: the decision arrives through the console channel (the approvals
  panel, like for any other requester), and the approver only makes the tool
  call wait for it.  The agent passes ``approver_trust="operator"`` because
  the question is put by labmux's own page to a signed-in operator - but the
  answer is given in the approvals panel, never in the transcript.
* The lab is told that the *model* is asking: the agent keeps its default
  actor, ``model:<name>``, with source ``web-chat`` and the chat's id as the
  session.  Who started the chat and who typed each message is in the audit
  log (``chat.created``, ``chat.turn``).
* Interrupting a turn - Stop in the page, nobody watching any more, the chat
  being closed, the console shutting down - cancels nothing in the lab.  Jobs
  belong to the lab and keep running; the transcript says so, in the agent's
  words and in this module's.
* What the model must know although nobody typed it reaches it as a note
  (``Agent.note``): the emergency stop was engaged or reset, a request of
  this chat was denied or expired.

Limits (a brake, not a safety mechanism): eight chats, two turns running at
once across all of them, 8000 characters per message, 5000 transcript entries
per chat - beyond that the oldest are dropped and a reader who asks for them
is told.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any

from labmux.agent import Agent, AgentLimits, ModelBackend, Notice, TurnFinished
from labmux.agent.loop import DEFAULT_LIMITS
from labmux.context import Approver
from labmux.errors import InvalidParametersError, LabmuxError
from labmux.events import Event
from labmux.safety.approval import ApprovalDecision, ApprovalRequest, one_line, plain
from labmux.tools import Toolset

__all__ = [
    "MAX_CHATS",
    "MAX_MESSAGE_CHARS",
    "MAX_RUNNING_TURNS",
    "MAX_TRANSCRIPT_ENTRIES",
    "SOURCE",
    "Chat",
    "ChatBusyError",
    "ChatLimitError",
    "ChatManager",
    "ChatUnavailableError",
    "NobodyWatchingError",
    "Transcript",
    "UnknownChatError",
]

log = logging.getLogger(__name__)

MAX_CHATS = 8
MAX_RUNNING_TURNS = 2
MAX_MESSAGE_CHARS = 8000
MAX_TRANSCRIPT_ENTRIES = 5000
#: The front end named in the audit log and on approval cards for requests of a browser chat.
SOURCE = "web-chat"

_JOBS_GO_ON = (
    "Jobs that were already running belong to the lab and continue: look at Activity, and cancel or "
    "stop them there if that is what you want."
)


class ChatUnavailableError(LabmuxError):
    """This console has no model to chat with (no backend was configured, or it cannot start)."""

    code = "chat_unavailable"


class UnknownChatError(LabmuxError):
    """No chat with that id exists (it may have been closed)."""

    code = "unknown_chat"


class ChatBusyError(LabmuxError):
    """The chat is in the middle of a turn; it takes one at a time."""

    code = "chat_busy"
    retryable = True


class ChatLimitError(LabmuxError):
    """Too many chats, or too many turns running at once."""

    code = "chat_limit"
    retryable = True


class NobodyWatchingError(LabmuxError):
    """No page has the console open, so a model is not set to work."""

    code = "nobody_watching"
    retryable = True


class Transcript:
    """The numbered record of one chat: what the person typed and what the agent reported.

    Entries are dictionaries with an ``index`` that never changes.  The list
    is bounded: beyond ``limit`` entries the oldest are dropped, and
    :attr:`first_index` moves up - a reader who asks for less than that is
    told how much is gone.
    """

    def __init__(self, limit: int = MAX_TRANSCRIPT_ENTRIES) -> None:
        self.limit = max(1, limit)
        self._entries: list[dict[str, Any]] = []
        #: Index of the oldest entry still kept.
        self.first_index = 0
        #: Index the next entry will get (the number of entries there have ever been).
        self.next_index = 0
        self.closed = False
        self._changed = asyncio.Event()

    def append(self, entry: dict[str, Any]) -> dict[str, Any]:
        """Add an entry (it gets its ``index``) and wake whoever is following."""
        stored = {**entry, "index": self.next_index}
        self.next_index += 1
        self._entries.append(stored)
        excess = len(self._entries) - self.limit
        if excess > 0:
            del self._entries[:excess]
            self.first_index += excess
        self._wake()
        return stored

    def since(self, index: int) -> list[dict[str, Any]]:
        """The entries with ``index`` or higher that are still kept."""
        return self._entries[max(0, index - self.first_index) :]

    def changed(self) -> asyncio.Event:
        """An event that is set when the next entry arrives or the transcript closes."""
        return self._changed

    def close(self) -> None:
        """No entry will follow; wake the followers so that they can leave."""
        self.closed = True
        self._wake()

    def _wake(self) -> None:
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()


class Chat:
    """One conversation.  Made by :meth:`ChatManager.create`."""

    def __init__(
        self, chat_id: str, created_by: str, agent: Agent, backend: ModelBackend, entries: int
    ) -> None:
        self.id = chat_id
        self.created_by = created_by
        self.created_at = time.time()
        self.agent = agent
        self.backend = backend
        self.transcript = Transcript(entries)
        #: The first thing that was asked, shortened: what the list of chats shows.
        self.title = ""
        self._task: asyncio.Task[None] | None = None
        #: Why the turn in progress is being interrupted, in words for the transcript.
        self._interrupt_reason: str | None = None
        #: A user message is in the transcript and no ``turn_finished`` has followed it yet.
        self._turn_open = False

    @property
    def busy(self) -> bool:
        """True while a turn is in progress."""
        return self._task is not None and not self._task.done()

    def summary(self) -> dict[str, Any]:
        """What the list of chats says about this one."""
        return {
            "chat_id": self.id,
            "title": self.title,
            "created_by": self.created_by,
            "created_at": self.created_at,
            "model": self.backend.model or self.backend.name,
            "busy": self.busy,
            "first_index": self.transcript.first_index,
            "next_index": self.transcript.next_index,
        }

    def interrupt(self, reason: str) -> bool:
        """Interrupt the turn in progress, noting ``reason`` in the transcript.  ``False`` if there is none."""
        task = self._task
        if task is None or task.done():
            return False
        if self._interrupt_reason is None:
            self._interrupt_reason = reason
        task.cancel()
        return True


def _notice(level: str, text: str) -> dict[str, Any]:
    return Notice(level, text).to_dict()  # type: ignore[arg-type]


class ChatManager:
    """The chats of one console.

    :param toolset: the lab as the models see it.
    :param backend_factory: makes a fresh, unstarted backend for each chat;
        ``None`` if this console has no model (every request then fails with
        :class:`ChatUnavailableError` and ``unavailable_reason`` as its hint).
    :param unavailable_reason: what to do about a missing backend.
    :param limits: the agents' per-turn limits.
    :param extra_instructions: appended to the lab's instructions for the model.
    :param may_start_turn: asked before a turn starts; returns why not (a
        sentence), or ``None`` if somebody is watching.  The console wires
        this to its :class:`~labmux.web.presence.Presence`.
    """

    def __init__(
        self,
        toolset: Toolset,
        backend_factory: Callable[[], ModelBackend] | None,
        *,
        unavailable_reason: str = "",
        limits: AgentLimits | None = None,
        extra_instructions: str = "",
        may_start_turn: Callable[[], str | None] | None = None,
        max_chats: int = MAX_CHATS,
        max_running_turns: int = MAX_RUNNING_TURNS,
        max_entries: int = MAX_TRANSCRIPT_ENTRIES,
        max_message_chars: int = MAX_MESSAGE_CHARS,
    ) -> None:
        self.toolset = toolset
        self.lab = toolset.lab
        self._factory = backend_factory
        self.unavailable_reason = unavailable_reason.strip() or (
            "This console was started without a model. Install labmux[chat] and sign in with "
            "'ant auth login' (or set ANTHROPIC_API_KEY), then start labmux again - or operate the "
            "lab from an MCP client."
        )
        self.limits = limits if limits is not None else DEFAULT_LIMITS
        self.extra_instructions = extra_instructions
        self._may_start_turn = may_start_turn
        self.max_chats = max_chats
        self.max_running_turns = max_running_turns
        self.max_entries = max_entries
        self.max_message_chars = max_message_chars
        self._chats: dict[str, Chat] = {}
        self._creating = 0
        #: Job id -> chat id, for the requests of chats that went to a person for approval.
        self._jobs: dict[str, str] = {}
        self._estop_noted = False
        self._closed = False

    # -- what there is ------------------------------------------------------------------------------

    @property
    def available(self) -> bool:
        """Does this console have a model to chat with?"""
        return self._factory is not None

    def require_available(self) -> None:
        if self._factory is None or self._closed:
            raise ChatUnavailableError(
                "the browser chat is not available in this console"
                if not self._closed
                else "the console is shutting down",
                hint=self.unavailable_reason,
            )

    def get(self, chat_id: str) -> Chat:
        self.require_available()
        chat = self._chats.get(chat_id)
        if chat is None:
            raise UnknownChatError(
                f"no chat with the id {plain(repr(chat_id), 60)}",
                hint="It may have been closed. List the chats with GET /api/chats, or start a new one.",
            )
        return chat

    def summaries(self) -> list[dict[str, Any]]:
        """Every chat, oldest first."""
        self.require_available()
        return [chat.summary() for chat in self._chats.values()]

    @property
    def running(self) -> int:
        """How many turns are in progress across all chats."""
        return sum(1 for chat in self._chats.values() if chat.busy)

    # -- life of a chat -----------------------------------------------------------------------------

    async def create(self, operator: str) -> Chat:
        """Start a conversation: a fresh backend, an agent, an empty transcript."""
        self.require_available()
        assert self._factory is not None
        if len(self._chats) + self._creating >= self.max_chats:
            raise ChatLimitError(
                f"there are already {self.max_chats} chats, which is as many as this console keeps",
                hint="Close a chat you no longer need (DELETE /api/chats/<id>), then start the new one.",
            )
        chat_id = f"chat-{uuid.uuid4().hex[:12]}"
        self._creating += 1
        backend: ModelBackend | None = None
        try:
            backend = self._factory()
            agent = Agent(
                self.toolset,
                backend,
                source=SOURCE,
                session_id=chat_id,
                approver=self._approver_for(chat_id),
                # The question is put by labmux's own page to a signed-in operator.
                approver_trust="operator",
                limits=self.limits,
                extra_instructions=self.extra_instructions,
            )
            await agent.start()
        except Exception as exc:
            if backend is not None:
                with contextlib.suppress(Exception):
                    await backend.close()
            if isinstance(exc, LabmuxError):
                raise ChatUnavailableError(
                    f"the model for a new chat could not be started: {exc.message}",
                    hint=exc.hint or self.unavailable_reason,
                ) from None
            log.exception("could not start a model backend for a chat")
            raise ChatUnavailableError(
                f"the model for a new chat could not be started ({type(exc).__name__})",
                hint="The server's log has the details. " + self.unavailable_reason,
            ) from None
        finally:
            self._creating -= 1
        if self._closed:
            await self._close_agent(agent)
            self.require_available()
        chat = Chat(chat_id, operator, agent, backend, self.max_entries)
        self._chats[chat_id] = chat
        if self.lab.estop.engaged:
            self._estop_note(chat, self.lab.estop.to_dict())
        self.lab.record("chat.created", session=chat_id, source=SOURCE, operator=operator, actor=agent.actor)
        self._publish("chat.created", chat)
        return chat

    async def delete(self, chat_id: str, operator: str) -> None:
        """Close a chat: its turn is interrupted, its agent and backend are closed, its transcript ends."""
        chat = self.get(chat_id)
        del self._chats[chat_id]
        await self._close_chat(chat, f"The chat was closed by {operator}. {_JOBS_GO_ON}")
        self.lab.record("chat.closed", session=chat_id, source=SOURCE, operator=operator)
        self._publish("chat.closed", chat)

    async def close(self) -> None:
        """Shut down: interrupt every turn, close every agent and backend.  Safe to call twice."""
        self._closed = True
        chats, self._chats = list(self._chats.values()), {}
        for chat in chats:
            await self._close_chat(chat, f"The console is shutting down. {_JOBS_GO_ON}")
        self._jobs.clear()

    async def _close_chat(self, chat: Chat, reason: str) -> None:
        task = chat._task
        chat.interrupt(reason)
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.sleep(0)  # lets the task's done-callback write the end of the turn
        await self._close_agent(chat.agent)
        # close() waits for stops that were still being carried out: what they left to say
        # about an instrument that may not be safe must not end with the chat.
        for notice in chat.agent.take_notices():
            self._tell(chat, notice, loud=True)
        chat.transcript.close()
        for job_id in [job_id for job_id, owner in self._jobs.items() if owner == chat.id]:
            del self._jobs[job_id]

    @staticmethod
    async def _close_agent(agent: Agent) -> None:
        try:
            await agent.close()
        except Exception:
            log.exception("could not close the agent of %s cleanly", agent.session_id)

    # -- turns ---------------------------------------------------------------------------------------

    def post(self, chat_id: str, text: object, operator: str) -> dict[str, Any]:
        """Start a turn with what the operator typed; returns the transcript entry of the message.

        The turn runs in a task of its own: this returns at once.
        """
        chat = self.get(chat_id)
        if not isinstance(text, str) or not text.strip():
            raise InvalidParametersError(
                "the message is empty", hint='Send {"text": "..."} with what you want the lab to do.'
            )
        if len(text) > self.max_message_chars:
            raise InvalidParametersError(
                f"the message has {len(text)} characters; the limit is {self.max_message_chars}",
                hint="Shorten it, or split it into several messages.",
            )
        if chat.busy:
            raise ChatBusyError(
                "this chat is in the middle of a turn",
                hint="Wait for it to finish, or stop it (POST /api/chats/<id>/stop), then send the message.",
            )
        if self.running >= self.max_running_turns:
            raise ChatLimitError(
                f"{self.max_running_turns} chat turns are already running, which is as many as this "
                "console runs at once",
                hint="Wait for one of them to finish, or stop it, then send the message again.",
            )
        refusal = self._may_start_turn() if self._may_start_turn is not None else None
        if refusal is not None:
            raise NobodyWatchingError(
                refusal,
                hint="Open the console page (it keeps the event stream GET /api/events open) and send "
                "the message again. A model is only set to work while a person can watch it.",
            )
        if not chat.title:
            chat.title = plain(text, 60)
        entry = chat.transcript.append(
            {"type": "user_message", "text": text, "operator": operator, "ts": time.time()}
        )
        self.lab.record(
            "chat.turn", session=chat.id, source=SOURCE, operator=operator, actor=chat.agent.actor
        )
        chat._turn_open = True
        chat._interrupt_reason = None
        task = asyncio.get_running_loop().create_task(self._run_turn(chat, text), name=f"labmux:{chat.id}")
        chat._task = task
        task.add_done_callback(lambda ended: self._turn_ended(chat, ended))
        self._publish("chat.updated", chat)
        return entry

    def stop(self, chat_id: str, operator: str) -> bool:
        """Interrupt the turn of a chat on the operator's word.  ``False`` if none was running."""
        chat = self.get(chat_id)
        return chat.interrupt(f"The turn was stopped by {operator}. {_JOBS_GO_ON}")

    def interrupt_all(self, reason: str) -> int:
        """Interrupt every running turn (nobody is watching); returns how many there were."""
        return sum(1 for chat in self._chats.values() if chat.interrupt(f"{reason} {_JOBS_GO_ON}"))

    async def _run_turn(self, chat: Chat, text: str) -> None:
        # aclosing: when this task is cancelled the agent winds the turn up at once, so that
        # its history stays valid and it can say what was in progress.
        async with contextlib.aclosing(chat.agent.ask(text)) as events:
            async for event in events:
                if isinstance(event, Notice):
                    self._tell(chat, event)
                    continue
                chat.transcript.append(event.to_dict())
                if isinstance(event, TurnFinished):
                    chat._turn_open = False

    def _tell(self, chat: Chat, notice: Notice, *, loud: bool = False) -> None:
        """Put a notice of the agent into the transcript - and, if it is an error, before every console.

        An error notice is where the lab says that an instrument may not be in
        its safe state.  The person may not have this chat open, so it also
        goes out on the lab's event stream (``chat.notice``) and into the audit
        log.  ``loud``: every notice, whatever its level (nobody will read the
        transcript of a chat that is being closed).
        """
        chat.transcript.append(notice.to_dict())
        if not loud and notice.level != "error":
            return
        fields = {"chat_id": chat.id, "level": notice.level, "text": notice.text}
        try:
            self.lab.record(
                "chat.notice", session=chat.id, source=SOURCE, level=notice.level, text=notice.text
            )
            self.lab.events.publish("chat.notice", fields)
        except Exception:
            log.exception("could not pass on a notice of %s", chat.id)

    def _turn_ended(self, chat: Chat, task: asyncio.Task[None]) -> None:
        """The task of a turn is over, however it ended: write the end of the turn into the transcript.

        A done-callback and not a ``finally`` in the task: a task that is
        cancelled before its first step never runs a line of its own.
        """
        if chat._task is task:
            chat._task = None
        transcript = chat.transcript
        stop = "interrupted"
        if task.cancelled():
            transcript.append(
                _notice("warning", chat._interrupt_reason or f"The turn was interrupted. {_JOBS_GO_ON}")
            )
        elif (crash := task.exception()) is not None:
            stop = "error"
            if isinstance(crash, LabmuxError):
                text = f"The turn could not be carried out: {crash}"
            else:
                log.error("the turn of %s ended with an unexpected error", chat.id, exc_info=crash)
                text = (
                    f"The turn ended with an internal error in labmux ({type(crash).__name__}). "
                    "The server's log has the details. Check the state of the lab before going on."
                )
            self._tell(chat, Notice("error", text))
        chat._interrupt_reason = None
        # What the agent has to say about a turn that did not finish: what was in progress,
        # what was not run, and - loudly - an instrument that did not confirm its safe state.
        for notice in chat.agent.take_notices():
            self._tell(chat, notice)
        if chat._turn_open:
            chat._turn_open = False
            ended = TurnFinished(stop=stop, usage={}, model=chat.backend.model or chat.backend.name)
            transcript.append(ended.to_dict())
        if chat.id in self._chats:
            self._publish("chat.updated", chat)

    # -- approvals and notes -------------------------------------------------------------------------

    def _approver_for(self, chat_id: str) -> Approver:
        async def wait_for_the_console(request: ApprovalRequest) -> ApprovalDecision | None:
            """Never answers.

            The decision arrives through the console channel; this approver
            only makes the tool call wait for it (a caller with an approver
            is not timed out while a person decides).  ``None`` means "I
            cannot ask anybody": the request then stays open for the console,
            or fails at once if no console is attached.
            """
            if request.job_id:
                self._jobs[request.job_id] = chat_id
            return None

        return wait_for_the_console

    def on_event(self, event: Event) -> None:
        """Listener on the lab's event bus: tells the models what happened on the operator's side."""
        data = event.data
        if event.type == "estop.engaged":
            if not self._estop_noted:
                self._estop_noted = True
                for chat in self._chats.values():
                    self._estop_note(chat, data)
        elif event.type == "estop.reset":
            self._estop_noted = False
            who = plain(str(data.get("operator") or "an operator"), 80)
            for chat in self._chats.values():
                chat.agent.note(
                    f"The emergency stop was reset by {who}. The lab accepts commands again. Everything "
                    "was stopped in between: read the state of the devices before acting."
                )
        elif event.type == "job.updated" and data.get("finished"):
            owner = self._jobs.pop(str(data.get("job_id")), None)
            asking = self._chats.get(owner) if owner else None
            if asking is not None and data.get("status") == "denied":
                error = data.get("error")
                said = error.get("message") if isinstance(error, dict) else None
                what = (
                    f"{data.get('device_id')}.{data.get('command')}"
                    if data.get("command")
                    else str(data.get("title") or data.get("kind") or "the request")
                )
                asking.agent.note(
                    f"The request for {one_line(what, 120)} (job {data.get('job_id')}) was not approved, and "
                    f"nothing of it was executed: {plain(str(said or 'no reason was given'), 400)}"
                )

    def _estop_note(self, chat: Chat, state: dict[str, Any]) -> None:
        who = plain(str(state.get("engaged_by") or "somebody"), 80)
        why = plain(str(state.get("reason") or "no reason given"), 200)
        self._estop_noted = True
        chat.agent.note(
            f"The emergency stop was engaged by {who} ({why}). Every job was cancelled and the devices "
            "were told to stop. The lab refuses actions until a human operator resets it in the console."
        )

    def _publish(self, kind: str, chat: Chat) -> None:
        try:
            self.lab.events.publish(kind, chat.summary())
        except Exception:
            log.exception("could not publish %s", kind)
