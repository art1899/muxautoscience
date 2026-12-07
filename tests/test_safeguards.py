"""Safeguards against the ways an automated caller goes wrong.

Approval channels that cannot be trusted equally, standing approvals that are
too broad, unproven drivers, requests repeated by mistake, requests repeated
after a "no", wrong instruments on the right port.
"""

from __future__ import annotations

import asyncio
import math
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from conftest import Approver, make_lab
from labmux import CallContext, Job, JobState, Lab, Risk, SafetyPolicy, command
from labmux.errors import (
    AuditError,
    ConfigurationError,
    IdentityMismatchError,
    InvalidParametersError,
    SafetyViolationError,
)
from labmux.model import DeviceState, Maturity
from labmux.safety.approval import ApprovalRequest
from labmux.safety.policy import Bound, StandingApproval
from labmux.safety.rules import driver_maturity
from labmux.sim.twin import build_twin
from toys import ToyCentrifuge, ToyHeaterShaker, ToyPrototype, ToyScale

pytestmark = pytest.mark.anyio

ALLOW_ALL = [{"device": "*", "command": "*"}]


async def pending(lab: Lab) -> ApprovalRequest:
    async with asyncio.timeout(10):  # fail, rather than hang, if none ever appears
        while not (waiting := lab.approvals.pending()):
            await asyncio.sleep(0.005)
    return waiting[0]


