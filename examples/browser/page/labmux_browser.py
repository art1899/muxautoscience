"""labmux in a web page: the glue between the page, labmux's own console and Claude.

This module is not part of labmux.  It is the part of the browser
demonstration that stands where, in a real installation, a server process,
a network and labmux's Anthropic API client would stand:

* :func:`start` builds the demo bench from its ``lab.yaml`` in Pyodide's
  in-memory file system, starts it, and makes labmux's real operator console
  (:func:`labmux.web.create_app`) for it.  There is no server: the page's
  JavaScript hands every ``/api/...`` request to :meth:`PageLab.request`,
  which runs the console's ASGI application directly and hands back what it
  sends, message by message (so the event streams stream).
* :class:`PageClaudeBackend` is a labmux model backend
  (:mod:`labmux.agent.backend`) whose ``generate()`` asks Claude through the
  page, by one of two ways the page chooses (``bridge.js``): inside a Claude
  viewer, "sample" on the viewer's own Claude account; on an ordinary website,
  the Claude API with the visitor's own API key (the page holds the key; this
  module never sees it, only the reply).  Either way Claude cannot call
  labmux's tools itself here, so it answers with one JSON object -
  ``{"say": ..., "calls": [{"tool": ..., "args": {...}}]}`` - and the backend
  turns ``calls`` into tool calls for labmux's agent loop, which runs them
  through the toolset with every check, approval and limit, exactly as it does
  for any other backend.  Both ways get the same turns.

The module imports in plain CPython too (nothing here imports ``js`` or
``pyodide`` at module level), so its logic is tested outside the browser:
``tests/test_labmux_browser.py``.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import types
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

__all__ = [
    "ALLOWED_HOST",
    "CLAUDE_UNAVAILABLE_REASON",
    "CLAUDE_UNAVAILABLE_REMEDIES",
    "MAX_PROMPT_BYTES",
    "ClaudeChannel",
    "Exchange",
    "PageLab",
    "install_stand_ins",
    "page_channel",
    "partial_say",
    "start",
]

#: The ``Host`` the page's made-up requests carry, and the only one the console accepts.  The
#: ``.invalid`` top-level domain never resolves: nothing can be reached under this name.
ALLOWED_HOST = "in-browser.labmux.invalid"
#: Everything sent to Claude in one call stays under this (the page's limit is 256 KiB).
MAX_PROMPT_BYTES = 200 * 1024
#: A tool result longer than this is the first thing shortened when the conversation grows.
_SHORTENED_CHARS = 1500
#: When the conversation outgrows MAX_PROMPT_BYTES, old tool results are shortened until it is under this share
#: of it, and stay shortened: what is shortened then changes once per quarter of the limit, not on every call
#: (each change alters an early turn, and with it the prefix the API's prompt cache can reuse).
_SHORTEN_TO = 0.75
#: The name of the model on each way until a reply names it (in the chat and the audit log).
MODEL_ON_ACCOUNT = "claude-via-page"
MODEL_ON_KEY = "claude-via-api-key"

CLAUDE_UNAVAILABLE_REASON = (
    "Claude is not available in this view of the page, so the chat cannot answer here. To chat with "
    "Claude, make a copy of the page that is your own: the steps are below. Everything else on this "
    "page works without Claude: the devices, approvals, the emergency stop and the jobs."
)
#: The way to a copy of the page in which the chat can ask Claude, in the words the page's owner chose
#: for visitors.  A visitor who is not the owner sees the shared page without Claude; in their own copy
#: (claude.ai's "duplicate") they are the owner, and the chat asks Claude on their account.
CLAUDE_UNAVAILABLE_REMEDIES = (
    "Create or log in to your Claude account",
    "Reopen the given link and click the duplicate button on the top left drop down menu",
    "Enjoy :)",
)

# -- stand-ins for what a browser tab does not have -------------------------------------------------


def install_stand_ins() -> None:
    """Modules this runtime lacks, replaced by what is right for one browser tab.

    ``fcntl``: labmux locks its state directory so that two processes cannot
    run one lab.  A tab is one process with a private in-memory file system,
    so there is nobody to lock against; a lock that does nothing is correct.
    """
    if "fcntl" in sys.modules:
        return
    try:
        import fcntl  # noqa: F401 - CPython (the tests) has the real one
    except ImportError:
        stand_in = types.ModuleType("fcntl")
        stand_in.LOCK_SH, stand_in.LOCK_EX, stand_in.LOCK_NB, stand_in.LOCK_UN = 1, 2, 4, 8  # type: ignore[attr-defined]
        stand_in.flock = lambda fd, operation: None  # type: ignore[attr-defined]
        stand_in.lockf = lambda fd, operation, *args: None  # type: ignore[attr-defined]
        sys.modules["fcntl"] = stand_in


# -- Claude through the page ------------------------------------------------------------------------

#: ``ask(request_json, on_text) -> reply_json``: one call to Claude through the page.  The request is
#: ``{"id", "turns", "cache": {"lead", "tail"}}`` - ``lead``: where the constant instructions end in the
#: first turn, ``tail``: how long the closing reminder at the end of the last turn is, both in UTF-16
#: units (the API-key way puts its cache breakpoints there; the account way ignores them).  The reply is
#: ``{"ok": true, "value", "tier", "route"?}`` (``tier``: the account way's tier, or the model's name on
#: the API-key way, ``route`` ``"key"``) or ``{"ok": false, "code", "message", ...}``.  ``on_text``
#: receives the WHOLE raw reply so far while it streams.
AskFunction = Callable[[str, Callable[[str], None]], Awaitable[str]]


@dataclass
class ClaudeChannel:
    """The page's way to Claude, shared by every chat of the console.

    :param ask: see :data:`AskFunction`.
    :param abort: ``abort(request_id)`` cancels a call in flight (the page aborts its signal).
    """

    ask: AskFunction
    abort: Callable[[str], None] = lambda request_id: None
    #: Set when the page answered with a refusal that holds for the rest of this view
    #: (consent declined, Claude disabled): ``(code, detail)``.  Later calls do not ask again.
    blocked: tuple[str, str] | None = None
    #: How many calls reached the page, for the tests.
    calls: int = 0


def page_channel(js_ask: Any, js_abort: Any) -> tuple[AskFunction, Callable[[str], None]]:
    """``ask`` and ``abort`` over the page's JavaScript functions (in Pyodide only).

    The callback that receives the streamed text is handed to JavaScript as a
    proxy that lives until the call has ended: JavaScript calls it long after
    the call into JavaScript has returned its promise.
    """
    from pyodide.ffi import create_proxy  # type: ignore[import-not-found,unused-ignore]

    async def ask(request_json: str, on_text: Callable[[str], None]) -> str:
        proxy = create_proxy(on_text)
        try:
            return str(await js_ask(request_json, proxy))
        finally:
            proxy.destroy()

    def abort(request_id: str) -> None:
        js_abort(request_id)

    return ask, abort


_PERMANENT = {
    "not_granted": (
        "Claude did not answer: this page is not allowed to use Claude for you (the request to allow it "
        "was declined, or your organization does not allow it). Nothing was sent to Claude. To use the "
        "chat, reload the page and allow it when you are asked. Everything else here works without the "
        "chat: the devices, approvals, the emergency stop and the jobs."
    ),
    "sampling_disabled": (
        "Claude is not available to this page for your account or organization, so the chat cannot "
        "answer here. Everything else on this page works without it: the devices, approvals, the "
        "emergency stop and the jobs."
    ),
    "capability_disabled": (
        "This view of the page cannot ask Claude. To chat with Claude, make a copy of the page that is "
        "your own: create or log in to your Claude account, reopen the link you were given and click the "
        "duplicate button on the top left drop down menu. Everything else here works without the chat."
    ),
}
_PERMANENT["not_declared"] = _PERMANENT["capability_disabled"]
_PERMANENT["capability_removed"] = _PERMANENT["capability_disabled"]
_PERMANENT["blocked_by_policy"] = (
    "This copy of the page may not contact api.anthropic.com (its content security policy blocks it), so the "
    "chat cannot ask Claude with an API key here; nothing was sent. Open the page from a site that allows it. "
    "Everything else here works without the chat: the devices, approvals, the emergency stop and the jobs."
)

_AGAIN = "Nothing from that reply was run. Send your message again in a moment."

_SAY_START = re.compile(r'"say"\s*:\s*"')
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", '"': '"', "\\": "\\", "/": "/"}


def partial_say(raw: str) -> str:
    """The value of ``"say"`` in a JSON reply that may still be arriving, as far as it has arrived.

    Tolerant on purpose (a code fence or a sentence before the object does not
    matter); an escape that is cut off, and a lone high surrogate at the end,
    are held back until the rest arrives.
    """
    found = _SAY_START.search(raw)
    if found is None:
        return ""
    out: list[str] = []
    i = found.end()
    while i < len(raw):
        char = raw[i]
        if char == '"':
            break
        if char == "\\":
            if i + 1 >= len(raw):
                break
            kind = raw[i + 1]
            if kind == "u":
                digits = raw[i + 2 : i + 6]
                if len(digits) < 4:
                    break
                try:
                    out.append(chr(int(digits, 16)))
                except ValueError:
                    break
                i += 6
                continue
            out.append(_ESCAPES.get(kind, kind))
            i += 2
            continue
        out.append(char)
        i += 1
    text = "".join(out)
    if text and 0xD800 <= ord(text[-1]) <= 0xDBFF:
        text = text[:-1]
    # Two \\u escapes that make one character arrive as two halves; json.loads joins them.
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace") if _has_pair(text) else text


def _has_pair(text: str) -> bool:
    return any(0xD800 <= ord(char) <= 0xDFFF for char in text)


def _instructions(system: str, tools: Sequence[Any]) -> str:
    """The leading user turn: how to answer, labmux's system prompt, and the tools."""
    tool_lines = []
    for spec in tools:
        tool_lines.append(
            f"- {spec.name}: {spec.description}\n"
            f"  input schema: {json.dumps(spec.input_schema, sort_keys=True)}"
        )
    return (
        "You are the AI model in a demonstration of labmux, an open-source safety layer between "
        "laboratory instruments and AI models. In this demonstration labmux runs inside the web page the "
        "person has open, and every instrument on the bench is simulated. The person is the operator: "
        "next to this chat they see the instruments, the jobs, the approval cards and an emergency stop.\n"
        "\n"
        "THIS PAGE. There is no terminal and no command line here, only this console: where labmux's "
        "instructions below mention the terminal (such as /save NAME), that does not apply. The person "
        'saves a protocol with the button "Save as an automation" on its job once the job has finished. '
        "When a call needs the person's approval, the request appears as an approval card in this "
        "conversation, under the tool call: there the person ticks the card's checks and presses Approve "
        "or Deny before the time shown on the card runs out.\n"
        "\n"
        "HOW TO ANSWER. You cannot call tools yourself here. Every reply of yours is exactly ONE JSON "
        "object and nothing else:\n"
        '{"say": "<what you tell the person; may be empty>", "calls": [{"tool": "<tool name>", '
        '"args": {<the tool\'s arguments>}}]}\n'
        '- Write "say" first. The console renders it as Markdown. Use Markdown sparingly: short lists, '
        "and a table written with | for readings, with the units in its header row.\n"
        '- "calls" lists the tools you want run now, in order. labmux runs them one after another, each '
        "only after the one before it has finished - with its checks, the person's approvals and its "
        "limits - and sends you the results in the next message. Then you reply again in the same "
        "format.\n"
        "- A call that waits for the person's approval holds up the calls after it in the same reply: "
        "none of them runs until the person has decided or the call's wait has ended. A status call "
        "put after a run therefore does not report while the run waits; follow a job in your next "
        "reply instead.\n"
        '- When you are done for now and wait for the person, send "calls": []. Ask your question in '
        '"say" and stop there.\n'
        "- Never invent a tool result and never claim that something happened unless a result says so.\n"
        "- Messages that start with TOOL RESULTS or NOTE FROM THE CONSOLE come from labmux, not from the "
        "person. The person's own words come in messages that start with THE PERSON WRITES.\n"
        "\n"
        "LABMUX'S INSTRUCTIONS FOR THIS LAB (the system prompt labmux gives the model):\n"
        "<<<\n"
        f"{system}\n"
        ">>>\n"
        "\n"
        "THE TOOLS (name: description, then the JSON Schema of its args):\n" + "\n".join(tool_lines)
    )


