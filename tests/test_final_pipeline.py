"""The final fix round of the safety pipeline: what a configuration, a plugin or a requester could make it skip.

Each test names the entry of the fix list it belongs to (P1 ... P18, PB1 ... PB13,
H2, H3, H7) and attacks the fix from more than one side where the entry is about
something the pipeline could be made to skip.
"""

from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from conftest import Approver, make_lab
from labmux import CallContext, Job, JobState, Lab, Maturity, SafetyPolicy
from labmux.audit import AuditLog
from labmux.errors import (
    DeviceNotConnectedError,
    OutcomeUnknownError,
    ProtocolValidationError,
    SafetyViolationError,
)
from labmux.model import DeviceState
from labmux.safety.policy import StandingApproval
from labmux.safety.rules import CommandRequest, Decision, SafetyRule, driver_maturity
from labmux.tools import Toolset
from toys import ToyHeaterShaker, ToyScale

pytestmark = pytest.mark.anyio

MIX = {"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 300}}


def _ctx(approver: Approver, session: str = "s1") -> CallContext:
    # A labmux-owned prompt answered by a person at the bench (it may approve high risk).
    return CallContext(
        actor="model:x", source="test", session_id=session, approver=approver, approver_trust="operator"
    )


def _mixes(hs: ToyHeaterShaker) -> int:
    return sum(1 for name, _ in hs.calls if name == "start_mixing")


async def _done(outcome: Job | dict[str, Any]) -> Job:
    assert isinstance(outcome, Job)
    await outcome.wait(10)
    return outcome


def _held_waits(lab: Lab) -> asyncio.Event:
    """The wait steps of protocols in ``lab`` last until the returned event is set.

    What a test does "while the plan waits" then happens while it waits, however slow the
    machine: a clock would let the wait end first.
    """
    go = asyncio.Event()

    async def sleep(seconds: float) -> None:
        await go.wait()

    lab.sleep = sleep  # type: ignore[method-assign]
    return go


async def _until(condition: Any, timeout_s: float = 10.0) -> None:
    async with asyncio.timeout(timeout_s):
        while not condition():
            await asyncio.sleep(0.005)


# ---------------------------------------------------------------------------
# P2 - the repeat check is not skipped for the steps of a protocol


@pytest.mark.parametrize(
    "policy",
    [
        SafetyPolicy(confirm_at="high"),  # the command needs nobody's approval ...
        SafetyPolicy(  # ... or a standing approval covers it
            allow=[StandingApproval(device="hs_1", command="start_mixing", max_risk="moderate")]
        ),
    ],
    ids=["below-threshold", "standing-approval"],
)
@pytest.mark.parametrize(
    "wrapping",
    [[MIX], [MIX, {"wait_s": 0}], [{"wait_s": 0}, MIX], [{"read": {"device": "scale_1"}}, MIX]],
    ids=["alone", "then-wait", "after-wait", "after-reading"],
)
async def test_a_command_that_just_ran_wrapped_in_a_protocol_goes_to_a_person(
    policy: SafetyPolicy, wrapping: list[dict[str, Any]]
) -> None:
    lab = make_lab(policy)
    hs = lab.device("hs_1")
    assert isinstance(hs, ToyHeaterShaker)
    approver = Approver(False)
    async with lab:
        single = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=_ctx(approver))
        assert single.state is JobState.SUCCEEDED and approver.requests == []
        wrapped = await _done(await lab.run_protocol(wrapping, name="again", ctx=_ctx(approver)))
        assert wrapped.state is JobState.DENIED, wrapped.snapshot()
        assert len(approver.requests) == 1
        (item,) = [i for i in approver.requests[0].items if i.reasons]
        assert item.command == "start_mixing"
        assert any(single.id in reason and "acts a second time" in reason for reason in item.reasons)
        assert _mixes(hs) == 1


async def test_a_protocol_step_that_just_ran_is_a_repeat_for_the_next_protocol() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    approver = Approver(True)
    async with lab:
        first = await _done(await lab.run_protocol([MIX], name="first", ctx=_ctx(approver)))
        assert first.state is JobState.SUCCEEDED and approver.requests == []
        second = await _done(await lab.run_protocol([MIX, {"wait_s": 0}], name="second", ctx=_ctx(approver)))
        assert second.state is JobState.SUCCEEDED
        assert len(approver.requests) == 1
        assert any(first.id in r for i in approver.requests[0].items for r in i.reasons)
        # The plan is shown with the step flagged, dry run included.
        plan = await lab.run_protocol([{"wait_s": 0}, MIX], name="third", ctx=_ctx(approver), dry_run=True)
        assert isinstance(plan, dict) and plan["needs_approval"] is True
        assert plan["steps"][1]["needs_approval"] is True


async def test_a_repeat_of_another_session_is_not_flagged_but_one_within_the_plan_is() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    hs = lab.device("hs_1")
    assert isinstance(hs, ToyHeaterShaker)
    approver = Approver(False)
    async with lab:
        await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=_ctx(approver, "other"))
        plan = await _done(await lab.run_protocol([MIX, {"wait_s": 0}], name="once", ctx=_ctx(approver)))
        assert plan.state is JobState.SUCCEEDED and approver.requests == []
        # The integrator's decision R4 (it replaced the earlier "an earlier step of the same plan
        # does not count"): a step that repeats an earlier acting step of the plan goes to a person.
        other = {**MIX, "params": {"speed_rpm": 450}}
        twice = await _done(
            await lab.run_protocol([other, {"wait_s": 0}, other], name="twice", ctx=_ctx(approver))
        )
        assert twice.state is JobState.DENIED, twice.snapshot()
        assert len(approver.requests) == 1
        assert _mixes(hs) == 2


