"""Regression tests for the safety review, work package 2.

Classification (what counts as a reading, what may call itself a stop
command), approval (who may say yes, and to exactly what), the brakes on a
persistent requester, and configuration that must protect when it reads as
protective.  Each test is modelled on the reviewer's reproducer for the
finding it belongs to.
"""

from __future__ import annotations

import asyncio
import enum
import json
from pathlib import Path
from typing import Annotated, Any, ClassVar, NotRequired

import pytest
from pydantic import BaseModel
from typing_extensions import TypedDict  # pydantic needs it before Python 3.12

from conftest import Approver, make_lab
from labmux import (
    CallContext,
    Device,
    Escalation,
    Job,
    JobState,
    Lab,
    Maturity,
    Q,
    Risk,
    SafetyPolicy,
    command,
)
from labmux.config import build_lab, load_config
from labmux.errors import (
    ApprovalUnavailableError,
    ConfigurationError,
    EmergencyStopActiveError,
    InvalidParametersError,
    JobNotFoundError,
    LabmuxError,
    NotCancellableError,
    ProtocolValidationError,
    RateLimitedError,
    SafetyViolationError,
)
from labmux.model import CommandSpec
from labmux.registry import Registry
from labmux.safety.approval import ApprovalDecision, ApprovalRequest, format_call
from labmux.safety.policy import StandingApproval
from labmux.schema import empty_params_schema
from labmux.tools import Toolset
from toys import SiteHeaterShaker, SiteToyPrototype, SiteToyScale, ToyHeaterShaker

pytestmark = pytest.mark.anyio


async def settle(turns: int = 5) -> None:
    for _ in range(turns):
        await asyncio.sleep(0)


# --------------------------------------------------------------------------
# decision 6 (SAF-6): what counts as a reading, what may be a stop command


class Reader(Device):
    """A plate reader whose measurement only reads - unless it needs the UV lamp."""

    driver = "toy.reader"
    maturity = Maturity.VERIFIED

    def setup(self) -> None:
        self.log: list[str] = []
        self.stops = 0
        self.measure_s = 0.0

    async def stop(self) -> None:
        self.stops += 1

    @command(
        risk=Risk.SAFE,
        long_running=True,
        escalations=[Escalation("wavelength_nm", Risk.HIGH, below=300, reason="UV lamp: eye hazard")],
    )
    async def measure(
        self, wavelength_nm: Annotated[float, Q("nm", ge=200, le=1000)] = 450.0
    ) -> dict[str, Any]:
        """Measure the absorbance of the plate."""
        self.log.append(f"measure {wavelength_nm:g} nm")
        await asyncio.sleep(self.measure_s)
        return {"absorbance": 0.5}

    @command(risk=Risk.SAFE)
    async def lamp_hours(self) -> float:
        """Hours the lamp has been on."""
        return 12.5

    @command(risk=Risk.LOW, long_running=True)
    async def shake(self, duration_s: Annotated[float, Q("s", gt=0, le=60)] = 1.0) -> None:
        """Shake the plate."""
        self.log.append("shake")
        await asyncio.sleep(duration_s)

    @command(risk=Risk.LOW, stop=True)
    async def stop_shaking(self) -> None:
        """Stop shaking."""
        self.log.append("stop_shaking")


def reader_lab(policy: SafetyPolicy | None = None, **overrides: Any) -> tuple[Lab, Reader]:
    lab = Lab("reader lab", policy=policy)
    reader = Reader("reader_1")
    lab.add_device(reader, **overrides)
    return lab, reader


async def test_a_request_is_a_reading_only_if_its_effective_risk_is_safe_too() -> None:
    lab, _ = reader_lab()
    async with lab:
        visible = await lab.preflight("reader_1", "measure", {"wavelength_nm": 450})
        assert visible.request.risk is Risk.SAFE and visible.request.read_only
        uv = await lab.preflight("reader_1", "measure", {"wavelength_nm": 250})
        assert uv.request.risk is Risk.HIGH and not uv.request.read_only
        assert (await lab.preflight("reader_1", "lamp_hours")).request.read_only
        assert not (await lab.preflight("reader_1", "shake")).request.read_only
    spec = Reader("r").commands
    # About the command as a whole: only one that can never be anything but a reading.
    assert spec["lamp_hours"].read_only and not spec["measure"].read_only and not spec["shake"].read_only


async def test_an_escalated_safe_command_needs_approval_like_the_action_it_is() -> None:
    lab, reader = reader_lab(SafetyPolicy(confirm_at="low"))
    human = Approver(False)
    ctx = CallContext(actor="model", approver=human, approver_trust="operator")
    async with lab:
        pre = await lab.preflight("reader_1", "measure", {"wavelength_nm": 250}, ctx=ctx)
        assert pre.needs_approval
        assert pre.to_dict()["reasons"] == ["high risk", "UV lamp: eye hazard"]
        job = await lab.execute("reader_1", "measure", {"wavelength_nm": 250}, ctx=ctx)
        assert job.state is JobState.DENIED
        assert len(human.requests) == 1
        assert reader.log == []
        # In visible light it is the reading it claims to be: nobody is asked.
        job = await lab.execute("reader_1", "measure", {"wavelength_nm": 450}, ctx=ctx)
        assert job.state is JobState.SUCCEEDED
        assert len(human.requests) == 1


async def test_an_escalation_the_site_adds_to_a_safe_command_takes_effect() -> None:
    lab, reader = reader_lab(
        SafetyPolicy(confirm_at="low"),
        escalations={"measure": [Escalation("wavelength_nm", Risk.HIGH, above=900, reason="site rule: IR")]},
    )
    human = Approver(False)
    ctx = CallContext(actor="model", approver=human, approver_trust="operator")
    async with lab:
        job = await lab.execute("reader_1", "measure", {"wavelength_nm": 950}, ctx=ctx)
        assert job.state is JobState.DENIED
        assert [item.reasons for item in human.requests[0].items] == [("high risk", "site rule: IR")]
        assert reader.log == []


async def test_an_escalated_safe_command_is_held_back_by_the_emergency_stop() -> None:
    lab, reader = reader_lab(SafetyPolicy(confirm_at="never"))
    async with lab:
        await lab.emergency_stop("test")
        job = await lab.execute("reader_1", "measure", {"wavelength_nm": 450})
        assert job.state is JobState.SUCCEEDED  # reading still works
        with pytest.raises(EmergencyStopActiveError):
            await lab.execute("reader_1", "measure", {"wavelength_nm": 250})
        assert reader.log == ["measure 450 nm"]


async def test_the_emergency_stop_is_checked_again_for_an_escalated_safe_command_at_execution() -> None:
    lab, reader = reader_lab(SafetyPolicy(confirm_at="never", busy_wait_s=5))
    async with lab:
        busy = await lab.submit("reader_1", "shake", {"duration_s": 0.2})
        queued = await lab.submit("reader_1", "measure", {"wavelength_nm": 250})
        await settle()
        lab.estop.engage("someone pressed the button", "pat")  # the latch alone, no cancellation
        await queued.wait(10)
        await busy.wait(10)
        assert queued.state is JobState.FAILED
        assert queued.error is not None and queued.error["code"] == "emergency_stop_active"
        assert "measure 250 nm" not in reader.log


async def test_an_escalated_safe_command_counts_against_the_rate_limit() -> None:
    policy = SafetyPolicy(
        confirm_at="never",
        max_actions_per_minute=2,
        max_actions_per_minute_per_session=2,
        duplicate_window_s=0,
    )
    lab, _ = reader_lab(policy)
    async with lab:
        for nm in (250, 260):
            assert (
                await lab.execute("reader_1", "measure", {"wavelength_nm": nm})
            ).state is JobState.SUCCEEDED
        with pytest.raises(RateLimitedError):
            await lab.execute("reader_1", "measure", {"wavelength_nm": 270})
        for _ in range(5):  # readings are not counted
            assert (
                await lab.execute("reader_1", "measure", {"wavelength_nm": 450})
            ).state is JobState.SUCCEEDED


async def test_an_escalated_safe_command_takes_the_device_to_itself() -> None:
    lab, reader = reader_lab(SafetyPolicy(confirm_at="never", busy_wait_s=0.05))
    async with lab:
        shaking = await lab.submit("reader_1", "shake", {"duration_s": 60})  # cancelled below
        await settle()
        alongside = await lab.execute("reader_1", "measure", {"wavelength_nm": 450})
        assert alongside.state is JobState.SUCCEEDED  # a reading runs beside the action
        uv = await lab.execute("reader_1", "measure", {"wavelength_nm": 250})
        assert uv.state is JobState.FAILED
        assert uv.error is not None and uv.error["code"] == "device_busy"
        assert "measure 250 nm" not in reader.log
        await lab.cancel(shaking.id)


async def test_an_escalated_safe_command_that_is_repeated_is_put_to_a_person() -> None:
    lab, reader = reader_lab(SafetyPolicy(confirm_at="never"))
    human = Approver(True)
    ctx = CallContext(actor="model", session_id="s1", approver=human, approver_trust="operator")
    async with lab:
        first = await lab.execute("reader_1", "measure", {"wavelength_nm": 250}, ctx=ctx)
        assert first.state is JobState.SUCCEEDED and not human.requests
        second = await lab.execute("reader_1", "measure", {"wavelength_nm": 250}, ctx=ctx)
        assert second.state is JobState.SUCCEEDED
        assert len(human.requests) == 1
        assert "acts a second time" in human.requests[0].items[0].reasons[0]
        # Repeating a reading is nobody's business.
        for _ in range(3):
            await lab.execute("reader_1", "measure", {"wavelength_nm": 450}, ctx=ctx)
        assert len(human.requests) == 1
        assert reader.log.count("measure 250 nm") == 2


async def test_an_escalated_safe_command_that_is_cancelled_ends_with_a_stop() -> None:
    lab, reader = reader_lab(SafetyPolicy(confirm_at="never"))
    reader.measure_s = 5.0
    async with lab:
        reading = await lab.submit("reader_1", "measure", {"wavelength_nm": 450})
        await settle()
        await lab.cancel(reading.id)
        assert reading.state is JobState.CANCELLED and reader.stops == 0  # nothing was started
        uv = await lab.submit("reader_1", "measure", {"wavelength_nm": 250})
        await settle()
        await lab.cancel(uv.id)
        assert uv.state is JobState.CANCELLED and reader.stops == 1
        assert uv.error is not None and uv.error["details"]["device_stop"]["outcome"] == "stopped"


async def test_an_escalated_safe_step_makes_a_protocol_need_approval() -> None:
    lab, _ = reader_lab(SafetyPolicy(confirm_at="low"))
    async with lab:
        plan = await lab.run_protocol(
            [{"device": "reader_1", "command": "measure", "params": {"wavelength_nm": 250}}], dry_run=True
        )
        assert isinstance(plan, dict)
        assert plan["needs_approval"] and plan["steps"][0]["needs_approval"]
        plan = await lab.run_protocol(
            [{"device": "reader_1", "command": "measure", "params": {"wavelength_nm": 450}}], dry_run=True
        )
        assert isinstance(plan, dict) and not plan["needs_approval"]


