from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from labmux import CallContext, Lab, SafetyPolicy
from labmux.safety.approval import ApprovalDecision, ApprovalRequest
from toys import ToyHeaterShaker, ToyScale


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Approver:
    """A scripted human: records what it was asked and answers as told."""

    def __init__(self, answer: bool | None = True, comment: str = "") -> None:
        self.answer = answer
        self.comment = comment
        self.requests: list[ApprovalRequest] = []

    async def __call__(self, request: ApprovalRequest) -> ApprovalDecision | None:
        self.requests.append(request)
        if self.answer is None:
            return None
        return ApprovalDecision(self.answer, "pat", "test", self.comment)


@pytest.fixture
def approver() -> Approver:
    return Approver(True)


@pytest.fixture
def ctx(approver: Approver) -> CallContext:
    # A labmux-owned prompt answered by a person at the bench: it says so.
    return CallContext(actor="pat", source="test", approver=approver, approver_trust="operator")


def make_lab(policy: SafetyPolicy | None = None, **kwargs: object) -> Lab:
    lab = Lab("test lab", description="A lab for tests.", policy=policy, **kwargs)  # type: ignore[arg-type]
    lab.add_device(ToyHeaterShaker("hs_1", name="Heater-shaker", notes="Holds a 96-well plate."))
    lab.add_device(ToyScale("scale_1"))
    return lab


@pytest.fixture
async def lab() -> AsyncIterator[Lab]:
    lab = make_lab()
    async with lab:
        yield lab


@pytest.fixture
def hs(lab: Lab) -> ToyHeaterShaker:
    device = lab.device("hs_1")
    assert isinstance(device, ToyHeaterShaker)
    return device


@pytest.fixture
def scale(lab: Lab) -> ToyScale:
    device = lab.device("scale_1")
    assert isinstance(device, ToyScale)
    return device
