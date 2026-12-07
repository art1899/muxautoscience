"""SerialTransport, against pyserial's ``loop://`` URL, pseudo-terminal pairs and device servers.

Most tests start an ``Instrument``: a pseudo-terminal pair whose slave side the
transport opens as its serial port, while the test plays the instrument on the
master side.  That is real file-descriptor I/O through pyserial's POSIX code,
including the far end vanishing (closing the master is what an unplugged USB
adapter looks like to a reader).  Where the exact moment matters - a reply that
comes too late, the instrument going away - the test drives the master side by
hand instead of with delays, so that the outcome does not depend on timing.

``socket://`` and ``rfc2217://`` ports get a ``DeviceServer`` on ``127.0.0.1``.
What no real port does on request - a driver that never comes back from a call,
a write that fails while reading goes on, input that waits in the operating
system at the very moment the reader thread is elsewhere - is played by a
``FakePort`` in pyserial's place.

Every test checks that the transport's threads are gone at the end (``threads``
fixture): a reader thread that outlives its port keeps the port, and the
process, busy.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import gc
import hashlib
import importlib
import os
import select
import socket
import struct
import sys
import textwrap
import threading
import time
import traceback
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator, Mapping
from typing import Any, Self

import pytest
import yaml

from labmux.errors import CommandTimeoutError, CommunicationError, ConfigurationError
from labmux.transports.serial import SerialTransport

serial = pytest.importorskip("serial")

pytestmark = pytest.mark.anyio

needs_pty = pytest.mark.skipif(not hasattr(os, "openpty"), reason="needs pseudo-terminals (POSIX)")


async def eventually(condition: Callable[[], object], within_s: float = 10.0) -> None:
    """Wait until ``condition()`` is true; fail, rather than hang, if it never is."""
    async with asyncio.timeout(within_s):
        while not condition():
            await asyncio.sleep(0.001)


@pytest.fixture(autouse=True)
def threads() -> Iterator[None]:
    """No test may leave a thread behind (the tests themselves wait for theirs to end).

    A thread that has been told to end may take a moment to do so on a slow machine: it is given
    ten seconds, and one that is still there then has been left behind.
    """
    before = threading.active_count()
    yield
    deadline = time.monotonic() + 10
    while threading.active_count() > before and time.monotonic() < deadline:
        time.sleep(0.005)
    assert threading.active_count() == before, [thread.name for thread in threading.enumerate()]


class Instrument:
    """A pseudo-terminal pair that plays the instrument for one test.

    The transport opens ``port`` (the slave side).  ``behave`` runs once, with a
    stream reader that receives what the transport writes and the instrument
    itself to answer with :meth:`write`.  The test holds a slave descriptor of
    its own, so that the master side does not see an end of input while the
    transport has the port closed.
    """

    def __init__(self, behave: Behaviour | None = None, *, listening: bool = True) -> None:
        self._behave = behave if behave is not None else echo
        self._listening = listening
        self.master, self._slave = os.openpty()
        self.port = os.ttyname(self._slave)
        os.set_blocking(self.master, False)
        self.reader = asyncio.StreamReader()
        self.received = bytearray()
        self._out = bytearray()
        self._task: asyncio.Task[None] | None = None
        self.gone = False

    async def __aenter__(self) -> Self:
        loop = asyncio.get_running_loop()
        if self._listening:
            loop.add_reader(self.master, self._readable)
        self._task = loop.create_task(self._behave(self.reader, self))
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        self.hang_up()
        os.close(self._slave)

    def listen(self) -> None:
        """Start reading what the transport sends (for an instrument created with ``listening=False``)."""
        asyncio.get_running_loop().add_reader(self.master, self._readable)

    def _readable(self) -> None:
        try:
            data = os.read(self.master, 65536)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            self.reader.feed_eof()
            asyncio.get_running_loop().remove_reader(self.master)
            return
        self.received += data
        self.reader.feed_data(data)

    def write(self, data: bytes) -> None:
        """Send ``data`` to the transport, now."""
        if self.gone:
            return
        self._out += data
        self._flush()

    def _flush(self) -> None:
        loop = asyncio.get_running_loop()
        while self._out and not self.gone:
            try:
                sent = os.write(self.master, self._out)
            except BlockingIOError:
                loop.add_writer(self.master, self._flush)
                return
            del self._out[:sent]
        if not self.gone:
            loop.remove_writer(self.master)

    async def drain(self) -> None:
        while self._out and not self.gone:
            await asyncio.sleep(0.001)
            # Try again from here too, rather than only when the event loop reports that the master
            # takes more.  On macOS that report can fail to come: opening the port throws away the
            # input that waits on the slave side, and a write that was waiting for room then never
            # hears that there is room, so the instrument would fall silent for good.
            self._flush()

    def hang_up(self) -> None:
        """The instrument goes away: what the port sees when a USB adapter is unplugged."""
        if self.gone:
            return
        self.gone = True
        loop = asyncio.get_running_loop()
        loop.remove_reader(self.master)
        loop.remove_writer(self.master)
        os.close(self.master)


Behaviour = Callable[[asyncio.StreamReader, Instrument], Coroutine[Any, Any, None]]


async def echo(reader: asyncio.StreamReader, instrument: Instrument) -> None:
    """Answer every line with ``re:<line>``."""
    while line := await reader.readline():
        instrument.write(b"re:" + line)


async def silent(reader: asyncio.StreamReader, instrument: Instrument) -> None:
    """Take whatever comes and never answer."""
    while await reader.read(65536):
        pass


def scripted(replies: Mapping[str, str]) -> Behaviour:
    """Answer the listed commands and stay silent on every other."""

    async def behave(reader: asyncio.StreamReader, instrument: Instrument) -> None:
        while line := await reader.readline():
            reply = replies.get(line.decode().strip())
            if reply is not None:
                instrument.write(reply.encode() + b"\n")

    return behave


@contextlib.asynccontextmanager
async def connected(instrument: Instrument, **settings: Any) -> AsyncIterator[SerialTransport]:
    """An open transport to ``instrument``, closed again at the end whatever happened to it."""
    transport = SerialTransport(port=instrument.port, **settings)
    await transport.open()
    try:
        yield transport
    finally:
        async with asyncio.timeout(5):
            await transport.close()


class DeviceServer:
    """A serial device server on ``127.0.0.1`` for one test, with an instrument behind it.

    Raw by default - bytes in, bytes out: what pyserial's ``socket://`` talks
    to - or RFC 2217, with pyserial's own ``PortManager`` doing the protocol.
    The instrument answers the commands in ``replies`` (``None``: not at all)
    and every other line with ``re:<line>``.
    """

    def __init__(self, replies: Mapping[str, str | None] | None = None, *, rfc2217: bool = False) -> None:
        self._replies = dict(replies or {})
        self._rfc2217 = rfc2217
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self._clients: list[tuple[asyncio.StreamWriter, Callable[[bytes], bytes]]] = []
        self.settings: dict[str, Any] = {}  # the port settings an RFC 2217 client asked for
        self.address = ""

    @property
    def url(self) -> str:
        return f"{'rfc2217' if self._rfc2217 else 'socket'}://{self.address}"

    async def __aenter__(self) -> Self:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.address = f"127.0.0.1:{self._server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        assert self._server is not None
        self._server.close()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for writer, _ in self._clients:
            writer.transport.abort()
        await asyncio.sleep(0)  # the aborted connections are released on the next pass of the loop
        await self._server.wait_closed()

    def say(self, data: bytes) -> None:
        """The instrument sends ``data`` now, unasked."""
        for writer, framed in self._clients:
            writer.write(framed(data))

    def hang_up(self, *, reset: bool = False) -> None:
        """The device server drops its clients, as when it is switched off.

        With ``reset`` the connections are not closed but reset, as when the
        device server crashes or its power is cut and comes back.
        """
        for writer, _ in self._clients:
            if reset:
                # Linger time zero: closing sends a reset instead of a goodbye.
                linger = struct.pack("HH" if os.name == "nt" else "ii", 1, 0)
                writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
            writer.transport.abort()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        backend: Any = None
        manager: Any = None
        if self._rfc2217:
            # The PortManager applies what the client asks for to a port of its own.  Here that is
            # a loop:// port: it takes every setting and needs no hardware.
            backend = serial.serial_for_url("loop://", timeout=0)
            manager = importlib.import_module("serial.rfc2217").PortManager(backend, writer)

        def payload(data: bytes) -> bytes:
            return data if manager is None else b"".join(manager.filter(data))

        def framed(data: bytes) -> bytes:
            return data if manager is None else b"".join(manager.escape(data))

        self._clients.append((writer, framed))
        rest = b""
        try:
            while data := await reader.read(65536):
                *lines, rest = (rest + payload(data)).split(b"\n")
                if backend is not None:
                    names = ("baudrate", "bytesize", "parity", "stopbits")
                    self.settings = {name: getattr(backend, name) for name in names}
                for line in lines:
                    command = line.decode()
                    reply = self._replies.get(command, f"re:{command}")
                    if reply is not None:
                        writer.write(framed(reply.encode() + b"\n"))
        except ConnectionError:
            pass  # the client left first
        finally:
            self._tasks.discard(task)
            if backend is not None:
                backend.close()


class FakePort:
    """Stands in for the port object that pyserial makes, with a driver that can be made to misbehave.

    Nothing ever arrives: ``read`` waits ``timeout`` seconds like a quiet port
    does - or, with ``stuck`` set, until ``release`` is set, like a driver that
    does not come back.  ``unsent`` bytes wait to go out; they go only if
    ``leaving``.  A write raises ``write_fails`` if that is set, and with
    ``write_stuck`` it does not come back before ``release`` either.  ``events``
    is what was done to the port, in order.
    """

    def __init__(self, *, unsent: int = 0, leaving: bool = False) -> None:
        self.is_open = False
        self.timeout = 0.05
        self.write_timeout: float | None = None
        self.stuck = False
        self.release = threading.Event()
        self.write_fails: Exception | None = None
        self.write_stuck = False
        self.events: list[str] = []
        self._reading = False
        self._unsent = unsent
        self._leaving = leaving

    def open(self) -> None:
        self.is_open = True

    def close(self) -> None:
        self.events.append("close, with a read still under way" if self._reading else "close")
        self.is_open = False

    @property
    def in_waiting(self) -> int:
        return 0

    def read(self, size: int = 1) -> bytes:
        self._reading = True
        try:
            self.release.wait(None if self.stuck else self.timeout)
        finally:
            self._reading = False
        return b""

    def write(self, data: bytes) -> int:
        if self.write_fails is not None:
            raise self.write_fails
        if self.write_stuck:
            self.release.wait()
        return len(data)

    @property
    def out_waiting(self) -> int:
        if self._leaving:
            self._unsent = max(0, self._unsent - 40)
        return self._unsent

    def reset_output_buffer(self) -> None:
        self.events.append(f"reset_output_buffer, dropping {self._unsent}")
        self._unsent = 0


class AnsweringFakePort(FakePort):
    """A ``FakePort`` with an instrument behind it, and with reads that can be interrupted.

    The instrument answers the commands in ``replies``.  :meth:`arrives` puts
    bytes where the operating system keeps them for the port *without* waking
    the read that is under way: the moment at which input is there and the
    reader thread has not come round to it.  ``cancel_read`` ends a read
    empty-handed even then, as pyserial's does.

    Fetching input that waits takes the thread that asks for it several passes
    of the event loop: a reader thread that the processor keeps waiting while
    the event loop gets ahead, made exact.  Create it inside the event loop.
    """

    def __init__(self, replies: Mapping[str, str]) -> None:
        super().__init__()
        self._replies = dict(replies)
        self._loop = asyncio.get_running_loop()
        self._held = bytearray()
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._cancelled = False
        self._unfinished = b""

    def arrives(self, data: bytes) -> None:
        with self._lock:
            self._held += data

    def cancel_read(self) -> None:
        self._cancelled = True
        self._wake.set()

    @property
    def in_waiting(self) -> int:
        return len(self._held)

    def read(self, size: int = 1) -> bytes:
        if not self._held:
            self._wake.wait(self.timeout)
            self._wake.clear()
            cancelled, self._cancelled = self._cancelled, False
            if cancelled or not self._held:
                return b""
        for _ in range(5):  # the event loop gets this many passes ahead, whatever it has to do
            passed = threading.Event()
            self._loop.call_soon_threadsafe(passed.set)
            passed.wait(1)
        with self._lock:
            data = bytes(self._held[:size])
            del self._held[:size]
        return data

    def write(self, data: bytes) -> int:
        *lines, self._unfinished = (self._unfinished + data).split(b"\n")
        for line in lines:
            reply = self._replies.get(line.decode())
            if reply is not None:
                self.arrives(reply.encode() + b"\n")
                self._wake.set()  # a reply, unlike what arrives() brings, is noticed at once
        return len(data)


def in_place_of_pyserial(monkeypatch: pytest.MonkeyPatch, port: FakePort) -> None:
    """Whatever port the transport asks pyserial for, it gets ``port``."""

    def make(url: str, **settings: Any) -> FakePort:
        port.timeout = settings["timeout"]
        return port

    monkeypatch.setattr(serial, "serial_for_url", make)


def unused_address() -> str:
    """An address on this machine where nothing listens."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"127.0.0.1:{probe.getsockname()[1]}"