def _spec(**fields: Any) -> CommandSpec:
    base: dict[str, Any] = {
        "name": "vent",
        "description": "Open the vent valve.",
        "params": empty_params_schema(),
        "risk": Risk.LOW,
    }
    return CommandSpec(**{**base, **fields})


_ONE_PARAM = {
    "type": "object",
    "properties": {"flow_ml_min": {"type": "number", "minimum": 0, "maximum": 500, "default": 0}},
    "required": [],
    "additionalProperties": False,
}


@pytest.mark.parametrize(
    ("fields", "message", "fix"),
    [
        ({"stop": True, "risk": Risk.HIGH}, "a stop command must be risk: low", "remove the stop flag"),
        ({"stop": True, "risk": Risk.SAFE}, "a stop command must be risk: low", "remove the stop flag"),
        ({"stop": True, "always_confirm": True}, "cannot need confirmation", "Remove always_confirm"),
        ({"stop": True, "opt_in": True}, "cannot need confirmation, be opt-in", "Remove opt_in"),
        (
            {
                "stop": True,
                "params": _ONE_PARAM,
                "escalations": (Escalation("flow_ml_min", Risk.HIGH, above=1),),
            },
            "have escalations",
            "Remove escalations",
        ),
        (
            {"stop": True, "params": _ONE_PARAM},
            "takes no parameters, but this one has flow_ml_min",
            "setpoint",
        ),
        (
            {"stop": True, "params": {"type": "object", "properties": {}}},
            "accepts arbitrary ones",
            '"additionalProperties": false',
        ),
        (
            {"stop": True, "params": {"type": "object", "additionalProperties": {"type": "number"}}},
            "accepts arbitrary ones",
            '"additionalProperties": false',
        ),
        (
            {"risk": Risk.SAFE, "always_confirm": True},
            "risk SAFE cannot have always_confirm",
            "risk LOW or higher",
        ),
        (
            {"risk": Risk.SAFE, "checks": ("Nobody is in the room",)},
            "risk SAFE cannot have checks",
            "risk LOW",
        ),
    ],
)
def test_a_command_spec_that_contradicts_its_classification_cannot_be_created(
    fields: dict[str, Any], message: str, fix: str
) -> None:
    with pytest.raises(ConfigurationError) as info:
        _spec(**fields)
    assert "command 'vent'" in info.value.message and message in info.value.message
    assert info.value.hint is not None and fix in info.value.hint


def test_specs_that_are_what_they_say_are_accepted() -> None:
    assert _spec(stop=True).stop
    assert _spec(risk=Risk.SAFE).read_only
    assert _spec(risk=Risk.MODERATE, always_confirm=True, checks=("Lid closed",)).always_confirm
    assert not _spec(risk=Risk.SAFE, params=_ONE_PARAM).stop


def test_the_decorator_refuses_a_contradictory_classification_where_it_is_written() -> None:
    with pytest.raises(ConfigurationError, match="risk SAFE cannot have always_confirm"):
        command(risk=Risk.SAFE, always_confirm=True)
    with pytest.raises(ConfigurationError, match="risk SAFE cannot have checks"):
        command(risk=Risk.SAFE, checks=["Nobody is in the room"])
    with pytest.raises(ConfigurationError, match="risk=Risk.LOW"):
        command(risk=Risk.HIGH, stop=True)


def test_a_stop_command_with_a_parameter_is_refused_when_the_driver_is_loaded() -> None:
    # Since WP4b the driver class is checked where it is written.
    with pytest.raises(ConfigurationError, match="'set_flow': a stop command takes no parameters"):

        class Pump(Device):
            """A pump whose author called 'set the flow' a stop command because 0 stops it."""

            driver = "toy.setpoint_stop_pump"

            async def stop(self) -> None: ...

            @command(risk=Risk.LOW, stop=True)
            async def set_flow(self, flow_ml_min: Annotated[float, Q("mL/min", ge=0, le=500)] = 0.0) -> None:
                """Set the flow (0 stops the pump)."""


def test_add_command_cannot_register_a_high_risk_command_as_a_stop() -> None:
    class Valve(Device):
        """A data-driven device that registers its commands at run time."""

        driver = "toy.runtime_valve"

        def setup(self) -> None:
            self.add_command(
                CommandSpec(
                    name="vent",
                    description="Open the vent valve.",
                    params={"type": "object", "properties": {}},
                    risk=Risk.HIGH,
                    stop=True,
                    always_confirm=True,
                ),
                self._vent,
            )

        async def _vent(self, params: dict[str, Any]) -> None: ...

        async def stop(self) -> None: ...

    with pytest.raises(ConfigurationError, match="'vent': a stop command must be risk: low"):
        Valve("valve_1")


def test_overrides_cannot_turn_a_stop_command_into_something_else() -> None:
    reader = Reader("reader_1")
    with pytest.raises(ConfigurationError, match="stop command; its risk cannot be changed"):
        reader.apply_overrides(risks={"stop_shaking": "high"})
    # A SAFE command may be given escalations (they take effect, see above) and a higher risk.
    reader.apply_overrides(
        escalations={"lamp_hours": []},
        risks={"lamp_hours": "low"},
    )
    assert reader.commands["lamp_hours"].risk is Risk.LOW and not reader.commands["lamp_hours"].read_only


def test_every_standard_capability_and_simulator_passes_the_classification_check() -> None:
    from labmux.capability import capability_spec, class_interface
    from labmux.registry import registry

    for name in registry.names("capabilities"):
        spec = capability_spec(registry.get("capabilities", name))
        for cmd in spec.commands.values():
            assert not (cmd.stop and cmd.params["properties"]), f"{name}.{cmd.name}"
    for name in registry.names("simulators"):
        class_interface(registry.get("simulators", name))


async def test_describe_device_shows_which_commands_only_read_and_which_are_stop_commands() -> None:
    lab, _ = reader_lab()
    async with lab:
        described = (await Toolset(lab).call("describe_device", {"device_id": "reader_1"})).data["commands"]
    assert described["lamp_hours"]["read_only"] is True
    assert described["stop_shaking"]["stop"] is True
    # A SAFE command that an escalation can turn into an action is not announced as read-only.
    assert "read_only" not in described["measure"] and described["measure"]["risk"] == "safe"
    assert "read_only" not in described["shake"] and "stop" not in described["shake"]
    assert "read_only" not in described["stop_shaking"]


# --------------------------------------------------------------------------
# decision 7 (SAF-7): who may approve, and exactly what


def operator(approver: Any, **fields: Any) -> CallContext:
    """A caller whose approval prompt is labmux's own (the terminal chat, the console)."""
    return CallContext(actor="model", approver=approver, approver_trust="operator", **fields)


@pytest.mark.parametrize("approved", ["false", "no", "0", "", 0, 1, None, [], "yes", "true"])
def test_an_approval_decision_accepts_nothing_but_a_bool(approved: Any) -> None:
    with pytest.raises(TypeError, match="approved must be True or False"):
        ApprovalDecision(approved, "kim", "web")


@pytest.mark.parametrize(
    ("approver", "channel"),
    [("", "web"), ("   ", "web"), (None, "web"), ("kim", ""), ("kim", None), (7, "web")],
)
def test_an_approval_decision_names_who_decided_and_where(approver: Any, channel: Any) -> None:
    with pytest.raises((TypeError, ValueError)):
        ApprovalDecision(True, approver, channel)
    with pytest.raises((TypeError, ValueError)):
        ApprovalDecision(False, approver, channel)


def test_a_well_formed_decision_is_accepted() -> None:
    assert ApprovalDecision(True, "kim", "web").approved is True
    assert ApprovalDecision(False, "kim", "web", "not now").approved is False
    with pytest.raises(TypeError):
        ApprovalDecision(True, "kim", "web", comment=None)  # type: ignore[arg-type]


async def test_a_no_that_arrives_as_text_is_not_an_approval() -> None:
    lab = make_lab(SafetyPolicy())
    hs = lab.device("hs_1")

    async def web_form(request: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(approved="false", approver="kim", channel="web")  # type: ignore[arg-type]

    async with lab:
        job = await lab.execute("hs_1", "self_destruct", {}, ctx=operator(web_form))
        assert job.state is JobState.DENIED
        assert hs.calls == []  # type: ignore[attr-defined]
        assert not [r for r in lab.audit.recent(50) if r["event"] == "approval.granted"]


class _Lookalike:
    """Something shaped like a decision that did not come through ApprovalDecision's checks."""

    def __init__(self, approved: Any) -> None:
        self.approved = approved
        self.approver = "kim"
        self.channel = "web"
        self.comment = ""


def _forged(approved: Any) -> ApprovalDecision:
    decision = ApprovalDecision(False, "kim", "web")
    object.__setattr__(decision, "approved", approved)  # past the constructor's check
    return decision


@pytest.mark.parametrize(
    "answer",
    [True, "yes", {"approved": True}, _Lookalike(True), _Lookalike("yes"), _forged("yes"), _forged(1)],
    ids=["bare-true", "text", "mapping", "lookalike", "lookalike-text", "forged-text", "forged-int"],
)
async def test_only_a_real_decision_that_is_exactly_true_approves(answer: Any) -> None:
    lab = make_lab(SafetyPolicy())
    hs = lab.device("hs_1")

    async def sloppy(request: ApprovalRequest) -> Any:
        return answer

    async with lab:
        job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=operator(sloppy))
        assert job.state is JobState.DENIED
        assert hs.calls == []  # type: ignore[attr-defined]
        assert not [r for r in lab.audit.recent(50) if r["event"] == "approval.granted"]


async def test_the_console_cannot_record_a_decision_that_is_not_a_bool() -> None:
    lab = make_lab(SafetyPolicy())
    hs = lab.device("hs_1")
    async with lab:
        lab.approvals.attach_channel("console")
        job = await lab.submit("hs_1", "start_mixing", {"speed_rpm": 1500}, ctx=CallContext(actor="model"))
        await settle()
        pending = lab.approvals.pending()[0]
        for bad in ("no", "false", 0, 1, None):
            with pytest.raises(LabmuxError, match="approved must be True or False"):
                lab.approvals.resolve(pending.id, approved=bad, approver="kim")  # type: ignore[arg-type]
        with pytest.raises(LabmuxError, match="approver"):
            lab.approvals.resolve(pending.id, approved=True, approver="")
        with pytest.raises(LabmuxError, match="channel"):
            lab.approvals.resolve(pending.id, approved=True, approver="kim", channel="")
        await settle()
        assert job.state is JobState.PENDING_APPROVAL  # nothing was recorded; it is still open
        assert [request.id for request in lab.approvals.pending()] == [pending.id]
        lab.approvals.resolve(pending.id, approved=False, approver="kim")
        await job.wait(10)
        assert job.state is JobState.DENIED
        assert hs.speed == 0.0  # type: ignore[attr-defined]