_REMINDER = '\n\n(Reply with one JSON object: {"say": "...", "calls": [...]}.)'


def _utf16(text: str) -> int:
    """The length of ``text`` as JavaScript counts it (UTF-16 code units)."""
    return len(text.encode("utf-16-le")) // 2


@dataclass
class _Entry:
    kind: str  # "user" | "note" | "assistant" | "results"
    text: str = ""
    calls: list[Any] = field(default_factory=list)  # ToolCall, for "assistant"
    raw: dict[str, Any] = field(default_factory=dict)  # the reply as kept, for "assistant"
    outcomes: list[Any] = field(default_factory=list)  # ToolOutcome, for "results"


def _results_text(calls: Sequence[Any], outcomes: Sequence[Any], cut: set[int], base: int) -> str:
    names = {asked.id: asked.name for asked in calls}
    parts = ["TOOL RESULTS - from labmux, not the person's words. One result per call of your last reply:"]
    for number, outcome in enumerate(outcomes, 1):
        text = outcome.text
        if base + number - 1 in cut and len(text) > _SHORTENED_CHARS:
            text = (
                text[:_SHORTENED_CHARS] + f" ... [shortened by the page to keep the conversation small: the "
                f"full result had {len(outcome.text)} characters]"
            )
        status = "ERROR" if outcome.is_error else "ok"
        parts.append(f"{number}. {names.get(outcome.call_id, '?')} ({status}): {text}")
    return "\n".join(parts)


