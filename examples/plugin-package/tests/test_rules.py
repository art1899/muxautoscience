"""The safety rule: it refuses, it asks for a person, and nothing it says can let a request through."""

from __future__ import annotations

import pytest
from labmux import CallContext, Lab, SafetyPolicy
from labmux.config import build_lab
from labmux.errors import ApprovalUnavailableError, ConfigurationError, SafetyViolationError
from labmux.safety.policy import StandingApproval
from labmux.transports import EmulatedTransport

from acme_labmux.driver import AcmeUvChamber, AcmeUvEmulator
from acme_labmux.rules import UvExposureLimit

pytestmark = pytest.mark.anyio

SCRIPT = CallContext(actor="script:test")  # no approver: whatever needs a person is refused at once


def lab_with(rule: UvExposureLimit) -> Lab:
    # A standing approval covers every exposure as far as the lab's own risk rule is concerned.
    policy = SafetyPolicy(
        allow=[StandingApproval(device="uv_1", command="expose_uv", reason="test")],
    )
    lab = Lab("test", policy=policy, rules=[rule])
    transport = EmulatedTransport(AcmeUvEmulator(), write_termination="\r\n", read_termination="\r\n")
    lab.add_device(AcmeUvChamber("uv_1", transport=transport, simulated=True))
    return lab


async def test_short_exposures_pass() -> None:
    async with lab_with(UvExposureLimit(confirm_above_s=1, refuse_above_s=2)) as lab:
        job = await lab.execute("uv_1", "expose_uv", {"intensity_pct": 50, "duration_s": 0.05}, ctx=SCRIPT)
    assert job.state.value == "succeeded", job.error


async def test_long_exposures_are_refused() -> None:
    async with lab_with(UvExposureLimit(refuse_above_s=2)) as lab:
        with pytest.raises(SafetyViolationError, match="longer than 2 s are not allowed"):
            await lab.submit("uv_1", "expose_uv", {"intensity_pct": 50, "duration_s": 3}, ctx=SCRIPT)


async def test_a_standing_approval_does_not_cover_what_the_rule_asks_a_person_about() -> None:
    async with lab_with(UvExposureLimit(confirm_above_s=1)) as lab:
        job = await lab.execute("uv_1", "expose_uv", {"intensity_pct": 50, "duration_s": 1.5}, ctx=SCRIPT)
    assert job.state.value == "denied"
    assert job.error is not None
    assert job.error["code"] == ApprovalUnavailableError.code


async def test_the_rule_is_found_by_name_from_a_lab_configuration() -> None:
    config = {
        "safety": {"rules": [{"use": "acme.uv_exposure_limit", "options": {"refuse_above_s": 600}}]},
        "devices": {"uv_1": {"driver": "acme.uv_chamber", "simulate": True}},
    }
    lab = build_lab(config)
    assert any(isinstance(rule, UvExposureLimit) for rule in lab.safety.rules)


def test_a_rule_without_limits_is_a_configuration_error() -> None:
    with pytest.raises(ConfigurationError, match="needs confirm_above_s"):
        UvExposureLimit()