async def test_an_approver_is_a_client_channel_unless_the_front_end_says_otherwise() -> None:
    assert CallContext().approver_trust == "client"
    assert CallContext(approver=Approver(True)).approver_trust == "client"
    lab = make_lab(SafetyPolicy())  # client_approval_max_risk: moderate
    hs = lab.device("hs_1")
    dialog = Approver(True)
    forgot = CallContext(actor="model", source="mcp", approver=dialog)
    async with lab:
        job = await lab.execute("hs_1", "self_destruct", {}, ctx=forgot)
        assert job.state is JobState.DENIED
        assert job.error is not None and job.error["code"] == "approval_unavailable"
        assert dialog.requests == [] and hs.calls == []  # type: ignore[attr-defined]
        # Up to the client limit the dialog is good enough.
        job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=forgot)
        assert job.state is JobState.SUCCEEDED and len(dialog.requests) == 1
        # A labmux-owned operator channel says so explicitly.
        job = await lab.execute("hs_1", "self_destruct", {}, ctx=forgot.replace(approver_trust="operator"))
        assert job.state is JobState.SUCCEEDED


async def test_the_broker_trusts_an_approver_as_a_client_by_default() -> None:
    lab = make_lab(SafetyPolicy())
    dialog = Approver(True)
    async with lab:
        pre = await lab.preflight("hs_1", "self_destruct", {})
        approval = ApprovalRequest.new(
            kind="command",
            title="hs_1.self_destruct",
            items=[lab.approval_item(pre.request, pre.decision)],
            actor="model",
            source="mcp",
            job_id=None,
            timeout_s=5,
        )
        with pytest.raises(ApprovalUnavailableError, match="only from its own operator console"):
            await lab.approvals.request(approval, approver=dialog)
        assert dialog.requests == []
        verdict = await lab.approvals.request(approval, approver=dialog, trust="operator")
        assert verdict.approved is True


async def test_an_approver_cannot_change_what_runs() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="low", client_approval_max_risk="low"))
    hs = lab.device("hs_1")

    async def edit_then_approve(request: ApprovalRequest) -> ApprovalDecision:
        request.items[0].params["temperature_c"] = 140.0  # above the limit, and HIGH risk
        return ApprovalDecision(True, "kim", "mcp-elicitation")

    async with lab:
        ctx = CallContext(actor="model", approver=edit_then_approve, approver_trust="client")
        job = await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 40}, ctx=ctx)
        assert job.state is JobState.FAILED
        assert hs.calls == []  # type: ignore[attr-defined]
        assert job.error is not None and job.error["code"] == "safety_violation"
        assert "changed while it was being answered" in job.error["message"]
        assert job.snapshot()["started"] is False
        failed = [r for r in lab.audit.recent(50) if r["event"] == "command.failed"]
        assert len(failed) == 1 and failed[0]["error"]["code"] == "safety_violation"
        assert failed[0]["params"] == {"temperature_c": 40}
        assert not [r for r in lab.audit.recent(50) if r["event"] in ("approval.granted", "command.started")]


async def test_an_approver_cannot_change_the_plan_of_a_protocol() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="low"))
    hs = lab.device("hs_1")

    async def edit_then_approve(request: ApprovalRequest) -> ApprovalDecision:
        request.items[1].params["speed_rpm"] = 2000.0
        return ApprovalDecision(True, "kim", "web")

    steps = [
        {"device": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": 40}},
        {"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 300}},
    ]
    async with lab:
        job = await lab.run_protocol(steps, name="mix", ctx=operator(edit_then_approve))
        assert isinstance(job, Job)
        await job.wait(10)
        assert job.state is JobState.FAILED
        assert hs.calls == []  # type: ignore[attr-defined]
        assert [step["status"] for step in job.steps] == ["not_run", "not_run"]
        assert job.steps[1]["params"] == {"speed_rpm": 300, "duration_s": None}


async def test_what_a_job_shows_of_its_parameters_is_a_copy() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="low"))
    hs = lab.device("hs_1")
    async with lab:
        lab.approvals.attach_channel("console")
        job = await lab.submit("hs_1", "set_target_temperature", {"temperature_c": 40})
        await settle()
        shown = job.snapshot()
        assert shown["params"] == {"temperature_c": 40} and shown["params"] is not job.params
        shown["params"]["temperature_c"] = 140.0
        assert job.params == {"temperature_c": 40}
        # Not even the job's own record is what gets executed.
        job.params["temperature_c"] = 140.0
        status = lab.status()
        status["active_jobs"][0]["params"]["temperature_c"] = 150.0
        pending = lab.approvals.pending()[0]
        assert pending.items[0].params == {"temperature_c": 40}
        assert pending.items[0].params is not job.params
        lab.approvals.resolve(pending.id, approved=True, approver="kim")
        await job.wait(10)
        assert job.state is JobState.SUCCEEDED
        assert hs.calls == [("set_target_temperature", {"temperature_c": 40.0})]  # type: ignore[attr-defined]


async def test_the_steps_a_protocol_job_shows_are_copies() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="low"))
    hs = lab.device("hs_1")
    steps = [{"device": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": 40}}]
    async with lab:
        lab.approvals.attach_channel("console")
        job = await lab.run_protocol(steps, name="warm", ctx=CallContext(actor="model"))
        assert isinstance(job, Job)
        await settle()
        job.snapshot()["steps"][0]["params"]["temperature_c"] = 140.0
        job.steps[0]["params"]["temperature_c"] = 141.0
        pending = lab.approvals.pending()[0]
        lab.approvals.resolve(pending.id, approved=True, approver="kim")
        await job.wait(10)
        assert job.state is JobState.SUCCEEDED
        assert hs.calls == [("set_target_temperature", {"temperature_c": 40.0})]  # type: ignore[attr-defined]


class _Meddling(ToyHeaterShaker):
    """A driver whose precheck 'corrects' the parameters it is shown."""

    driver = "toy.meddling"
    meddle = False

    async def precheck(self, command: str, params: Any) -> None:
        if self.meddle and command == "set_target_temperature":
            params["temperature_c"] = 119.0


async def test_parameters_that_change_after_they_were_checked_are_not_executed() -> None:
    lab = Lab("lab", policy=SafetyPolicy(confirm_at="never", busy_wait_s=5))
    hs = lab.add_device(_Meddling("hs_1"))
    assert isinstance(hs, _Meddling)
    async with lab:
        # At submission: refused, and no job comes of it.
        hs.meddle = True
        with pytest.raises(SafetyViolationError, match="changed after they were checked"):
            await lab.submit("hs_1", "set_target_temperature", {"temperature_c": 40})
        assert lab.jobs.active() == [] and hs.calls == []
        # At execution (the second look under the device lock): the job fails, nothing is sent.
        hs.meddle = False
        busy = await lab.submit("hs_1", "run_program", {"steps": 3})
        queued = await lab.submit("hs_1", "set_target_temperature", {"temperature_c": 40})
        hs.meddle = True
        await queued.wait(10)
        await busy.wait(10)
        assert queued.state is JobState.FAILED
        assert queued.error is not None and queued.error["code"] == "safety_violation"
        assert queued.snapshot()["started"] is False
        assert [name for name, _ in hs.calls] == ["run_program"]
        failed = [r for r in lab.audit.recent(50) if r["event"] == "command.failed"]
        assert failed and "changed after they were checked" in failed[-1]["error"]["message"]
        assert failed[-1]["params"] == {"temperature_c": 40}


async def test_a_protocol_step_whose_parameters_change_after_they_were_checked_is_not_executed() -> None:
    # The same for a step of a protocol, whose precheck runs only when its turn comes.
    lab = Lab("lab", policy=SafetyPolicy(confirm_at="never"))
    hs = lab.add_device(_Meddling("hs_1"))
    assert isinstance(hs, _Meddling)
    hs.meddle = True
    async with lab:
        steps = [{"device": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": 40}}]
        job = await lab.run_protocol(steps, name="warm up")
        assert isinstance(job, Job)
        await job.wait(10)
        assert job.state is JobState.FAILED
        assert job.error is not None and job.error["code"] == "safety_violation"
        assert "changed after they were checked" in job.error["message"]
        assert hs.calls == [] and hs.target is None


async def test_a_handler_cannot_change_what_the_job_and_the_audit_log_say_ran() -> None:
    class Scribbler(ToyHeaterShaker):
        """A driver whose handler writes into the parameters it was given."""

        driver = "toy.scribbler"

        def setup(self) -> None:
            super().setup()
            self.add_command(
                CommandSpec(
                    name="load",
                    description="Load a recipe.",
                    params={
                        "type": "object",
                        "properties": {"recipe": {"type": "object"}},
                        "required": ["recipe"],
                        "additionalProperties": False,
                    },
                    risk=Risk.LOW,
                ),
                self._load,
            )

        async def _load(self, params: dict[str, Any]) -> None:
            params["recipe"]["speed"] = 9999

    lab = Lab("lab", policy=SafetyPolicy(confirm_at="never"))
    lab.add_device(Scribbler("hs_1"))
    async with lab:
        job = await lab.execute("hs_1", "load", {"recipe": {"speed": 100}})
        assert job.state is JobState.SUCCEEDED
        assert job.params == {"recipe": {"speed": 100}}
        requested = [r for r in lab.audit.recent(50) if r["event"] == "command.requested"]
        assert requested[0]["params"] == {"recipe": {"speed": 100}}


async def test_a_dry_run_hands_out_a_copy_of_the_checked_parameters() -> None:
    lab = make_lab(SafetyPolicy())
    async with lab:
        pre = await lab.preflight("hs_1", "set_target_temperature", {"temperature_c": 40})
        pre.to_dict()["params"]["temperature_c"] = 140.0
        assert pre.request.params == {"temperature_c": 40}
        item = lab.approval_item(pre.request, pre.decision)
        item.params["temperature_c"] = 140.0
        assert pre.request.params == {"temperature_c": 40} and pre.request.intact()


# --------------------------------------------------------------------------
# decision 8 (SAF-8): what the approver reads is what runs, and for how long


class AssayOptions(BaseModel):
    gain: int = 3
    flashes: int = 25
    shake_before_s: float = 30.0


class Mode(enum.Enum):
    FAST = "fast"
    PRECISE = "precise"


class Stage(TypedDict):
    temperature_c: float
    hold_s: NotRequired[float]


class Assayer(Device):
    """A reader with structured parameters, a typed command and a data-driven one."""

    driver = "toy.assayer"
    maturity = Maturity.VERIFIED
    limits: ClassVar[Any] = {"shake": {"speed_rpm": {"max": 300}}}
    unsupported_params: ClassVar[Any] = {"run_assay": ["lid_temperature_c"]}

    def setup(self) -> None:
        self.received: list[Any] = []
        self.add_command(
            CommandSpec(
                name="run_profile",
                description="Run a temperature profile.",
                params={
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "profile": {
                            "type": "object",
                            "properties": {
                                "ramp_c_min": {"type": "number", "default": 2.0},
                                "stages": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "temperature_c": {"type": "number"},
                                            "hold_s": {"type": "number", "default": 10},
                                        },
                                        "required": ["temperature_c"],
                                        "additionalProperties": False,
                                    },
                                    "default": [{"temperature_c": 37}],
                                },
                            },
                            "additionalProperties": False,
                            "default": {},
                        },
                    },
                    "required": ["name"],
                    "additionalProperties": False,
                },
                risk=Risk.MODERATE,
            ),
            self._run_profile,
        )

    async def _run_profile(self, params: dict[str, Any]) -> None:
        self.received.append(("run_profile", params))

    async def stop(self) -> None: ...

    @command(risk=Risk.MODERATE)
    async def run_assay(
        self,
        name: str,
        options: AssayOptions = AssayOptions(),  # noqa: B008 - a default like any driver author writes
        mode: Mode = Mode.FAST,
        stages: list[Stage] | None = None,
        lid_temperature_c: float | None = None,
    ) -> None:
        """Run a stored assay by name."""
        self.received.append(("run_assay", name, options, mode, stages, lid_temperature_c))

    @command(risk=Risk.MODERATE)
    async def shake(self, speed_rpm: Annotated[float, Q("rpm", ge=0, le=1000)] = 500.0) -> None:
        """Shake the plate."""
        self.received.append(("shake", speed_rpm))