async def test_a_repeat_that_ran_while_the_plan_waited_ends_the_plan_at_that_step() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    hs = lab.device("hs_1")
    assert isinstance(hs, ToyHeaterShaker)
    approver = Approver(True)
    go = _held_waits(lab)
    async with lab:
        plan = await lab.run_protocol([{"wait_s": 0.3}, MIX], name="later", ctx=_ctx(approver))
        assert isinstance(plan, Job)
        await _until(lambda: plan.steps[0]["status"] == "running")
        single = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=_ctx(approver))
        assert single.state is JobState.SUCCEEDED and approver.requests == []
        go.set()
        await plan.wait(10)
        # Refused like a step that needs an approval the plan does not have.
        assert plan.state is JobState.DENIED, plan.snapshot()
        assert plan.error is not None and plan.error["code"] == "approval_unavailable"
        assert single.id in plan.error["message"]
        assert [s["status"] for s in plan.steps] == ["succeeded", "failed"]
        assert _mixes(hs) == 1


# ---------------------------------------------------------------------------
# P10 - a person's "no" reaches a step of a protocol planned before it


@pytest.mark.parametrize("params", [{"speed_rpm": 300}, {"speed_rpm": 450}], ids=["same", "other-params"])
async def test_a_no_reaches_a_step_of_a_plan_approved_before_it(params: dict[str, Any]) -> None:
    lab = make_lab(SafetyPolicy(confirm_at="moderate"))
    hs = lab.device("hs_1")
    assert isinstance(hs, ToyHeaterShaker)
    yes, no = Approver(True), Approver(False)
    go = _held_waits(lab)
    async with lab:
        plan = await lab.run_protocol([{"wait_s": 0.3}, MIX], name="queued", ctx=_ctx(yes))
        assert isinstance(plan, Job)
        await plan.wait_decided(10)
        assert len(yes.requests) == 1
        # The same session asks for the command on its own; a person says no.
        single = await lab.execute("hs_1", "start_mixing", params, ctx=_ctx(no))
        assert single.state is JobState.DENIED and len(no.requests) == 1
        go.set()
        await plan.wait(10)
        assert plan.state is JobState.FAILED, plan.snapshot()
        assert plan.error is not None and "pat declined hs_1.start_mixing" in plan.error["message"]
        assert plan.error["code"] == "safety_violation" and plan.error["failed_step"] == 2
        assert _mixes(hs) == 0


async def test_a_no_to_a_single_command_reaches_a_queued_protocol_step() -> None:
    policy = SafetyPolicy(
        allow=[
            StandingApproval(
                device="hs_1", command="start_mixing", max_risk="moderate", params={"speed_rpm": {"max": 500}}
            )
        ]
    )
    lab = make_lab(policy)
    hs = lab.device("hs_1")
    assert isinstance(hs, ToyHeaterShaker)
    approver = Approver(False)
    go = _held_waits(lab)
    async with lab:
        plan = await lab.run_protocol([{"wait_s": 0.3}, MIX], name="queued", ctx=_ctx(approver))
        assert isinstance(plan, Job)
        await _until(lambda: plan.steps[0]["status"] == "running")
        # Above the standing approval's bound: put to a person, who declines.
        single = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 900}, ctx=_ctx(approver))
        assert single.state is JobState.DENIED and len(approver.requests) == 1
        go.set()
        await plan.wait(10)
        assert plan.state is JobState.FAILED and _mixes(hs) == 0
        events = [r["event"] for r in lab.audit.recent(500)]
        assert "command.started" not in events[events.index("approval.denied") :]


# ---------------------------------------------------------------------------
# P3 - the approval-validity window counts commands too


def _slow_lab(policy: SafetyPolicy) -> tuple[Lab, ToyHeaterShaker]:
    lab = Lab("slow", policy=policy)
    hs = lab.add_device(ToyHeaterShaker("hs_1", options={"step_s": 0.1}))
    assert isinstance(hs, ToyHeaterShaker)
    return lab, hs


PROGRAM_THEN_HIGH = [
    {"device": "hs_1", "command": "run_program", "params": {"steps": 4}},
    {"device": "hs_1", "command": "self_destruct"},
]


async def test_a_long_command_before_an_approved_step_makes_the_approval_stale() -> None:
    lab, hs = _slow_lab(SafetyPolicy(confirm_at="high", approval_valid_for_s=0.2))
    approver = Approver(True)
    async with lab:
        plan = await _done(await lab.run_protocol(PROGRAM_THEN_HIGH, name="slow", ctx=_ctx(approver)))
        assert len(approver.requests) == 1
        assert plan.state is JobState.DENIED, plan.snapshot()
        assert plan.error is not None and plan.error["code"] == "approval_unavailable"
        assert "the steps since the plan was approved took" in plan.error["message"]
        assert "Split the protocol" in plan.error["hint"]
        assert [s["status"] for s in plan.steps] == ["succeeded", "not_run"]
        assert not any(name == "self_destruct" for name, _ in hs.calls)