def render_turns(
    system: str, tools: Sequence[Any], entries: Sequence[_Entry], cut: set[int]
) -> list[dict[str, str]]:
    """The conversation as the page's turns: instructions first, then the history, ending on a user turn.

    ``cut``: positions (counted over all tool results, oldest first) of
    results to send shortened.
    """
    turns: list[dict[str, str]] = [{"role": "user", "content": _instructions(system, tools)}]
    position = 0
    for entry in entries:
        if entry.kind == "user":
            role, text = "user", "THE PERSON WRITES (in the console's chat):\n" + entry.text
        elif entry.kind == "note":
            role, text = (
                "user",
                "NOTE FROM THE CONSOLE (labmux tells you this; the person did not type it):\n" + entry.text,
            )
        elif entry.kind == "assistant":
            role, text = "assistant", json.dumps(entry.raw, ensure_ascii=False)
        else:
            role = "user"
            text = _results_text(_calls_before(entries, entry), entry.outcomes, cut, position)
            position += len(entry.outcomes)
        if turns[-1]["role"] == role:
            turns[-1]["content"] += "\n\n" + text
        else:
            turns.append({"role": role, "content": text})
    turns[-1]["content"] += _REMINDER
    return turns


def _calls_before(entries: Sequence[_Entry], results: _Entry) -> list[Any]:
    """The calls of the assistant reply that ``results`` answers."""
    last: list[Any] = []
    for entry in entries:
        if entry is results:
            return last
        if entry.kind == "assistant":
            last = entry.calls
    return last