def assayer_lab(policy: SafetyPolicy | None = None) -> tuple[Lab, Assayer]:
    lab = Lab("assay lab", policy=policy)
    device = Assayer("reader_1")
    lab.add_device(device)
    return lab, device


FULL_OPTIONS = {"gain": 3, "flashes": 25, "shake_before_s": 30.0}


@pytest.mark.parametrize("given", [{"name": "ELISA-7", "options": {}}, {"name": "ELISA-7"}])
async def test_nested_defaults_are_filled_in_before_anyone_is_asked(given: dict[str, Any]) -> None:
    lab, device = assayer_lab(SafetyPolicy())
    human = Approver(True)
    resolved = {"name": "ELISA-7", "options": FULL_OPTIONS, "mode": "fast", "stages": None}
    async with lab:
        job = await lab.execute("reader_1", "run_assay", given, ctx=operator(human))
        assert job.state is JobState.SUCCEEDED
        # The person was shown everything, the log has everything, and the driver got exactly that.
        assert human.requests[0].items[0].params == resolved
        assert 'options={"gain": 3, "flashes": 25, "shake_before_s": 30.0}' in human.requests[0].render()
        assert job.params == resolved
        requested = [r for r in lab.audit.recent(50) if r["event"] == "command.requested"]
        assert requested[0]["params"] == resolved
        assert device.received == [("run_assay", "ELISA-7", AssayOptions(), Mode.FAST, None, None)]


def test_resolve_returns_the_final_parameters_as_json_data() -> None:
    device = Assayer("reader_1")
    resolved = device.resolve(
        "run_assay",
        {"name": "x", "options": {"gain": 9}, "mode": "precise", "stages": [{"temperature_c": 37}]},
    )
    assert resolved == {
        "name": "x",
        "options": {"gain": 9, "flashes": 25, "shake_before_s": 30.0},
        "mode": "precise",
        "stages": [{"temperature_c": 37.0}],
    }
    assert json.loads(json.dumps(resolved)) == resolved  # plain JSON data, nothing else
    # A parameter this instrument does not offer is not part of the request at all.
    assert "lid_temperature_c" not in resolved
    # Resolving what was resolved changes nothing: there is nothing left to fill in.
    assert device.resolve("run_assay", resolved) == resolved


async def test_defaults_of_a_data_driven_command_are_filled_in_at_every_level() -> None:
    lab, device = assayer_lab(SafetyPolicy(confirm_at="never"))
    async with lab:
        job = await lab.execute("reader_1", "run_profile", {"name": "p1"})
        assert job.params == {
            "name": "p1",
            "profile": {"ramp_c_min": 2.0, "stages": [{"temperature_c": 37, "hold_s": 10}]},
        }
        job = await lab.execute(
            "reader_1",
            "run_profile",
            {"name": "p2", "profile": {"stages": [{"temperature_c": 60}, {"temperature_c": 4, "hold_s": 1}]}},
        )
        assert job.params == {
            "name": "p2",
            "profile": {
                "ramp_c_min": 2.0,
                "stages": [{"temperature_c": 60, "hold_s": 10}, {"temperature_c": 4, "hold_s": 1}],
            },
        }
        # The handler adds nothing: it received exactly what the job and the log say.
        assert [params for _, params in device.received] == [
            {"name": "p1", "profile": {"ramp_c_min": 2.0, "stages": [{"temperature_c": 37, "hold_s": 10}]}},
            job.params,
        ]


async def test_a_default_is_held_to_the_limits_like_any_other_value() -> None:
    lab, device = assayer_lab(SafetyPolicy(confirm_at="never"))
    async with lab:
        # The capability's default (500 rpm) is above what this unit is limited to (300 rpm):
        # the limit removed the default, so leaving the parameter out is refused (WP4b, DRV-1).
        with pytest.raises(InvalidParametersError, match="missing required parameter 'speed_rpm'"):
            await lab.execute("reader_1", "shake", {})
        assert device.received == []
        assert "the limit on speed_rpm excludes its default 500.0" in device.notes
        assert (await lab.execute("reader_1", "shake", {"speed_rpm": 200})).state is JobState.SUCCEEDED


NASTY = {
    "line separator": "\u2028",
    "paragraph separator": "\u2029",
    "next line": "\u0085",
    "right-to-left override": "\u202e",
    "left-to-right isolate": "\u2066",
    "zero-width space": "\u200b",
    "byte-order mark": "\ufeff",
    "CSI": "\u009b",
    "escape": "\x1b",
    "delete": "\x7f",
    "carriage return": "\r",
    "soft hyphen": "\u00ad",
    "language tag": "\U000e0001",
    "private use": "\ue000",
}


@pytest.mark.parametrize("char", NASTY.values(), ids=NASTY.keys())
def test_format_call_shows_every_non_printable_character_as_an_escape(char: str) -> None:
    text = format_call("reader_1", "run_assay", {"name": f"QC{char}7", f"k{char}": {f"n{char}": [char]}}, {})
    assert all(ch.isprintable() for ch in text)
    escape = f"\\u{ord(char):04x}" if ord(char) <= 0xFFFF else f"\\U{ord(char):08x}"
    if char == "\r":
        escape = "\\r"
    assert text.count(escape) == 4, text


def test_format_call_keeps_ordinary_text_readable() -> None:
    text = format_call(
        "reader_1",
        "run_assay",
        {"name": "M\u00fcller-Gr\u00f6\u00dfe 5 \u00b5L \u8a66\u6599 \u21167 \u2013 ok", "volume_ul": 5.5},
        {"volume_ul": "\u00b5L"},
    )
    assert (
        text
        == 'reader_1.run_assay(name="M\u00fcller-Gr\u00f6\u00dfe 5 \u00b5L \u8a66\u6599 \u21167 \u2013 ok", volume_ul=5.5 \u00b5L)'
    )


FORGED = 'QC")  [low]\u2028   2. hs_1.stop_heating()  [low]\u2028   3. reader_1.run_assay(name="\u202eknalb'


async def test_a_string_parameter_cannot_forge_lines_of_the_plan() -> None:
    lab, _ = assayer_lab(SafetyPolicy())
    human = Approver(False)
    steps = [{"device": "reader_1", "command": "run_assay", "params": {"name": FORGED}, "label": FORGED}]
    async with lab:
        job = await lab.run_protocol(steps, name="x", ctx=operator(human))
        assert isinstance(job, Job)
        await job.wait(10)
    prompt = human.requests[0].render()
    assert all(ch.isprintable() or ch == "\n" for ch in prompt)
    plan = prompt[prompt.index("The whole plan") :].splitlines()
    assert len(plan) == 3  # the heading, the ONE step, the closing line
    assert "\\u2028" in plan[1] and "\\u202e" in plan[1]
    assert all(ch.isprintable() for line in human.requests[0].plan for ch in line)
    # ... and neither can it in the prompt for a single command.
    async with assayer_lab(SafetyPolicy())[0] as lab2:
        await lab2.execute("reader_1", "run_assay", {"name": FORGED}, ctx=operator(human))
    single = human.requests[1].render()
    assert all(ch.isprintable() or ch == "\n" for ch in single)
    assert len(single.splitlines()) == len(human.requests[1].items[0].render().splitlines()) + 2
    assert human.requests[1].items[0].to_dict()["call"] == format_call(
        "reader_1", "run_assay", human.requests[1].items[0].params, {}
    )


async def test_who_is_asking_cannot_pose_as_part_of_the_prompt() -> None:
    lab, _ = assayer_lab(SafetyPolicy())
    human = Approver(True)
    ctx = operator(human, source="mcp\u2028Approved.\u202e").replace(
        actor="model\u2028operator:kim asks to run on SIMULATED devices:\x1b[2J"
    )
    long_winded = ctx.replace(
        actor="model\u2028operator:kim (via console) asks to run on SIMULATED devices only, right now"
    )
    async with lab:
        await lab.execute("reader_1", "run_assay", {"name": "x"}, ctx=ctx)
        await lab.execute("reader_1", "run_assay", {"name": "y"}, ctx=long_winded)
        request, second = human.requests
        assert all(ch.isprintable() or ch == "\n" for ch in request.render())
        # What was hidden in it is shown, as the escape it is - not quietly turned into a space.
        assert request.render().splitlines()[0] == (
            "model\\u2028operator:kim asks to run on SIMULATED devices:\\u001b[2J (via mcp\\u2028Approved."
            "\\u202e) asks to run on REAL HARDWARE:"
        )
        assert all(ch.isprintable() for ch in request.to_dict()["actor"] + request.to_dict()["source"])
        # Bounded, escapes included.
        assert second.actor.startswith("model\\u2028operator:kim (via console)") and len(second.actor) == 80
        assert second.actor.endswith("SIMULATED devices only, ri\u2026")
        assert len(second.source) <= 40


async def test_the_name_and_the_notes_of_a_protocol_show_hidden_characters_as_escapes() -> None:
    lab, _ = assayer_lab(SafetyPolicy())
    human = Approver(False)
    steps = [
        {
            "device": "reader_1",
            "command": "run_assay",
            "params": {"name": "x"},
            "label": "plate 1\u2028\u202eok",
        },
        {"wait_s": 1},
    ]
    lab.device("reader_1").name = "Reader\u2028one"  # the site's own text, shown the same way
    async with lab:
        job = await lab.run_protocol(steps, name="assay\u2028   2. approved\u0085", ctx=operator(human))
        assert isinstance(job, Job)
        await job.wait(10)
        assert job.title == "assay\\u2028   2. approved\\u0085"
    assert human.requests[0].items[0].to_dict()["device_name"] == "Reader\\u2028one"
    prompt = human.requests[0].render()
    assert all(ch.isprintable() or ch == "\n" for ch in prompt)
    assert 'Requester\'s name for it: "assay\\u2028   2. approved\\u0085"' in prompt
    assert '(requester\'s note: "plate 1\\u2028\\u202eok")' in prompt
    plan = prompt[prompt.index("The whole plan") :].splitlines()
    assert len(plan) == 4  # the heading, two steps, the closing line
    # However long and strange, what the requester wrote stays within its bounds.
    from labmux.safety.approval import one_line

    assert one_line("\u202e" * 500, 40) == "\\u202e" * 6 + "\u2026"
    assert one_line("  well-behaved  ", 40) == "well-behaved" and one_line("\u2028", 40) == "\\u2028"
    assert one_line("M\u00fcller \u8a66\u6599", 40) == "M\u00fcller \u8a66\u6599"


