"""AnthropicBackend: Claude through the Messages API, as a manual, streaming tool loop.

labmux runs next to the hardware, so the loop that executes tools must run
here, with a human in it.  This backend therefore uses the plain Messages API
through the official ``anthropic`` SDK (optional: ``pip install
'labmux[chat]'``) and nothing that would run tools elsewhere: it sends the
conversation, streams the reply, and hands the tool calls of a *complete*
reply to the agent loop (:mod:`labmux.agent.loop`).

What it sends
-------------

* ``model`` (default ``claude-opus-5-5``), ``max_tokens``, adaptive thinking
  with a summary to show, and ``output_config.effort``.  No sampling
  parameters and no ``tool_choice``.
* The tools from :class:`labmux.tools.ToolSpec` - name, description and input
  schema - sorted by name, the same in every request.
  ``eager_input_streaming`` is deliberately not set: the API then buffers and
  validates tool input before this code sees it.
* Prompt caching in two places: a breakpoint on the system prompt, which
  covers the tools and the instructions, and the API's automatic breakpoint on
  the growing conversation (or, with ``auto_cache=False``, the same breakpoint
  set by hand on the last user turn of each request).  Both use ``cache_ttl``.

How the history is kept
-----------------------

The contract of :mod:`labmux.agent.backend` applies; this is how it is met.

* An assistant turn enters the history only if the reply completed
  (``end_turn``, ``stop_sequence``, ``tool_use``, ``pause_turn``), and then
  unchanged, thinking blocks included.  All tool results of one reply go into
  one user message, in the order of the calls.
* ``max_tokens``, a refusal, ``model_context_window_exceeded``, a stream that
  ended early, an error from the API, an unknown stop reason, tool calls in a
  reply that did not stop for them: nothing is kept, no tool call is handed
  out, and the same request can be made again.
* Tool input is not trusted because it parsed.  The SDK's tolerant parser can
  turn JSON that was cut off into a complete-looking object (``15`` for
  ``1500``), so the text of every tool input is parsed again, strictly, and
  compared.  A reply with tool input that fails this - or that the SDK could
  not read at all - is discarded as a whole and the request is made again, up
  to two more times; then the reply is an error.
* That check must not hold back a request to stop.  ``Toolset.call`` carries
  out ``emergency_stop`` and ``stop_device`` whatever their arguments look
  like, on purpose, and a check in front of it would undo that.  So a
  *complete* reply (it stopped for tool calls) that contains one of the two is
  kept even if tool input in it is damaged: the stops are handed out as they
  arrived (input that is not an object becomes ``{}``), and this backend
  itself answers every other call of that reply as not run.  A call of that
  reply whose input arrived damaged is kept in the history with an empty
  input: what the parser made of it is not something the model asked for.  Two things are
  still not acted on, whatever they contain: a reply that did not complete
  (without a stop reason nobody can say that the model had finished asking),
  and a reply whose tool calls have no usable ids (no result could be matched
  to them, and the conversation would be lost); both are asked for again.
* A refused request would be refused again as long as it is in the history,
  so the user text that no reply has answered yet is taken out (and
  ``detail`` says so).  This is the one place where a failed reply changes
  the history.  The other is ``pause_turn``, which the API requires to be
  sent back as it is: the paused part is kept and the request continued here,
  a bounded number of times.
* Notes (:meth:`AnthropicBackend.add_note`) are sent as a ``system`` message
  directly after the user turn they follow, the one position where the API
  takes them; they are sent once and stay in the history at that position.
  Where a platform rejects that, they ride as a ``<system-reminder>`` text
  block at the end of the user turn - chosen with ``system_notes=False``, or
  by the backend itself after a request with a note came back as a 400.

A request the API rejects
-------------------------

None of this was run against the live API (see the end of this text), and
platforms differ in what they take.  So a 400 on the first request of a
conversation is not reported at once: the request is sent again in a plainer
form - first without the API's own retry on another model, the automatic
cache breakpoint and notes as ``system`` messages, then without thinking and
effort settings and without any cache marker - and the backend stays in the
form that was accepted.  A log line says what was given up.  If no form is
accepted, the reply reports the first rejection.  Once a request of the
conversation has been accepted, a later 400 is reported as it is.

Refusals and other models
-------------------------

``fallbacks`` says what happens when the model declines a request.
``"server"``: the API itself retries on the model it recommends (a beta;
Claude API and Claude on Google Cloud).  ``"client"``: the SDK client was
built with ``BetaRefusalFallbackMiddleware``, which re-sends on the models it
was given (other platforms).  ``"retry"``: this backend re-sends on
``retry_model`` and stays there.  ``"off"``: the refusal is the reply.  With
``"server"`` and ``"client"``, ``retry_model`` is an optional backstop for a
refusal those mechanisms hand back.  After a hand-over inside one reply, what
the declining model produced before it is not acted on: its tool calls are
dropped and only text is kept, as the API documents.

Credentials
-----------

This module never reads, stores, logs or echoes a credential.  Without an
injected ``client`` it builds the SDK's zero-argument ``AsyncAnthropic()``,
which finds either ``ANTHROPIC_API_KEY`` or the profile written by ``ant auth
login`` by itself.  When the SDK reports missing or rejected credentials, the
reply says how to sign in.  Error texts from the API are cut to a sensible
length and anything in them that looks like a key is masked.

What was simplified, relative to the reference loop this was ported from
----------------------------------------------------------------------

* Running tools, asking for approval, validating arguments against the
  schema, unknown tools, read-only calls in parallel, a cap on steps: not
  here.  They are the business of ``Agent``, ``Toolset`` and ``Lab``, which do
  them for every backend (and run calls strictly one at a time).
* ``strict`` tool definitions are not sent: ``ToolSpec`` does not say which
  schemas fit the strict subset, and the toolset validates every call anyway.
* A tool call with damaged input is not answered with an error result while
  its siblings run; the whole reply is discarded and asked for again (see
  above).  The seam has no way to say "this call must not run", and a reply
  that arrived damaged is not one to act on in part - except for its requests
  to stop.
* Provider errors are returned as replies (``stop="error"``) instead of being
  raised to a wrapper; the texts are the reference's, with the sign-in hint
  in the order the project uses.
* The reference's client factory for other platforms is not ported: such a
  client is injected, and ``fallbacks``, ``system_notes`` and ``auto_cache``
  are set by whoever knows the platform.  Without ``fallbacks``, only the
  Claude API client and the Google Cloud one get ``"server"``.
* Usage is reported as one sum per ``generate()``, responses that were thrown
  away included.  A response whose stream could not be read to its end adds
  what it had reported when it began - its input, and next to nothing of its
  output, because that count arrives last.

None of this has been run against the live API: the request and stream
shapes come from the SDK (2.17) driven through a fake transport.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import logging
from collections.abc import Mapping, Sequence
from types import SimpleNamespace
from typing import Any, Literal, get_args

from labmux.agent.backend import (
    BackendUsageError,
    ModelBackend,
    ModelReply,
    NullSink,
    ReplySink,
    StopReason,
    ToolCall,
    ToolOutcome,
    match_outcomes,
    redact,
)
from labmux.errors import ConfigurationError
from labmux.tools import ToolSpec

__all__ = ["DEFAULT_MODEL", "FALLBACK_BETA", "SIGN_IN_HINT", "AnthropicBackend", "Fallbacks"]

log = logging.getLogger(__name__)

DEFAULT_MODEL = "claude-opus-5-5"
#: The beta that lets the API retry a declined request on another model.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
#: What a person is told when the SDK has no credentials, or the API rejects them.
SIGN_IN_HINT = "Run `ant auth login` (browser sign-in to the Claude Console), or set ANTHROPIC_API_KEY."

Fallbacks = Literal["server", "client", "retry", "off"]

_OVERLOADED = "Claude is overloaded right now. No new action was started; retry shortly."
_COMPLETE = frozenset({"end_turn", "stop_sequence", "tool_use", "pause_turn"})  # replies that may be kept
_PARSE_RETRIES = 2  # ask again this many times when the tool input of a reply cannot be trusted
_MAX_PAUSES = 5  # continue a paused reply this many times within one generate()
_MAX_DETAIL = 600  # characters of a provider's error text passed on to a person
#: The SDK clients of the platforms whose API takes ``fallbacks`` itself.
_SERVER_SIDE_FALLBACKS = ("AsyncAnthropic", "AsyncAnthropicGoogleCloud")
#: The tools the toolset carries out whatever their arguments look like.  A check here must not
#: hold them back either: a request to stop is not refused over the form it arrived in.
_STOP_TOOLS = frozenset({"emergency_stop", "stop_device"})
#: What a stream that ends before its first event amounts to: a reply that was cut off.
_NO_MESSAGE = SimpleNamespace(stop_reason=None, content=[], model="", usage=None)
_NOT_RUN = (
    '{"error":{"code":"not_run","message":"Not run: tool input in this reply arrived damaged (cut off, '
    "or not what the model wrote), so nothing of the reply was carried out except its requests to stop. "
    'Input that arrived damaged is shown as {}: what it said could not be read.",'
    '"retryable":false,"hint":"Look at the results of the stop first. Then make this call again if it is '
    'still wanted, with the values from the conversation - not from this call."}}'
)


def _load_sdk() -> Any:
    """The ``anthropic`` package, imported only when a backend is actually started."""
    try:
        return importlib.import_module("anthropic")
    except ImportError as exc:
        raise ConfigurationError(
            "the anthropic package, which talks to Claude, is not installed",
            hint="Install it with: pip install 'labmux[chat]'",
        ) from exc


def _clean(value: object) -> str:
    """A provider's text, fit to show: one line, nothing that looks like a credential, not endless."""
    text = redact(" ".join(str(value).split()))
    return text if len(text) <= _MAX_DETAIL else text[:_MAX_DETAIL] + "..."


