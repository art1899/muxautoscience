"""Transport ``acme.pipe``: a byte stream to another program's standard input and output.

Some instruments are reached through a vendor's command-line tool that
relays lines to the hardware.  This transport starts such a program and
talks to it over its stdin and stdout, so that an ordinary stream driver can
use it unchanged::

    devices:
      uv_1:
        driver: acme.uv_chamber
        transport: {type: acme.pipe, command: [python, -m, acme_labmux.driver]}

It is also the smallest complete example of a stream transport.  A subclass
of :class:`labmux.transports.StreamTransport` implements six primitives -
``_open``, ``_close``, ``_write``, ``_read_until``, ``_read_exactly`` and
``_discard_input`` - and inherits locking, time limits, resynchronisation
after an exchange that was cut short, and the text helpers (``ask``,
``send``, ``receive``) that drivers use.  Every failure leaves it as a
:class:`labmux.errors.CommunicationError` with a hint, never as a raw
``OSError``.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Sequence
from typing import Any

from labmux.errors import CommunicationError, ConfigurationError
from labmux.transports import StreamTransport

__all__ = ["PipeTransport"]

#: How long closing waits for the program to end after its stdin was closed.
_EXIT_GRACE_S = 1.0


class PipeTransport(StreamTransport):
    """Talks to a program over its stdin and stdout.

    :param command: the program and its arguments, as a list (no shell).
    The other settings are :class:`StreamTransport`'s.  They are spelt out
    rather than passed on with ``**kwargs``: labmux reads this signature to
    decide which of a driver's ``transport_defaults`` apply here (a pipe has
    no baud rate) and which settings in a lab configuration are unknown.
    """

    def __init__(
        self,
        *,
        command: Sequence[str],
        timeout_s: float = 2.0,
        write_termination: str = "\n",
        read_termination: str = "\n",
        encoding: str = "ascii",
        resync_settle_s: float = 0.2,
        resync_timeout_s: float = 2.0,
    ) -> None:
        super().__init__(
            timeout_s=timeout_s,
            write_termination=write_termination,
            read_termination=read_termination,
            encoding=encoding,
            resync_settle_s=resync_settle_s,
            resync_timeout_s=resync_timeout_s,
        )
        if isinstance(command, str) or not command or not all(isinstance(c, str) for c in command):
            raise ConfigurationError(
                "transport acme.pipe: 'command' must be a non-empty list of strings",
                hint="For example command: [python, -m, acme_labmux.driver].",
            )
        self.command = list(command)
        self._process: asyncio.subprocess.Process | None = None
        self._pump: asyncio.Task[None] | None = None
        self._buffer = bytearray()
        self._arrived: asyncio.Event | None = None
        self._ended = False

    async def _open(self) -> None:
        try:
            self._process = await asyncio.create_subprocess_exec(
                *self.command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE
            )
        except OSError as exc:
            raise CommunicationError(
                f"cannot start {self.command[0]!r}: {exc.strerror or exc}",
                hint="Check the transport's 'command': the program must exist and be executable.",
            ) from exc
        self._buffer.clear()
        self._arrived = asyncio.Event()  # created here: it belongs to the loop that opens
        self._ended = False
        self._pump = asyncio.create_task(self._read_forever(self._process))

    async def _read_forever(self, process: asyncio.subprocess.Process) -> None:
        """Move what the program writes into the buffer as it arrives."""
        assert process.stdout is not None
        try:
            while chunk := await process.stdout.read(4096):
                self._buffer += chunk
                self._signal()
        finally:
            self._ended = True
            self._signal()

    def _signal(self) -> None:
        if self._arrived is not None:
            self._arrived.set()

    async def _close(self) -> None:
        process, self._process = self._process, None
        pump, self._pump = self._pump, None
        if process is not None and process.returncode is None:
            if process.stdin is not None:
                process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), _EXIT_GRACE_S)
            except TimeoutError:
                process.kill()
                await process.wait()
        if pump is not None:
            pump.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pump
        self._buffer.clear()

    async def _write(self, data: bytes) -> None:
        process = self._process
        if process is None or process.stdin is None or self._ended:
            raise CommunicationError(
                f"{self.command[0]!r} is not running", hint="Reconnect the device to start it again."
            )
        try:
            process.stdin.write(data)
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise CommunicationError(
                f"{self.command[0]!r} stopped reading: {exc}", hint="Reconnect the device to start it again."
            ) from exc

    def _clear(self) -> None:
        # Cleared before the buffer is looked at, so that bytes which arrive after the look
        # still wake the reader up.
        if self._arrived is not None:
            self._arrived.clear()

    async def _more(self) -> None:
        """Wait until more bytes arrive; fail if the program has ended."""
        if self._ended or self._arrived is None:
            raise CommunicationError(
                f"{self.command[0]!r} has ended", hint="Reconnect the device to start it again."
            )
        await self._arrived.wait()

    async def _read_until(self, terminator: bytes) -> bytes:
        while True:
            self._clear()
            index = self._buffer.find(terminator)
            if index >= 0:
                break
            await self._more()
        end = index + len(terminator)
        data = bytes(self._buffer[:end])
        del self._buffer[:end]
        return data

    async def _read_exactly(self, count: int) -> bytes:
        while True:
            self._clear()
            if len(self._buffer) >= count:
                break
            await self._more()
        data = bytes(self._buffer[:count])
        del self._buffer[:count]
        return data

    async def _discard_input(self) -> None:
        self._buffer.clear()

    def describe(self) -> dict[str, Any]:
        return {"type": "acme.pipe", "command": self.command[0], "timeout_s": self.timeout_s}