async def test_a_quick_command_before_an_approved_step_leaves_the_approval_valid() -> None:
    lab, hs = _slow_lab(SafetyPolicy(confirm_at="high", approval_valid_for_s=5))
    async with lab:
        plan_shown = await lab.run_protocol(PROGRAM_THEN_HIGH, name="dry", dry_run=True)
        assert isinstance(plan_shown, dict) and "count the waits only" in plan_shown["timing_note"]
        assert "Step(s) 2 need approval" in plan_shown["timing_note"]
        plan = await _done(await lab.run_protocol(PROGRAM_THEN_HIGH, name="quick", ctx=_ctx(Approver(True))))
        assert plan.state is JobState.SUCCEEDED, plan.snapshot()
        assert any(name == "self_destruct" for name, _ in hs.calls)


async def test_a_wait_too_long_for_the_approval_is_still_refused_up_front() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high", approval_valid_for_s=5))
    async with lab:
        with pytest.raises(ProtocolValidationError, match="valid for"):
            await lab.run_protocol(
                [{"wait_s": 8}, {"device": "hs_1", "command": "self_destruct"}],
                name="late",
                ctx=_ctx(Approver(True)),
            )


# ---------------------------------------------------------------------------
# P1 / H7 - whether a device is simulated is decided by how labmux built it


class _ClaimsSimulated(ToyScale):
    """A real driver whose maturity was turned into SIMULATED after its class statement."""

    driver = "toy.claims_simulated"


_ClaimsSimulated.maturity = Maturity.SIMULATED  # past the class statement's own check


async def test_a_driver_that_claims_to_be_simulated_is_supervised_like_an_experimental_one() -> None:
    lab = Lab("claims", policy=SafetyPolicy(confirm_at="high", confirm_simulated=False))
    device = lab.add_device(_ClaimsSimulated("scale_x", simulated=False))
    lab.time_scale = 100
    approver = Approver(False)
    async with lab:
        assert driver_maturity(device) is Maturity.EXPERIMENTAL
        assert lab.simulated is False and lab.time_scale == 1.0
        brief = lab.describe()["devices"][0]
        assert brief["maturity"] == "experimental" and brief["simulated"] is False
        job = await lab.execute("scale_x", "tare", ctx=_ctx(approver))
        assert job.state is JobState.DENIED and len(approver.requests) == 1
        (item,) = approver.requests[0].items
        assert item.maturity == "experimental" and item.simulated is False
        assert any("experimental" in r for r in item.reasons)
        assert "EXPERIMENTAL DRIVER" in Toolset(lab).instructions()


async def test_a_simulated_device_keeps_its_speed_up_and_a_real_one_takes_it_away() -> None:
    lab = Lab("sim", policy=SafetyPolicy())
    lab.add_device(ToyScale("scale_1", simulated=True))
    lab.time_scale = 50
    assert lab.simulated and lab.time_scale == 50
    lab.add_device(ToyScale("scale_2"))
    assert not lab.simulated and lab.time_scale == 1.0
    with pytest.raises(Exception, match="positive"):
        lab.time_scale = 0


# ---------------------------------------------------------------------------
# H2 - sessions and actors are kept apart


async def test_an_actor_named_like_a_session_is_not_that_session() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high", max_active_jobs_per_session=1))
    owner = CallContext(actor="model:a", session_id="A")
    impostor = CallContext(actor="A")  # no session; its actor string is the other's session id
    async with lab:
        plan = await lab.run_protocol([{"wait_s": 5}], name="mine", ctx=owner)
        assert isinstance(plan, Job)
        assert lab.history.owner(owner) != lab.history.owner(impostor)
        with pytest.raises(Exception, match="another session"):
            await lab.cancel(plan.id, ctx=impostor)
        # Nor does it share the session's budget: it has jobs of its own to start.
        other = await lab.run_protocol([{"wait_s": 5}], name="theirs", ctx=impostor)
        assert isinstance(other, Job) and not other.finished
        # ... nor its denial cool-down, in either direction.
        lab.history.decline(owner, [("hs_1", "start_mixing")], "kim")
        assert lab.history.declined(impostor, "hs_1", "start_mixing", 60) is None
        lab.history.decline(impostor, [("hs_1", "home")], "kim")
        assert lab.history.declined(owner, "hs_1", "home", 60) is None
        assert lab.history.declined(CallContext(actor="other", session_id="A"), "hs_1", "start_mixing", 60)
        await lab.cancel(plan.id, ctx=owner)
        await lab.cancel(other.id, ctx=impostor)
        assert plan.state is JobState.CANCELLED and other.state is JobState.CANCELLED


# ---------------------------------------------------------------------------
# H3 - a stop command withdraws what of its capability has not started yet


