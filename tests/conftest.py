from __future__ import annotations

import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import coarse_timers
from labmux import CallContext, Lab, SafetyPolicy
from labmux.safety.approval import ApprovalDecision, ApprovalRequest
from toys import ToyHeaterShaker, ToyScale


def pytest_configure(config: pytest.Config) -> None:
    # LABMUX_COARSE_TIMERS=<tick in seconds>: every event-loop timer ends on a tick, as on Windows
    # (see tests/coarse_timers.py).  A value that cannot be used stops the run before it starts.
    try:
        coarse_timers.tick_from(os.environ)
    except ValueError as exc:
        raise pytest.UsageError(str(exc)) from None


def pytest_report_header(config: pytest.Config) -> str | None:
    tick = coarse_timers.tick_from(os.environ)
    if tick is None:
        return None
    return (
        f"coarse timers ({coarse_timers.VARIABLE}): every event-loop timeout ends on a "
        f"{tick * 1000:g} ms tick - the event loop's timers only, not Windows"
    )


def backend() -> str | tuple[str, dict[str, Any]]:
    """The anyio backend for every test: asyncio, with coarse timers if LABMUX_COARSE_TIMERS asks.

    For a module that needs the fixture at a wider scope (``tests/test_driver_sila2.py``).
    """
    return coarse_timers.anyio_backend(os.environ)


@pytest.fixture
def anyio_backend() -> str | tuple[str, dict[str, Any]]:
    return backend()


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
