"""Protocols: validated as a whole, approved once, run as one job."""

from __future__ import annotations

import asyncio

import pytest

from conftest import Approver, make_lab
from labmux import CallContext, Job, JobState, Lab, Risk, SafetyPolicy, command
from labmux.errors import ProtocolValidationError
from toys import ToyHeaterShaker


class ParkingShaker(ToyHeaterShaker):
    """A heater-shaker with a step that cannot be interrupted and lasts until the test lets it end.

    (Its ``home`` cannot be interrupted either, but it has a hard time limit of 0.2 s: on a slow
    machine the test could not count on catching it under way, nor on it ending in time.)
    """

    driver = "test.parking_shaker"

    def setup(self) -> None:
        super().setup()
        self.parked = asyncio.Event()

    @command(risk=Risk.MODERATE)
    async def park(self) -> None:
        """Park the plate clamp (cannot be interrupted)."""
        self.calls.append(("park", {}))
        await self.parked.wait()


pytestmark = pytest.mark.anyio

STEPS = [
    {
        "device": "hs_1",
        "command": "set_target_temperature",
        "params": {"temperature_c": 40},
        "label": "warm up",
    },
    {
        "wait_until": {
            "device": "hs_1",
            "property": "temperature_c",
            "op": ">=",
            "value": 39.5,
            "timeout_s": 2,
        }
    },
    {"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 500}},
    {"wait_s": 0.01},
    {"read": {"device": "scale_1"}},
    {"device": "hs_1", "command": "stop_mixing"},
]


async def test_dry_run_returns_the_validated_plan(lab: Lab, hs: ToyHeaterShaker) -> None:
    plan = await lab.run_protocol(STEPS, name="mix", dry_run=True)
    assert isinstance(plan, dict)
    assert plan["valid"] is True
    assert plan["needs_approval"] is True
    assert plan["max_risk"] == "moderate"
    assert [s["type"] for s in plan["steps"]] == [
        "command",
        "wait_until",
        "command",
        "wait",
        "read",
        "command",
    ]
    assert plan["steps"][0]["summary"].startswith(
        "hs_1.set_target_temperature(temperature_c=40.0 degC)  [low]"
    )
    assert '(requester\'s note: "warm up")' in plan["steps"][0]["summary"]
    assert "needs approval" in plan["steps"][2]["summary"]
    assert "39.5 degC" in plan["steps"][1]["summary"]
    assert hs.calls == []


async def test_one_approval_covers_the_whole_plan(
    lab: Lab, hs: ToyHeaterShaker, ctx: CallContext, approver: Approver
) -> None:
    job = await lab.run_protocol(STEPS, name="mix", ctx=ctx)
    assert isinstance(job, Job)
    await job.wait(10)
    assert job.state is JobState.SUCCEEDED, job.error
    (request,) = approver.requests
    assert request.kind == "protocol"
    assert len(request.plan) == 6
    text = request.render()
    assert "pat (via test) asks to run a protocol of 6 step(s) on REAL HARDWARE" in text
    assert "Highest risk: MODERATE" in text
    assert 'Requester\'s name for it: "mix"' in text
    assert "Steps that need your attention:\n  step 3: hs_1.start_mixing(" in text
    assert [name for name, _ in hs.calls] == ["set_target_temperature", "start_mixing", "stop_mixing"]
    assert [s["status"] for s in job.steps] == ["succeeded"] * 6
    assert job.steps[4]["result"]["mass_g"] == {"value": 12.5, "unit": "g"}
    assert job.steps[1]["result"] == {"value": 40.0}
    assert job.result == {"steps_completed": 6}
    assert job.progress == 1.0


async def test_every_invalid_step_is_reported_and_nothing_runs(lab: Lab, hs: ToyHeaterShaker) -> None:
    steps = [
        {"device": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": 40}},
        {"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 5}},
        {"device": "nope", "command": "x"},
        {"wait_until": {"device": "hs_1", "property": "nope", "op": ">", "value": 1, "timeout_s": 1}},
        {"sleep": 5},
        {"read": {"device": "scale_1", "properties": ["weight"]}},
    ]
    with pytest.raises(ProtocolValidationError) as info:
        await lab.run_protocol(steps, name="broken")
    assert info.value.details is not None
    assert [e["step"] for e in info.value.details["steps"]] == [2, 3, 4, 5, 6]
    assert "5 of 6 steps are invalid" in info.value.message
    assert hs.calls == []
    assert lab.audit.recent(1)[0]["event"] == "protocol.rejected"


async def test_empty_and_oversized_protocols_are_rejected(lab: Lab) -> None:
    with pytest.raises(ProtocolValidationError, match="non-empty"):
        await lab.run_protocol([], name="none")
    with pytest.raises(ProtocolValidationError, match="at most 500"):
        await lab.run_protocol([{"wait_s": 0}] * 501, name="long")


async def test_denied_plan_runs_nothing(lab: Lab, hs: ToyHeaterShaker) -> None:
    job = await lab.run_protocol(
        STEPS, name="mix", ctx=CallContext(approver=Approver(False), approver_trust="operator")
    )
    assert isinstance(job, Job)
    await job.wait(10)
    assert job.state is JobState.DENIED
    assert hs.calls == []
    assert {s["status"] for s in job.steps} == {"not_run"}


async def test_safe_plan_needs_no_approval(lab: Lab) -> None:
    job = await lab.run_protocol(
        [
            {"device": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": 30}},
            {"read": {"device": "hs_1"}},
        ],
        name="gentle",
    )
    assert isinstance(job, Job)
    await job.wait(10)
    assert job.state is JobState.SUCCEEDED


async def test_first_failure_stops_the_protocol(lab: Lab, hs: ToyHeaterShaker, ctx: CallContext) -> None:
    hs.fail_next = None
    steps = [
        {"device": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": 40}},
        {"device": "scale_1", "command": "weigh"},
        {"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 500}},
    ]
    lab.device("scale_1").broken = True  # type: ignore[attr-defined]
    job = await lab.run_protocol(steps, name="fails", ctx=ctx)
    assert isinstance(job, Job)
    await job.wait(10)
    assert job.state is JobState.FAILED
    assert job.error is not None
    assert job.error["failed_step"] == 2
    assert job.error["message"].startswith("step 2 of 3 failed")
    assert "Earlier steps were carried out" in job.error["hint"]
    assert [s["status"] for s in job.steps] == ["succeeded", "failed", "not_run"]
    assert [name for name, _ in hs.calls] == ["set_target_temperature"]


async def test_wait_until_times_out_and_fails_the_protocol(lab: Lab, ctx: CallContext) -> None:
    steps = [
        {
            "wait_until": {
                "device": "hs_1",
                "property": "temperature_c",
                "op": ">",
                "value": 99,
                "timeout_s": 0.1,
                "poll_s": 0.05,
            }
        },
        {"device": "hs_1", "command": "stop_mixing"},
    ]
    job = await lab.run_protocol(steps, name="never", ctx=ctx)
    assert isinstance(job, Job)
    await job.wait(10)
    assert job.state is JobState.FAILED
    assert job.error is not None
    assert job.error["code"] == "timeout"
    assert "last value: 22.0" in job.error["message"]


async def test_state_dependent_checks_run_when_the_step_runs(
    lab: Lab, hs: ToyHeaterShaker, ctx: CallContext
) -> None:
    # The lid is open while planning; an earlier step would close it in a real run.
    # Planning must not fail, and the step must be checked when it runs.
    hs.lid = False
    plan = await lab.run_protocol(STEPS, name="mix", ctx=ctx, dry_run=True)
    assert isinstance(plan, dict) and plan["valid"]
    job = await lab.run_protocol(STEPS, name="mix", ctx=ctx)
    assert isinstance(job, Job)
    await job.wait(10)
    assert job.state is JobState.FAILED
    assert job.error is not None
    assert job.error["code"] == "interlock"
    assert job.error["failed_step"] == 3


async def test_cancelling_a_protocol_stops_after_the_current_step() -> None:
    lab = Lab("test lab", policy=SafetyPolicy(confirm_at=None))
    hs = ParkingShaker("hs_1")
    lab.add_device(hs)
    async with lab:
        steps = [
            {"device": "hs_1", "command": "park"},  # not cancellable: must finish
            {"device": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": 50}},
        ]
        job = await lab.run_protocol(steps, name="cancel me")
        assert isinstance(job, Job)
        async with asyncio.timeout(10):
            while job.steps[0]["status"] != "running":
                await asyncio.sleep(0.005)
        cancelling = asyncio.ensure_future(lab.cancel(job.id))  # it waits for the step to end
        await asyncio.sleep(0)  # the cancellation is taken note of before anything is awaited
        hs.parked.set()
        await cancelling
        await job.wait(10)
        assert job.state is JobState.CANCELLED
        assert job.steps[0]["status"] == "succeeded"
        assert job.steps[1]["status"] == "not_run"
        assert ("park", {}) in hs.calls
        assert hs.target is None  # type: ignore[attr-defined]
        assert hs.state.value == "idle"


async def test_emergency_stop_interrupts_a_protocol_immediately() -> None:
    lab = make_lab(SafetyPolicy(confirm_at=None))
    async with lab:
        hs = lab.device("hs_1")
        hs.options.step_s = 0.5  # type: ignore[attr-defined]
        steps = [
            {"device": "hs_1", "command": "run_program", "params": {"steps": 10}},
            {"device": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": 50}},
        ]
        job = await lab.run_protocol(steps, name="stop me")
        assert isinstance(job, Job)
        async with asyncio.timeout(10):
            while hs.speed != 500:  # type: ignore[attr-defined]  # step 1 runs
                await asyncio.sleep(0.005)
        summary = await lab.emergency_stop("test")
        assert summary["cancelled_jobs"] == [job.id]
        await job.wait(10)
        assert job.state is JobState.CANCELLED
        assert job.error is not None and "emergency stop during step 1 of 2" in job.error["message"]
        assert hs.target is None  # type: ignore[attr-defined]


async def test_protocol_steps_take_the_device_lock() -> None:
    lab = make_lab(SafetyPolicy(confirm_at=None, busy_wait_s=0.02))
    async with lab:
        hs = lab.device("hs_1")
        hs.options.step_s = 1.0  # type: ignore[attr-defined]  # busy whenever the test looks, however slow the machine
        job = await lab.run_protocol(
            [{"device": "hs_1", "command": "run_program", "params": {"steps": 3}}], name="busy"
        )
        assert isinstance(job, Job)
        async with asyncio.timeout(10):
            while hs.speed != 500:  # type: ignore[attr-defined]  # the step runs
                await asyncio.sleep(0.005)
        other = await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 30})
        assert other.state is JobState.FAILED
        assert other.error is not None and other.error["code"] == "device_busy"
        hs.options.step_s = 0.01  # type: ignore[attr-defined]  # the rest, quickly
        await job.wait(10)
        assert job.state is JobState.SUCCEEDED