def _size(turns: Sequence[dict[str, str]]) -> int:
    return sum(len(turn["content"].encode("utf-8")) for turn in turns)


def _backend_class() -> type:
    """Define the backend once labmux can be imported (in Pyodide: after its files are written)."""
    from labmux.agent.backend import (
        BackendUsageError,
        ModelBackend,
        ModelReply,
        NullSink,
        ReplySink,
        ToolCall,
        ToolOutcome,
        match_outcomes,
        redact,
    )
    from labmux.errors import ConfigurationError
    from labmux.tools import ToolSpec

    stop_tools = {"emergency_stop", "stop_device"}

    class _PageClaudeBackend(ModelBackend):
        """A labmux model backend that asks Claude through the page; see the module docstring."""

        name = "claude-in-page"

        def __init__(self, channel: ClaudeChannel, *, model: str = MODEL_ON_ACCOUNT) -> None:
            if channel.blocked is not None:
                # A new chat after the viewer declined: the console says why instead of starting one.
                raise ConfigurationError(
                    "Claude cannot be asked from this view of the page", hint=channel.blocked[1]
                )
            self.channel = channel
            self.model = model
            self.system = ""
            self.tools: list[ToolSpec] = []
            self._entries: list[_Entry] = []
            self._pending: list[ToolCall] = []
            self._started = False
            self._unanswered = False
            #: Positions of the tool results sent shortened (see :meth:`_turns`); only ever grows.
            self._cut: set[int] = set()

        # -- the contract -------------------------------------------------------------------------

        async def start(self, *, system: str, tools: Sequence[ToolSpec]) -> None:
            if self._started:
                raise BackendUsageError("the backend was started twice", hint="Create a new backend.")
            self.system, self.tools, self._started = system, list(tools), True

        def add_user_text(self, text: str) -> None:
            self._require(pending_ok=False)
            if not text.strip():
                raise BackendUsageError("the user text is empty", hint="Ask something.")
            self._entries.append(_Entry("user", text))
            self._unanswered = True

        def add_tool_results(self, outcomes: Sequence[ToolOutcome]) -> None:
            self._require(pending_ok=True)
            ordered = match_outcomes(self._pending, outcomes)
            if not self._pending:
                return
            self._entries.append(_Entry("results", outcomes=ordered))
            self._pending = []
            self._unanswered = True

        def add_note(self, text: str) -> None:
            self._require(pending_ok=True)
            self._entries.append(_Entry("note", text))

        def pending_tool_calls(self) -> list[ToolCall]:
            self._require(pending_ok=True)
            return list(self._pending)

        async def generate(self, sink: ReplySink | None = None) -> ModelReply:
            self._require(pending_ok=False)
            if not self._unanswered:
                raise BackendUsageError(
                    "there is nothing new to answer",
                    hint="Call add_user_text() or add_tool_results() before generate().",
                )
            sink = sink or NullSink()
            if self.channel.blocked is not None:
                return ModelReply("error", detail=self.channel.blocked[1], model=self.model)
            turns = self._turns()
            if turns is None:
                return ModelReply(
                    "context_full",
                    detail="Even with the oldest tool results shortened, this conversation is too long to "
                    "send to Claude through the page. Press New chat to go on.",
                    model=self.model,
                )
            request_id = f"req-{uuid.uuid4().hex[:12]}"
            shown = ""

            def on_text(raw: str) -> None:
                nonlocal shown
                try:
                    said = partial_say(str(raw))
                    if said.startswith(shown) and len(said) > len(shown):
                        sink.text(said[len(shown) :])
                        shown = said
                except Exception:  # a sink must not raise; neither may this
                    pass

            # Where the constant part of the first turn ends and where the closing reminder starts.
            cache = {"lead": _utf16(_instructions(self.system, self.tools)), "tail": _utf16(_REMINDER)}
            self.channel.calls += 1
            try:
                answer = json.loads(
                    await self.channel.ask(
                        json.dumps({"id": request_id, "turns": turns, "cache": cache}), on_text
                    )
                )
            except asyncio.CancelledError:
                self.channel.abort(request_id)
                raise
            except Exception as exc:  # the page's bridge failed: a reply, not an exception (rule 2)
                answer = {"ok": False, "code": "upstream_error", "message": f"{type(exc).__name__}: {exc}"}
            if not isinstance(answer, dict) or not answer.get("ok"):
                reply = self._failure(answer if isinstance(answer, dict) else {})
                if shown:
                    sink.discard(f"Claude's reply failed part-way ({reply.stop})")
                return reply
            parsed = self._parse(answer.get("value"))
            if isinstance(parsed, str):
                if shown:
                    sink.discard("Claude's reply was not in the format this page needs")
                return ModelReply("error", detail=parsed, model=self.model)
            say, calls = parsed
            if say.startswith(shown):
                if len(say) > len(shown):
                    sink.text(say[len(shown) :])
            else:
                sink.discard("the reply is shown again as it was received")
                if say:
                    sink.text(say)
            if answer.get("route") == "key":
                model = f"{answer.get('tier') or 'claude'} (your API key, via the page)"
            else:
                model = f"claude-via-page, {answer.get('tier') or 'default'} tier"
            # No await from here on: the history changes in one go (rule 1).
            self._entries.append(
                _Entry(
                    "assistant",
                    calls=calls,
                    raw={"say": say, "calls": [{"tool": c.name, "args": c.arguments} for c in calls]},
                )
            )
            self._pending = list(calls)
            self._unanswered = False
            return ModelReply("tool_calls" if calls else "end", list(calls), text=say, model=model)

        # -- helpers ------------------------------------------------------------------------------

        def _require(self, *, pending_ok: bool) -> None:
            if not self._started:
                raise BackendUsageError("the backend has not been started", hint="Await start() first.")
            if not pending_ok and self._pending:
                raise BackendUsageError(
                    "tool calls are waiting for their results",
                    hint="Answer them with add_tool_results() first.",
                )

        def _turns(self) -> list[dict[str, str]] | None:
            """The turns to send; ``None`` if they do not fit even with every tool result shortened.

            The results shortened earlier stay shortened (the turns of the conversation so far do not
            change, so the API's prompt cache can go on reading them).  Only when the conversation
            outgrows :data:`MAX_PROMPT_BYTES` are more shortened, oldest first, until it is under
            ``_SHORTEN_TO`` of it.
            """
            turns = render_turns(self.system, self.tools, self._entries, self._cut)
            if _size(turns) <= MAX_PROMPT_BYTES:
                return turns
            total = sum(len(entry.outcomes) for entry in self._entries)
            position = 0
            while _size(turns) > MAX_PROMPT_BYTES * _SHORTEN_TO:
                while position in self._cut:
                    position += 1
                if position >= total:
                    break
                self._cut.add(position)
                turns = render_turns(self.system, self.tools, self._entries, self._cut)
            return turns if _size(turns) <= MAX_PROMPT_BYTES else None

        def _parse(self, value: Any) -> tuple[str, list[ToolCall]] | str:
            """The reply as (say, tool calls), or why it cannot be used."""
            again = "Nothing from it was run. Send your message again (for example 'Go on'); if it keeps "
            again += "happening, press New chat."
            if not isinstance(value, dict):
                return f"Claude's reply was not the one JSON object this page asks for. {again}"
            say = value.get("say", "")
            raw_calls = value.get("calls", [])
            if say is None:
                say = ""
            if raw_calls is None:
                raw_calls = []
            if not isinstance(say, str) or not isinstance(raw_calls, list):
                return f"Claude's reply had a 'say' that is not text or 'calls' that is not a list. {again}"
            calls: list[ToolCall] = []
            for item in raw_calls:
                tool = item.get("tool", item.get("name")) if isinstance(item, dict) else None
                if not isinstance(tool, str) or not tool:
                    return f"Claude's reply asked for a tool without naming it. {again}"
                args = item.get("args", item.get("arguments", {}))
                if args is None:
                    args = {}
                if not isinstance(args, dict):
                    if tool not in stop_tools:
                        return f"Claude's reply gave {tool} arguments that are not an object. {again}"
                    args = {}  # a request to stop is never held back over the form of its arguments
                calls.append(ToolCall(id=f"toolu_page_{uuid.uuid4().hex[:16]}", name=tool, arguments=args))
            return say, calls

        def _failure(self, answer: dict[str, Any]) -> ModelReply:
            """A rejection of the page's call, as a reply that says what happened and what to do."""
            code = str(answer.get("code") or "upstream_error")
            said = redact(str(answer.get("message") or ""))[:300]
            if code in _PERMANENT:
                self.channel.blocked = (code, _PERMANENT[code])
                return ModelReply("error", detail=_PERMANENT[code], model=self.model)
            status = answer.get("status")
            answered = f" (the API answered {status})" if isinstance(status, int) else ""
            if code == "no_key":
                detail = (
                    "Claude has not been asked: this page has no Anthropic API key yet. Enter one in the dialog "
                    "that opened (the button 'Enter API key' at the bottom of the page opens it again), then send "
                    "your message again. The key stays in this browser and is sent only to api.anthropic.com."
                )
                return ModelReply("error", detail=detail, model=self.model)
            if code == "key_rejected":
                detail = (
                    f"Claude did not answer: the API did not accept your API key{answered} - it is mistyped, "
                    "revoked or deleted. Enter another key with the button at the bottom of the page, then send "
                    "your message again."
                )
                return ModelReply("error", detail=detail, model=self.model)
            if code == "key_unsendable":
                detail = (
                    "Claude has not been asked: the API key holds characters that a request cannot carry (for "
                    "example curly quotes copied with it), so nothing was sent. Paste the key again in the dialog "
                    "that opened, then send your message again."
                )
                return ModelReply("error", detail=detail, model=self.model)
            if code == "key_not_allowed":
                which = str(answer.get("model") or "the chosen model")
                detail = (
                    f"Claude did not answer: your API key may not use {which}{answered} - the key's organization "
                    "or workspace is not allowed to, or does not have that model. Choose another model at the "
                    "bottom of the page, or check the key's workspace in the Claude Console, then send your "
                    "message again."
                )
                return ModelReply("error", detail=detail, model=self.model)
            if code == "billing":
                detail = (
                    f"Claude did not answer: the account of your API key cannot be charged{answered}. Check its "
                    "billing in the Claude Console, then send your message again."
                )
                return ModelReply("error", detail=detail, model=self.model)
            if code == "overloaded":
                detail = f"Claude's service is overloaded or had an error just now{answered}. {_AGAIN}"
                return ModelReply("error", detail=detail, model=self.model)
            if code == "unreachable":
                detail = (
                    "The page could not reach api.anthropic.com: there is no network connection, or something "
                    "between this browser and the API stopped the request. Nothing was run. Check the connection, "
                    "then send your message again."
                )
                return ModelReply("error", detail=detail, model=self.model)
            if code == "sdk_unavailable":
                detail = (
                    f"The page could not load its Claude API library ({said or 'no reason given'}), so Claude was "
                    "not asked. Reload the page, then send your message again."
                )
                return ModelReply("error", detail=detail, model=self.model)
            if code == "rate_limited":
                reason = answer.get("reason")
                why = (
                    "your Claude usage limit has been reached"
                    if reason == "usage_limit"
                    else "the spending limit of your API key's account has been reached"
                    if reason == "spend_limit"
                    else "too many requests to Claude from this page or your account just now"
                )
                detail = (
                    f"Claude did not answer: {why}. The page does not try again by itself. Wait a little "
                    "(for a usage limit: until it resets), then send your message again."
                )
                return ModelReply("error", detail=detail, model=self.model)
            if code == "refused":
                return ModelReply(
                    "refusal",
                    detail="Claude declined to answer this. Rephrase the request or ask for something else.",
                    model=self.model,
                )
            if code == "prompt_too_large":
                return ModelReply(
                    "context_full",
                    detail="The conversation is too long to send to Claude through the page. Press New chat.",
                    model=self.model,
                )
            if code == "session_expired":
                detail = (
                    "Your claude.ai session has expired. Sign in to claude.ai again, reload this page and "
                )
                detail += "send your message again."
                return ModelReply("error", detail=detail, model=self.model)
            if code == "invalid_json":
                detail = "Claude's reply was not the one JSON object this page needs, so nothing from it was "
                detail += "run. Send your message again (for example 'Go on'); if it keeps happening, "
                detail += "press New chat."
                return ModelReply("error", detail=detail, model=self.model)
            if code == "truncated":
                limit = answer.get("max_tokens")
                where = (
                    f"the page's limit of {limit} tokens"
                    if isinstance(limit, int)
                    else "the page's token limit"
                )
                detail = (
                    f"Claude's reply was cut off at {where} before it was complete, so nothing from it was run. "
                    "Asking the same again would likely be cut off again: ask for a smaller step (for example "
                    "one part of the plan at a time), or press New chat."
                )
                return ModelReply("error", detail=detail, model=self.model)
            if code == "empty_completion":
                detail = "Claude gave an empty answer. Send your message again, perhaps in other words."
                return ModelReply("error", detail=detail, model=self.model)
            if code == "cancelled":
                if answer.get("reason") == "key_changed":
                    detail = (
                        "The question to Claude was stopped: the API key was forgotten or replaced while Claude "
                        "was being asked, and the page sends nothing more with a key that is no longer in use. "
                        "Nothing from it was run. Send your message again (with a key)."
                    )
                    return ModelReply("error", detail=detail, model=self.model)
                return ModelReply("error", detail="The question to Claude was cancelled.", model=self.model)
            if code in ("invalid_request", "transform_error", "queue_overflow"):
                detail = f"The page's request to Claude was refused as malformed ({said}). This is a bug in "
                detail += "this demonstration page; press New chat to go on."
                return ModelReply("error", detail=detail, model=self.model)
            detail = "Claude could not be reached, or its answer broke off"
            detail += f" ({said})." if said else "."
            detail += f" {_AGAIN}"
            return ModelReply("error", detail=detail, model=self.model)

    return _PageClaudeBackend