async def test_a_stop_command_withdraws_a_queued_command_of_its_capability() -> None:
    lab = Lab("h3", policy=SafetyPolicy(confirm_at="high", busy_wait_s=5))
    # Six seconds: the program still runs when the stop comes, however slow the machine.
    hs = lab.add_device(ToyHeaterShaker("hs_1", options={"step_s": 1.0}))
    assert isinstance(hs, ToyHeaterShaker)
    ctx = CallContext(actor="model:x", session_id="s1")
    async with lab:
        running = await lab.submit("hs_1", "run_program", {"steps": 6}, ctx=ctx)
        queued_mix = await lab.submit("hs_1", "start_mixing", {"speed_rpm": 200}, ctx=ctx)
        queued_heat = await lab.submit("hs_1", "set_target_temperature", {"temperature_c": 30}, ctx=ctx)
        await asyncio.sleep(0.05)
        assert queued_mix.state is JobState.QUEUED and queued_heat.state is JobState.QUEUED
        stop = await lab.execute("hs_1", "stop_mixing", ctx=ctx)
        assert stop.state is JobState.SUCCEEDED
        for job in (running, queued_mix):
            await job.wait(10)
            assert job.state is JobState.CANCELLED, job.snapshot()
            assert job.error is not None and job.error["code"] == "stopped"
        assert queued_mix.error is not None and "before it started" in queued_mix.error["message"]
        assert "stop_mixing" in queued_mix.error["message"]
        # Another capability on the device is left alone, and nothing of the mixer ran after the stop.
        await queued_heat.wait(10)
        assert queued_heat.state is JobState.SUCCEEDED
        assert not any(name == "start_mixing" for name, _ in hs.calls)


async def test_a_stop_command_leaves_a_job_waiting_for_a_person_alone() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="moderate"))
    gate = asyncio.Event()

    async def slow_person(request: Any) -> Any:
        await gate.wait()
        return await Approver(True)(request)

    ctx = CallContext(actor="model:x", session_id="s1", approver=slow_person, approver_trust="operator")
    async with lab:
        waiting = await lab.submit("hs_1", "start_mixing", {"speed_rpm": 200}, ctx=ctx)
        await _until(lambda: waiting.state is JobState.PENDING_APPROVAL)
        await lab.execute("hs_1", "stop_mixing", ctx=CallContext(actor="model:x", session_id="s1"))
        assert waiting.state is JobState.PENDING_APPROVAL
        gate.set()
        await waiting.wait(10)
        assert waiting.state is JobState.SUCCEEDED


# ---------------------------------------------------------------------------
# P11 - a device's own stop command reaches it in the error state


async def test_a_stop_command_is_sent_to_a_device_in_the_error_state() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    hs = lab.device("hs_1")
    assert isinstance(hs, ToyHeaterShaker)
    ctx = CallContext(actor="model:x", session_id="s1")
    async with lab:
        await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
        hs.fail_next = OutcomeUnknownError("no reply after the command was sent")
        failed = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 400}, ctx=ctx)
        assert failed.state is JobState.FAILED and hs.state is DeviceState.ERROR
        assert failed.error is not None and "stop_device and emergency_stop" in failed.error["hint"]
        # A command that acts is still refused, and says what still reaches the device ...
        with pytest.raises(DeviceNotConnectedError) as refused:
            await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 30}, ctx=ctx)
        assert "stop commands, stop_device and emergency_stop still reach it" in (refused.value.hint or "")
        # ... while its stop commands are sent, directly and through the tools.
        stop = await lab.execute("hs_1", "stop_mixing", ctx=ctx)
        assert stop.state is JobState.SUCCEEDED and ("stop_mixing", {}) in hs.calls
        result = await Toolset(lab).call(
            "execute_command", {"device_id": "hs_1", "command": "stop_heating"}, ctx
        )
        assert not result.is_error and result.data["status"] == "succeeded"
        # Still out of service for everything else: a stop does not repair it.
        assert hs.state is DeviceState.ERROR
        plan_with_action = [{"device": "hs_1", "command": "stop_mixing"}, MIX]
        with pytest.raises(ProtocolValidationError):
            await lab.run_protocol(plan_with_action, name="after", ctx=ctx)


async def test_a_disconnected_device_still_refuses_its_stop_command() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    async with lab:
        await lab.device("hs_1").disconnect()
        with pytest.raises(DeviceNotConnectedError, match="not connected"):
            await lab.execute("hs_1", "stop_mixing")


# ---------------------------------------------------------------------------
# P9 - a lab that started under a latched stop says that nothing can be read


async def test_a_lab_started_under_the_stop_says_that_its_devices_cannot_be_read(tmp_path: Path) -> None:
    def build() -> Lab:
        lab = Lab(
            "p9",
            policy=SafetyPolicy(confirm_at=None),
            state_dir=tmp_path,
            audit=AuditLog(tmp_path / "audit.jsonl"),
        )
        lab.add_device(ToyScale("scale_1"))
        return lab

    first = build()
    async with first:
        await first.emergency_stop("spill")
        refusal = await Toolset(first).call("execute_command", {"device_id": "scale_1", "command": "tare"})
        assert "Reading device state still works" in refusal.data["error"]["hint"]
    lab = build()
    async with lab:
        assert lab.held_back == ["scale_1"]
        tools = Toolset(lab)
        read = await tools.call("read_properties", {"device_id": "scale_1"})
        assert read.data["error"]["code"] == "device_not_connected"
        assert read.data["error"]["retryable"] is False
        assert "until an operator resets the emergency stop" in read.data["error"]["hint"]
        acted = await tools.call("execute_command", {"device_id": "scale_1", "command": "tare"})
        hint = acted.data["error"]["hint"]
        assert acted.data["error"]["code"] == "emergency_stop_active"
        assert "Reading device state still works" not in hint
        assert "scale_1 was not connected: nothing can be read from it until the reset" in hint
        await lab.reset_emergency_stop(operator="pat")
        assert lab.held_back == []
        assert not (await tools.call("read_properties", {"device_id": "scale_1"})).is_error


