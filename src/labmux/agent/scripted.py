"""A model that follows a script: the backend for tests, demos and documentation.

``ScriptedBackend`` plays back a list of steps - things to say, tools to call -
and never talks to anything.  It exists for three reasons: the agent loop can
be tested against a model whose behaviour is known exactly, a front end can
be demonstrated without an account anywhere, and a backend author has a
complete implementation of the contract (:mod:`labmux.agent.backend`) that
fits on two screens.  If you write a backend, start by reading this one::

    backend = ScriptedBackend(
        [
            call("read_properties", device_id="shaker_1"),        # reply 1: one tool call
            lambda outcomes: "It is idle." if not outcomes[0].is_error else "I could not read it.",
        ]
    )

A step is one reply of the model:

* a ``str`` - the model says it and ends its turn;
* a :class:`~labmux.agent.backend.ToolCall` (see :func:`call`) or a list of
  them - the model asks for those tools;
* a :class:`~labmux.agent.backend.ModelReply` - used as it is, for the
  unhappy paths: ``ModelReply("refusal", detail="...")``,
  ``ModelReply("error", detail="...")``, a tool call with some text before it;
* a callable taking the outcomes of the previous tool calls and returning any
  of the above - a model that looks at what came back.

Every ``generate()`` uses up one step.  When the script has run out, the reply
is an error that says so.
"""

from __future__ import annotations

import asyncio
import dataclasses
import re
from collections.abc import Callable, Iterable, Sequence
from typing import Any

from labmux.agent.backend import (
    STOP_REASONS,
    BackendUsageError,
    ModelBackend,
    ModelReply,
    NullSink,
    ReplySink,
    ToolCall,
    ToolOutcome,
    match_outcomes,
)
from labmux.tools import ToolSpec

__all__ = ["ScriptedBackend", "Step", "call"]

#: One reply of the scripted model; see the module docstring.
Step = str | ToolCall | Sequence[ToolCall] | ModelReply | Callable[[list[ToolOutcome]], Any]

_KEPT = ("end", "tool_calls")
_WORD = re.compile(r"\S+\s*|\s+")


def call(tool: str, /, **arguments: Any) -> ToolCall:
    """A tool call for a script: ``call("execute_command", device_id="hs_1", command="home")``.

    The id is left empty; the backend numbers the calls (``call_1``, ``call_2``, ...),
    skipping any id the conversation has already used.  A ``ToolCall`` written
    with an id of its own keeps it - also if it repeats one, which is how a test
    makes a backend that breaks the rule "ids never repeat".
    """
    return ToolCall(id="", name=tool, arguments=arguments)


