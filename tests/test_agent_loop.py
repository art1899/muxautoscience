"""The agent loop: a model operating the lab through the toolset, one user turn at a time.

The model is a :class:`ScriptedBackend` (or a deliberately broken backend
where a rule is about not trusting one); the lab is the toy lab of the core
tests.  The numbered rules are those of :mod:`labmux.agent.loop`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import textwrap
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, ClassVar

import pytest

import labmux.agent
from conftest import Approver, make_lab
from labmux import CallContext, Lab, LabmuxError, Risk, SafetyPolicy, Toolset, command
from labmux.agent import (
    Agent,
    AgentBusyError,
    AgentEvent,
    AgentLimits,
    ModelBackend,
    ModelReply,
    Notice,
    ReplyDiscarded,
    ReplySink,
    ScriptedBackend,
    TextDelta,
    ThinkingDelta,
    ToolCall,
    ToolFinished,
    ToolOutcome,
    ToolStarted,
    TurnFinished,
    call,
)
from labmux.agent.backend import BackendUsageError
from labmux.agent.testing import check_backend_contract
from labmux.errors import CommunicationError, ConfigurationError
from labmux.safety.approval import ApprovalDecision, ApprovalRequest
from labmux.sim.base import SimDevice
from labmux.tools import ToolResult, ToolSpec
from toys import ToyCentrifuge, ToyHeaterShaker, ToyScale

pytestmark = pytest.mark.anyio


# -- helpers ---------------------------------------------------------------------------------------


@pytest.fixture
async def open_lab() -> AsyncIterator[Lab]:
    """A lab that asks nobody: for tests that are about something other than approval."""
    lab = make_lab(SafetyPolicy(confirm_at=None))
    async with lab:
        yield lab


def heater(lab: Lab) -> ToyHeaterShaker:
    device = lab.device("hs_1")
    assert isinstance(device, ToyHeaterShaker)
    return device


def balance(lab: Lab) -> ToyScale:
    device = lab.device("scale_1")
    assert isinstance(device, ToyScale)
    return device


def heat(temperature_c: float, **extra: Any) -> ToolCall:
    """A low-risk, idempotent action: it needs no approval and can be repeated."""
    return call(
        "execute_command",
        device_id="hs_1",
        command="set_target_temperature",
        params={"temperature_c": temperature_c},
        **extra,
    )


def mix(speed_rpm: float = 300) -> ToolCall:
    """A moderate-risk action: under the default policy a human must approve it."""
    return call("execute_command", device_id="hs_1", command="start_mixing", params={"speed_rpm": speed_rpm})


TARE = call("execute_command", device_id="scale_1", command="tare")
PROGRAM = call("execute_command", device_id="hs_1", command="run_program", params={"steps": 100})
#: Where a job is started that the model is later to cancel: the conversation's own session (the
#: lab lets a session cancel only its own jobs; only an operator may cancel any).
BENCH = CallContext(actor="pat", source="test", session_id="bench-1")


class SpyToolset(Toolset):
    """A toolset that notes every call the agent makes, and how many run at once."""

    def __init__(self, lab: Lab, **kwargs: Any) -> None:
        super().__init__(lab, **kwargs)
        self.seen: list[tuple[str, Any, CallContext | None]] = []
        self.running = 0
        self.peak = 0

    async def call(
        self, name: str, arguments: Mapping[str, Any] | None = None, ctx: CallContext | None = None
    ) -> ToolResult:
        self.seen.append((name, arguments, ctx))
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            return await super().call(name, arguments, ctx)
        finally:
            self.running -= 1


async def agent_for(lab: Lab, steps: Sequence[Any] = (), **kwargs: Any) -> Agent:
    toolset = kwargs.pop("toolset", None) or Toolset(lab, default_wait_s=2, max_wait_s=5)
    backend = kwargs.pop("backend", None) or ScriptedBackend(steps)
    agent = Agent(toolset, backend, **kwargs)
    await agent.start()
    return agent


def script(agent: Agent) -> ScriptedBackend:
    assert isinstance(agent.backend, ScriptedBackend)
    return agent.backend


async def turn(agent: Agent, text: str = "go") -> list[AgentEvent]:
    return [event async for event in agent.ask(text)]


def of(events: Sequence[AgentEvent], kind: type[Any]) -> list[Any]:
    return [event for event in events if isinstance(event, kind)]


def said(events: Sequence[AgentEvent]) -> str:
    return "".join(event.text for event in of(events, TextDelta))


def told(outcome: ToolOutcome) -> dict[str, Any]:
    """What the model was told about a call, parsed."""
    data = json.loads(outcome.text)
    assert isinstance(data, dict)
    return data


async def until(condition: Callable[[], bool], timeout_s: float = 10.0) -> None:
    async with asyncio.timeout(timeout_s):
        while not condition():
            await asyncio.sleep(0.002)


class LooseBackend(ModelBackend):
    """A backend that does not keep the contract: it hands over its replies exactly as given.

    With ``commit=True`` it also reports the tool calls of every reply as
    pending, whatever the reply's stop reason says.
    """

    name = "loose"

    def __init__(self, replies: Sequence[Any], *, commit: bool = False) -> None:
        self.model = "loose"
        self.replies = list(replies)
        self.commit = commit
        self.texts: list[str] = []
        self.results: list[list[ToolOutcome]] = []
        self.pending: list[ToolCall] = []

    async def start(self, *, system: str, tools: Sequence[ToolSpec]) -> None:
        self.system = system

    def add_user_text(self, text: str) -> None:
        self.texts.append(text)

    def add_tool_results(self, outcomes: Sequence[ToolOutcome]) -> None:
        self.results.append(list(outcomes))
        self.pending = []

    def add_note(self, text: str) -> None:
        self.texts.append(f"note: {text}")

    async def generate(self, sink: ReplySink | None = None) -> ModelReply:
        reply = self.replies.pop(0) if self.replies else ModelReply("end", text="ok")
        if isinstance(reply, Exception):
            raise reply
        if self.commit and isinstance(reply, ModelReply):
            self.pending = list(reply.tool_calls)
        return reply  # type: ignore[no-any-return]

    def pending_tool_calls(self) -> list[ToolCall]:
        return list(self.pending)


class StalledBackend(ScriptedBackend):
    """A scripted model whose reply stops arriving half-way, until ``stall`` is switched off."""

    def __init__(self, steps: Sequence[Any] = ()) -> None:
        super().__init__(steps)
        self.stall = True
        self.streaming = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = 0

    async def generate(self, sink: ReplySink | None = None) -> ModelReply:
        if self.stall:
            if sink is not None:
                sink.text("Dispensing now")
            self.streaming.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
        return await super().generate(sink)


class WaitingApprover(Approver):
    """A human who has been asked and has not answered yet."""

    def __init__(self) -> None:
        super().__init__(True)
        self.asked = asyncio.Event()
        self.answer_now = asyncio.Event()

    async def __call__(self, request: ApprovalRequest) -> ApprovalDecision | None:
        self.requests.append(request)
        self.asked.set()
        await self.answer_now.wait()
        return ApprovalDecision(True, "pat", "test", "")


# -- the basics ------------------------------------------------------------------------------------


async def test_a_plain_answer_is_streamed_and_ends_the_turn(lab: Lab) -> None:
    agent = await agent_for(lab, ["Two devices are connected."])

    events = await turn(agent, "What is in the lab?")

    assert said(events) == "Two devices are connected."
    assert events[-1] == TurnFinished(stop="end", usage={}, model="scripted")
    assert of(events, Notice) == [] and of(events, ToolStarted) == []
    assert script(agent).user_texts == ["What is in the lab?"]
    assert not agent.busy


async def test_start_gives_the_model_the_labs_instructions_and_tools(lab: Lab) -> None:
    toolset = Toolset(lab)
    backend = ScriptedBackend(["ok"])
    agent = Agent(toolset, backend, extra_instructions="Answer in German.")

    with pytest.raises(LabmuxError, match="start"):
        agent.ask("too early")
    await agent.start()
    await agent.start()  # harmless

    assert backend.system == toolset.instructions() + "\n\nAnswer in German."
    assert [spec.name for spec in backend.tools] == [spec.name for spec in toolset.specs()]
    assert agent.actor == "model:scripted" and agent.source == "chat" and agent.session_id
    with pytest.raises(LabmuxError, match="empty"):
        agent.ask("   ")
    await agent.close()
    await agent.close()  # harmless
    with pytest.raises(LabmuxError, match="closed"):
        agent.ask("too late")


async def test_two_conversations_never_share_a_session(lab: Lab) -> None:
    first, second = await agent_for(lab), await agent_for(lab)
    assert first.session_id != second.session_id
    assert (await agent_for(lab, session_id="bench-3")).session_id == "bench-3"


async def test_events_are_small_json_documents(open_lab: Lab) -> None:
    agent = await agent_for(open_lab, [heat(37), ModelReply("max_tokens", text="The plate is", detail="cut")])

    events = await turn(agent)

    kinds = [json.loads(json.dumps(event.to_dict()))["type"] for event in events]
    assert kinds == [
        "tool_started",
        "tool_finished",
        "text_delta",
        "text_delta",
        "text_delta",
        "reply_discarded",
        "notice",
        "turn_finished",
    ]
    started = of(events, ToolStarted)[0].to_dict()
    assert started == {
        "type": "tool_started",
        "call_id": "call_1",
        "name": "execute_command",
        "arguments": {
            "device_id": "hs_1",
            "command": "set_target_temperature",
            "params": {"temperature_c": 37},
        },
    }
    finished = of(events, ToolFinished)[0].to_dict()
    assert finished["is_error"] is False and finished["data"]["status"] == "succeeded"
    with pytest.raises(AttributeError):
        events[0].name = "other"  # type: ignore[attr-defined, misc]


async def test_thinking_and_discarded_drafts_reach_the_consumer(lab: Lab) -> None:
    class Hesitant(ScriptedBackend):
        async def generate(self, sink: ReplySink | None = None) -> ModelReply:
            assert sink is not None
            sink.thinking("The user wants the device list.")
            sink.text("Let me che")
            sink.discard("unparseable_tool_input")
            return await super().generate(sink)

    agent = await agent_for(lab, backend=Hesitant(["Two devices."]))

    events = await turn(agent)

    assert of(events, ThinkingDelta) == [ThinkingDelta("The user wants the device list.")]
    assert of(events, ReplyDiscarded) == [ReplyDiscarded("unparseable_tool_input")]
    kinds = [event.type for event in events]
    assert kinds.index("reply_discarded") < kinds.index("turn_finished")
    assert "".join(e.text for e in events[kinds.index("reply_discarded") :] if isinstance(e, TextDelta)) == (
        "Two devices."
    )


async def test_usage_is_added_up_over_the_turn(open_lab: Lab) -> None:
    steps = [
        ModelReply("tool_calls", [heat(30)], usage={"input_tokens": 100, "output_tokens": 20}, model="m-1"),
        ModelReply("end", text="Done.", usage={"input_tokens": 150, "output_tokens": 5, "cache_read": 90}),
    ]
    agent = await agent_for(open_lab, steps)

    events = await turn(agent)

    assert events[-1] == TurnFinished(
        stop="end", usage={"input_tokens": 250, "output_tokens": 25, "cache_read": 90}, model="scripted"
    )


async def test_the_example_in_the_package_documentation_runs(capsys: pytest.CaptureFixture[str]) -> None:
    doc = labmux.agent.__doc__ or ""
    lines = doc.split("::\n", 1)[1].splitlines()
    code = [line for line in lines if line.startswith("    ") or not line.strip()]
    source = textwrap.dedent("\n".join(code)).replace("asyncio.run(main())", "")
    namespace: dict[str, Any] = {"__name__": "labmux_agent_example"}
    exec(compile(source, "<labmux.agent example>", "exec"), namespace)

    await namespace["main"]()

    printed = capsys.readouterr().out
    assert "tool_started" in printed and "tool_finished" in printed and "turn_finished" in printed
    assert "asyncio.run(main())" in doc


# -- rule 1: tools run only when the reply stopped for tool calls --------------------------------------


@pytest.mark.parametrize(
    "stop", ["max_tokens", "refusal", "context_full", "error", "end", "something_new", None]
)
@pytest.mark.parametrize("commit", [False, True])
async def test_tools_never_run_unless_the_reply_stopped_for_tool_calls(
    open_lab: Lab, stop: Any, commit: bool
) -> None:
    rogue = ModelReply(stop, [ToolCall("x1", "execute_command", heat(95).arguments)], text="Heating.")
    backend = LooseBackend([rogue], commit=commit)
    agent = await agent_for(open_lab, backend=backend)

    events = await turn(agent, "Heat the plate to 95.")

    assert heater(open_lab).calls == [] and heater(open_lab).target is None
    assert open_lab.jobs.active() == [] and of(events, ToolStarted) == []
    finished = events[-1]
    assert isinstance(finished, TurnFinished)
    assert finished.stop == (stop if stop in ("max_tokens", "refusal", "context_full", "end") else "error")
    if commit:  # the backend left a call open: it is answered, not run, so the history stays valid
        assert backend.pending_tool_calls() == []
        (leftover,) = backend.results[0]
        assert leftover.call_id == "x1" and leftover.is_error and "not run" in leftover.text.lower()
    else:
        assert backend.results == []
    assert (await turn(agent, "Never mind."))[-1] == TurnFinished(stop="end", usage={}, model="loose")


async def test_a_reply_that_announces_tool_calls_but_gives_none_ends_the_turn_with_an_error(lab: Lab) -> None:
    agent = await agent_for(lab, backend=LooseBackend([ModelReply("tool_calls", [])]))

    events = await turn(agent)

    assert [notice.level for notice in of(events, Notice)] == ["error"]
    assert events[-1] == TurnFinished(stop="error", usage={}, model="loose")


async def test_calls_the_backend_does_not_hold_as_pending_are_not_run(open_lab: Lab) -> None:
    # The reply names a call that the backend's own history does not know: running it would act
    # behind the model's back, so nothing runs.
    backend = LooseBackend(
        [ModelReply("tool_calls", [ToolCall("x1", "execute_command", heat(50).arguments)])]
    )
    agent = await agent_for(open_lab, backend=backend)

    events = await turn(agent)

    assert heater(open_lab).calls == [] and of(events, ToolStarted) == []
    assert [notice.level for notice in of(events, Notice)] == ["error"]
    assert events[-1] == TurnFinished(stop="error", usage={}, model="loose")


@pytest.mark.parametrize("failure", [RuntimeError("boom"), "not a reply"])
async def test_a_backend_that_breaks_down_ends_the_turn_and_the_conversation_goes_on(
    lab: Lab, failure: Any, caplog: pytest.LogCaptureFixture
) -> None:
    agent = await agent_for(lab, backend=LooseBackend([failure]))

    events = await turn(agent)

    (notice,) = of(events, Notice)
    assert notice.level == "error" and "backend" in notice.text
    assert events[-1] == TurnFinished(stop="error", usage={}, model="loose")
    assert not agent.busy
    assert (await turn(agent, "again"))[-1] == TurnFinished(stop="end", usage={}, model="loose")


# -- rule 2: one at a time, in order, and nothing after a failure ---------------------------------------


async def test_calls_of_one_reply_run_in_order_one_at_a_time(open_lab: Lab) -> None:
    toolset = SpyToolset(open_lab, default_wait_s=2, max_wait_s=5)
    quick = call("execute_command", device_id="hs_1", command="run_program", params={"steps": 2})
    agent = await agent_for(open_lab, [[quick, heat(40), call("read_properties", device_id="hs_1")], "Done."])
    agent.toolset = toolset

    events = await turn(agent)

    assert toolset.peak == 1
    assert [name for name, _, _ in toolset.seen] == ["execute_command", "execute_command", "read_properties"]
    assert [name for name, _ in heater(open_lab).calls] == ["run_program", "set_target_temperature"]
    assert [(e.type, e.call_id) for e in events if isinstance(e, (ToolStarted, ToolFinished))] == [
        ("tool_started", "call_1"),
        ("tool_finished", "call_1"),
        ("tool_started", "call_2"),
        ("tool_finished", "call_2"),
        ("tool_started", "call_3"),
        ("tool_finished", "call_3"),
    ]
    assert [outcome.call_id for outcome in script(agent).outcomes] == ["call_1", "call_2", "call_3"]
    assert not any(outcome.is_error for outcome in script(agent).outcomes)
    assert said(events) == "Done."


async def test_after_a_failed_call_the_rest_of_the_reply_is_not_run(open_lab: Lab) -> None:
    balance(open_lab).broken = True  # tare will fail: "no reply"
    reply = [heat(37), TARE, heat(40), call("read_properties", device_id="hs_1")]
    agent = await agent_for(open_lab, [reply, "The balance did not answer; I stopped there."])

    events = await turn(agent, "Heat to 37, tare, then heat to 40.")

    assert heater(open_lab).calls == [("set_target_temperature", {"temperature_c": 37})]
    assert heater(open_lab).target == 37
    outcomes = script(agent).outcomes
    assert [outcome.call_id for outcome in outcomes] == ["call_1", "call_2", "call_3", "call_4"]
    assert [outcome.is_error for outcome in outcomes] == [False, True, True, True]
    assert told(outcomes[1])["error"]["code"] == "communication_error"
    for skipped in outcomes[2:]:
        error = told(skipped)["error"]
        assert error["code"] == "skipped"
        assert "earlier call in the same reply failed" in error["message"] and "call_2" in error["message"]
        assert "decide again" in error["hint"]
    assert [e.call_id for e in of(events, ToolStarted)] == ["call_1", "call_2"]  # the others never started
    assert [(e.call_id, e.is_error) for e in of(events, ToolFinished)] == [
        ("call_1", False),
        ("call_2", True),
        ("call_3", True),
        ("call_4", True),
    ]
    assert events[-1] == TurnFinished(stop="end", usage={}, model="scripted")  # the model decided again


async def test_a_command_that_times_out_counts_as_a_failure(open_lab: Lab) -> None:
    heater(open_lab).home_delay = 5.0  # 'home' has a hard limit of 0.2 s
    home = call("execute_command", device_id="hs_1", command="home")
    agent = await agent_for(open_lab, [[home, heat(45)], "Homing timed out."])

    await turn(agent)

    first, second = script(agent).outcomes
    assert first.is_error and told(first)["error"]["code"] == "timeout"
    assert second.is_error and told(second)["error"]["code"] == "skipped"
    assert heater(open_lab).target is None


async def test_a_job_that_is_still_running_when_the_wait_ends_is_not_a_failure(open_lab: Lab) -> None:
    slow = call(
        "execute_command", device_id="hs_1", command="run_program", params={"steps": 100}, wait_s=0.05
    )
    agent = await agent_for(open_lab, [[slow, call("get_lab_status")], "It is still running."])

    await turn(agent)

    first, second = script(agent).outcomes
    assert not first.is_error and told(first)["finished"] is False and "get_job" in told(first)["next"]
    assert not second.is_error and told(second)["active_jobs"][0]["job_id"] == told(first)["job_id"]
    job = open_lab.jobs.get(told(first)["job_id"])
    assert not job.finished  # the job belongs to the lab and goes on after the turn
    await open_lab.cancel(job.id)


# -- stop requests are never withheld ---------------------------------------------------------------


async def test_a_failed_call_does_not_hold_back_a_request_to_stop(open_lab: Lab) -> None:
    balance(open_lab).broken = True
    running = await open_lab.submit("hs_1", "run_program", {"steps": 100}, ctx=BENCH)
    await until(lambda: heater(open_lab).speed == 500.0)
    reply = [
        TARE,  # fails
        heat(40),  # skipped: an action after a failure
        call("execute_command", device_id="hs_1", command="stop_heating"),  # a stop command: runs
        call("cancel_job", job_id=running.id),  # runs
        call("stop_device", device_id="hs_1", reason="the balance is not answering"),  # runs
    ]
    agent = await agent_for(open_lab, [reply, "Stopped."], session_id=BENCH.session_id)

    await turn(agent)

    outcomes = script(agent).outcomes
    assert [outcome.is_error for outcome in outcomes] == [True, True, False, False, False]
    assert told(outcomes[1])["error"]["code"] == "skipped"
    # Two stop() calls: the cancelled program's own (an interrupted command leaves its device
    # stopped), then the one the model asked for.
    assert ("stop_heating", {}) in heater(open_lab).calls and heater(open_lab).stops == 2
    assert running.state.value == "cancelled"
    assert ("set_target_temperature", {"temperature_c": 40}) not in heater(open_lab).calls


async def test_an_emergency_stop_runs_before_everything_else_in_its_reply(
    lab: Lab, approver: Approver
) -> None:
    # The first call would wait for a human; the stop the model asked for must not wait behind it.
    reply = [mix(), heat(40), call("emergency_stop", reason="the plate is smoking")]
    agent = await agent_for(lab, [reply, "I stopped the lab."], approver=approver)

    events = await turn(agent)

    assert lab.estop.engaged and heater(lab).stops == 1
    assert [e.call_id for e in of(events, ToolStarted)] == ["call_3", "call_1"]
    assert approver.requests == [] and heater(lab).calls == []  # nothing acted after the stop
    outcomes = script(agent).outcomes
    assert [outcome.call_id for outcome in outcomes] == ["call_1", "call_2", "call_3"]  # answered in order
    assert told(outcomes[0])["error"]["code"] == "emergency_stop_active"
    assert told(outcomes[1])["error"]["code"] == "skipped"
    assert not outcomes[2].is_error and told(outcomes[2])["emergency_stop"]["engaged"] is True


async def test_limits_do_not_hold_back_a_request_to_stop(open_lab: Lab) -> None:
    reply = [
        heat(30),
        heat(31),
        call("stop_device", device_id="hs_1"),
        call("emergency_stop", reason="enough"),
    ]
    agent = await agent_for(open_lab, [reply, "unused"], limits=AgentLimits(max_tool_calls_per_turn=1))

    events = await turn(agent)

    # The emergency stop went first and used up the one call this turn allows; the two actions
    # were refused by the limit, and the request to stop the device was carried out all the same.
    assert open_lab.estop.engaged and heater(open_lab).stops == 2 and heater(open_lab).calls == []
    codes = [told(o).get("error", {}).get("code") for o in script(agent).outcomes]
    assert codes == ["limit_reached", "limit_reached", None, None]
    assert events[-1].stop == "limit" and script(agent).remaining == 1


async def test_a_request_to_stop_is_passed_on_in_whatever_shape_it_arrives(open_lab: Lab) -> None:
    toolset = SpyToolset(open_lab, default_wait_s=2, max_wait_s=5)
    odd = {"device_id": "hs_1", "reason": 7, "urgency": "now"}  # not what the tool's schema says
    steps = [
        ToolCall("s1", "stop_device", odd),
        call("emergency_stop"),  # no arguments at all
        ToolCall("s3", "emergency_stop", ["smoke"]),  # type: ignore[arg-type]
        "Everything is stopped.",
    ]
    agent = await agent_for(open_lab, steps, toolset=toolset)

    events = await turn(agent)

    # Neither checked nor tidied up on the way: what to make of them is the toolset's decision.
    assert [arguments for _, arguments, _ in toolset.seen] == [odd, {}, ["smoke"]]
    assert toolset.seen[0][1] is odd
    assert not any(outcome.is_error for outcome in script(agent).outcomes)
    assert open_lab.estop.engaged and heater(open_lab).stops >= 3
    assert len(of(events, ToolStarted)) == 3 and events[-1].stop == "end"


# -- what a person must not miss ---------------------------------------------------------------------


async def test_a_device_that_does_not_confirm_its_safe_state_is_announced_to_the_person() -> None:
    lab = make_lab(SafetyPolicy(confirm_at=None, stop_timeout_s=0.05))
    async with lab:
        balance(lab).unreachable = True  # its stop() never answers
        steps = [
            call("stop_device", device_id="scale_1"),
            "I stopped the balance.",
        ]  # the model plays it down
        agent = await agent_for(lab, steps)

        events = await turn(agent)

        (finished,) = of(events, ToolFinished)
        warning = finished.data["warning"]
        assert finished.is_error and "scale_1 DID NOT CONFIRM A SAFE STATE" in warning
        # The loop says it itself, in the lab's own words, directly after the result.
        (notice,) = of(events, Notice)
        assert notice.level == "error" and warning in notice.text and "stop_device (call_1)" in notice.text
        assert events.index(notice) == events.index(finished) + 1
        assert said(events) == "I stopped the balance."


async def test_an_interrupted_command_whose_device_did_not_stop_is_announced_too(
    open_lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    hs = heater(open_lab)

    async def no_answer() -> None:
        raise CommunicationError("no reply to STOP")

    running = await open_lab.submit("hs_1", "run_program", {"steps": 100}, ctx=BENCH)
    await until(lambda: hs.speed == 500.0)
    monkeypatch.setattr(hs, "stop", no_answer)
    agent = await agent_for(
        open_lab, [call("cancel_job", job_id=running.id), "Cancelled."], session_id=BENCH.session_id
    )

    events = await turn(agent)

    (finished,) = of(events, ToolFinished)
    stop = finished.data["error"]["details"]["device_stop"]
    assert (stop["device_id"], stop["outcome"]) == ("hs_1", "failed")  # passed on whole, not summarised
    (notice,) = of(events, Notice)
    assert notice.level == "error" and "hs_1 DID NOT CONFIRM A SAFE STATE" in notice.text
    assert "no reply to STOP" in notice.text  # what became of the device, from details.device_stop
    assert "DID NOT CONFIRM" in script(agent).outcomes[0].text  # and the model was told the same


async def test_the_announcement_is_kept_for_a_person_who_stopped_listening_at_the_result() -> None:
    lab = make_lab(SafetyPolicy(confirm_at=None, stop_timeout_s=0.05))
    async with lab:
        balance(lab).unreachable = True
        agent = await agent_for(lab, [call("stop_device", device_id="scale_1"), "unused"])

        async with contextlib.aclosing(agent.ask("Stop the balance.")) as events:
            async for event in events:
                if isinstance(event, ToolFinished):
                    break  # gone before the notice that follows the result

        interrupted, alert = agent.take_notices()
        assert interrupted.level == "warning" and "interrupted" in interrupted.text
        assert alert.level == "error" and "scale_1 DID NOT CONFIRM A SAFE STATE" in alert.text
        # The call had its real result; the history holds it.
        assert "DID NOT CONFIRM" in script(agent).outcomes[0].text


async def test_a_stop_that_went_well_needs_no_announcement(open_lab: Lab) -> None:
    running = await open_lab.submit("hs_1", "run_program", {"steps": 100}, ctx=BENCH)
    await until(lambda: heater(open_lab).speed == 500.0)
    agent = await agent_for(
        open_lab, [call("cancel_job", job_id=running.id), "Cancelled."], session_id=BENCH.session_id
    )

    events = await turn(agent)

    (finished,) = of(events, ToolFinished)
    assert finished.data["error"]["details"]["device_stop"]["outcome"] == "stopped"
    assert of(events, Notice) == []


# -- rule 3: every call carries the agent's identity and the call id --------------------------------


async def test_every_call_goes_through_the_toolset_with_the_agents_context(
    open_lab: Lab, approver: Approver
) -> None:
    toolset = SpyToolset(open_lab, default_wait_s=2, max_wait_s=5)
    steps = [[ToolCall("toolu_01A", "execute_command", heat(37).arguments), call("list_devices")], "Done."]
    agent = await agent_for(open_lab, steps, toolset=toolset, approver=approver)

    await turn(agent)

    (first, _, ctx), (second, _, other) = toolset.seen
    assert (first, second) == ("execute_command", "list_devices")
    assert ctx == CallContext(
        actor="model:scripted",
        source="chat",
        session_id=agent.session_id,
        request_id="toolu_01A",
        approver=approver,
        approver_trust="client",  # the careful one, unless the front end says it is labmux's own prompt
    )
    assert other is not None and other.request_id == "call_2"
    record = next(r for r in open_lab.audit.recent(50) if r["event"] == "command.requested")
    assert (record["actor"], record["source"], record["session"], record["request_id"]) == (
        "model:scripted",
        "chat",
        agent.session_id,
        "toolu_01A",
    )


async def test_the_identity_given_to_the_agent_is_the_one_the_lab_sees(open_lab: Lab) -> None:
    toolset = SpyToolset(open_lab)
    agent = await agent_for(
        open_lab,
        [call("get_lab_status"), "ok"],
        toolset=toolset,
        actor="model:claude via kim",
        source="web",
        session_id="bench-3",
        approver_trust="client",
    )

    await turn(agent)

    ctx = toolset.seen[0][2]
    assert ctx is not None
    assert (ctx.actor, ctx.source, ctx.session_id, ctx.approver, ctx.approver_trust) == (
        "model:claude via kim",
        "web",
        "bench-3",
        None,
        "client",
    )


async def test_a_call_that_is_replayed_with_the_same_id_returns_the_same_job(open_lab: Lab) -> None:
    same = ToolCall("toolu_same", "execute_command", mix(300).arguments)
    first = await agent_for(open_lab, [same, "Mixing."], session_id="bench-3")
    await turn(first)
    # The front end restarts and replays the conversation: same session, same tool call.
    again = await agent_for(open_lab, [same, "Mixing."], session_id="bench-3")
    await turn(again)

    assert told(script(first).outcomes[0])["job_id"] == told(script(again).outcomes[0])["job_id"]
    assert [name for name, _ in heater(open_lab).calls] == ["start_mixing"]  # it acted once


async def test_a_call_id_that_was_used_before_in_the_conversation_is_not_run(open_lab: Lab) -> None:
    # The lab would take the second call for a retry of the first and hand back the old job:
    # the model would believe it had mixed twice.
    same = ToolCall("call_0", "execute_command", mix(300).arguments)
    agent = await agent_for(open_lab, [same, same, "Hm."])

    events = await turn(agent)

    first, second = script(agent).outcomes
    assert not first.is_error
    assert second.is_error and told(second)["error"]["code"] == "duplicate_call_id"
    assert [name for name, _ in heater(open_lab).calls] == ["start_mixing"]
    assert len(of(events, ToolStarted)) == 1


# -- rule 4: arguments are the toolset's business -------------------------------------------------------


async def test_arguments_reach_the_toolset_untouched_and_bad_ones_come_back_as_errors(open_lab: Lab) -> None:
    toolset = SpyToolset(open_lab)
    odd = {"device_id": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": "hot"}}
    steps = [
        ToolCall("c1", "execute_command", odd),
        ToolCall("c2", "open_airlock", {"door": 1}),
        ToolCall("c3", "read_properties", ["hs_1"]),  # type: ignore[arg-type]
        ToolCall("c4", "execute_command", {"device_id": "hs_1"}),
        "I could not do that.",
    ]
    agent = await agent_for(open_lab, steps, toolset=toolset)

    events = await turn(agent)

    assert [arguments for _, arguments, _ in toolset.seen] == [
        odd,
        {"door": 1},
        ["hs_1"],
        {"device_id": "hs_1"},
    ]
    assert toolset.seen[0][1] is odd  # not copied, not repaired
    errors = [told(outcome)["error"] for outcome in script(agent).outcomes]
    assert [error["code"] for error in errors] == [
        "invalid_parameters",
        "error",
        "invalid_parameters",
        "invalid_parameters",
    ]
    assert "unknown tool 'open_airlock'" in errors[1]["message"] and "list_devices" in errors[1]["hint"]
    assert heater(open_lab).calls == []
    assert all(event.is_error for event in of(events, ToolFinished))
    assert events[-1] == TurnFinished(stop="end", usage={}, model="scripted")


# -- rule 5: limits per turn -----------------------------------------------------------------------


async def test_the_turn_ends_when_the_model_asks_for_more_tool_calls_than_allowed(lab: Lab) -> None:
    steps = [call("get_lab_status") for _ in range(10)]
    agent = await agent_for(lab, [*steps, "unused"], limits=AgentLimits(max_tool_calls_per_turn=3))

    events = await turn(agent, "Keep an eye on the lab.")

    outcomes = script(agent).outcomes
    assert [outcome.is_error for outcome in outcomes] == [False, False, False, True]
    refused = told(outcomes[3])["error"]
    assert refused["code"] == "limit_reached" and "3 tool calls" in refused["message"]
    assert len(of(events, ToolStarted)) == 3
    (notice,) = of(events, Notice)
    assert notice.level == "warning" and "3 tool calls" in notice.text and "get_lab_status" in notice.text
    assert events[-1] == TurnFinished(stop="limit", usage={}, model="scripted")
    assert script(agent).remaining == 7  # the model was not asked again: control is back with the person
    assert script(agent).pending_tool_calls() == []

    events = await turn(agent, "Go on.")  # the conversation continues, with a fresh allowance

    assert len(of(events, ToolStarted)) == 3 and events[-1].stop == "limit"
    kinds = [kind for kind, _ in script(agent).transcript]
    assert kinds[:2] == ["user", "assistant"] and kinds.count("user") == 2
    assert kinds.count("assistant") == kinds.count("tool_results") == 8


async def test_actions_have_their_own_limit_and_dry_runs_and_reads_do_not_count(open_lab: Lab) -> None:
    reply = [
        heat(30),  # action 1
        call("read_properties", device_id="hs_1"),  # a read
        heat(31, dry_run=True),  # only a check
        heat(32),  # action 2
        call("list_devices"),  # a read
        heat(33),  # action 3: over the limit
        call("read_properties", device_id="hs_1"),  # not run either: the turn is over
    ]
    agent = await agent_for(open_lab, [reply, "unused"], limits=AgentLimits(max_actions_per_turn=2))

    events = await turn(agent)

    assert [params["temperature_c"] for _, params in heater(open_lab).calls] == [30, 32]
    outcomes = script(agent).outcomes
    assert [outcome.is_error for outcome in outcomes] == [False, False, False, False, False, True, True]
    assert told(outcomes[2])["dry_run"] is True
    for refused in outcomes[5:]:
        assert told(refused)["error"]["code"] == "limit_reached"
        assert "2 actions" in told(refused)["error"]["message"]
    (notice,) = of(events, Notice)
    assert "2 actions" in notice.text
    assert events[-1].stop == "limit" and script(agent).remaining == 1


async def test_the_same_call_failing_the_same_way_again_and_again_ends_the_turn(open_lab: Lab) -> None:
    heater(open_lab).lid = False  # mixing is refused while the lid is open
    look = call("read_properties", device_id="hs_1", properties=["lid_closed"])
    steps = [mix(), look, mix(), look, [mix(), heat(40)], "unused"]
    agent = await agent_for(open_lab, steps, limits=AgentLimits(max_repeated_failures=3))

    events = await turn(agent, "Mix the plate.")

    outcomes = script(agent).outcomes
    assert [told(o).get("error", {}).get("code") for o in outcomes] == [
        "interlock",
        None,
        "interlock",
        None,
        "interlock",
        "limit_reached",
    ]
    assert "3 times in a row" in told(outcomes[5])["error"]["message"]
    (notice,) = of(events, Notice)
    assert notice.level == "warning" and "3 times in a row" in notice.text and "interlock" in notice.text
    assert events[-1].stop == "limit" and script(agent).remaining == 1
    assert heater(open_lab).calls == []


async def test_a_call_with_arguments_nested_too_deeply_gets_an_error_result_and_the_turn_goes_on(
    open_lab: Lab,
) -> None:
    # Deeper than the JSON encoder of any supported Python takes (3.11 gives up near 1000 levels).
    deep: Any = "bottom"
    for _ in range(100_000):
        deep = {"a": deep}
    nested = call("execute_command", device_id="hs_1", command="start_mixing", params={"x": deep})
    steps = [nested, nested, "That did not work."]
    agent = await agent_for(open_lab, steps, limits=AgentLimits(max_repeated_failures=2))

    events = await turn(agent, "Mix it.")

    outcomes = script(agent).outcomes
    assert len(outcomes) == 2 and all(o.is_error for o in outcomes)
    assert told(outcomes[0])["error"]["code"] == "invalid_parameters"
    # The repeat is still recognised, although the arguments cannot be written as JSON.
    assert events[-1].stop == "limit" and "2 times in a row" in of(events, Notice)[0].text
    assert heater(open_lab).calls == []


async def test_different_failures_and_a_success_in_between_do_not_count_as_a_repeat(open_lab: Lab) -> None:
    hs = heater(open_lab)
    hs.lid = False

    def close_the_lid(_: list[ToolOutcome]) -> ToolCall:
        hs.lid = True
        return mix(300)

    def open_it_again(_: list[ToolOutcome]) -> ToolCall:
        hs.lid = False
        return mix(300)

    steps = [mix(300), mix(400), close_the_lid, open_it_again, "It keeps changing."]
    agent = await agent_for(open_lab, steps, limits=AgentLimits(max_repeated_failures=2))

    events = await turn(agent)

    # 300 fails, 400 fails (another call), 300 works (lid closed), 300 fails again: never twice in a row.
    codes = [told(o).get("error", {}).get("code") for o in script(agent).outcomes]
    assert codes[0] == codes[1] == "interlock" and codes[2] is None and codes[3] is not None
    assert events[-1] == TurnFinished(stop="end", usage={}, model="scripted")


async def test_a_device_that_is_being_stopped_is_not_a_failure_that_repeats(
    open_lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    begun, release = asyncio.Event(), asyncio.Event()

    async def slow_stop() -> None:
        begun.set()
        await release.wait()

    monkeypatch.setattr(balance(open_lab), "stop", slow_stop)
    stopping = asyncio.ensure_future(open_lab.stop_device("scale_1", "it drifts"))
    await begun.wait()
    steps = [TARE, TARE, TARE, "The balance is being stopped; I will try again later."]
    agent = await agent_for(open_lab, steps, limits=AgentLimits(max_repeated_failures=2))

    events = await turn(agent)

    # The lab said "try again" each time (nothing was started), so trying again did not end the turn.
    errors = [told(outcome)["error"] for outcome in script(agent).outcomes]
    assert [error["code"] for error in errors] == ["device_busy"] * 3
    assert all(error["retryable"] and "being stopped" in error["message"] for error in errors)
    assert events[-1].stop == "end" and of(events, Notice) == []
    release.set()
    assert (await stopping)["outcome"] == "stopped"


def test_limits_must_make_sense() -> None:
    assert AgentLimits() == AgentLimits(50, 25, 3)
    for bad in ({"max_tool_calls_per_turn": -1}, {"max_actions_per_turn": -1}, {"max_repeated_failures": 0}):
        with pytest.raises(ConfigurationError) as refused:
            AgentLimits(**bad)
        assert refused.value.hint


# -- rule 6: interruption --------------------------------------------------------------------------


async def test_interrupting_a_turn_during_a_tool_call_keeps_the_history_valid_and_the_job_running(
    open_lab: Lab,
) -> None:
    hs = heater(open_lab)
    agent = await agent_for(open_lab, [[PROGRAM, heat(50)], "I see the turn was interrupted."])
    task = asyncio.ensure_future(turn(agent, "Run the program, then heat to 50."))
    await until(lambda: hs.speed == 500.0)  # the program is running on the instrument

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not agent.busy and script(agent).pending_tool_calls() == []
    in_flight, not_started = script(agent).outcomes
    assert in_flight.call_id == "call_1" and in_flight.is_error
    error = told(in_flight)["error"]
    assert error["code"] == "interrupted" and "interrupted" in error["message"]
    assert "may still be running" in error["message"] and "get_lab_status" in error["hint"]
    assert not_started.call_id == "call_2" and not_started.is_error
    assert (
        "Not run" in told(not_started)["error"]["message"]
        and "get_lab_status" in told(not_started)["error"]["hint"]
    )
    # The job was not cancelled: it belongs to the lab.
    (job,) = open_lab.jobs.active()
    assert hs.speed == 500.0 and hs.target is None
    (notice,) = agent.take_notices()
    assert notice.level == "warning" and "interrupted" in notice.text
    assert "cancels nothing" in notice.text and job.id in notice.text
    assert agent.take_notices() == []
    interrupted = [r for r in open_lab.audit.recent(50) if r["event"] == "chat.interrupted"]
    assert len(interrupted) == 1 and interrupted[0]["session"] == agent.session_id

    events = await turn(agent, "What happened?")  # the conversation goes on

    assert said(events) == "I see the turn was interrupted."
    assert [kind for kind, _ in script(agent).transcript] == [
        "user",
        "assistant",
        "tool_results",
        "user",
        "assistant",
    ]
    await open_lab.cancel(job.id)


async def test_a_consumer_that_stops_listening_interrupts_the_turn_before_the_call_runs(
    open_lab: Lab,
) -> None:
    agent = await agent_for(open_lab, [[heat(50), heat(60)], "Nothing was heated."])

    async with contextlib.aclosing(agent.ask("Heat to 50, then to 60.")) as events:
        async for event in events:
            if isinstance(event, ToolStarted):
                break  # the person closed the window

    assert heater(open_lab).calls == [] and not agent.busy
    outcomes = script(agent).outcomes
    assert [outcome.call_id for outcome in outcomes] == ["call_1", "call_2"]
    assert all(o.is_error and told(o)["error"]["code"] == "interrupted" for o in outcomes)

    events = await turn(agent, "Did anything happen?")  # the notice is not lost: it opens the next turn

    assert isinstance(events[0], Notice) and "interrupted" in events[0].text
    assert said(events) == "Nothing was heated." and agent.take_notices() == []


async def test_interrupting_while_the_model_is_still_answering_runs_nothing(open_lab: Lab) -> None:
    backend = StalledBackend(["Nothing was dispensed."])
    agent = await agent_for(open_lab, backend=backend)
    task = asyncio.ensure_future(turn(agent, "Dispense 1 mL."))
    await backend.streaming.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert backend.cancelled == 1 and not agent.busy
    assert backend.outcomes == [] and heater(open_lab).calls == []
    (notice,) = agent.take_notices()
    assert "had not finished its reply" in notice.text and "cancels nothing" in notice.text
    backend.stall = False
    events = await turn(agent, "Never mind.")
    assert said(events) == "Nothing was dispensed."
    assert backend.user_texts == ["Dispense 1 mL.", "Never mind."]


async def test_a_request_waiting_for_approval_keeps_waiting_when_the_turn_is_interrupted(lab: Lab) -> None:
    human = WaitingApprover()
    agent = await agent_for(lab, [mix(), "ok"], approver=human)
    task = asyncio.ensure_future(turn(agent, "Mix the plate."))
    await human.asked.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    (job,) = lab.jobs.active()
    assert job.state.value == "pending_approval" and heater(lab).calls == []
    (notice,) = agent.take_notices()
    assert job.id in notice.text and "waiting for approval" in notice.text
    assert told(script(agent).outcomes[0])["error"]["code"] == "interrupted"
    await lab.cancel(job.id)  # the operator withdraws it
    assert job.state.value == "cancelled" and heater(lab).calls == []


async def test_an_emergency_stop_under_way_is_carried_through_when_the_turn_is_interrupted() -> None:
    # Long against how late a busy computer runs the test: the shaker's stop is confirmed within it,
    # and the stop is still under way when the test looks.
    lab = make_lab(SafetyPolicy(confirm_at=None, stop_timeout_s=2.0))
    async with lab:
        balance(lab).unreachable = True  # its stop() hangs: the emergency stop takes 2 s
        agent = await agent_for(lab, [call("emergency_stop", reason="smoke"), "unused"])

        async with contextlib.aclosing(agent.ask("Stop everything!")) as events:
            first = await anext(events)
            assert isinstance(first, ToolStarted) and first.name == "emergency_stop"
            assert lab.estop.engaged  # latched before the consumer even heard of the call
        # ... and here the consumer is gone, in the middle of the stop.

        assert not any(r["event"] == "estop.completed" for r in lab.audit.recent(50))
        await agent.close()  # waits for what the agent still has under way
        completed = [r for r in lab.audit.recent(50) if r["event"] == "estop.completed"]
        assert len(completed) == 1 and completed[0]["devices"]["hs_1"] == {"outcome": "stopped"}
        assert heater(lab).stops == 1
        outcome = script(agent).outcomes[0]
        assert outcome.is_error and "still being carried out" in told(outcome)["error"]["message"]
        # What the stop found out after the consumer had gone is not lost either.
        interrupted, alert = agent.take_notices()
        assert interrupted.level == "warning" and "emergency_stop (call_1)" in interrupted.text
        assert alert.level == "error" and "NOT ALL DEVICES CONFIRMED A SAFE STATE: scale_1" in alert.text


async def test_closing_the_conversation_while_the_model_is_answering_ends_the_turn(open_lab: Lab) -> None:
    backend = StalledBackend(["never said"])
    agent = await agent_for(open_lab, backend=backend)
    task = asyncio.ensure_future(turn(agent, "Dispense 1 mL."))
    await backend.streaming.wait()

    await agent.close()

    with pytest.raises(LabmuxError, match="closed"):
        await task
    assert backend.cancelled == 1 and not agent.busy and heater(open_lab).calls == []
    (notice,) = agent.take_notices()
    assert "had not finished its reply" in notice.text
    with pytest.raises(LabmuxError, match="closed"):
        agent.ask("too late")


async def test_closing_the_conversation_during_a_tool_call_starts_nothing_more_and_cancels_nothing(
    open_lab: Lab,
) -> None:
    hs = heater(open_lab)
    agent = await agent_for(open_lab, [[PROGRAM, heat(50)], "unused"])
    task = asyncio.ensure_future(turn(agent, "Run the program, then heat to 50."))
    await until(lambda: hs.speed == 500.0)

    await agent.close()

    # The conversation is left valid at once: both calls are answered ...
    in_flight, not_started = script(agent).outcomes
    assert told(in_flight)["error"]["code"] == told(not_started)["error"]["code"] == "interrupted"
    assert "may still be running" in told(in_flight)["error"]["message"]
    # ... the job goes on, because it belongs to the lab ...
    (job,) = open_lab.jobs.active()
    assert hs.speed == 500.0 and not task.done()
    await open_lab.cancel(job.id)
    # ... and when the call that was under way returns, the turn ends there: nothing more is started.
    with pytest.raises(LabmuxError, match="closed"):
        await task
    assert hs.target is None and [name for name, _ in hs.calls] == ["run_program"]
    assert script(agent).remaining == 1 and not agent.busy


# -- rule 7: replies that did not complete ----------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "level", "needle"),
    [
        (ModelReply("max_tokens", detail="It reached 64000 output tokens."), "warning", "cut off"),
        (
            ModelReply("refusal", detail="I can't help with culturing that."),
            "warning",
            "I can't help with culturing that.",
        ),
        (ModelReply("refusal"), "warning", "no explanation"),
        (ModelReply("context_full"), "error", "new conversation"),
        (
            ModelReply("error", detail="Claude is overloaded right now. Retry shortly."),
            "error",
            "Claude is overloaded",
        ),
        (ModelReply("error"), "error", "no details"),
    ],
)
async def test_a_reply_that_did_not_complete_ends_the_turn_cleanly(
    open_lab: Lab, reply: ModelReply, level: str, needle: str
) -> None:
    agent = await agent_for(open_lab, [reply, "Here I am again."])

    events = await turn(agent, "Heat the plate.")

    (notice,) = of(events, Notice)
    assert notice.level == level and needle in notice.text
    assert events[-1] == TurnFinished(stop=reply.stop, usage={}, model="scripted")
    assert of(events, ToolStarted) == [] and heater(open_lab).calls == [] and not agent.busy

    events = await turn(agent, "Are you there?")  # the next turn works

    assert said(events) == "Here I am again." and events[-1].stop == "end"
    assert script(agent).user_texts == ["Heat the plate.", "Are you there?"]


async def test_a_failure_after_tools_ran_says_that_their_results_stand(open_lab: Lab) -> None:
    agent = await agent_for(open_lab, [heat(37), ModelReply("error", detail="The connection was lost.")])

    events = await turn(agent)

    (notice,) = of(events, Notice)
    assert "The connection was lost." in notice.text and "1 tool call" in notice.text
    assert heater(open_lab).target == 37 and events[-1].stop == "error"


async def test_a_model_that_ends_without_a_word_is_reported(lab: Lab) -> None:
    agent = await agent_for(lab, [ModelReply("end")])

    events = await turn(agent)

    (notice,) = of(events, Notice)
    assert notice.level == "info" and "without" in notice.text
    assert events[-1].stop == "end"


# -- rule 8: what was asked is on the record ---------------------------------------------------------


async def test_user_messages_are_recorded_bounded_and_model_text_is_not(open_lab: Lab) -> None:
    agent = await agent_for(open_lab, [heat(37), "SECRET-MODEL-TEXT", "more"], session_id="bench-3")

    await turn(agent, "Heat the plate to 37 degrees.")
    await turn(agent, "x" * 5000)

    records = open_lab.audit.recent(200)
    messages = [r for r in records if r["event"] == "chat.message"]
    assert [(r["session"], r["actor"], r["role"]) for r in messages] == [
        ("bench-3", "model:scripted", "user")
    ] * 2
    assert messages[0]["text"] == "Heat the plate to 37 degrees." and "chars" not in messages[0]
    assert messages[1]["text"] == "x" * 2000 and messages[1]["chars"] == 5000
    # What was asked stands next to what was done ...
    events = [r["event"] for r in records]
    assert events.index("chat.message") < events.index("command.requested")
    # ... and nothing the model said is in the log.
    assert "SECRET-MODEL-TEXT" not in json.dumps(records)


async def test_recording_messages_can_be_switched_off(lab: Lab) -> None:
    agent = await agent_for(lab, ["ok"], record_messages=False)

    await turn(agent, "This stays between us.")

    assert not [r for r in lab.audit.recent(200) if r["event"].startswith("chat.")]


# -- rule 9: one turn at a time ----------------------------------------------------------------------


async def test_a_second_turn_while_one_is_running_is_refused(lab: Lab) -> None:
    backend = StalledBackend(["First answer.", "Third answer."])
    agent = await agent_for(lab, backend=backend)
    waiting = agent.ask("made before the first turn began")  # not started yet: holds nothing
    first = asyncio.ensure_future(turn(agent, "one"))
    await backend.streaming.wait()

    assert agent.busy
    with pytest.raises(AgentBusyError, match="one turn at a time") as refused:
        agent.ask("two")
    assert isinstance(refused.value, LabmuxError)
    with pytest.raises(AgentBusyError):
        await anext(waiting)
    assert backend.user_texts == ["one"]  # neither of them reached the model

    backend.stall = False
    backend.release.set()
    assert said(await first) == "Dispensing nowFirst answer."
    assert said(await turn(agent, "three")) == "Third answer."


# -- rule 10: approval is a human's ------------------------------------------------------------------


async def test_an_action_that_needs_approval_runs_when_the_human_says_yes(
    lab: Lab, approver: Approver
) -> None:
    agent = await agent_for(lab, [mix(300), "Mixing at 300 rpm."], approver=approver)

    events = await turn(agent, "Mix the plate at 300 rpm.")

    (request,) = approver.requests
    assert request.actor == "model:scripted" and "start_mixing" in request.render()
    assert heater(lab).speed == 300
    finished = of(events, ToolFinished)[0]
    assert not finished.is_error and finished.data["status"] == "succeeded"
    granted = next(r for r in lab.audit.recent(50) if r["event"] == "approval.granted")
    assert (granted["approver"], granted["channel"]) == ("pat", "test")  # the human, not the agent


async def test_a_denial_is_final_for_the_reply_and_reaches_the_model(lab: Lab) -> None:
    human = Approver(False, "the bench is in use")
    agent = await agent_for(lab, [[mix(300), heat(40)], "It was declined."], approver=human)

    await turn(agent, "Mix, then heat.")

    assert len(human.requests) == 1 and heater(lab).calls == []
    denied, skipped = script(agent).outcomes
    assert denied.is_error and told(denied)["status"] == "denied"
    assert told(denied)["error"]["code"] == "approval_denied"
    assert skipped.is_error and told(skipped)["error"]["code"] == "skipped"


async def test_nobody_answering_in_time_is_a_no() -> None:
    lab = make_lab(SafetyPolicy(approval_timeout_s=0.05))
    async with lab:
        human = WaitingApprover()  # the dialog is on the screen and nobody clicks
        agent = await agent_for(lab, [mix(300), "Nobody approved it."], approver=human)

        await turn(agent)

        outcome = script(agent).outcomes[0]
        assert outcome.is_error and told(outcome)["error"]["code"] == "approval_timeout"
        assert len(human.requests) == 1 and heater(lab).calls == []


async def test_a_channel_that_cannot_reach_its_person_is_a_no(lab: Lab) -> None:
    unable = Approver(None)  # the front end could not put the question to anybody
    agent = await agent_for(lab, [mix(300), "Nobody could be asked."], approver=unable)

    await turn(agent)

    outcome = script(agent).outcomes[0]
    assert outcome.is_error and told(outcome)["error"]["code"] == "approval_unavailable"
    assert len(unable.requests) == 1 and heater(lab).calls == []


async def test_the_trust_in_the_approval_channel_is_handed_to_the_lab_as_given(lab: Lab) -> None:
    destroy = call("execute_command", device_id="hs_1", command="self_destruct", params={"confirm": True})
    relayed = Approver(True)  # a dialog that some other program shows: labmux cannot know who clicks
    agent = await agent_for(lab, [destroy, "That needs the operator."], approver=relayed)

    await turn(agent)

    # Not said to be labmux's own prompt, so not taken for one: a request of this risk is not put
    # to such a channel at all.
    refused = script(agent).outcomes[0]
    assert agent.approver_trust == "client"
    assert refused.is_error and told(refused)["error"]["code"] == "approval_unavailable"
    assert relayed.requests == [] and heater(lab).calls == []

    own = Approver(True)  # labmux's own prompt, answered by a person it knows
    agent = await agent_for(lab, [destroy, "Done."], approver=own, approver_trust="operator")

    await turn(agent)

    assert len(own.requests) == 1 and ("self_destruct", {"confirm": True}) in heater(lab).calls
    with pytest.raises(ConfigurationError, match="approver_trust"):
        Agent(Toolset(lab), ScriptedBackend(), approver=own, approver_trust="admin")  # type: ignore[arg-type]


async def test_the_agent_cannot_approve_or_reset_anything(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    resolved: list[Any] = []
    monkeypatch.setattr(lab.approvals, "resolve", lambda *a, **k: resolved.append((a, k)))
    monkeypatch.setattr(lab, "reset_emergency_stop", lambda **k: resolved.append(k))
    steps = [
        mix(300),  # needs approval; there is no approver and no console
        ToolCall("c2", "approve_request", {"approval_id": "any"}),
        ToolCall("c3", "reset_emergency_stop", {"operator": "model"}),
        "I cannot approve my own requests.",
    ]
    agent = await agent_for(lab, steps)

    await turn(agent)

    errors = [told(outcome)["error"]["code"] for outcome in script(agent).outcomes]
    assert errors == ["approval_unavailable", "error", "error"]
    assert resolved == [] and heater(lab).calls == []
    # The agent holds the front end's channel to a person, to hand it on, and how far that channel
    # is trusted.  Nothing else on it has to do with deciding a request.
    assert agent.approver is None and agent.approver_trust == "client"
    for name in {*vars(Agent), *vars(agent)} - {"approver", "approver_trust"}:
        assert not any(word in name.lower() for word in ("approve", "resolve", "reset", "confirm")), name


# -- the scripted backend, and the check every backend can be run through ------------------------------


async def test_the_scripted_backend_keeps_the_contract_every_backend_must_keep() -> None:
    report = await check_backend_contract(
        lambda: ScriptedBackend([call("get_lab_status"), "All quiet."]),
        make_failing=lambda: ScriptedBackend([ModelReply("error", detail="The provider is down."), "ok"]),
    )

    assert report.ok, report.summary()
    assert report.backend == "scripted" and len(report.checked) > 20
    assert "keeps the contract" in report.summary()
    report.raise_if_failed()


async def test_the_contract_check_notices_a_backend_that_does_not_keep_it() -> None:
    # Works before start(), hands out calls it does not hold, takes any outcome ...
    rogue = ModelReply("tool_calls", [ToolCall("x1", "get_lab_status", {})])
    report = await check_backend_contract(lambda: LooseBackend([rogue] * 3))

    assert not report.ok and "does NOT keep the contract" in report.summary()
    assert "generate() before start() raises" in report.problems
    assert "pending_tool_calls() lists the calls of the reply" in report.problems
    assert "a missing outcome raises" in report.problems
    with pytest.raises(AssertionError, match="does NOT keep"):
        report.raise_if_failed()

    # ... or does not even begin with a tool call, as the check needs it to.
    report = await check_backend_contract(lambda: ScriptedBackend(["Hello."]))
    assert not report.ok and any("stopped with 'end'" in problem for problem in report.problems)

    # A provider failure must come back as a reply.
    report = await check_backend_contract(
        lambda: ScriptedBackend([call("get_lab_status"), "All quiet."]),
        make_failing=lambda: LooseBackend([RuntimeError("connection refused")]),
    )
    assert any("returned, not raised" in problem for problem in report.problems)


async def test_a_script_is_played_back_step_by_step() -> None:
    def decide(outcomes: list[ToolOutcome]) -> str:
        return "It failed." if outcomes[0].is_error else f"It said {outcomes[0].text}."

    backend = ScriptedBackend(
        [
            ModelReply("tool_calls", [call("list_devices")], text="Let me look."),
            [call("read_properties", device_id="hs_1"), ToolCall("mine", "get_lab_status", {})],
            decide,
        ],
        model="demo-model",
    )
    await backend.start(system="You are scripted.", tools=[])
    backend.add_user_text("What is there?")

    first = await backend.generate()
    assert (first.stop, first.text, first.model) == ("tool_calls", "Let me look.", "demo-model")
    assert [asked.id for asked in first.tool_calls] == ["call_1"]  # numbered by the backend
    backend.add_tool_results([ToolOutcome("call_1", "{}")])
    second = await backend.generate()
    assert [asked.id for asked in second.tool_calls] == ["call_2", "mine"]  # an id that was given is kept
    backend.add_tool_results([ToolOutcome("mine", '"idle"'), ToolOutcome("call_2", "{}", is_error=True)])
    third = await backend.generate()

    assert (third.stop, third.text) == ("end", "It failed.")  # the callable saw the outcomes, in call order
    assert backend.remaining == 0 and backend.user_texts == ["What is there?"]
    assert [kind for kind, _ in backend.transcript] == [
        "user",
        "assistant",
        "tool_results",
        "assistant",
        "tool_results",
        "assistant",
    ]
    backend.add_user_text("And now?")
    spent = await backend.generate()
    assert spent.stop == "error" and "no more steps" in spent.detail  # a script that ran out says so
    assert [kind for kind, _ in backend.transcript][-1] == "user"  # ... and the question stays open


async def test_a_scripted_reply_that_fails_leaves_no_trace() -> None:
    class Shown:
        def __init__(self) -> None:
            self.seen: list[str] = []

        def text(self, delta: str) -> None:
            self.seen.append(delta)

        def thinking(self, delta: str) -> None:
            self.seen.append(f"({delta})")

        def discard(self, reason: str) -> None:
            self.seen.append(f"<discard {reason}>")

    backend = ScriptedBackend([ModelReply("refusal", text="I would rather", detail="Declined."), "Fine."])
    await backend.start(system="", tools=[])
    backend.add_user_text("Do it.")
    before, sink = list(backend.transcript), Shown()

    refused = await backend.generate(sink)

    assert (refused.stop, refused.detail, refused.text, refused.tool_calls) == (
        "refusal",
        "Declined.",
        "",
        [],
    )
    assert backend.transcript == before and backend.pending_tool_calls() == []
    assert sink.seen == ["I ", "would ", "rather", "<discard refusal>"]  # what was shown is taken back
    assert (await backend.generate(sink)).text == "Fine."  # the same request, made again


async def test_mistakes_in_a_script_or_in_its_use_are_errors() -> None:
    for bad in (
        [42],
        [[]],
        [["not a call"]],
        [ModelReply("tool_calls", [])],
        [ModelReply("end", [call("list_devices")])],
        [ModelReply("something_new")],  # type: ignore[arg-type]
    ):
        with pytest.raises(BackendUsageError) as refused:
            ScriptedBackend(bad)  # type: ignore[arg-type]
        assert refused.value.hint

    backend = ScriptedBackend([call("list_devices"), "ok"])
    with pytest.raises(BackendUsageError, match="not been started"):
        backend.add_user_text("too early")
    await backend.start(system="", tools=[])
    with pytest.raises(BackendUsageError, match="twice"):
        await backend.start(system="", tools=[])
    with pytest.raises(BackendUsageError, match="nothing new"):
        await backend.generate()
    with pytest.raises(BackendUsageError, match="empty"):
        backend.add_user_text("  ")
    backend.add_user_text("go")
    await backend.generate()
    with pytest.raises(BackendUsageError, match="waiting"):
        backend.add_user_text("one more thing")
    with pytest.raises(BackendUsageError, match="call_1"):
        backend.add_tool_results([])
    with pytest.raises(BackendUsageError, match="nobody"):
        backend.add_tool_results([ToolOutcome("call_1", "{}"), ToolOutcome("nobody", "{}")])
    assert [asked.id for asked in backend.pending_tool_calls()] == ["call_1"]  # nothing changed


# -- the lab changing under the agent ----------------------------------------------------------------


async def test_an_emergency_stop_by_the_operator_in_the_middle_of_a_turn(open_lab: Lab) -> None:
    hs = heater(open_lab)
    reply = [PROGRAM, heat(60), call("get_lab_status")]
    agent = await agent_for(open_lab, [reply, "The lab was stopped; I did not heat."])

    async def operator() -> None:
        await until(lambda: hs.speed == 500.0)
        agent.note("Operator event: the emergency stop was engaged.")
        await open_lab.emergency_stop("smoke", ctx=CallContext(actor="operator:pat", source="console"))

    events, _ = await asyncio.gather(turn(agent, "Run the program, then heat to 60."), operator())

    assert open_lab.estop.engaged and hs.speed == 0.0 and hs.target is None
    assert [name for name, _ in hs.calls] == ["run_program"]  # nothing acted after the stop
    cancelled, refused, skipped = script(agent).outcomes
    assert (
        told(cancelled)["status"] == "cancelled" and "emergency stop" in told(cancelled)["error"]["message"]
    )
    assert refused.is_error and told(refused)["error"]["code"] == "emergency_stop_active"
    assert skipped.is_error and told(skipped)["error"]["code"] == "skipped"
    assert script(agent).notes == ["Operator event: the emergency stop was engaged."]
    assert said(events) == "The lab was stopped; I did not heat."
    assert events[-1] == TurnFinished(stop="end", usage={}, model="scripted")


async def test_notes_made_before_the_conversation_starts_are_kept(lab: Lab) -> None:
    backend = ScriptedBackend(["ok"])
    agent = Agent(Toolset(lab), backend)
    agent.note("Operator event: the fume hood is off.")
    await agent.start()
    agent.note("Operator event: the fume hood is back on.")

    assert backend.notes == [
        "Operator event: the fume hood is off.",
        "Operator event: the fume hood is back on.",
    ]


async def test_a_result_too_large_to_show_reaches_the_model_as_a_preview(tmp_path: Path) -> None:
    lab = make_lab(SafetyPolicy(confirm_at=None), state_dir=tmp_path)
    centrifuge = ToyCentrifuge("cf_1")
    lab.add_device(centrifuge)
    async with lab:
        centrifuge.reply = [round(n * 0.001, 3) for n in range(20_000)]  # a spectrum
        toolset = Toolset(lab, max_result_chars=500)
        pulse = call("execute_command", device_id="cf_1", command="pulse")
        agent = await agent_for(lab, [pulse, "The spectrum was saved."], toolset=toolset)

        events = await turn(agent)

        (outcome,) = script(agent).outcomes
        assert not outcome.is_error and len(outcome.text) < 2500
        shown = told(outcome)["result"]
        assert shown["too_large_to_show"] is True and shown["size_chars"] > 100_000
        assert json.loads(Path(shown["saved_to"]).read_text())["reply"] == centrifuge.reply
        finished = of(events, ToolFinished)[0]
        assert finished.data == told(outcome)  # the consumer sees what the model sees
        assert events[-1].stop == "end"


# -- found in review: each of these failed before the fix it guards -----------------------------------


async def test_actions_after_a_call_that_waits_for_approval_are_not_run_in_its_place(lab: Lab) -> None:
    """ "Mix, then heat": heating must not start while the mixing waits for the operator console."""
    lab.approvals.attach_channel("console")  # the operator decides; the conversation has no approver
    waits = call(
        "execute_command", device_id="hs_1", command="start_mixing", params={"speed_rpm": 300}, wait_s=0.05
    )
    reply = [
        waits,  # MODERATE: needs a human, who has not answered when the call returns
        heat(60),  # LOW: would run at once, before the mixing it was meant to follow
        call("read_properties", device_id="hs_1"),  # a read still runs
        call("execute_command", device_id="hs_1", command="stop_heating"),  # and so does a stop
    ]
    agent = await agent_for(lab, [reply, "The mixing waits for approval."])

    events = await turn(agent, "Mix the plate, then heat it to 60.")

    first, held, read, stop = script(agent).outcomes
    assert not first.is_error and told(first)["status"] == "pending_approval"
    assert held.is_error and told(held)["error"]["code"] == "skipped"
    assert (
        "has not finished" in told(held)["error"]["message"]
        and told(first)["job_id"] in told(held)["error"]["message"]
    )
    assert "get_job" in told(held)["error"]["hint"]
    assert not read.is_error and not stop.is_error
    assert [e.call_id for e in of(events, ToolStarted)] == ["call_1", "call_3", "call_4"]
    (pending,) = lab.approvals.pending()
    lab.approvals.resolve(pending.id, approved=True, approver="kim")
    await until(lambda: "start_mixing" in [name for name, _ in heater(lab).calls])
    assert [name for name, _ in heater(lab).calls] == ["stop_heating", "start_mixing"]  # never heated


async def test_actions_after_a_call_that_is_still_running_are_not_run_alongside_it(open_lab: Lab) -> None:
    slow = call(
        "execute_command", device_id="hs_1", command="run_program", params={"steps": 100}, wait_s=0.05
    )
    balance(open_lab).mass = 5.0
    agent = await agent_for(open_lab, [[slow, TARE, call("get_lab_status")], "Still running."])

    await turn(agent)

    first, tare, status = script(agent).outcomes
    assert told(first)["finished"] is False
    assert told(tare)["error"]["code"] == "skipped" and "has not finished" in told(tare)["error"]["message"]
    assert not status.is_error
    assert balance(open_lab).mass == 5.0  # not tared
    await open_lab.cancel(told(first)["job_id"])


class Dispenser(SimDevice):
    """A dispenser whose own command has a parameter called ``dry_run`` (as a YAML driver may)."""

    driver = "review.dispenser"

    def sim_init(self) -> None:
        self.dispensed: list[float] = []

    @command(risk=Risk.LOW)
    async def dispense(self, volume_ul: float, dry_run: bool = False) -> None:
        """Dispense; the vendor's ``dry_run`` only skips the bubble check - liquid still moves."""
        self.dispensed.append(volume_ul)


