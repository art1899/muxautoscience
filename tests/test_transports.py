"""Stream transports, exercised through the emulator."""

from __future__ import annotations

import asyncio

import pytest

from labmux.errors import CommandTimeoutError, CommunicationError, ConfigurationError
from labmux.transports import EmulatedTransport, LineEmulator, ScriptedEmulator

pytestmark = pytest.mark.anyio


async def test_ask_and_scripted_replies() -> None:
    emulator = ScriptedEmulator({"*IDN?": "ACME,1", "T?": "25.0"})
    transport = EmulatedTransport(emulator)
    await transport.open()
    assert await transport.ask("*IDN?") == "ACME,1"
    assert await transport.ask("T?") == "25.0"
    assert emulator.received == ["*IDN?", "T?"]
    await transport.close()
    assert not transport.is_open


async def test_silence_is_a_timeout_with_a_useful_hint() -> None:
    transport = EmulatedTransport(ScriptedEmulator({}), timeout_s=0.05)
    await transport.open()
    with pytest.raises(CommandTimeoutError) as info:
        await transport.ask("HELLO?")
    assert "no response within 0.05 s" in info.value.message
    assert "powered" in (info.value.hint or "")
    assert info.value.retryable


async def test_closed_transport_refuses_io() -> None:
    transport = EmulatedTransport(ScriptedEmulator({"A": "B"}))
    with pytest.raises(CommunicationError, match="not open"):
        await transport.ask("A")


async def test_opening_is_reference_counted() -> None:
    transport = EmulatedTransport(ScriptedEmulator({"A": "B"}))
    await transport.open()
    await transport.open()
    await transport.close()
    assert transport.is_open
    assert await transport.ask("A") == "B"
    await transport.close()
    assert not transport.is_open
    await transport.close()  # extra close is harmless


async def test_concurrent_exchanges_do_not_interleave() -> None:
    class Slow(LineEmulator):
        def handle(self, line: str) -> str:
            return f"re:{line}"

    transport = EmulatedTransport(Slow())
    await transport.open()
    replies = await asyncio.gather(*(transport.ask(f"q{n}") for n in range(20)))
    assert replies == [f"re:q{n}" for n in range(20)]


async def test_exclusive_holds_the_line_for_multi_message_exchanges() -> None:
    class TwoPart(LineEmulator):
        def handle(self, line: str) -> list[str] | str:
            return ["#3", "abc"] if line == "DATA?" else "other"

    transport = EmulatedTransport(TwoPart())
    await transport.open()

    async def block() -> tuple[str, str]:
        async with transport.exclusive():
            await transport.send("DATA?")
            header = await transport.receive()
            await asyncio.sleep(0.02)
            return header, await transport.receive()

    first, other = await asyncio.gather(block(), transport.ask("X"))
    assert first == ("#3", "abc")
    assert other == "other"


async def test_unsolicited_bytes_are_discarded_before_a_query() -> None:
    transport = EmulatedTransport(ScriptedEmulator({"T?": "25.0"}))
    await transport.open()
    transport.inject(b"spurious line\n")
    assert await transport.ask("T?") == "25.0"


async def test_garbage_is_reported_as_a_communication_error() -> None:
    transport = EmulatedTransport(ScriptedEmulator({}))
    await transport.open()
    transport.inject(b"\xff\xfe\n")
    with pytest.raises(CommunicationError, match="not valid ascii"):
        await transport.receive()


def test_constructor_settings_are_validated() -> None:
    with pytest.raises(ConfigurationError, match="timeout_s must be positive"):
        EmulatedTransport(ScriptedEmulator({}), timeout_s=0)
    with pytest.raises(ConfigurationError, match="read_termination"):
        EmulatedTransport(ScriptedEmulator({}), read_termination="")