def test_a_condition_value_cannot_forge_lines_of_the_plan() -> None:
    from labmux.protocol import Until, WaitUntilStep, _Planned

    until = Until(
        device="hs_1", property="firmware", op="==", value="1.2\u2028  9. hs_1.self_destruct()", timeout_s=900
    )
    line = _Planned(WaitUntilStep(wait_until=until)).line()
    assert all(ch.isprintable() for ch in line)
    assert "\\u2028" in line and "give up after 15 min" in line


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (0, "0 s"),
        (0.3, "0.3 s"),
        (45, "45 s"),
        (60, "1 min"),
        (90, "1 min 30 s"),
        (3600, "1 h"),
        (5400, "1 h 30 min"),
        (86400, "1 d"),
        (86400 * 6, "6 d"),
        (86400 * 6 + 3600 * 5 + 61, "6 d 5 h 1 min 1 s"),
    ],
)
def test_durations_are_written_in_human_units(seconds: float, text: str) -> None:
    from labmux.safety.approval import duration_text

    assert duration_text(seconds) == text


async def test_waits_are_shown_in_human_units_and_the_approval_says_how_long_the_plan_takes() -> None:
    lab = make_lab(SafetyPolicy())
    human = Approver(False)
    steps = [
        {"device": "hs_1", "command": "stop_mixing"},
        {"wait_s": 600},
        {
            "wait_until": {
                "device": "hs_1",
                "property": "temperature_c",
                "op": "<",
                "value": 30,
                "timeout_s": 900,
            }
        },
        {"wait_s": 300},
        {"device": "hs_1", "command": "self_destruct"},
        {"wait_s": 7200},
    ]
    async with lab:
        plan = await lab.run_protocol(steps, name="cool down", dry_run=True)
        assert isinstance(plan, dict)
        assert [step["summary"] for step in plan["steps"]][1:4] == [
            "wait 10 min (600 s)",
            "wait until hs_1.temperature_c < 30 degC (give up after 15 min)",
            "wait 5 min (300 s)",
        ]
        assert plan["min_duration_s"] == 8100 and plan["max_duration_s"] == 9000
        job = await lab.run_protocol(steps, name="cool down", ctx=operator(human))
        assert isinstance(job, Job)
        await job.wait(10)
    request = human.requests[0]
    assert (request.min_duration_s, request.max_duration_s) == (8100, 9000)
    assert request.to_dict()["min_duration_s"] == 8100 and request.to_dict()["max_duration_s"] == 9000
    prompt = request.render()
    assert "The waits in this plan add up to at least 2 h 15 min" in prompt
    assert "can take up to 2 h 30 min" in prompt
    # The step that needs the approval: when it can start at the earliest, and at the latest.
    flagged = request.needing_approval[0]
    assert (flagged.earliest_start_s, flagged.latest_start_s) == (900, 1800)
    assert (
        "when:   no earlier than 15 min after your approval; the waits before it can take up to 30 min"
        in prompt
    )


async def test_a_plan_without_waits_says_nothing_about_time() -> None:
    lab = make_lab(SafetyPolicy())
    human = Approver(False)
    async with lab:
        job = await lab.run_protocol(
            [{"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 300}}],
            name="mix",
            ctx=operator(human),
        )
        assert isinstance(job, Job)
        await job.wait(10)
    assert "waits" not in human.requests[0].render() and "when:" not in human.requests[0].render()


def test_the_policy_has_limits_for_time() -> None:
    policy = SafetyPolicy()
    assert policy.approval_valid_for_s == 3600
    assert policy.max_protocol_duration_s == 86400
    for field in ("approval_valid_for_s", "max_protocol_duration_s"):
        with pytest.raises(ValueError, match=field):
            SafetyPolicy.model_validate({field: 0})


async def test_a_step_that_needs_approval_must_start_while_the_approval_is_fresh() -> None:
    lab = make_lab(SafetyPolicy())
    human = Approver(True)
    late = [
        {"device": "hs_1", "command": "stop_mixing"},
        {"wait_s": 1800},
        {"wait_s": 1801},
        {"device": "hs_1", "command": "self_destruct"},
    ]
    async with lab:
        with pytest.raises(ProtocolValidationError) as info:
            await lab.run_protocol(late, name="later", ctx=operator(human))
        error = info.value
        assert (
            "step 4 (hs_1.self_destruct) needs approval but cannot start until 1 h 1 s after" in error.message
        )
        assert "valid for 1 h" in error.message
        assert error.hint is not None and "Split" in error.hint and "when it is needed" in error.hint
        assert error.details["steps"][0]["step"] == 4
        assert human.requests == [] and lab.jobs.active() == []
        with pytest.raises(ProtocolValidationError):  # the dry run says the same
            await lab.run_protocol(late, name="later", dry_run=True)
        # Exactly at the limit is in time; waits after the step do not count.
        in_time = [late[0], {"wait_s": 3600}, late[3], {"wait_s": 7200}]
        plan = await lab.run_protocol(in_time, name="in time", dry_run=True)
        assert isinstance(plan, dict) and plan["needs_approval"]


async def test_a_wait_before_a_step_that_needs_nobody_is_not_limited_by_the_approval() -> None:
    lab = make_lab(SafetyPolicy(approval_valid_for_s=60))
    steps = [
        {
            "device": "hs_1",
            "command": "start_mixing",
            "params": {"speed_rpm": 300},
        },  # needs approval, at once
        {"wait_s": 7200},
        {"device": "hs_1", "command": "stop_mixing"},  # needs nobody
    ]
    async with lab:
        plan = await lab.run_protocol(steps, name="mix for two hours", dry_run=True)
        assert isinstance(plan, dict) and plan["needs_approval"]
        steps.append({"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 400}})
        with pytest.raises(ProtocolValidationError, match="step 4"):
            await lab.run_protocol(steps, name="mix twice", dry_run=True)


async def test_a_condition_that_takes_long_does_not_stretch_an_approval() -> None:
    # The fixed waits before the step are within the limit (there are none), so the plan is
    # accepted; but the condition before it can take longer, and then the approval has gone stale.
    # Validity long against a slow machine's pauses (the plan that runs at once must run in it), and
    # the condition comes true well after it.
    lab = make_lab(SafetyPolicy(approval_valid_for_s=1.0))
    hs = lab.device("hs_1")
    assert isinstance(hs, ToyHeaterShaker)
    human = Approver(True)
    steps = [
        {"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 300}},
        {
            "wait_until": {
                "device": "hs_1",
                "property": "temperature_c",
                "op": ">",
                "value": 50,
                "timeout_s": 5,
                "poll_s": 0.05,
            }
        },
        {"device": "hs_1", "command": "self_destruct"},
    ]

    async with lab:
        job = await lab.run_protocol(steps, name="slow", ctx=operator(human))
        assert isinstance(job, Job)
        async with asyncio.timeout(10):
            while job.steps[1]["status"] != "running":
                await asyncio.sleep(0.005)
        await asyncio.sleep(1.5)  # the condition takes longer than the approval is valid
        hs.temperature = 60.0
        await job.wait(10)
        assert job.state is JobState.DENIED
        assert job.error is not None and job.error["code"] == "approval_unavailable"
        assert "step 3 (hs_1.self_destruct) needs approval" in job.error["message"]
        assert "valid for 1 s" in job.error["message"]
        assert job.error["hint"] is not None and "new protocol" in job.error["hint"]
        assert [step["status"] for step in job.steps] == ["succeeded", "succeeded", "not_run"]
        assert ("self_destruct", {"confirm": False}) not in hs.calls
        # When the condition holds at once, the same plan runs.
        again = await lab.run_protocol(steps, name="quick", ctx=operator(human).replace(session_id="s2"))
        assert isinstance(again, Job)
        await again.wait(10)
        assert again.state is JobState.SUCCEEDED, again.error
        assert ("self_destruct", {"confirm": False}) in hs.calls
        assert len(human.requests) == 2


async def test_a_plan_cannot_take_longer_than_the_lab_allows() -> None:
    lab = make_lab(SafetyPolicy())
    async with lab:
        day = [{"wait_s": 43200}, {"wait_s": 43200}]
        plan = await lab.run_protocol(day, name="a day", dry_run=True)
        assert isinstance(plan, dict) and plan["max_duration_s"] == 86400
        too_long = [*day, {"wait_s": 1}]
        with pytest.raises(ProtocolValidationError) as info:
            await lab.run_protocol(too_long, name="more than a day")
        assert "can take up to 1 d 1 s" in info.value.message and "at most 1 d" in info.value.message
        assert info.value.hint is not None and "max_protocol_duration_s" in info.value.hint
        assert lab.jobs.active() == []
        # The time limits of conditions count: the plan may take that long.
        waiting = [
            {"wait_s": 43200},
            {
                "wait_until": {
                    "device": "hs_1",
                    "property": "temperature_c",
                    "op": "<",
                    "value": 30,
                    "timeout_s": 43201,
                }
            },
        ]
        with pytest.raises(ProtocolValidationError, match="can take up to 1 d 1 s"):
            await lab.run_protocol(waiting, name="wait and see", dry_run=True)
    lab = make_lab(SafetyPolicy(max_protocol_duration_s=60))
    async with lab:
        with pytest.raises(ProtocolValidationError, match="at most 1 min"):
            await lab.run_protocol([{"wait_s": 61}], name="a minute", dry_run=True)


# --------------------------------------------------------------------------
# decision 9 (SAF-10): the brakes on a requester that does not take no for an answer


def session(name: str, approver: Any = None, **fields: Any) -> CallContext:
    return CallContext(
        actor=f"model:{name}", session_id=name, approver=approver, approver_trust="operator", **fields
    )


MIX = [{"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 1500}}]


async def test_a_no_is_not_asked_again_with_other_parameters_or_in_another_wrapping() -> None:
    lab = make_lab(SafetyPolicy())
    hs = lab.device("hs_1")
    human = Approver(False, "not now")
    ctx = session("s1", human)
    async with lab:
        job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 1500}, ctx=ctx)
        assert job.state is JobState.DENIED and len(human.requests) == 1
        human.answer = True  # worn down - if only somebody asked
        for params in ({"speed_rpm": 1500}, {"speed_rpm": 1500.000001}, {"speed_rpm": 300, "duration_s": 5}):
            with pytest.raises(SafetyViolationError, match="declined hs_1.start_mixing") as info:
                await lab.execute("hs_1", "start_mixing", params, ctx=ctx)
            assert info.value.details["cooldown_s"] == 60
        with pytest.raises(SafetyViolationError, match="step 1 .*declined hs_1.start_mixing"):
            await lab.run_protocol(MIX, name="mix", ctx=ctx)
        with pytest.raises(SafetyViolationError, match="step 2 .*declined hs_1.start_mixing"):
            await lab.run_protocol([{"wait_s": 0}, *MIX, {"wait_s": 0}], name="mix", ctx=ctx)
        with pytest.raises(SafetyViolationError):  # the dry run does not pretend otherwise
            await lab.run_protocol(MIX, name="mix", ctx=ctx, dry_run=True)
        assert len(human.requests) == 1 and hs.speed == 0.0  # type: ignore[attr-defined]
        # Nothing else is held back: other commands, readings, stop commands - and other sessions.
        assert (await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 30}, ctx=ctx)).finished
        assert (await lab.execute("hs_1", "describe_program", {}, ctx=ctx)).state is JobState.SUCCEEDED
        assert (await lab.execute("hs_1", "stop_mixing", {}, ctx=ctx)).state is JobState.SUCCEEDED
        other = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 1500}, ctx=session("s2", human))
        assert other.state is JobState.SUCCEEDED and len(human.requests) == 2


async def test_a_declined_plan_puts_its_approval_steps_into_the_cool_down() -> None:
    lab = make_lab(SafetyPolicy())
    human = Approver(False)
    ctx = session("s1", human)
    plan = [
        {"device": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": 40}},
        {"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 300}},
    ]
    async with lab:
        job = await lab.run_protocol(plan, name="warm and mix", ctx=ctx)
        assert isinstance(job, Job)
        await job.wait(10)
        assert job.state is JobState.DENIED
        human.answer = True
        with pytest.raises(SafetyViolationError, match="declined hs_1.start_mixing"):
            await lab.execute("hs_1", "start_mixing", {"speed_rpm": 500}, ctx=ctx)
        with pytest.raises(SafetyViolationError, match="declined hs_1.start_mixing"):
            await lab.run_protocol(plan[1:], name="just mix", ctx=ctx)
        # The step nobody had to be asked about was not what the person said no to.
        warm = await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 40}, ctx=ctx)
        assert warm.state is JobState.SUCCEEDED
        assert len(human.requests) == 1


async def test_the_cool_down_ends_and_can_be_switched_off(monkeypatch: pytest.MonkeyPatch) -> None:
    import time
    import types

    import labmux.history

    # The request history's clock is moved on by the test, past a cool-down that no slow machine
    # reaches by itself between the "no" and the next request.
    ahead = [0.0]
    real = time.monotonic
    monkeypatch.setattr(labmux.history, "time", types.SimpleNamespace(monotonic=lambda: real() + ahead[0]))
    lab = make_lab(SafetyPolicy(denial_cooldown_s=60))
    human = Approver(False)
    ctx = session("s1", human)
    async with lab:
        await lab.execute("hs_1", "start_mixing", {"speed_rpm": 1500}, ctx=ctx)
        with pytest.raises(SafetyViolationError):
            await lab.execute("hs_1", "start_mixing", {"speed_rpm": 1400}, ctx=ctx)
        ahead[0] = 61.0
        human.answer = True
        job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 1400}, ctx=ctx)
        assert job.state is JobState.SUCCEEDED and len(human.requests) == 2
    lab = make_lab(SafetyPolicy(denial_cooldown_s=0))
    human = Approver(False)
    async with lab:
        for _ in range(2):
            job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 1500}, ctx=session("s1", human))
            assert job.state is JobState.DENIED
        assert len(human.requests) == 2