async def test_a_device_parameter_called_dry_run_does_not_make_an_action_a_dry_run() -> None:
    lab = Lab("review lab", policy=SafetyPolicy(confirm_at=None))
    dispenser = Dispenser("disp_1")
    lab.add_device(dispenser)
    async with lab:
        calls = [call("disp_1__dispense", volume_ul=volume, dry_run=True) for volume in (10, 11, 12)]
        toolset = Toolset(lab, expanded=True)
        agent = await agent_for(
            lab, [calls, "ok"], toolset=toolset, limits=AgentLimits(max_actions_per_turn=1)
        )

        events = await turn(agent)

        assert dispenser.dispensed == [10.0]
        assert [told(o).get("error", {}).get("code") for o in script(agent).outcomes] == [
            None,
            "limit_reached",
            "limit_reached",
        ]
        assert isinstance(events[-1], TurnFinished) and events[-1].stop == "limit"


class GatedToolset(Toolset):
    """``execute_command`` waits for ``release`` and then reports an instrument that did not stop."""

    UNSAFE: ClassVar[dict[str, Any]] = {
        "error": {
            "code": "cancelled",
            "message": "cancelled by the operator; hs_1 DID NOT CONFIRM A SAFE STATE",
            "details": {"device_stop": {"device_id": "hs_1", "outcome": "timeout"}},
        }
    }

    def __init__(self, lab: Lab) -> None:
        super().__init__(lab)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def call(
        self, name: str, arguments: Mapping[str, Any] | None = None, ctx: CallContext | None = None
    ) -> ToolResult:
        if name == "execute_command":
            self.entered.set()
            await self.release.wait()
            return ToolResult(json.loads(json.dumps(self.UNSAFE)), is_error=True)
        return await super().call(name, arguments, ctx)


