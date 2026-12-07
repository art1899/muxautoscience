"""TcpTransport, against small TCP servers on 127.0.0.1.

Each test starts an ``Instrument``: an ``asyncio.start_server`` on an ephemeral
port that behaves as the test says.  Where the exact moment matters - a reply
that comes too late, the instrument hanging up - the test drives the server
side of the connection by hand instead of with delays, so that the outcome
does not depend on timing.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import gc
import hashlib
import os
import select
import socket
import struct
import textwrap
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping
from pathlib import Path
from typing import Any, Self

import pytest
import yaml

from conftest import Approver
from labmux import CallContext, Lab
from labmux.declarative import load_driver_file
from labmux.errors import CommandTimeoutError, CommunicationError, ConfigurationError
from labmux.transports.tcp import TcpTransport

DEFINITIONS = Path(__file__).resolve().parents[1] / "src" / "labmux" / "drivers" / "definitions"

pytestmark = pytest.mark.anyio

Behaviour = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


async def eventually(condition: Callable[[], object], within_s: float = 10.0) -> None:
    """Wait until ``condition()`` is true; fail, rather than hang, if it never is."""
    async with asyncio.timeout(within_s):
        while not condition():
            await asyncio.sleep(0.001)


async def echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Answer every line with ``re:<line>``."""
    while line := await reader.readline():
        writer.write(b"re:" + line)


async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Take whatever comes and never answer."""
    while await reader.read(65536):
        pass


async def deaf(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Do not even read."""
    await asyncio.Event().wait()


def scripted(replies: Mapping[str, str]) -> Behaviour:
    """Answer the listed commands and stay silent on every other."""

    async def behave(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while line := await reader.readline():
            reply = replies.get(line.decode().strip())
            if reply is not None:
                writer.write(reply.encode() + b"\n")

    return behave


class Instrument:
    """A TCP server on 127.0.0.1 that plays the instrument for one test.

    ``behave`` runs once per connection.  ``writers`` holds the server side of
    every connection made so far, so that a test can make the instrument speak
    or hang up at an exact point.  ``receive_buffer`` fixes the size of the
    operating system's receive buffer of every connection (see :data:`SMALL_BUFFER`).
    """

    def __init__(self, behave: Behaviour = echo, *, receive_buffer: int | None = None) -> None:
        self._behave = behave
        self._receive_buffer = receive_buffer
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self.writers: list[asyncio.StreamWriter] = []
        self.port = 0

    @property
    def connections(self) -> int:
        return len(self.writers)

    async def start(self, port: int = 0) -> None:
        if self._receive_buffer is None:
            self._server = await asyncio.start_server(self._serve, "127.0.0.1", port)
        else:
            # Set before listening: a connection takes the size over, and offers the window it
            # allows, when it is accepted.
            listener = socket.socket()
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self._receive_buffer)
            listener.bind(("127.0.0.1", port))
            self._server = await asyncio.start_server(self._serve, sock=listener)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        server, self._server = self._server, None
        if server is None:
            return
        server.close()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for writer in self.writers:
            writer.transport.abort()
        await asyncio.sleep(0)  # the aborted connections are released on the next pass of the loop
        await server.wait_closed()

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.stop()

    async def accepted(self, count: int = 1) -> asyncio.StreamWriter:
        """The server side of connection number ``count``, as soon as it has been made."""
        await eventually(lambda: len(self.writers) >= count)
        return self.writers[count - 1]

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.writers.append(writer)
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        try:
            await self._behave(reader, writer)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass  # the client left first; several tests do that on purpose
        finally:
            self._tasks.discard(task)


@contextlib.asynccontextmanager
async def connected(instrument: Instrument, **settings: Any) -> AsyncIterator[TcpTransport]:
    """An open transport to ``instrument``, closed again at the end whatever happened to it."""
    transport = TcpTransport(host="127.0.0.1", port=instrument.port, **settings)
    await transport.open()
    try:
        yield transport
    finally:
        async with asyncio.timeout(5):
            await transport.close()


def in_an_event_loop_of_its_own(work: Callable[[], Coroutine[Any, Any, object]]) -> None:
    """Run ``work()`` in another event loop, which ends with it - like an earlier ``asyncio.run()``.

    In another thread, because this one has its event loop already.
    """
    thread = threading.Thread(target=lambda: asyncio.run(work()))
    thread.start()
    thread.join()


def unused_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


async def never_connects(*args: object, **kwargs: object) -> Any:
    """Stands in for ``asyncio.open_connection`` when the far end does not answer at all."""
    await asyncio.Event().wait()


#: A buffer size for tests that need a write the instrument does not take to wait (see
#: :func:`fill_the_line`).  Unless a program sets the sizes, Windows grows the send buffer and the
#: receive window as far as the data needs; a size that is set stays, and so does what the
#: operating system holds for a peer that reads nothing.
SMALL_BUFFER = 64 * 1024


async def fill_the_line(writer: asyncio.StreamWriter) -> int:
    """Write zeros past labmux until the operating system takes no more; return how many were written.

    Afterwards asyncio itself holds bytes that wait to be sent, so whatever labmux writes next
    waits in asyncio's buffer, behind them, for an instrument that does not read - the case the
    tests that use this are about.  How much the operating system takes before that differs:
    Linux and macOS take about the two buffer sizes.  Windows takes the whole of any one send
    while what it holds is still below its send buffer size, however large the send (16 MiB at
    once, also with SO_SNDBUF set), and only a later send waits.  So write until a write waits.
    """
    chunk = bytes(1024 * 1024)
    written = 0
    async with asyncio.timeout(10):
        while True:
            writer.write(chunk)
            written += len(chunk)
            await asyncio.sleep(0.05)  # time for the event loop to hand the bytes over
            waiting = writer.transport.get_write_buffer_size()
            if waiting:
                await asyncio.sleep(0.05)
                if writer.transport.get_write_buffer_size() >= waiting:  # and they stay waiting
                    return written
            assert written < 256 * 1024 * 1024, "the operating system takes everything"


