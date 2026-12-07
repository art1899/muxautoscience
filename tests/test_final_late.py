"""Regression tests for the late findings in code and the integrator's decisions on them.

Each test names the entry it covers: L1-L15 from the late findings of the whole-repository review,
R1-R5 from the integrator's decisions, K16 and K24 from the documentation writers' list.  They test
through the public API: ``labmux.config``, ``Lab``, ``Toolset``, ``labmux.lint`` and the CLI.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

import pytest

from conftest import Approver, make_lab
from labmux import (
    CallContext,
    Capability,
    Escalation,
    ExactlyOneOf,
    Job,
    JobState,
    Lab,
    Q,
    Risk,
    SafetyPolicy,
    Toolset,
    command,
)
from labmux.audit import AuditLog
from labmux.config import build_lab
from labmux.errors import AuditError, ConfigurationError, LabmuxError, RateLimitedError
from labmux.lint import lint_capability, lint_device
from labmux.safety.estop import EmergencyStop
from labmux.safety.policy import StandingApproval
from toys import ToyHeaterShaker, ToyScale

pytestmark = pytest.mark.anyio


# --------------------------------------------------------------------------
# R5: a site escalation on one of two alternative parameters must bind every form, or be refused


def _spin_lab(escalations: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {
        "devices": {"centrifuge": {"driver": "sim.centrifuge", "escalations": {"spin": escalations}}},
        **extra,
    }


def test_r5_an_escalation_on_speed_only_is_refused_under_a_standing_approval() -> None:
    # The reviewer's case 1: the site says spins above 3000 rpm are high risk, and routine spins
    # (up to moderate) have a standing approval.  A spin given as rcf_xg was moderate and ran.
    config = _spin_lab(
        [{"param": "speed_rpm", "above": 3000, "risk": "high"}],
        safety={"allow": [{"device": "centrifuge", "command": "spin", "max_risk": "moderate"}]},
    )
    with pytest.raises(ConfigurationError) as caught:
        build_lab(config)
    message = caught.value.message
    assert (
        "centrifuge.spin: an escalation on speed_rpm (to high) does not cover a request given as rcf_xg"
        in message
    )
    assert "rcf_xg, speed_rpm are alternatives (exactly_one_of)" in message
    assert "Add one for rcf_xg as well, with risk high or above" in message


def test_r5_an_escalation_on_speed_only_is_refused_without_a_standing_approval() -> None:
    # The reviewer's case 2 (a client dialog approved the moderate rcf_xg form): the same
    # configuration without a standing approval is refused just as well, before any front end runs.
    with pytest.raises(ConfigurationError, match="does not cover a request given as rcf_xg"):
        build_lab(_spin_lab([{"param": "speed_rpm", "above": 3000, "risk": "high"}]))
    # An escalation of rcf_xg to a lower risk does not cover one of speed_rpm to high.
    with pytest.raises(ConfigurationError, match="an escalation on speed_rpm \\(to high\\)"):
        build_lab(
            _spin_lab(
                [
                    {"param": "speed_rpm", "above": 3000, "risk": "high"},
                    {"param": "rcf_xg", "above": 2000, "risk": "moderate"},
                ]
            )
        )


async def test_r5_both_alternatives_escalated_raise_either_form_above_its_threshold() -> None:
    lab = build_lab(
        _spin_lab(
            [
                {"param": "speed_rpm", "above": 3000, "risk": "high"},
                {"param": "rcf_xg", "above": 2000, "risk": "high"},
            ]
        )
    )
    async with lab:
        by_force = await lab.preflight("centrifuge", "spin", {"rcf_xg": 3500, "duration_s": 600})
        by_speed = await lab.preflight("centrifuge", "spin", {"speed_rpm": 3500, "duration_s": 600})
        below = await lab.preflight("centrifuge", "spin", {"rcf_xg": 1500, "duration_s": 600})
    assert by_force.request.risk is Risk.HIGH
    assert by_speed.request.risk is Risk.HIGH
    assert below.request.risk is Risk.MODERATE


def test_r5_a_pump_escalation_on_volume_is_refused_while_a_run_without_end_stays_possible() -> None:
    def pump(escalations: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "devices": {
                "pump": {"driver": "sim.peristaltic_pump", "escalations": {"start_pumping": escalations}}
            }
        }

    with pytest.raises(ConfigurationError) as caught:
        build_lab(pump([{"param": "volume_ml", "above": 5, "risk": "high"}]))
    assert (
        "an escalation on volume_ml (to high) does not cover a request given as duration_s or given as none "
        "of them (it then runs until stopped)" in caught.value.message
    )
    assert "risks: {start_pumping: high}" in caught.value.message
    # Escalating both members leaves the run without an end: still refused, with the same hint.
    with pytest.raises(ConfigurationError) as caught:
        build_lab(
            pump(
                [
                    {"param": "volume_ml", "above": 5, "risk": "high"},
                    {"param": "duration_s", "above": 60, "risk": "high"},
                ]
            )
        )
    assert "given as none of them" in caught.value.message
    assert "raise the risk of the command as a whole" in caught.value.message
    # The way the hint points to is accepted.
    lab = build_lab(
        {"devices": {"pump": {"driver": "sim.peristaltic_pump", "risks": {"start_pumping": "high"}}}}
    )
    assert lab.device("pump").descriptor().commands["start_pumping"].risk is Risk.HIGH


async def test_r5_an_escalation_on_a_parameter_that_is_no_alternative_is_unchanged() -> None:
    lab = build_lab(_spin_lab([{"param": "temperature_c", "above": 30, "risk": "high"}]))
    async with lab:
        warm = await lab.preflight(
            "centrifuge", "spin", {"rcf_xg": 500, "duration_s": 60, "temperature_c": 35}
        )
        cool = await lab.preflight(
            "centrifuge", "spin", {"rcf_xg": 500, "duration_s": 60, "temperature_c": 20}
        )
    assert warm.request.risk is Risk.HIGH
    assert cool.request.risk is Risk.MODERATE


def test_r5_a_lab_built_in_python_is_held_to_the_same_rule() -> None:
    from labmux import Lab
    from labmux.sim.instruments import SimCentrifuge

    with pytest.raises(ConfigurationError, match="does not cover a request given as rcf_xg"):
        Lab("python lab").add_device(
            SimCentrifuge("centrifuge"),
            escalations={"spin": [Escalation("speed_rpm", Risk.HIGH, above=3000)]},
        )


def test_r5_check_reports_the_refused_escalation(tmp_path: Any, capsys: pytest.CaptureFixture[str]) -> None:
    from labmux.cli import main

    path = tmp_path / "lab.yaml"
    path.write_text(
        "labmux: 1\n"
        "devices:\n"
        "  centrifuge:\n"
        "    driver: sim.centrifuge\n"
        "    escalations:\n"
        "      spin:\n"
        "        - {param: speed_rpm, above: 3000, risk: high}\n",
        encoding="utf-8",
    )
    code = main(["check", "--config", str(path)])
    out = capsys.readouterr()
    assert code != 0
    assert "does not cover a request given as rcf_xg" in out.out + out.err


class _Spinning(Capability):
    """A toy capability with two alternative parameters."""

    capability_id = "acme_spinning"

    @command(
        risk=Risk.MODERATE,
        constraints=[ExactlyOneOf("force_xg", "speed_rpm")],
        escalations=[Escalation("speed_rpm", Risk.HIGH, above=3000, reason="fast")],
    )
    async def whirl(
        self,
        force_xg: Annotated[float | None, Q("xg", gt=0, le=10000, description="Force.")] = None,
        speed_rpm: Annotated[float | None, Q("rpm", gt=0, le=10000, description="Speed.")] = None,
    ) -> None:
        """Whirl the sample."""

    @command(risk=Risk.LOW, stop=True)
    async def stop_whirling(self) -> None:
        """Stop whirling."""


def test_r5_lint_warns_about_a_capability_escalating_one_alternative_only() -> None:
    findings = [f for f in lint_capability(_Spinning) if "alternatives" in f.message]
    assert [f.level for f in findings] == ["warning"]
    assert findings[0].where == "acme_spinning.whirl"
    assert (
        "an escalation on speed_rpm (to high) does not cover a request given as force_xg"
        in findings[0].message
    )


def test_r5_lint_warns_about_a_driver_escalating_one_alternative_only() -> None:
    from labmux.sim.instruments import SimCentrifuge

    class Spinner(SimCentrifuge):
        """A toy driver that escalates only one form of a spin."""

        driver = "test.late_spinner"
        escalations = {"spin": [Escalation("rcf_xg", Risk.HIGH, above=3000)]}

    findings = [f for f in lint_device(Spinner) if "alternatives" in f.message]
    assert len(findings) == 1
    assert findings[0].level == "warning"
    assert findings[0].where == "test.late_spinner.spin"
    assert (
        "an escalation on rcf_xg (to high) does not cover a request given as speed_rpm" in findings[0].message
    )


def test_r5_the_standard_library_and_shipped_drivers_escalate_alternatives_together() -> None:
    from labmux.capabilities import STANDARD
    from labmux.registry import registry

    for cap in STANDARD:
        assert [f for f in lint_capability(cap, library=STANDARD) if "alternatives" in f.message] == []
    for plugin in registry.plugins("drivers"):
        assert [f for f in lint_device(plugin.load()) if "alternatives" in f.message] == [], plugin.name


# --------------------------------------------------------------------------
# R4: an acting step repeated inside one plan goes to a person, once for the plan

MIX = {"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 300}}

_POLICIES = [
    pytest.param(lambda: SafetyPolicy(confirm_at="high"), id="below-threshold"),
    pytest.param(
        lambda: SafetyPolicy(
            allow=[StandingApproval(device="hs_1", command="start_mixing", max_risk="moderate")]
        ),
        id="standing-approval",
    ),
]


def _session(approver: Approver) -> CallContext:
    return CallContext(
        actor="model:x", source="test", session_id="s1", approver=approver, approver_trust="operator"
    )


def _mixes(lab: Lab) -> int:
    hs = lab.device("hs_1")
    assert isinstance(hs, ToyHeaterShaker)
    return sum(1 for name, _ in hs.calls if name == "start_mixing")


@pytest.mark.parametrize("policy", _POLICIES)
async def test_r4_two_identical_acting_steps_are_asked_once_and_both_run_after_a_yes(
    policy: Callable[[], SafetyPolicy],
) -> None:
    lab = make_lab(policy())
    yes = Approver(True)
    async with lab:
        job = await lab.run_protocol([MIX, MIX], name="twice", ctx=_session(yes))
        assert isinstance(job, Job)
        await job.wait(10)
        assert job.state is JobState.SUCCEEDED, job.snapshot()
        assert len(yes.requests) == 1
        flagged = [i for i in yes.requests[0].items if i.reasons]
        assert [i.step for i in flagged] == [2]
        assert "step 2 repeats step 1 of this plan: it acts a second time" in flagged[0].reasons
        assert _mixes(lab) == 2


@pytest.mark.parametrize("policy", _POLICIES)
async def test_r4_nothing_of_a_plan_with_a_repeat_runs_after_a_no(policy: Callable[[], SafetyPolicy]) -> None:
    lab = make_lab(policy())
    no = Approver(False)
    async with lab:
        job = await lab.run_protocol([MIX, MIX], name="twice", ctx=_session(no))
        assert isinstance(job, Job)
        await job.wait(10)
        assert job.state is JobState.DENIED
        assert len(no.requests) == 1
        assert [s["status"] for s in job.steps] == ["not_run", "not_run"]
        assert _mixes(lab) == 0


async def test_r4_ten_identical_steps_are_asked_once() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    yes = Approver(True)
    async with lab:
        dry = await lab.run_protocol([MIX] * 10, name="ten", ctx=_session(yes), dry_run=True)
        assert isinstance(dry, dict) and dry["needs_approval"] is True
        assert [s["needs_approval"] for s in dry["steps"]] == [False] + [True] * 9
        job = await lab.run_protocol([MIX] * 10, name="ten", ctx=_session(yes))
        assert isinstance(job, Job)
        await job.wait(10)
        assert job.state is JobState.SUCCEEDED, job.snapshot()
        assert len(yes.requests) == 1
        assert [i.step for i in yes.requests[0].items if i.reasons] == list(range(2, 11))
        assert _mixes(lab) == 10


async def test_r4_identical_steps_further_apart_than_the_window_are_not_asked() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high", duplicate_window_s=0.1))
    yes = Approver(True)
    async with lab:
        close = await lab.run_protocol(
            [MIX, {"wait_s": 0.05}, MIX], name="close", ctx=_session(yes), dry_run=True
        )
        assert isinstance(close, dict) and close["needs_approval"] is True
        # A command or a reading between them counts as taking no time: only fixed waits do.
        apart = [MIX, {"read": {"device": "scale_1"}}, {"wait_s": 0.15}, MIX]
        job = await lab.run_protocol(apart, name="apart", ctx=_session(yes))
        assert isinstance(job, Job)
        await job.wait(10)
        assert job.state is JobState.SUCCEEDED, job.snapshot()
        assert yes.requests == []
        assert _mixes(lab) == 2


async def test_r4_identical_read_only_and_idempotent_steps_are_not_asked() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    yes = Approver(True)
    weigh = {"device": "scale_1", "command": "weigh"}
    tare = {"device": "scale_1", "command": "tare"}
    async with lab:
        job = await lab.run_protocol([weigh, weigh, tare, tare, weigh], name="reads", ctx=_session(yes))
        assert isinstance(job, Job)
        await job.wait(10)
        assert job.state is JobState.SUCCEEDED, job.snapshot()
        assert yes.requests == []


async def test_r4_a_simulated_device_that_needs_no_confirmation_is_exempt_as_for_single_commands() -> None:
    lab = build_lab(
        {
            "safety": {"confirm_at": "high", "confirm_simulated": False},
            "devices": {"pump": {"driver": "sim.syringe_pump"}},
        }
    )
    async with lab:
        spec = lab.device("pump").descriptor().commands
        acting = next(
            name
            for name, s in spec.items()
            if not s.read_only and not s.idempotent and not s.stop and not s.params.get("required")
        )
        step = {"device": "pump", "command": acting}
        plan = await lab.run_protocol([step, step], name="sim", dry_run=True)
        assert isinstance(plan, dict) and plan["needs_approval"] is False


async def test_r4_the_toolset_puts_a_plan_with_a_repeat_to_a_person() -> None:
    lab = make_lab(
        SafetyPolicy(allow=[StandingApproval(device="hs_1", command="start_mixing", max_risk="moderate")])
    )
    yes = Approver(True)
    async with lab:
        tools = Toolset(lab)
        result = await tools.call(
            "run_protocol", {"name": "fill", "steps": [MIX] * 3, "wait_s": 5}, _session(yes)
        )
        assert result.data["status"] == "succeeded", result.data
        assert len(yes.requests) == 1
        assert _mixes(lab) == 3


# --------------------------------------------------------------------------
# R1 (L4): a full disk must not lose the latch; stops keep room to be recorded; readings have a brake


def _enospc(*args: Any, **kwargs: Any) -> None:
    raise OSError(errno.ENOSPC, "No space left on device")


def _released(path: Path) -> EmergencyStop:
    latch = EmergencyStop(path)
    latch.persist()  # {"engaged": false}, as a lab keeps it
    assert latch.persist_error is None and json.loads(path.read_text()) == {"engaged": False}
    return latch


def test_r1_an_engaged_latch_is_written_in_place_when_no_new_file_fits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "estop.json"
    latch = _released(path)
    monkeypatch.setattr(os, "replace", _enospc)
    assert latch.engage("spill on the bench", "kim") is True
    assert latch.persist_error is None and latch.survives_restart
    monkeypatch.undo()
    again = EmergencyStop(path)
    assert again.engaged and again.reason == "spill on the bench" and again.engaged_by == "kim"


def test_r1_an_engaged_latch_empties_the_file_when_nothing_can_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "estop.json"
    latch = _released(path)
    monkeypatch.setattr(os, "replace", _enospc)
    monkeypatch.setattr(os, "ftruncate", _enospc)  # the write in place fails as well
    latch.engage("spill on the bench", "kim")
    assert latch.persist_error is not None
    assert "the stop will hold across a restart of labmux, but its reason" in latch.persist_error
    assert latch.survives_restart
    assert latch.to_dict()["warning"].startswith("the stop was saved to disk only in part")
    monkeypatch.undo()
    assert path.read_bytes() == b""
    assert EmergencyStop(path).engaged  # a file that cannot be understood reads as engaged


def test_r1_only_when_all_three_fail_is_the_latch_kept_in_memory_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "estop.json"
    latch = _released(path)
    for name in ("replace", "ftruncate", "truncate"):
        monkeypatch.setattr(os, name, _enospc)
    latch.engage("spill", "kim")
    assert latch.engaged and latch.persist_error and not latch.survives_restart
    assert "will not survive a restart" in latch.to_dict()["warning"]


def test_r1_a_release_is_saved_whole_or_not_at_all(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "estop.json"
    latch = _released(path)
    latch.engage("spill", "kim")
    monkeypatch.setattr(os, "replace", _enospc)
    with pytest.raises(LabmuxError, match="could not be released"):
        latch.reset()
    monkeypatch.undo()
    assert latch.engaged and EmergencyStop(path).engaged


async def test_r1_a_lab_stopped_on_a_full_disk_comes_up_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    lab = make_lab(SafetyPolicy(confirm_at="high", min_free_state_mb=0), state_dir=state)
    async with lab:
        monkeypatch.setattr(os, "replace", _enospc)
        summary = await lab.emergency_stop("spill", ctx=_session(Approver(True)))
        monkeypatch.undo()
        assert "will not survive a restart" not in json.dumps(summary)
    restarted = make_lab(state_dir=state)
    assert restarted.estop.engaged and restarted.estop.reason == "spill"


class _Usage:
    def __init__(self, free_mb: float) -> None:
        self.free = int(free_mb * 1024 * 1024)
        self.calls = 0

    def __call__(self, path: Any) -> Any:
        self.calls += 1
        return shutil._ntuple_diskusage(10 * self.free, 9 * self.free, self.free)  # type: ignore[attr-defined]


def _audited_lab(tmp_path: Path, **policy: Any) -> Lab:
    return make_lab(
        SafetyPolicy(confirm_at="high", **policy),
        state_dir=tmp_path / "state",
        audit=AuditLog(tmp_path / "audit.jsonl"),
    )


def _events(tmp_path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]


async def test_r1_below_the_floor_only_stops_run_and_they_are_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "disk_usage", _Usage(10))
    lab = _audited_lab(tmp_path)
    ctx = _session(Approver(True))
    async with lab:
        assert any("Only 10 MB are free" in w and "safety.min_free_state_mb" in w for w in lab.warnings)
        assert any("Only 10 MB are free" in w for w in lab.status()["warnings"])
        for device, command, params in (
            ("hs_1", "start_mixing", {"speed_rpm": 300}),
            ("scale_1", "weigh", {}),
        ):
            with pytest.raises(AuditError) as caught:
                await lab.execute(device, command, params, ctx=ctx)
            assert caught.value.code == "audit_unavailable"
            assert "10 MB are free on the volume of the state directory" in caught.value.message
            assert "less than the 32 MB kept for stops" in caught.value.message
            assert "free space on that volume, or move state_dir" in (caught.value.hint or "")
        with pytest.raises(AuditError, match="the protocol 'p' was not run"):
            await lab.run_protocol([MIX], name="p", ctx=ctx)
        stopped = await lab.execute("hs_1", "stop_mixing", {}, ctx=ctx)
        assert stopped.state is JobState.SUCCEEDED
        await lab.stop_device("hs_1", "check", ctx=ctx)
        await lab.emergency_stop("disk nearly full", ctx=ctx)
    events = [(e["event"], e.get("command")) for e in _events(tmp_path)]
    assert ("command.requested", "stop_mixing") in events
    assert any(event.startswith("device.stop") for event, _ in events), events
    assert ("estop.engaged", None) in events
    assert ("command.requested", "start_mixing") not in events and (
        "command.requested",
        "weigh",
    ) not in events


async def test_r1_above_the_floor_requests_run_and_a_warning_says_space_is_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = _Usage(100)  # less than four times the floor
    monkeypatch.setattr(shutil, "disk_usage", usage)
    lab = _audited_lab(tmp_path)
    async with lab:
        assert any("Only 100 MB are free" in w for w in lab.warnings)
        for _ in range(5):
            job = await lab.execute("scale_1", "weigh", {}, ctx=_session(Approver(True)))
            assert job.state is JobState.SUCCEEDED
    assert usage.calls <= 3  # asked at start and at most once a second after that


async def test_r1_the_floor_can_be_switched_off_and_a_lab_without_state_has_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = _Usage(1)
    monkeypatch.setattr(shutil, "disk_usage", usage)
    for lab in (_audited_lab(tmp_path, min_free_state_mb=0), make_lab(SafetyPolicy(confirm_at="high"))):
        async with lab:
            assert not any("MB are free" in w for w in lab.warnings)
            job = await lab.execute("scale_1", "weigh", {}, ctx=_session(Approver(True)))
            assert job.state is JobState.SUCCEEDED
    assert usage.calls == 0


async def test_r1_readings_have_a_limit_of_their_own_per_session_and_lab_wide() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high", max_readings_per_minute=4))
    first, second, third = (
        CallContext(actor="model:x", source="test", session_id=s, approver=Approver(True)) for s in "abc"
    )
    async with lab:
        for _ in range(2):  # the session's limit: half of the lab's
            assert (await lab.execute("scale_1", "weigh", {}, ctx=first)).state is JobState.SUCCEEDED
        with pytest.raises(RateLimitedError) as caught:
            await lab.execute("scale_1", "weigh", {}, ctx=first)
        error = caught.value
        assert "this session has sent more than 2 read-only commands in the last minute" in error.message
        assert error.details["scope"] == "session" and error.details["counts"] == "readings"
        hint = error.hint or ""
        assert "the wait tool" in hint
        assert (
            "safety.max_readings_per_minute_per_session" in hint and "safety.max_readings_per_minute." in hint
        )
        # Actions and stop commands are not held back by it ...
        mixing = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=first)
        assert mixing.state is JobState.SUCCEEDED
        assert (await lab.execute("hs_1", "stop_mixing", {}, ctx=first)).state is JobState.SUCCEEDED
        # ... and dry runs and property readings are not counted against it.
        for _ in range(5):
            await lab.preflight("scale_1", "weigh", {}, ctx=second)
            await lab.read("scale_1")
        for _ in range(2):
            assert (await lab.execute("scale_1", "weigh", {}, ctx=second)).state is JobState.SUCCEEDED
        with pytest.raises(RateLimitedError, match="more than 4 read-only commands across the lab"):
            await lab.execute("scale_1", "weigh", {}, ctx=third)


async def test_r1_the_reading_limit_can_be_switched_off() -> None:
    policy = SafetyPolicy(confirm_at="high", max_readings_per_minute=None)
    assert policy.session_readings_per_minute is None
    lab = make_lab(policy)
    async with lab:
        for _ in range(30):
            assert (
                await lab.execute("scale_1", "weigh", {}, ctx=_session(Approver(True)))
            ).state is JobState.SUCCEEDED
    assert SafetyPolicy().max_readings_per_minute == 1200
    assert SafetyPolicy().session_readings_per_minute == 600
    assert SafetyPolicy().min_free_state_mb == 32


# --------------------------------------------------------------------------
# R2: a device id with two underscores in a row (or one at the end) would give uncallable tools


@pytest.mark.parametrize("device_id", ["a__b", "scale_"])
def test_r2_an_id_that_breaks_the_per_device_tool_names_is_refused(device_id: str) -> None:
    with pytest.raises(ConfigurationError, match="two underscores in a row, or one at the end") as caught:
        build_lab({"devices": {device_id: {"driver": "sim.balance"}}})
    assert "shaker_1__start_shaking" in caught.value.message + str(caught.value.hint)
    with pytest.raises(ConfigurationError, match="two underscores in a row"):
        Lab("python lab").add_device(ToyScale(device_id))


async def test_r2_the_per_device_tools_of_an_id_with_one_underscore_are_callable() -> None:
    lab = Lab("x", policy=SafetyPolicy(confirm_at="high"))
    lab.add_device(ToyScale("scale_1"))
    async with lab:
        tools = Toolset(lab, expanded=True)
        assert "scale_1__weigh" in [spec.name for spec in tools.specs()]
        result = await tools.call("scale_1__weigh", {}, _session(Approver(True)))
        assert not result.is_error, result.data


# --------------------------------------------------------------------------
# R3: a missing anchor file is not a pass


@pytest.fixture
def bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Path:
    """``labmux init`` and two readings in an empty directory; returns the state directory."""
    from labmux import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LABMUX_CONFIG", raising=False)
    assert cli.main(["init"]) == 0
    for _ in range(2):
        assert cli.main(["read", "balance"]) == 0
    capsys.readouterr()
    return tmp_path / ".labmux"


def _verify(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    from labmux import cli

    code = cli.main(["audit", "verify", *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


def test_r3_the_labs_own_log_without_its_anchor_file_is_not_verified(
    bench: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log, anchors = bench / "audit.jsonl", bench / "audit.anchors.jsonl"
    assert anchors.is_file()
    assert _verify(capsys)[0] == 0
    # Cut three records off the end and delete the anchors: whoever can do one can do the other.
    log.write_text("\n".join(log.read_text().splitlines()[:-3]) + "\n")
    anchors.unlink()
    code, out, _ = _verify(capsys)
    assert code == 1, out
    assert "intact" not in out and "NOT VERIFIED" in out
    assert "the anchor file is missing" in out and "records removed from the end" in out
    code, out, _ = _verify(capsys, "--json")
    data = json.loads(out)
    assert code == 1 and data["ok"] is False and "the anchor file is missing" in data["problem"]


def test_r3_a_copy_given_by_path_still_passes_but_with_the_same_sentence_as_a_warning(
    bench: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copy = bench.parent / "copy.jsonl"
    copy.write_text((bench / "audit.jsonl").read_text())
    code, out, err = _verify(capsys, "--file", str(copy))
    assert code == 0 and "intact" in out
    assert "warning: the chain of the" in err and "records removed from the end" in err
    code, out, _ = _verify(capsys, "--file", str(copy), "--json")
    data = json.loads(out)
    assert code == 0 and data["ok"] is True and "the anchor file is missing" in data["warning"]


def test_r3_a_lab_whose_log_has_records_and_no_anchor_file_warns(tmp_path: Path) -> None:
    log, anchors = tmp_path / "audit.jsonl", tmp_path / "audit.anchors.jsonl"
    first = AuditLog(log, anchor_path=anchors)
    first.record("lab.started")
    assert anchors.is_file()  # the first record of a new log is anchored at once
    first.close()
    assert make_lab(audit=AuditLog(log, anchor_path=anchors)).warnings == []
    anchors.unlink()
    warnings = make_lab(audit=AuditLog(log, anchor_path=anchors)).warnings
    assert any("has 1 record(s) but no anchor file" in w and "would not be noticed" in w for w in warnings)


# --------------------------------------------------------------------------
# L1: every shipped driver whose connect acts says so in connect_effects

#: Hardware drivers whose on_connect only reads, and what it reads.
READS_ONLY_ON_CONNECT = {
    "namur.hotplate_stirrer": "a YAML driver: identify: only (IN_NAME)",
    "scpi.power_supply": "a YAML driver: identify: only (*IDN?; no *RST, no *CLS)",
    "opentrons.robot": "GET /health",
    "opentrons.heater_shaker": "GET /health and GET /modules",
    "opentrons.temperature_module": "GET /health and GET /modules",
    "sila2.device": "the server's properties and metadata",
}


def test_l1_a_shipped_driver_that_acts_on_connect_declares_it() -> None:
    from labmux.registry import registry

    for plugin in registry.plugins("drivers"):
        if plugin.name.startswith("sim."):
            continue
        effects = plugin.load().connect_effects.strip()
        # A new driver must either say what connecting does, or be listed here with what it reads.
        assert bool(effects) != (plugin.name in READS_ONLY_ON_CONNECT), plugin.name
    from labmux.drivers.newera import Ne1000SyringePump
    from labmux.drivers.pylabrobot_bridge import PlrLiquidHandler

    assert "diameter" in Ne1000SyringePump.connect_effects and "program" in Ne1000SyringePump.connect_effects
    assert "moves" in PlrLiquidHandler.connect_effects


# --------------------------------------------------------------------------
# L7, L8, L9: no unused public names, docstrings on public names, no private names across modules

SRC = Path(__file__).resolve().parent.parent / "src" / "labmux"


def test_l7_l8_dead_public_helpers_are_gone() -> None:
    import labmux.audit
    from labmux.history import RequestHistory

    assert not hasattr(labmux.audit, "iter_audit_file") and "iter_audit_file" not in labmux.audit.__all__
    assert not hasattr(RequestHistory, "forget_denial")


def test_l8_every_public_class_and_function_has_a_docstring() -> None:
    import ast

    missing = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        public: set[str] = set()
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets
            ):
                public = set(ast.literal_eval(node.value))
        for node in tree.body:
            if not isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            overload = any(isinstance(d, ast.Name) and d.id == "overload" for d in node.decorator_list)
            if node.name in public and not overload and ast.get_docstring(node) is None:
                missing.append(f"{path.relative_to(SRC)}:{node.lineno} {node.name}")
    assert missing == []


def test_l9_no_module_imports_another_modules_private_names() -> None:
    import ast

    found = []
    for path in sorted(SRC.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("labmux"):
                module = node.module or ""
                private_module = any(part.startswith("_") for part in module.split("."))
                for alias in node.names:
                    if alias.name.startswith("_") and not alias.name.startswith("__") and not private_module:
                        found.append(f"{path.relative_to(SRC)}: from {module} import {alias.name}")
    assert found == []


# --------------------------------------------------------------------------
# L11: the configuration format key is a number, as in driver files


@pytest.mark.parametrize(
    ("value", "hint"),
    [
        ("1", "Write 'labmux: 1' (a number, not text)."),
        (True, "Write 'labmux: 1', the configuration"),
        (1.0, ""),
    ],
)
def test_l11_the_format_key_must_be_a_whole_number(value: object, hint: str) -> None:
    with pytest.raises(ConfigurationError, match="is not the number of a configuration format") as caught:
        build_lab({"labmux": value, "devices": {}})
    assert hint in (caught.value.hint or "")
    assert "Upgrade labmux" not in (caught.value.hint or "")
    with pytest.raises(ConfigurationError, match="Upgrade labmux"):
        build_lab({"labmux": 2, "devices": {}})
    build_lab({"labmux": 1, "devices": {}})


# --------------------------------------------------------------------------
# for_other_areas of the round: P5, P12, D2, D5, D7, P16


def test_p5_a_serial_transport_without_pyserial_is_refused_when_the_lab_is_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "serial", None)
    config = {
        "devices": {
            "balance": {
                "driver": "mettler.sics_balance",
                "transport": {"type": "serial", "port": "/dev/ttyUSB9"},
            },
            "other": {"driver": "sim.balance"},
        }
    }
    with pytest.raises(ConfigurationError, match="pyserial is not installed") as caught:
        build_lab(config)
    assert "labmux[serial]" in caught.value.message
    lab = build_lab(config, strict=False)  # what labmux devices / describe show
    assert type(lab.device("balance")).__name__ == "UnbuiltDevice"
    assert config["devices"]["other"] and lab.device("other").simulated


def test_p12_a_transport_plugin_that_is_an_abstract_class_is_named_with_its_missing_methods() -> None:
    from labmux.registry import Registry
    from labmux.transports.base import BaseTransport

    class Half(BaseTransport):
        """Implements nothing."""

    reg = Registry(load_entry_points=False)
    reg.register("transports", "test_half", Half)
    config = {"devices": {"b": {"driver": "mettler.sics_balance", "transport": {"type": "test_half"}}}}
    with pytest.raises(ConfigurationError) as caught:
        build_lab(config, registry=reg)
    assert "transport plugin 'test_half' (Half) does not implement _close, _open" in caught.value.message
    assert "the settings were not accepted" not in caught.value.message


async def test_p12_an_identify_that_breaks_is_named_as_the_drivers() -> None:
    class BadIdentity(ToyScale):
        """A toy scale whose identify() has a bug."""

        driver = "test.late_bad_identity"

        async def identify(self) -> dict[str, Any]:
            raise ValueError("unexpected reply")

    device = BadIdentity("scale_9")
    with pytest.raises(LabmuxError) as caught:
        await device.connect()
    assert caught.value.message == (
        "identify() of driver 'test.late_bad_identity' failed for device 'scale_9': ValueError: unexpected reply"
    )
    assert device.state.value == "error"


async def test_p12_the_conformance_kit_names_the_device_after_the_driver() -> None:
    from labmux.sim.instruments import SimCentrifuge
    from labmux.testing import _build

    device = _build(SimCentrifuge, None)
    assert device is not None and device.id == "sim_centrifuge"


def test_p12_an_entry_point_that_names_a_missing_module_says_so() -> None:
    from labmux.registry import Plugin, Registry

    reg = Registry(load_entry_points=False)
    reg._plugins["drivers"]["acme.gone"] = Plugin(
        "drivers", "acme.gone", "acme_gone.drivers:Bath", "acme-labmux 1.2"
    )
    with pytest.raises(ConfigurationError) as caught:
        reg.get("drivers", "acme.gone")
    message = caught.value.message
    assert (
        "driver 'acme.gone' (from acme-labmux 1.2) could not be loaded: its entry point names a module "
        "that does not exist (acme_gone.drivers)" in message
    )
    assert "./" not in (caught.value.hint or "")


def test_p12_an_empty_stop_section_says_that_it_needs_a_step(tmp_path: Path) -> None:
    from labmux.declarative import load_driver_file

    text = (
        "labmux_driver: 1\ndriver: acme.empty_stop\nvendor: Acme\nmodel: X\ndescription: A test file.\n"
        "transport: {types: [serial]}\ncapabilities: []\nstop: []\n"
    )
    path = tmp_path / "x.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigurationError) as caught:
        load_driver_file(path)
    assert "stop (line 8): needs at least one step" in caught.value.message
    assert "expected a list of steps" not in caught.value.message


def test_d2_the_scaffolded_yaml_driver_restricts_its_transport_types(tmp_path: Path) -> None:
    from labmux.scaffold import new_driver

    written = new_driver("acme.stirrer", ["stirring"], out=tmp_path, yaml=True)
    text = next(path for path in written.files if path.suffix == ".yaml").read_text(encoding="utf-8")
    assert "  types: [serial, tcp]           # a lab choosing another type is refused" in text
    assert "TODO: serial, tcp or visa" not in text


async def test_d5_a_command_that_waits_for_its_device_says_what_holds_it() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high", busy_wait_s=60))
    # Ten seconds of program: it still holds the device whenever this test looks, however slow
    # the machine; the test then cancels it.
    lab.device("hs_1").options.step_s = 1.0  # type: ignore[attr-defined]
    async with lab:
        ctx = _session(Approver(True))
        program = await lab.submit("hs_1", "run_program", {"steps": 10}, ctx=ctx)
        await asyncio.sleep(0.05)
        queued = await lab.submit("hs_1", "home", {}, ctx=ctx)
        async with asyncio.timeout(10):
            while not queued.message:
                await asyncio.sleep(0.005)
        assert queued.state is JobState.QUEUED
        assert queued.message == (
            f"waiting for hs_1: {program.id} (run_program) holds it - wait for it or cancel it"
        )
        await lab.cancel(program.id)
        await queued.wait(10)
        assert queued.state is JobState.SUCCEEDED and queued.message == ""


def test_d7_lint_warns_about_a_parameter_without_a_size_limit() -> None:
    class Labelling(Capability):
        """A toy capability with a free text parameter."""

        capability_id = "acme_labelling"

        @command(risk=Risk.LOW)
        async def print_label(self, text: Annotated[str, Q(description="What to print.")]) -> None:
            """Print a label."""

    findings = [f for f in lint_capability(Labelling) if "of any size" in f.message]
    assert [(f.level, f.where) for f in findings] == [("warning", "acme_labelling.print_label.text")]


def test_p16_the_hplc_sample_hint_is_written_in_json() -> None:
    import inspect

    import labmux.sim.program_run as program_run

    source = inspect.getsource(program_run)
    assert '{"sample_id": ..., "position": ...}' in source
    assert "{'sample_id'" not in source
