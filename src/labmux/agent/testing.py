"""The contract check for model backends, ready-made.

A backend is trusted with one thing - keeping a conversation valid whatever
happens - and the agent loop leans on that when it decides what may run.
:func:`check_backend_contract` walks a backend through one small conversation
and checks the promises of :mod:`labmux.agent.backend` along the way, so a
backend's own test-suite starts like this::

    import pytest
    from labmux.agent.testing import check_backend_contract

    pytestmark = pytest.mark.anyio

    async def test_contract():
        report = await check_backend_contract(make_backend, make_failing=make_failing_backend)
        assert report.ok, report.summary()

The check needs a model that behaves in a known way, and it must never need
the network: build the backends on a fake transport or a recording of your
provider.

``make_backend()`` returns a fresh backend, not yet started, whose model -
asked anything - first calls at least one tool and, given the results, then
answers in plain text.

``make_failing()`` (optional, but give it if you can) returns a fresh backend
whose provider fails on the first request and works on the second.  It is
what shows that a failure comes back as a reply instead of an exception, and
that the same request can then be made again.

What cannot be checked from outside is whether the history a backend keeps is
*valid for its provider* after each of these steps; test that against your
fake, request by request.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from labmux.agent.backend import ModelBackend, ModelReply, ToolCall, ToolOutcome
from labmux.tools import ToolSpec

__all__ = ["BackendReport", "check_backend_contract"]

BackendFactory = Callable[[], ModelBackend | Awaitable[ModelBackend]]

_EXAMPLE_TOOL = ToolSpec(
    name="get_lab_status",
    title="Lab status",
    description="What is going on in the lab right now.",
    input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    read_only=True,
)
_SYSTEM = "You are being checked against the labmux backend contract. Follow your script."


@dataclass
class BackendReport:
    """The outcome of :func:`check_backend_contract`."""

    backend: str = "?"
    #: What was looked at, one line each.
    checked: list[str] = field(default_factory=list)
    #: What did not hold.  Empty for a backend that keeps the contract.
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def summary(self) -> str:
        """A report for a terminal or an assertion message."""
        verdict = "keeps the contract" if self.ok else "does NOT keep the contract"
        lines = [
            f"backend {self.backend}: {verdict} ({len(self.checked)} checks, {len(self.problems)} problem(s))"
        ]
        lines += [f"  problem: {problem}" for problem in self.problems]
        return "\n".join(lines)

    def raise_if_failed(self) -> None:
        if not self.ok:
            raise AssertionError(self.summary())

    def _check(self, holds: bool, what: str) -> bool:
        self.checked.append(what)
        if not holds:
            self.problems.append(what)
        return holds


class _Recorder:
    """A sink that remembers what it was shown."""

    def __init__(self) -> None:
        self.shown = ""
        self.calls = 0

    def text(self, delta: str) -> None:
        self.shown += delta
        self.calls += 1

    def thinking(self, delta: str) -> None:
        self.calls += 1

    def discard(self, reason: str) -> None:
        self.shown = ""
        self.calls += 1


async def _make(factory: BackendFactory) -> ModelBackend:
    made = factory()
    if inspect.isawaitable(made):
        made = await made
    return made


async def _raises(action: Callable[[], Any]) -> bool:
    """Does ``action`` raise (rather than return something)?  Awaits what it returns if needed."""
    try:
        result = action()
        if inspect.isawaitable(result):
            await result
    except Exception:
        return True
    return False


def _same_calls(left: Sequence[ToolCall], right: Sequence[ToolCall]) -> bool:
    return [asked.id for asked in left] == [asked.id for asked in right]


async def check_backend_contract(
    make_backend: BackendFactory,
    *,
    make_failing: BackendFactory | None = None,
    tools: Sequence[ToolSpec] | None = None,
    system: str = _SYSTEM,
) -> BackendReport:
    """Walk a backend through one conversation and check the contract at every step.

    See the module docstring for what the factories must return.  ``tools``
    are the tool definitions given to ``start()`` (default: one read-only
    tool); the scripted model should call one of them.

    Returns a :class:`BackendReport`; nothing is raised for a backend that
    breaks the contract - ``report.ok`` is false and ``report.problems`` says
    where.
    """
    specs = list(tools) if tools is not None else [_EXAMPLE_TOOL]
    report = BackendReport()
    backend = await _make(make_backend)
    report.backend = str(getattr(backend, "name", "") or type(backend).__name__)
    check = report._check
    try:
        check(
            isinstance(getattr(type(backend), "name", None), str) and bool(backend.name),
            "the class has a name",
        )

        # -- before start() nothing works
        check(await _raises(lambda: backend.generate()), "generate() before start() raises")
        await backend.start(system=system, tools=specs)
        check(backend.pending_tool_calls() == [], "after start() no tool call is pending")
        check(await _raises(lambda: backend.generate()), "generate() with nothing to answer raises")

        # -- a note can come at any time and does no harm
        check(
            not await _raises(lambda: backend.add_note("The operator is watching.")), "add_note() is accepted"
        )

        # -- the first reply asks for tools
        backend.add_user_text("What is going on in the lab?")
        sink = _Recorder()
        reply = await backend.generate(sink)
        if not check(isinstance(reply, ModelReply), "generate() returns a ModelReply"):
            return report
        if not check(
            reply.stop == "tool_calls", "the first reply stops for tool calls (as the check requires)"
        ):
            report.problems.append(f"  it stopped with {reply.stop!r}: {reply.detail or 'no detail'}")
            return report
        calls = list(reply.tool_calls)
        check(bool(calls), "a reply that stops for tool calls has tool calls")
        check(
            all(isinstance(asked.id, str) and asked.id and isinstance(asked.name, str) for asked in calls),
            "every tool call has an id and a name",
        )
        check(len({asked.id for asked in calls}) == len(calls), "tool-call ids do not repeat")
        check(all(isinstance(asked.arguments, dict) for asked in calls), "tool-call arguments are a dict")
        check(
            _same_calls(backend.pending_tool_calls(), calls),
            "pending_tool_calls() lists the calls of the reply",
        )
        check(sink.shown == reply.text, "what the sink was shown is the text of the reply")

        # -- while calls are pending, only their results are accepted
        check(await _raises(lambda: backend.generate()), "generate() while tool calls are pending raises")
        check(
            await _raises(lambda: backend.add_user_text("One more thing.")),
            "add_user_text() while pending raises",
        )
        outcomes = [ToolOutcome(asked.id, '{"ok":true}') for asked in calls]
        check(await _raises(lambda: backend.add_tool_results(outcomes[1:])), "a missing outcome raises")
        unknown = [*outcomes, ToolOutcome("no-such-call", "{}")]
        check(
            await _raises(lambda: backend.add_tool_results(unknown)), "an outcome for an unknown call raises"
        )
        twice = [*outcomes, outcomes[0]] if outcomes else []
        check(await _raises(lambda: backend.add_tool_results(twice)), "two outcomes for one call raise")
        check(
            _same_calls(backend.pending_tool_calls(), calls),
            "a refused add_tool_results() changes nothing",
        )

        # -- the results are accepted, and the second reply is plain text
        backend.add_tool_results(outcomes)
        check(backend.pending_tool_calls() == [], "after add_tool_results() nothing is pending")
        sink = _Recorder()
        reply = await backend.generate(sink)
        check(isinstance(reply, ModelReply) and reply.stop == "end", "the second reply ends the turn")
        check(reply.tool_calls == [], "a reply that does not stop for tool calls has none")
        check(backend.pending_tool_calls() == [], "and leaves none pending")
        check(bool(reply.text) and sink.shown == reply.text, "its text reached the sink")
        check(await _raises(lambda: backend.generate()), "generate() after a finished exchange raises")
    finally:
        await backend.close()
    check(not await _raises(backend.close), "close() can be called twice")

    if make_failing is not None:
        await _check_failure(report, await _make(make_failing), specs, system)
    return report


async def _check_failure(
    report: BackendReport, backend: ModelBackend, specs: Sequence[ToolSpec], system: str
) -> None:
    """A provider that fails once: the failure is a reply, and the request can be made again."""
    check = report._check
    try:
        await backend.start(system=system, tools=specs)
        backend.add_user_text("What is going on in the lab?")
        try:
            reply = await backend.generate(_Recorder())
        except Exception as exc:
            check(
                False, f"a provider failure is returned, not raised (generate() raised {type(exc).__name__})"
            )
            return
        check(True, "a provider failure is returned, not raised")
        check(
            isinstance(reply, ModelReply) and reply.stop == "error", "a provider failure has stop == 'error'"
        )
        check(bool(getattr(reply, "detail", "")), "a failed reply says what went wrong")
        check(getattr(reply, "tool_calls", None) == [], "a failed reply has no tool calls")
        check(backend.pending_tool_calls() == [], "a failed reply leaves no tool call pending")
        try:
            again = await backend.generate(_Recorder())
        except Exception as exc:
            check(
                False,
                f"after a failure the same request can be made again (raised {type(exc).__name__}: {exc})",
            )
            return
        check(
            isinstance(again, ModelReply) and again.stop in ("end", "tool_calls"),
            "after a failure the same request can be made again",
        )
    finally:
        await backend.close()