class ParkingShaker(ToyHeaterShaker):
    """A heater-shaker with a step that cannot be interrupted and lasts until the test lets it end.

    (Its ``home`` cannot be interrupted either, but it has a hard time limit of 0.2 s: on a slow
    machine a stop could come only after that limit had ended it.)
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


async def until(condition: Any, timeout_s: float = 10.0) -> None:
    """Wait until ``condition()`` is true: for the thing itself, not for a time a slow machine overruns."""
    async with asyncio.timeout(timeout_s):
        while not condition():
            await asyncio.sleep(0.005)


def lab_with(policy: dict[str, Any] | None = None, *extra: Any) -> Lab:
    lab = make_lab(SafetyPolicy.model_validate(policy or {}))
    for device in extra:
        lab.add_device(device)
    return lab


# ------------------------------------------------- approval channels


async def test_a_client_side_dialog_may_approve_moderate_risk() -> None:
    relayed = Approver(True)
    ctx = CallContext(actor="model", source="mcp", approver=relayed, approver_trust="client")
    async with lab_with() as lab:
        job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
        assert job.state is JobState.SUCCEEDED
        assert len(relayed.requests) == 1
        assert relayed.requests[0].operator_only is False


async def test_a_client_side_dialog_is_not_asked_about_high_risk() -> None:
    relayed = Approver(True)  # would say yes to anything
    ctx = CallContext(actor="model", source="mcp", approver=relayed, approver_trust="client")
    async with lab_with() as lab:
        job = await lab.execute("hs_1", "self_destruct", ctx=ctx)
        assert job.state is JobState.DENIED
        assert job.error is not None and job.error["code"] == "approval_unavailable"
        assert "operator console" in job.error["message"]
        assert relayed.requests == []
        hs = lab.device("hs_1")
        assert isinstance(hs, ToyHeaterShaker)
        assert hs.calls == []


async def test_high_risk_from_a_client_waits_for_the_operator_console() -> None:
    relayed = Approver(True)
    ctx = CallContext(actor="model", source="mcp", approver=relayed, approver_trust="client")
    async with lab_with() as lab:
        lab.approvals.attach_channel("web console")
        job = await lab.submit("hs_1", "self_destruct", ctx=ctx)
        request = await pending(lab)
        assert request.operator_only is True
        assert request.to_dict()["operator_only"] is True
        assert relayed.requests == []
        lab.approvals.resolve(request.id, approved=True, approver="kim", channel="web")
        await job.wait(10)
        assert job.state is JobState.SUCCEEDED
        granted = next(r for r in lab.audit.recent(50) if r["event"] == "approval.granted")
        assert granted["approver"] == "kim" and granted["channel"] == "web"
        assert granted["digest"] == request.digest


async def test_a_lab_can_refuse_client_side_approval_altogether() -> None:
    relayed = Approver(True)
    ctx = CallContext(approver=relayed, approver_trust="client")
    async with lab_with({"client_approval_max_risk": "never"}) as lab:
        job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
        assert job.state is JobState.DENIED
        assert relayed.requests == []


async def test_an_operator_channel_may_approve_high_risk(ctx: CallContext, approver: Approver) -> None:
    async with lab_with() as lab:
        job = await lab.execute("hs_1", "self_destruct", ctx=ctx)
        assert job.state is JobState.SUCCEEDED
        assert len(approver.requests) == 1


# ------------------------------------------------- standing approvals


async def test_a_standing_approval_covers_only_its_parameter_bounds() -> None:
    policy = {"allow": [{"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": {"max": 600}}}]}
    async with lab_with(policy) as lab:
        within = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 500})
        assert within.state is JobState.SUCCEEDED
        note = next(r for r in lab.audit.recent(50) if r["event"] == "command.requested")
        assert "standing approval hs_1.start_mixing [speed_rpm: max=600" in note["notes"][0]
        beyond = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 800})
        assert beyond.state is JobState.DENIED  # nobody was there to ask


async def test_a_bounded_parameter_that_is_not_given_is_not_covered() -> None:
    policy = {"allow": [{"device": "hs_1", "command": "start_mixing", "params": {"duration_s": {"max": 60}}}]}
    async with lab_with(policy) as lab:
        timed = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300, "duration_s": 30})
        assert timed.state is JobState.SUCCEEDED
        open_ended = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300})
        assert open_ended.state is JobState.DENIED


def test_bounds_are_strict() -> None:
    bound = Bound(min=0, max=10)
    assert bound.covers(0) and bound.covers(10) and bound.covers(3.5)
    assert not bound.covers(11) and not bound.covers(-1)
    assert not bound.covers(math.nan)
    assert not bound.covers(True)
    assert not bound.covers("5")
    assert Bound(allowed=["a", "b"]).covers("a")
    assert not Bound(allowed=["a", "b"]).covers("c")


def test_a_high_risk_standing_approval_needs_an_expiry() -> None:
    with pytest.raises(ValidationError, match="needs an 'expires' date"):
        StandingApproval(device="hs_1", command="self_destruct", max_risk="high")  # type: ignore[arg-type]
    soon = datetime.now(UTC) + timedelta(hours=8)
    rule = StandingApproval(device="hs_1", command="self_destruct", max_risk="high", expires=soon)  # type: ignore[arg-type]
    assert rule.active()
    assert not rule.active(now=soon + timedelta(seconds=1))


# ------------------------------------------------- unproven drivers


async def test_every_action_through_an_experimental_driver_is_supervised() -> None:
    asked = Approver(True)
    async with lab_with({}, ToyPrototype("proto_1")) as lab:
        # Reading and SAFE commands stay free.
        assert (await lab.execute("proto_1", "weigh")).state is JobState.SUCCEEDED
        # A low-risk action would not normally need approval - here it does.
        job = await lab.execute("proto_1", "tare", ctx=CallContext(approver=asked, approver_trust="operator"))
        assert job.state is JobState.SUCCEEDED
        (request,) = asked.requests
        assert any("experimental" in reason for reason in request.items[0].reasons)
        assert request.items[0].maturity == "experimental"
        # The same command on a proven driver is not asked about.
        assert (await lab.execute("scale_1", "tare")).state is JobState.SUCCEEDED


async def test_a_lab_can_stop_supervising_a_driver_it_trusts() -> None:
    async with lab_with({"supervise_experimental": False}, ToyPrototype("proto_1")) as lab:
        assert (await lab.execute("proto_1", "tare")).state is JobState.SUCCEEDED
    covered = {"allow": [{"device": "proto_1", "command": "tare", "reason": "checked on our unit"}]}
    async with lab_with(covered, ToyPrototype("proto_1")) as lab:
        assert (await lab.execute("proto_1", "tare")).state is JobState.SUCCEEDED


def test_the_twin_of_an_experimental_driver_counts_as_experimental() -> None:
    twin_cls, _ = build_twin(ToyPrototype)
    twin = twin_cls("proto_1", simulated=True)
    assert type(twin).maturity is Maturity.SIMULATED
    assert driver_maturity(twin) is Maturity.EXPERIMENTAL
    assert driver_maturity(ToyHeaterShaker("hs_9")) is Maturity.VERIFIED


# ------------------------------------------------- always confirm


async def test_always_confirm_is_never_covered_by_a_standing_approval() -> None:
    asked = Approver(True)
    policy = {"confirm_at": "never", "allow": ALLOW_ALL}
    async with lab_with(policy, ToyCentrifuge("cf_1")) as lab:
        nobody = await lab.execute("cf_1", "unlock_lid")
        assert nobody.state is JobState.DENIED
        job = await lab.execute(
            "cf_1", "unlock_lid", ctx=CallContext(approver=asked, approver_trust="operator")
        )
        assert job.state is JobState.SUCCEEDED
        text = asked.requests[0].render()
        assert "always needs a person's confirmation" in text
        assert "check:  The rotor has stopped" in text
        assert "check:  Nobody is reaching into the chamber" in text
        # Other commands of the device follow the normal rules.
        assert (await lab.execute("cf_1", "pulse")).state is JobState.SUCCEEDED


# ------------------------------------------------- acting twice


async def test_an_identical_repeat_is_put_to_a_human_despite_a_standing_approval() -> None:
    asked = Approver(True)
    ctx = CallContext(actor="model", session_id="s1", approver=asked, approver_trust="operator")
    async with lab_with({"allow": ALLOW_ALL}, ToyCentrifuge("cf_1")) as lab:
        cf = lab.device("cf_1")
        assert isinstance(cf, ToyCentrifuge)
        first = await lab.execute("cf_1", "pulse", {"duration_s": 2}, ctx=ctx)
        assert first.state is JobState.SUCCEEDED and asked.requests == []
        second = await lab.execute("cf_1", "pulse", {"duration_s": 2.0}, ctx=ctx)  # 2.0 is 2
        assert second.state is JobState.SUCCEEDED
        (request,) = asked.requests
        (reason,) = request.items[0].reasons
        assert reason.startswith(f"identical to {first.id}, which finished")
        assert "acts a second time" in reason
        assert cf.pulses == 2


async def test_what_does_not_count_as_a_repeat() -> None:
    nobody = CallContext(actor="model", session_id="s1")
    async with lab_with({"allow": ALLOW_ALL}, ToyCentrifuge("cf_1")) as lab:
        assert (await lab.execute("cf_1", "pulse", {"duration_s": 2}, ctx=nobody)).state is JobState.SUCCEEDED
        # other parameters
        assert (await lab.execute("cf_1", "pulse", {"duration_s": 3}, ctx=nobody)).state is JobState.SUCCEEDED
        # another session
        other = CallContext(actor="model", session_id="s2")
        assert (await lab.execute("cf_1", "pulse", {"duration_s": 2}, ctx=other)).state is JobState.SUCCEEDED
        # an idempotent command, as often as you like
        for _ in range(3):
            job = await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 37}, ctx=nobody)
            assert job.state is JobState.SUCCEEDED
        # and the real thing is still caught
        assert (await lab.execute("cf_1", "pulse", {"duration_s": 3}, ctx=nobody)).state is JobState.DENIED


async def test_the_duplicate_window_can_be_switched_off() -> None:
    async with lab_with({"allow": ALLOW_ALL, "duplicate_window_s": 0}, ToyCentrifuge("cf_1")) as lab:
        for _ in range(3):
            assert (await lab.execute("cf_1", "pulse")).state is JobState.SUCCEEDED


async def test_a_repeat_of_a_failed_action_says_that_the_outcome_is_uncertain() -> None:
    asked = Approver(True)
    ctx = CallContext(approver=asked, approver_trust="operator")
    async with lab_with({"allow": ALLOW_ALL}) as lab:
        hs = lab.device("hs_1")
        assert isinstance(hs, ToyHeaterShaker)
        hs.fail_next = RuntimeError("motor stalled")
        failed = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
        assert failed.state is JobState.FAILED
        again = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
        assert again.state is JobState.SUCCEEDED
        (reason,) = asked.requests[0].items[0].reasons
        assert "did not complete" in reason and "may or may not have acted" in reason


# ------------------------------------------------- asking twice


async def test_a_declined_request_is_not_put_to_the_person_again() -> None:
    refusing = Approver(False, comment="not now")
    ctx = CallContext(actor="model", session_id="s1", approver=refusing, approver_trust="operator")
    async with lab_with() as lab:
        first = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
        assert first.state is JobState.DENIED
        with pytest.raises(SafetyViolationError, match="pat declined hs_1.start_mixing"):
            await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
        assert len(refusing.requests) == 1
        # Another value is the same question: the "no" was to the command (safety review, SAF-10).
        with pytest.raises(SafetyViolationError, match="pat declined hs_1.start_mixing"):
            await lab.execute("hs_1", "start_mixing", {"speed_rpm": 250}, ctx=ctx)
        assert len(refusing.requests) == 1


async def test_silence_is_not_a_refusal_for_the_cooldown() -> None:
    ctx = CallContext(actor="model", session_id="s1")
    async with lab_with() as lab:
        first = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
        assert first.state is JobState.DENIED and first.error is not None
        assert first.error["code"] == "approval_unavailable"
        asked = Approver(True)
        second = await lab.execute(
            "hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx.replace(approver=asked)
        )
        assert second.state is JobState.SUCCEEDED


async def test_the_cooldown_can_be_switched_off() -> None:
    refusing = Approver(False)
    ctx = CallContext(approver=refusing, approver_trust="operator")
    async with lab_with({"denial_cooldown_s": 0}) as lab:
        for _ in range(2):
            job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
            assert job.state is JobState.DENIED
        assert len(refusing.requests) == 2


# ------------------------------------------------- idempotency keys


async def test_a_retry_with_the_same_request_id_returns_the_first_job() -> None:
    ctx = CallContext(actor="model", session_id="s1", request_id="toolu_01")
    async with lab_with({"allow": ALLOW_ALL}, ToyCentrifuge("cf_1")) as lab:
        cf = lab.device("cf_1")
        assert isinstance(cf, ToyCentrifuge)
        first = await lab.execute("cf_1", "pulse", {"duration_s": 2}, ctx=ctx)
        again = await lab.execute("cf_1", "pulse", {"duration_s": 2}, ctx=ctx)
        assert again is first
        assert cf.pulses == 1
        with pytest.raises(InvalidParametersError, match="already used for a different request"):
            await lab.execute("cf_1", "pulse", {"duration_s": 5}, ctx=ctx)
        # The same id from another session is another request.
        other = await lab.execute("cf_1", "pulse", {"duration_s": 5}, ctx=ctx.replace(session_id="s2"))
        assert other is not first and cf.pulses == 2


async def test_request_ids_work_for_protocols_too() -> None:
    steps = [{"device": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": 30}}]
    ctx = CallContext(session_id="s1", request_id="toolu_02")
    async with lab_with() as lab:
        first = await lab.run_protocol(steps, name="warm", ctx=ctx)
        again = await lab.run_protocol(steps, name="warm", ctx=ctx)
        assert isinstance(first, Job) and again is first
        with pytest.raises(InvalidParametersError, match="already used"):
            await lab.run_protocol([{"wait_s": 1}], name="warm", ctx=ctx)
        await first.wait(10)


# ------------------------------------------------- protocols repeated


async def test_an_identical_protocol_run_again_needs_a_person() -> None:
    steps = [
        {"device": "cf_1", "command": "pulse", "params": {"duration_s": 1}},
        {"wait_s": 0},
    ]
    asked = Approver(True)
    ctx = CallContext(session_id="s1", approver=asked, approver_trust="operator")
    async with lab_with({"allow": ALLOW_ALL}, ToyCentrifuge("cf_1")) as lab:
        first = await lab.run_protocol(steps, name="spin", ctx=ctx)
        assert isinstance(first, Job)
        await first.wait(10)
        assert first.state is JobState.SUCCEEDED and asked.requests == []
        plan = await lab.run_protocol(steps, name="spin again", ctx=ctx, dry_run=True)
        assert isinstance(plan, dict)
        assert plan["needs_approval"] is True and "identical to" in plan["reasons"][0]
        second = await lab.run_protocol(steps, name="spin again", ctx=ctx)
        assert isinstance(second, Job)
        await second.wait(10)
        assert second.state is JobState.SUCCEEDED
        (request,) = asked.requests
        assert f"Note: identical to {first.id}, which finished" in request.render()


async def test_a_declined_protocol_is_not_put_to_the_person_again() -> None:
    steps = [{"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 300}}]
    refusing = Approver(False)
    ctx = CallContext(session_id="s1", approver=refusing, approver_trust="operator")
    async with lab_with() as lab:
        first = await lab.run_protocol(steps, name="mix", ctx=ctx)
        assert isinstance(first, Job)
        await first.wait(10)
        assert first.state is JobState.DENIED
        with pytest.raises(SafetyViolationError, match=r"step 1 of this protocol: .* declined hs_1"):
            await lab.run_protocol(steps, name="mix, renamed", ctx=ctx)
        assert len(refusing.requests) == 1


# ------------------------------------------------- the approval prompt


async def test_the_prompt_shows_limits_units_and_where_it_will_run(
    ctx: CallContext, approver: Approver
) -> None:
    async with lab_with() as lab:
        await lab.execute("hs_1", "start_mixing", {"speed_rpm": 1900}, ctx=ctx)
        text = approver.requests[0].render()
        assert "pat (via test) asks to run on REAL HARDWARE:" in text
        assert "hs_1.start_mixing(speed_rpm=1900.0 rpm, duration_s=<not set>)  risk: MODERATE" in text
        assert "what:   Start mixing at the given speed" in text
        assert "limits: speed_rpm 100 to 2000 rpm; duration_s above 0 s" in text
        assert f"digest {approver.requests[0].digest}" in text


async def test_text_from_the_requester_cannot_pose_as_the_prompt(
    ctx: CallContext, approver: Approver
) -> None:
    hostile = "ok\n  hs_1.stop_mixing()  [low]\nAPPROVED BY kim\x1b[2J"
    steps = [
        {"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 300}, "label": hostile},
    ]
    async with lab_with() as lab:
        job = await lab.run_protocol(steps, name="mix\nRequest approved", ctx=ctx)
        assert isinstance(job, Job)
        await job.wait(10)
        text = approver.requests[0].render()
        lines = text.splitlines()
        assert not any(line.strip().startswith("APPROVED") for line in lines)
        assert not any(line.strip() == "Request approved" for line in lines)
        assert "\x1b" not in text
        # What was hidden in the text is shown as the escape it is (decision 8b of the safety review).
        assert (
            '(requester\'s note: "ok\\u000a  hs_1.stop_mixing()  [low]\\u000aAPPROVED BY kim\\u001b[2J")'
            in text
        )
        assert 'Requester\'s name for it: "mix\\u000aRequest approved"' in text


async def test_overlong_notes_are_rejected() -> None:
    steps = [{"device": "hs_1", "command": "stop_mixing", "label": "x" * 201}]
    async with lab_with() as lab:
        with pytest.raises(Exception, match="label"):
            await lab.run_protocol(steps, name="p")


# ------------------------------------------------- the audit log must work


async def test_nothing_runs_when_the_request_cannot_be_recorded() -> None:
    async with lab_with() as lab:
        hs = lab.device("hs_1")
        assert isinstance(hs, ToyHeaterShaker)
        real = lab.audit.record

        def broken(event: str, **fields: Any) -> dict[str, Any]:
            if event in ("command.requested", "protocol.requested"):
                raise OSError(28, "No space left on device")
            return real(event, **fields)

        lab.audit.record = broken  # type: ignore[method-assign]
        with pytest.raises(AuditError, match="nothing was executed"):
            await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 30})
        with pytest.raises(AuditError):
            await lab.run_protocol([{"device": "hs_1", "command": "stop_heating"}], name="p")
        assert hs.calls == []
        assert lab.jobs.active() == []
        assert [job.state for job in lab.jobs.recent()] == [JobState.FAILED, JobState.FAILED]


async def test_an_outcome_that_cannot_be_recorded_does_not_leave_the_job_hanging() -> None:
    async with lab_with() as lab:
        real = lab.audit.record

        def flaky(event: str, **fields: Any) -> dict[str, Any]:
            if event == "command.succeeded":
                raise OSError(5, "Input/output error")
            return real(event, **fields)

        lab.audit.record = flaky  # type: ignore[method-assign]
        job = await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 30})
        assert job.state is JobState.SUCCEEDED
        assert any("audit log write failed (command.succeeded)" in w for w in lab.warnings)


# ------------------------------------------------- the right instrument


async def test_a_different_instrument_on_the_port_is_refused() -> None:
    lab = make_lab()
    cf = ToyCentrifuge("cf_1")
    cf.expect_identity = {"serial": "CF-41"}
    lab.add_device(cf)
    outcome = await lab.start()
    try:
        assert outcome["cf_1"] is not None and outcome["cf_1"]["code"] == "identity_mismatch"
        assert "serial is 'CF-42', expected 'CF-41'" in outcome["cf_1"]["message"]
        assert cf.state is DeviceState.ERROR
        with pytest.raises(Exception, match="error state"):
            await lab.execute("cf_1", "pulse")
        assert cf.pulses == 0
    finally:
        await lab.close()


async def test_identity_patterns_and_missing_fields() -> None:
    cf = ToyCentrifuge("cf_1")
    cf.expect_identity = {"serial": "CF-*", "model": "Spin 9"}
    await cf.connect()
    assert cf.state is DeviceState.IDLE
    await cf.disconnect()
    cf.expect_identity = {"firmware": "*"}  # the instrument does not report one
    with pytest.raises(IdentityMismatchError, match="firmware is None"):
        await cf.connect()
    simulated = ToyCentrifuge("cf_2", simulated=True)
    simulated.expect_identity = {"serial": "something else"}
    await simulated.connect()  # a simulation has no serial number to check
    assert simulated.state is DeviceState.IDLE


# ------------------------------------------------- stopping always works


def test_what_may_be_declared_a_stop_command() -> None:
    from labmux import Risk, command

    with pytest.raises(ConfigurationError, match="risk=Risk.LOW"):
        command(risk=Risk.MODERATE, stop=True)
    with pytest.raises(ConfigurationError, match="risk=Risk.LOW"):
        command(risk=Risk.SAFE, stop=True)
    with pytest.raises(ConfigurationError, match="cannot need confirmation"):
        command(risk=Risk.LOW, stop=True, always_confirm=True)
    spec = ToyHeaterShaker("hs_9").commands["stop_mixing"]
    assert spec.stop and spec.idempotent and spec.allowed_while_busy
    assert spec.to_dict()["stop"] is True
    assert "stop" not in ToyHeaterShaker("hs_9").commands["start_mixing"].to_dict()


async def test_nothing_holds_back_a_stop_command() -> None:
    from labmux.safety.rules import CommandRequest, Decision, SafetyRule, Verdict

    class Paranoid(SafetyRule):
        name = "paranoid"

        async def evaluate(self, request: CommandRequest, lab: Lab) -> Decision | None:
            return Decision(Verdict.CONFIRM, reasons=("everything needs a person",))

    policy = SafetyPolicy.model_validate(
        {
            "confirm_at": "low",
            "deny": [{"device": "hs_1", "command": "*", "reason": "out of service"}],
            "max_actions_per_minute": 1,
        }
    )
    lab = make_lab(policy, rules=[Paranoid()])
    async with lab:
        hs = lab.device("hs_1")
        assert isinstance(hs, ToyHeaterShaker)
        with pytest.raises(SafetyViolationError, match="out of service"):
            await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 30})
        for _ in range(5):  # more often than the rate limit allows
            assert (await lab.execute("hs_1", "stop_mixing")).state is JobState.SUCCEEDED
        note = next(r for r in lab.audit.recent(5) if r["event"] == "command.requested")
        assert note["notes"] == ["stop command"] and note["needs_approval"] is False


async def test_a_stop_command_on_an_experimental_driver_is_not_supervised() -> None:
    from labmux import Capability, Device, Risk, command

    class Motor(Capability):
        """Something that turns."""

        capability_id = "toy_motor"

        @command(risk=Risk.LOW)
        async def start(self) -> None:
            """Start turning."""

        @command(risk=Risk.LOW, stop=True)
        async def halt(self) -> None:
            """Stop turning."""

    class Prototype(Device, Motor):
        """An unproven motor driver."""

        driver = "toy.motor"

        def setup(self) -> None:
            self.turning = False

        async def stop(self) -> None:
            self.turning = False

        async def start(self) -> None:
            self.turning = True

        async def halt(self) -> None:
            self.turning = False

    lab = make_lab()
    lab.add_device(Prototype("motor_1"))
    async with lab:
        assert (await lab.execute("motor_1", "start")).state is JobState.DENIED
        assert (await lab.execute("motor_1", "halt")).state is JobState.SUCCEEDED


# ------------------------------------------------- stopping one device


async def test_stop_device_interrupts_what_is_running_and_leaves_the_rest() -> None:
    lab = Lab("test lab", policy=SafetyPolicy(confirm_at=None))
    hs = ParkingShaker("hs_1")
    lab.add_device(hs)
    lab.add_device(ToyScale("scale_1"))
    async with lab:
        # 'park' cannot be cancelled and would otherwise run until the test lets it end.
        job = await lab.submit("hs_1", "park")
        await until(lambda: job.state is JobState.RUNNING)
        assert not job.cancellable
        summary = await lab.stop_device("hs_1", "wrong plate", ctx=CallContext(actor="claude"))
        assert summary == {"device_id": "hs_1", "outcome": "stopped", "cancelled_jobs": [job.id]}
        assert job.state is JobState.CANCELLED
        assert job.error is not None and job.error["message"] == "device hs_1 was stopped by claude"
        # Stopped at once by stop_device, and once more by the interrupted
        # command on its way out, after its last word to the device.
        assert hs.stops == 2
        assert job.error["details"] == {"device_stop": {"device_id": "hs_1", "outcome": "stopped"}}
        assert hs.state is DeviceState.IDLE
        # Nothing is latched: the device and the rest of the lab carry on.
        assert not lab.estop.engaged
        assert (
            await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 30})
        ).state is JobState.SUCCEEDED
        assert (await lab.execute("scale_1", "tare")).state is JobState.SUCCEEDED
        events = [r["event"] for r in lab.audit.recent(50)]
        assert "device.stop_requested" in events and "device.stopped" in events


async def test_stop_device_ends_a_protocol_in_the_middle_of_a_step() -> None:
    lab = Lab("test lab", policy=SafetyPolicy(confirm_at=None))
    hs = ParkingShaker("hs_1")
    lab.add_device(hs)
    async with lab:
        steps = [
            {"device": "hs_1", "command": "park"},
            {"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 300}},
        ]
        job = await lab.run_protocol(steps, name="p")
        assert isinstance(job, Job)
        await until(lambda: job.steps[0]["status"] == "running")
        summary = await lab.stop_device("hs_1")
        assert summary["cancelled_jobs"] == [job.id]
        assert job.state is JobState.CANCELLED
        assert [s["status"] for s in job.steps] == ["cancelled", "not_run"]
        assert ("start_mixing", {"speed_rpm": 300, "duration_s": None}) not in hs.calls


async def test_stop_device_works_when_idle_during_estop_and_reports_failure() -> None:
    lab = make_lab(SafetyPolicy(stop_timeout_s=0.05))
    async with lab:
        idle = await lab.stop_device("hs_1")
        assert idle["outcome"] == "stopped" and idle["cancelled_jobs"] == []
        await lab.emergency_stop("test")
        assert (await lab.stop_device("hs_1"))["outcome"] == "stopped"
        lab.device("scale_1").unreachable = True  # type: ignore[attr-defined]
        failed = await lab.stop_device("scale_1")
        assert failed["outcome"] == "failed"
        assert "DID NOT CONFIRM A SAFE STATE" in failed["warning"]
        with pytest.raises(Exception, match="no device with id"):
            await lab.stop_device("nope")