def spy_on_open_connection(
    monkeypatch: pytest.MonkeyPatch, *, send_buffer: int | None = None
) -> list[tuple[asyncio.StreamReader, asyncio.StreamWriter]]:
    """Let connections be made as usual, and collect asyncio's side of each for inspection.

    ``send_buffer`` fixes the size of the operating system's send buffer of each connection.
    """
    made: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = []
    real = asyncio.open_connection

    async def spy(*args: Any, **kwargs: Any) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        streams = await real(*args, **kwargs)
        if send_buffer is not None:
            streams[1].get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, send_buffer)
        made.append(streams)
        return streams

    monkeypatch.setattr(asyncio, "open_connection", spy)
    return made


# -- exchanges ----------------------------------------------------------


async def test_ask_sends_one_terminated_line_and_returns_the_reply_without_its_termination() -> None:
    received: list[bytes] = []

    async def behave(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while True:
            received.append(await reader.readuntil(b"\r"))
            writer.write(b"ACME,MODEL 7,1.0\r\n")

    async with (
        Instrument(behave) as instrument,
        connected(instrument, write_termination="\r", read_termination="\r\n") as transport,
    ):
        assert await transport.ask("*IDN?") == "ACME,MODEL 7,1.0"
        assert await transport.ask("*IDN?") == "ACME,MODEL 7,1.0"
    assert received == [b"*IDN?\r", b"*IDN?\r"]


async def test_a_reply_split_across_packets_is_put_together() -> None:
    async def behave(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while await reader.readline():
            for piece in (b"+1", b"2.5\r", b"\n"):  # the last split is inside the termination
                writer.write(piece)
                await writer.drain()
                await asyncio.sleep(0.005)

    async with Instrument(behave) as instrument, connected(instrument, read_termination="\r\n") as transport:
        assert await transport.ask("VOLT?") == "+12.5"
        assert await transport.ask("VOLT?") == "+12.5"


async def test_replies_that_arrive_together_are_handed_out_one_at_a_time() -> None:
    async def behave(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readline()
        writer.write(b"first\nsecond\nthi")
        await reader.readline()
        writer.write(b"rd\n")

    async with Instrument(behave) as instrument, connected(instrument) as transport:
        assert await transport.ask("ALL?") == "first"
        assert await transport.receive() == "second"
        await transport.send("MORE")
        assert await transport.receive() == "third"


async def test_a_binary_block_longer_than_the_stream_limit_is_read_exactly() -> None:
    block = bytes(range(256)) * 1200  # 300 KiB with line feeds all over; asyncio's own limit is 64 KiB

    async def behave(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while await reader.readline():
            writer.write(b"#%d\n" % len(block) + block + b"\n")

    async with Instrument(behave) as instrument, connected(instrument) as transport:
        for _ in range(2):
            async with transport.exclusive():
                await transport.send("CURVE?")
                header = await transport.receive()
                data = await transport.read_exactly(int(header[1:]))
                assert await transport.read_exactly(1) == b"\n"
            assert data == block


async def test_a_line_longer_than_the_stream_limit_is_one_reply() -> None:
    curve = ",".join(f"{n / 7:.6f}" for n in range(40_000))
    assert len(curve) > 5 * 64 * 1024

    async def behave(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while await reader.readline():
            writer.write(curve.encode() + b"\n")

    async with Instrument(behave) as instrument, connected(instrument) as transport:
        assert await transport.ask("CURVE?") == curve
        assert await transport.ask("CURVE?") == curve


async def test_concurrent_asks_do_not_interleave() -> None:
    batches: list[int] = []

    async def behave(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        rest = b""
        while chunk := await reader.read(65536):
            *commands, rest = (rest + chunk).split(b"\n")
            # More than one command at once means that the second was sent before the first was answered.
            batches.append(len(commands))
            for command in commands:
                await asyncio.sleep(0.001)
                writer.write(b"re:" + command + b"\n")

    async with Instrument(behave) as instrument, connected(instrument) as transport:
        replies = await asyncio.gather(*(transport.ask(f"q{n}") for n in range(20)))
    assert replies == [f"re:q{n}" for n in range(20)]
    assert batches == [1] * 20


# -- silence, and replies that come too late --------------------------------


async def test_silence_is_a_timeout_with_a_useful_hint() -> None:
    async with Instrument(silent) as instrument, connected(instrument) as transport:
        with pytest.raises(CommandTimeoutError) as info:
            await transport.ask("HELLO?", timeout_s=0.05)
        assert "no response within 0.05 s" in info.value.message
        assert "powered" in (info.value.hint or "")
        assert info.value.retryable


async def test_a_late_reply_is_not_taken_for_the_answer_to_the_next_command() -> None:
    async with Instrument(scripted({"FAST?": "fast"})) as instrument, connected(instrument) as transport:
        with pytest.raises(CommandTimeoutError):
            await transport.ask("SLOW?", timeout_s=0.05)
        (await instrument.accepted()).write(b"slow\n")  # the answer to SLOW?, after all
        await asyncio.sleep(0.02)  # ... and it has arrived before the next command goes out
        assert await transport.ask("FAST?") == "fast"
        assert await transport.ask("FAST?") == "fast"


async def test_a_late_reply_that_the_event_loop_has_not_seen_yet_is_discarded_too() -> None:
    async with Instrument(scripted({"FAST?": "fast"})) as instrument, connected(instrument) as transport:
        with pytest.raises(CommandTimeoutError):
            await transport.ask("SLOW?", timeout_s=0.05)
        # Written straight to the socket.  The event loop does not run before the next ask, so the
        # late reply sits in the operating system's buffer, where clearing Python buffers misses it.
        (await instrument.accepted()).write(b"slow\n")
        time.sleep(0.02)  # noqa: ASYNC251 - blocking on purpose: the loop must not see the reply arrive
        assert await transport.ask("FAST?") == "fast"
        assert await transport.ask("FAST?") == "fast"


async def test_a_late_reply_that_comes_while_the_next_command_waits_for_silence_is_thrown_away_too() -> None:
    async with Instrument(scripted({"FAST?": "fast"})) as instrument, connected(instrument) as transport:
        with pytest.raises(CommandTimeoutError):
            await transport.ask("SLOW?", timeout_s=0.05)
        # After an exchange that was cut short the transport listens until the line has been
        # silent for a while (0.2 s unless set otherwise) before it writes again.  The answer to
        # SLOW? comes in that time, in two pieces, and whichever is first in the event loop's
        # hands - a piece of it or the end of the wait - none of it may pass for the next reply.
        speak = (await instrument.accepted()).write
        loop = asyncio.get_running_loop()
        loop.call_later(0.03, speak, b"sl")
        loop.call_later(0.08, speak, b"ow\n")
        assert await transport.ask("FAST?") == "fast"
        assert await transport.ask("FAST?") == "fast"


async def test_the_resynchronisation_says_what_it_threw_away() -> None:
    async with Instrument(scripted({"FAST?": "fast"})) as instrument, connected(instrument) as transport:
        with pytest.raises(CommandTimeoutError):
            await transport.ask("SLOW?", timeout_s=0.05)
        mark = transport.resync_mark()
        (await instrument.accepted()).write(b"slow\n")
        time.sleep(0.02)  # noqa: ASYNC251 - blocking on purpose: it waits in the operating system's buffer
        assert await transport.ask("FAST?") == "fast"
        assert transport.dropped_in_resync(mark) == b"slow\n"


async def test_a_declarative_stop_is_confirmed_when_the_answer_it_interrupted_came_during_the_resynchronisation() -> (
    None
):
    """The SCPI supply over TCP, with the transport's default settings: an emergency stop comes while
    set_output waits for its SYST:ERR?, whose answer comes while the transport resynchronises before
    OUTP OFF.  The transport drops it and says so: the driver need not wait for it any more."""
    heard: list[str] = []

    async def supply(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while line := await reader.readline():
            heard.append(line.decode().strip())
            if heard[-1] == "*IDN?":
                writer.write(b"ACME,PS,1,1\n")
            elif heard[-1] == "SYST:ERR?" and heard.count("SYST:ERR?") > 1:
                writer.write(b'0,"No error"\n')  # the first one is answered by hand, below

    dev = load_driver_file(DEFINITIONS / "scpi_power_supply.yaml")
    async with Instrument(supply) as instrument:
        transport = TcpTransport(host="127.0.0.1", port=instrument.port)
        lab = Lab("bench")
        lab.add_device(dev("dev", transport=transport))
        ctx = CallContext(actor="model", source="test", approver=Approver(True))
        async with lab:
            job = asyncio.create_task(
                lab.execute("dev", "set_output", {"voltage_v": 5, "current_limit_a": 1}, ctx=ctx)
            )
            await eventually(lambda: "SYST:ERR?" in heard)
            stop = asyncio.create_task(
                lab.emergency_stop("test", ctx=CallContext(actor="pat", source="test"))
            )
            await eventually(lambda: transport._resyncing)
            (await instrument.accepted()).write(b'0,"No error"\n')  # the interrupted answer, after all
            report = await stop
            await job
    assert report["devices"]["dev"] == {"outcome": "stopped"}, report["devices"]
    assert heard[heard.index("SYST:ERR?") + 1] == "OUTP OFF" and heard[-1] == "SYST:ERR?", heard


@pytest.mark.parametrize("seen_by_the_event_loop", [True, False])
async def test_what_the_instrument_says_unasked_is_not_taken_for_the_answer_to_the_next_command(
    seen_by_the_event_loop: bool,
) -> None:
    async with Instrument(scripted({"FAST?": "fast"})) as instrument, connected(instrument) as transport:
        assert await transport.ask("FAST?") == "fast"
        # No exchange was cut short, so nothing makes the transport listen for silence before it
        # writes: throwing away what has arrived is all that stands between this line and the
        # next reply.
        (await instrument.accepted()).write(b"KEY PRESSED\n")
        if seen_by_the_event_loop:
            await asyncio.sleep(0.02)  # it has arrived, and the transport has it
        else:
            # Blocking on purpose: it has arrived, but the event loop has not run since, so it
            # still sits in the operating system's buffer.
            time.sleep(0.02)  # noqa: ASYNC251
        assert await transport.ask("FAST?") == "fast"
        assert await transport.ask("FAST?") == "fast"


async def test_an_instrument_that_keeps_talking_after_a_timeout_is_not_sent_the_next_command() -> None:
    received = bytearray()

    async def chatter(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async def listen() -> None:
            while data := await reader.read(65536):
                received.extend(data)

        listening = asyncio.create_task(listen())
        try:
            while True:
                writer.write(b"noise\n" * 2000)
                await writer.drain()
                await asyncio.sleep(0)
        finally:
            listening.cancel()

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
        await asyncio.sleep(0.02)
        assert bytes(received) == b"START\n"


async def test_a_cancelled_ask_leaves_the_transport_usable() -> None:
    async with Instrument(scripted({"FAST?": "fast"})) as instrument, connected(instrument) as transport:
        asking = asyncio.create_task(transport.ask("SLOW?"))
        await asyncio.sleep(0.02)  # the command is out and the reply is being waited for
        asking.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asking
        (await instrument.accepted()).write(b"slow\n")  # the reply nobody waits for any more
        await asyncio.sleep(0.02)
        assert await transport.ask("FAST?") == "fast"


async def test_a_cancelled_read_loses_no_bytes() -> None:
    async with Instrument(silent) as instrument, connected(instrument) as transport:
        speak = (await instrument.accepted()).write
        speak(b"+12")
        reading = asyncio.create_task(transport.receive())
        await asyncio.sleep(0.02)  # the first half has arrived, the read waits for the rest
        reading.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reading
        speak(b".5\n")
        assert await transport.receive() == "+12.5"


async def test_a_read_that_times_out_keeps_what_had_arrived_for_the_next_read() -> None:
    async with Instrument(silent) as instrument, connected(instrument) as transport:
        speak = (await instrument.accepted()).write
        speak(b"abc")
        with pytest.raises(CommandTimeoutError):
            await transport.read_exactly(6, timeout_s=0.05)
        speak(b"def")
        assert await transport.read_exactly(6) == b"abcdef"


async def test_an_instrument_that_never_stops_talking_cannot_stall_ask() -> None:
    async def chatter(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while True:
            writer.write(b"noise\n" * 2000)
            await writer.drain()
            await asyncio.sleep(0)

    async with Instrument(chatter) as instrument, connected(instrument) as transport:
        async with asyncio.timeout(5):  # throwing old input away must give up when there is always more
            reply = await transport.ask("STATUS?")
        assert "noise".endswith(reply)  # whatever line was passing; the cut may be inside it


# -- the connection ends ---------------------------------------------------


async def test_the_instrument_hanging_up_mid_reply_fails_at_once_and_on_every_later_call() -> None:
    async def behave(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readline()
        writer.write(b"+12.")  # half a reply ...
        writer.close()  # ... and gone

    async with Instrument(behave) as instrument, connected(instrument, timeout_s=30) as transport:
        async with asyncio.timeout(5):  # at once, not after the 30 s reply timeout
            with pytest.raises(CommunicationError) as info:
                await transport.ask("VOLT?")
        assert not isinstance(info.value, CommandTimeoutError)
        assert "closed by the instrument" in info.value.message
        assert "restarted" in (info.value.hint or "")
        assert "reconnect" in (info.value.hint or "")
        attempts: list[Callable[[], Awaitable[object]]] = [
            lambda: transport.ask("VOLT?"),
            lambda: transport.send("OUTP ON"),
            lambda: transport.receive(),
            lambda: transport.read_exactly(1),
            lambda: transport.query(b"VOLT?\n"),
        ]
        for attempt in attempts:
            async with asyncio.timeout(5):
                with pytest.raises(CommunicationError, match="closed by the instrument") as later:
                    await attempt()
            assert later.value.hint
        assert instrument.connections == 1  # and no reconnect behind the driver's back
        assert "closed by the instrument" in transport.describe()["failure"]


async def test_replies_sent_before_the_instrument_hung_up_are_still_delivered() -> None:
    async def behave(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readline()
        writer.write(b"first\nsecond\n")
        writer.close()

    async with Instrument(behave) as instrument, connected(instrument) as transport:
        assert await transport.ask("ALL?") == "first"
        await asyncio.sleep(0.02)  # the end of the connection is known by now
        assert await transport.receive() == "second"
        with pytest.raises(CommunicationError, match="closed by the instrument"):
            await transport.receive()


async def test_sending_after_the_instrument_hung_up_fails_instead_of_vanishing() -> None:
    async with Instrument(echo) as instrument, connected(instrument) as transport:
        assert await transport.ask("one") == "re:one"
        (await instrument.accepted()).close()
        await asyncio.sleep(0.02)
        # The operating system would still accept the bytes; they would simply go nowhere.
        with pytest.raises(CommunicationError) as info:
            await transport.send("two")
        assert "closed by the instrument" in info.value.message
        assert info.value.hint


@pytest.mark.parametrize("last_words", [b"", b"BYE\n"])
async def test_sending_after_a_goodbye_that_the_event_loop_has_not_seen_yet_fails_too(
    last_words: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = spy_on_open_connection(monkeypatch)
    # A plain socket plays the instrument here, so that its goodbye is on the wire the moment it
    # says it.  A server in this event loop would hang up only when the loop next runs.
    with socket.socket() as listening:
        listening.bind(("127.0.0.1", 0))
        listening.listen()
        listening.settimeout(5)
        transport = TcpTransport(host="127.0.0.1", port=listening.getsockname()[1])
        await transport.open()
        try:
            instrument, _ = listening.accept()
            with instrument:
                instrument.sendall(last_words)
            # Blocking on purpose: the goodbye arrives, and the event loop does not get to see it.
            assert select.select([made[0][1].get_extra_info("socket")], [], [], 5)[0]
            time.sleep(0.02)  # noqa: ASYNC251
            # The operating system would still accept the bytes; they would simply go nowhere.
            with pytest.raises(CommunicationError, match="closed by the instrument") as info:
                await transport.send("STOP")
            assert info.value.hint
        finally:
            await transport.close()


async def test_sending_at_the_moment_the_instrument_hangs_up_fails_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = spy_on_open_connection(monkeypatch)
    received = bytearray()

    async def behave(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while chunk := await reader.read(65536):
            received.extend(chunk)

    async with Instrument(behave) as instrument, connected(instrument) as transport:
        await transport.send("one")
        await eventually(lambda: received == b"one\n")
        # What asyncio does when the instrument's goodbye arrives: it notes the end of the stream.
        # The transport gets to know of it on the next pass of the event loop; a command sent in
        # between must not look like one that went out.
        made[0][0].feed_eof()
        with pytest.raises(CommunicationError, match="closed by the instrument") as info:
            await transport.send("two")
        assert info.value.hint
        await asyncio.sleep(0.02)
        assert received == b"one\n"


async def test_sending_at_the_moment_the_connection_is_lost_fails_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = spy_on_open_connection(monkeypatch)
    async with Instrument(silent) as instrument, connected(instrument) as transport:
        await transport.send("one")
        # What asyncio does when the connection breaks: it hands the error to the stream, where
        # the write finds it before the transport's own bookkeeping has heard of it.
        made[0][0].set_exception(ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"))
        with pytest.raises(CommunicationError, match="was lost: ConnectionResetError") as info:
            await transport.send("two")
        assert not isinstance(info.value, CommandTimeoutError)
        assert isinstance(info.value.__cause__, ConnectionResetError)
        assert "reconnect" in (info.value.hint or "")
        with pytest.raises(CommunicationError, match="was lost"):
            await transport.send("three")
        assert "was lost" in transport.describe()["failure"]


async def test_the_instrument_hanging_up_while_the_next_command_waits_for_silence_fails_at_once() -> None:
    received = bytearray()

    async def behave(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while data := await reader.read(65536):
            received.extend(data)

    # The silence it listens for (5 s) lasts longer than the test takes to hang up, however slow
    # the machine.
    async with (
        Instrument(behave) as instrument,
        connected(instrument, timeout_s=30, resync_settle_s=5.0, resync_timeout_s=10.0) as transport,
    ):
        with pytest.raises(CommandTimeoutError):
            await transport.ask("SLOW?", timeout_s=0.05)
        stopping = asyncio.create_task(transport.send("STOP"))
        await asyncio.sleep(0.05)  # after a timeout it listens for silence before it writes
        (await instrument.accepted()).close()
        async with asyncio.timeout(5):  # not after the 30 s that a reply may take
            with pytest.raises(CommunicationError) as info:
                await stopping
        assert not isinstance(info.value, CommandTimeoutError)
        assert "closed by the instrument" in info.value.message
        assert info.value.hint
        await asyncio.sleep(0.02)
        assert bytes(received) == b"SLOW?\n"


class Crashing:
    """An instrument that takes one line and then resets the connection, as one that crashed does.

    A plain socket served by a thread, closed with a linger time of zero: that sends a reset and
    nothing else, on every system.  (asyncio's abort() does the same on Linux and macOS, but on
    Windows its event loop shuts the connection down in good order before it closes the socket,
    so the instrument seems to hang up politely and the reset comes after the end of the stream.)
    """

    def __init__(self) -> None:
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._listener.settimeout(10)
        self.port = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, name="crashing instrument", daemon=True)

    def _serve(self) -> None:
        with contextlib.suppress(OSError):  # nobody came, or the test ended first
            connection, _ = self._listener.accept()
            with connection:
                connection.settimeout(10)
                received = b""
                while not received.endswith(b"\n") and (chunk := connection.recv(1024)):
                    received += chunk
                linger = struct.pack("HH" if os.name == "nt" else "ii", 1, 0)
                connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        with contextlib.suppress(OSError):
            self._listener.shutdown(socket.SHUT_RDWR)  # ends a wait in accept() at once, where it does
        self._listener.close()
        self._thread.join(10)


async def test_a_connection_reset_is_reported_with_its_cause() -> None:
    with Crashing() as instrument:
        transport = TcpTransport(host="127.0.0.1", port=instrument.port, timeout_s=30)
        await transport.open()
        try:
            async with asyncio.timeout(5):
                with pytest.raises(CommunicationError) as info:
                    await transport.ask("VOLT?")
            assert not isinstance(info.value, CommandTimeoutError)
            assert "was lost: ConnectionResetError" in info.value.message
            assert isinstance(info.value.__cause__, ConnectionResetError)
            assert "reconnect" in (info.value.hint or "")
            with pytest.raises(CommunicationError, match="was lost"):
                await transport.send("OUTP ON")
            with pytest.raises(CommunicationError, match="was lost"):
                await transport.receive()
        finally:
            async with asyncio.timeout(5):  # as connected() does
                await transport.close()


async def test_a_connection_that_the_network_stack_gave_up_on_is_not_mistaken_for_a_slow_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = spy_on_open_connection(monkeypatch)
    async with Instrument(silent) as instrument, connected(instrument, timeout_s=30) as transport:
        asking = asyncio.create_task(transport.ask("VOLT?"))
        await asyncio.sleep(0.02)
        # What asyncio does when the keepalive probes stay unanswered (cable pulled, power cut):
        # the socket reports ETIMEDOUT, which is a TimeoutError, just like a reply timeout.
        made[0][0].set_exception(TimeoutError(errno.ETIMEDOUT, "Connection timed out"))
        async with asyncio.timeout(5):
            with pytest.raises(CommunicationError) as info:
                await asking
        assert not isinstance(info.value, CommandTimeoutError)
        assert "was lost: TimeoutError" in info.value.message
        assert "keepalive" in (info.value.hint or "")
        with pytest.raises(CommunicationError, match="was lost"):
            await transport.send("OUTP ON")


async def test_there_is_no_silent_reconnect_but_closing_and_opening_again_works() -> None:
    async with Instrument(echo) as instrument:
        transport = TcpTransport(host="127.0.0.1", port=instrument.port)
        await transport.open()
        assert await transport.ask("one") == "re:one"
        (await instrument.accepted()).close()  # the instrument restarts
        await asyncio.sleep(0.02)
        for _ in range(3):
            with pytest.raises(CommunicationError, match="closed by the instrument"):
                await transport.ask("two")
        await asyncio.sleep(0.02)
        assert instrument.connections == 1
        await transport.close()
        assert "failure" not in transport.describe()
        await transport.open()
        assert await transport.ask("three") == "re:three"
        assert instrument.connections == 2
        await transport.close()


async def test_closing_wakes_a_read_that_is_waiting() -> None:
    async with Instrument(silent) as instrument:
        transport = TcpTransport(host="127.0.0.1", port=instrument.port, timeout_s=30)
        await transport.open()
        reading = asyncio.create_task(transport.receive())
        await asyncio.sleep(0.02)
        async with asyncio.timeout(5):
            await transport.close()
            with pytest.raises(CommunicationError, match="is closed") as info:
                await reading
        assert info.value.hint


async def test_closing_ends_a_write_that_is_waiting_and_says_that_the_connection_was_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = spy_on_open_connection(monkeypatch, send_buffer=SMALL_BUFFER)
    async with Instrument(deaf, receive_buffer=SMALL_BUFFER) as instrument:
        transport = TcpTransport(host="127.0.0.1", port=instrument.port, timeout_s=0.1)
        await transport.open()
        line = made[0][1]
        await fill_the_line(line)
        waiting = line.transport.get_write_buffer_size()
        data = bytes(16 * 1024 * 1024)
        writing = asyncio.create_task(transport.write(data, timeout_s=30))
        # The instrument takes nothing more: the bytes wait to be sent, and the write waits with them.
        await eventually(lambda: line.transport.get_write_buffer_size() > waiting)
        assert not writing.done()
        async with asyncio.timeout(5):
            await transport.close()
            # Not a return as if the command had gone out: what still waited went with the connection.
            with pytest.raises(CommunicationError, match="is closed") as info:
                await writing
        assert not isinstance(info.value, CommandTimeoutError)  # nothing to wait longer for, or to retry
        assert info.value.hint


# -- opening and closing ---------------------------------------------------


async def test_opening_fails_with_a_hint_when_nothing_listens() -> None:
    transport = TcpTransport(host="127.0.0.1", port=unused_port())
    with pytest.raises(CommunicationError) as info:
        await transport.open()
    assert f"cannot connect to 127.0.0.1:{transport.port}" in info.value.message
    assert "one client at a time" in (info.value.hint or "")
    assert "switched on" in (info.value.hint or "")
    assert isinstance(info.value.__cause__, OSError)
    assert not transport.is_open
    with pytest.raises(CommunicationError, match="not open"):
        await transport.ask("*IDN?")


async def test_a_refused_connection_and_an_unreachable_instrument_are_told_apart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = TcpTransport(host="127.0.0.1", port=unused_port())
    with pytest.raises(CommunicationError) as refused:
        await transport.open()
    assert "ConnectionRefusedError" in refused.value.message
    assert "Nothing accepts connections there" in (refused.value.hint or "")
    assert "interface is enabled" in (refused.value.hint or "")

    async def no_route(*args: object, **kwargs: object) -> Any:
        raise OSError(errno.EHOSTUNREACH, "No route to host")

    monkeypatch.setattr(asyncio, "open_connection", no_route)
    with pytest.raises(CommunicationError) as unreachable:
        await transport.open()
    assert "No route to host" in unreachable.value.message
    assert "cabling" in (unreachable.value.hint or "")
    assert "Nothing accepts connections there" not in (unreachable.value.hint or "")
    assert "one client at a time" in (unreachable.value.hint or "")
    assert not transport.is_open


async def test_messages_show_an_ipv6_address_apart_from_the_port(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_route(*args: object, **kwargs: object) -> Any:
        raise OSError(errno.EHOSTUNREACH, "No route to host")

    monkeypatch.setattr(asyncio, "open_connection", no_route)
    with pytest.raises(CommunicationError) as info:
        await TcpTransport(host="2001:db8::20", port=5025).open()
    assert "cannot connect to [2001:db8::20]:5025:" in info.value.message


async def test_opening_can_be_tried_again_once_the_instrument_is_up() -> None:
    instrument = Instrument(echo)
    await instrument.start()
    port = instrument.port
    await instrument.stop()  # still starting up: nothing listens on its port
    transport = TcpTransport(host="127.0.0.1", port=port)
    with pytest.raises(CommunicationError, match="cannot connect"):
        await transport.open()
    await instrument.start(port)
    try:
        await transport.open()
        assert await transport.ask("up?") == "re:up?"
        await transport.close()
    finally:
        await instrument.stop()


async def test_a_connection_attempt_that_gets_no_answer_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(asyncio, "open_connection", never_connects)
    transport = TcpTransport(host="127.0.0.1", port=5025, connect_timeout_s=0.05)
    with pytest.raises(CommandTimeoutError) as info:
        await transport.open()
    assert "cannot connect to 127.0.0.1:5025: no answer within 0.05 s" in info.value.message
    assert "one client at a time" in (info.value.hint or "")
    assert not transport.is_open


async def test_a_host_name_that_does_not_resolve_is_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unknown_host(*args: object, **kwargs: object) -> Any:
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr(asyncio, "open_connection", unknown_host)
    transport = TcpTransport(host="scope-7.lab.example", port=5025)
    with pytest.raises(CommunicationError) as info:
        await transport.open()
    assert "cannot connect to scope-7.lab.example:5025" in info.value.message
    assert "host name" in (info.value.hint or "")
    assert not transport.is_open


async def test_a_cancelled_open_leaves_the_transport_closed_and_usable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with Instrument(echo) as instrument:
        transport = TcpTransport(host="127.0.0.1", port=instrument.port)
        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "open_connection", never_connects)
            opening = asyncio.create_task(transport.open())
            await asyncio.sleep(0.02)
            opening.cancel()
            with pytest.raises(asyncio.CancelledError):
                await opening
        assert not transport.is_open
        await transport.open()
        assert await transport.ask("again") == "re:again"
        await transport.close()


async def test_opening_is_reference_counted_and_the_last_close_hangs_up() -> None:
    hung_up = asyncio.Event()

    async def behave(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while line := await reader.readline():
            writer.write(b"re:" + line)
        hung_up.set()

    async with Instrument(behave) as instrument:
        transport = TcpTransport(host="127.0.0.1", port=instrument.port)
        await transport.open()
        await transport.open()
        assert await transport.ask("a") == "re:a"
        await transport.close()
        still_open = transport.is_open  # under a name of its own: mypy takes a property for constant
        assert still_open
        assert await transport.ask("b") == "re:b"
        assert instrument.connections == 1
        assert not hung_up.is_set()
        await transport.close()
        assert not transport.is_open
        async with asyncio.timeout(5):
            await hung_up.wait()
        await transport.close()  # one close too many is harmless
        with pytest.raises(CommunicationError, match="not open"):
            await transport.ask("c")


def accepts_connections(task: asyncio.Task[Any]) -> bool:
    """Whether ``task`` is the proactor event loop's wait for a listening socket's next connection."""
    return getattr(task.get_coro(), "__qualname__", None) == "IocpProactor.accept.<locals>.accept_coro"


async def test_open_and_close_leave_no_task_behind() -> None:
    async with Instrument(echo) as instrument:
        before = asyncio.all_tasks()
        transport = TcpTransport(host="127.0.0.1", port=instrument.port)
        for n in range(3):
            await transport.open()
            assert await transport.ask(f"q{n}") == f"re:q{n}"
            await transport.close()
        await transport.open()
        (await instrument.accepted(4)).close()  # this time the instrument goes first
        with pytest.raises(CommunicationError):
            await transport.ask("anyone?")
        await transport.close()

        def left_behind() -> set[asyncio.Task[Any]]:
            # One that was there before may end meanwhile.  Not counted: the task in which Windows'
            # event loop waits for the instrument's next connection, made anew for every connection
            # it accepts.  That is the instrument's; labmux only ever connects, it never accepts.
            return {task for task in asyncio.all_tasks() - before if not accepts_connections(task)}

        try:
            await eventually(lambda: not left_behind())
        except TimeoutError:
            pytest.fail(f"tasks left behind: {left_behind()}")


async def test_a_transport_dropped_while_open_gives_up_its_connection() -> None:
    hung_up = asyncio.Event()

    async def behave(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while await reader.read(1024):
                pass
        finally:
            hung_up.set()

    async with Instrument(behave) as instrument:
        transport = TcpTransport(host="127.0.0.1", port=instrument.port)
        await transport.open()
        await instrument.accepted()
        del transport  # forgotten without close(): the instrument's only client slot must not stay taken
        gc.collect()
        async with asyncio.timeout(5):
            await hung_up.wait()


# asyncio cannot close a connection whose event loop is over.  Its stream writer, its transport and
# the socket each say so with a ResourceWarning when the connection is finally let go.
@pytest.mark.filterwarnings("ignore::ResourceWarning")
async def test_a_connection_left_open_by_an_event_loop_that_is_over_is_refused_and_can_be_closed() -> None:
    received = bytearray()
    hung_up = asyncio.Event()

    async def behave(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while chunk := await reader.read(65536):
            received.extend(chunk)
        hung_up.set()

    async with Instrument(behave) as instrument:
        transport = TcpTransport(host="127.0.0.1", port=instrument.port)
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
        async with asyncio.timeout(5):
            # asyncio cannot close the connection any more; it is hung up all the same ...
            await transport.close()
            await hung_up.wait()  # ... and the instrument has its client slot back
        assert not transport.is_open
        assert received == b""  # and nothing went out behind the errors
        # What is left of the old connection goes now, not in the middle of another test.  The
        # errors caught above still know where they came from, so they go first.
        del info
        gc.collect()
        await transport.open()
        try:
            await transport.send("again")
            await eventually(lambda: received == b"again\n")
        finally:
            await transport.close()


# -- flow control ------------------------------------------------------------


async def test_unread_input_is_bounded_and_none_of_it_is_lost() -> None:
    total, piece = 32 * 1024 * 1024, 64 * 1024
    sent = 0
    expected = hashlib.sha256()

    async def flood(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal sent
        for n in range(total // piece):
            block = bytes([n % 251]) * piece
            expected.update(block)
            writer.write(block)
            await writer.drain()
            sent += piece

    async with Instrument(flood) as instrument, connected(instrument, timeout_s=30) as transport:
        while True:  # nobody reads: wait until the instrument cannot get rid of any more
            before = sent
            await asyncio.sleep(0.05)
            if sent and sent == before:
                break
        assert sent < total  # held back by flow control, not swallowed into memory
        data = await transport.read_exactly(total)
        assert hashlib.sha256(data).hexdigest() == expected.hexdigest()


async def test_a_write_the_instrument_does_not_take_times_out_and_does_not_hold_up_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = spy_on_open_connection(monkeypatch, send_buffer=SMALL_BUFFER)
    async with Instrument(deaf, receive_buffer=SMALL_BUFFER) as instrument:
        transport = TcpTransport(host="127.0.0.1", port=instrument.port, timeout_s=0.05)
        await transport.open()
        await fill_the_line(made[0][1])
        with pytest.raises(CommandTimeoutError) as info:
            async with asyncio.timeout(5):  # a write that is not timed out would wait for ever
                await transport.write(bytes(16 * 1024 * 1024))
        assert "write: no response within 0.05 s" in info.value.message
        async with asyncio.timeout(5):  # the bytes that never left must not keep the close waiting
            await transport.close()
        assert not transport.is_open


async def test_a_cancelled_close_still_drops_the_connection_and_what_was_not_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = spy_on_open_connection(monkeypatch, send_buffer=SMALL_BUFFER)
    listen = asyncio.Event()
    received = 0
    ended = asyncio.Event()

    async def behave(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal received
        await listen.wait()
        try:
            while chunk := await reader.read(65536):
                received += len(chunk)
        finally:
            ended.set()

    data = bytes(16 * 1024 * 1024)
    async with Instrument(behave, receive_buffer=SMALL_BUFFER) as instrument:
        transport = TcpTransport(host="127.0.0.1", port=instrument.port)
        await transport.open()
        before = await fill_the_line(made[0][1])
        with pytest.raises(CommandTimeoutError):
            async with asyncio.timeout(5):  # a write that is not timed out would wait for ever
                await transport.write(data, timeout_s=0.05)
        closing = asyncio.create_task(transport.close())
        await asyncio.sleep(0.02)  # close is waiting for the unsent bytes to leave
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert not transport.is_open
        listen.set()
        async with asyncio.timeout(5):
            await ended.wait()
        # What the operating system had taken may still arrive; labmux's bytes waited behind it in
        # asyncio's buffer, and were dropped with the connection, not sent later.
        assert received <= before


# -- settings ---------------------------------------------------------------


@pytest.mark.parametrize("enabled", [True, False])
async def test_nodelay_and_keepalive_are_applied_to_the_socket(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    made = spy_on_open_connection(monkeypatch)
    async with Instrument(echo) as instrument, connected(instrument, nodelay=enabled, keepalive=enabled):
        sock = made[0][1].get_extra_info("socket")
        # asyncio switches TCP_NODELAY on by itself, so "off" has to be applied as well.
        assert bool(sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY)) is enabled
        assert bool(sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)) is enabled
        if enabled and hasattr(socket, "TCP_KEEPIDLE"):
            # Probing starts after 30 s of silence instead of the usual two hours.
            assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE) == 30


async def test_describe_shows_address_and_settings_and_constructing_opens_nothing() -> None:
    async with Instrument(echo) as instrument:
        transport = TcpTransport(
            host="127.0.0.1", port=instrument.port, timeout_s=1.5, read_termination="\r\n"
        )
        assert transport.describe() == {
            "type": "tcp",
            "host": "127.0.0.1",
            "port": instrument.port,
            "open": False,
            "timeout_s": 1.5,
            "connect_timeout_s": 5.0,
            "nodelay": True,
            "keepalive": True,
            "write_termination": "\n",
            "read_termination": "\r\n",
            "encoding": "ascii",
        }
        await asyncio.sleep(0.02)
        assert instrument.connections == 0
        await transport.open()
        assert transport.describe()["open"] is True
        await transport.close()
        assert transport.describe()["open"] is False


@pytest.mark.parametrize(
    "host",
    [
        "admin:hunter2@192.168.1.20",
        "admin:hunter2@192.168.1.20:5025",
        "tcp://admin:hunter2@192.168.1.20",
        "admin:hunter 2@192.168.1.20",  # refused for the space in it, but not to be repeated either
    ],
)
def test_a_login_written_into_the_host_is_refused_and_not_repeated(host: str) -> None:
    with pytest.raises(ConfigurationError) as info:
        TcpTransport(host=host, port=5025)
    assert "host" in info.value.message
    assert "192.168.1.20" in info.value.message  # which instrument is meant can still be seen
    assert "hunter" not in str(info.value)
    assert info.value.hint


def test_a_port_written_into_the_host_is_refused_and_the_port_setting_pointed_out() -> None:
    with pytest.raises(ConfigurationError) as info:
        TcpTransport(host="192.168.1.20:5025", port=5025)
    assert "host" in info.value.message
    assert "port: 5025" in (info.value.hint or "")


@pytest.mark.parametrize("host", ["::1", "fe80::1%eth0", "2001:db8::20"])
def test_an_ipv6_address_is_a_host(host: str) -> None:
    assert TcpTransport(host=host, port=5025).describe()["host"] == host


async def test_a_transport_that_was_never_opened_refuses_io() -> None:
    transport = TcpTransport(host="127.0.0.1", port=5025)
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


async def test_from_config_takes_the_transport_section_of_a_lab_configuration() -> None:
    async with Instrument(echo) as instrument:
        section = yaml.safe_load(
            textwrap.dedent(
                f"""
                host: 127.0.0.1
                port: "{instrument.port}"   # text, as after ${{NAME}} substitution
                timeout_s: 5e-1             # YAML reads this spelling as text, too
                keepalive: "no"
                nodelay: on
                read_termination: "\\n"
                """
            )
        )
        assert section["timeout_s"] == "5e-1"
        transport = TcpTransport.from_config(section)
        assert (transport.port, transport.timeout_s) == (instrument.port, 0.5)
        assert (transport.keepalive, transport.nodelay) == (False, True)
        assert transport.read_termination == "\n"
        await transport.open()
        assert await transport.ask("hello") == "re:hello"
        await transport.close()


def test_the_settings_for_resynchronising_can_be_given_in_a_lab_configuration() -> None:
    section = yaml.safe_load("{host: 192.168.1.20, port: 5025, resync_settle_s: 5e-2, resync_timeout_s: 0.5}")
    assert section["resync_settle_s"] == "5e-2"  # text: that is how YAML reads this spelling
    transport = TcpTransport.from_config(section)
    assert (transport.resync_settle_s, transport.resync_timeout_s) == (0.05, 0.5)
    # Given one of them only, the other keeps the base class's default - whatever that is.
    untouched = TcpTransport(host="192.168.1.20", port=5025)
    longer = TcpTransport(host="192.168.1.20", port=5025, resync_timeout_s=3600)
    assert longer.resync_timeout_s == 3600
    assert longer.resync_settle_s == untouched.resync_settle_s


BAD_SETTINGS: list[tuple[dict[str, Any], str]] = [
    ({"port": 5025}, "host"),
    ({"host": "", "port": 5025}, "host"),
    ({"host": "scope 7", "port": 5025}, "host"),
    ({"host": "tcp://192.168.1.20", "port": 5025}, "host"),
    ({"host": "admin:hunter2@192.168.1.20", "port": 5025}, "host"),
    ({"host": "192.168.1.20:5025", "port": 5025}, "host"),
    ({"host": 7, "port": 5025}, "host"),
    ({"host": None, "port": 5025}, "host"),
    ({"host": "h"}, "port"),
    ({"host": "h", "port": 0}, "port"),
    ({"host": "h", "port": 70000}, "port"),
    ({"host": "h", "port": "scpi"}, "port"),
    ({"host": "h", "port": True}, "port"),
    ({"host": "h", "port": 5025.5}, "port"),
    ({"host": "h", "port": None}, "port"),
    ({"host": "h", "port": 5025, "timeout_s": 0}, "timeout_s"),
    ({"host": "h", "port": 5025, "timeout_s": -1}, "timeout_s"),
    ({"host": "h", "port": 5025, "timeout_s": "soon"}, "timeout_s"),
    ({"host": "h", "port": 5025, "timeout_s": float("nan")}, "timeout_s"),
    ({"host": "h", "port": 5025, "timeout_s": float("inf")}, "timeout_s"),
    ({"host": "h", "port": 5025, "timeout_s": True}, "timeout_s"),
    ({"host": "h", "port": 5025, "timeout_s": 10**400}, "timeout_s"),  # too large even to be a float
    ({"host": "h", "port": 5025, "connect_timeout_s": 10**400}, "connect_timeout_s"),
    ({"host": "h", "port": 5025, "connect_timeout_s": 0}, "connect_timeout_s"),
    ({"host": "h", "port": 5025, "connect_timeout_s": [5]}, "connect_timeout_s"),
    ({"host": "h", "port": 5025, "nodelay": "maybe"}, "nodelay"),
    ({"host": "h", "port": 5025, "keepalive": 2}, "keepalive"),
    ({"host": "h", "port": 5025, "keepalive": None}, "keepalive"),
    ({"host": "h", "port": 5025, "read_termination": ""}, "read_termination"),
    ({"host": "h", "port": 5025, "read_termination": 10}, "read_termination"),
    ({"host": "h", "port": 5025, "write_termination": None}, "write_termination"),
    ({"host": "h", "port": 5025, "write_termination": "\xa7"}, "write_termination"),
    ({"host": "h", "port": 5025, "encoding": "klingon"}, "encoding"),
    ({"host": "h", "port": 5025, "encoding": 8}, "encoding"),
    ({"host": "h", "port": 5025, "baudrate": 9600}, "baudrate"),
    ({"host": "h", "port": 5025, "resync_settle_s": 0}, "resync_settle_s"),
    ({"host": "h", "port": 5025, "resync_settle_s": "soon"}, "resync_settle_s"),
    ({"host": "h", "port": 5025, "resync_settle_s": 10**400}, "resync_settle_s"),
    ({"host": "h", "port": 5025, "resync_timeout_s": True}, "resync_timeout_s"),
    ({"host": "h", "port": 5025, "resync_timeout_s": -2}, "resync_timeout_s"),
    # The silence has to fit into the time that waiting for it may take.
    ({"host": "h", "port": 5025, "resync_settle_s": 0.5, "resync_timeout_s": 0.5}, "resync_timeout_s"),
    ({"host": "h", "port": 5025, "resync_settle_s": 3600}, "resync_settle_s"),
]


@pytest.mark.parametrize(("settings", "named"), BAD_SETTINGS)
def test_from_config_refuses_bad_settings_and_names_them(settings: dict[str, Any], named: str) -> None:
    with pytest.raises(ConfigurationError) as info:
        TcpTransport.from_config(settings)
    assert named in info.value.message
    assert info.value.hint


@pytest.mark.parametrize("name", ["read_termination", "write_termination"])
def test_a_termination_written_without_yaml_double_quotes_is_caught(name: str) -> None:
    section = yaml.safe_load(f"{{host: 192.168.1.20, port: 5025, {name}: '\\r\\n'}}")
    assert section[name] == "\\r\\n"  # four characters: YAML unescapes in double quotes only
    with pytest.raises(ConfigurationError) as info:
        TcpTransport.from_config(section)
    assert name in info.value.message
    assert "double quotes" in (info.value.hint or "")