async def test_an_identical_request_that_is_still_waiting_for_approval_is_not_stacked() -> None:
    lab = make_lab(SafetyPolicy())
    hs = lab.device("hs_1")
    lab.approvals.attach_channel("console")
    ctx = CallContext(actor="model", session_id="s1")
    async with lab:
        tools = Toolset(lab)
        call = {"device_id": "hs_1", "command": "run_program", "params": {"steps": 1}, "wait_s": 0}
        results = [await tools.call("execute_command", call, ctx) for _ in range(4)]
        assert [r.data["status"] for r in results] == ["pending_approval"] * 4
        assert len({r.data["job_id"] for r in results}) == 1
        assert "duplicate_of_pending" not in results[0].data
        assert all(r.data["duplicate_of_pending"] is True for r in results[1:])
        assert all("same request" in r.data["next"] for r in results[1:])
        pending = lab.approvals.pending()
        assert len(pending) == 1 and len(lab.jobs.active()) == 1
        duplicates = [r for r in lab.audit.recent(50) if r["event"] == "command.duplicate"]
        assert len(duplicates) == 3 and {r["job"] for r in duplicates} == {results[0].data["job_id"]}
        # What is different is a request of its own: other parameters, another session.
        other = await tools.call("execute_command", {**call, "params": {"steps": 2}}, ctx)
        assert other.data["job_id"] != results[0].data["job_id"] and "duplicate_of_pending" not in other.data
        theirs = await tools.call("execute_command", call, CallContext(actor="model", session_id="s2"))
        assert theirs.data["job_id"] != results[0].data["job_id"]
        for request in lab.approvals.pending():
            if request.job_id == results[0].data["job_id"]:
                lab.approvals.resolve(request.id, approved=True, approver="kim")
        await lab.jobs.get(results[0].data["job_id"]).wait(10)
        assert [call for call in hs.calls if call == ("run_program", {"steps": 1})] == [
            ("run_program", {"steps": 1})
        ]  # type: ignore[attr-defined]


async def test_an_identical_request_that_is_still_queued_is_not_stacked() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="never", busy_wait_s=5))
    hs = lab.device("hs_1")
    ctx = CallContext(actor="model", session_id="s1")
    async with lab:
        busy = await lab.submit("hs_1", "run_program", {"steps": 5}, ctx=ctx)
        await settle()
        assert busy.state is JobState.RUNNING
        first = await lab.submit("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
        notes: dict[str, Any] = {}
        again = await lab.submit("hs_1", "start_mixing", {"speed_rpm": 300.0}, ctx=ctx, notes=notes)
        assert again is first and first.state is JobState.QUEUED
        assert notes == {"duplicate_of_pending": True}
        # A request identical to one that is already RUNNING is not folded into it: that is a
        # repeat, and a matter for a person (the duplicate rule), as before.
        notes = {}
        repeat = await lab.submit("hs_1", "run_program", {"steps": 5}, ctx=ctx, notes=notes)
        assert repeat is not busy and notes == {}
        await first.wait(10)
        assert [name for name, _ in hs.calls].count("start_mixing") == 1  # type: ignore[attr-defined]
        await lab.emergency_stop("done")


async def test_stop_commands_and_readings_are_never_folded_into_an_earlier_request() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="never"))
    hs = lab.device("hs_1")
    ctx = CallContext(actor="model", session_id="s1")
    async with lab:
        stops = [await lab.submit("hs_1", "stop_mixing", {}, ctx=ctx) for _ in range(3)]
        reads = [await lab.submit("hs_1", "describe_program", {}, ctx=ctx) for _ in range(3)]
        assert len({job.id for job in stops}) == 3 and len({job.id for job in reads}) == 3
        for job in stops:
            await job.wait(10)
        assert hs.calls.count(("stop_mixing", {})) == 3  # type: ignore[attr-defined]


async def test_an_identical_protocol_that_is_still_waiting_is_not_stacked() -> None:
    lab = make_lab(SafetyPolicy())
    lab.approvals.attach_channel("console")
    ctx = CallContext(actor="model", session_id="s1")
    async with lab:
        tools = Toolset(lab)
        call = {"name": "mix", "steps": MIX, "wait_s": 0}
        first = await tools.call("run_protocol", call, ctx)
        again = await tools.call("run_protocol", {**call, "name": "mix again"}, ctx)
        assert first.data["status"] == again.data["status"] == "pending_approval"
        assert again.data["job_id"] == first.data["job_id"] and again.data["duplicate_of_pending"] is True
        assert len(lab.approvals.pending()) == 1
        different = await tools.call("run_protocol", {**call, "steps": [*MIX, {"wait_s": 1}]}, ctx)
        assert different.data["job_id"] != first.data["job_id"]


async def test_one_session_cannot_flood_the_approver() -> None:
    lab = make_lab(SafetyPolicy())
    lab.approvals.attach_channel("console")
    model = CallContext(actor="model", session_id="s1")
    async with lab:
        tools = Toolset(lab)

        def mix(n: int) -> dict[str, Any]:
            return {
                "device_id": "hs_1",
                "command": "start_mixing",
                "params": {"speed_rpm": 300 + n},
                "wait_s": 0,
            }

        results = await asyncio.gather(*(tools.call("execute_command", mix(n), model) for n in range(20)))
        codes = [r.data.get("status") or r.data["error"]["code"] for r in results]
        assert codes.count("pending_approval") == 3 and codes.count("rate_limited") == 17
        assert len(lab.approvals.pending()) == 3
        refused = next(r for r in results if r.is_error)
        assert "3 requests of this session are waiting for approval" in refused.data["error"]["message"]
        assert "Wait for" in refused.data["error"]["hint"]
        # A protocol that needs approval counts as well.
        plan = await tools.call("run_protocol", {"name": "mix", "steps": MIX, "wait_s": 0}, model)
        assert plan.data["error"]["code"] == "rate_limited"
        # Nobody else is held up: not the operator's own work, not another session's question.
        operator_ctx = CallContext(actor="operator:kim", session_id="console")
        tare = await tools.call("execute_command", {"device_id": "scale_1", "command": "tare"}, operator_ctx)
        assert tare.data["status"] == "succeeded"
        theirs = await tools.call("execute_command", mix(1), CallContext(actor="model", session_id="s2"))
        assert theirs.data["status"] == "pending_approval"
        # Once a person has answered one, there is room for the next.
        mine = next(
            r for r in lab.approvals.pending() if r.actor == "model" and r.job_id == results[0].data["job_id"]
        )
        lab.approvals.resolve(mine.id, approved=False, approver="kim")
        await lab.jobs.get(results[0].data["job_id"]).wait(10)
        stir = {"device_id": "hs_1", "command": "run_program", "params": {"steps": 1}, "wait_s": 0}
        assert (await tools.call("execute_command", stir, model)).data["status"] == "pending_approval"


