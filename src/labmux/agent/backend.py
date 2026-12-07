"""The model-provider seam: what a model backend is, and what it promises.

labmux is built for Claude, but the loop that runs tools next to the hardware
must not be welded to one provider.  So the model sits behind a small class.
A *backend* is one conversation with one model: it owns the provider's own
message history and keeps it valid, and it turns one model call into a
:class:`ModelReply`.  Everything that touches the lab - running tools, limits,
interruption, the audit log - lives in :mod:`labmux.agent.loop` and is the
same for every model.  Third parties add a backend through the entry-point
group ``labmux.backends``.

The contract
------------

A backend that keeps these promises can be put under the agent loop without
the loop having to trust it any further.  :func:`labmux.agent.testing.check_backend_contract`
checks them; :class:`labmux.agent.scripted.ScriptedBackend` is the shortest
complete example.

1. **History grows only by complete exchanges.**  A reply that failed, was cut
   by the network, hit the output limit or was refused leaves the history
   exactly as it was before :meth:`ModelBackend.generate`, so that the same
   request can be made again.  The same holds when ``generate()`` is
   cancelled.  A provider may require one exception: a refused request would
   be refused again and again if it stayed, so a backend may take the user
   text that was not answered back out of the history - it must then say so
   in ``ModelReply.detail`` (``AnthropicBackend`` does this).
2. **generate() does not raise for the world's problems.**  The provider is
   down, the network is gone, the credentials are wrong, the model produced
   something unusable: all of that comes back as ``stop="error"`` with a
   ``detail`` that a person can act on.  It raises only for programming
   errors - called before ``start()``, called while tool calls wait for their
   results, called when there is nothing new to answer (:class:`BackendUsageError`).
3. **Tool calls exist only in a reply that stopped for them.**  A reply whose
   ``stop`` is not ``"tool_calls"`` carries no tool calls, and after it
   :meth:`ModelBackend.pending_tool_calls` is empty.  After a reply that did
   stop for tool calls, ``pending_tool_calls()`` lists exactly those calls, in
   order, until :meth:`ModelBackend.add_tool_results` has answered every one
   of them in a single call.  Tool-call ids are never empty and never repeat
   within a conversation: the lab uses them to recognise a call that is made
   twice.  A backend may keep a call of its provider's reply to itself - one
   that must not run, such as a call whose arguments arrived damaged - if it
   also answers that call itself: what it hands out is all the caller has to
   answer.  It never keeps back ``emergency_stop`` or ``stop_device`` over
   the form of their arguments; the toolset takes those in any shape.
4. **The methods that take input do no I/O.**  ``add_user_text``,
   ``add_tool_results`` and ``add_note`` only change the history, so the loop
   can call them at any moment - also while it is being interrupted.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal, Protocol, get_args

from labmux.errors import LabmuxError
from labmux.tools import ToolSpec

__all__ = [
    "STOP_REASONS",
    "BackendUsageError",
    "ModelBackend",
    "ModelReply",
    "NullSink",
    "ReplySink",
    "StopReason",
    "ToolCall",
    "ToolOutcome",
    "match_outcomes",
    "redact",
]

#: Shapes of credentials that turn up in the text of HTTP errors: Anthropic keys, bearer tokens,
#: ``x-api-key: ...`` headers, ``?key=...`` / ``&token=...`` query parameters.
_SECRETS = (
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]+"), "sk-ant-***"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]+"), "Bearer ***"),
    (re.compile(r"(?i)\b(x-api-key|api[_-]key|auth[_-]token)(\s*[:=]\s*)\S+"), r"\1\2***"),
    (re.compile(r"(?i)([?&](?:key|api_key|apikey|token|access_token|sig|signature)=)[^&\s#]+"), r"\1***"),
)


def redact(text: str) -> str:
    """``text`` with everything that looks like a credential masked.

    For text that came from a provider or a network library - an error
    message, a URL - and is about to be shown to a person or logged.
    """
    for pattern, mask in _SECRETS:
        text = pattern.sub(mask, text)
    return text


#: Why a reply ended.  ``end``: the model finished what it wanted to say.
#: ``tool_calls``: it asks for the tools in ``ModelReply.tool_calls`` to be
#: run.  ``max_tokens``: the output limit cut it off.  ``refusal``: the model
#: or its provider declined.  ``context_full``: the conversation no longer
#: fits the model.  ``error``: anything else - see ``ModelReply.detail``.
StopReason = Literal["end", "tool_calls", "max_tokens", "refusal", "context_full", "error"]

#: The values of :data:`StopReason`, for checks at run time.
STOP_REASONS: frozenset[str] = frozenset(get_args(StopReason))


class BackendUsageError(LabmuxError):
    """A backend was used in a way its contract does not allow (a bug in the caller)."""

    code = "backend_misuse"


@dataclass(frozen=True)
class ToolCall:
    """One tool the model asks to have run."""

    #: The provider's id for this call.  It becomes the lab's idempotency key.
    id: str
    name: str
    #: The arguments as the model gave them.  Nothing has validated them yet;
    #: that is the toolset's job.
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ToolOutcome:
    """What the model is told about one tool call."""

    call_id: str
    #: The result as text: ``ToolResult.text``, compact JSON.
    text: str
    is_error: bool = False


@dataclass
class ModelReply:
    """The result of one model call."""

    stop: StopReason
    #: Non-empty only when ``stop == "tool_calls"``.
    tool_calls: list[ToolCall] = field(default_factory=list)
    #: What the model said in a reply that was kept (``end``, ``tool_calls``);
    #: empty for a reply that was not.
    text: str = ""
    #: For a person: why the model refused, what went wrong, what to do next.
    detail: str = ""
    #: The model that actually served the reply.
    model: str = ""
    #: Token counts as the provider reports them (``input_tokens``,
    #: ``output_tokens``, ``cache_read_input_tokens``, ...), added up over
    #: every request this one call needed.
    usage: dict[str, int] = field(default_factory=dict)


class ReplySink(Protocol):
    """Receives a reply while it streams.

    Every method is called from inside ``generate()``, possibly many times a
    second: implementations must be cheap and must not raise.
    """

    def text(self, delta: str) -> None:
        """The next piece of what the model says."""

    def thinking(self, delta: str) -> None:
        """The next piece of the model's reasoning, where the provider shows it."""

    def discard(self, reason: str) -> None:
        """Everything streamed for the current reply is void: it failed or is being asked for again."""


