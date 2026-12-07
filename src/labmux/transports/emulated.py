"""Emulated instruments: run real driver code with nothing plugged in.

An :class:`Emulator` plays the instrument's side of a wire protocol.  Wrapped in
an :class:`EmulatedTransport` it lets the *unmodified* driver run in tests, in
``--simulate`` mode and in demos - which is how a driver's parsing, framing and
error handling get exercised without the hardware.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from typing import Any

from labmux.transports.base import StreamTransport

__all__ = ["EmulatedTransport", "Emulator", "LineEmulator", "ScriptedEmulator"]


class Emulator(ABC):
    """The instrument's side of a byte protocol."""

    def reset(self) -> None:
        """Return to the power-on state.  Called when the transport opens."""
        return

    @abstractmethod
    def receive(self, data: bytes) -> bytes:
        """Consume bytes written by the driver; return the bytes sent back (may be empty)."""


class LineEmulator(Emulator):
    """Base for the common case: terminated text commands, terminated text replies.

    Subclasses implement :meth:`handle`, which gets one command line (without
    its terminator) and returns the reply line(s) - ``None`` for no reply.
    """

    def __init__(
        self,
        *,
        command_termination: str = "\n",
        reply_termination: str = "\n",
        encoding: str = "ascii",
    ) -> None:
        self.command_termination = command_termination.encode(encoding)
        self.reply_termination = reply_termination
        self.encoding = encoding
        self._pending = b""

    def reset(self) -> None:
        self._pending = b""

    @abstractmethod
    def handle(self, line: str) -> str | Iterable[str] | None: ...

    def receive(self, data: bytes) -> bytes:
        self._pending += data
        out: list[str] = []
        while self.command_termination in self._pending:
            raw, self._pending = self._pending.split(self.command_termination, 1)
            reply = self.handle(raw.decode(self.encoding, errors="replace").strip("\r\n"))
            if reply is None:
                continue
            out.extend([reply] if isinstance(reply, str) else list(reply))
        return "".join(line + self.reply_termination for line in out).encode(self.encoding)


class ScriptedEmulator(LineEmulator):
    """Replies from a fixed table - the quickest way to test a driver.

    ::

        ScriptedEmulator({"*IDN?": "ACME,TB-100,1234,1.0", "TEMP?": "37.02"})

    Values may be callables taking the command line.  Unknown commands get
    ``unknown`` back (default: no reply, which a driver sees as a timeout), and
    every received line is kept in :attr:`received` for assertions.
    """

    def __init__(
        self,
        replies: dict[str, str | Callable[[str], str | None] | None],
        *,
        unknown: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.replies = replies
        self.unknown = unknown
        self.received: list[str] = []

    def handle(self, line: str) -> str | None:
        self.received.append(line)
        if line not in self.replies:
            return self.unknown
        reply = self.replies[line]
        return reply(line) if callable(reply) else reply


class EmulatedTransport(StreamTransport):
    """A stream transport whose far end is an :class:`Emulator`.

    The emulator answers while it is being written to, never later.  After an
    exchange that was cut short this transport therefore resynchronises by
    emptying its buffer, without the wait for silence that a real line needs.
    """

    simulated = True

    def __init__(self, emulator: Emulator, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.emulator = emulator
        self._buffer = bytearray()
        self._arrived = asyncio.Event()

    async def _open(self) -> None:
        self.emulator.reset()
        self._buffer.clear()
        self._arrived.clear()

    async def _close(self) -> None:
        self._buffer.clear()

    async def _write(self, data: bytes) -> None:
        reply = self.emulator.receive(data)
        if reply:
            self._buffer += reply
            self._arrived.set()

    def inject(self, data: bytes) -> None:
        """Make bytes arrive unprompted (for testing unsolicited messages)."""
        self._buffer += data
        self._arrived.set()

    async def _read_until(self, terminator: bytes) -> bytes:
        while True:
            index = self._buffer.find(terminator)
            if index >= 0:
                end = index + len(terminator)
                data = bytes(self._buffer[:end])
                del self._buffer[:end]
                return data
            self._arrived.clear()
            await self._arrived.wait()

    async def _read_exactly(self, count: int) -> bytes:
        while len(self._buffer) < count:
            self._arrived.clear()
            await self._arrived.wait()
        data = bytes(self._buffer[:count])
        del self._buffer[:count]
        return data

    async def _discard_input(self) -> bytes | None:
        dropped = bytes(self._buffer)
        self._buffer.clear()
        return dropped

    async def _resync(self) -> bytes | None:
        # An emulator speaks only while it is written to: whatever it will ever
        # say to an exchange that was cut short is in the buffer already.
        # Emptying the buffer is the whole resynchronisation, and no time
        # passes - which keeps tests and rehearsals fast.  A subclass that
        # delivers replies later by itself has to wait for them here.
        return await self._discard_input()

    def describe(self) -> dict[str, Any]:
        return {"type": "emulated", "emulator": type(self.emulator).__name__}
