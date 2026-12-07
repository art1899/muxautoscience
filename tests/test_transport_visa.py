"""VisaTransport against PyVISA's simulation backend (pyvisa-sim).

The simulated bench is the YAML text below, written to ``tmp_path`` for every
test.  pyvisa-sim answers instantly and never misbehaves, so the failure paths
are produced on purpose: a query the instrument never answers, a reply sent
late through a second VISA session, and a VISA library that blocks, fails or
loses its connection (patched functions of the simulated library).
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import math
import sys
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from labmux.errors import (
    CommandTimeoutError,
    CommunicationError,
    ConfigurationError,
    DriverError,
    LabmuxError,
)
from labmux.transports import visa as visa_module
from labmux.transports.visa import VisaTransport

pyvisa = pytest.importorskip("pyvisa")
pytest.importorskip("pyvisa_sim")

pytestmark = pytest.mark.anyio

GPIB = "GPIB0::12::INSTR"
LAN = "TCPIP0::192.168.1.20::INSTR"
USB = "USB0::0x1AB1::0x0E11::DP8C1234::INSTR"
IDN = "ACME,TB-100,1234,1.0"

# "HOLD?" is a query the instrument never answers; "LATE" makes it send a reply
# that nobody is waiting for.  USB replies end with END only, without a terminator.
SIMULATION = r"""
spec: "1.1"
devices:
  bath:
    eom:
      GPIB INSTR: {q: "\n", r: "\n"}
      TCPIP INSTR: {q: "\r\n", r: "\r\n"}
      USB INSTR: {q: "\n", r: ""}
    error: ERROR
    dialogues:
      - {q: "*IDN?", r: "ACME,TB-100,1234,1.0"}
      - {q: "HOLD?"}
      - {q: "LATE", r: "late reply"}
      - {q: "TWO?", r: "one\ntwo"}
      - {q: "BLOCK?", r: "#15HELLO"}
      - {q: "Q1?", r: "A1"}
      - {q: "Q2?", r: "A2"}
      - {q: "Q3?", r: "A3"}
      - {q: "Q4?", r: "A4"}
      - {q: "Q5?", r: "A5"}
    properties:
      temperature:
        default: 25.0
        getter: {q: "TEMP?", r: "{:.1f}"}
        setter: {q: "TEMP {:.1f}"}
        specs: {min: 0, max: 95, type: float}
resources:
  GPIB0::12::INSTR: {device: bath}
  TCPIP0::192.168.1.20::INSTR: {device: bath}
  USB0::0x1AB1::0x0E11::DP8C1234::INSTR: {device: bath}