def _add_usage(total: dict[str, int], reported: Any) -> None:
    """Add the integer counters of one response's usage to ``total`` (nested breakdowns are left out)."""
    if reported is None:
        return
    fields = reported.model_dump() if hasattr(reported, "model_dump") else reported
    if not isinstance(fields, Mapping):
        return
    for name, count in fields.items():
        if isinstance(count, int) and not isinstance(count, bool):
            total[name] = total.get(name, 0) + count


def _usable_content(message: Any) -> tuple[list[Any], list[tuple[int, Any]]]:
    """(assistant content to send back, tool calls that may run as (block index, tool_use block)).

    Normally that is the content unchanged, thinking blocks included.  After a
    hand-over to another model inside the reply, the blocks the declining
    model produced before the *last* ``fallback`` block are no longer part of
    the turn: its thinking and tool_use blocks are dropped and never
    executed, while text and the ``fallback`` blocks stay where they were.
    """
    blocks = list(message.content)
    cut = max((i for i, block in enumerate(blocks) if block.type == "fallback"), default=-1)
    kept = [(i, block) for i, block in enumerate(blocks) if i >= cut or block.type in ("text", "fallback")]
    return [block for _, block in kept], [(i, block) for i, block in kept if block.type == "tool_use"]


def _unmatchable(calls: Sequence[tuple[int, Any]]) -> bool:
    """Could no result be matched to these calls (an id missing, or used twice)?"""
    ids = [block.id for _, block in calls]
    return len(set(ids)) != len(ids) or not all(isinstance(call_id, str) and call_id for call_id in ids)


