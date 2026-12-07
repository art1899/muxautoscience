"""Model backend ``acme.status``: the shape of a backend, with no model behind it.

A *backend* is the seam between labmux's agent loop and a model provider
(:mod:`labmux.agent.backend`): it keeps one conversation's history in the
provider's own format and turns one model call into a
:class:`~labmux.agent.ModelReply`.  Running tools, limits, approvals and the
audit log stay in labmux and are the same for every backend.

A backend for a real provider would send its history to that provider in
:meth:`StatusBackend.generate`.  This one answers by rule instead, so that
it runs anywhere and its behaviour is known exactly: whatever it is asked,
it calls the ``get_lab_status`` tool once and then repeats what the tool
returned.  ``labmux chat --backend acme.status`` uses it.  It keeps the four
promises of the backend contract, which
:func:`labmux.agent.testing.check_backend_contract` checks in this package's
tests.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from labmux.agent import (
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

__all__ = ["StatusBackend"]

#: The longest piece of a tool result that is repeated to the person.
_SHOWN_CHARS = 2000


class StatusBackend(ModelBackend):
    """Answers every question with the lab's status.

    :param model: the name this "model" goes by; the agent records it as
        ``model:<name>`` in the audit log.  Accepted because ``labmux chat
        --model`` and ``agent.model`` pass it to every backend.
    """

    name = "acme.status"

    def __init__(self, *, model: str = "acme-status") -> None:
        self.model = model
        self._started = False
        self._tool_names: set[str] = set()
        #: The conversation, as (kind, content) pairs.  Grows only by complete exchanges.
        self.history: list[tuple[str, Any]] = []
        self._pending: list[ToolCall] = []
        self._outcomes: list[ToolOutcome] | None = None
        self._unanswered = False
        self._calls = 0

    async def start(self, *, system: str, tools: Sequence[ToolSpec]) -> None:
        if self._started:
            raise BackendUsageError("the backend was started twice", hint="Create a new backend.")
        self._started = True
        self._tool_names = {tool.name for tool in tools}
        self.history.append(("system", system))

    def add_user_text(self, text: str) -> None:
        self._require_started()
        if self._pending:
            raise BackendUsageError(
                "tool calls are waiting for their results", hint="Call add_tool_results() first."
            )
        self.history.append(("user", text))
        self._unanswered = True

    def add_tool_results(self, outcomes: Sequence[ToolOutcome]) -> None:
        self._require_started()
        ordered = match_outcomes(self._pending, outcomes)  # raises, and changes nothing, if they do not fit
        self.history.append(("tool_results", ordered))
        self._outcomes = ordered
        self._pending = []
        self._unanswered = True

    def add_note(self, text: str) -> None:
        self._require_started()
        self.history.append(("note", text))

    def pending_tool_calls(self) -> list[ToolCall]:
        return list(self._pending)

    async def generate(self, sink: ReplySink | None = None) -> ModelReply:
        self._require_started()
        if self._pending:
            raise BackendUsageError(
                "tool calls are waiting for their results", hint="Call add_tool_results() first."
            )
        if not self._unanswered:
            raise BackendUsageError(
                "there is nothing new to answer", hint="Call add_user_text() or add_tool_results() first."
            )
        sink = sink or NullSink()
        # A real backend would call its provider here, and on any failure return
        # ModelReply("error", detail=...) with the history left exactly as it was.
        if self._outcomes is None:
            if "get_lab_status" not in self._tool_names:
                return ModelReply(
                    "error", detail="this backend needs the get_lab_status tool", model=self.model
                )
            self._calls += 1
            asked = ToolCall(id=f"status_{self._calls}", name="get_lab_status", arguments={})
            reply = ModelReply("tool_calls", [asked], model=self.model)
            self._pending = [asked]
        else:
            outcome = self._outcomes[0]
            shown = outcome.text[:_SHOWN_CHARS]
            text = (
                f"The lab status could not be read: {shown}" if outcome.is_error else f"Lab status: {shown}"
            )
            sink.text(text)
            reply = ModelReply("end", text=text, model=self.model)
            self._outcomes = None
        self.history.append(("assistant", reply))
        self._unanswered = False
        return reply

    def _require_started(self) -> None:
        if not self._started:
            raise BackendUsageError("the backend has not been started", hint="Await start() first.")