async def test_closing_the_agent_during_a_call_keeps_what_the_lab_says_about_an_unsafe_instrument(
    open_lab: Lab,
) -> None:
    toolset = GatedToolset(open_lab)
    agent = await agent_for(open_lab, [heat(40), "unused"], toolset=toolset)
    seen: list[AgentEvent] = []

    async def consume() -> None:
        with contextlib.suppress(LabmuxError):
            async for event in agent.ask("Heat to 40."):
                seen.append(event)

    consumer = asyncio.create_task(consume())
    await toolset.entered.wait()
    closing = asyncio.create_task(agent.close())  # the window is closed while the call runs
    await asyncio.sleep(0.01)
    toolset.release.set()
    await consumer
    await closing

    assert [event.type for event in seen] == ["tool_started", "tool_finished"]
    alerts = [n for n in agent.take_notices() if n.level == "error"]
    assert len(alerts) == 1 and "hs_1 DID NOT CONFIRM A SAFE STATE" in alerts[0].text


class SlowStopToolset(Toolset):
    """``emergency_stop`` ends only when the next ``read_properties`` arrives, and not cleanly."""

    def __init__(self, lab: Lab) -> None:
        super().__init__(lab)
        self.release = asyncio.Event()
        self.cancelled = False

    async def call(
        self, name: str, arguments: Mapping[str, Any] | None = None, ctx: CallContext | None = None
    ) -> ToolResult:
        if name == "emergency_stop":
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
            return ToolResult({"summary": "NOT ALL DEVICES CONFIRMED A SAFE STATE"}, is_error=True)
        if name == "read_properties":
            self.release.set()
            await asyncio.sleep(0.02)
        return await super().call(name, arguments, ctx)