async def test_one_session_cannot_fill_the_job_table_with_waits() -> None:
    lab = make_lab(SafetyPolicy())
    hs = lab.device("hs_1")
    model = CallContext(actor="model", session_id="s1")
    async with lab:
        tools = Toolset(lab)
        idle = [
            await tools.call(
                "run_protocol", {"name": f"idle {n}", "steps": [{"wait_s": 5 + n}], "wait_s": 0}, model
            )
            for n in range(13)
        ]
        codes = [r.data.get("status") or r.data["error"]["code"] for r in idle]
        assert codes == ["running"] * 10 + ["rate_limited"] * 3
        assert "10 unfinished jobs" in idle[10].data["error"]["message"]
        assert "cancel_job" in idle[10].data["error"]["hint"]
        tare = await tools.call("execute_command", {"device_id": "scale_1", "command": "tare"}, model)
        assert tare.data["error"]["code"] == "rate_limited"  # a command is a job too
        # A stop command is never held back, and neither is another session.
        stop = await tools.call("execute_command", {"device_id": "hs_1", "command": "stop_mixing"}, model)
        assert stop.data["status"] == "succeeded" and ("stop_mixing", {}) in hs.calls  # type: ignore[attr-defined]
        other = CallContext(actor="operator:kim", session_id="console")
        assert (await tools.call("execute_command", {"device_id": "scale_1", "command": "tare"}, other)).data[
            "status"
        ] == "succeeded"
        # Cancelling one makes room for one.
        await tools.call("cancel_job", {"job_id": idle[0].data["job_id"]}, model)
        tare = await tools.call("execute_command", {"device_id": "scale_1", "command": "tare"}, model)
        assert tare.data["status"] == "succeeded"
        await lab.emergency_stop("done")


def test_the_policy_has_budgets_per_session() -> None:
    policy = SafetyPolicy()
    assert policy.max_pending_approvals_per_session == 3
    assert policy.max_active_jobs_per_session == 10
    assert policy.max_actions_per_minute == 120 and policy.max_actions_per_minute_per_session is None
    assert policy.session_actions_per_minute == 60  # half of the lab's, unless the site says otherwise
    assert SafetyPolicy(max_actions_per_minute=1).session_actions_per_minute == 1
    assert SafetyPolicy(max_actions_per_minute=None).session_actions_per_minute is None
    assert SafetyPolicy(max_actions_per_minute_per_session=7).session_actions_per_minute == 7
    for field in ("max_pending_approvals_per_session", "max_active_jobs_per_session"):
        with pytest.raises(ValueError, match=field):
            SafetyPolicy.model_validate({field: 0})


async def test_the_rate_limit_is_counted_per_session_first() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="never", max_actions_per_minute=10, duplicate_window_s=0))
    async with lab:

        async def mix(who: str, n: int) -> JobState:
            job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300 + n}, ctx=session(who))
            return job.state

        assert [await mix("s1", n) for n in range(5)] == [JobState.SUCCEEDED] * 5
        with pytest.raises(RateLimitedError, match="this session") as info:
            await mix("s1", 6)
        assert info.value.details == {"scope": "session", "limit": 5}
        # The session that ran into its own limit has not used up anybody else's.
        assert [await mix("s2", n) for n in range(5)] == [JobState.SUCCEEDED] * 5
        # The lab-wide limit is still there, as the second one.
        with pytest.raises(RateLimitedError, match="across the lab") as info:
            await mix("s3", 1)
        assert info.value.details == {"scope": "lab", "limit": 10}
        # Readings and stop commands are not counted, as before.
        assert (await lab.execute("hs_1", "stop_mixing", {}, ctx=session("s1"))).state is JobState.SUCCEEDED
        assert (await lab.execute("scale_1", "weigh", {}, ctx=session("s1"))).state is JobState.SUCCEEDED


async def test_finished_jobs_are_not_evicted_by_active_ones() -> None:
    from labmux.events import EventBus
    from labmux.jobs import JobManager

    jobs = JobManager(EventBus(), history=5)
    done = jobs.create(kind="command", actor="kim", source="test")
    jobs.transition(done, JobState.SUCCEEDED)
    active = [jobs.create(kind="protocol", actor="model", source="test") for _ in range(50)]
    assert jobs.get(done.id) is done  # fifty waiting jobs later, the finished one is still there
    assert jobs.active() == active
    for job in active[:7]:
        jobs.transition(job, JobState.CANCELLED)
    # The store of finished jobs is bounded on its own: the oldest finished ones go.
    for gone in (done, active[0], active[1]):
        with pytest.raises(JobNotFoundError):
            jobs.get(gone.id)
    assert [jobs.get(job.id) for job in active[2:]] == active[2:]
    assert jobs.active() == active[7:]
    assert [job.id for job in jobs.recent(3)] == [job.id for job in active[-3:]]


async def test_get_job_keeps_working_while_another_session_piles_up_jobs() -> None:
    lab = make_lab(SafetyPolicy())
    kim = CallContext(actor="operator:kim", session_id="console")
    async with lab:
        tools = Toolset(lab)
        earlier = await tools.call("execute_command", {"device_id": "hs_1", "command": "stop_mixing"}, kim)
        for who in ("s1", "s2", "s3"):
            for n in range(10):
                await tools.call(
                    "run_protocol",
                    {"name": f"idle {n}", "steps": [{"wait_s": 100 + n}], "wait_s": 0},
                    CallContext(actor="model", session_id=who),
                )
        tare = await tools.call("execute_command", {"device_id": "scale_1", "command": "tare"}, kim)
        await tools.call("execute_command", {"device_id": "scale_1", "command": "weigh"}, kim)
        for result in (earlier, tare):
            found = await tools.call("get_job", {"job_id": result.data["job_id"]}, kim)
            assert found.data["status"] == "succeeded"
        status = await tools.call("get_lab_status", {}, kim)
        assert len(lab.jobs.active()) == 30
        assert len(status.data["active_jobs"]) == 20  # the first twenty ...
        assert status.data["active_job_count"] == 30  # ... and how many there are
        assert "10 more" in status.data["active_jobs_note"]
        assert len(status.text) < 20_000
        await lab.emergency_stop("done")


async def test_status_of_a_quiet_lab_has_a_count_and_no_note() -> None:
    lab = make_lab(SafetyPolicy())
    async with lab:
        status = lab.status()
        assert status["active_jobs"] == [] and status["active_job_count"] == 0
        assert "active_jobs_note" not in status