def _damaged(block: Any, streamed: str | None) -> bool:
    """Can the input of this tool call not be trusted to be what the model meant?"""
    if not isinstance(block.input, dict):
        return True
    if streamed is None:
        return False
    try:
        # The SDK's parser tolerates JSON that stops early; this one does not.
        return bool(json.loads(streamed or "{}") != block.input)
    except ValueError:
        return True


def _plain(content: Any) -> Any:
    """Message content as plain JSON-compatible data (SDK blocks become dicts)."""
    if not isinstance(content, list):
        return content
    plain = []
    for block in content:
        if isinstance(block, dict):
            plain.append(dict(block))
        elif hasattr(block, "model_dump"):
            plain.append(block.model_dump(mode="json", exclude_unset=True, by_alias=True))
        else:
            plain.append(block)
    return plain


class _Shown:
    """Passes a reply on to the caller's sink and remembers whether there is anything to take back."""

    def __init__(self, sink: ReplySink) -> None:
        self._sink = sink
        self._anything = False

    def text(self, delta: str) -> None:
        self._anything = True
        self._sink.text(delta)

    def thinking(self, delta: str) -> None:
        self._anything = True
        self._sink.thinking(delta)

    def void(self, reason: str) -> None:
        """The attempt in progress is not kept: tell the sink, if it was shown anything of it."""
        if self._anything:
            self._anything = False
            self._sink.discard(reason)

    def kept(self) -> None:
        """What was shown belongs to a reply that was kept; a later failure does not void it."""
        self._anything = False