async def test_a_stop_of_an_interrupted_turn_that_ends_badly_is_announced_in_the_turn_in_progress(
    open_lab: Lab,
) -> None:
    toolset = SlowStopToolset(open_lab)
    steps = [call("emergency_stop"), call("read_properties", device_id="hs_1"), "All quiet.", "unused"]
    agent = await agent_for(open_lab, steps, toolset=toolset)
    async with contextlib.aclosing(agent.ask("Stop everything!")) as first:
        async for event in first:
            if isinstance(event, ToolStarted):
                break  # the person leaves while the stop is under way
    agent.take_notices()

    events = await turn(agent, "Is it safe now?")

    (alert,) = [e for e in of(events, Notice) if e.level == "error"]
    assert "NOT ALL DEVICES CONFIRMED A SAFE STATE" in alert.text and "emergency_stop (call_1)" in alert.text
    assert events.index(alert) < [e.type for e in events].index("text_delta")  # before "All quiet."
    assert events[-1].type == "turn_finished" and agent.take_notices() == []


@pytest.mark.parametrize(
    "reply",
    [
        ModelReply("end", text="hi", usage=None),  # type: ignore[arg-type]
        ModelReply("end", text=None),  # type: ignore[arg-type]
        ModelReply("refusal", detail=None),  # type: ignore[arg-type]
        ModelReply("tool_calls", None),  # type: ignore[arg-type]
        ModelReply("end", text="hi", model=None),  # type: ignore[arg-type]
    ],
    ids=["usage", "text", "detail", "tool_calls", "model"],
)
async def test_a_reply_with_fields_of_the_wrong_type_ends_the_turn_like_any_backend_problem(
    lab: Lab, reply: ModelReply
) -> None:
    agent = await agent_for(lab, backend=LooseBackend([reply, ModelReply("end", text="next")]))

    events = await turn(agent)

    (notice,) = of(events, Notice)
    assert notice.level == "error" and "wrong type" in notice.text
    assert events[-1] == TurnFinished(stop="error", usage={}, model="loose")
    assert (await turn(agent, "again"))[-1].type == "turn_finished"