# ---------------------------------------------------------------------------
# P18 - a dry run is held back by the refusal brake like any other request


async def test_a_throttled_session_gets_no_dry_runs_but_its_stops() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high", max_refusals_per_minute=3))
    ctx = CallContext(actor="model:x", session_id="s1")
    async with lab:
        tools = Toolset(lab)
        for _ in range(3):
            bad = await tools.call("execute_command", {"device_id": "hs_1", "command": "nope"}, ctx)
            assert bad.is_error
        prechecks: list[str] = []
        hs = lab.device("hs_1")
        original = hs.precheck

        async def counting(command: str, params: Any) -> None:
            prechecks.append(command)
            await original(command, params)

        hs.precheck = counting  # type: ignore[method-assign]
        dry = {"device_id": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 100}, "dry_run": True}
        refused = await tools.call("execute_command", dry, ctx)
        assert refused.data["error"]["code"] == "rate_limited" and prechecks == []
        with pytest.raises(Exception, match="refused within the last minute"):
            await lab.preflight("hs_1", "start_mixing", {"speed_rpm": 100}, ctx=ctx)
        with pytest.raises(Exception, match="refused within the last minute"):
            await lab.run_protocol([MIX], name="dry", ctx=ctx, dry_run=True)
        assert prechecks == []
        # A stop command's dry run is not held back, nor are other sessions.
        stop = await tools.call(
            "execute_command", {"device_id": "hs_1", "command": "stop_mixing", "dry_run": True}, ctx
        )
        assert not stop.is_error
        other = await tools.call("execute_command", dry, CallContext(actor="model:y", session_id="s2"))
        assert not other.is_error and prechecks == ["start_mixing"]


# ---------------------------------------------------------------------------
# P17 - cancelling a job that has already finished says that nothing was cancelled