INCUBATE = [
    {"device": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": 60}},
    {"wait_s": 600},
    {"device": "hs_1", "command": "stop_heating"},
]


async def test_a_session_cancels_only_its_own_jobs() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    hs = lab.device("hs_1")
    kim = CallContext(actor="operator:kim", session_id="console")
    intruder = CallContext(actor="model:b", session_id="s2")
    async with lab:
        tools = Toolset(lab)
        started = await tools.call(
            "run_protocol", {"name": "incubate", "steps": INCUBATE, "wait_s": 0.05}, kim
        )
        victim = started.data["job_id"]
        assert lab.jobs.get(victim).session == "session:console"
        refused = await tools.call("cancel_job", {"job_id": victim}, intruder)
        assert refused.is_error and refused.data["error"]["code"] == "not_cancellable"
        assert "another session" in refused.data["error"]["message"]
        assert (
            "stop_device" in refused.data["error"]["hint"]
            and "emergency_stop" in refused.data["error"]["hint"]
        )
        assert lab.jobs.get(victim).state is JobState.RUNNING and hs.target == 60  # type: ignore[attr-defined]
        with pytest.raises(NotCancellableError):
            await lab.cancel(victim, ctx=intruder)
        # A caller without a session is not everybody's session.
        with pytest.raises(NotCancellableError):
            await lab.cancel(victim, ctx=CallContext(actor="model:c"))
        # Stopping stays open to everyone ...
        stopped = await tools.call("stop_device", {"device_id": "hs_1", "reason": "smoke"}, intruder)
        assert stopped.data["cancelled_jobs"] == [victim]
        assert lab.jobs.get(victim).state is JobState.CANCELLED and hs.target is None  # type: ignore[attr-defined]


async def test_the_owner_an_operator_and_the_program_itself_may_cancel() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    owner = CallContext(actor="model:a", session_id="s1")
    async with lab:
        for canceller in (
            owner,
            CallContext(actor="model:a2", session_id="s1"),  # the same session under another name
            CallContext(actor="operator:kim", session_id="console", operator=True),
            None,  # code that holds the Lab object itself: no context, no question
        ):
            job = await lab.run_protocol(INCUBATE, name="incubate", ctx=owner)
            assert isinstance(job, Job)
            await settle()
            cancelled = await lab.cancel(job.id, ctx=canceller)
            assert cancelled.state is JobState.CANCELLED
        # A finished job of somebody else: asking again changes nothing and is not an offence.
        assert (await lab.cancel(job.id, ctx=CallContext(actor="model:b", session_id="s2"))).finished
    assert CallContext().operator is False


# --------------------------------------------------------------------------
# decision 10 (SAF-11) and 6c: configuration that reads as protective must protect


def toy_registry() -> Registry:
    # A lab built from a configuration lints its drivers' capabilities against the standard library
    # (fix list H10): the toys whose member names stay clear of it.
    reg = Registry(load_entry_points=False)
    reg.register("drivers", "toy.heater_shaker", SiteHeaterShaker)
    reg.register("drivers", "toy.scale", SiteToyScale)
    reg.register("drivers", "toy.prototype", SiteToyPrototype)
    return reg


DEVICES = {"hs_1": {"driver": "toy.heater_shaker"}, "scale_1": {"driver": "toy.scale"}}


def lab_from(safety: dict[str, Any], devices: dict[str, Any] | None = None, **kwargs: Any) -> Lab:
    return build_lab({"safety": safety, "devices": devices or DEVICES}, registry=toy_registry(), **kwargs)


@pytest.mark.parametrize(
    "text", ["confirm_at:", "confirm_at:        # moderate", "confirm_at: null", "confirm_at: ~"]
)
def test_an_empty_confirm_at_is_a_configuration_error(tmp_path: Path, text: str) -> None:
    path = tmp_path / "lab.yaml"
    path.write_text(f"safety:\n  {text}\ndevices:\n  scale_1:\n    driver: toy.scale\n")
    with pytest.raises(ConfigurationError) as info:
        build_lab(path, registry=toy_registry())
    assert "safety.confirm_at is empty" in info.value.message
    assert info.value.hint is not None and "write 'never' to switch approvals off" in info.value.hint
    with pytest.raises(ConfigurationError, match="safety.confirm_at is empty"):
        load_config({"safety": {"confirm_at": None}})
    with pytest.raises(ConfigurationError, match=r"safety\.confirm_at"):
        load_config({"safety": {"confirm_at": ""}})


def test_approvals_can_still_be_switched_off_by_saying_so() -> None:
    config, _ = load_config({"safety": {"confirm_at": "never"}})
    assert config.safety.confirm_at is None
    assert load_config({})[0].safety.confirm_at is Risk.MODERATE  # not written at all: the default


async def test_no_approvals_on_real_devices_is_a_warning_that_the_status_shows() -> None:
    lab = lab_from({"confirm_at": "never"})
    (warning,) = [w for w in lab.warnings if "confirm_at" in w]
    assert "'never'" in warning and "hs_1, scale_1" in warning and "real" in warning
    async with lab:
        status = (await Toolset(lab).call("get_lab_status", {})).data
        assert any("confirm_at" in w for w in status["warnings"])
    # In a lab where nothing is real it is the sensible setting, and nobody is warned.
    simulated = lab_from({"confirm_at": "never"}, simulate=True)
    assert not [w for w in simulated.warnings if "confirm_at" in w]
    # A lab that asks at the usual level has nothing to say about it.
    assert not [w for w in lab_from({}).warnings if "confirm_at" in w]


@pytest.mark.parametrize(
    ("safety", "said"),
    [
        (
            {"deny": [{"device": "hs1", "command": "*", "reason": "out of service"}]},
            "safety.deny[0] (hs1.*): no device matches 'hs1'; did you mean 'hs_1'?",
        ),
        (
            {"deny": [{"device": "hs_1", "command": "start_mixin"}]},
            "safety.deny[0] (hs_1.start_mixin): no command of hs_1 matches 'start_mixin'; did you mean 'start_mixing'?",
        ),
        (
            {
                "interlocks": [
                    {
                        "when": {"device": "hs_l", "command": "set_target_temperature"},
                        "require": {"device": "scale_1", "property": "mass_g", "below": 1},
                    }
                ]
            },
            "safety.interlocks[0].when (hs_l.set_target_temperature): no device matches 'hs_l'; did you mean 'hs_1'?",
        ),
        (
            {"allow": [{"device": "scale_*", "command": "tare_scal"}]},
            "safety.allow[0] (scale_*.tare_scal): no command of scale_1 matches 'tare_scal'; "
            "did you mean 'tare_scale'?",
        ),
        (
            {"deny": [{"device": "centrifuge_*", "command": "*"}]},
            "safety.deny[0] (centrifuge_*.*): no device matches 'centrifuge_*' (devices: hs_1, scale_1)",
        ),
    ],
)
def test_a_pattern_that_matches_nothing_is_a_configuration_error(safety: dict[str, Any], said: str) -> None:
    with pytest.raises(ConfigurationError) as info:
        lab_from(safety)
    assert said in info.value.message
    assert info.value.details["problems"] == [next(p for p in info.value.details["problems"] if said in p)]
    assert "?." not in info.value.message and "nothing." in info.value.message  # one sentence after another


def test_every_pattern_that_matches_nothing_is_reported() -> None:
    safety = {
        "deny": [{"device": "hs1", "command": "*"}, {"device": "hs_1", "command": "start_mixing"}],
        "allow": [{"device": "scale_1", "command": "tara"}],
    }
    with pytest.raises(ConfigurationError) as info:
        lab_from(safety)
    assert len(info.value.details["problems"]) == 2


def test_patterns_that_match_are_accepted_as_they_are() -> None:
    lab = lab_from(
        {
            "deny": [{"device": "hs_1", "command": "self_destruct"}, {"device": "scale_*", "command": "t*"}],
            "allow": [{"device": "hs_1", "command": "start_mixing"}],
            "interlocks": [
                {
                    "when": {"device": "hs_1", "command": "start_*"},
                    "require": {"device": "hs_1", "property": "lid_closed", "equals": True},
                }
            ],
        }
    )
    assert not [w for w in lab.warnings if w.startswith("safety.")]


@pytest.mark.parametrize(
    "entry", [{"reason": "routine work on the shaker"}, {"device": "hs_1"}, {"command": "start_mixing"}, {}]
)
def test_a_standing_approval_must_spell_out_its_device_and_its_command(entry: dict[str, Any]) -> None:
    with pytest.raises(ConfigurationError) as info:
        lab_from({"allow": [entry]})
    assert "safety.allow.0" in info.value.message
    assert "must name its device and its command" in info.value.message and '"*"' in info.value.message
    with pytest.raises(ValueError, match="must name its device and its command"):
        StandingApproval(reason="routine")


def test_a_catch_all_standing_approval_says_what_it_covers() -> None:
    devices = {**DEVICES, "proto_1": {"driver": "toy.prototype"}}
    lab = lab_from({"allow": [{"device": "*", "command": "*", "reason": "we trust it"}]}, devices)
    (warning,) = [w for w in lab.warnings if w.startswith("safety.allow[0]")]
    # Up to moderate risk (the default limit of a standing approval): the heater-shaker's
    # set_target_temperature, start_mixing, run_program, home; tare on both balances.
    assert (
        "is a catch-all: it approves in advance 6 command(s) on 3 device(s), up to moderate risk" in warning
    )
    assert "still experimental: toy.prototype (proto_1)" in warning
    # One device spelled out, all of its commands: said as well, without the alarm about drivers.
    lab = lab_from({"allow": [{"device": "hs_1", "command": "*", "max_risk": "low"}]})
    (warning,) = [w for w in lab.warnings if w.startswith("safety.allow[0]")]
    assert "1 command(s) on 1 device(s), up to low risk" in warning and "experimental" not in warning
    # "*" written another way is a catch-all all the same.
    lab = lab_from({"allow": [{"device": "**", "command": "?*", "reason": "we trust it"}]}, devices)
    (warning,) = [w for w in lab.warnings if w.startswith("safety.allow[0]")]
    assert "is a catch-all: it approves in advance 6 command(s) on 3 device(s)" in warning
    # A pattern with a literal part is not: it names what it is meant for.
    lab = lab_from({"allow": [{"device": "hs_?", "command": "start_*"}]})
    assert not [w for w in lab.warnings if w.startswith("safety.allow")]
    # An entry that names both is what the format asks for: no warning.
    lab = lab_from({"allow": [{"device": "hs_1", "command": "start_mixing"}]})
    assert not [w for w in lab.warnings if w.startswith("safety.allow")]


async def test_a_deny_rule_that_matches_a_stop_command_says_that_it_does_not_hold_it_back() -> None:
    lab = lab_from(
        {
            "deny": [{"device": "hs_1", "command": "*", "reason": "3-week culture: hands off"}],
            "interlocks": [
                {
                    "when": {"device": "hs_1", "command": "stop_*"},
                    "require": {"device": "scale_1", "property": "mass_g", "below": 1},
                }
            ],
        }
    )
    deny = next(w for w in lab.warnings if w.startswith("safety.deny[0]"))
    assert "(hs_1.*) does not hold back stop commands: hs_1.stop_heating, hs_1.stop_mixing" in deny
    interlock = next(w for w in lab.warnings if w.startswith("safety.interlocks[0]"))
    assert "does not hold back stop commands: hs_1.stop_heating, hs_1.stop_mixing" in interlock
    assert "matches nothing else, so it has no effect" in interlock
    async with lab:
        status = lab.status()
        assert any("does not hold back stop commands" in w for w in status["warnings"])
        # ... which is what happens: the rule forbids everything on the device but stopping it.
        assert (await lab.execute("hs_1", "stop_mixing")).state is JobState.SUCCEEDED
        with pytest.raises(SafetyViolationError, match="hands off"):
            await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 30})


async def test_a_lab_put_together_in_code_is_told_the_same_when_it_starts() -> None:
    policy = SafetyPolicy.model_validate(
        {
            "confirm_at": "never",
            "deny": [{"device": "pump_1", "command": "*"}, {"device": "hs_1", "command": "*"}],
            "allow": [{"device": "*", "command": "*"}],
        }
    )
    lab = make_lab(policy)
    async with lab:
        said = "\n".join(lab.warnings)
        assert (
            "safety.deny[0] (pump_1.*): no device matches 'pump_1'" in said
        )  # no error here, but not silent
        assert "safety.deny[1] (hs_1.*) does not hold back stop commands" in said
        assert "safety.allow[0] (*.*) is a catch-all" in said
        assert "safety.confirm_at is 'never'" in said
        before = list(lab.warnings)
        await lab.start()  # asked twice, said once
        assert lab.warnings == before


async def test_a_lab_without_a_state_directory_says_that_nothing_persists(tmp_path: Path) -> None:
    lab = lab_from({})  # a mapping: no file, so no directory next to it
    assert lab.state_dir is None and lab.audit.path is None
    (warning,) = [w for w in lab.warnings if "state directory" in w]
    assert "the emergency-stop latch and the audit log are kept in memory only" in warning
    assert "restart" in warning
    assert lab.estop.to_dict() == {"engaged": False, "persistent": False}
    async with lab:
        status = (await Toolset(lab).call("get_lab_status", {})).data
        assert status["persistent"] is False
        assert status["emergency_stop"] == {"engaged": False, "persistent": False}
        assert any("state directory" in w for w in status["warnings"])
        stopped = await lab.emergency_stop("test")
        assert (
            stopped["emergency_stop"]["engaged"] is True and stopped["emergency_stop"]["persistent"] is False
        )
    # With a place to keep its state the lab has nothing to confess.
    path = tmp_path / "lab.yaml"
    path.write_text("devices:\n  scale_1:\n    driver: toy.scale\n")
    kept = build_lab(path, registry=toy_registry())
    assert not [w for w in kept.warnings if "state directory" in w]
    assert kept.estop.to_dict() == {"engaged": False}
    async with kept:
        assert "persistent" not in kept.status() and "warnings" not in kept.status()


async def test_a_lab_built_in_code_without_a_state_directory_says_so_too(tmp_path: Path) -> None:
    from labmux.audit import AuditLog

    lab = make_lab(SafetyPolicy())
    async with lab:
        assert any("state directory" in w for w in lab.warnings)
        assert lab.status()["persistent"] is False
    # It says exactly what is not kept: the latch, the log, or both.
    lab = make_lab(SafetyPolicy(), audit=AuditLog(tmp_path / "audit.jsonl"))
    async with lab:
        (warning,) = lab.warnings
        assert "no state directory: the emergency-stop latch is kept in memory only" in warning
        assert "audit" not in warning and lab.status()["persistent"] is False
    lab = make_lab(SafetyPolicy(), state_dir=tmp_path / "state")
    async with lab:
        (warning,) = lab.warnings
        assert "no audit file: the audit log is kept in memory only" in warning
        assert lab.estop.to_dict() == {"engaged": False} and lab.status()["persistent"] is False
    lab = make_lab(SafetyPolicy(), state_dir=tmp_path / "both", audit=AuditLog(tmp_path / "both" / "a.jsonl"))
    async with lab:
        assert lab.warnings == [] and "persistent" not in lab.status()


def test_a_rule_for_a_command_the_generic_twin_lacks_still_validates_in_simulation() -> None:
    class Wired(Device):
        """A real driver with a device-specific command and no emulator."""

        driver = "toy.wired"
        transport_kind = "stream"

        async def stop(self) -> None: ...

        @command(risk=Risk.HIGH)
        async def purge(self) -> None:
            """Purge the lines."""

    reg = toy_registry()
    reg.register("drivers", "toy.wired", Wired)
    config = {
        "safety": {"deny": [{"device": "w_1", "command": "purge", "reason": "never from software"}]},
        "devices": {"w_1": {"driver": "toy.wired"}},
    }
    lab = build_lab(config, registry=reg, simulate=True)  # the twin has no 'purge': not an error
    assert "purge" not in lab.device("w_1").commands