async def test_what_a_failing_backend_raised_is_shown_and_logged_without_credentials(
    lab: Lab, caplog: pytest.LogCaptureFixture
) -> None:
    leak = RuntimeError(
        "POST https://llm.example/v1/generate?key=AIzaFAKE123&alt=sse failed; "
        "Authorization: Bearer sk-ant-api03-FAKEFAKE"
    )
    agent = await agent_for(lab, backend=LooseBackend([leak]))

    events = await turn(agent)

    (notice,) = of(events, Notice)
    for text in (notice.text, caplog.text):
        assert "AIzaFAKE123" not in text and "FAKEFAKE" not in text
    assert "key=***" in notice.text and "RuntimeError" in notice.text and "llm.example" in caplog.text


async def test_scripted_call_ids_never_repeat_an_id_the_script_gave_itself(open_lab: Lab) -> None:
    given = ToolCall("call_2", "read_properties", {"device_id": "hs_1"})
    agent = await agent_for(open_lab, [given, [call("list_devices"), call("get_lab_status")], "ok"])

    events = await turn(agent)

    assert [e.call_id for e in of(events, ToolStarted)] == ["call_2", "call_3", "call_4"]
    assert not any(e.is_error for e in of(events, ToolFinished))


class ClosingBackend(ScriptedBackend):
    """Counts how often it was closed."""

    def __init__(self, steps: Sequence[Any]) -> None:
        super().__init__(steps)
        self.closed = 0

    async def close(self) -> None:
        self.closed += 1