class ScriptedBackend(ModelBackend):
    """Plays back ``steps`` as the replies of a model.

    :param steps: the replies, in order (see the module docstring).
    :param model: the name this "model" goes by.
    :param delay_s: pause between the words of a reply, for demos that should
        look like a model typing.  Zero for tests.

    What the conversation looked like from the model's side can be read from
    :attr:`transcript` and the views on it (:attr:`user_texts`,
    :attr:`outcomes`, :attr:`notes`).
    """

    name = "scripted"

    def __init__(self, steps: Iterable[Step] = (), *, model: str = "scripted", delay_s: float = 0.0) -> None:
        self.model = model
        self.delay_s = delay_s
        #: Set by :meth:`start`: what the model was given.
        self.system = ""
        self.tools: list[ToolSpec] = []
        #: The conversation so far, as ``(kind, content)`` pairs: ``("user", text)``,
        #: ``("note", text)``, ``("assistant", ModelReply)``, ``("tool_results", [ToolOutcome, ...])``.
        #: Like every backend's history it only holds complete exchanges.
        self.transcript: list[tuple[str, Any]] = []
        self._steps: list[Step] = list(steps)
        self._used = 0
        self._numbered = 0
        self._ids: set[str] = set()  # every tool-call id handed out so far
        self._started = False
        self._unanswered = False  # is there anything the model has not replied to yet?
        self._pending: list[ToolCall] = []
        self._last_outcomes: list[ToolOutcome] = []
        for step in self._steps:
            if not callable(step):
                self._as_reply(step)  # a mistake in the script should show when it is written

    # -- views, for assertions and for curious readers ------------------------------------------------

    @property
    def user_texts(self) -> list[str]:
        """Everything the person typed, in order."""
        return [content for kind, content in self.transcript if kind == "user"]

    @property
    def notes(self) -> list[str]:
        """Everything the model was told through :meth:`add_note`."""
        return [content for kind, content in self.transcript if kind == "note"]

    @property
    def outcomes(self) -> list[ToolOutcome]:
        """Every tool outcome the model was given, in order."""
        return [outcome for kind, content in self.transcript if kind == "tool_results" for outcome in content]

    @property
    def remaining(self) -> int:
        """How many steps of the script have not been used."""
        return len(self._steps) - self._used

    # -- the contract ------------------------------------------------------------------------------

    async def start(self, *, system: str, tools: Sequence[ToolSpec]) -> None:
        if self._started:
            raise BackendUsageError(
                "the backend was started twice", hint="Create a new backend for a new conversation."
            )
        self.system = system
        self.tools = list(tools)
        self._started = True

    def add_user_text(self, text: str) -> None:
        self._require_started()
        self._require_nothing_pending()
        if not text.strip():
            raise BackendUsageError("the user text is empty", hint="Ask something.")
        self.transcript.append(("user", text))
        self._unanswered = True

    def add_tool_results(self, outcomes: Sequence[ToolOutcome]) -> None:
        self._require_started()
        ordered = match_outcomes(self._pending, outcomes)  # raises, and changes nothing, if they do not fit
        if not self._pending:
            return
        self.transcript.append(("tool_results", ordered))
        self._last_outcomes = ordered
        self._pending = []
        self._unanswered = True

    def add_note(self, text: str) -> None:
        self._require_started()
        self.transcript.append(("note", text))

    def pending_tool_calls(self) -> list[ToolCall]:
        self._require_started()
        return list(self._pending)

    async def generate(self, sink: ReplySink | None = None) -> ModelReply:
        self._require_started()
        self._require_nothing_pending()
        if not self._unanswered:
            raise BackendUsageError(
                "there is nothing new to answer",
                hint="Call add_user_text() or add_tool_results() before generate().",
            )
        sink = sink or NullSink()
        if self._used >= len(self._steps):
            detail = "The script has no more steps: this scripted model has nothing further to say."
            return ModelReply("error", detail=detail, model=self.model)
        step = self._steps[self._used]
        while callable(step):
            step = step(list(self._last_outcomes))
        reply = self._as_reply(step)
        reply.model = reply.model or self.model
        if reply.stop == "tool_calls":
            taken = self._ids | {asked.id for asked in reply.tool_calls if asked.id}
            reply.tool_calls = [
                self._with_id(asked, self._numbered + position, taken)
                for position, asked in enumerate(reply.tool_calls, 1)
            ]

        # The reply "streams".  Nothing has changed yet, so being cancelled here leaves no trace.
        streamed = False
        for word in _WORD.findall(reply.text):
            sink.text(word)
            streamed = True
            await asyncio.sleep(self.delay_s)

        # From here on there is no await: the step is used up and the history changes in one go.
        self._used += 1
        if reply.stop not in _KEPT:
            # A reply that failed is not kept: the history stays as it was, and what was shown is void.
            if streamed:
                sink.discard(reply.stop)
            return dataclasses.replace(reply, tool_calls=[], text="")
        self._numbered += len(reply.tool_calls)
        self._ids.update(asked.id for asked in reply.tool_calls)
        self.transcript.append(("assistant", reply))
        self._pending = list(reply.tool_calls)
        self._unanswered = False
        return reply

    # -- helpers -----------------------------------------------------------------------------------

    @staticmethod
    def _with_id(asked: ToolCall, number: int, taken: set[str]) -> ToolCall:
        """``asked`` with an id: its own, or ``call_<number>`` - the next one up if that is ``taken``."""
        if asked.id:
            return asked
        while f"call_{number}" in taken:
            number += 1
        taken.add(f"call_{number}")
        return dataclasses.replace(asked, id=f"call_{number}")

    @staticmethod
    def _as_reply(step: Any) -> ModelReply:
        """One step of the script as the reply it stands for (always a fresh object)."""
        if isinstance(step, str):
            return ModelReply("end", text=step)
        if isinstance(step, ToolCall):
            return ModelReply("tool_calls", [step])
        if isinstance(step, ModelReply):
            if step.stop not in STOP_REASONS:
                raise BackendUsageError(
                    f"a scripted reply has the unknown stop reason {step.stop!r}",
                    hint=f"Use one of: {', '.join(sorted(STOP_REASONS))}.",
                )
            if (step.stop == "tool_calls") != bool(step.tool_calls):
                raise BackendUsageError(
                    "a scripted reply has tool calls if, and only if, it stops for tool calls",
                    hint='Use ModelReply("tool_calls", [call(...)]) for a reply that asks for tools.',
                )
            return dataclasses.replace(step, tool_calls=list(step.tool_calls), usage=dict(step.usage))
        if isinstance(step, Sequence) and step and all(isinstance(item, ToolCall) for item in step):
            return ModelReply("tool_calls", list(step))
        raise BackendUsageError(
            f"a step of the script is {type(step).__name__}, which is not something a model can reply",
            hint="A step is a str, a ToolCall or a non-empty list of them, a ModelReply, or a callable "
            "that returns one of these.",
        )

    def _require_started(self) -> None:
        if not self._started:
            raise BackendUsageError(
                "the backend has not been started", hint="Await start(system=..., tools=...) first."
            )

    def _require_nothing_pending(self) -> None:
        if self._pending:
            waiting = ", ".join(asked.id for asked in self._pending)
            raise BackendUsageError(
                f"tool calls are waiting for their results: {waiting}",
                hint="Answer them with add_tool_results() first.",
            )
