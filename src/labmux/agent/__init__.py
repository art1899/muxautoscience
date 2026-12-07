"""The agent: a model operating a lab through the toolset, one conversation at a time.

``labmux.agent`` is the front end that puts a language model in front of
:class:`labmux.tools.Toolset` - without handing it the keys.  An
:class:`Agent` gives the model the lab's instructions and tools, runs the tool
calls the model asks for (one at a time, through the lab's safety pipeline,
with a human approving what needs approval) and tells the front end what is
happening as a stream of small events.  The model itself sits behind
:class:`ModelBackend`: :class:`AnthropicBackend` talks to Claude, and
:class:`ScriptedBackend` follows a script, which is how the loop is tested and
how this example runs anywhere, with no account and no network::

    import asyncio
    from typing import Annotated

    from labmux import Lab, Q, Risk, Toolset, command
    from labmux.agent import Agent, ScriptedBackend, call
    from labmux.sim.base import SimDevice


    class SimStirrer(SimDevice):
        '''A stirrer that exists only in software.'''

        driver = "example.sim_stirrer"

        def sim_init(self) -> None:
            self.rpm = 0.0

        async def sim_stop(self) -> None:
            self.rpm = 0.0

        @command(risk=Risk.LOW)
        async def start_stirring(self, speed_rpm: Annotated[float, Q("rpm", ge=50, le=1500)]) -> None:
            '''Start stirring at the given speed.'''
            self.rpm = speed_rpm


    def report(outcomes):  # the scripted "model" looks at what its tool call returned
        return "It did not work." if outcomes[0].is_error else "The stirrer is running at 300 rpm."


    async def main() -> None:
        lab = Lab("example lab")
        lab.add_device(SimStirrer("stirrer_1"))
        start = call("execute_command", device_id="stirrer_1", command="start_stirring", params={"speed_rpm": 300})
        async with lab:
            agent = Agent(Toolset(lab), ScriptedBackend([start, report]))
            await agent.start()
            async for event in agent.ask("Stir at 300 rpm, please."):
                print(event.to_dict())
            await agent.close()


    asyncio.run(main())

It prints a ``tool_started`` and a ``tool_finished`` event for the command,
the words of the reply as ``text_delta`` events, and ``turn_finished``.
Replace the scripted backend by ``AnthropicBackend()`` (``pip install
'labmux[chat]'``) and the same loop is driven by Claude.

The rules the loop keeps are in :mod:`labmux.agent.loop`, the promises a
backend makes in :mod:`labmux.agent.backend`, and the check for those promises
in :mod:`labmux.agent.testing`.
"""

from __future__ import annotations

from labmux.agent.anthropic import AnthropicBackend
from labmux.agent.backend import (
    BackendUsageError,
    ModelBackend,
    ModelReply,
    NullSink,
    ReplySink,
    StopReason,
    ToolCall,
    ToolOutcome,
    match_outcomes,
)
from labmux.agent.loop import (
    Agent,
    AgentBusyError,
    AgentEvent,
    AgentLimits,
    Notice,
    ReplyDiscarded,
    TextDelta,
    ThinkingDelta,
    ToolFinished,
    ToolStarted,
    TurnFinished,
)
from labmux.agent.scripted import ScriptedBackend, call

__all__ = [
    "Agent",
    "AgentBusyError",
    "AgentEvent",
    "AgentLimits",
    "AnthropicBackend",
    "BackendUsageError",
    "ModelBackend",
    "ModelReply",
    "Notice",
    "NullSink",
    "ReplyDiscarded",
    "ReplySink",
    "ScriptedBackend",
    "StopReason",
    "TextDelta",
    "ThinkingDelta",
    "ToolCall",
    "ToolFinished",
    "ToolOutcome",
    "ToolStarted",
    "TurnFinished",
    "call",
    "match_outcomes",
]