async def test_a_close_that_the_caller_gives_up_on_still_carries_the_stops_through(open_lab: Lab) -> None:
    toolset = SlowStopToolset(open_lab)
    backend = ClosingBackend([call("emergency_stop"), "unused"])
    agent = await agent_for(open_lab, toolset=toolset, backend=backend)
    async with contextlib.aclosing(agent.ask("Stop everything!")) as events:
        async for event in events:
            if isinstance(event, ToolStarted):
                break
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(0.02):  # a front end shutting down gives close() little time
            await agent.close()

    assert not toolset.cancelled  # the stop goes on
    toolset.release.set()
    await agent.close()  # waits for the first close to be done

    assert backend.closed == 1
    alerts = [notice for notice in agent.take_notices() if notice.level == "error"]
    assert len(alerts) == 1 and "NOT ALL DEVICES CONFIRMED A SAFE STATE" in alerts[0].text


async def test_an_interrupted_turn_lists_only_the_jobs_of_its_own_conversation(open_lab: Lab) -> None:
    slow = call(
        "execute_command", device_id="hs_1", command="run_program", params={"steps": 100}, wait_s=0.05
    )
    neighbour = await agent_for(open_lab, [slow, "Started."])  # another conversation, the same model
    await turn(neighbour, "Run the program.")
    agent = await agent_for(open_lab, [[call("read_properties", device_id="scale_1"), slow], "unused"])
    async with contextlib.aclosing(agent.ask("Read the balance.")) as events:
        async for event in events:
            if isinstance(event, ToolStarted):
                break
    (theirs,) = open_lab.jobs.active()

    (notice,) = agent.take_notices()

    assert agent.actor == neighbour.actor and theirs.id not in notice.text
    assert "Still active" not in notice.text
    await open_lab.cancel(theirs.id)