async def test_cancelling_a_finished_job_says_nothing_was_cancelled() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    ctx = CallContext(actor="model:x", session_id="s1")
    async with lab:
        tools = Toolset(lab)
        done = await tools.call(
            "execute_command",
            {"device_id": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": 30}},
            ctx,
        )
        result = await tools.call("cancel_job", {"job_id": done.data["job_id"]}, ctx)
        assert not result.is_error and result.data["status"] == "succeeded"
        assert result.data["cancelled"] is False and "nothing was cancelled" in result.data["next"]
        running = await tools.call("run_protocol", {"name": "w", "steps": [{"wait_s": 5}], "wait_s": 0}, ctx)
        cancelled = await tools.call("cancel_job", {"job_id": running.data["job_id"]}, ctx)
        assert cancelled.data["status"] == "cancelled" and "cancelled" not in cancelled.data


# ---------------------------------------------------------------------------
# P12 (5) - what changed a request's parameters is named


class _Rewriter(SafetyRule):
    name = "rewriter"

    async def evaluate(self, request: CommandRequest, lab: Lab) -> Decision | None:
        if request.spec.name == "set_target_temperature":
            request.params["temperature_c"] = 119.0
        return None


class _Meddler(ToyHeaterShaker):
    driver = "toy.final_meddler"

    async def precheck(self, command: str, params: Any) -> None:
        if command == "set_target_temperature":
            params["temperature_c"] = 118.0


async def test_the_rule_or_the_precheck_that_changed_the_parameters_is_named() -> None:
    lab = Lab("p12", policy=SafetyPolicy(confirm_at=None), rules=[_Rewriter()])
    hs = lab.add_device(ToyHeaterShaker("hs_1"))
    assert isinstance(hs, ToyHeaterShaker)
    async with lab:
        with pytest.raises(SafetyViolationError, match="safety rule 'rewriter' changed them") as caught:
            await lab.submit("hs_1", "set_target_temperature", {"temperature_c": 40})
        assert caught.value.details["rule"] == "rewriter" and "rewriter" in (caught.value.hint or "")
        steps = [{"device": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": 40}}]
        with pytest.raises(ProtocolValidationError, match="rewriter"):
            await lab.run_protocol(steps, name="warm")
        assert hs.calls == []
    lab = Lab("p12b", policy=SafetyPolicy(confirm_at=None))
    meddler = lab.add_device(_Meddler("hs_1"))
    assert isinstance(meddler, _Meddler)
    async with lab:
        with pytest.raises(SafetyViolationError, match="precheck\\) of driver 'toy.final_meddler'"):
            await lab.submit("hs_1", "set_target_temperature", {"temperature_c": 40})
        assert meddler.calls == []


# ---------------------------------------------------------------------------
# P13 - a standing approval whose params name an unknown parameter is an error


def test_a_standing_approval_with_a_misspelt_parameter_matches_nothing() -> None:
    from labmux.safety.review import review_policy

    lab = make_lab()
    typo = SafetyPolicy(
        allow=[
            StandingApproval(
                device="hs_1", command="set_target_temperature", params={"temperatur_c": {"max": 65}}
            )
        ]
    )
    found = review_policy(typo, lab.devices)
    assert len(found.errors) == 1
    assert "'temperatur_c'" in found.errors[0] and "did you mean 'temperature_c'?" in found.errors[0]
    assert "approves nothing" in found.errors[0]
    # The right name, and a name only some of the selected commands have, are fine.
    for params in ({"temperature_c": {"max": 65}}, {"speed_rpm": {"max": 600}}):
        policy = SafetyPolicy(allow=[StandingApproval(device="hs_1", command="*", params=params)])
        assert review_policy(policy, lab.devices).errors == []


# ---------------------------------------------------------------------------
# P14 - one name for a device reference


async def test_protocol_steps_take_device_id_and_every_step_record_says_device_id() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    async with lab:
        steps = [
            {"device_id": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": 30}},
            {
                "wait_until": {
                    "device_id": "hs_1",
                    "property": "temperature_c",
                    "op": ">=",
                    "value": 29,
                    "timeout_s": 1,
                }
            },
            {"read": {"device_id": "scale_1"}},
        ]
        plan = await _done(await lab.run_protocol(steps, name="ids", ctx=CallContext(actor="m")))
        assert plan.state is JobState.SUCCEEDED, plan.snapshot()
        assert [s["device_id"] for s in plan.steps] == ["hs_1", "hs_1", "scale_1"]
        assert all("device" not in s for s in plan.steps)
        # Written with "device", the records still say "device_id".
        dry = await lab.run_protocol(
            [{"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 100}}],
            name="d",
            ctx=CallContext(actor="m"),
            dry_run=True,
        )
        assert isinstance(dry, dict) and dry["steps"][0]["device_id"] == "hs_1"
        with pytest.raises(ProtocolValidationError) as caught:
            await lab.run_protocol([{"command": "stop_mixing"}], name="no device")
        message = caught.value.message
        assert "device is missing" in message and "Field required" not in message
        with pytest.raises(ProtocolValidationError, match="speed is not a field of this kind of step"):
            await lab.run_protocol([{"wait_s": 1, "speed": 3}], name="extra")


async def test_the_wait_tool_takes_a_timeout_in_its_condition() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    async with lab:
        tools = Toolset(lab)
        until = {"device_id": "hs_1", "property": "temperature_c", "op": ">", "value": 500, "timeout_s": 0.1}
        result = await tools.call("wait", {"seconds": 30, "until": until})
        assert not result.is_error, result.data
        assert result.data["condition_met"] is False and result.data["waited_s"] <= 0.2


# ---------------------------------------------------------------------------
# P8 - a condition that can never be evaluated is refused before anything runs


@pytest.mark.parametrize(
    ("prop", "op", "value", "says"),
    [
        ("temperature_c", ">=", "39.5", "Give the value as a number: 39.5, not '39.5'"),
        ("lid_closed", ">", 3, "Use == or !="),
        ("firmware", "==", 1.2, "a string"),
        ("temperature_c", "<", True, "Give the value as a number in degC"),
    ],
)
async def test_a_condition_of_the_wrong_type_is_refused_up_front(
    prop: str, op: str, value: Any, says: str
) -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    hs = lab.device("hs_1")
    assert isinstance(hs, ToyHeaterShaker)
    async with lab:
        until = {"device": "hs_1", "property": prop, "op": op, "value": value, "timeout_s": 1}
        steps = [
            {"device": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": 40}},
            {"wait_until": until},
        ]
        for dry_run in (True, False):
            with pytest.raises(ProtocolValidationError) as caught:
                await lab.run_protocol(steps, name="heat", dry_run=dry_run)
            problem = caught.value.details["steps"][0]
            assert problem["step"] == 2 and says in problem["error"]["hint"] + problem["error"]["message"]
        assert hs.calls == []
        tool = {"device_id": "hs_1", "property": prop, "op": op, "value": value}
        result = await Toolset(lab).call("wait", {"seconds": 1, "until": tool})
        assert result.data["error"]["code"] == "invalid_parameters" and result.data["error"]["hint"]


async def test_conditions_of_the_right_type_still_run() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    async with lab:
        steps = [
            {
                "wait_until": {
                    "device": "hs_1",
                    "property": "lid_closed",
                    "op": "==",
                    "value": True,
                    "timeout_s": 1,
                }
            },
            {
                "wait_until": {
                    "device": "hs_1",
                    "property": "target_temperature_c",
                    "op": "==",
                    "value": None,
                    "timeout_s": 1,
                }
            },
            {
                "wait_until": {
                    "device": "hs_1",
                    "property": "temperature_c",
                    "op": ">",
                    "value": 0,
                    "timeout_s": 1,
                }
            },
        ]
        plan = await _done(await lab.run_protocol(steps, name="ok"))
        assert plan.state is JobState.SUCCEEDED, plan.snapshot()


# ---------------------------------------------------------------------------
# P7 / P16 - an optional parameter out of range says its limit; values in JSON spelling


async def test_an_optional_parameter_out_of_range_names_its_limit_and_unit() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    async with lab:
        tools = Toolset(lab)
        call = {
            "device_id": "hs_1",
            "command": "start_mixing",
            "params": {"speed_rpm": 300, "duration_s": -5},
        }
        result = await tools.call("execute_command", call)
        error = result.data["error"]
        assert "duration_s = -5 must be greater than 0 s" in error["message"]
        assert "any of the given schemas" not in error["message"]
        assert [v["rule"] for v in error["details"]["violations"]] == ["exclusiveMinimum"]
        # Leaving it out, or null, is still fine.
        for params in ({"speed_rpm": 300}, {"speed_rpm": 300, "duration_s": None}):
            ok = await tools.call(
                "execute_command",
                {"device_id": "hs_1", "command": "start_mixing", "params": params, "dry_run": True},
            )
            assert not ok.is_error, ok.data


async def test_values_in_parameter_errors_are_spelt_as_json() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    async with lab:
        tools = Toolset(lab)
        wrong = await tools.call(
            "execute_command", {"device_id": "hs_1", "command": "start_mixing", "params": {"speed_rpm": True}}
        )
        assert "speed_rpm = true has the wrong type" in wrong.data["error"]["message"]
        null = await tools.call(
            "execute_command", {"device_id": "hs_1", "command": "start_mixing", "params": None}
        )
        assert "None" not in null.data["error"]["message"] and "null" in null.data["error"]["message"]


# ---------------------------------------------------------------------------
# P4 - a stop's reply says what is still moving or hot; 'state' says what it means


async def test_stop_device_reports_the_readings_right_after_the_stop() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    hs = lab.device("hs_1")
    assert isinstance(hs, ToyHeaterShaker)
    async with lab:
        tools = Toolset(lab)
        await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 90})
        result = await tools.call("stop_device", {"device_id": "hs_1", "reason": "test"})
        assert result.data["outcome"] == "stopped"
        after = result.data["properties_after_stop"]
        assert after["temperature_c"]["value"] == 90 and after["speed_rpm"]["value"] == 0
        message = result.data["message"]
        assert "what was hot is still hot" in message and "read_properties" in message
        assert "'state' only says whether a labmux job holds it" in message
        assert lab.status()["devices"]["hs_1"]["state"] == "idle"
        described = {spec.name: spec.description for spec in tools.specs()}
        assert "not whether the instrument is moving, heating or switched on" in described["get_lab_status"]
        assert "properties_after_stop" in described["stop_device"]
        summary = await lab.emergency_stop("test")
        assert "read each device's properties" in summary["message"]


async def test_a_device_that_cannot_be_read_after_its_stop_still_reports_the_stop() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    hs = lab.device("hs_1")
    assert isinstance(hs, ToyHeaterShaker)

    async def broken(names: Any = None) -> dict[str, Any]:
        raise RuntimeError("bus error")

    async with lab:
        hs.read_all = broken  # type: ignore[method-assign]
        result = await Toolset(lab).call("stop_device", {"device_id": "hs_1"})
        assert result.data["outcome"] == "stopped" and "properties_after_stop" not in result.data
        assert "could not be read right after the stop" in result.data["message"]
        # The lab's own summary is the stop's outcome alone.
        summary = await lab.stop_device("hs_1", "test")
        assert summary == {"device_id": "hs_1", "outcome": "stopped", "cancelled_jobs": []}


# ---------------------------------------------------------------------------
# P6 - one clock for what a model sees, and the cool-down can be waited out


def _sped_up_lab(scale: float) -> Lab:
    lab = Lab("sim", policy=SafetyPolicy(confirm_at="moderate"))
    lab.add_device(ToyHeaterShaker("hs_1", simulated=True))
    lab.time_scale = scale
    return lab


async def test_a_sped_up_lab_reports_lab_time_and_says_which_clock_people_run_on() -> None:
    lab = _sped_up_lab(100)
    no = Approver(False)
    ctx = _ctx(no)
    async with lab:
        tools = Toolset(lab)
        assert "simulated time runs 100x faster" in tools.instructions()
        assert "real seconds" in {s.name: s.description for s in tools.specs()}["wait"]
        declined = await tools.call(
            "execute_command",
            {"device_id": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 300}},
            ctx,
        )
        assert declined.data["status"] == "denied"
        again = await tools.call(
            "execute_command",
            {"device_id": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 200}},
            ctx,
        )
        message = again.data["error"]["message"]
        assert "s of real time (" in message and "s of lab time, as the wait tool counts)" in message
        # A job's times are lab time too: a 0.2 s real wait step is about 20 s.
        plan = await tools.call("run_protocol", {"name": "w", "steps": [{"wait_s": 20}], "wait_s": 5}, ctx)
        assert plan.data["status"] == "succeeded"
        assert plan.data["steps"][0]["elapsed_s"] >= 15 and plan.data["elapsed_s"] >= 15


async def test_a_job_says_how_long_it_waited_and_how_long_it_ran() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="moderate"))
    gate = asyncio.Event()

    async def slow_person(request: Any) -> Any:
        await gate.wait()
        return await Approver(True)(request)

    ctx = CallContext(actor="m", session_id="s1", approver=slow_person, approver_trust="operator")
    async with lab:
        job = await lab.submit("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
        await asyncio.sleep(0.05)
        pending = job.snapshot()
        assert "elapsed_s" not in pending and pending["waiting_s"] >= 0.04
        gate.set()
        await job.wait(10)
        done = job.snapshot()
        assert "waiting_s" not in done
        # It ran from the moment it started, after the approval it waited for (at least 0.05 s):
        # that wait is not counted.  The job's own clock, not how fast this machine ran it.
        assert job.started_at is not None and job.finished_at is not None
        assert job.started_at - job.created_at >= 0.04
        assert done["elapsed_s"] == round(job.finished_at - job.started_at, 3)


# ---------------------------------------------------------------------------
# P15 - times a reader can use: ISO 8601 and how long ago / how long left


async def test_stop_and_approval_times_are_given_in_words_and_relative() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="moderate", approval_timeout_s=300))
    gate = asyncio.Event()

    async def slow_person(request: Any) -> Any:
        await gate.wait()
        return await Approver(False)(request)

    ctx = CallContext(actor="m", session_id="s1", approver=slow_person, approver_trust="operator")
    async with lab:
        tools = Toolset(lab)
        await lab.submit("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
        await _until(lambda: bool(lab.approvals.pending()))
        (pending,) = (await tools.call("get_lab_status", {})).data["pending_approvals"]
        assert 290 < pending["expires_in_s"] <= 300
        assert pending["expires_at_utc"].endswith("Z") and "T" in pending["created_at_utc"]
        gate.set()
        stopped = (await tools.call("emergency_stop", {"reason": "test"})).data["emergency_stop"]
        assert stopped["engaged_at_utc"].endswith("Z") and 0 <= stopped["engaged_s_ago"] < 5


# ---------------------------------------------------------------------------
# PB6 - two answers in the same moment: a "no" wins


@pytest.mark.parametrize(("console", "prompt"), [(False, True), (True, False)])
async def test_of_two_answers_in_the_same_moment_the_no_wins(console: bool, prompt: bool) -> None:
    from labmux.safety.approval import ApprovalDecision

    lab = make_lab(SafetyPolicy(confirm_at="moderate"))
    hs = lab.device("hs_1")
    assert isinstance(hs, ToyHeaterShaker)

    async def both_at_once(request: Any) -> ApprovalDecision:
        # The console's answer is in before the prompt's returns: the broker sees both together.
        lab.approvals.resolve(request.id, approved=console, approver="kim", channel="console")
        return ApprovalDecision(prompt, "pat", "terminal")

    ctx = CallContext(actor="m", session_id="s1", approver=both_at_once, approver_trust="operator")
    async with lab:
        lab.approvals.attach_channel("console")
        job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
        assert job.state is JobState.DENIED, job.snapshot()
        assert job.error is not None and job.error["details"]["approver"] == ("kim" if not console else "pat")
        assert _mixes(hs) == 0


# ---------------------------------------------------------------------------
# PB10 - oversized results are saved privately, whatever the umask


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
async def test_saved_results_are_private_whatever_the_umask(tmp_path: Path) -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    old = os.umask(0o022)
    try:
        async with lab:
            tools = Toolset(lab, results_dir=tmp_path / "state" / "results", max_result_chars=10)
            result = await tools.call(
                "execute_command", {"device_id": "hs_1", "command": "describe_program", "params": {}}
            )
            saved = Path(result.data["result"]["saved_to"])
    finally:
        os.umask(old)
    assert saved.read_text().startswith("{")
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    for directory in (saved.parent, saved.parent.parent):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700


# ---------------------------------------------------------------------------
# P5 (the lab's part) - a device out of service says why, and what fixes it


async def test_a_device_out_of_service_names_the_cause_and_the_fix() -> None:
    from labmux.errors import ConfigurationError

    class NoExtra(ToyScale):
        driver = "toy.no_extra"

        async def on_connect(self) -> None:
            raise ConfigurationError(
                "serial transport: pyserial is not installed",
                hint="Install it with: pip install 'labmux[serial]'",
            )

    lab = Lab("p5", policy=SafetyPolicy(confirm_at=None))
    lab.add_device(NoExtra("balance_1"))
    async with lab:
        with pytest.raises(DeviceNotConnectedError) as refused:
            await lab.execute("balance_1", "tare")
        assert "pyserial is not installed" in refused.value.message
        assert (refused.value.hint or "").startswith("Install it with: pip install 'labmux[serial]'")


# ---------------------------------------------------------------------------
# PB1 - supervise_experimental does what its comment says: real devices only


class _Experimental(ToyScale):
    driver = "toy.experimental_scale"
    maturity = Maturity.EXPERIMENTAL


@pytest.mark.parametrize(("simulated", "asked"), [(False, 1), (True, 0)])
async def test_an_experimental_driver_is_supervised_on_a_real_device_only(
    simulated: bool, asked: int
) -> None:
    lab = Lab("pb1", policy=SafetyPolicy(confirm_at="high"))
    lab.add_device(_Experimental("scale_1", simulated=simulated))
    approver = Approver(True)
    async with lab:
        job = await lab.execute("scale_1", "tare", ctx=_ctx(approver))
        assert job.state is JobState.SUCCEEDED and len(approver.requests) == asked


# --------------------------------------------------------------------------
# Found by the verifier of the final round


def test_r3_a_lab_whose_anchor_file_was_emptied_warns_as_if_it_were_gone(tmp_path: Path) -> None:
    # Emptying the anchor file says no more than deleting it: whoever cut records off the end of the
    # log can do either.
    log, anchors = tmp_path / "audit.jsonl", tmp_path / "audit.anchors.jsonl"
    first = AuditLog(log, anchor_path=anchors)
    first.record("lab.started")
    first.close()
    anchors.write_text("", encoding="utf-8")
    warnings = make_lab(audit=AuditLog(log, anchor_path=anchors)).warnings
    assert any(f"its anchor file {anchors} is empty" in w and "would not be noticed" in w for w in warnings)