"""


def visa_threads() -> list[str]:
    return [thread.name for thread in threading.enumerate() if thread.name.startswith("labmux-visa")]


def wait_until(condition: Callable[[], bool], timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.005)
    return True


@pytest.fixture(autouse=True)
def no_leaked_threads() -> Iterator[None]:
    """Every test must leave without a VISA worker thread, whatever it did to the transport."""
    yield
    assert wait_until(lambda: not visa_threads()), f"VISA worker threads left behind: {visa_threads()}"


@pytest.fixture
def sim(tmp_path: Path) -> Iterator[str]:
    """The PyVISA backend specifier of a fresh simulated bench."""
    definition = tmp_path / "bench.yaml"
    definition.write_text(SIMULATION, encoding="ascii")
    backend = f"{definition}@sim"
    yield backend
    pyvisa.ResourceManager(backend).close()


def library(backend: str) -> Any:
    """The simulated VISA library behind ``backend``; PyVISA keeps one per definition file."""
    return pyvisa.ResourceManager(backend).visalib


def open_sessions(backend: str) -> int:
    return len(pyvisa.ResourceManager(backend).list_opened_resources())


def instrument_says_late(backend: str, resource: str = GPIB) -> None:
    """Make the instrument send a reply nobody is waiting for, through a second VISA session."""
    backdoor = pyvisa.ResourceManager(backend).open_resource(resource)
    try:
        backdoor.write_raw(b"LATE\n")
    finally:
        backdoor.close()


class Talkative:
    """An instrument that is talking whenever it is listened to.

    Each VISA read finds a message that the instrument sent unasked waiting for it, ``times``
    reads in all (``math.inf``: it never falls silent).  The talk is driven by the transport's
    own reads, not by a clock or a thread, so the instrument is talking whenever the transport
    listens, however slowly the computer runs.
    """

    def __init__(self, backend: str, monkeypatch: pytest.MonkeyPatch, *, times: float = math.inf) -> None:
        self.backend = backend
        self.times = times
        self.said = 0
        #: The transport's reads and writes, in order: "talk" (a read that found talk waiting),
        #: "read" (one that did not) and the bytes of each write.
        self.log: list[str | bytes] = []
        #: When each of them began (time.monotonic(), the clock of pyvisa-sim's time limits).
        self.at: list[float] = []
        self._saying = False
        lib = library(backend)
        self._read_with, self._write_with = lib.read, lib.write
        monkeypatch.setattr(lib, "read", self._read)
        monkeypatch.setattr(lib, "write", self._write)

    def _read(self, session: Any, count: int) -> Any:
        self.at.append(time.monotonic())
        if self.said < self.times:
            self.said += 1
            self._saying = True
            try:
                instrument_says_late(self.backend)
            finally:
                self._saying = False
            self.log.append("talk")
        else:
            self.log.append("read")
        return self._read_with(session, count)

    def _write(self, session: Any, data: bytes) -> Any:
        if not self._saying:
            self.at.append(time.monotonic())
            self.log.append(bytes(data))
        return self._write_with(session, data)


@contextlib.asynccontextmanager
async def opened(transport: VisaTransport) -> AsyncIterator[VisaTransport]:
    await transport.open()
    try:
        yield transport
    finally:
        await transport.close()


class BlockedReads:
    """A VISA library that stays inside ``read`` until the test lets go.

    This is what a real VISA read does while the instrument is silent: it
    cannot be interrupted, and it may outlast the time limit it was given
    (GPIB drivers round time limits up).
    """

    def __init__(self, lib: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        self.release = threading.Event()
        self.entered = threading.Event()
        self._real = lib.read
        monkeypatch.setattr(lib, "read", self._read)

    def _read(self, session: Any, count: int) -> Any:
        self.entered.set()
        self.release.wait(2.0)
        return self._real(session, count)


class Calls:
    """Records every call made into the simulated VISA library, and whether two ever overlapped."""

    def __init__(self, lib: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        self.log: list[tuple[str, str]] = []
        self.overlapped = False
        self._inside = 0
        self._lock = threading.Lock()
        for name in ("open", "close", "read", "write", "set_attribute"):
            monkeypatch.setattr(lib, name, self._wrap(name, getattr(lib, name)))

    def _wrap(self, name: str, real: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            with self._lock:
                self._inside += 1
                self.overlapped = self.overlapped or self._inside > 1
                self.log.append((name, threading.current_thread().name))
            try:
                return real(*args, **kwargs)
            finally:
                with self._lock:
                    self._inside -= 1

        return call

    def count(self, *names: str) -> int:
        return sum(1 for name, _ in self.log if name in names)


def fail_reads(
    lib: Any, monkeypatch: pytest.MonkeyPatch, error: Exception, *, times: int = 10**6
) -> list[int]:
    """Make the next ``times`` reads of the simulated VISA library raise ``error``."""
    real = lib.read
    failed: list[int] = []

    def read(session: Any, count: int) -> Any:
        if len(failed) < times:
            failed.append(count)
            raise error
        return real(session, count)

    monkeypatch.setattr(lib, "read", read)
    return failed


# -- ordinary exchanges ---------------------------------------------------------


async def test_normal_exchange(sim: str) -> None:
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    assert not transport.is_open
    assert not visa_threads()  # nothing is opened or started by the constructor
    async with opened(transport):
        assert [transport.is_open] == [True]  # not narrowed by mypy
        assert await transport.ask("*IDN?") == IDN
        assert await transport.ask("TEMP?") == "25.0"
        await transport.send("TEMP 37.5")
        assert await transport.ask("TEMP?") == "37.5"
        assert await transport.query(b"*IDN?\n") == IDN.encode() + b"\n"
    assert not transport.is_open
    assert not visa_threads()
    assert open_sessions(sim) == 0


async def test_terminations_are_per_transport(sim: str) -> None:
    lan = VisaTransport(
        resource=LAN, backend=sim, timeout_s=0.5, write_termination="\r\n", read_termination="\r\n"
    )
    async with opened(lan):
        assert await lan.ask("*IDN?") == IDN
        with pytest.raises(CommandTimeoutError):
            await lan.receive(timeout_s=0.03)  # the "\r" was part of the terminator, not a line of its own
    # A reply that the instrument ends with END only (no terminator) is returned whole.
    usb = VisaTransport(resource=USB, backend=sim, timeout_s=0.5)
    async with opened(usb):
        assert await usb.ask("*IDN?") == IDN
        assert await usb.ask("TEMP?") == "25.0"


async def test_reply_spread_over_several_visa_reads(sim: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(visa_module, "_CHUNK_SIZE", 6)
    calls = Calls(library(sim), monkeypatch)
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        assert await transport.ask("*IDN?") == IDN
        assert calls.count("read") >= 4  # 21 bytes, at most 6 per read
        assert await transport.ask("TEMP?") == "25.0"


async def test_reply_with_several_lines_and_a_long_terminator(sim: str) -> None:
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        async with transport.exclusive():
            await transport.send("TWO?")
            assert await transport.receive() == "one"
            assert await transport.receive() == "two"
        async with transport.exclusive():
            await transport.send("TWO?")
            # Only the last byte of a terminator is known to VISA; the rest is matched here.
            assert await transport.read_until(b"two\n") == b"one\ntwo\n"
        async with transport.exclusive():
            await transport.send("TWO?")
            assert await transport.read_until(b"") == b"one\ntwo\n"  # one whole VISA message


async def test_binary_block_with_read_exactly(sim: str) -> None:
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        async with transport.exclusive():
            await transport.send("BLOCK?")
            assert await transport.read_exactly(2) == b"#1"
            length = int(await transport.read_exactly(1))
            assert await transport.read_exactly(length) == b"HELLO"
            assert await transport.read_exactly(0) == b""
            assert await transport.read_until() == b"\n"
        with pytest.raises(DriverError):
            await transport.read_exactly(-1)
        assert await transport.ask("*IDN?") == IDN


async def test_backend_that_ignores_the_termination_character(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = library(sim)
    real = lib.set_attribute

    def set_attribute(session: Any, attribute: Any, state: Any) -> Any:
        if attribute == pyvisa.constants.ResourceAttribute.termchar_enabled:
            # Accepted and ignored, as instruments without that USBTMC capability do:
            # every read then returns the whole message.
            return pyvisa.constants.StatusCode.success
        return real(session, attribute, state)

    monkeypatch.setattr(lib, "set_attribute", set_attribute)
    calls = Calls(lib, monkeypatch)
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        async with transport.exclusive():
            await transport.send("TWO?")
            assert await transport.receive() == "one"
            assert await transport.receive() == "two"
        assert calls.count("read") == 1  # both lines came with the one VISA read
        async with transport.exclusive():
            await transport.send("TWO?")
            assert await transport.receive() == "one"
        # The line nobody read is not the answer to the next question.
        assert await transport.ask("*IDN?") == IDN


async def test_concurrent_asks_do_not_interleave(sim: str, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = Calls(library(sim), monkeypatch)
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=1.0)
    async with opened(transport):
        numbers = [n % 5 + 1 for n in range(20)]
        answers = await asyncio.gather(*(transport.ask(f"Q{n}?") for n in numbers))
        assert answers == [f"A{n}" for n in numbers]
    assert not calls.overlapped


async def test_every_visa_call_is_made_on_the_one_worker_thread(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = Calls(library(sim), monkeypatch)
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        assert await transport.ask("*IDN?") == IDN
        with pytest.raises(CommandTimeoutError):
            await transport.ask("HOLD?", timeout_s=0.03)
        cancelled = asyncio.ensure_future(transport.receive(timeout_s=0.1))
        await asyncio.sleep(0.02)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        # Not even now, with a read still in progress, does a second thread enter the library.
        assert await transport.ask("TEMP?") == "25.0"
    threads = {thread for _, thread in calls.log}
    assert threads == {f"labmux-visa:{GPIB}"}
    assert {name for name, _ in calls.log} == {"open", "close", "read", "write", "set_attribute"}
    assert not calls.overlapped


# -- silence, late replies, cancellation -----------------------------------------


async def test_silence_is_a_timeout_with_a_useful_hint(sim: str) -> None:
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.05)
    async with opened(transport):
        started = time.monotonic()
        with pytest.raises(CommandTimeoutError) as info:
            await transport.ask("HOLD?")
        assert time.monotonic() - started < 5  # its 0.05 s with room for a slow machine, not for ever
        assert "no response within 0.05 s" in info.value.message
        assert "powered" in (info.value.hint or "")
        assert info.value.retryable
        assert transport.is_open
        assert await transport.ask("*IDN?", timeout_s=5) == IDN


async def test_late_reply_is_not_the_answer_to_the_next_command(sim: str) -> None:
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        with pytest.raises(CommandTimeoutError):
            await transport.ask("HOLD?", timeout_s=0.05)
        instrument_says_late(sim)  # the answer to the abandoned question arrives after all
        assert await transport.ask("*IDN?") == IDN
        assert await transport.ask("TEMP?") == "25.0"
        with pytest.raises(CommandTimeoutError):
            await transport.receive(timeout_s=0.05)  # and it does not turn up later either


async def test_bytes_returned_after_the_caller_gave_up_are_not_the_next_answer(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        blocked = BlockedReads(library(sim), monkeypatch)
        with pytest.raises(CommandTimeoutError):
            await transport.ask("HOLD?", timeout_s=0.05)
        # asyncio has given up, but the worker thread is still inside the VISA read ...
        assert blocked.entered.is_set()
        instrument_says_late(sim)
        blocked.release.set()  # ... which now returns the late reply.
        assert await transport.ask("*IDN?") == IDN
        assert await transport.ask("TEMP?") == "25.0"


async def test_the_resynchronisation_says_what_it_threw_away(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Above all what the read that the caller gave up on brings: the resynchronisation waits for it.
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        blocked = BlockedReads(library(sim), monkeypatch)
        with pytest.raises(CommandTimeoutError):
            await transport.ask("HOLD?", timeout_s=0.05)
        mark = transport.resync_mark()
        assert blocked.entered.is_set()
        instrument_says_late(sim)
        asking = asyncio.ensure_future(transport.ask("*IDN?"))
        async with asyncio.timeout(10):  # it waits for the abandoned read to come back
            while not transport._resyncing:
                await asyncio.sleep(0.001)
        blocked.release.set()  # the abandoned read returns the late reply, during the resynchronisation
        assert await asking == IDN
        assert transport.dropped_in_resync(mark) == b"late reply\n"


async def test_cancelled_read_loses_no_bytes(sim: str) -> None:
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        reading = asyncio.ensure_future(transport.receive(timeout_s=0.2))
        await asyncio.sleep(0.03)
        reading.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reading
        # The VISA read cannot be recalled: it is still waiting, and it gets these bytes.
        instrument_says_late(sim)
        assert await transport.receive() == "late reply"


async def test_cancelled_ask_leaves_the_transport_usable(sim: str, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = Calls(library(sim), monkeypatch)
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        asking = asyncio.ensure_future(transport.ask("HOLD?", timeout_s=0.15))
        await asyncio.sleep(0.03)
        asking.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asking
        assert await transport.ask("*IDN?") == IDN  # waits for the abandoned read, then works
        assert await transport.ask("TEMP?") == "25.0"
    assert not calls.overlapped


async def test_nothing_is_written_behind_a_blocked_read(sim: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # The second command below finds an exchange cut short (the first one), so it resynchronises
    # first, and how long that may wait for the busy session is resync_timeout_s, not its own
    # time limit.  The share is lowered so that the transport's account of what is wrong comes
    # well before the base class's own limit, on a busy computer too.
    monkeypatch.setattr(visa_module, "_RESYNC_SHARE", 0.5)
    transport = VisaTransport(
        resource=GPIB, backend=sim, timeout_s=0.5, resync_settle_s=0.05, resync_timeout_s=0.4
    )
    async with opened(transport):
        blocked = BlockedReads(library(sim), monkeypatch)
        with pytest.raises(CommandTimeoutError):
            await transport.receive(timeout_s=0.05)
        with pytest.raises(CommandTimeoutError) as info:
            await transport.send("TEMP 50.0", timeout_s=0.05)
        assert "still inside an earlier read" in info.value.message
        assert "cannot be interrupted" in (info.value.hint or "")
        with pytest.raises(CommandTimeoutError) as info:
            await transport.ask("TEMP 60.0", timeout_s=0.05)
        assert "still inside an earlier read" in info.value.message
        blocked.release.set()
        # This command resynchronises too: it waits for the released read, then for one read that
        # finds the instrument silent - two VISA reads of 0.05 s, each handed to the worker thread
        # and back.  The 0.2 s that the settings above leave for that is too little on a slow
        # computer (it ran out on macOS CI), and what is checked here does not need a tight limit.
        transport.resync_timeout_s = 5.0
        # The commands that timed out while the session was busy were never sent afterwards.
        assert await transport.ask("TEMP?") == "25.0"


async def test_a_late_event_loop_still_says_that_the_session_is_busy(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Found on macOS CI: an event loop that wakes up late handles the session's own time limit and
    # the caller's, which comes a moment after it, in the same pass, and the caller's won: the
    # message said that the instrument did not answer.  Here the loop is held up past both.
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        blocked = BlockedReads(library(sim), monkeypatch)
        with pytest.raises(CommandTimeoutError):
            await transport.receive(timeout_s=0.05)
        asyncio.get_running_loop().call_later(0.02, time.sleep, 0.06)
        with pytest.raises(CommandTimeoutError) as info:
            await transport.send("TEMP 50.0", timeout_s=0.05)
        assert "still inside an earlier read" in info.value.message
        assert "cannot be interrupted" in (info.value.hint or "")
        blocked.release.set()
        assert await transport.ask("TEMP?") == "25.0"  # and the command was not sent afterwards


async def test_a_late_event_loop_still_says_why_resynchronising_did_not_finish(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The same race on the way to the next command: the session gets 90 % of resync_timeout_s for
    # resynchronising, so that its account comes first.  An event loop held up past both limits
    # handles them in the same pass, and the base class's then wins: it said that the instrument
    # keeps sending, and failed the connection, when the session was waiting for a VISA read.
    transport = VisaTransport(
        resource=GPIB, backend=sim, timeout_s=0.5, resync_settle_s=0.05, resync_timeout_s=0.4
    )
    async with opened(transport):
        blocked = BlockedReads(library(sim), monkeypatch)
        with pytest.raises(CommandTimeoutError):
            await transport.receive(timeout_s=0.05)
        with pytest.raises(CommandTimeoutError):
            await transport.send("TEMP 50.0", timeout_s=0.05)  # cut short: the next one resynchronises
        asyncio.get_running_loop().call_later(0.3, time.sleep, 0.2)
        with pytest.raises(CommandTimeoutError) as info:
            await transport.send("TEMP 60.0")
        assert info.value.message.startswith("nothing was sent, because the transport could not be resync")
        assert (
            f"resynchronising: the VISA session of {GPIB} is still inside an earlier read"
            in info.value.message
        )
        assert "cannot be interrupted" in (info.value.hint or "")
        blocked.release.set()
        transport.resync_timeout_s = 5.0  # see test_nothing_is_written_behind_a_blocked_read
        assert await transport.ask("TEMP?") == "25.0"  # and nothing was sent afterwards


async def test_a_late_event_loop_still_says_that_a_resynchronising_read_did_not_come_back(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As above, with the session no longer busy but its read for silence held up in the library.
    transport = VisaTransport(
        resource=GPIB, backend=sim, timeout_s=0.5, resync_settle_s=0.05, resync_timeout_s=0.4
    )
    async with opened(transport):
        with pytest.raises(CommandTimeoutError):
            await transport.ask("HOLD?", timeout_s=0.05)  # cut short: the next one resynchronises
        blocked = BlockedReads(library(sim), monkeypatch)
        asyncio.get_running_loop().call_later(0.3, time.sleep, 0.2)
        with pytest.raises(CommandTimeoutError) as info:
            await transport.send("TEMP 60.0")
        assert info.value.message.startswith("nothing was sent, because the transport could not be resync")
        assert (
            f"the read that waits 0.05 s for VISA resource {GPIB} to fall silent has not"
            in info.value.message
        )
        assert "raise resync_timeout_s" in (info.value.hint or "")
        blocked.release.set()
        transport.resync_timeout_s = 5.0  # see test_nothing_is_written_behind_a_blocked_read
        assert await transport.ask("TEMP?") == "25.0"  # and nothing was sent afterwards


async def test_instrument_that_keeps_talking_is_reported(sim: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # A long quiet window: the transport gives up on the talk when the next quiet read could
    # outlast its time, and reports a read that has not come back instead if one takes longer than
    # the quiet window.  Half a second is longer than any read that finds data waiting.
    transport = VisaTransport(
        resource=GPIB, backend=sim, timeout_s=0.15, resync_settle_s=0.5, resync_timeout_s=1.0
    )
    async with opened(transport):
        with pytest.raises(CommandTimeoutError):
            await transport.ask("HOLD?", timeout_s=0.03)
        with monkeypatch.context() as patch:
            talk = Talkative(sim, patch)
            with pytest.raises(CommunicationError) as info:
                await transport.ask("*IDN?")
        assert talk.said > 1
        assert "keeps sending data" in info.value.message
        assert "polled" in (info.value.hint or "")
        assert await transport.ask("*IDN?") == IDN  # quiet again: back in step


# -- failures -----------------------------------------------------------------------


async def test_lost_connection_fails_at_once_and_on_every_later_call(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = library(sim)
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=2.0)
    await transport.open()
    try:
        with monkeypatch.context() as patch:
            calls = Calls(lib, patch)
            lost = pyvisa.errors.VisaIOError(pyvisa.constants.VI_ERROR_CONN_LOST)
            fail_reads(lib, patch, lost)
            started = time.monotonic()
            with pytest.raises(CommunicationError) as info:
                await transport.ask("*IDN?")
            assert time.monotonic() - started < 1.0  # not after the 2 s time limit
            assert not isinstance(info.value, CommandTimeoutError)
            assert "VI_ERROR_CONN_LOST" in info.value.message
            assert "unplugged" in (info.value.hint or "")
            assert info.value.retryable

            writes = calls.count("write")
            started = time.monotonic()
            for attempt in (
                lambda: transport.ask("*IDN?"),
                lambda: transport.send("TEMP 50.0"),
                lambda: transport.receive(),
                lambda: transport.read_exactly(1),
            ):
                with pytest.raises(CommunicationError) as again:
                    await attempt()
                assert "VI_ERROR_CONN_LOST" in again.value.message
                assert "reconnect" in (again.value.hint or "")
            assert time.monotonic() - started < 0.5
            assert calls.count("write") == writes  # the dead session is not used again
            assert transport.is_open  # nothing reconnects by itself
    finally:
        await transport.close()
    # Reconnecting is explicit, and then everything works again.
    async with opened(transport):
        assert await transport.ask("*IDN?") == IDN


async def test_connection_lost_in_an_abandoned_read_is_remembered(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = library(sim)
    release = threading.Event()

    def read(session: Any, count: int) -> Any:
        release.wait(2.0)
        raise pyvisa.errors.VisaIOError(pyvisa.constants.VI_ERROR_CONN_LOST)

    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        monkeypatch.setattr(lib, "read", read)
        calls = Calls(lib, monkeypatch)
        with pytest.raises(CommandTimeoutError):
            await transport.receive(timeout_s=0.05)
        release.set()  # nobody waits for this read any more when it reports the lost connection
        with pytest.raises(CommunicationError) as info:
            await transport.ask("*IDN?")
        assert "VI_ERROR_CONN_LOST" in info.value.message
        with pytest.raises(CommunicationError, match="VI_ERROR_CONN_LOST"):
            await transport.send("TEMP 50.0")
        assert calls.count("read") == 1
        assert calls.count("write") == 0


async def test_session_closed_underneath_the_transport(sim: str) -> None:
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        assert await transport.ask("*IDN?") == IDN
        pyvisa.ResourceManager(sim).close()  # closes every session of this VISA library
        with pytest.raises(CommunicationError) as info:
            await transport.ask("*IDN?")
        assert "closed underneath" in info.value.message
        assert info.value.hint
        with pytest.raises(CommunicationError, match="closed underneath"):
            await transport.send("TEMP 50.0")
    async with opened(transport):
        assert await transport.ask("TEMP?") == "25.0"


async def test_backend_exception_is_translated_and_poisons_the_session(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = library(sim)
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        with monkeypatch.context() as patch:
            # pyvisa-py lets errors of its USB and socket layers through as they are.
            fail_reads(lib, patch, OSError(19, "No such device"), times=1)
            with pytest.raises(CommunicationError) as info:
                await transport.ask("*IDN?")
            assert "No such device" in info.value.message
            assert "unplugged" in (info.value.hint or "")
        with pytest.raises(CommunicationError, match="No such device"):
            await transport.ask("*IDN?")  # although the library would work again
    async with opened(transport):
        assert await transport.ask("*IDN?") == IDN


async def test_ordinary_visa_error_is_reported_without_poisoning_the_session(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = library(sim)
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        with monkeypatch.context() as patch:
            fail_reads(lib, patch, pyvisa.errors.VisaIOError(pyvisa.constants.VI_ERROR_IO), times=1)
            with pytest.raises(CommunicationError) as info:
                await transport.ask("TEMP?")
            assert "VI_ERROR_IO" in info.value.message
            assert info.value.hint
        # The reply to the failed exchange is still pending; it must not answer this question.
        assert await transport.ask("*IDN?") == IDN


async def test_error_while_resynchronising_does_not_block_the_next_exchange(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = library(sim)
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        with pytest.raises(CommandTimeoutError):
            await transport.ask("HOLD?", timeout_s=0.03)
        # Some instruments answer a read they did not expect with an error instead of silence.
        failed = fail_reads(
            lib, monkeypatch, pyvisa.errors.VisaIOError(pyvisa.constants.VI_ERROR_IO), times=1
        )
        assert await transport.ask("*IDN?") == IDN
        assert len(failed) == 1


async def test_close_while_a_read_is_in_progress(sim: str) -> None:
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    await transport.open()
    reading = asyncio.ensure_future(transport.receive(timeout_s=0.15))
    await asyncio.sleep(0.03)
    await transport.close()
    with pytest.raises(CommunicationError) as info:
        await reading
    assert "closed" in info.value.message
    assert info.value.hint
    assert not transport.is_open
    assert not visa_threads()  # close() waited for the VISA read to end
    assert open_sessions(sim) == 0
    with pytest.raises(CommunicationError, match="not open"):
        await transport.ask("*IDN?")


# -- opening and closing ----------------------------------------------------------


async def test_unknown_resource_fails_to_open_and_says_what_is_there(sim: str) -> None:
    transport = VisaTransport(resource="GPIB0::13::INSTR", backend=sim)
    with pytest.raises(CommunicationError) as info:
        await transport.open()
    assert "GPIB0::13::INSTR" in info.value.message
    assert "VI_ERROR_RSRC_NFOUND" in info.value.message
    assert GPIB in (info.value.hint or "")  # the instruments this VISA library does see
    assert not transport.is_open
    assert not visa_threads()
    assert open_sessions(sim) == 0
    with pytest.raises(CommunicationError, match="not open"):
        await transport.ask("*IDN?")
    with pytest.raises(CommunicationError):
        await transport.open()  # and it can be tried again


async def test_malformed_resource_string_is_a_configuration_error(sim: str) -> None:
    transport = VisaTransport(resource="the water bath", backend=sim)
    with pytest.raises(ConfigurationError) as info:
        await transport.open()
    assert "VI_ERROR_INV_RSRC_NAME" in info.value.message
    assert "GPIB0::12::INSTR" in (info.value.hint or "")
    assert not visa_threads()


@pytest.mark.parametrize(
    ("backend", "advice"),
    [
        ("@nonexistent", "PyVISA library specifier"),
        ("/no/such/bench.yaml@sim", "YAML device definition"),
    ],
)
async def test_backend_that_cannot_be_loaded(backend: str, advice: str) -> None:
    transport = VisaTransport(resource=GPIB, backend=backend)  # building it opens nothing
    with pytest.raises(ConfigurationError) as info:
        await transport.open()
    assert "cannot load the VISA backend" in info.value.message
    assert advice in (info.value.hint or "")
    assert len(info.value.message) < 600
    assert not transport.is_open
    assert not visa_threads()


def test_missing_pyvisa_names_the_extra_to_install(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "pyvisa", None)
    with pytest.raises(ConfigurationError) as info:
        VisaTransport(resource=GPIB)
    assert "pip install 'labmux[visa]'" in (info.value.hint or "")


async def test_open_that_hangs_is_given_up(sim: str, monkeypatch: pytest.MonkeyPatch) -> None:
    lib = library(sim)
    real_open = lib.open
    entered, release = threading.Event(), threading.Event()

    def slow_open(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        release.wait(5.0)  # hangs until the test lets it go
        return real_open(*args, **kwargs)

    monkeypatch.setattr(lib, "open", slow_open)
    transport = VisaTransport(resource=GPIB, backend=sim, open_timeout_s=0.04)
    started = time.monotonic()
    try:
        with pytest.raises(CommunicationError) as info:
            await transport.open()
        # Given up at its limit (0.08 s), while the VISA library still hung: not released, and in
        # well under a second - not 2 s later, and not after the library's own 5 s.
        assert not release.is_set() and time.monotonic() - started < 1.0
    finally:
        release.set()
    assert entered.is_set()
    assert "did not answer within 0.08 s" in info.value.message
    assert info.value.hint
    assert not transport.is_open
    # The session that the VISA library opens after all is closed again, and the thread ends.
    assert wait_until(lambda: not visa_threads())
    assert open_sessions(sim) == 0


async def test_open_and_close_are_reference_counted(sim: str, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = Calls(library(sim), monkeypatch)
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    await transport.open()
    await transport.open()
    assert calls.count("open") == 1
    assert len(visa_threads()) == 1
    await transport.close()
    assert [transport.is_open] == [True]
    assert await transport.ask("*IDN?") == IDN
    await transport.close()
    assert not transport.is_open
    assert calls.count("close") == 1
    assert not visa_threads()
    await transport.close()  # an extra close is harmless
    with pytest.raises(CommunicationError, match="not open"):
        await transport.ask("*IDN?")
    async with opened(transport):  # and it can be opened again
        assert await transport.ask("*IDN?") == IDN
    assert calls.count("open") == 2


def test_worker_ends_when_the_event_loop_is_gone(sim: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(visa_module, "_IDLE_POLL_S", 0.01)
    transport = VisaTransport(resource=GPIB, backend=sim)
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(transport.open())
        assert loop.run_until_complete(transport.ask("*IDN?")) == IDN
        assert len(visa_threads()) == 1
    finally:
        loop.close()  # the program forgot to close the transport
    assert wait_until(lambda: not visa_threads())
    assert open_sessions(sim) == 0


# -- configuration ------------------------------------------------------------------


def test_from_config_and_describe(sim: str) -> None:
    transport = VisaTransport.from_config(
        {
            "resource": f" {LAN} ",
            "backend": sim,
            "timeout_s": 3,
            "read_termination": "\r\n",
            "resync_settle_s": 0.5,
            "resync_timeout_s": 4,
        }
    )
    assert transport.kind == "stream"
    assert not transport.simulated
    assert transport.describe() == {
        "type": "visa",
        "resource": LAN,
        "backend": sim,
        "timeout_s": 3.0,
        "open_timeout_s": 5.0,
        "write_termination": "\n",
        "read_termination": "\r\n",
        "encoding": "ascii",
        "resync_settle_s": 0.5,
        "resync_timeout_s": 4.0,
    }
    plain = VisaTransport(resource=GPIB)
    assert plain.describe()["backend"] is None
    # Left out, the two resynchronisation settings are the ones every stream transport has.
    assert (plain.resync_settle_s, plain.resync_timeout_s) == (0.2, 2.0)
    assert (plain.describe()["resync_settle_s"], plain.describe()["resync_timeout_s"]) == (0.2, 2.0)


@pytest.mark.parametrize(
    ("settings", "complaint"),
    [
        ({}, "resource"),
        ({"resource": ""}, "resource"),
        ({"resource": 12}, "resource"),
        ({"resource": "GPIB0\x00"}, "resource"),
        ({"resource": GPIB, "port": 5025}, "unknown setting"),
        ({"resource": GPIB, "timeout_s": 0}, "timeout_s"),
        ({"resource": GPIB, "timeout_s": "fast"}, "timeout_s"),
        ({"resource": GPIB, "timeout_s": True}, "timeout_s"),
        ({"resource": GPIB, "timeout_s": float("inf")}, "timeout_s"),
        ({"resource": GPIB, "timeout_s": "0"}, "timeout_s"),
        ({"resource": GPIB, "timeout_s": "nan"}, "timeout_s"),
        ({"resource": GPIB, "timeout_s": "2 s"}, "timeout_s"),
        ({"resource": GPIB, "timeout_s": 10**400}, "timeout_s"),
        ({"resource": GPIB, "timeout_s": 10**5000}, "timeout_s"),
        ({"resource": GPIB, "timeout_s": "9" * 70_000 + "x"}, "timeout_s"),
        ({"resource": GPIB, "open_timeout_s": "soon"}, "open_timeout_s"),
        ({"resource": GPIB, "open_timeout_s": -1}, "open_timeout_s"),
        ({"resource": GPIB, "resync_settle_s": 0}, "resync_settle_s"),
        ({"resource": GPIB, "resync_settle_s": "briefly"}, "resync_settle_s"),
        ({"resource": GPIB, "resync_settle_s": float("nan")}, "resync_settle_s"),
        ({"resource": GPIB, "resync_settle_s": [0.2]}, "resync_settle_s"),
        ({"resource": GPIB, "resync_timeout_s": -1}, "resync_timeout_s"),
        ({"resource": GPIB, "resync_timeout_s": True}, "resync_timeout_s"),
        ({"resource": GPIB, "resync_timeout_s": float("inf")}, "resync_timeout_s"),
        ({"resource": GPIB, "resync_timeout_s": 10**400}, "resync_timeout_s"),
        # The silence has to fit into the time allowed for finding it: the base class's rule.
        ({"resource": GPIB, "resync_settle_s": 3}, "resync_timeout_s (2 s) must be longer"),
        ({"resource": GPIB, "resync_timeout_s": 0.1}, "must be longer than resync_settle_s (0.2 s)"),
        ({"resource": GPIB, "resync_settle_s": 1, "resync_timeout_s": 1}, "must be longer"),
        ({"resource": GPIB, "backend": 5}, "backend"),
        ({"resource": GPIB, "backend": " "}, "backend"),
        ({"resource": GPIB, "read_termination": ""}, "read_termination"),
        ({"resource": GPIB, "write_termination": None}, "write_termination"),
        ({"resource": GPIB, "encoding": "klingon"}, "encoding"),
        ({"resource": GPIB, "encoding": "base64"}, "encoding"),
        ({"resource": GPIB, "encoding": "rot13"}, "encoding"),
        ({"resource": GPIB, "encoding": 8}, "encoding"),
        ({"resource": GPIB, "encoding": "x" * 70_000}, "encoding"),
        ({"resource": GPIB, "encoding": "utf-16"}, "encoding"),
        ({"resource": GPIB, "encoding": "utf-8-sig"}, "encoding"),
        ({"resource": GPIB, "encoding": "cp037"}, "encoding"),
        ({"resource": GPIB, "read_termination": "\\x03"}, "read_termination"),
        ({"resource": GPIB, "write_termination": "\\t"}, "write_termination"),
        ({"resource": GPIB, "read_termination": "\\r\\n"}, "read_termination"),
        ({"resource": GPIB, "write_termination": "\\n"}, "write_termination"),
        ({"resource": GPIB, "read_termination": "\\n" + "x" * 70_000}, "read_termination"),
        ({"resource": GPIB, "read_termination": chr(0x2028)}, "terminations"),
    ],
)
def test_from_config_rejects_bad_settings(settings: dict[str, Any], complaint: str) -> None:
    with pytest.raises(ConfigurationError) as info:
        VisaTransport.from_config(settings)
    assert complaint in info.value.message
    assert info.value.hint
    assert len(info.value.message) < 600  # however long the refused value is
    assert not visa_threads()


def test_time_limits_may_be_written_as_text_as_for_the_other_transports(sim: str) -> None:
    # ${NAME} substitution in a lab configuration delivers text, and so does YAML for 5e-1.
    section = yaml.safe_load(f"resource: {GPIB}\nbackend: '{sim}'\ntimeout_s: '2'\nopen_timeout_s: 5e-1\n")
    assert (section["timeout_s"], section["open_timeout_s"]) == ("2", "5e-1")
    transport = VisaTransport.from_config(section)
    assert (transport.timeout_s, transport.open_timeout_s) == (2.0, 0.5)
    assert isinstance(transport.timeout_s, float) and isinstance(transport.open_timeout_s, float)
    assert transport.describe()["timeout_s"] == 2.0
    section = yaml.safe_load(f"resource: {GPIB}\nresync_settle_s: '0.1'\nresync_timeout_s: 1e+0\n")
    assert (section["resync_settle_s"], section["resync_timeout_s"]) == ("0.1", "1e+0")
    transport = VisaTransport.from_config(section)
    assert (transport.resync_settle_s, transport.resync_timeout_s) == (0.1, 1.0)
    assert isinstance(transport.resync_settle_s, float) and isinstance(transport.resync_timeout_s, float)


def test_terminations_that_yaml_did_not_unescape_are_refused() -> None:
    # In YAML, "\r\n" in double quotes is CR LF; in single quotes, or bare, it is four characters
    # that no instrument sends, so that every reply would run into its time limit.
    for spelling in ("'\\r\\n'", "\\r\\n", "'\\x03'", "\\t"):
        section = yaml.safe_load(f"resource: {GPIB}\nread_termination: {spelling}\n")
        assert section["read_termination"].startswith("\\")
        with pytest.raises(ConfigurationError) as info:
            VisaTransport.from_config(section)
        assert "read_termination" in info.value.message
        assert "double quotes" in (info.value.hint or "")
    section = yaml.safe_load(f'resource: {GPIB}\nread_termination: "\\r\\n"\nwrite_termination: "\\x03"\n')
    transport = VisaTransport.from_config(section)
    assert (transport.read_termination, transport.write_termination) == ("\r\n", "\x03")


def test_text_encodings_that_keep_ascii_as_it_is_are_accepted() -> None:
    for codec in ("ascii", "latin-1", "utf-8", "cp1252", "shift_jis"):
        assert VisaTransport(resource=GPIB, encoding=codec).encoding == codec


# -- resynchronising: the base class says when, this transport how -------------------------------
#
# After an exchange that was cut short, StreamTransport resynchronises before the next write of
# any kind.  For VISA that is one read that has to find the instrument silent for resync_settle_s.


async def test_the_read_that_looks_for_a_late_reply_is_given_resync_settle_s(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = library(sim)
    limits: list[int] = []
    real = lib.set_attribute

    def set_attribute(session: Any, attribute: Any, state: Any) -> Any:
        if attribute == pyvisa.constants.ResourceAttribute.timeout_value:
            limits.append(int(state))
        return real(session, attribute, state)

    monkeypatch.setattr(lib, "set_attribute", set_attribute)
    transport = VisaTransport(
        resource=GPIB, backend=sim, timeout_s=0.5, resync_settle_s=0.07, resync_timeout_s=1
    )
    async with opened(transport):
        assert await transport.ask("*IDN?") == IDN
        with pytest.raises(CommandTimeoutError):
            await transport.ask("HOLD?", timeout_s=0.03)
        await asyncio.sleep(0.06)  # the read that was given up on has ended
        del limits[:]
        calls = Calls(lib, monkeypatch)
        assert await transport.ask("*IDN?") == IDN
        assert limits[0] == 70  # milliseconds: the VISA time limit of the read that finds silence
        # One read for the silence and one for the answer: the instrument is read idle once, not
        # once by the base class and again by the transport.
        assert (calls.count("write"), calls.count("read")) == (1, 2)
        calls.log.clear()
        assert await transport.ask("TEMP?") == "25.0"
        assert (calls.count("write"), calls.count("read")) == (1, 1)  # in step: no extra read


async def test_every_exchange_that_is_cut_short_is_resynchronised_not_only_the_first(sim: str) -> None:
    transport = VisaTransport(
        resource=GPIB, backend=sim, timeout_s=0.5, resync_settle_s=0.05, resync_timeout_s=1
    )
    async with opened(transport):
        for question, answer in (("*IDN?", IDN), ("TEMP?", "25.0"), ("*IDN?", IDN)):
            with pytest.raises(CommandTimeoutError):
                await transport.ask("HOLD?", timeout_s=0.05)
            instrument_says_late(sim)
            # Silence found once says nothing about what an instrument does after the next question.
            assert await transport.ask(question) == answer


async def test_a_plain_write_after_an_exchange_that_was_cut_short_resynchronises_too(sim: str) -> None:
    transport = VisaTransport(
        resource=GPIB, backend=sim, timeout_s=0.5, resync_settle_s=0.05, resync_timeout_s=1
    )
    async with opened(transport):
        with pytest.raises(CommandTimeoutError):
            await transport.ask("HOLD?", timeout_s=0.05)
        instrument_says_late(sim)
        async with transport.exclusive():
            await transport.send("TEMP?")
            # Not "late reply": that was thrown away before the question went out.
            assert await transport.receive() == "25.0"
        with pytest.raises(CommandTimeoutError):
            await transport.receive(timeout_s=0.05)


async def test_a_late_reply_can_still_be_read_by_a_driver_that_waits_for_it(sim: str) -> None:
    transport = VisaTransport(
        resource=GPIB, backend=sim, timeout_s=0.5, resync_settle_s=0.05, resync_timeout_s=1
    )
    async with opened(transport):
        with pytest.raises(CommandTimeoutError):
            await transport.ask("HOLD?", timeout_s=0.05)
        instrument_says_late(sim)
        # Only writes wait for the resynchronisation; a read gets what there is.
        assert await transport.receive() == "late reply"
        assert await transport.ask("*IDN?") == IDN


async def test_a_command_is_not_sent_while_the_instrument_keeps_talking(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The quiet window is long for the reason given in test_instrument_that_keeps_talking_is_reported.
    transport = VisaTransport(
        resource=GPIB, backend=sim, timeout_s=0.15, resync_settle_s=0.5, resync_timeout_s=1.0
    )
    async with opened(transport):
        with pytest.raises(CommandTimeoutError):
            await transport.ask("HOLD?", timeout_s=0.03)
        with monkeypatch.context() as patch:
            talk = Talkative(sim, patch)
            with pytest.raises(CommunicationError) as info:
                await transport.send("TEMP 50.0")  # not a question, but a command all the same
        assert talk.said > 1
        assert not isinstance(info.value, CommandTimeoutError)  # this takes the device out of service
        assert "nothing was sent" in info.value.message
        assert "keeps sending data" in info.value.message
        assert "polled" in (info.value.hint or "")
        assert await transport.ask("TEMP?") == "25.0"  # and indeed it was not


async def test_a_command_is_sent_once_the_instrument_has_fallen_silent(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The counterpart of the test above, with the same instrument: it talks to the first five
    # reads of the resynchronisation and then stops.  The command goes out after a read that found
    # the instrument silent, and only then.
    transport = VisaTransport(
        resource=GPIB, backend=sim, timeout_s=0.15, resync_settle_s=0.1, resync_timeout_s=5.0
    )
    async with opened(transport):
        with pytest.raises(CommandTimeoutError):
            await transport.ask("HOLD?", timeout_s=0.03)
        with monkeypatch.context() as patch:
            talk = Talkative(sim, patch, times=5)
            await transport.send("TEMP 50.0")
        assert talk.said == 5
        # The talk was listened to, then a read found silence, and then the command went out.
        assert talk.log.count("talk") == 5
        assert talk.log[-2:] == ["read", b"TEMP 50.0\n"]
        assert talk.at[-1] - talk.at[-2] >= 0.1  # the read that found silence listened for resync_settle_s
        assert await transport.ask("TEMP?") == "50.0"


async def test_a_dead_session_is_reported_and_the_transport_stays_out_of_step(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = library(sim)
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        with monkeypatch.context() as patch:
            fail_reads(lib, patch, pyvisa.errors.VisaIOError(pyvisa.constants.VI_ERROR_CONN_LOST))
            with pytest.raises(CommunicationError, match="VI_ERROR_CONN_LOST"):
                await transport.ask("*IDN?")  # the instrument got the question; nobody read its answer
            calls = Calls(lib, patch)
            # What labmux sends next is usually a stop command.  It cannot be sent either, and
            # trying must not make the transport forget that an answer is still under way.
            with pytest.raises(CommunicationError, match="VI_ERROR_CONN_LOST") as info:
                await transport.send("TEMP 50.0")
            assert "nothing was sent" in info.value.message
            assert "reconnect" in (info.value.hint or "")
            assert not isinstance(info.value, CommandTimeoutError)
            assert calls.count("read", "write") == 0
    async with opened(transport):
        assert await transport.ask("TEMP?") == "25.0"
        assert await transport.ask("*IDN?") == IDN


async def test_what_a_read_that_was_given_up_on_brings_is_not_the_answer_to_the_next_question(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        blocked = BlockedReads(library(sim), monkeypatch)
        # A driver listens for what the instrument may say by itself, and gives up.  No exchange
        # was cut short by that, so nothing is resynchronised - but the VISA read is still going.
        with pytest.raises(CommandTimeoutError):
            await transport.receive(timeout_s=0.05)
        assert blocked.entered.is_set()
        instrument_says_late(sim)  # this is what that read is going to return
        asking = asyncio.ensure_future(transport.ask("*IDN?"))
        await asyncio.sleep(0.02)  # the question waits for the session
        assert not asking.done()
        blocked.release.set()
        assert await asking == IDN
        assert await transport.ask("TEMP?") == "25.0"


async def test_what_the_instrument_says_while_a_command_waits_in_vain_is_not_lost(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = VisaTransport(
        resource=GPIB, backend=sim, timeout_s=0.5, resync_settle_s=0.05, resync_timeout_s=1
    )
    async with opened(transport):
        blocked = BlockedReads(library(sim), monkeypatch)
        with pytest.raises(CommandTimeoutError):
            await transport.receive(timeout_s=0.05)  # listening, as above
        with pytest.raises(CommandTimeoutError) as info:
            await transport.ask("TEMP 60.0", timeout_s=0.05)
        assert "still inside an earlier read" in info.value.message
        instrument_says_late(sim)
        blocked.release.set()
        await asyncio.sleep(0.05)  # the read that was given up on has come back with it by now
        # The question wanted old input dropped, but it never got as far as being sent: what the
        # instrument says now belongs to whoever reads next.
        assert await transport.receive() == "late reply"
        assert await transport.ask("TEMP?") == "25.0"  # "TEMP 60.0" was never sent


async def test_a_question_that_could_not_be_written_takes_nothing_from_whoever_reads_next(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        blocked = BlockedReads(library(sim), monkeypatch)
        with pytest.raises(CommandTimeoutError):
            await transport.receive(timeout_s=0.05)  # listening, as above
        # ASCII has no degree sign: this never gets as far as the VISA library.  (The exception is
        # the base class's business; here it only matters that nothing was sent.)
        with pytest.raises((UnicodeError, LabmuxError)):
            await transport.ask("TEMP 21 \u00b0C")
        instrument_says_late(sim)
        reading = asyncio.ensure_future(transport.receive())
        await asyncio.sleep(0.02)  # the reader waits for the read that is still going
        blocked.release.set()
        assert await reading == "late reply"


async def test_a_resynchronising_read_that_overstays_does_not_hold_the_next_exchange(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The transport gives up half-way through resync_timeout_s here, so that it is its own account
    # that is seen, well before the base class's limit, on a busy computer too.
    monkeypatch.setattr(visa_module, "_RESYNC_SHARE", 0.5)
    lib = library(sim)
    transport = VisaTransport(
        resource=GPIB, backend=sim, timeout_s=0.2, resync_settle_s=0.05, resync_timeout_s=0.4
    )
    async with opened(transport):
        with pytest.raises(CommandTimeoutError):
            await transport.ask("HOLD?", timeout_s=0.03)
        # From here on a VISA read returns when the test lets it, not when its time limit expires.
        blocked = BlockedReads(lib, monkeypatch)
        started = time.monotonic()
        with pytest.raises(CommandTimeoutError) as info:
            await transport.ask("*IDN?")
        # The VISA read would have held it for 2 s, and so would the default resync_timeout_s.
        assert time.monotonic() - started < 0.6
        assert blocked.entered.is_set()
        assert "nothing was sent" in info.value.message
        assert "waits 0.05 s" in info.value.message and "has not come back yet" in info.value.message
        assert "cannot be interrupted" in (info.value.hint or "")
        assert "Retry" in (info.value.hint or "")
        blocked.release.set()  # the read returns at last: nothing had arrived
        calls = Calls(lib, monkeypatch)
        assert await transport.ask("*IDN?") == IDN
        # The silence that was found late counts: the instrument is not made to wait once more.
        assert (calls.count("write"), calls.count("read")) == (1, 1)


# -- what a driver must not be able to do -------------------------------------------------------


async def test_arguments_of_the_wrong_type_are_driver_errors_and_do_not_harm_the_session(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = Calls(library(sim), monkeypatch)
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        driver: Any = transport  # what a driver passes is not checked by anybody else
        mistakes: list[Callable[[], Awaitable[Any]]] = [
            lambda: driver.write("TEMP 50.0\n"),
            lambda: driver.write(None),
            lambda: driver.read_until("\n"),
            lambda: driver.read_exactly("5"),
            lambda: driver.read_exactly(2.0),
            lambda: driver.read_exactly(True),
            lambda: driver.read_exactly(-(10**5000)),
            lambda: driver.read_exactly("9" * 70_000),
            lambda: driver.ask("*IDN?", timeout_s=float("nan")),
            lambda: driver.receive(timeout_s=float("nan")),
            lambda: driver.read_exactly(1, timeout_s=float("nan")),
        ]
        for number, mistake in enumerate(mistakes):
            with pytest.raises(DriverError) as info:
                await mistake()
            assert info.value.hint, number
            assert len(info.value.message) < 300, number
        assert calls.count("read", "write") == 0  # none of it reached the VISA library,
        assert await transport.ask("TEMP?") == "25.0"  # and the session is as good as before
        await driver.write(bytearray(b"TEMP 30.0\n"))  # bytes in any form are fine
        assert await transport.ask("TEMP?") == "30.0"


async def test_a_write_of_nothing_sends_nothing_but_reports_a_dead_session(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = library(sim)
    calls = Calls(lib, monkeypatch)
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        await transport.write(b"")
        assert calls.count("write") == 0  # VISA would make an empty message of it, END and all
        assert await transport.ask("*IDN?") == IDN
        fail_reads(lib, monkeypatch, pyvisa.errors.VisaIOError(pyvisa.constants.VI_ERROR_CONN_LOST))
        with pytest.raises(CommunicationError, match="VI_ERROR_CONN_LOST"):
            await transport.receive()
        # Nothing was asked when that read failed, so no exchange was cut short and nothing is
        # resynchronised: it is the write itself that has to notice the dead session.
        with pytest.raises(CommunicationError, match="^write: .*VI_ERROR_CONN_LOST") as info:
            await transport.write(b"")  # "on every later call" has no exception
        assert "reconnect" in (info.value.hint or "")
        assert calls.count("write") == 1


# -- reconnecting -------------------------------------------------------------------------------
#
# Closing a VISA session does not empty the instrument's output queue, and reconnecting is the
# usual answer to a timeout or a failure.  The simulated instrument keeps its output across
# sessions, as an instrument on the GPIB does.


async def test_a_late_reply_is_not_the_answer_to_the_first_command_after_a_reconnect(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        with pytest.raises(CommandTimeoutError):
            await transport.ask("HOLD?", timeout_s=0.05)
    instrument_says_late(sim)  # the answer arrives after all, and waits in the instrument
    async with opened(transport):
        assert await transport.ask("*IDN?") == IDN
        assert await transport.ask("TEMP?") == "25.0"
    # That session ended in step with the instrument, so the next one starts without the extra
    # read, which an IEEE 488.2 instrument would enter in its error queue.
    calls = Calls(library(sim), monkeypatch)
    async with opened(transport):
        assert await transport.ask("*IDN?") == IDN
    assert calls.count("read") == 1


async def test_the_reply_to_an_exchange_that_failed_is_not_the_first_answer_after_a_reconnect(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = library(sim)
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    async with opened(transport):
        with monkeypatch.context() as patch:
            fail_reads(lib, patch, pyvisa.errors.VisaIOError(pyvisa.constants.VI_ERROR_CONN_LOST))
            with pytest.raises(CommunicationError, match="VI_ERROR_CONN_LOST"):
                await transport.ask("*IDN?")  # the instrument got the question; nobody read its answer
    async with opened(transport):
        # A different question than before the reconnect, or the old answer would pass for the new one.
        assert await transport.ask("TEMP?") == "25.0"
        assert await transport.ask("*IDN?") == IDN


async def test_the_reply_to_an_exchange_that_close_cut_off_is_not_the_first_answer_after_reopening(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocked = BlockedReads(library(sim), monkeypatch)
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)
    await transport.open()
    asking = asyncio.ensure_future(transport.ask("HOLD?", timeout_s=0.2))
    while not blocked.entered.is_set():
        await asyncio.sleep(0.001)
    blocked.release.set()  # the worker goes on into the VISA read, which waits for the instrument
    await transport.close()  # the device is disconnected under the exchange
    with pytest.raises(CommunicationError):
        await asking
    instrument_says_late(sim)
    async with opened(transport):
        assert await transport.ask("*IDN?") == IDN
        assert await transport.ask("TEMP?") == "25.0"


# -- event loops ----------------------------------------------------------------------------


def test_a_transport_left_open_when_its_event_loop_ended_says_so_and_can_be_reopened(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(visa_module, "_IDLE_POLL_S", 0.01)
    calls = Calls(library(sim), monkeypatch)
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=2.0)
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(transport.open())
        assert loop.run_until_complete(transport.ask("*IDN?")) == IDN
    finally:
        loop.close()  # the program forgot to close the transport
    writes = calls.count("write")

    async def later() -> None:
        started = time.monotonic()
        attempts: list[Callable[[], Awaitable[Any]]] = [
            lambda: transport.ask("TEMP?"),
            lambda: transport.send("TEMP 50.0"),
            lambda: transport.receive(),
            lambda: transport.read_exactly(1),
        ]
        for attempt in attempts:
            with pytest.raises(CommunicationError) as info:
                await attempt()
            assert not isinstance(info.value, CommandTimeoutError)
            assert "was opened in another event loop" in info.value.message
            assert "asyncio.run" in (info.value.hint or "")
        assert time.monotonic() - started < 1.0  # at once, not when the 2 s time limit expires
        assert calls.count("write") == writes
        await transport.close()
        assert not transport.is_open
        async with opened(transport):
            assert await transport.ask("TEMP?") == "25.0"

    asyncio.run(later())


def test_close_works_although_a_task_of_an_ended_event_loop_still_waits_for_a_read(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocked = BlockedReads(library(sim), monkeypatch)

    def scenario() -> None:
        transport = VisaTransport(resource=GPIB, backend=sim)
        waiting: list[asyncio.Future[str]] = []

        async def start_reading() -> None:
            await transport.open()
            waiting.append(asyncio.ensure_future(transport.receive(timeout_s=0.05)))
            while not blocked.entered.is_set():
                await asyncio.sleep(0.001)

        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(start_reading())
        finally:
            loop.close()  # with a task still waiting for the VISA read: nothing can wake it any more
        blocked.release.set()
        assert wait_until(lambda: not visa_threads())  # the worker saw that its event loop is gone

        async def later() -> None:
            await transport.close()  # must not fail over the task that cannot be told
            assert not transport.is_open

        asyncio.run(later())
        assert not waiting[0].done()

    scenario()
    # Python complains about the abandoned task in its log; let it do so here and not in a later test.
    gc.collect()


def test_a_transport_can_be_used_in_one_event_loop_after_another(sim: str) -> None:
    transport = VisaTransport(resource=GPIB, backend=sim, timeout_s=0.5)

    async def session() -> list[str]:
        await transport.open()
        try:
            return list(await asyncio.gather(*(transport.ask(f"Q{n}?") for n in (1, 2, 3))))
        finally:
            await transport.close()

    assert asyncio.run(session()) == ["A1", "A2", "A3"]
    assert asyncio.run(session()) == ["A1", "A2", "A3"]


# -- opening, once more ---------------------------------------------------------------------------


async def test_open_that_is_cancelled_leaves_nothing_behind(
    sim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = library(sim)
    real_open = lib.open
    entered, release = threading.Event(), threading.Event()

    def slow_open(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        release.wait(2.0)
        return real_open(*args, **kwargs)

    transport = VisaTransport(resource=GPIB, backend=sim)
    with monkeypatch.context() as patch:
        patch.setattr(lib, "open", slow_open)
        opening = asyncio.ensure_future(transport.open())
        while not entered.is_set():
            await asyncio.sleep(0.001)
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await opening  # at once: it does not wait for the VISA library
        assert not transport.is_open and not release.is_set()
        release.set()
    # The session that the VISA library opens after all is closed again, and the thread ends.
    assert wait_until(lambda: not visa_threads())
    assert open_sessions(sim) == 0
    async with opened(transport):
        assert await transport.ask("*IDN?") == IDN