async def test_a_model_that_only_asks_for_stops_still_hands_back_control_at_the_limit(open_lab: Lab) -> None:
    stop = call("stop_device", device_id="hs_1", reason="again")
    steps = [[stop, stop], [stop, stop, stop], *[stop] * 30, "unused"]
    agent = await agent_for(open_lab, steps, limits=AgentLimits(max_tool_calls_per_turn=3))

    events = await turn(agent)

    # Reply 1: two stops (2 of 3).  Reply 2: the third, then two past the limit - a stop is never
    # refused.  Then the turn ends: the model is not asked again, the person has the floor.
    assert [e.name for e in of(events, ToolStarted)] == ["stop_device"] * 5
    assert not any(outcome.is_error for outcome in script(agent).outcomes)
    (notice,) = of(events, Notice)
    assert "limit of 3 tool calls" in notice.text
    assert events[-1] == TurnFinished(stop="limit", usage={}, model="scripted")
    assert script(agent).remaining == 31


# -- refusals about the lab or the session as a whole end the turn ----------------------------------


async def test_a_session_the_lab_no_longer_listens_to_hands_back_control() -> None:
    lab = make_lab(SafetyPolicy(confirm_at=None, max_refusals_per_minute=2))
    async with lab:
        nowhere = [call("execute_command", device_id=f"no_such_{n}", command="tare") for n in range(3)]
        stop = call("stop_device", device_id="hs_1")
        agent = await agent_for(lab, [*nowhere[:2], [nowhere[2], heat(40), stop], "unused"])

        events = await turn(agent)

        errors = [told(outcome).get("error", {}) for outcome in script(agent).outcomes]
        assert [error.get("code") for error in errors] == [
            "unknown_device",
            "unknown_device",
            "rate_limited",
            "limit_reached",
            None,
        ]
        assert errors[2]["details"]["scope"] == "refusals"  # passed on as the lab said it
        assert "does not look at this conversation's requests" in errors[3]["message"]
        assert "set_target_temperature" not in str(heater(lab).calls)  # not run
        (notice,) = of(events, Notice)
        assert notice.level == "warning" and "because too many were refused" in notice.text
        assert events[-1].stop == "limit" and script(agent).remaining == 1