# -- the console's ASGI application, driven from the page ------------------------------------------


class Exchange:
    """One HTTP exchange with the console's ASGI application, run inside this process.

    The page reads it with :meth:`next` until that returns ``None``; while a
    response streams (the event streams) each chunk comes as soon as the
    application sends it.  :meth:`disconnect` is the page going away (an
    aborted ``fetch``): the application's ``receive()`` then says
    ``http.disconnect``, which is how the console's streams notice.
    """

    def __init__(
        self, app: Any, method: str, path: str, query: str, headers: Sequence[tuple[str, str]], body: bytes
    ) -> None:
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._gone = asyncio.Event()
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": query.encode("latin-1"),
            "root_path": "",
            "headers": [(name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in headers],
            "client": ("127.0.0.1", 0),
            "server": (ALLOWED_HOST, 80),
            "state": {},
        }
        self._task = asyncio.ensure_future(self._run(app, scope, body))

    async def _run(self, app: Any, scope: dict[str, Any], body: bytes) -> None:
        delivered = False

        async def receive() -> dict[str, Any]:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            await self._gone.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            if self._gone.is_set():
                raise OSError("the page went away")  # what a server does: the console handles it
            await self._queue.put(dict(message))

        try:
            await app(scope, receive, send)
        except Exception as exc:  # a bug: say so instead of leaving the page waiting
            await self._queue.put({"type": "bridge.error", "message": f"{type(exc).__name__}: {exc}"})
        finally:
            await self._queue.put(None)

    async def next(self) -> str | None:
        """The next message as JSON text (bodies as UTF-8 text), or ``None`` at the end."""
        message = await self._queue.get()
        if message is None:
            return None
        if message["type"] == "http.response.start":
            headers = [
                [bytes(name).decode("latin-1"), bytes(value).decode("latin-1")]
                for name, value in message.get("headers", ())
            ]
            return json.dumps({"type": "start", "status": message["status"], "headers": headers})
        if message["type"] == "http.response.body":
            text = bytes(message.get("body", b"")).decode("utf-8", "replace")
            return json.dumps({"type": "body", "body": text, "more": bool(message.get("more_body", False))})
        return json.dumps({"type": "error", "message": message.get("message", "unknown")})

    def disconnect(self) -> None:
        self._gone.set()