class NullSink:
    """A sink for callers that do not want to watch the reply arrive."""

    def text(self, delta: str) -> None:
        return None

    def thinking(self, delta: str) -> None:
        return None

    def discard(self, reason: str) -> None:
        return None


class ModelBackend(ABC):
    """One conversation with one model.  Owns the provider-native history and keeps it valid.

    See the module docstring for the contract.  The life of a backend::

        await backend.start(system=..., tools=...)        # once
        backend.add_user_text("Heat the plate to 37 degC.")
        reply = await backend.generate(sink)              # one model call
        while reply.stop == "tool_calls":
            outcomes = ...                                # run reply.tool_calls, one outcome each
            backend.add_tool_results(outcomes)
            reply = await backend.generate(sink)
        await backend.close()
    """

    #: Short name of the backend, as used in configuration (``"anthropic"``).
    name: ClassVar[str]
    #: The model this conversation is with, as the provider spells it.  The
    #: agent names itself after it (``model:<this>``) in the audit log.
    model: str = ""

    @abstractmethod
    async def start(self, *, system: str, tools: Sequence[ToolSpec]) -> None:
        """Begin the conversation.  Called once, before anything else.

        ``system`` is the lab's instructions for the model and ``tools`` the
        tools it may ask for; both stay the same for the whole conversation.
        """

    @abstractmethod
    def add_user_text(self, text: str) -> None:
        """Add what the person typed.  No I/O.

        Raises :class:`BackendUsageError` while tool calls wait for results.
        Text added after a reply that was not kept (an error, an interruption)
        joins the text that is still unanswered.
        """

    @abstractmethod
    def add_tool_results(self, outcomes: Sequence[ToolOutcome]) -> None:
        """Answer the pending tool calls: exactly one outcome for each, all at once.  No I/O.

        The order of ``outcomes`` does not matter; a missing, unknown or
        repeated call id raises :class:`BackendUsageError` and changes nothing
        (:func:`match_outcomes` does the checking).
        """

    @abstractmethod
    def add_note(self, text: str) -> None:
        """Tell the model something the user did not type.  No I/O.

        For events on the operator's side ("The emergency stop was engaged.").
        The backend places the note where its provider allows; it reaches the
        model with the next request.
        """

    @abstractmethod
    async def generate(self, sink: ReplySink | None = None) -> ModelReply:
        """Make one model call (with the provider's own retries) and return the reply.

        Never raises for provider, network or model problems; see the contract.
        """

    @abstractmethod
    def pending_tool_calls(self) -> list[ToolCall]:
        """The tool calls of the last reply that still wait for an outcome."""

    async def close(self) -> None:  # noqa: B027 - not abstract on purpose: most backends hold nothing
        """Release what the backend holds (connections).  Safe to call twice."""


def match_outcomes(pending: Sequence[ToolCall], outcomes: Sequence[ToolOutcome]) -> list[ToolOutcome]:
    """Check that ``outcomes`` answer ``pending`` exactly, and return them in the order of the calls.

    The helper behind ``add_tool_results``: every pending call needs exactly
    one outcome and nothing else may be given.  Raises
    :class:`BackendUsageError` otherwise.
    """
    wanted = [call.id for call in pending]
    by_id: dict[str, ToolOutcome] = {}
    for outcome in outcomes:
        if outcome.call_id not in wanted:
            raise BackendUsageError(
                f"no tool call is waiting for a result with the id {outcome.call_id!r}",
                hint="Give results only for the calls listed by pending_tool_calls().",
            )
        if outcome.call_id in by_id:
            raise BackendUsageError(
                f"more than one result was given for the tool call {outcome.call_id!r}",
                hint="Every pending tool call takes exactly one outcome.",
            )
        by_id[outcome.call_id] = outcome
    missing = [call_id for call_id in wanted if call_id not in by_id]
    if missing:
        raise BackendUsageError(
            f"tool calls without a result: {', '.join(missing)}",
            hint="Answer every call listed by pending_tool_calls() in one add_tool_results() call; "
            "a call that was not run still needs an outcome that says so.",
        )
    return [by_id[call_id] for call_id in wanted]