class ClosingToolset(Toolset):
    """A toolset whose lab is closing: every call but a stop is refused as the lab refuses it then."""

    async def call(
        self, name: str, arguments: Mapping[str, Any] | None = None, ctx: CallContext | None = None
    ) -> ToolResult:
        if name in ("emergency_stop", "stop_device"):
            return await super().call(name, arguments, ctx)
        error = {
            "code": "shutting_down",
            "message": "the lab is closing and takes no new requests",
            "retryable": False,
            "hint": "Stops still work.",
        }
        return ToolResult({"error": error}, is_error=True)


async def test_a_lab_that_is_shutting_down_ends_the_turn_and_a_stop_still_runs(open_lab: Lab) -> None:
    stop = call("stop_device", device_id="hs_1")
    steps = [[call("list_devices"), stop], "unused"]
    agent = await agent_for(open_lab, steps, toolset=ClosingToolset(open_lab))

    events = await turn(agent)

    first, second = (told(outcome) for outcome in script(agent).outcomes)
    assert first["error"]["code"] == "shutting_down"
    assert second.get("outcome") == "stopped"  # a stop is never withheld
    (notice,) = of(events, Notice)
    assert "the lab is shutting down" in notice.text
    assert events[-1].stop == "limit" and script(agent).remaining == 1