class PageLab:
    """The lab, its console and its saved automations, as the page sees them."""

    def __init__(self, lab: Any, app: Any, automations_dir: Path, channel: ClaudeChannel | None) -> None:
        self.lab = lab
        self.app = app
        self.automations_dir = automations_dir
        self.channel = channel

    def request(self, method: str, path: str, query: str, headers_json: str, body: str) -> Exchange:
        headers = [(str(name), str(value)) for name, value in json.loads(headers_json)]
        return Exchange(self.app, method, path, query, headers, body.encode("utf-8"))

    def saved_automations(self) -> str:
        """``{name: yaml text}`` of every saved automation, as JSON (the page keeps it across reloads)."""
        saved: dict[str, str] = {}
        if self.automations_dir.is_dir():
            for file in sorted(self.automations_dir.glob("*.yaml")):
                saved[file.stem] = file.read_text(encoding="utf-8")
        return json.dumps(saved)

    def device_count(self) -> int:
        return len(self.lab.devices)


_SAVED_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")


async def start(
    bench_dir: str,
    token: str,
    *,
    ask: AskFunction | None = None,
    abort: Callable[[str], None] | None = None,
    unavailable_reason: str = CLAUDE_UNAVAILABLE_REASON,
    saved_json: str = "{}",
    route: str = "account",
) -> PageLab:
    """Build and start the demo bench in ``bench_dir`` (its ``lab.yaml``) and its console.

    :param token: the console's operator token (the page made it and signs in with it).
    :param ask: the page's way to Claude, or ``None`` when Claude is not available in this view.  On the
        API-key way the page gives it also before a key is entered (a message then says what to do).
    :param saved_json: ``{name: yaml text}`` of automations saved in an earlier visit, restored first.
    :param route: the page's way to Claude, ``"account"`` or ``"key"``: names the model in the chat and the
        audit log until a reply names it (:data:`MODEL_ON_ACCOUNT`, :data:`MODEL_ON_KEY`).
    """
    install_stand_ins()
    from labmux import Toolset
    from labmux.agent import AgentLimits
    from labmux.automations import AutomationStore
    from labmux.config import build_lab, load_config
    from labmux.web import create_app

    base = Path(bench_dir)
    automations_dir = base / "automations"
    try:
        saved = json.loads(saved_json)
    except ValueError:
        saved = {}
    if isinstance(saved, dict):
        for name, text in saved.items():
            if isinstance(name, str) and _SAVED_NAME.fullmatch(name) and isinstance(text, str):
                automations_dir.mkdir(parents=True, exist_ok=True)
                (automations_dir / f"{name}.yaml").write_text(text[:262144], encoding="utf-8")

    config, _ = load_config(base / "lab.yaml")
    lab = build_lab(config, base_dir=base)
    await lab.__aenter__()
    toolset = Toolset(lab)
    channel = ClaudeChannel(ask, abort or (lambda request_id: None)) if ask is not None else None
    factory = None
    if channel is not None:
        backend = _backend_class()
        model = MODEL_ON_KEY if route == "key" else MODEL_ON_ACCOUNT
        factory = lambda: backend(channel, model=model)  # noqa: E731 - one fresh backend per chat
    app = create_app(
        lab,
        toolset,
        operator_token=token,
        backend_factory=factory,
        chat_unavailable_reason="" if channel is not None else unavailable_reason,
        chat_unavailable_remedies=() if channel is not None else CLAUDE_UNAVAILABLE_REMEDIES,
        allowed_hosts=[ALLOWED_HOST],
        agent_limits=AgentLimits(**{key: int(value) for key, value in config.agent.limits.items()}),
        extra_instructions=config.agent.instructions,
        automations=AutomationStore(automations_dir),
    )
    return PageLab(lab, app, automations_dir, channel)


def __getattr__(name: str) -> Any:
    """``PageClaudeBackend`` is built on first use, once labmux can be imported."""
    if name == "PageClaudeBackend":
        cls = _backend_class()
        globals()["PageClaudeBackend"] = cls
        return cls
    raise AttributeError(name)
