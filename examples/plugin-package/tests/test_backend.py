"""The backend keeps the contract, and the agent loop runs on it."""

from __future__ import annotations

import pytest
from labmux import Lab, Toolset
from labmux.agent import Agent, TurnFinished
from labmux.agent.testing import check_backend_contract

from acme_labmux.backend import StatusBackend

pytestmark = pytest.mark.anyio


async def test_keeps_the_backend_contract() -> None:
    report = await check_backend_contract(StatusBackend)
    assert report.ok, report.summary()


async def test_answers_with_the_lab_status() -> None:
    backend = StatusBackend()
    async with Lab("status test") as lab:
        agent = Agent(Toolset(lab), backend)
        await agent.start()
        events = [event async for event in agent.ask("How is the lab?")]
        await agent.close()
    assert isinstance(events[-1], TurnFinished)
    assert backend.history[-1][1].text.startswith("Lab status: ")