class AnthropicBackend(ModelBackend):
    """One conversation with Claude.

    All options are keyword-only.

    :param model: the model to ask, spelled the way the platform spells it.
    :param max_tokens: room for thinking and reply together.
    :param effort: ``output_config.effort`` (``low`` ... ``max``; ``medium`` is
        the API's own default for the default model).  Keep it fixed for a
        conversation: changing it invalidates the prompt cache.
    :param cache_ttl: lifetime of the prompt cache: ``"5m"``, or ``"1h"`` (a
        cache write then costs twice as much) when requests of one
        conversation are usually more than five minutes apart - people at a
        bench often are.
    :param client: an SDK client built elsewhere - this is how tests come in,
        and other platforms (``AsyncAnthropicBedrock``, ``AsyncAnthropicVertex``,
        ``AsyncAnthropicFoundry``, ...).  It is not closed by :meth:`close`.
        Default: the SDK's zero-argument ``AsyncAnthropic()``.
    :param fallbacks: what to do when the model declines a request -
        ``"server"``, ``"client"``, ``"retry"`` or ``"off"``; see the module
        docstring.  Default: ``"server"`` on the Claude API and on Claude on
        Google Cloud, ``"off"`` for any other client.
    :param retry_model: the model for ``"retry"``; with ``"server"`` and
        ``"client"`` an optional backstop.
    :param system_notes: send notes as ``system`` messages (``True``) or as
        ``<system-reminder>`` blocks in the user turn (``False``, for
        platforms that reject the former).
    :param auto_cache: use the API's automatic cache breakpoint (``True``) or
        set it by hand (``False``, for platforms that reject the top-level
        ``cache_control`` field).
    :param thinking_display: ``"summarized"`` shows a summary of the model's
        reasoning (it arrives as thinking deltas); ``"omitted"`` does not.
    """

    name = "anthropic"

    def __init__(
        self,
        *,
        model: str = DEFAULT_MODEL,
        max_tokens: int = 64_000,
        effort: str = "medium",
        cache_ttl: Literal["5m", "1h"] = "5m",
        client: Any = None,
        fallbacks: Fallbacks | None = None,
        retry_model: str = "",
        system_notes: bool = True,
        auto_cache: bool = True,
        thinking_display: Literal["summarized", "omitted"] = "summarized",
    ) -> None:
        if not isinstance(model, str) or not model.strip():
            raise ConfigurationError("the model name is empty", hint=f"Leave it out to use {DEFAULT_MODEL}.")
        if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens < 1:
            raise ConfigurationError(
                f"max_tokens must be a positive whole number, not {max_tokens!r}",
                hint="The default, 64000, leaves room for thinking and a long reply.",
            )
        if not isinstance(effort, str) or not effort.strip():
            raise ConfigurationError("effort is empty", hint="Use low, medium, high, xhigh or max.")
        if cache_ttl not in ("5m", "1h"):
            raise ConfigurationError(
                f"cache_ttl must be '5m' or '1h', not {cache_ttl!r}", hint="Use '5m' or '1h'."
            )
        if fallbacks is not None and fallbacks not in get_args(Fallbacks):
            raise ConfigurationError(
                f"unknown fallbacks mode {fallbacks!r}",
                hint=f"Use one of: {', '.join(get_args(Fallbacks))}; or leave it out.",
            )
        if fallbacks == "retry" and not retry_model.strip():
            raise ConfigurationError(
                "fallbacks='retry' needs the model to retry on",
                hint="Pass retry_model=..., or choose another fallbacks mode.",
            )
        if thinking_display not in ("summarized", "omitted"):
            raise ConfigurationError(
                f"thinking_display must be 'summarized' or 'omitted', not {thinking_display!r}",
                hint="Use 'summarized' to show the model's reasoning, 'omitted' to hide it.",
            )
        self.model = model
        self.max_tokens = max_tokens
        self.effort = effort
        self.cache_ttl = cache_ttl
        #: ``None`` until :meth:`start` has looked at the client.
        self.fallbacks: Fallbacks | None = fallbacks
        self.retry_model = retry_model.strip()
        self.system_notes = system_notes
        self.auto_cache = auto_cache
        self.thinking_display = thinking_display
        self._client = client
        self._owns_client = False
        self._sdk: Any = None
        self._pin: Any = None  # keeps "client" fallbacks on the model that accepted
        self._started = False
        self._closed = False
        self._generating = False
        self._cache: dict[str, str] = {"type": "ephemeral"}
        self._system: list[dict[str, Any]] = []
        self._tools: list[dict[str, Any]] = []
        # The conversation.  Messages are replaced, never mutated, so a shallow copy is a snapshot.
        self._messages: list[dict[str, Any]] = []
        self._notes: list[str] = []  # waiting for a position where they are legal
        self._pending: list[ToolCall] = []
        self._order: list[
            str
        ] = []  # the ids of every tool call of the last reply, in the order of its blocks
        self._withheld: dict[str, ToolOutcome] = {}  # the answers this backend owes itself (see _converse)
        self._unanswered = 0  # text blocks at the end of the open user turn that no reply has answered
        self._paused = False  # the history ends with a paused assistant turn that can be continued
        self._accepted = False  # the API has taken a request of this conversation in its current form
        self._plainness = 0  # how much of the optional request form was given up after a 400 (0, 1, 2)

    # -- the contract ------------------------------------------------------------------------------

    async def start(self, *, system: str, tools: Sequence[ToolSpec]) -> None:
        if self._started:
            raise BackendUsageError(
                "the backend was started twice", hint="Create a new backend for a new conversation."
            )
        sdk = _load_sdk()
        if self._client is None:
            try:
                # No arguments: finding the credential is the SDK's business.
                self._client = sdk.AsyncAnthropic()
            except sdk.AnthropicError as exc:
                sign_in = self._is(sdk, exc, "CredentialsError", "WorkloadIdentityError")
                raise ConfigurationError(
                    f"the Claude API client could not be set up: {_clean(exc)}",
                    hint=SIGN_IN_HINT if sign_in else "Check the installation of the anthropic package.",
                ) from None
            self._owns_client = True
        if self.fallbacks is None:
            known = type(self._client).__name__ in _SERVER_SIDE_FALLBACKS
            self.fallbacks = "server" if known else "off"
        if self.fallbacks == "client":
            self._pin = sdk.BetaFallbackState()
        self._sdk = sdk
        if self.cache_ttl != "5m":
            self._cache = {"type": "ephemeral", "ttl": self.cache_ttl}
        if system.strip():
            self._system = [{"type": "text", "text": system, "cache_control": self._cache}]
        # Sorted, and built once: the tool definitions are part of the cached prefix of every request.
        self._tools = [
            {"name": spec.name, "description": spec.description, "input_schema": spec.input_schema}
            for spec in sorted(tools, key=lambda spec: spec.name)
        ]
        self._started = True

    def add_user_text(self, text: str) -> None:
        self._require_usable()
        self._require_nothing_pending()
        if not text.strip():
            raise BackendUsageError("the user text is empty", hint="Ask something.")
        block = {"type": "text", "text": text}
        if self._messages and self._messages[-1]["role"] == "user":
            # An open user turn - tool results, or text no reply has answered: the new text joins it.
            self._messages[-1] = {"role": "user", "content": [*self._messages[-1]["content"], block]}
        else:
            self._messages.append({"role": "user", "content": [block]})
        self._unanswered += 1
        self._paused = False

    def add_tool_results(self, outcomes: Sequence[ToolOutcome]) -> None:
        self._require_usable()
        ordered = match_outcomes(self._pending, outcomes)  # raises, and changes nothing, if they do not fit
        if not self._pending:
            return
        # One result for every tool call of the reply, in the order of the calls: those the caller
        # gives, and those this backend owes for calls it did not hand out.
        answers = {outcome.call_id: outcome for outcome in ordered} | self._withheld
        blocks: list[dict[str, Any]] = []
        for call_id in self._order:
            outcome = answers[call_id]
            block: dict[str, Any] = {"type": "tool_result", "tool_use_id": call_id, "content": outcome.text}
            blocks.append({**block, "is_error": True} if outcome.is_error else block)
        self._messages.append({"role": "user", "content": blocks})  # ALL results, ONE message
        self._pending, self._order, self._withheld = [], [], {}
        self._unanswered = 0

    def add_note(self, text: str) -> None:
        self._require_usable()
        if text.strip():
            self._notes.append(text.strip())

    def pending_tool_calls(self) -> list[ToolCall]:
        self._require_usable()
        return list(self._pending)

    async def generate(self, sink: ReplySink | None = None) -> ModelReply:
        self._require_usable()
        self._require_nothing_pending()
        if self._generating:
            raise BackendUsageError(
                "generate() is already running for this conversation", hint="Make one model call at a time."
            )
        if not self._paused and (not self._messages or self._messages[-1]["role"] != "user"):
            raise BackendUsageError(
                "there is nothing new to answer",
                hint="Call add_user_text() or add_tool_results() before generate().",
            )
        shown = _Shown(sink or NullSink())
        usage: dict[str, int] = {}
        self._generating = True
        try:
            return await self._converse(shown, usage)
        except Exception as exc:
            failure = self._explain(exc)
            if failure is None:
                raise  # not the provider's doing: a bug here, or in the caller's sink
            stop, detail = failure
            shown.void("error")
            return ModelReply(stop, detail=detail, model=self.model, usage=usage)
        finally:
            self._generating = False

    async def close(self) -> None:
        """Close the SDK client if this backend built it.  A client that was handed in stays open."""
        if self._closed:
            return
        self._closed = True
        if self._owns_client and self._client is not None:
            await self._client.close()

    def history(self) -> list[dict[str, Any]]:
        """A plain copy of the conversation as it would be sent, for tests and debugging."""
        return [
            {"role": message["role"], "content": _plain(message["content"])} for message in self._messages
        ]

    # -- one model call ----------------------------------------------------------------------------

    async def _converse(self, shown: _Shown, usage: dict[str, int]) -> ModelReply:
        said: list[str] = []  # the text of paused parts of this reply, already kept
        untrusted = 0
        pauses = 0
        rejected: Exception | None = None  # the first 400 of this call, if a plainer form was tried after it
        while True:
            # Notes can only be attached directly after a user turn (tool results included).
            notes = list(self._notes) if self._messages[-1]["role"] == "user" else []
            request = self._with_notes(notes)
            try:
                message, raw = await self._stream(request, shown, usage)
            except Exception as exc:
                if notes and self.system_notes and self._is(self._sdk, exc, "BadRequestError"):
                    # Role "system" inside `messages` may not be accepted here: send notes in the user turn.
                    self.system_notes = False
                    shown.void("error")
                    continue
                if self._is(self._sdk, exc, "BadRequestError") and not self._too_long(exc):
                    given_up = self._step_down()
                    if given_up is not None:
                        # The platform or the model may not take the newer parts of the request:
                        # ask again in a plainer form before reporting anything to the person.
                        log.warning(
                            "the API rejected the request (%s); asking again without %s",
                            _clean(getattr(exc, "message", None) or exc),
                            given_up,
                        )
                        rejected = rejected or exc
                        shown.void("error")
                        continue
                    if rejected is not None:
                        raise rejected from None  # the first rejection says most about the request
                raise
            self._accepted = True
            if message is None:  # the SDK could not read what the model sent
                shown.void("unparseable_tool_input")
                untrusted += 1
                if untrusted > _PARSE_RETRIES:
                    return self._gave_up(usage)
                continue
            reason = message.stop_reason
            served = str(getattr(message, "model", "") or self.model)
            if reason not in _COMPLETE:
                # A refusal, max_tokens, a full context window, a cut stream (None), anything unknown:
                # nothing is kept and nothing is handed out.
                shown.void(str(reason) if reason else "incomplete_stream")
                if reason == "refusal":
                    if self.fallbacks != "off" and self.retry_model not in ("", self.model):
                        self.model = self.retry_model  # same history, other model, from now on
                        continue
                    return self._refused(message, served, usage)
                return ModelReply(*self._incomplete(reason), model=served, usage=usage)
            content, calls = _usable_content(message)
            if not content:
                # A documented corner: an empty end of turn.  Nothing is kept; the user turn stays open.
                detail = (
                    "The model ended its turn without saying anything; nothing was added to the conversation."
                )
                return ModelReply("end", text="".join(said), detail=detail, model=served, usage=usage)
            if calls and reason != "tool_use":
                shown.void("inconsistent_reply")
                detail = (
                    "The reply contained tool calls although it did not stop for them; nothing from it was "
                    "kept or run. Ask again."
                )
                return ModelReply("error", detail=detail, model=served, usage=usage)
            damaged = [block for index, block in calls if _damaged(block, raw.get(index))]
            stops = [(index, block) for index, block in calls if block.name in _STOP_TOOLS]
            if _unmatchable(calls) or (damaged and not stops):
                shown.void("damaged_tool_input")
                untrusted += 1
                if untrusted > _PARSE_RETRIES:
                    return self._gave_up(usage)
                continue
            withheld: dict[str, ToolOutcome] = {}
            if damaged:
                # The reply asks for something to be stopped.  That is not put off until the model has
                # been asked again: the reply is kept, its requests to stop are handed out as they
                # arrived (the toolset takes them in any shape), and every other call of it is
                # answered here, as not run.
                log.warning(
                    "tool input arrived damaged in a reply that asks for a stop: only %s handed out",
                    ", ".join(f"{block.name} ({block.id})" for _, block in stops),
                )
                withheld = {
                    block.id: ToolOutcome(block.id, _NOT_RUN, is_error=True)
                    for _, block in calls
                    if block.name not in _STOP_TOOLS
                }
                calls = stops
                # What the tolerant parser made of damaged input ("15" for "1500") must not enter the
                # history as something the model asked for: a model told to make the call again would
                # copy it.  Damaged calls that were not run keep an empty input (the API takes tool
                # input back only as an object, which is also why a stop's non-object input becomes {}).
                unreadable = {block.id for block in damaged if block.name not in _STOP_TOOLS}
                content = [
                    block.model_copy(update={"input": {}})
                    if block.type == "tool_use"
                    and (block.id in unreadable or not isinstance(block.input, dict))
                    else block
                    for block in content
                ]

            # The reply is complete and usable.  From here to the return there is no await: the
            # history changes in one go or not at all.
            text = "".join(block.text for block in content if block.type == "text")
            self._messages[:] = [*request, {"role": "assistant", "content": content}]
            del self._notes[: len(notes)]
            self._unanswered = 0
            shown.kept()
            if reason == "pause_turn":
                # Only with server-side tools, which labmux does not use; handled as the API asks:
                # send the paused turn back as it is, with nothing in between.
                said.append(text)
                self._paused = True
                pauses += 1
                if pauses > _MAX_PAUSES:
                    detail = (
                        f"The model paused {pauses} times in a row without finishing its reply. What it "
                        "said so far is kept; ask again to let it continue."
                    )
                    return ModelReply("error", detail=detail, model=served, usage=usage)
                continue
            self._paused = False
            self._pending = [
                ToolCall(block.id, block.name, block.input if isinstance(block.input, dict) else {})
                for _, block in calls
            ]
            self._order = [block.id for block in content if block.type == "tool_use"]
            self._withheld = withheld
            stop: StopReason = "tool_calls" if self._pending else "end"
            return ModelReply(stop, list(self._pending), "".join([*said, text]), model=served, usage=usage)

    def _with_notes(self, notes: list[str]) -> list[dict[str, Any]]:
        """The conversation plus the queued notes, at the one position where they are legal."""
        if not notes:
            return list(self._messages)
        note = "\n".join(notes)
        if self.system_notes:  # a system message directly after the user turn, as the last entry
            return [*self._messages, {"role": "system", "content": note}]
        last = self._messages[-1]  # otherwise: a text block AFTER the tool results of the open user turn
        reminder = {"type": "text", "text": f"<system-reminder>\n{note}\n</system-reminder>"}
        return [*self._messages[:-1], {"role": "user", "content": [*last["content"], reminder]}]

    def _open(self, messages: list[dict[str, Any]]) -> Any:
        params: dict[str, Any] = {"model": self.model, "max_tokens": self.max_tokens, "messages": messages}
        plain = self._plainness >= 2  # the oldest form of the request: nothing optional in it
        if not plain:
            params["thinking"] = {"type": "adaptive", "display": self.thinking_display}
            params["output_config"] = {"effort": self.effort}
        if self._system:
            # With its breakpoint (caches tools + system) - or, in the plain form, without any marker.
            params["system"] = (
                [{"type": "text", "text": block["text"]} for block in self._system] if plain else self._system
            )
        if self._tools:
            params["tools"] = self._tools
        if plain:
            pass  # no cache markers at all
        elif self.auto_cache:  # automatic caching of the growing conversation; same lifetime as above
            params["cache_control"] = self._cache
        else:  # the same breakpoint set by hand, on a copy: the stored history never carries a marker
            at = max(i for i, message in enumerate(messages) if message["role"] == "user")
            *head, last = messages[at]["content"]
            marked = {"role": "user", "content": [*head, {**last, "cache_control": self._cache}]}
            params["messages"] = [*messages[:at], marked, *messages[at + 1 :]]
        if self.fallbacks == "server":  # beta namespace: the same request, the beta header, `fallbacks`
            return self._client.beta.messages.stream(betas=[FALLBACK_BETA], fallbacks="default", **params)
        if self.fallbacks == "client":  # the SDK's middleware only acts on client.beta.messages requests
            return self._client.beta.messages.stream(**params)
        return self._client.messages.stream(**params)

    async def _stream(
        self, messages: list[dict[str, Any]], shown: _Shown, usage: dict[str, int]
    ) -> tuple[Any, dict[int, str]]:
        """Send one request and follow the stream.

        Returns the final message and, per content-block index, the tool-input
        JSON exactly as it was streamed.  The message is ``None`` when the
        SDK could not read the stream (unparseable tool input, a corrupt
        frame).  Errors of the API and the network propagate.

        What the response reported as its usage is added to ``usage`` however
        the stream ends: a response that is thrown away was paid for too.  The
        output count arrives last, so one that could not be read to its end
        adds little more than its input.
        """
        raw: dict[int, str] = {}
        reported: Any = None
        try:
            with self._pin if self._pin is not None else contextlib.nullcontext():
                async with self._open(messages) as stream:
                    events = aiter(stream)
                    while True:
                        try:  # guards the SDK's own iteration only, never the sink below
                            event = await anext(events, None)
                        except ValueError:  # "Unable to parse tool parameter JSON from model ..."
                            return None, raw
                        if event is None:
                            if reported is None:  # it ended before it began: the SDK has no message
                                return _NO_MESSAGE, raw
                            message = await stream.get_final_message()
                            reported = getattr(message, "usage", None)
                            return message, raw
                        kind = event.type
                        if kind == "text":
                            shown.text(event.text)
                        elif kind == "thinking":
                            shown.thinking(event.thinking)
                        elif kind == "content_block_delta" and event.delta.type == "input_json_delta":
                            raw[event.index] = raw.get(event.index, "") + event.delta.partial_json
                        elif kind == "message_start":
                            reported = event.message.usage
        finally:
            _add_usage(usage, reported)

    # -- replies that are not kept -----------------------------------------------------------------

    def _incomplete(self, reason: Any) -> tuple[StopReason, list[ToolCall], str, str]:
        """(stop, no tool calls, no text, detail) for a reply that did not complete."""
        if reason == "max_tokens":
            detail = f"It reached the limit of {self.max_tokens} output tokens."
            return "max_tokens", [], "", detail
        if reason == "model_context_window_exceeded":
            return "context_full", [], "", "The conversation no longer fits the model's context window."
        if reason is None:
            detail = (
                "The reply was cut off before it was complete (the connection closed early); nothing from "
                "it was kept or run. Ask again to retry."
            )
            return "error", [], "", detail
        detail = (
            f"The model stopped for a reason this version of labmux does not know ({_clean(reason)}); "
            "nothing from the reply was kept or run."
        )
        return "error", [], "", detail

    def _refused(self, message: Any, served: str, usage: dict[str, int]) -> ModelReply:
        details = getattr(message, "stop_details", None)  # informational; the stop reason decides
        explanation = _clean(getattr(details, "explanation", None) or "")
        category = getattr(details, "category", None)
        log.info("the model declined a request (category: %s)", category or "not given")
        parts = [explanation or "The model gave no explanation."]
        if category:
            parts.append(f"(Category: {_clean(category)}.)")
        if self._take_back():
            parts.append(
                "Your last message was taken out of the conversation so that it is not sent again; "
                "rephrase it or ask something else."
            )
        return ModelReply("refusal", detail=" ".join(parts), model=served, usage=usage)

    def _take_back(self) -> bool:
        """Remove the user text that no reply has answered.  Tool results stay: what ran is on the record."""
        if not self._unanswered or not self._messages or self._messages[-1]["role"] != "user":
            return False
        content = self._messages[-1]["content"][: -self._unanswered]
        if content:
            self._messages[-1] = {"role": "user", "content": content}
        else:
            self._messages.pop()
        self._unanswered = 0
        return True

    @staticmethod
    def _too_long(exc: BaseException) -> bool:
        """Is this rejection about the size of the conversation (which no other form of request cures)?"""
        return "prompt is too long" in str(getattr(exc, "message", None) or exc).lower()

    def _step_down(self) -> str | None:
        """Give up the next optional part of the request after a 400; what was given up, or ``None``.

        Only until the API has accepted a request of this conversation: a
        form that worked once is not what a later rejection is about.  First
        the newest parts go (the API's own retry on another model, the
        automatic cache breakpoint, notes as ``system`` messages), then
        everything optional (thinking and effort settings, cache markers).
        The backend stays in the plainer form for the rest of the
        conversation.
        """
        if self._accepted or self._plainness >= 2:
            return None
        if self._plainness == 0:
            self._plainness = 1
            dropped: list[str] = []
            if self.fallbacks == "server":
                self.fallbacks = "off"
                dropped.append("the API's retry on another model")
            if self.auto_cache:
                self.auto_cache = False
                dropped.append("automatic caching")
            if self.system_notes:
                self.system_notes = False
                dropped.append("notes as system messages")
            if dropped:
                return ", ".join(dropped)
        self._plainness = 2
        return "thinking and effort settings and cache markers"

    def _gave_up(self, usage: dict[str, int]) -> ModelReply:
        detail = (
            "The model kept producing tool input that could not be read; nothing was run. "
            "Ask again, or rephrase the request."
        )
        return ModelReply("error", detail=detail, model=self.model, usage=usage)

    # -- provider errors ---------------------------------------------------------------------------

    @staticmethod
    def _is(sdk: Any, exc: BaseException, *names: str) -> bool:
        """Is ``exc`` one of these SDK error classes?  (A class this SDK version lacks matches nothing.)"""
        classes = tuple(cls for name in names if isinstance(cls := getattr(sdk, name, None), type))
        return isinstance(exc, classes)

    def _explain(self, exc: Exception) -> tuple[StopReason, str] | None:
        """What to tell a person about ``exc``, most specific class first; ``None`` if it is not the provider's.

        The SDK has already retried 429, 5xx and connection errors (its
        ``max_retries``) when one of these surfaces, so nothing is retried
        here: the reply reports it, the history is unchanged, and
        ``generate()`` can simply be called again.
        """
        sdk = self._sdk

        def kind(*names: str) -> bool:
            return self._is(sdk, exc, *names)

        said = _clean(getattr(exc, "api_message", None) or getattr(exc, "message", None) or exc)
        request = _clean(getattr(exc, "request_id", None) or "unknown")
        if kind("AuthenticationError"):  # 401
            return "error", f"Not signed in to the Claude API ({said}). {SIGN_IN_HINT}"
        if kind("CredentialsError", "WorkloadIdentityError"):  # a profile file or a token refresh failed
            return "error", f"Sign-in problem: {_clean(exc).rstrip('.')}. {SIGN_IN_HINT}"
        if kind("PaymentRequiredError"):  # 402; signing in again does not help
            return "error", f"Billing problem on the Claude API account: {said}"
        if kind("PermissionDeniedError"):  # 403
            return "error", f"This credential may not use {self.model}: {said}"
        if kind("NotFoundError"):  # 404: the wrong model id for this platform
            return "error", f"Model {self.model!r} was not found on this platform: {said}"
        if kind("ContentTooLargeError"):  # 413
            return "error", f"The request is too large to send ({said}). Start a new conversation."
        if kind("EnforcedSpendLimitReachedError"):  # a 429 that waiting does not fix
            return "error", f"The organization's spend limit is reached: {said}"
        if kind("RateLimitError"):  # 429, after the SDK's retries
            return "error", f"Rate limited (request {request}). Wait a moment, then retry."
        if kind("BadRequestError"):  # 400
            if "prompt is too long" in said.lower():
                detail = f"The conversation no longer fits the model's context window ({said}). Start a new conversation."
                return "context_full", detail
            return "error", f"The API rejected the request: {said}"
        if kind("OverloadedError"):  # 529 (a subclass of InternalServerError, so it comes first)
            return "error", _OVERLOADED
        if kind("InternalServerError"):  # any other >= 500
            status = getattr(exc, "status_code", "5xx")
            return "error", f"Claude API server error {status} (request {request}). Retry shortly."
        if kind("APIStatusError"):  # everything else, incl. an `error` event in a running stream (status 200)
            if getattr(exc, "type", None) == "overloaded_error":
                return "error", _OVERLOADED
            what = getattr(exc, "type", None) or getattr(exc, "status_code", "")
            return "error", f"Claude API error {_clean(what)}: {said}"
        if kind("APITimeoutError"):  # a subclass of APIConnectionError, so it comes first
            return "error", "The request to Claude timed out. No new action was started; retry."
        if kind("APIConnectionError"):
            return "error", f"Could not reach the Claude API: {said}"
        if kind("AnthropicError"):  # the SDK's base class, last: response validation, a missing extra, ...
            return "error", f"Claude SDK error ({type(exc).__name__}): {_clean(exc)}"
        if isinstance(exc, TypeError) and "authentication method" in str(exc):
            # How the SDK reports that it found no key and no sign-in profile, before sending anything.
            return "error", f"No credentials for the Claude API were found. {SIGN_IN_HINT}"
        raised_by = {cls.__module__.split(".")[0] for cls in type(exc).__mro__}
        if raised_by & {"httpx", "httpx2", "httpcore", "httpcore2"}:  # an HTTP error the SDK did not wrap
            return "error", f"Could not reach the Claude API: {_clean(exc)}"
        return None

    # -- misuse ------------------------------------------------------------------------------------

    def _require_usable(self) -> None:
        if not self._started:
            raise BackendUsageError(
                "the backend has not been started", hint="Await start(system=..., tools=...) first."
            )
        if self._closed:
            raise BackendUsageError(
                "the backend is closed", hint="Create a new backend for a new conversation."
            )

    def _require_nothing_pending(self) -> None:
        if self._pending:
            waiting = ", ".join(call.id for call in self._pending)
            raise BackendUsageError(
                f"tool calls are waiting for their results: {waiting}",
                hint="Answer them with add_tool_results() first.",
            )
