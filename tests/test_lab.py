"""The Lab: the single path from a request to hardware."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from conftest import Approver, make_lab
from labmux import CallContext, JobState, Lab, Risk, SafetyPolicy, command
from labmux.errors import (
    CommunicationError,
    ConfigurationError,
    DeviceNotConnectedError,
    EmergencyStopActiveError,
    InterlockError,
    InvalidParametersError,
    NotCancellableError,
    RateLimitedError,
    SafetyViolationError,
    UnknownCommandError,
    UnknownDeviceError,
)
from labmux.model import DeviceState
from toys import ToyHeaterShaker, ToyScale


async def until(condition: Any, timeout_s: float = 10.0) -> None:
    """Wait until ``condition()`` is true: for the thing itself, not for a time a slow machine overruns."""
    async with asyncio.timeout(timeout_s):
        while not condition():
            await asyncio.sleep(0.005)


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


def events(lab: Lab) -> list[str]:
    return [record["event"] for record in lab.audit.recent(500)]


# ---------------------------------------------------------------- basics


async def test_low_risk_command_runs_without_approval(lab: Lab, hs: ToyHeaterShaker) -> None:
    job = await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 37})
    assert job.state is JobState.SUCCEEDED
    assert hs.target == 37
    assert events(lab)[-3:] == ["command.requested", "command.started", "command.succeeded"]


async def test_results_are_json_and_recorded(lab: Lab) -> None:
    job = await lab.execute("scale_1", "weigh")
    assert job.result == {"mass_g": 12.5, "stable": True}
    assert job.snapshot()["result"] == {"mass_g": 12.5, "stable": True}


async def test_unknown_device_and_command_are_rejected_with_hints(lab: Lab) -> None:
    with pytest.raises(UnknownDeviceError) as info:
        await lab.execute("hs_2", "stop_mixing")
    assert "hs_1" in (info.value.hint or "")
    with pytest.raises(UnknownCommandError):
        await lab.execute("hs_1", "explode")
    assert events(lab).count("command.rejected") == 2


async def test_invalid_parameters_never_reach_the_device(lab: Lab, hs: ToyHeaterShaker) -> None:
    with pytest.raises(InvalidParametersError):
        await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 121})
    assert hs.calls == []
    rejected = lab.audit.recent(1)[0]
    assert rejected["event"] == "command.rejected"
    assert rejected["error"]["code"] == "invalid_parameters"


async def test_duplicate_device_ids_are_rejected() -> None:
    lab = make_lab()
    with pytest.raises(ConfigurationError, match="duplicate"):
        lab.add_device(ToyScale("scale_1"))


async def test_reads_need_no_approval(lab: Lab) -> None:
    values = await lab.read("hs_1", ["temperature_c", "lid_closed"])
    assert values == {"temperature_c": {"value": 22.0, "unit": "degC"}, "lid_closed": {"value": True}}
    job = await lab.execute("hs_1", "describe_program", {"program": 2})  # a SAFE command
    assert job.state is JobState.SUCCEEDED


# ---------------------------------------------------------------- approvals


async def test_moderate_risk_without_any_approval_channel_fails_closed(lab: Lab, hs: ToyHeaterShaker) -> None:
    job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300})
    assert job.state is JobState.DENIED
    assert job.error is not None
    assert job.error["code"] == "approval_unavailable"
    assert hs.calls == []


async def test_inline_approval_runs_the_command(
    lab: Lab, hs: ToyHeaterShaker, ctx: CallContext, approver: Approver
) -> None:
    job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
    assert job.state is JobState.SUCCEEDED
    assert hs.speed == 300
    (request,) = approver.requests
    assert request.kind == "command"
    item = request.items[0]
    assert item.params == {"speed_rpm": 300, "duration_s": None}
    assert item.units == {"speed_rpm": "rpm", "duration_s": "s"}
    assert "speed_rpm=300.0 rpm" in request.render()  # as resolved: the driver gets a float
    granted = next(r for r in lab.audit.recent(50) if r["event"] == "approval.granted")
    assert granted["approver"] == "pat"
    assert granted["channel"] == "test"


async def test_denial_is_final_and_nothing_runs(lab: Lab, hs: ToyHeaterShaker) -> None:
    ctx = CallContext(actor="pat", approver=Approver(False, comment="not now"), approver_trust="operator")
    job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
    assert job.state is JobState.DENIED
    assert job.error is not None
    assert job.error["code"] == "approval_denied"
    assert "not now" in job.error["message"]
    assert hs.calls == []
    assert "approval.denied" in events(lab)


async def test_console_approval_out_of_band(lab: Lab, hs: ToyHeaterShaker) -> None:
    detach = lab.approvals.attach_channel("console")
    job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, wait_s=0.05)
    assert job.state is JobState.PENDING_APPROVAL
    assert hs.calls == []
    (pending,) = lab.approvals.pending()
    assert pending.job_id == job.id
    assert lab.status()["pending_approvals"][0]["approval_id"] == pending.id
    lab.approvals.resolve(pending.id, approved=True, approver="sam")
    assert await job.wait(10)
    assert job.state is JobState.SUCCEEDED
    assert hs.speed == 300
    detach()
    assert lab.approvals.channels == []


async def test_approval_times_out_as_a_no() -> None:
    lab = make_lab(SafetyPolicy(approval_timeout_s=0.05))
    async with lab:
        lab.approvals.attach_channel("console")
        job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, wait_s=1)
        assert job.state is JobState.DENIED
        assert job.error is not None
        assert job.error["code"] == "approval_timeout"
        assert lab.device("hs_1").calls == []  # type: ignore[attr-defined]


async def test_an_approver_that_cannot_ask_is_not_an_approval(lab: Lab, hs: ToyHeaterShaker) -> None:
    ctx = CallContext(approver=Approver(None), approver_trust="operator")
    job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
    assert job.state is JobState.DENIED
    assert job.error is not None
    assert job.error["code"] == "approval_unavailable"
    assert hs.calls == []


async def test_a_crashing_approver_is_not_an_approval(lab: Lab, hs: ToyHeaterShaker) -> None:
    async def broken(request: object) -> None:
        raise RuntimeError("dialog exploded")

    ctx = CallContext(approver=broken, approver_trust="operator")  # type: ignore[arg-type]
    job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
    assert job.state is JobState.DENIED
    assert hs.calls == []


async def test_parameter_escalation_raises_risk_and_is_explained(
    lab: Lab, ctx: CallContext, approver: Approver
) -> None:
    await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 60}, ctx=ctx)
    assert approver.requests == []  # low risk: nobody was asked
    await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 95}, ctx=ctx)
    (request,) = approver.requests
    assert request.items[0].risk == "high"
    assert "scalding hazard above 90 degC" in request.items[0].reasons


async def test_standing_approval_covers_up_to_its_max_risk(ctx: CallContext, approver: Approver) -> None:
    policy = SafetyPolicy.model_validate(
        {"allow": [{"device": "hs_1", "command": "*", "max_risk": "moderate", "reason": "routine"}]}
    )
    lab = make_lab(policy)
    async with lab:
        job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300})
        assert job.state is JobState.SUCCEEDED
        requested = next(r for r in lab.audit.recent(50) if r["event"] == "command.requested")
        assert "standing approval" in requested["notes"][0]
        # A high-risk request is not covered by a "moderate" standing approval.
        job = await lab.execute("hs_1", "self_destruct", {}, ctx=ctx)
        assert len(approver.requests) == 1


async def test_expired_standing_approval_does_not_apply() -> None:
    policy = SafetyPolicy.model_validate(
        {"allow": [{"device": "*", "command": "*", "expires": "2001-01-01T00:00:00Z"}]}
    )
    lab = make_lab(policy)
    async with lab:
        job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300})
        assert job.state is JobState.DENIED


async def test_confirm_at_never_disables_approvals() -> None:
    lab = make_lab(SafetyPolicy.model_validate({"confirm_at": "never"}))
    async with lab:
        job = await lab.execute("hs_1", "self_destruct")
        assert job.state is JobState.SUCCEEDED


# ---------------------------------------------------------------- rules


async def test_deny_list_refuses_outright(ctx: CallContext) -> None:
    policy = SafetyPolicy.model_validate({"deny": [{"command": "self_*", "reason": "never here"}]})
    lab = make_lab(policy)
    async with lab:
        with pytest.raises(SafetyViolationError, match="never here"):
            await lab.execute("hs_1", "self_destruct", ctx=ctx)


async def test_rate_limit_brakes_runaway_loops() -> None:
    # One caller here: its own limit (by default half of the lab's) is set to the lab's.
    lab = make_lab(SafetyPolicy(max_actions_per_minute=3, max_actions_per_minute_per_session=3))
    async with lab:
        for _ in range(3):
            await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 30})
        with pytest.raises(RateLimitedError) as info:
            await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 30})
        assert info.value.retryable
        # reads are not rate limited
        await lab.execute("hs_1", "describe_program")
        await lab.read("hs_1")
        # and neither is stopping
        assert (await lab.execute("hs_1", "stop_heating")).state is JobState.SUCCEEDED


async def test_configured_interlock_blocks_until_state_is_right(ctx: CallContext) -> None:
    policy = SafetyPolicy.model_validate(
        {
            "interlocks": [
                {
                    "when": {"device": "scale_1", "command": "tare"},
                    "require": {"device": "hs_1", "property": "speed_rpm", "equals": 0},
                    "message": "the shaker must be at rest while taring",
                }
            ]
        }
    )
    lab = make_lab(policy)
    async with lab:
        await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
        with pytest.raises(InterlockError, match="must be at rest"):
            await lab.execute("scale_1", "tare")
        await lab.execute("hs_1", "stop_mixing")
        job = await lab.execute("scale_1", "tare")
        assert job.state is JobState.SUCCEEDED


async def test_interlock_fails_closed_when_it_cannot_be_checked() -> None:
    policy = SafetyPolicy.model_validate(
        {
            "interlocks": [
                {
                    "when": {"device": "hs_1", "command": "*"},
                    "require": {"device": "scale_1", "property": "mass_g", "below": 100},
                }
            ]
        }
    )
    lab = make_lab(policy)
    async with lab:
        lab.device("scale_1").broken = True  # type: ignore[attr-defined]
        with pytest.raises(InterlockError, match="cannot verify"):
            await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 30})
        # An interlock never stands in the way of stopping.
        assert (await lab.execute("hs_1", "stop_mixing")).state is JobState.SUCCEEDED


async def test_device_precheck_runs_before_anyone_is_asked(
    lab: Lab, hs: ToyHeaterShaker, ctx: CallContext, approver: Approver
) -> None:
    hs.lid = False
    with pytest.raises(InterlockError, match="lid is open"):
        await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
    assert approver.requests == []


async def test_custom_rules_plug_into_the_pipeline(ctx: CallContext, approver: Approver) -> None:
    from labmux.safety.rules import CommandRequest, Decision, SafetyRule, Verdict

    class TwoPersonRule(SafetyRule):
        name = "night_shift"

        async def evaluate(self, request: CommandRequest, lab: Lab) -> Decision | None:
            if request.spec.name == "tare":
                return Decision(Verdict.CONFIRM, reasons=("night shift: confirm taring",), rules=(self.name,))
            return None

    lab = make_lab(rules=[TwoPersonRule()])
    async with lab:
        job = await lab.execute("scale_1", "tare", ctx=ctx)
        assert job.state is JobState.SUCCEEDED
        assert approver.requests[0].items[0].reasons == ("night shift: confirm taring",)


# ---------------------------------------------------------------- execution


async def test_one_action_at_a_time_per_device(ctx: CallContext) -> None:
    lab = make_lab(SafetyPolicy(busy_wait_s=0.05, confirm_at=None))
    async with lab:
        hs = lab.device("hs_1")
        hs.options.step_s = 1.0  # type: ignore[attr-defined]  # busy whenever the test looks, however slow the machine
        first = await lab.submit("hs_1", "run_program", {"steps": 3})
        await until(lambda: hs.state is DeviceState.BUSY)
        assert lab.describe()["devices"][0]["busy_with"] == first.id
        second = await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 30})
        assert second.state is JobState.FAILED
        assert second.error is not None
        assert second.error["code"] == "device_busy"
        assert second.error["details"]["job_id"] == first.id
        assert second.snapshot()["started"] is False
        # a stop command does not wait its turn
        assert (await lab.execute("hs_1", "stop_heating")).state is JobState.SUCCEEDED
        # reads and SAFE commands are not blocked by a busy device
        assert (await lab.read("hs_1", ["speed_rpm"]))["speed_rpm"]["value"] == 500
        assert (await lab.execute("hs_1", "describe_program")).state is JobState.SUCCEEDED
        # another device is unaffected
        assert (await lab.execute("scale_1", "tare")).state is JobState.SUCCEEDED
        hs.options.step_s = 0.01  # type: ignore[attr-defined]  # the rest of the program, quickly
        await first.wait(10)
        assert first.state is JobState.SUCCEEDED
        assert hs.state is DeviceState.IDLE


async def test_long_running_job_reports_progress_and_can_be_followed() -> None:
    lab = make_lab(SafetyPolicy(confirm_at=None))
    async with lab:
        # Four seconds of program: it is under way when the call's wait (0.04 s) ends, however
        # slow the machine.
        lab.device("hs_1").options.step_s = 1.0  # type: ignore[attr-defined]
        job = await lab.execute("hs_1", "run_program", {"steps": 4}, wait_s=0.04)
        assert job.state is JobState.RUNNING
        await until(lambda: job.progress is not None)
        assert job.progress is not None and 0 < job.progress < 1
        assert "step" in job.message
        lab.device("hs_1").options.step_s = 0.01  # type: ignore[attr-defined]  # the rest, quickly
        assert await job.wait(10)
        assert job.result == {"steps_done": 4}


async def test_cancel_stops_a_cancellable_job() -> None:
    lab = make_lab(SafetyPolicy(confirm_at=None))
    async with lab:
        hs = lab.device("hs_1")
        hs.options.step_s = 0.2  # type: ignore[attr-defined]
        job = await lab.submit("hs_1", "run_program", {"steps": 50})
        await until(lambda: hs.speed == 500)  # type: ignore[attr-defined]  # it runs
        cancelled = await lab.cancel(job.id, ctx=CallContext(actor="pat", operator=True))
        assert cancelled.state is JobState.CANCELLED
        # Interrupting a command that acts on hardware ends with the driver's
        # stop(); the job says what the device answered.
        assert cancelled.error == {
            "code": "cancelled",
            "message": "cancelled by pat",
            "retryable": False,
            "details": {"device_stop": {"device_id": "hs_1", "outcome": "stopped"}},
        }
        assert hs.stops == 1  # type: ignore[attr-defined]
        assert hs.speed == 0  # type: ignore[attr-defined]
        assert hs.state is DeviceState.IDLE
        assert await lab.cancel(job.id) is job  # idempotent


async def test_a_non_cancellable_running_job_refuses_cancel() -> None:
    lab = Lab("test lab", policy=SafetyPolicy(confirm_at=None))
    hs = ParkingShaker("hs_1")
    lab.add_device(hs)
    async with lab:
        job = await lab.submit("hs_1", "park")
        async with asyncio.timeout(10):
            while job.state is not JobState.RUNNING:
                await asyncio.sleep(0.005)
        with pytest.raises(NotCancellableError):
            await lab.cancel(job.id)
        hs.parked.set()
        await job.wait(10)
        assert job.state is JobState.SUCCEEDED


async def test_pending_approval_can_be_withdrawn(lab: Lab, hs: ToyHeaterShaker) -> None:
    lab.approvals.attach_channel("console")
    job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, wait_s=0.02)
    assert job.state is JobState.PENDING_APPROVAL
    await lab.cancel(job.id)
    assert job.state is JobState.CANCELLED
    assert lab.approvals.pending() == []
    assert hs.calls == []


async def test_command_timeout_stops_the_device() -> None:
    lab = make_lab(SafetyPolicy(confirm_at=None))
    async with lab:
        hs = lab.device("hs_1")
        hs.home_delay = 5  # type: ignore[attr-defined]
        job = await lab.execute("hs_1", "home", wait_s=2)
        assert job.state is JobState.FAILED
        assert job.error is not None
        assert job.error["code"] == "timeout"
        assert "stop() was called" in job.error["message"]
        assert hs.stops == 1  # type: ignore[attr-defined]


async def test_device_errors_fail_the_job_but_not_the_lab(lab: Lab, scale: ToyScale) -> None:
    scale.broken = True
    job = await lab.execute("scale_1", "weigh")
    assert job.state is JobState.FAILED
    assert job.error is not None
    assert job.error["code"] == "device_error"
    assert job.error["details"]["device_code"] == "EL"
    assert scale.state is DeviceState.IDLE


async def test_communication_errors_put_the_device_in_error_state(lab: Lab, scale: ToyScale) -> None:
    scale.broken = True
    job = await lab.execute("scale_1", "tare")
    assert job.state is JobState.FAILED
    assert scale.state is DeviceState.ERROR
    with pytest.raises(DeviceNotConnectedError, match="error state"):
        await lab.execute("scale_1", "tare")
    scale.broken = False
    await lab.connect_device("scale_1", operator="pat")
    assert (await lab.execute("scale_1", "tare")).state is JobState.SUCCEEDED


async def test_unexpected_driver_bugs_become_internal_errors(lab: Lab, hs: ToyHeaterShaker) -> None:
    hs.fail_next = ZeroDivisionError("oops")
    job = await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 30})
    assert job.state is JobState.FAILED
    assert job.error is not None
    assert job.error["code"] == "internal_error"


async def test_request_ids_make_submission_idempotent(lab: Lab, hs: ToyHeaterShaker) -> None:
    ctx = CallContext(request_id="req-1")
    first = await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 30}, ctx=ctx)
    again = await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 30}, ctx=ctx)
    assert again is first
    assert len(hs.calls) == 1


async def test_a_device_that_fails_to_connect_does_not_stop_the_lab() -> None:
    class Dead(ToyScale):
        """Never answers."""

        driver = "toy.dead"

        async def on_connect(self) -> None:
            raise CommunicationError("no answer on /dev/null")

    lab = Lab("partial")
    lab.add_device(ToyScale("ok_1"))
    lab.add_device(Dead("dead_1"))
    outcome = await lab.start()
    try:
        assert outcome["ok_1"] is None
        assert outcome["dead_1"] is not None and outcome["dead_1"]["code"] == "communication_error"
        assert lab.device("dead_1").state is DeviceState.ERROR
        assert lab.describe()["devices"][1]["error"]["code"] == "communication_error"
        with pytest.raises(DeviceNotConnectedError):
            await lab.execute("dead_1", "tare")
        assert (await lab.execute("ok_1", "tare")).state is JobState.SUCCEEDED
    finally:
        await lab.close()


async def test_close_cancels_jobs_but_does_not_stop_devices() -> None:
    lab = make_lab(SafetyPolicy(confirm_at=None))
    await lab.start()
    hs = lab.device("hs_1")
    hs.options.step_s = 0.5  # type: ignore[attr-defined]
    await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 37})
    job = await lab.submit("hs_1", "run_program", {"steps": 10})
    await asyncio.sleep(0.02)
    await lab.close()
    assert job.state is JobState.CANCELLED
    assert hs.stops == 0  # type: ignore[attr-defined]
    assert hs.target == 37  # type: ignore[attr-defined]  # an incubation survives a restart of the software
    assert hs.state is DeviceState.DISCONNECTED


# ---------------------------------------------------------------- emergency stop


async def test_emergency_stop_latches_cancels_and_stops_everything(tmp_path: object) -> None:
    lab = make_lab(SafetyPolicy(confirm_at=None), state_dir=tmp_path)
    async with lab:
        hs = lab.device("hs_1")
        hs.options.step_s = 0.5  # type: ignore[attr-defined]
        job = await lab.submit("hs_1", "run_program", {"steps": 10})
        await until(lambda: hs.speed == 500)  # type: ignore[attr-defined]  # it runs
        summary = await lab.emergency_stop("smoke from the shaker", ctx=CallContext(actor="claude"))
        assert summary["emergency_stop"]["engaged"] is True
        assert summary["cancelled_jobs"] == [job.id]
        assert summary["devices"] == {"hs_1": {"outcome": "stopped"}, "scale_1": {"outcome": "stopped"}}
        assert "message" in summary and "warning" not in summary
        await job.wait(10)
        assert job.state is JobState.CANCELLED
        assert job.error is not None and job.error["message"] == "emergency stop"
        # Stopped at once by the emergency stop, and once more by the
        # interrupted command on its way out, after its last word to the device.
        assert hs.stops == 2  # type: ignore[attr-defined]
        assert job.error["details"] == {"device_stop": {"device_id": "hs_1", "outcome": "stopped"}}

        # Nothing that acts will run now ...
        with pytest.raises(EmergencyStopActiveError):
            await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 30})
        # ... but looking still works, and so does stopping.
        assert "temperature_c" in await lab.read("hs_1")
        assert (await lab.execute("hs_1", "describe_program")).state is JobState.SUCCEEDED
        assert (await lab.execute("hs_1", "stop_mixing")).state is JobState.SUCCEEDED

    # The latch survives a restart of the software.
    again = make_lab(state_dir=tmp_path)
    async with again:
        assert again.estop.engaged
        assert again.estop.reason == "smoke from the shaker"
        with pytest.raises(EmergencyStopActiveError):
            await again.execute("hs_1", "set_target_temperature", {"temperature_c": 30})
        with pytest.raises(Exception, match="operator's identity"):
            await again.reset_emergency_stop(operator="  ")
        await again.reset_emergency_stop(operator="pat", note="checked the shaker")
        assert (
            await again.execute("hs_1", "set_target_temperature", {"temperature_c": 30})
        ).state is JobState.SUCCEEDED
        assert "estop.reset" in events(again)


async def test_emergency_stop_reports_devices_that_did_not_confirm() -> None:
    lab = make_lab(SafetyPolicy(stop_timeout_s=0.05))
    async with lab:
        lab.device("scale_1").unreachable = True  # type: ignore[attr-defined]
        summary = await lab.emergency_stop("test")
        assert summary["devices"]["scale_1"]["outcome"] == "failed"
        assert summary["devices"]["hs_1"]["outcome"] == "stopped"
        assert "scale_1" in summary["warning"]
        assert "NOT ALL DEVICES" in summary["warning"]


async def test_emergency_stop_engaged_while_awaiting_approval_blocks_the_command(
    lab: Lab, hs: ToyHeaterShaker
) -> None:
    lab.approvals.attach_channel("console")
    job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, wait_s=0.02)
    await lab.emergency_stop("stop")
    await job.wait(10)
    assert job.state is JobState.CANCELLED
    assert hs.calls == []


async def test_unreadable_latch_file_fails_safe(tmp_path: object) -> None:
    from pathlib import Path

    (Path(str(tmp_path)) / "estop.json").write_text("{not json")
    lab = make_lab(state_dir=tmp_path)
    assert lab.estop.engaged


def refuse_writes_below(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    """Nothing below ``directory`` can be created, written, replaced or removed, as on a read-only disk."""
    inside = os.path.normcase(os.path.abspath(directory)) + os.sep

    def refused(*paths: object) -> bool:
        return any(
            isinstance(path, (str, os.PathLike))
            and os.path.normcase(os.path.abspath(path)).startswith(inside)
            for path in paths
        )

    def refusing(real: Any) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            if refused(*args[:2]):  # the path, and the target of a rename
                raise OSError(30, "Read-only file system", str(args[0]))
            return real(*args, **kwargs)

        return call

    real_open = os.open

    def open_(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT) and refused(path):
            raise OSError(30, "Read-only file system", str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_)
    for name in ("replace", "rename", "truncate", "mkdir", "unlink", "remove"):
        monkeypatch.setattr(os, name, refusing(getattr(os, name)))


async def test_the_stop_goes_through_when_nothing_can_be_written(
    tmp_path: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full disk or a broken audit log must not keep the devices running."""
    state = Path(str(tmp_path)) / "state"
    lab = make_lab(SafetyPolicy(confirm_at=None), state_dir=state)
    async with lab:
        hs = lab.device("hs_1")
        assert isinstance(hs, ToyHeaterShaker)
        # The state directory turns into something that cannot be written to ...
        # (it exists by now: the lab keeps its lock and its latch file there)
        if sys.platform == "win32":
            # Windows does not remove a file that is open - the lab holds its lock file open -
            # so there the directory stays and takes no change, as on a read-only disk.
            refuse_writes_below(monkeypatch, state)
        else:
            import shutil

            shutil.rmtree(state)
            state.write_text("not a directory")

        # ... and so does the audit log.
        def broken(event: str, **fields: object) -> dict[str, object]:
            raise OSError(28, "No space left on device")

        lab.audit.record = broken  # type: ignore[method-assign,assignment]

        # A listener that misbehaves must not get in the way either.
        def bad_listener(event: object) -> None:
            raise RuntimeError("listener bug")

        lab.events.add_listener(bad_listener)

        summary = await lab.emergency_stop("smoke")
        assert hs.stops == 1
        assert summary["devices"]["hs_1"] == {"outcome": "stopped"}
        assert lab.estop.engaged and lab.estop.persist_error
        assert any("could not be saved to disk" in p for p in summary["problems"])
        assert any("audit log could not be written (estop.engaged)" in p for p in summary["problems"])
        assert "warning" in summary["emergency_stop"]
        with pytest.raises(EmergencyStopActiveError):
            await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 30})
        # A stop command still goes out, although it cannot be recorded first.
        assert (await lab.execute("hs_1", "stop_mixing")).state is JobState.SUCCEEDED
        lab.audit.record = lambda event, **fields: {}  # type: ignore[method-assign,assignment]