def in_an_event_loop_of_its_own(work: Callable[[], Coroutine[Any, Any, object]]) -> None:
    """Run ``work()`` in another event loop, which ends with it - like an earlier ``asyncio.run()``.

    In another thread, because this one has its event loop already.
    """
    thread = threading.Thread(target=lambda: asyncio.run(work()))
    thread.start()
    thread.join()


def ports_made(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The port objects that pyserial makes from now on, as the transport gets them."""
    made: list[Any] = []
    real = serial.serial_for_url

    def spy(*args: Any, **kwargs: Any) -> Any:
        made.append(real(*args, **kwargs))
        return made[-1]

    monkeypatch.setattr(serial, "serial_for_url", spy)
    return made


@contextlib.contextmanager
def ports_listed(monkeypatch: pytest.MonkeyPatch, *names: str) -> Iterator[None]:
    """Make ``serial.tools.list_ports`` report exactly ``names``."""
    from serial.tools import list_ports

    class Found:
        def __init__(self, device: str) -> None:
            self.device = device
            self.description = "USB-Serial Controller"

    monkeypatch.setattr(list_ports, "comports", lambda *args, **kwargs: [Found(n) for n in names])
    yield


# -- exchanges ----------------------------------------------------------


@needs_pty
async def test_ask_sends_one_terminated_line_and_returns_the_reply_without_its_termination() -> None:
    async def behave(reader: asyncio.StreamReader, instrument: Instrument) -> None:
        while True:
            await reader.readuntil(b"\r")
            instrument.write(b"ACME,MODEL 7,1.0\r\n")

    async with (
        Instrument(behave) as instrument,
        connected(instrument, write_termination="\r", read_termination="\r\n") as transport,
    ):
        assert await transport.ask("*IDN?") == "ACME,MODEL 7,1.0"
        assert await transport.ask("*IDN?") == "ACME,MODEL 7,1.0"
    assert instrument.received == b"*IDN?\r*IDN?\r"


async def test_the_loop_url_works_without_hardware() -> None:
    transport = SerialTransport(port="loop://", baudrate=115200)
    await transport.open()
    try:
        assert await transport.ask("*IDN?") == "*IDN?"  # a loopback answers with the command itself
        await transport.send("first")
        await transport.send("second")
        assert await transport.receive() == "first"
        assert await transport.receive() == "second"
    finally:
        await transport.close()


@needs_pty
async def test_a_reply_split_across_chunks_is_put_together() -> None:
    async def behave(reader: asyncio.StreamReader, instrument: Instrument) -> None:
        while await reader.readline():
            for piece in (b"+1", b"2.5\r", b"\n"):  # the last split is inside the termination
                instrument.write(piece)
                await asyncio.sleep(0.005)

    async with Instrument(behave) as instrument, connected(instrument, read_termination="\r\n") as transport:
        assert await transport.ask("VOLT?") == "+12.5"
        assert await transport.ask("VOLT?") == "+12.5"


@needs_pty
async def test_replies_that_arrive_together_are_handed_out_one_at_a_time() -> None:
    async def behave(reader: asyncio.StreamReader, instrument: Instrument) -> None:
        await reader.readline()
        instrument.write(b"first\nsecond\nthi")
        await reader.readline()
        instrument.write(b"rd\n")

    async with Instrument(behave) as instrument, connected(instrument) as transport:
        assert await transport.ask("ALL?") == "first"
        assert await transport.receive() == "second"
        await transport.send("MORE")
        assert await transport.receive() == "third"


@needs_pty
async def test_a_binary_block_is_read_exactly_and_exclusive_still_holds_the_transport() -> None:
    block = bytes(range(256)) * 400  # line feeds all over

    async def behave(reader: asyncio.StreamReader, instrument: Instrument) -> None:
        while await reader.readline():
            instrument.write(b"#%d\n" % len(block) + block + b"\n")

    # ``exclusive`` is also a setting of this transport; the method drivers use must survive it.
    async with Instrument(behave) as instrument, connected(instrument, exclusive=True) as transport:
        for _ in range(2):
            async with transport.exclusive():
                await transport.send("CURVE?")
                header = await transport.receive()
                data = await transport.read_exactly(int(header[1:]))
                assert await transport.read_exactly(1) == b"\n"
            assert data == block


@needs_pty
async def test_concurrent_asks_do_not_interleave() -> None:
    batches: list[int] = []

    async def behave(reader: asyncio.StreamReader, instrument: Instrument) -> None:
        rest = b""
        while chunk := await reader.read(65536):
            *commands, rest = (rest + chunk).split(b"\n")
            # More than one command at once means that the second was sent before the first was answered.
            batches.append(len(commands))
            for command in commands:
                await asyncio.sleep(0.001)
                instrument.write(b"re:" + command + b"\n")

    async with Instrument(behave) as instrument, connected(instrument) as transport:
        replies = await asyncio.gather(*(transport.ask(f"q{n}") for n in range(20)))
    assert replies == [f"re:q{n}" for n in range(20)]
    assert batches == [1] * 20


# -- silence, and replies that come too late --------------------------------


@needs_pty
async def test_silence_is_a_timeout_with_a_useful_hint() -> None:
    async with Instrument(silent) as instrument, connected(instrument) as transport:
        with pytest.raises(CommandTimeoutError) as info:
            await transport.ask("HELLO?", timeout_s=0.05)
        assert "no response within 0.05 s" in info.value.message
        assert "powered" in (info.value.hint or "")
        assert info.value.retryable


@needs_pty
async def test_a_late_reply_is_not_taken_for_the_answer_to_the_next_command() -> None:
    async with Instrument(scripted({"FAST?": "fast"})) as instrument, connected(instrument) as transport:
        with pytest.raises(CommandTimeoutError):
            await transport.ask("SLOW?", timeout_s=0.05)
        instrument.write(b"slow\n")  # the answer to SLOW?, after all
        await asyncio.sleep(0.02)  # ... and it has arrived before the next command goes out
        assert await transport.ask("FAST?") == "fast"
        assert await transport.ask("FAST?") == "fast"


@needs_pty
async def test_a_late_reply_still_on_its_way_from_the_reader_thread_is_discarded_too() -> None:
    async with Instrument(scripted({"FAST?": "fast"})) as instrument, connected(instrument) as transport:
        with pytest.raises(CommandTimeoutError):
            await transport.ask("SLOW?", timeout_s=0.05)
        instrument.write(b"slow\n")
        # Blocking on purpose: the reader thread takes the late reply and posts it to the event loop,
        # which does not run before the next ask.  Clearing the buffer alone would miss it.
        time.sleep(0.05)  # noqa: ASYNC251
        assert await transport.ask("FAST?") == "fast"
        assert await transport.ask("FAST?") == "fast"


async def test_a_late_reply_that_the_reader_thread_has_not_fetched_yet_is_discarded_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = AnsweringFakePort({"FAST?": "fast"})
    in_place_of_pyserial(monkeypatch, port)
    transport = SerialTransport(port="/dev/ttyUSB7")
    await transport.open()
    try:
        with pytest.raises(CommandTimeoutError):
            await transport.ask("SLOW?", timeout_s=0.05)
        # The answer to SLOW?, after all - and the next command comes at the very moment when the
        # operating system has it and the reader thread has not fetched it.  Asking the reader
        # thread whether it is done is not enough then: it has to look first, however long the
        # event loop is kept waiting for the answer.
        port.arrives(b"slow\n")
        assert await transport.ask("FAST?") == "fast"
        assert await transport.ask("FAST?") == "fast"
    finally:
        await transport.close()


async def test_the_resynchronisation_says_what_it_threw_away(monkeypatch: pytest.MonkeyPatch) -> None:
    port = AnsweringFakePort({"FAST?": "fast"})
    in_place_of_pyserial(monkeypatch, port)
    transport = SerialTransport(port="/dev/ttyUSB7")
    await transport.open()
    try:
        with pytest.raises(CommandTimeoutError):
            await transport.ask("SLOW?", timeout_s=0.05)
        mark = transport.resync_mark()
        port.arrives(b"slow\n")  # the answer to SLOW?, after all, and not fetched yet
        assert await transport.ask("FAST?") == "fast"
        assert transport.dropped_in_resync(mark) == b"slow\n"
    finally:
        await transport.close()


@needs_pty
async def test_a_late_reply_that_comes_while_the_next_command_waits_for_silence_is_thrown_away_too() -> None:
    async with Instrument(scripted({"FAST?": "fast"})) as instrument, connected(instrument) as transport:
        with pytest.raises(CommandTimeoutError):
            await transport.ask("SLOW?", timeout_s=0.05)
        # After an exchange that was cut short the transport listens until the line has been
        # silent for a while (0.2 s unless set otherwise) before it writes again.  The answer to
        # SLOW? comes in that time, in two pieces, and whichever is first in the event loop's
        # hands - a piece of it or the end of the wait - none of it may pass for the next reply.
        loop = asyncio.get_running_loop()
        loop.call_later(0.03, instrument.write, b"sl")
        loop.call_later(0.08, instrument.write, b"ow\n")
        assert await transport.ask("FAST?") == "fast"
        assert await transport.ask("FAST?") == "fast"


@needs_pty
@pytest.mark.parametrize("seen_by_the_event_loop", [True, False])
async def test_what_the_instrument_says_unasked_is_not_taken_for_the_answer_to_the_next_command(
    seen_by_the_event_loop: bool,
) -> None:
    async with Instrument(scripted({"FAST?": "fast"})) as instrument, connected(instrument) as transport:
        assert await transport.ask("FAST?") == "fast"
        # No exchange was cut short, so nothing makes the transport listen for silence before it
        # writes: throwing away what has arrived is all that stands between this line and the
        # next reply.
        instrument.write(b"KEY PRESSED\n")
        if seen_by_the_event_loop:
            await asyncio.sleep(0.02)  # it has arrived, and the transport has it
        else:
            # Blocking on purpose: the reader thread takes the line and posts it to the event
            # loop, which has not run since.  Clearing the buffer alone would miss it.
            time.sleep(0.05)  # noqa: ASYNC251
        assert await transport.ask("FAST?") == "fast"
        assert await transport.ask("FAST?") == "fast"


async def test_what_the_instrument_says_unasked_is_fetched_and_thrown_away_before_a_command_goes_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = AnsweringFakePort({"FAST?": "fast"})
    in_place_of_pyserial(monkeypatch, port)
    transport = SerialTransport(port="/dev/ttyUSB7")
    await transport.open()
    try:
        assert await transport.ask("FAST?") == "fast"
        # The operating system has the line and the reader thread has not fetched it, and no
        # exchange was cut short.  The reader thread has to look before it says that it has
        # nothing more: no wait for silence comes after it here.
        port.arrives(b"KEY PRESSED\n")
        assert await transport.ask("FAST?") == "fast"
        assert await transport.ask("FAST?") == "fast"
    finally:
        await transport.close()


@needs_pty
async def test_an_instrument_that_keeps_talking_after_a_timeout_is_not_sent_the_next_command() -> None:
    async def chatter(reader: asyncio.StreamReader, instrument: Instrument) -> None:
        while True:
            instrument.write(b"noise\n" * 200)
            await instrument.drain()
            await asyncio.sleep(0)

    async with (
        Instrument(chatter) as instrument,
        # A quiet window long against a slow machine's pauses: the chatter is never silent that long.
        connected(instrument, resync_settle_s=1.0, resync_timeout_s=2.0) as transport,
    ):
        await transport.send("START")
        with pytest.raises(CommandTimeoutError):
            await transport.read_until(b"DONE\n", timeout_s=0.05)  # the reply does not come to an end
        # Which line of this stream would be the answer to the next command?  None can be known to
        # be.  The transport waits for the line to fall silent, as long as it was told to, and
        # then refuses to send: that is not a reply that is late, but a line that cannot be used.
        with pytest.raises(CommunicationError) as info:
            await transport.ask("STATUS?")
        assert not isinstance(info.value, CommandTimeoutError)
        assert "within 2 s" in info.value.message
        assert "nothing was sent" in info.value.message
        assert info.value.hint
        await eventually(lambda: b"START\n" in instrument.received)
        await asyncio.sleep(0.02)
        assert b"STATUS?" not in instrument.received


@needs_pty
async def test_a_cancelled_ask_leaves_the_transport_usable() -> None:
    async with Instrument(scripted({"FAST?": "fast"})) as instrument, connected(instrument) as transport:
        asking = asyncio.create_task(transport.ask("SLOW?"))
        await eventually(lambda: b"SLOW?\n" in instrument.received)  # the reply is being waited for
        asking.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asking
        instrument.write(b"slow\n")  # the reply nobody waits for any more
        await asyncio.sleep(0.02)
        assert await transport.ask("FAST?") == "fast"


@needs_pty
async def test_a_cancelled_read_loses_no_bytes() -> None:
    async with Instrument(silent) as instrument, connected(instrument) as transport:
        instrument.write(b"+12")
        reading = asyncio.create_task(transport.receive())
        await asyncio.sleep(0.02)  # the first half has arrived, the read waits for the rest
        reading.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reading
        instrument.write(b".5\n")
        assert await transport.receive() == "+12.5"


@needs_pty
async def test_a_read_that_times_out_keeps_what_had_arrived_for_the_next_read() -> None:
    async with Instrument(silent) as instrument, connected(instrument) as transport:
        instrument.write(b"abc")
        with pytest.raises(CommandTimeoutError):
            await transport.read_exactly(6, timeout_s=0.05)
        instrument.write(b"def")
        assert await transport.read_exactly(6) == b"abcdef"


@needs_pty
async def test_an_instrument_that_never_stops_talking_cannot_stall_ask() -> None:
    async def chatter(reader: asyncio.StreamReader, instrument: Instrument) -> None:
        while True:
            instrument.write(b"noise\n" * 200)
            await instrument.drain()
            await asyncio.sleep(0)

    async with Instrument(chatter) as instrument, connected(instrument) as transport:
        async with asyncio.timeout(10):  # throwing old input away must give up when there is always more
            reply = await transport.ask("STATUS?")
        assert "noise".endswith(reply)  # whatever line was passing; the cut may be inside it


@needs_pty
async def test_unread_input_is_bounded_and_none_of_it_is_lost() -> None:
    total, piece = 8 * 1024 * 1024, 64 * 1024
    sent = 0
    expected = hashlib.sha256()

    async def flood(instrument: Instrument) -> None:
        nonlocal sent
        for n in range(total // piece):
            block = bytes([n % 251]) * piece
            expected.update(block)
            instrument.write(block)
            await instrument.drain()
            sent += piece

    async with Instrument(silent) as instrument, connected(instrument, timeout_s=30) as transport:
        flooding = asyncio.create_task(flood(instrument))  # once the port is open: opening drops old input
        while True:  # nobody reads: wait until the instrument cannot get rid of any more
            before = sent
            await asyncio.sleep(0.05)
            if sent and sent == before:
                break
        assert sent < total  # held back in the instrument, not swallowed into memory
        data = await transport.read_exactly(total)
        await flooding
        assert hashlib.sha256(data).hexdigest() == expected.hexdigest()


# -- device servers ----------------------------------------------------------

# pyserial 3.5 starts the thread of an rfc2217:// port with calls that Python has deprecated.
PYSERIAL_THREAD_CALLS = "ignore:set(Daemon|Name)\\(\\) is deprecated:DeprecationWarning"


async def test_a_long_reply_from_a_raw_device_server_arrives_in_good_time() -> None:
    # Long enough that reading it a byte at a time, which is all that pyserial's socket:// port
    # offers by itself, takes many times the usual 2 s on any machine.
    curve = "7" * 2_000_000
    async with DeviceServer({"CURVE?": curve}) as server:
        transport = SerialTransport(port=server.url)
        await transport.open()
        try:
            assert await transport.ask("*IDN?") == "re:*IDN?"
            assert await transport.ask("CURVE?") == curve
            assert await transport.ask("*IDN?") == "re:*IDN?"
        finally:
            await transport.close()


async def test_a_long_late_reply_from_a_raw_device_server_is_discarded_whole() -> None:
    async with DeviceServer({"SLOW?": None, "FAST?": "fast"}) as server:
        transport = SerialTransport(port=server.url)
        await transport.open()
        try:
            with pytest.raises(CommandTimeoutError):
                await transport.ask("SLOW?", timeout_s=0.05)
            # The answer to SLOW?, after all, and a long one: half a megabyte, which cannot be
            # thrown away a byte at a time in the time that throwing away may take.
            server.say(b"stale line\n" * 50_000)
            await asyncio.sleep(0.05)  # ... and it has arrived before the next command goes out
            assert await transport.ask("FAST?") == "fast"
            assert await transport.ask("FAST?") == "fast"
        finally:
            await transport.close()


async def test_what_a_raw_device_server_passes_on_unasked_is_thrown_away_whole() -> None:
    async with DeviceServer({"FAST?": "fast"}) as server:
        transport = SerialTransport(port=server.url)
        await transport.open()
        try:
            assert await transport.ask("FAST?") == "fast"
            # Half a megabyte that nobody asked for - a log that the instrument prints by itself -
            # and no exchange was cut short, so no wait for silence comes to help: it has to be
            # thrown away in the time that throwing away may take.
            server.say(b"stale line\n" * 50_000)
            await asyncio.sleep(0.05)  # ... and it has arrived before the next command goes out
            assert await transport.ask("FAST?") == "fast"
            assert await transport.ask("FAST?") == "fast"
        finally:
            await transport.close()


@pytest.mark.parametrize("asking", [False, True])
async def test_after_a_goodbye_that_the_event_loop_has_not_heard_of_nothing_is_sent_or_taken_for_a_reply(
    asking: bool,
) -> None:
    # A plain socket plays the device server here, so that its goodbye is on the wire the moment
    # it says it.  A server in this event loop would hang up only when the loop next runs.
    with socket.socket() as listening:
        listening.bind(("127.0.0.1", 0))
        listening.listen()
        listening.settimeout(5)
        transport = SerialTransport(port=f"socket://127.0.0.1:{listening.getsockname()[1]}")
        await transport.open()
        try:
            with_its_reader = threading.active_count()
            server, _ = listening.accept()
            with server:
                server.sendall(b"BYE\n")  # its last words, which nobody asked for
                time.sleep(0.02)  # noqa: ASYNC251 - the reader thread takes them, then hears the goodbye
            # Blocking on purpose, until the reader thread has ended.  What it posted - the last
            # words, and why it ended - waits for the event loop, which has not run since.
            give_up = time.monotonic() + 5
            while threading.active_count() >= with_its_reader and time.monotonic() < give_up:
                time.sleep(0.001)  # noqa: ASYNC251
            with pytest.raises(CommunicationError, match="failed") as info:
                if asking:
                    await transport.ask("STOP?")  # and BYE is not the answer to that
                else:
                    await transport.send("STOP")  # pyserial would still take it; it would go nowhere
            assert "device server" in (info.value.hint or "")
        finally:
            await transport.close()


@pytest.mark.filterwarnings(PYSERIAL_THREAD_CALLS)
async def test_an_rfc2217_device_server_takes_the_port_settings_and_carries_the_exchange() -> None:
    async with DeviceServer({"SLOW?": None, "FAST?": "fast"}, rfc2217=True) as server:
        transport = SerialTransport(port=server.url, baudrate=19200, bytesize=7, parity="even")
        await transport.open()
        try:
            assert server.settings == {"baudrate": 19200, "bytesize": 7, "parity": "E", "stopbits": 1}
            assert await transport.ask("*IDN?") == "re:*IDN?"
            with pytest.raises(CommandTimeoutError):
                await transport.ask("SLOW?", timeout_s=0.05)
            server.say(b"slow\n")  # the answer to SLOW?, after all
            await asyncio.sleep(0.05)
            assert await transport.ask("FAST?") == "fast"
        finally:
            await transport.close()
        assert not transport.is_open


@pytest.mark.filterwarnings(PYSERIAL_THREAD_CALLS)
async def test_the_login_in_the_url_of_an_open_port_is_not_in_a_thread_name_either() -> None:
    async with DeviceServer(rfc2217=True) as server:
        transport = SerialTransport(port=f"rfc2217://admin:hunter2@{server.address}")
        await transport.open()  # pyserial makes nothing of the login, and names its thread after the URL
        try:
            assert not [thread.name for thread in threading.enumerate() if "hunter2" in thread.name]
            assert await transport.ask("*IDN?") == "re:*IDN?"
        finally:
            await transport.close()


@pytest.mark.filterwarnings(PYSERIAL_THREAD_CALLS)
async def test_closing_an_rfc2217_port_ends_pyserials_reader_without_waking_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # pyserial's own reader thread for an rfc2217:// port notices a close only when its read on
    # the socket returns, and pyserial counts on shutting the socket down to make it return.  On
    # macOS that wake-up was seen not to come: the read waited out its 5 s socket timeout, close()
    # gave up on the threads, and they outlived the port.  Here shutting down wakes nothing at all.
    # close() gives up on the threads after 1 + 30 s here (1 + 3 s otherwise): far longer than
    # the limit below, so that a close that waited for that cannot pass, however slow the machine.
    monkeypatch.setattr("labmux.transports.serial._STOP_LIMIT_S", 30.0)
    async with DeviceServer(rfc2217=True) as server:
        transport = SerialTransport(port=server.url)
        await transport.open()
        try:
            assert await transport.ask("*IDN?") == "re:*IDN?"
            monkeypatch.setattr(socket.socket, "shutdown", lambda self, how: None)
        finally:
            async with asyncio.timeout(10):  # not the 31 s after which close gives up on the threads
                await transport.close()
    # ... and the threads fixture finds them gone.


# -- the instrument goes away ------------------------------------------------


@needs_pty
async def test_the_port_vanishing_mid_reply_fails_at_once_and_on_every_later_call() -> None:
    async def behave(reader: asyncio.StreamReader, instrument: Instrument) -> None:
        await reader.readline()
        instrument.write(b"+12.")  # half a reply ...
        await asyncio.sleep(0.01)
        instrument.hang_up()  # ... and the adapter is pulled

    async with Instrument(behave) as instrument, connected(instrument, timeout_s=30) as transport:
        async with asyncio.timeout(5):  # at once, not after the 30 s reply timeout
            with pytest.raises(CommunicationError) as info:
                await transport.ask("VOLT?")
        assert not isinstance(info.value, CommandTimeoutError)
        assert f"serial port {instrument.port} failed" in info.value.message
        assert "unplugged" in (info.value.hint or "")
        assert "reconnect" in (info.value.hint or "")
        assert isinstance(info.value.__cause__, OSError)  # pyserial's SerialException is one
        attempts: list[Callable[[], Awaitable[object]]] = [
            lambda: transport.ask("VOLT?"),
            lambda: transport.send("OUTP ON"),
            lambda: transport.receive(),
            lambda: transport.read_exactly(1),
            lambda: transport.query(b"VOLT?\n"),
        ]
        for attempt in attempts:
            async with asyncio.timeout(5):
                with pytest.raises(CommunicationError, match="failed") as later:
                    await attempt()
            assert later.value.hint
        assert "failed" in transport.describe()["failure"]


@needs_pty
async def test_a_read_waiting_when_the_port_vanishes_is_woken() -> None:
    async with Instrument(silent) as instrument, connected(instrument, timeout_s=30) as transport:
        reading = asyncio.create_task(transport.receive())
        await asyncio.sleep(0.02)
        instrument.hang_up()
        async with asyncio.timeout(5):
            with pytest.raises(CommunicationError, match="failed") as info:
                await reading
        assert not isinstance(info.value, CommandTimeoutError)


@needs_pty
async def test_the_port_vanishing_while_the_next_command_waits_for_silence_fails_at_once() -> None:
    # The silence it listens for (5 s) lasts longer than the test takes to hang up, however slow
    # the machine.
    async with (
        Instrument(silent) as instrument,
        connected(instrument, timeout_s=30, resync_settle_s=5.0, resync_timeout_s=10.0) as transport,
    ):
        with pytest.raises(CommandTimeoutError):
            await transport.ask("SLOW?", timeout_s=0.05)
        stopping = asyncio.create_task(transport.send("STOP"))
        await asyncio.sleep(0.05)  # after a timeout it listens for silence before it writes
        instrument.hang_up()
        async with asyncio.timeout(5):  # not after the 30 s that a reply may take
            with pytest.raises(CommunicationError) as info:
                await stopping
        assert not isinstance(info.value, CommandTimeoutError)
        assert "failed" in info.value.message
        assert "unplugged" in (info.value.hint or "")
        assert b"STOP" not in instrument.received


@needs_pty
async def test_sending_after_the_port_vanished_fails_instead_of_vanishing() -> None:
    async with Instrument(echo) as instrument, connected(instrument) as transport:
        assert await transport.ask("one") == "re:one"
        instrument.hang_up()
        await asyncio.sleep(0.02)
        with pytest.raises(CommunicationError) as info:
            await transport.send("two")
        assert not isinstance(info.value, CommandTimeoutError)
        assert info.value.hint


async def test_a_write_that_the_driver_refuses_is_a_failure_and_it_stays_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = FakePort()  # reads stay quiet: only the write finds out
    in_place_of_pyserial(monkeypatch, port)
    transport = SerialTransport(port="/dev/ttyUSB7")
    await transport.open()
    try:
        port.write_fails = serial.SerialException("write failed: [Errno 5] Input/output error")
        with pytest.raises(CommunicationError, match="serial port /dev/ttyUSB7 failed") as info:
            await transport.send("OUTPUT ON")
        assert not isinstance(info.value, CommandTimeoutError)
        assert "Input/output error" in info.value.message
        assert "unplugged" in (info.value.hint or "")
        assert info.value.__cause__ is port.write_fails
        port.write_fails = None  # it may work again, but that is for the next open to find out
        attempts: list[Callable[[], Awaitable[object]]] = [
            lambda: transport.send("OUTPUT ON"),
            lambda: transport.ask("OUTPUT?"),
            lambda: transport.receive(),
        ]
        for attempt in attempts:
            with pytest.raises(CommunicationError, match="failed") as later:
                await attempt()
            assert later.value.hint
        assert "failed" in transport.describe()["failure"]
    finally:
        await transport.close()


async def test_a_write_that_pyserial_gives_up_on_is_a_timeout_and_the_port_stays_usable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = FakePort()
    in_place_of_pyserial(monkeypatch, port)
    transport = SerialTransport(port="/dev/ttyUSB7")
    await transport.open()
    try:
        # pyserial counts the same time limit from a moment later than the transport does, so it
        # is rarely the first to notice.  When it is, that is a timeout like any other - not a
        # port that failed.
        port.write_fails = serial.SerialTimeoutException("Write timeout")
        with pytest.raises(CommandTimeoutError) as info:
            await transport.send("OUTPUT ON")
        assert info.value.retryable
        port.write_fails = None
        assert "failure" not in transport.describe()
        await transport.send("OUTPUT ON")  # the port takes it now
    finally:
        await transport.close()


@needs_pty
async def test_closing_wakes_a_read_that_is_waiting() -> None:
    async with Instrument(silent) as instrument:
        transport = SerialTransport(port=instrument.port, timeout_s=30)
        await transport.open()
        reading = asyncio.create_task(transport.receive())
        await asyncio.sleep(0.02)
        async with asyncio.timeout(5):
            await transport.close()
            with pytest.raises(CommunicationError, match="is closed") as info:
                await reading
        assert info.value.hint


@needs_pty
async def test_a_write_the_port_does_not_take_times_out_and_does_not_hold_up_close() -> None:
    async with Instrument(listening=False) as instrument:  # nobody reads: the terminal's buffer fills up
        transport = SerialTransport(port=instrument.port, timeout_s=0.05)
        await transport.open()
        with pytest.raises(CommandTimeoutError) as info:
            await transport.write(bytes(4 * 1024 * 1024))
        assert "write: no response within 0.05 s" in info.value.message
        async with asyncio.timeout(5):  # the bytes that never left must not keep the close waiting
            await transport.close()
        assert not transport.is_open


@needs_pty
async def test_a_write_that_timed_out_does_not_go_on_sending_later() -> None:
    async def behave(reader: asyncio.StreamReader, instrument: Instrument) -> None:
        tail = b""
        while chunk := await reader.read(65536):
            tail = (tail + chunk)[-16:]  # junk without line ends comes first; look only at the end
            if tail.endswith(b"PING?\n"):
                instrument.write(b"pong\n")

    async with (
        Instrument(behave, listening=False) as instrument,
        connected(instrument, timeout_s=0.05) as transport,
    ):
        junk = bytes(4 * 1024 * 1024)
        with pytest.raises(CommandTimeoutError):
            await transport.write(junk)
        instrument.listen()  # the instrument reads again: whatever is still queued pours out now
        assert await transport.ask("PING?", timeout_s=2) == "pong"
        # Only what the terminal had buffered before the timeout got through, not the rest of the
        # 4 MiB: a write that gave up does not finish behind the next command's back.
        assert len(instrument.received) < len(junk) // 4


@needs_pty
async def test_a_command_that_ran_out_of_time_behind_a_stuck_write_is_not_sent_afterwards() -> None:
    async def behave(reader: asyncio.StreamReader, instrument: Instrument) -> None:
        tail = b""
        while chunk := await reader.read(65536):
            tail = (tail + chunk)[-16:]
            if tail.endswith(b"PING?\n"):
                instrument.write(b"pong\n")

    async with (
        Instrument(behave, listening=False) as instrument,  # nobody reads: the terminal's buffer fills up
        connected(instrument) as transport,
    ):
        stuck = asyncio.create_task(transport.write(bytes(1024 * 1024), timeout_s=1))
        await eventually(lambda: select.select([instrument.master], [], [], 0)[0])  # it is being written
        stuck.cancel()  # whoever sent it was stopped; the worker thread still has the write in hand
        with pytest.raises(asyncio.CancelledError):
            await stuck
        with pytest.raises(CommandTimeoutError):
            await transport.send("OUTPUT ON", timeout_s=0.05)  # waits behind it, and runs out of time
        instrument.listen()  # the instrument reads again, and the stuck write gets through
        assert await transport.ask("PING?") == "pong"  # goes out after everything that still waited
        assert b"OUTPUT ON" not in instrument.received


@needs_pty
async def test_a_command_given_no_time_at_all_is_not_sent() -> None:
    async with Instrument(echo) as instrument, connected(instrument) as transport:
        # The event loop is held up on purpose at the moment the command is turned down: had the
        # command been handed to the worker thread, the thread would have this time to send it.
        asyncio.get_running_loop().call_soon(time.sleep, 0.05)
        with pytest.raises(CommandTimeoutError):
            await transport.send("OUTPUT ON", timeout_s=0)
        assert await transport.ask("after") == "re:after"  # goes out after everything that still waited
        assert b"OUTPUT ON" not in instrument.received


@needs_pty
async def test_closing_neither_sends_nor_waits_for_a_command_that_was_still_waiting() -> None:
    async with Instrument(silent, listening=False) as instrument:
        transport = SerialTransport(port=instrument.port, timeout_s=30)
        await transport.open()
        stuck = asyncio.create_task(transport.write(bytes(1024 * 1024)))
        await eventually(lambda: select.select([instrument.master], [], [], 0)[0])  # it is being written
        stuck.cancel()  # the worker thread still has the write in hand
        with pytest.raises(asyncio.CancelledError):
            await stuck
        waiting = asyncio.create_task(transport.send("OUTPUT ON"))  # behind it, with 30 s to wait
        # It is under way (resynchronising before it writes) when the transport is closed: on a
        # slow machine a fixed pause could end before the command had begun.
        await eventually(lambda: transport._resyncing)
        async with asyncio.timeout(10):  # not the 30 s the waiting command has
            await transport.close()
            # Which of the two it says depends on where in its resynchronisation the close found
            # it (inside a wait, or between two steps): either way the port went before it wrote.
            with pytest.raises(CommunicationError, match="is closed|is not open") as info:
                await waiting
        assert not isinstance(info.value, CommandTimeoutError)
        assert info.value.hint
        instrument.listen()
        await asyncio.sleep(0.05)
        assert b"OUTPUT ON" not in instrument.received


@needs_pty
async def test_closing_ends_a_write_that_is_stuck_and_says_that_the_port_was_closed() -> None:
    async with Instrument(listening=False) as instrument:
        transport = SerialTransport(port=instrument.port, timeout_s=30)
        await transport.open()
        writing = asyncio.create_task(transport.write(bytes(4 * 1024 * 1024)))
        await eventually(lambda: select.select([instrument.master], [], [], 0)[0])  # it is being written
        async with asyncio.timeout(5):
            await transport.close()
            with pytest.raises(CommunicationError, match="is closed") as info:
                await writing
        assert not isinstance(info.value, CommandTimeoutError)  # nothing to wait longer for, or to retry
        assert info.value.hint


# -- opening and closing ---------------------------------------------------


async def test_opening_a_port_that_does_not_exist_lists_the_ports_there_are(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with ports_listed(monkeypatch, "/dev/ttyUSB0", "/dev/ttyACM1"):
        transport = SerialTransport(port="/dev/labmux-no-such-port")
        with pytest.raises(CommunicationError) as info:
            await transport.open()
    assert "cannot open serial port /dev/labmux-no-such-port" in info.value.message
    assert "no such port" in (info.value.hint or "")
    assert "/dev/ttyUSB0" in (info.value.hint or "")
    assert "/dev/ttyACM1" in (info.value.hint or "")
    assert not transport.is_open
    with pytest.raises(CommunicationError, match="not open"):
        await transport.ask("*IDN?")


async def test_when_no_port_is_found_at_all_the_hint_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    with ports_listed(monkeypatch), pytest.raises(CommunicationError) as info:
        await SerialTransport(port="/dev/labmux-no-such-port").open()
    assert "No serial ports were found" in (info.value.hint or "")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows reports a busy port as access denied")
async def test_permission_denied_points_at_the_dialout_group(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(self: Any) -> None:
        raise serial.SerialException(
            errno.EACCES, "could not open port /dev/ttyUSB7: [Errno 13] Permission denied: '/dev/ttyUSB7'"
        )

    monkeypatch.setattr(serial.Serial, "open", refuse)
    transport = SerialTransport(port="/dev/ttyUSB7")
    with pytest.raises(CommunicationError) as info:
        await transport.open()
    assert "Permission denied" in (info.value.hint or "")
    assert "dialout" in (info.value.hint or "")
    assert not transport.is_open


@needs_pty
async def test_a_port_in_use_by_another_program_is_reported_as_busy() -> None:
    async with Instrument(echo) as instrument, connected(instrument) as first:
        second = SerialTransport(port=instrument.port)
        with pytest.raises(CommunicationError) as info:
            await second.open()
        assert "busy" in (info.value.hint or "")
        assert "another program" in (info.value.hint or "")
        assert not second.is_open
        assert await first.ask("still mine?") == "re:still mine?"


@needs_pty
async def test_without_exclusive_a_second_program_may_open_the_port() -> None:
    async with Instrument(echo) as instrument, connected(instrument, exclusive=False):
        second = SerialTransport(port=instrument.port, exclusive=False)
        await second.open()
        await second.close()


async def test_an_unknown_url_scheme_is_a_configuration_error() -> None:
    transport = SerialTransport(port="nope://somewhere")
    with pytest.raises(ConfigurationError) as info:
        await transport.open()
    assert "nope://somewhere" in info.value.message
    assert "socket://" in (info.value.hint or "")
    assert not transport.is_open


async def test_settings_that_the_port_cannot_do_are_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class PickyPort(FakePort):
        def open(self) -> None:
            raise ValueError("Invalid baud rate: 12345")  # pyserial's word for what an adapter cannot do

    in_place_of_pyserial(monkeypatch, PickyPort())
    transport = SerialTransport(port="/dev/ttyUSB7", baudrate=12345)
    with pytest.raises(ConfigurationError) as info:
        await transport.open()
    assert "cannot use port /dev/ttyUSB7" in info.value.message
    assert "Invalid baud rate: 12345" in info.value.message
    assert "port settings" in (info.value.hint or "")
    assert not transport.is_open


async def test_a_device_server_that_refuses_the_connection_is_explained() -> None:
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        free = probe.getsockname()[1]
    transport = SerialTransport(port=f"socket://127.0.0.1:{free}")
    with pytest.raises(CommunicationError) as info:
        await transport.open()
    assert "device server" in (info.value.hint or "")
    assert not transport.is_open


async def test_without_pyserial_the_hint_names_the_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "serial", None)
    # Refused when it is built - when the configuration is loaded, so that 'labmux check' says so -
    # not first when the port is opened.
    with pytest.raises(ConfigurationError) as info:
        SerialTransport(port="/dev/ttyUSB0")
    assert "pyserial is not installed" in info.value.message
    assert "labmux[serial]" in (info.value.hint or "")


@needs_pty
async def test_opening_is_reference_counted_and_the_last_close_releases_the_port() -> None:
    async with Instrument(echo) as instrument:
        transport = SerialTransport(port=instrument.port)
        other = SerialTransport(port=instrument.port)
        await transport.open()
        await transport.open()
        assert await transport.ask("a") == "re:a"
        await transport.close()
        assert transport.describe()["open"] is True
        assert await transport.ask("b") == "re:b"
        with pytest.raises(CommunicationError, match="cannot open"):
            await other.open()  # still held
        await transport.close()
        assert not transport.is_open
        await other.open()  # released
        await other.close()
        await transport.close()  # one close too many is harmless
        with pytest.raises(CommunicationError, match="not open"):
            await transport.ask("c")
        await transport.open()  # and it opens again
        assert await transport.ask("d") == "re:d"
        await transport.close()


@needs_pty
async def test_open_and_close_leave_no_thread_and_no_task_behind() -> None:
    async with Instrument(echo) as instrument:
        threads_before = threading.active_count()
        tasks_before = asyncio.all_tasks()
        transport = SerialTransport(port=instrument.port)
        for n in range(3):
            await transport.open()
            assert threading.active_count() == threads_before + 2  # one reader, one worker
            assert await transport.ask(f"q{n}") == f"re:q{n}"
            await transport.close()
            assert threading.active_count() == threads_before
        await transport.open()
        instrument.hang_up()  # this time the port goes first
        with pytest.raises(CommunicationError):
            await transport.ask("anyone?")
        await transport.close()
        await eventually(lambda: threading.active_count() == threads_before)
        assert asyncio.all_tasks() == tasks_before


@needs_pty
async def test_a_cancelled_open_leaves_the_transport_closed_usable_and_without_threads() -> None:
    async with Instrument(echo) as instrument:
        before = threading.active_count()
        transport = SerialTransport(port=instrument.port, settle_s=30)
        opening = asyncio.create_task(transport.open())
        await asyncio.sleep(0.02)  # the port is open and settling
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await opening
        assert not transport.is_open
        await eventually(lambda: threading.active_count() == before)
        transport.settle_s = 0.0
        await transport.open()  # the port was released, too
        assert await transport.ask("again") == "re:again"
        await transport.close()


@needs_pty
async def test_what_the_instrument_says_while_it_settles_is_thrown_away() -> None:
    async def behave(reader: asyncio.StreamReader, instrument: Instrument) -> None:
        while line := await reader.readline():
            instrument.write(b"re:" + line)

    async with Instrument(behave) as instrument:
        # A second to settle: the instrument speaks within it, however slow the machine.
        transport = SerialTransport(port=instrument.port, settle_s=1.0)
        opening = asyncio.create_task(transport.open())
        await eventually(  # the port is open (its reader thread has started) and settling
            lambda: any(
                thread.name.startswith("labmux serial reader") and thread.is_alive()
                for thread in threading.enumerate()
            )
        )
        instrument.write(b"ACME bootloader 2.1\nready\n")  # it restarted when the port opened
        await opening
        try:
            await transport.send("first")  # send and receive do not discard anything themselves
            assert await transport.receive() == "re:first"
        finally:
            await transport.close()


@needs_pty
async def test_a_transport_dropped_while_open_gives_up_its_port_and_threads() -> None:
    async with Instrument(echo) as instrument:
        before = threading.active_count()
        transport = SerialTransport(port=instrument.port)
        await transport.open()
        del transport  # forgotten without close(): the port must not stay locked
        gc.collect()
        await eventually(lambda: threading.active_count() == before)
        async with connected(instrument) as again:
            assert await again.ask("free?") == "re:free?"


@needs_pty
async def test_an_open_that_does_not_come_back_gives_up_and_leaves_nothing_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    really_open = serial.Serial.open
    attempts: list[Any] = []

    def open_slowly_at_first(self: Any) -> None:
        attempts.append(self)
        if len(attempts) == 1:
            release.wait()  # as a Bluetooth or modem port can, waiting for its other end
        really_open(self)

    monkeypatch.setattr(serial.Serial, "open", open_slowly_at_first)
    monkeypatch.setattr("labmux.transports.serial._OPEN_LIMIT_S", 0.05)
    async with Instrument(echo) as instrument:
        before = threading.active_count()
        transport = SerialTransport(port=instrument.port)
        try:
            async with asyncio.timeout(5):
                with pytest.raises(CommandTimeoutError) as info:
                    await transport.open()
        finally:
            release.set()  # much later, the first attempt comes back after all, with the port open
        assert f"cannot open serial port {instrument.port}" in info.value.message
        assert "0.05 s" in info.value.message
        assert info.value.hint
        assert not transport.is_open
        await eventually(lambda: threading.active_count() == before)
        assert not attempts[0].is_open  # nobody wanted that port any more: it was closed again
        await transport.open()  # and so it can be opened now
        assert await transport.ask("again") == "re:again"
        await transport.close()


@needs_pty
async def test_a_port_that_vanishes_while_it_settles_does_not_count_as_open() -> None:
    async with Instrument(silent) as instrument:
        # A second to settle: the port goes away within it, however slow the machine.
        transport = SerialTransport(port=instrument.port, settle_s=1.0)
        opening = asyncio.create_task(transport.open())
        # The port is open and settling: its reader thread has started.
        await eventually(
            lambda: any(
                thread.name.startswith("labmux serial reader") and thread.is_alive()
                for thread in threading.enumerate()
            )
        )
        instrument.hang_up()
        with pytest.raises(CommunicationError, match="failed") as info:
            await opening
        assert "unplugged" in (info.value.hint or "")
        assert not transport.is_open


async def test_the_port_is_closed_only_when_its_reader_thread_has_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = FakePort()
    in_place_of_pyserial(monkeypatch, port)
    transport = SerialTransport(port="/dev/ttyUSB7")
    await transport.open()
    await asyncio.sleep(0.01)  # the reader thread is inside a read
    await transport.close()
    assert port.events == ["reset_output_buffer, dropping 0", "close"]


async def test_a_reader_thread_that_is_stuck_in_the_driver_does_not_keep_the_port_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = FakePort()
    port.stuck = True  # no read comes back
    in_place_of_pyserial(monkeypatch, port)
    monkeypatch.setattr("labmux.transports.serial._READER_LIMIT_S", 0.05)
    before = threading.active_count()
    transport = SerialTransport(port="/dev/ttyUSB7")
    await transport.open()
    try:
        async with asyncio.timeout(10):
            await transport.close()
        assert not port.is_open  # closed all the same: the next program, or the next open, can have it
    finally:
        port.release.set()
    await eventually(lambda: threading.active_count() == before)


async def test_a_write_that_is_stuck_in_the_driver_does_not_keep_close_waiting_for_ever(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = FakePort()
    port.write_stuck = True  # no write comes back, and nothing interrupts it
    in_place_of_pyserial(monkeypatch, port)
    monkeypatch.setattr("labmux.transports.serial._STOP_LIMIT_S", 0.05)
    before = threading.active_count()
    transport = SerialTransport(port="/dev/ttyUSB7", timeout_s=0.05)
    await transport.open()
    try:
        with pytest.raises(CommandTimeoutError):
            await transport.send("OUTPUT ON")  # the worker thread stays inside the write
        async with asyncio.timeout(10):
            await transport.close()  # gives up on the thread, which still has the port
        assert not transport.is_open
        assert port.is_open
    finally:
        port.release.set()  # much later, the driver comes back after all
    await eventually(lambda: threading.active_count() == before)
    assert not port.is_open  # ... and the thread closed the port on its way out


@pytest.mark.parametrize(("leaving", "dropped"), [(True, 0), (False, 100)])
async def test_closing_lets_unsent_bytes_leave_and_drops_those_that_are_stuck(
    monkeypatch: pytest.MonkeyPatch, leaving: bool, dropped: int
) -> None:
    port = FakePort(unsent=100, leaving=leaving)
    in_place_of_pyserial(monkeypatch, port)
    transport = SerialTransport(port="/dev/ttyUSB7")
    await transport.open()
    async with asyncio.timeout(10):  # bytes that do not move must not keep the close waiting
        await transport.close()
    # Dropped before the port is closed: closing a port with unsent bytes can take half a minute.
    assert port.events == [f"reset_output_buffer, dropping {dropped}", "close"]


@needs_pty
async def test_a_port_left_open_by_an_event_loop_that_is_over_is_refused_until_it_is_opened_again() -> None:
    async with Instrument(echo) as instrument:
        before = threading.active_count()
        transport = SerialTransport(port=instrument.port)
        in_an_event_loop_of_its_own(transport.open)  # and that loop ends without closing it
        attempts: list[Callable[[], Awaitable[object]]] = [
            lambda: transport.ask("OUTPUT ON"),
            lambda: transport.send("OUTPUT ON"),
            lambda: transport.query(b"OUTPUT ON\n"),
            lambda: transport.receive(),
            lambda: transport.read_exactly(1),
        ]
        for attempt in attempts:
            async with asyncio.timeout(5):
                with pytest.raises(CommunicationError, match="another event loop") as info:
                    await attempt()
            assert "open it again" in (info.value.hint or "")
        await asyncio.sleep(0.02)
        assert instrument.received == b""  # and nothing went out behind the error
        async with asyncio.timeout(10):
            await transport.close()  # here, where the port's threads have nobody else to report to
        assert not transport.is_open
        assert threading.active_count() == before
        await transport.open()
        assert await transport.ask("again") == "re:again"
        await transport.close()


# -- settings ---------------------------------------------------------------


async def test_the_port_settings_reach_pyserial(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[Any] = []
    real = serial.serial_for_url

    def spy(*args: Any, **kwargs: Any) -> Any:
        made.append(real(*args, **kwargs))
        return made[-1]

    monkeypatch.setattr(serial, "serial_for_url", spy)
    transport = SerialTransport.from_config(
        {
            "port": "loop://",
            "baudrate": 115200,
            "bytesize": 7,
            "parity": "Even",
            "stopbits": "1.5",
            "xonxoff": True,
            "rtscts": True,
            "dsrdtr": True,
            "dtr": False,
            "rts": True,
        }
    )
    await transport.open()
    try:
        port = made[0]
        assert (port.baudrate, port.bytesize, port.parity, port.stopbits) == (115200, 7, "E", 1.5)
        assert (port.xonxoff, port.rtscts, port.dsrdtr) == (True, True, True)
        assert (port.dtr, port.rts) == (False, True)
    finally:
        await transport.close()


@pytest.mark.parametrize(
    ("dtr", "rts", "lines"),
    [
        (None, None, (True, True)),  # pyserial's own default: both on
        (False, None, (False, True)),
        (None, False, (True, False)),
        (False, False, (False, False)),
        (True, True, (True, True)),
    ],
)
async def test_the_dtr_and_rts_lines_are_set_as_asked_and_left_alone_otherwise(
    monkeypatch: pytest.MonkeyPatch, dtr: bool | None, rts: bool | None, lines: tuple[bool, bool]
) -> None:
    made = ports_made(monkeypatch)
    transport = SerialTransport(port="loop://", dtr=dtr, rts=rts)
    await transport.open()
    try:
        assert (made[0].dtr, made[0].rts) == lines
    finally:
        await transport.close()


async def test_describe_shows_port_and_settings_and_constructing_opens_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_opening(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("constructing must not touch the port")

    monkeypatch.setattr(serial, "serial_for_url", no_opening)
    transport = SerialTransport(port="/dev/ttyUSB0", baudrate=19200, parity="odd", read_termination="\r")
    assert transport.describe() == {
        "type": "serial",
        "port": "/dev/ttyUSB0",
        "open": False,
        "timeout_s": 2.0,
        "baudrate": 19200,
        "bytesize": 8,
        "parity": "O",
        "stopbits": 1,
        "xonxoff": False,
        "rtscts": False,
        "dsrdtr": False,
        "dtr": None,
        "rts": None,
        "exclusive": True,
        "settle_s": 0.0,
        "write_termination": "\n",
        "read_termination": "\r",
        "encoding": "ascii",
    }


async def test_describe_hides_a_password_in_a_url() -> None:
    transport = SerialTransport(port="rfc2217://admin:hunter2@10.0.0.5:4001")
    assert "hunter2" not in str(transport.describe())
    assert "10.0.0.5:4001" in transport.describe()["port"]


@pytest.mark.parametrize(
    "port",
    [
        "socket://admin:hunter2@10.0.0.5:4001",
        "socket://admin:hunter2@10.0.0.5:99999",  # no port number that exists
        "socket://admin:hunter2@10.0.0.5:40x1",  # ... or no number at all
        "socket://admin:hunter2@[10.0.0.5",  # an address that does not parse
        "socket://admin:hun/ter2@10.0.0.5:4001",  # a password that ends the address early
        "socket://hunter2@10.0.0.5:4001",  # a token, without a name
    ],
)
async def test_describe_hides_a_login_however_the_url_is_written(port: str) -> None:
    described = str(SerialTransport(port=port).describe())
    assert "hunter2" not in described
    assert "ter2" not in described
    assert "10.0.0.5" in described


@pytest.mark.parametrize("scheme", ["socket", "rfc2217"])
async def test_a_failed_open_does_not_show_the_login_in_the_url(scheme: str) -> None:
    address = unused_address()
    transport = SerialTransport(port=f"{scheme}://admin:hunter2@{address}")
    with pytest.raises(CommunicationError) as info:
        await transport.open()  # pyserial's own message quotes the URL as it was given
    error = info.value
    assert f"cannot open serial port {scheme}://***@{address}" in error.message
    # Still says what happened: on Windows a refused connection is "[WinError 10061] No connection
    # could be made because the target machine actively refused it" (or 1225, much the same).
    assert any(words in error.message for words in ("Connection refused", "[Errno", "[WinError"))
    assert "device server" in (error.hint or "")
    shown = [error.message, error.hint or "", str(error), repr(error), *traceback.format_exception(error)]
    assert not [text for text in shown if "hunter2" in text]
    assert error.__cause__ is None  # pyserial's exception would bring the URL along
    assert error.__context__ is None
    assert not transport.is_open


async def test_a_windows_error_code_says_what_happened_without_the_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows reports a socket error with a code of its own, not an errno: it is kept, the login is not."""

    def refuse(url: str, **settings: Any) -> Any:
        raise serial.SerialException(
            f"Could not open port {url}: [WinError 10061] No connection could be made because the "
            "target machine actively refused it"
        )

    monkeypatch.setattr(serial, "serial_for_url", refuse)
    transport = SerialTransport(port="socket://admin:hunter2@10.0.0.5:4001")
    with pytest.raises(CommunicationError) as info:
        await transport.open()
    assert "cannot open serial port socket://***@10.0.0.5:4001: SerialException: [WinError 10061]" in (
        info.value.message
    )
    assert "device server" in (info.value.hint or "")
    shown = [info.value.message, info.value.hint or "", *traceback.format_exception(info.value)]
    assert not [text for text in shown if "hunter2" in text]


async def test_a_url_that_pyserial_cannot_read_does_not_show_pieces_of_its_login() -> None:
    transport = SerialTransport(port="socket://admin:hunter2/x@10.0.0.5:4001")
    with pytest.raises(CommunicationError) as info:
        await transport.open()  # pyserial takes a piece of the password for the port number, and says so
    shown = [info.value.message, info.value.hint or "", *traceback.format_exception(info.value)]
    assert not [text for text in shown if "hunter2" in text]
    assert "socket://***@10.0.0.5:4001" in info.value.message


async def test_a_device_server_that_goes_away_is_reported_without_the_login_in_the_url() -> None:
    async with DeviceServer() as server:
        transport = SerialTransport(port=f"socket://admin:hunter2@{server.address}", timeout_s=30)
        await transport.open()
        try:
            assert await transport.ask("*IDN?") == "re:*IDN?"
            server.hang_up()
            async with asyncio.timeout(5):  # at once, not after the 30 s reply timeout
                with pytest.raises(CommunicationError, match="failed") as info:
                    await transport.ask("*IDN?")
            error = info.value
            assert not isinstance(error, CommandTimeoutError)
            assert f"serial port socket://***@{server.address} failed" in error.message
            assert "device server" in (error.hint or "")
            shown = [error.message, error.hint or "", str(transport.describe())]
            assert not [text for text in [*shown, *traceback.format_exception(error)] if "hunter2" in text]
            assert error.__cause__ is None  # pyserial's exception may quote the URL
        finally:
            await transport.close()


@pytest.mark.filterwarnings(PYSERIAL_THREAD_CALLS)
@pytest.mark.parametrize("rfc2217", [False, True])
async def test_closing_after_a_device_server_reset_the_connection_leaves_no_socket_open(
    rfc2217: bool,
) -> None:
    async with DeviceServer(rfc2217=rfc2217) as server:
        transport = SerialTransport(port=server.url, timeout_s=30)
        await transport.open()
        try:
            assert await transport.ask("*IDN?") == "re:*IDN?"
            server.hang_up(reset=True)
            async with asyncio.timeout(5):  # at once, not after the 30 s reply timeout
                with pytest.raises(CommunicationError, match="failed"):
                    await transport.ask("*IDN?")
        finally:
            # pyserial gives up on closing a connection that was reset, and leaves the socket to
            # the garbage collector, which says so with a ResourceWarning - at once or, while
            # pyserial's exception still refers to the socket, in the middle of something else.
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                await transport.close()
                gc.collect()
        assert not [str(warning.message) for warning in caught if warning.category is ResourceWarning]


def test_a_port_that_is_refused_is_not_repeated_with_its_login() -> None:
    with pytest.raises(ConfigurationError) as info:
        SerialTransport(port="socket://admin:hunter 2@10.0.0.5:4001")
    assert "port" in info.value.message
    assert "10.0.0.5:4001" in info.value.message
    assert "hunter" not in str(info.value)


async def test_describe_reports_open_while_open() -> None:
    transport = SerialTransport(port="loop://")
    await transport.open()
    assert transport.describe()["open"] is True
    await transport.close()
    assert transport.describe()["open"] is False


async def test_a_transport_that_was_never_opened_refuses_io() -> None:
    transport = SerialTransport(port="/dev/ttyUSB0")
    attempts: list[Callable[[], Awaitable[object]]] = [
        lambda: transport.ask("*IDN?"),
        lambda: transport.send("OUTP ON"),
        lambda: transport.receive(),
        lambda: transport.read_exactly(1),
    ]
    for attempt in attempts:
        with pytest.raises(CommunicationError, match="not open"):
            await attempt()
    await transport.close()  # harmless


@needs_pty
async def test_from_config_takes_the_transport_section_of_a_lab_configuration() -> None:
    async with Instrument(echo) as instrument:
        section = yaml.safe_load(
            textwrap.dedent(
                f"""
                port: {instrument.port}
                baudrate: "115200"          # text, as after ${{NAME}} substitution
                parity: none
                stopbits: 2
                dtr: off
                exclusive: "yes"
                settle_s: 0
                timeout_s: 5e-1             # YAML reads this spelling as text, too
                read_termination: "\\n"
                """
            )
        )
        transport = SerialTransport.from_config(section)
        assert (transport.baudrate, transport.parity, transport.stopbits) == (115200, "N", 2)
        assert (transport.dtr, transport.rts, transport.exclusive_access) == (False, None, True)
        assert transport.timeout_s == 0.5
        await transport.open()
        try:
            assert await transport.ask("hello") == "re:hello"
        finally:
            await transport.close()


def test_the_settings_for_resynchronising_can_be_given_in_a_lab_configuration() -> None:
    section = yaml.safe_load(
        "{port: /dev/ttyUSB0, settle_s: 2, resync_settle_s: 5e-2, resync_timeout_s: 0.5}"
    )
    assert section["resync_settle_s"] == "5e-2"  # text: that is how YAML reads this spelling
    transport = SerialTransport.from_config(section)
    assert (transport.resync_settle_s, transport.resync_timeout_s) == (0.05, 0.5)
    assert transport.settle_s == 2  # the pause after opening is another setting
    # Given one of them only, the other keeps the base class's default - whatever that is.
    untouched = SerialTransport(port="/dev/ttyUSB0")
    longer = SerialTransport(port="/dev/ttyUSB0", resync_timeout_s=3600)
    assert longer.resync_timeout_s == 3600
    assert longer.resync_settle_s == untouched.resync_settle_s


BAD_SETTINGS: list[tuple[dict[str, Any], str]] = [
    ({}, "port"),
    ({"port": ""}, "port"),
    ({"port": None}, "port"),
    ({"port": 3}, "port"),
    ({"port": "/dev/tty USB0"}, "port"),
    ({"port": "COM3", "baudrate": 0}, "baudrate"),
    ({"port": "COM3", "baudrate": "fast"}, "baudrate"),
    ({"port": "COM3", "baudrate": 9600.5}, "baudrate"),
    ({"port": "COM3", "baudrate": True}, "baudrate"),
    ({"port": "COM3", "bytesize": 9}, "bytesize"),
    ({"port": "COM3", "bytesize": 4}, "bytesize"),
    ({"port": "COM3", "parity": "X"}, "parity"),
    ({"port": "COM3", "parity": None}, "parity"),
    ({"port": "COM3", "parity": 0}, "parity"),
    ({"port": "COM3", "stopbits": 3}, "stopbits"),
    ({"port": "COM3", "stopbits": "one"}, "stopbits"),
    ({"port": "COM3", "stopbits": True}, "stopbits"),
    ({"port": "COM3", "xonxoff": "maybe"}, "xonxoff"),
    ({"port": "COM3", "rtscts": 2}, "rtscts"),
    ({"port": "COM3", "dsrdtr": None}, "dsrdtr"),
    ({"port": "COM3", "dtr": "high"}, "dtr"),
    ({"port": "COM3", "rts": 5}, "rts"),
    ({"port": "COM3", "exclusive": "sometimes"}, "exclusive"),
    ({"port": "COM3", "settle_s": -1}, "settle_s"),
    ({"port": "COM3", "settle_s": "later"}, "settle_s"),
    ({"port": "COM3", "timeout_s": 0}, "timeout_s"),
    ({"port": "COM3", "timeout_s": float("nan")}, "timeout_s"),
    ({"port": "COM3", "timeout_s": 10**400}, "timeout_s"),  # too large even to be a float
    ({"port": "COM3", "settle_s": 10**400}, "settle_s"),
    ({"port": "COM3", "stopbits": 10**400}, "stopbits"),
    ({"port": "COM3", "read_termination": ""}, "read_termination"),
    ({"port": "COM3", "write_termination": None}, "write_termination"),
    ({"port": "COM3", "encoding": "klingon"}, "encoding"),
    ({"port": "COM3", "host": "10.0.0.5"}, "host"),
    ({"port": "COM3", "resync_settle_s": 0}, "resync_settle_s"),
    ({"port": "COM3", "resync_settle_s": "soon"}, "resync_settle_s"),
    ({"port": "COM3", "resync_settle_s": 10**400}, "resync_settle_s"),
    ({"port": "COM3", "resync_timeout_s": True}, "resync_timeout_s"),
    ({"port": "COM3", "resync_timeout_s": -2}, "resync_timeout_s"),
    # The silence has to fit into the time that waiting for it may take.
    ({"port": "COM3", "resync_settle_s": 0.5, "resync_timeout_s": 0.5}, "resync_timeout_s"),
    ({"port": "COM3", "resync_settle_s": 3600}, "resync_settle_s"),
]


@pytest.mark.parametrize(("settings", "named"), BAD_SETTINGS)
def test_from_config_refuses_bad_settings_and_names_them(settings: dict[str, Any], named: str) -> None:
    with pytest.raises(ConfigurationError) as info:
        SerialTransport.from_config(settings)
    assert named in info.value.message
    assert info.value.hint


@pytest.mark.parametrize(
    ("written", "parity"),
    [("n", "N"), ("None", "N"), ("EVEN", "E"), ("o", "O"), ("odd", "O"), ("Mark", "M"), ("space", "S")],
)
def test_parity_may_be_a_letter_or_a_word_in_any_case(written: str, parity: str) -> None:
    assert SerialTransport(port="COM3", parity=written).parity == parity


@pytest.mark.parametrize("name", ["read_termination", "write_termination"])
def test_a_termination_written_without_yaml_double_quotes_is_caught(name: str) -> None:
    section = yaml.safe_load(f"{{port: /dev/ttyUSB0, {name}: '\\r\\n'}}")
    with pytest.raises(ConfigurationError) as info:
        SerialTransport.from_config(section)
    assert name in info.value.message
    assert "double quotes" in (info.value.hint or "")
