"""Hardening, work package 3: persistence and the wire.

Regression tests for three findings of the safety review, modelled on the
reviewer's reproducers:

* a reply that arrives after its request was given up - by a timeout or a
  cancellation - was taken for the answer to the next request, including the
  ``stop()`` that follows a command deadline (``StreamTransport``);
* the emergency-stop latch, the device locks and the audit chain lived in one
  process and trusted the state file: a second process on the same lab
  directory, a damaged ``estop.json`` or a deleted one undid them;
* one failed write, or one string that cannot be encoded, broke the audit
  chain for good.

``SlowLine`` is the reviewer's delayed-reply fake: the far end answers every
line some time after it was written, whether or not anyone still waits.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import subprocess
import sys
import textwrap
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from conftest import make_lab
from labmux import CallContext, Device, Lab, Maturity, Risk, SafetyPolicy, command, prop
from labmux.audit import AuditLog, verify_audit_file
from labmux.errors import (
    AuditError,
    CommandTimeoutError,
    CommunicationError,
    ConfigurationError,
    DeviceNotConnectedError,
    EmergencyStopActiveError,
    LabmuxError,
)
from labmux.model import DeviceState
from labmux.safety.estop import EmergencyStop
from labmux.tools import Toolset
from labmux.transports import EmulatedTransport, ScriptedEmulator
from labmux.transports.base import DROPPED_KEPT_MAX, StreamTransport
from toys import ToyScale

pytestmark = pytest.mark.anyio

# ---------------------------------------------------------------------------
# Decision 11: resynchronisation in StreamTransport


class SlowLine(StreamTransport):
    """A line whose far end answers ``delay`` seconds after each command, wanted or not.

    ``replies`` maps a command to its reply: one line, or several that follow
    each other ``gap`` seconds apart.  ``chatter`` makes the far end talk
    whenever it is listened to, from the first write on: a read that finds
    nothing to return gets a byte of noise at once (once the event loop has
    turned), ``chatter`` times in all - ``math.inf`` for a line that never
    falls silent.  The noise is driven by the transport's own reads, not by a
    clock, so the line is talking whenever the transport listens, however
    slowly the computer runs.  And it talks on while the computer is busy
    elsewhere: a read that comes a millisecond or more after the last byte of
    noise finds the next one waiting already.
    """

    def __init__(
        self,
        replies: Mapping[str, str | list[str]],
        *,
        delay: float = 0.05,
        gap: float = 0.0,
        chatter: float = 0,
        **settings: Any,
    ) -> None:
        # A generous time limit: an exchange that is to succeed must not run out of time on a
        # slow machine (one that is to run out of time is given a short limit of its own).
        settings = {"timeout_s": 5.0, "resync_settle_s": 0.04, "resync_timeout_s": 0.4, **settings}
        super().__init__(**settings)
        self.replies = replies
        self.delay = delay
        self.gap = gap
        self.chatter = chatter
        #: Bytes of noise sent so far, and when the last of them arrived.
        self.chattered = 0
        self.last_noise = 0.0
        #: Every line written, with the time it was written at.
        self.sent: list[tuple[str, float]] = []
        #: When bytes last arrived from the far end.
        self.last_arrival = 0.0
        #: Seconds the next write hangs before it is taken.
        self.write_hangs = 0.0
        self._buffer = bytearray()
        self._arrived = asyncio.Event()
        self._timers: list[asyncio.TimerHandle] = []

    @property
    def lines(self) -> list[str]:
        return [line for line, _ in self.sent]

    async def _open(self) -> None:
        return

    async def _close(self) -> None:
        for timer in self._timers:
            timer.cancel()
        self._timers.clear()

    def _deliver(self, data: bytes) -> None:
        self._buffer += data
        self.last_arrival = asyncio.get_running_loop().time()
        self._arrived.set()

    async def _more(self) -> None:
        """Wait until more bytes have arrived - at once, while the far end is talking."""
        if self.sent and self.chattered < self.chatter:
            # A real line does not answer without the event loop turning, and a read that never
            # waited would keep the time limits around it from ever expiring.  But real time goes
            # on while the event loop does not turn (the process lost its core just as a time
            # limit was set, and the limit is due before the read could wait), and a line that
            # never falls silent has said something meanwhile.
            if asyncio.get_running_loop().time() - self.last_noise < 0.001:
                await asyncio.sleep(0)
            self.chattered += 1
            self._deliver(b"~")
            self.last_noise = self.last_arrival
            return
        self._arrived.clear()
        await self._arrived.wait()

    async def _write(self, data: bytes) -> None:
        loop = asyncio.get_running_loop()
        hang, self.write_hangs = self.write_hangs, 0.0
        if hang:
            await asyncio.sleep(hang)
        line = data.decode().strip()
        self.sent.append((line, loop.time()))
        reply = self.replies.get(line)
        parts = [reply] if isinstance(reply, str) else list(reply or [])
        for index, part in enumerate(parts):
            data = (part + "\n").encode()
            self._timers.append(loop.call_later(self.delay + index * self.gap, self._deliver, data))

    async def _read_until(self, terminator: bytes) -> bytes:
        while terminator not in self._buffer:
            await self._more()
        end = self._buffer.index(terminator) + len(terminator)
        data = bytes(self._buffer[:end])
        del self._buffer[:end]
        return data

    async def _read_exactly(self, count: int) -> bytes:
        while len(self._buffer) < count:
            await self._more()
        data = bytes(self._buffer[:count])
        del self._buffer[:count]
        return data

    async def _discard_input(self) -> None:
        self._buffer.clear()


INSTRUMENT = {"TEMP?": "95.0", "LID_OPEN?": "0", "STOP": "OK", "SPIN 3000": "ERR 12 lid open"}


async def test_a_late_reply_is_not_taken_for_the_answer_to_the_next_request() -> None:
    line = SlowLine(INSTRUMENT, delay=0.05)
    await line.open()
    with pytest.raises(CommandTimeoutError):
        await line.ask("TEMP?", timeout_s=0.02)
    # Before the fix: '95.0' (the temperature) and then '0' (the lid) in answer to STOP.
    assert await line.ask("LID_OPEN?") == "0"
    assert await line.ask("STOP") == "OK"


async def test_the_exchange_after_a_cancelled_one_gets_its_own_reply() -> None:
    line = SlowLine(INSTRUMENT, delay=0.05)
    await line.open()
    spin = asyncio.ensure_future(line.ask("SPIN 3000"))
    await asyncio.sleep(0.01)
    spin.cancel()  # what cancelling a job or an emergency stop does to the command in progress
    await asyncio.gather(spin, return_exceptions=True)
    assert await line.ask("STOP") == "OK"  # before the fix: 'ERR 12 lid open'


async def test_resynchronising_waits_until_the_line_has_been_silent() -> None:
    # The reply to the abandoned request comes in three lines, 0.03 s apart: each of them
    # arrives within the settle time of the one before, so none may end the wait.
    line = SlowLine({"LIST?": ["a", "b", "c"], "NEXT?": "next"}, delay=0.03, gap=0.03, resync_settle_s=0.05)
    await line.open()
    with pytest.raises(CommandTimeoutError):
        await line.ask("LIST?", timeout_s=0.01)
    assert await line.ask("NEXT?") == "next"
    written_at = line.sent[1][1]
    last_of_the_old_reply = line.sent[0][1] + 0.03 + 2 * 0.03
    assert written_at >= last_of_the_old_reply + 0.05 - 0.005


async def test_a_line_that_never_falls_silent_is_a_communication_error_and_nothing_is_sent() -> None:
    line = SlowLine({"A?": "a"}, delay=0.2, chatter=math.inf, resync_settle_s=0.03, resync_timeout_s=0.15)
    await line.open()
    with pytest.raises(CommandTimeoutError):
        await line.ask("A?", timeout_s=0.02)
    started = asyncio.get_running_loop().time()
    heard = line.chattered
    with pytest.raises(CommunicationError) as caught:
        await line.ask("B?")
    assert not isinstance(caught.value, CommandTimeoutError)  # this one takes the device out of service
    assert "resynchronise" in caught.value.message and "nothing was sent" in caught.value.message
    assert caught.value.hint
    assert asyncio.get_running_loop().time() - started > 0.1  # it listened, for resync_timeout_s
    assert line.chattered > heard  # and heard the line talking
    assert line.lines == ["A?"]  # B? never went out
    with pytest.raises(CommunicationError):  # and the transport stays out of step
        await line.send("C")
    assert line.lines == ["A?"]


async def test_a_line_that_falls_silent_while_it_is_listened_to_is_written_to() -> None:
    # The counterpart of the test above, with the same far end: it talks to the next 50 reads of
    # the resynchronisation and then stops.  B? goes out once the line has been silent for a
    # settle period, not before.
    line = SlowLine({"B?": "b"}, delay=0.05, resync_settle_s=0.03, resync_timeout_s=5.0)
    await line.open()
    with pytest.raises(CommandTimeoutError):
        await line.ask("A?", timeout_s=0.02)  # never answered: an exchange cut short
    line.chatter = line.chattered + 50
    assert await line.ask("B?") == "b"
    assert line.chattered == line.chatter  # all of it was listened to
    assert line.lines == ["A?", "B?"]
    assert line.sent[1][1] >= line.last_noise + 0.03 - 0.005


async def test_a_byte_that_comes_as_the_settle_period_ends_on_a_busy_event_loop_is_heard() -> None:
    # The event loop is busy (another device, a large reply, a garbage collection) while the
    # resynchronisation listens, and when it gets round to it again, a byte has arrived and the
    # settle period is over, both at once.  The byte came within the settle period: no silence.
    # (Before the fix the time limit won over the read that had its byte, and B? went out a
    # fraction of a millisecond after the instrument had last said something.)
    settle = 0.05

    class BusyMoment(SlowLine):
        busy = True

        def _noise(self) -> None:
            self._deliver(b"~")
            self.last_noise = self.last_arrival

        async def _read_exactly(self, count: int) -> bytes:
            if self.busy:  # the first read of the resynchronisation
                self.busy = False
                loop = asyncio.get_running_loop()
                loop.call_later(settle / 2, self._noise)
                loop.call_soon(time.sleep, 2 * settle)  # blocks the event loop, past both moments
            return await super()._read_exactly(count)

    line = BusyMoment({"B?": "b"}, delay=0.05, resync_settle_s=settle, resync_timeout_s=5.0)
    await line.open()
    with pytest.raises(CommandTimeoutError):
        await line.ask("A?", timeout_s=0.02)
    assert await line.ask("B?") == "b"
    assert line.lines == ["A?", "B?"]
    assert line.last_noise > 0
    assert line.sent[1][1] >= line.last_noise + settle - 0.005


async def test_a_line_lost_as_the_settle_period_ends_on_a_busy_event_loop_is_not_written_to() -> None:
    # As above, but what the busy event loop finds at the end of the settle period is a line that
    # was lost within it.  The second look at the line fails, and that failure is reported:
    # it is no silence, and nothing goes out.
    settle = 0.05

    class LostMoment(SlowLine):
        busy = True
        lost = False

        def _lose(self) -> None:
            self.lost = True
            self._arrived.set()

        async def _more(self) -> None:
            if not self.lost:
                await super()._more()
            if self.lost:
                raise CommunicationError("the line is gone", hint="Reconnect it.")

        async def _read_exactly(self, count: int) -> bytes:
            if self.busy:  # the first read of the resynchronisation
                self.busy = False
                loop = asyncio.get_running_loop()
                loop.call_later(settle / 2, self._lose)
                loop.call_soon(time.sleep, 2 * settle)  # blocks the event loop, past both moments
            return await super()._read_exactly(count)

    line = LostMoment({"B?": "b"}, delay=0.05, resync_settle_s=settle, resync_timeout_s=5.0)
    await line.open()
    with pytest.raises(CommandTimeoutError):
        await line.ask("A?", timeout_s=0.02)
    with pytest.raises(CommunicationError) as caught:
        await line.ask("B?")
    assert line.lost
    assert line.lines == ["A?"]  # B? never went out
    assert "the line is gone" in caught.value.message and "nothing was sent" in caught.value.message


async def test_a_transport_that_is_in_step_does_not_wait() -> None:
    # A resynchronisation listens for a second of silence at least: an exchange that takes less
    # than that did not wait for one, however slow the machine.
    line = SlowLine(INSTRUMENT, delay=0.0, resync_settle_s=1.0, resync_timeout_s=5.0)
    await line.open()
    loop = asyncio.get_running_loop()
    started = loop.time()
    for _ in range(5):
        assert await line.ask("TEMP?") == "95.0"
    assert loop.time() - started < 1.0
    # One resynchronisation after an interrupted exchange - and none after that.
    with pytest.raises(CommandTimeoutError):
        await line.ask("NO REPLY", timeout_s=0.01)
    started = loop.time()
    assert await line.ask("TEMP?") == "95.0"
    assert loop.time() - started >= 1.0
    started = loop.time()
    assert await line.ask("TEMP?") == "95.0"
    assert loop.time() - started < 1.0


async def test_a_read_that_times_out_with_nothing_asked_is_not_an_interrupted_exchange() -> None:
    line = SlowLine(INSTRUMENT, delay=0.0, resync_settle_s=1.0, resync_timeout_s=5.0)
    await line.open()
    assert await line.ask("TEMP?") == "95.0"
    with pytest.raises(CommandTimeoutError):
        await line.receive(timeout_s=0.01)  # a driver listening for something the instrument may send
    started = asyncio.get_running_loop().time()
    assert await line.ask("TEMP?") == "95.0"
    assert asyncio.get_running_loop().time() - started < 1.0  # no resynchronisation (1 s of silence)


async def test_send_and_receive_as_separate_calls_are_one_exchange_when_the_reply_stays_out() -> None:
    line = SlowLine(INSTRUMENT, delay=0.05)
    await line.open()
    await line.send("TEMP?")
    with pytest.raises(CommandTimeoutError):
        await line.receive(timeout_s=0.01)
    assert await line.ask("LID_OPEN?") == "0"


async def test_a_write_that_is_cut_short_leaves_the_transport_out_of_step() -> None:
    line = SlowLine(INSTRUMENT, delay=0.03)
    await line.open()
    line.write_hangs = 0.03
    with pytest.raises(CommandTimeoutError):
        await line.send("TEMP?", timeout_s=0.01)
    line.write_hangs = 0.0
    assert await line.ask("LID_OPEN?") == "0"


async def test_an_exclusive_block_that_fails_after_traffic_leaves_the_transport_out_of_step() -> None:
    line = SlowLine({"MEAS?": ["header", "payload"], "STOP": "OK"}, delay=0.03, gap=0.01)
    await line.open()
    with pytest.raises(ValueError, match="bad header"):
        async with line.exclusive():
            await line.send("MEAS?")
            assert await line.receive() == "header"
            raise ValueError("bad header")  # the driver gives up; the payload is still to come
    assert await line.ask("STOP") == "OK"  # before the fix: 'payload'


async def test_an_exclusive_block_that_fails_before_any_traffic_costs_nothing() -> None:
    line = SlowLine(INSTRUMENT, delay=0.0, resync_settle_s=1.0, resync_timeout_s=5.0)
    await line.open()
    with pytest.raises(ValueError):
        async with line.exclusive():
            raise ValueError("could not even build the command")
    started = asyncio.get_running_loop().time()
    assert await line.ask("TEMP?") == "95.0"
    assert asyncio.get_running_loop().time() - started < 1.0  # no resynchronisation (1 s of silence)


async def test_a_timeout_the_driver_handles_inside_an_exchange_still_resynchronises() -> None:
    line = SlowLine({"A?": "a", "B?": "b"}, delay=0.05)
    await line.open()
    async with line.exclusive():
        await line.send("A?")
        with pytest.raises(CommandTimeoutError):
            await line.receive(timeout_s=0.01)
        assert await line.ask("B?") == "b"  # in the same block: resynchronised before B? is written


async def test_a_cancelled_resynchronisation_is_done_again() -> None:
    line = SlowLine(INSTRUMENT, delay=0.08, resync_settle_s=0.05)
    await line.open()
    with pytest.raises(CommandTimeoutError):
        await line.ask("TEMP?", timeout_s=0.01)
    attempt = asyncio.ensure_future(line.ask("LID_OPEN?"))
    await asyncio.sleep(0.02)  # in the middle of waiting for silence
    attempt.cancel()
    await asyncio.gather(attempt, return_exceptions=True)
    assert line.lines == ["TEMP?"]
    assert await line.ask("STOP") == "OK"


async def test_reopening_does_not_bring_a_transport_back_into_step() -> None:
    # The instrument knows nothing of the port being closed and opened: its late reply still comes.
    line = SlowLine(INSTRUMENT, delay=0.03)
    await line.open()
    with pytest.raises(CommandTimeoutError):
        await line.ask("TEMP?", timeout_s=0.01)
    timers, line._timers = line._timers, []  # closing this fake must not take the reply back
    await line.close()
    await line.open()
    assert await line.ask("LID_OPEN?") == "0"
    for timer in timers:
        timer.cancel()
    await line.close()


async def test_a_new_connection_may_be_written_to_even_if_the_line_does_not_fall_silent() -> None:
    # A line that never falls silent cannot be written to once an exchange was cut short - and
    # the command that would silence the instrument is a write.  Reconnecting is the way out:
    # the driver's on_connect has to be able to bring the instrument into a known state.
    line = SlowLine(
        {"A?": "a", "QUIET": "ok"}, delay=0.2, chatter=math.inf, resync_settle_s=0.03, resync_timeout_s=0.1
    )
    await line.open()
    with pytest.raises(CommandTimeoutError):
        await line.ask("A?", timeout_s=0.02)
    with pytest.raises(CommunicationError):
        await line.send("QUIET")
    with pytest.raises(CommunicationError):  # as often as it is tried
        await line.send("QUIET")
    await line.close()  # the instrument goes on chattering while the port is closed
    await line.open()
    started = asyncio.get_running_loop().time()
    await line.send("QUIET")  # after one attempt to resynchronise, which fails
    assert asyncio.get_running_loop().time() - started >= 0.1
    assert line.lines == ["A?", "QUIET"]
    # That was the one exception: the next exchange that is cut short counts again.
    with pytest.raises(CommandTimeoutError):
        await line.ask("A?", timeout_s=0.02)
    with pytest.raises(CommunicationError):
        await line.send("QUIET")
    await line.close()


async def test_a_further_user_of_an_open_transport_does_not_bring_it_back_into_step() -> None:
    # A shared line (an RS-485 bus) is opened once; the second device's open() is a count.
    line = SlowLine(INSTRUMENT, delay=0.03)
    await line.open()
    with pytest.raises(CommandTimeoutError):
        await line.ask("TEMP?", timeout_s=0.01)
    await line.open()
    assert await line.ask("LID_OPEN?") == "0"
    await line.close()
    await line.close()


class Synchronising(SlowLine):
    """A protocol with a real resynchronisation: the instrument echoes a token."""

    def __init__(self, **settings: Any) -> None:
        super().__init__({"SYNC 1": "SYNC 1", "TEMP?": "95.0"}, delay=0.02, **settings)
        self.resyncs = 0
        self.fail: Exception | None = None

    async def _resync(self) -> None:
        self.resyncs += 1
        if self.fail is not None:
            raise self.fail
        await self.send("SYNC 1")
        while await self.receive() != "SYNC 1":
            pass


async def test_a_protocol_can_bring_its_own_resynchronisation() -> None:
    line = Synchronising()
    await line.open()
    with pytest.raises(CommandTimeoutError):
        await line.ask("TEMP?", timeout_s=0.005)
    assert await line.ask("TEMP?") == "95.0"
    assert line.lines == ["TEMP?", "SYNC 1", "TEMP?"]
    assert line.resyncs == 1
    assert await line.ask("TEMP?") == "95.0"
    assert line.resyncs == 1


@pytest.mark.parametrize(
    "failure",
    [OSError("port gone"), RuntimeError("no idea"), CommunicationError("no echo"), TimeoutError()],
    ids=lambda exc: type(exc).__name__,
)
async def test_a_resynchronisation_that_fails_is_a_communication_error(failure: Exception) -> None:
    line = Synchronising()
    await line.open()
    with pytest.raises(CommandTimeoutError):
        await line.ask("TEMP?", timeout_s=0.005)
    line.fail = failure
    with pytest.raises(CommunicationError) as caught:
        await line.ask("TEMP?")
    assert not isinstance(caught.value, CommandTimeoutError)
    assert "nothing was sent" in caught.value.message
    assert caught.value.hint
    assert line.lines == ["TEMP?"]
    line.fail = None
    assert await line.ask("TEMP?") == "95.0"  # tried again by the next exchange
    assert line.resyncs == 2


async def test_a_time_limit_met_while_resynchronising_stays_a_time_limit_and_nothing_is_sent() -> None:
    # The transport says that it needs more time (a VISA session still inside a read that cannot
    # be interrupted): that is not a lost line, and the device stays in service.
    line = Synchronising()
    await line.open()
    with pytest.raises(CommandTimeoutError):
        await line.ask("TEMP?", timeout_s=0.005)
    line.fail = CommandTimeoutError("still inside an earlier read", hint="Retry after that.")
    with pytest.raises(CommandTimeoutError) as caught:
        await line.ask("TEMP?")
    assert "nothing was sent" in caught.value.message
    assert "still inside an earlier read" in caught.value.message
    assert caught.value.hint == "Retry after that."
    assert line.lines == ["TEMP?"]
    line.fail = None
    assert await line.ask("TEMP?") == "95.0"


async def test_a_mistake_of_the_caller_that_the_transport_refuses_is_not_an_interrupted_exchange() -> None:
    from labmux.errors import DriverError

    class Strict(SlowLine):
        async def _write(self, data: bytes) -> None:
            if not data.strip():
                raise DriverError("refusing to send an empty line", hint="Send a command.")
            await super()._write(data)

    line = Strict(INSTRUMENT, delay=0.0, resync_settle_s=1.0, resync_timeout_s=5.0)
    await line.open()
    with pytest.raises(DriverError):
        await line.ask("")
    started = asyncio.get_running_loop().time()
    assert await line.ask("TEMP?") == "95.0"
    assert asyncio.get_running_loop().time() - started < 1.0  # no resynchronisation (1 s of silence)


async def test_a_resynchronisation_of_the_protocols_own_has_the_same_time_limit() -> None:
    class Stuck(Synchronising):
        async def _resync(self) -> None:
            await asyncio.sleep(30)

    # resync_timeout_s (0.05 s) is what bounds it: not the exchange's 20 s, nor the 30 s it holds on.
    line = Stuck(resync_settle_s=0.02, resync_timeout_s=0.05, timeout_s=20)
    await line.open()
    with pytest.raises(CommandTimeoutError):
        await line.ask("TEMP?", timeout_s=0.005)
    started = asyncio.get_running_loop().time()
    with pytest.raises(CommunicationError):
        await line.ask("TEMP?")
    # Its resync_timeout_s and room for a slow machine: not the exchange's 20 s, nor any other limit.
    assert asyncio.get_running_loop().time() - started < line.resync_timeout_s + 2.0


async def test_a_transport_that_reads_lines_only_is_resynchronised_line_by_line() -> None:
    class LinesOnly(SlowLine):  # the reviewer's transport left the byte-wise read out
        async def _read_exactly(self, count: int) -> bytes:
            raise NotImplementedError

    line = LinesOnly(INSTRUMENT, delay=0.05)
    await line.open()
    with pytest.raises(CommandTimeoutError):
        await line.ask("TEMP?", timeout_s=0.02)
    assert await line.ask("LID_OPEN?") == "0"
    assert await line.ask("STOP") == "OK"


def test_a_stream_transport_must_be_able_to_discard_input() -> None:
    class CannotDiscard(StreamTransport):
        async def _open(self) -> None: ...

        async def _close(self) -> None: ...

        async def _write(self, data: bytes) -> None: ...

        async def _read_until(self, terminator: bytes) -> bytes:
            return b""

        async def _read_exactly(self, count: int) -> bytes:
            return b""

    with pytest.raises(TypeError, match="_discard_input"):
        CannotDiscard()  # type: ignore[abstract]


@pytest.mark.parametrize(
    "settings",
    [
        {"resync_settle_s": 0},
        {"resync_settle_s": -1},
        {"resync_settle_s": float("nan")},
        {"resync_timeout_s": 0},
        {"resync_settle_s": 0.5, "resync_timeout_s": 0.5},
        {"resync_settle_s": "soon"},
        {"resync_timeout_s": 10**400},
        {"resync_settle_s": True},
    ],
)
def test_the_settings_of_the_resynchronisation_are_checked(settings: dict[str, Any]) -> None:
    with pytest.raises(ConfigurationError) as caught:
        SlowLine({}, **settings)
    assert caught.value.hint


async def test_an_emulated_transport_resynchronises_without_waiting() -> None:
    # An emulator speaks only while it is written to, so nothing can still be on its way.
    # A resynchronisation that waited would listen for a second of silence, however fast the machine.
    transport = EmulatedTransport(ScriptedEmulator({"A?": "a"}), timeout_s=0.02, resync_settle_s=1.0)
    await transport.open()
    with pytest.raises(CommandTimeoutError):
        await transport.ask("SILENT?")
    transport.inject(b"left over\n")
    started = asyncio.get_running_loop().time()
    assert await transport.ask("A?", timeout_s=5.0) == "a"
    assert asyncio.get_running_loop().time() - started < 1.0


class Telling(SlowLine):
    """A line that says what it throws away (``_discard_input``), and on which ``during_resync``
    arrives at the first read of the next resynchronisation - driven by the transport's own
    reads, not by a clock."""

    def __init__(self, **settings: Any) -> None:
        super().__init__({"A?": "a"}, delay=0.0, **settings)
        self.during_resync = b""

    async def _read_exactly(self, count: int) -> bytes:
        if self._resyncing and self.during_resync:
            self._deliver(self.during_resync)
            self.during_resync = b""
        return await super()._read_exactly(count)

    async def _discard_input(self) -> bytes:
        dropped = bytes(self._buffer)
        self._buffer.clear()
        return dropped


async def cut_short(line: StreamTransport) -> int:
    """Cut an exchange short (its answer stays out); the mark of the resynchronisation that follows."""
    with pytest.raises(CommandTimeoutError):
        await line.ask("SILENT?", timeout_s=0.01)
    return line.resync_mark()


async def test_a_resynchronisation_says_what_it_threw_away() -> None:
    # What a driver needs to know when it gave up on an answer: did the answer come, and go, while
    # the transport resynchronised before its next write (an emergency stop does not wait for it)?
    line = Telling(resync_settle_s=0.05, resync_timeout_s=1.0)
    await line.open()
    first = await cut_short(line)
    assert line.dropped_in_resync(first) is None  # it has not run yet
    line._deliver(b"95")  # arrived already: thrown away at once
    line.during_resync = b".0\nSRQ\n"  # comes while the transport listens for silence
    assert await line.ask("A?") == "a"
    assert line.dropped_in_resync(first) == b"95.0\nSRQ\n"  # in the order it came
    # A mark selects its own resynchronisation: the next one threw nothing away.
    second = await cut_short(line)
    assert second == first + 1
    assert await line.ask("A?") == "a"
    assert line.dropped_in_resync(second) == b""
    assert line.dropped_in_resync(first) == b"95.0\nSRQ\n"
    assert line.dropped_in_resync(second + 1) is None


async def test_a_resynchronisation_that_cannot_tell_what_it_threw_away_says_so() -> None:
    # A transport whose _discard_input returns nothing, and a protocol's own resynchronisation that
    # returns nothing: no account, rather than a wrong one.
    plain = SlowLine({"A?": "a"}, delay=0.0)
    await plain.open()
    mark = await cut_short(plain)
    plain._deliver(b"95.0\n")
    assert await plain.ask("A?") == "a"
    assert plain.dropped_in_resync(mark) is None
    own = Synchronising()
    await own.open()
    mark = await cut_short(own)
    assert await own.ask("TEMP?") == "95.0"
    assert own.resyncs == 1 and own.dropped_in_resync(mark) is None
    # More than is worth an account: none.
    line = Telling(resync_settle_s=0.05, resync_timeout_s=1.0)
    await line.open()
    mark = await cut_short(line)
    line.during_resync = b"x" * DROPPED_KEPT_MAX + b"\n"
    assert await line.ask("A?") == "a"
    assert line.dropped_in_resync(mark) is None


async def test_a_resynchronisation_that_fails_gives_no_account_of_what_it_threw_away() -> None:
    line = Telling(chatter=math.inf, resync_settle_s=0.03, resync_timeout_s=0.15)
    await line.open()
    mark = await cut_short(line)
    with pytest.raises(CommunicationError):
        await line.ask("A?")
    assert line.dropped_in_resync(mark) is None  # it heard the line, but did not end in step
    assert line.resync_mark() == mark + 1


async def test_an_emulated_transport_says_what_its_resynchronisation_threw_away() -> None:
    transport = EmulatedTransport(ScriptedEmulator({"A?": "a"}), timeout_s=0.02)
    await transport.open()
    mark = await cut_short(transport)
    transport.inject(b"left over\n")
    assert await transport.ask("A?", timeout_s=5.0) == "a"
    assert transport.dropped_in_resync(mark) == b"left over\n"


class WiredSpinner(Device):
    """The reviewer's driver, written the obvious way on top of ``StreamTransport.ask``."""

    driver = "toy.wired_spinner"
    maturity = Maturity.VERIFIED
    transport_kind = "stream"
    transport: StreamTransport

    def setup(self) -> None:
        self.stop_replies: list[str] = []

    async def stop(self) -> None:
        self.stop_replies.append(await self.transport.ask("STOP"))

    @command(risk=Risk.LOW, timeout_s=0.05)
    async def spin(self) -> str:
        """Start the rotor."""
        return await self.transport.ask("SPIN 3000")

    @prop
    async def lid_open(self) -> bool:
        """Whether the lid is open."""
        return (await self.transport.ask("LID_OPEN?")) == "1"

    @prop
    async def temperature_c(self) -> str:
        """Chamber temperature, as the instrument writes it."""
        return await self.transport.ask("TEMP?")


async def test_the_stop_after_a_command_deadline_is_answered_by_the_instruments_reply_to_it() -> None:
    wire = SlowLine(
        {"SPIN 3000": "ERR 12 lid open", "STOP": "OK", "LID_OPEN?": "1", "TEMP?": "21.5"},
        delay=0.1,
        timeout_s=1.0,
        resync_settle_s=0.05,
        resync_timeout_s=1.0,
    )
    lab = Lab("wired", policy=SafetyPolicy(confirm_at="high"))
    spinner = WiredSpinner("sp_1", transport=wire)
    lab.add_device(spinner)
    async with lab:
        tools = Toolset(lab)
        result = await tools.call("execute_command", {"device_id": "sp_1", "command": "spin"})
        assert result.data["error"]["code"] == "timeout"
        assert spinner.stop_replies == ["OK"]  # before the fix: ['ERR 12 lid open']
        assert spinner.state is DeviceState.IDLE
        read = await tools.call("read_properties", {"device_id": "sp_1", "properties": ["lid_open"]})
        assert read.data["properties"]["lid_open"]["value"] is True  # before the fix: False
        read = await tools.call("read_properties", {"device_id": "sp_1", "properties": ["temperature_c"]})
        assert read.data["properties"]["temperature_c"]["value"] == "21.5"  # before the fix: '1'


async def test_a_device_whose_line_cannot_be_resynchronised_goes_out_of_service() -> None:
    # SPIN has to reach the line before its deadline, so the deadline is long enough for a busy
    # computer (with 0.05 s, a job that started late timed out before writing: the line was then
    # quiet and STOP went out), and the reply comes long after it.
    class PatientSpinner(WiredSpinner):
        driver = "toy.patient_spinner"

        @command(risk=Risk.LOW, timeout_s=0.5)
        async def spin(self) -> str:
            """Start the rotor."""
            return await self.transport.ask("SPIN 3000")

    wire = SlowLine(
        {"SPIN 3000": "OK", "STOP": "OK"},
        delay=5.0,
        chatter=math.inf,
        timeout_s=1.0,
        resync_settle_s=0.03,
        resync_timeout_s=0.1,
    )
    lab = Lab("wired", policy=SafetyPolicy(confirm_at="high"))
    spinner = PatientSpinner("sp_1", transport=wire)
    lab.add_device(spinner)
    async with lab:
        job = await lab.execute("sp_1", "spin", {})
        await job.wait(10)
        assert job.error is not None and job.error["code"] == "timeout"
        assert job.error["details"]["device_stop"]["outcome"] == "failed"
        assert spinner.stop_replies == []  # nobody's reply was taken for the answer to STOP
        assert wire.lines == ["SPIN 3000"]
        assert spinner.state is DeviceState.ERROR


# ---------------------------------------------------------------------------
# Decision 13 (a), (b): the audit chain survives a failed write and any input


def events_on_disk(path: Path) -> list[str]:
    return [f"{record['seq']}:{record['event']}" for record in map(json.loads, path.read_text().splitlines())]


class HalfFull:
    """Stands in for the log file while the disk fills up: half of the line gets through."""

    def __init__(self, real: Any) -> None:
        self.real = real

    def fileno(self) -> int:
        return int(self.real.fileno())

    def write(self, data: bytes) -> int:
        self.real.write(data[: len(data) // 2])
        raise OSError(28, "No space left on device")

    def close(self) -> None:
        self.real.close()


def test_a_write_that_fails_half_way_does_not_break_the_chain(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    log.record("one")
    real = log._file
    log._file = HalfFull(real)  # type: ignore[assignment]
    with pytest.raises(OSError, match="No space left"):
        log.record("lost", detail="x" * 200)
    log._file = real
    assert log.head["seq"] == 1  # nothing was committed
    assert [record["event"] for record in log.recent()] == ["one"]
    log.record("two")
    log.close()
    assert events_on_disk(path) == ["1:one", "2:two"]  # before the fix: half a line, then 3:two
    assert verify_audit_file(path).ok
    again = AuditLog(path)  # and the next start continues it
    again.record("three")
    again.close()
    check = verify_audit_file(path)
    assert check.ok and check.records == 3


def test_a_record_that_did_not_reach_the_disk_is_not_part_of_the_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    log.record("one")
    real_fsync = os.fsync
    failures = [OSError(5, "Input/output error")]

    def fsync(fd: int) -> None:
        if failures:
            raise failures.pop()
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    with pytest.raises(OSError, match="Input/output"):
        log.record("lost")
    log.record("two")
    log.close()
    assert events_on_disk(path) == ["1:one", "2:two"]
    assert verify_audit_file(path).ok


def test_a_partial_line_that_could_not_be_taken_back_is_removed_before_the_next_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    log.record("one")
    real = log._file
    real_truncate = os.ftruncate
    refusals = [OSError(5, "Input/output error"), OSError(5, "Input/output error")]

    def ftruncate(fd: int, length: int) -> None:
        if refusals:
            raise refusals.pop()
        real_truncate(fd, length)

    monkeypatch.setattr(os, "ftruncate", ftruncate)
    log._file = HalfFull(real)  # type: ignore[assignment]
    with pytest.raises(OSError, match="No space left"):
        log.record("lost", detail="x" * 200)
    log._file = real
    assert not path.read_bytes().endswith(b"\n")  # half a line is on the disk
    with pytest.raises(LabmuxError):  # and while it is, nothing is appended to it
        log.record("refused")
    log.record("two")
    log.close()
    assert events_on_disk(path) == ["1:one", "2:two"]
    assert verify_audit_file(path).ok


class FlakyDisk(AuditLog):
    """The reviewer's double: the disk is full for exactly one write of each event in ``fail_on``."""

    fail_on: frozenset[str] = frozenset()

    def record(self, event: str, **fields: Any) -> dict[str, Any]:
        if event not in self.fail_on:
            return super().record(event, **fields)
        self.fail_on = self.fail_on - {event}
        real = self._file
        self._file = HalfFull(real) if real is not None else None  # type: ignore[assignment]
        try:
            return super().record(event, **fields)
        finally:
            self._file = real


async def test_one_failed_write_does_not_spoil_the_log_of_a_lab(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    audit = FlakyDisk(path)
    lab = make_lab(SafetyPolicy(confirm_at="high"), audit=audit)
    async with lab:
        tools = Toolset(lab)
        await tools.call("execute_command", {"device_id": "hs_1", "command": "stop_mixing"})
        audit.fail_on = frozenset({"command.succeeded"})
        heat = {"device_id": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": 37}}
        result = await tools.call("execute_command", heat)
        assert result.data["status"] == "succeeded"
        assert any("command.succeeded" in warning for warning in lab.warnings)
        await tools.call("execute_command", {"device_id": "hs_1", "command": "stop_mixing"})
    check = verify_audit_file(path)
    assert check.ok, check  # before the fix: chain broken at the record after the failed one
    names = [entry.split(":")[1] for entry in events_on_disk(path)]
    assert names.count("command.succeeded") == 2  # the one that failed is missing, and only that
    restarted = AuditLog(path)
    restarted.record("lab.started")
    restarted.close()
    assert verify_audit_file(path).ok


LONE = "\ud83d"  # half of an emoji: json.loads accepts it, UTF-8 cannot encode it


class Unprintable:
    def __repr__(self) -> str:
        raise RuntimeError("no repr")


def test_no_value_makes_a_record_unwritable(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    loop: list[Any] = []
    loop.append(loop)
    deep: Any = "bottom"
    for _ in range(5000):
        deep = [deep]
    log.record("one")
    log.record(f"odd{LONE}event", device=f"hs_{LONE}", params={f"key{LONE}": [f"a{LONE}b", b"\xff"]})
    log.record("objects", thing=Unprintable(), loop=loop, deep=deep, big=10**5000, when=float("inf"))
    log.record("two")
    log.close()
    assert verify_audit_file(path).ok
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [record["seq"] for record in records] == [1, 2, 3, 4]
    assert records[1]["event"] == "odd\\ud83devent"  # escaped, so that the fact is kept
    assert records[1]["device"] == "hs_\\ud83d"
    assert records[1]["params"] == {"key\\ud83d": ["a\\ud83db", "b'\\xff'"]}
    assert "Unprintable" in records[2]["thing"]


async def test_a_tool_call_with_an_unpaired_surrogate_is_refused_and_the_log_stays_whole(
    tmp_path: Path,
) -> None:
    path = tmp_path / "audit.jsonl"
    lab = make_lab(SafetyPolicy(confirm_at="high"), audit=AuditLog(path))
    async with lab:
        tools = Toolset(lab)
        ctx = CallContext(actor="model")
        await tools.call("execute_command", {"device_id": "hs_1", "command": "stop_mixing"}, ctx)
        bad = json.loads(
            r'{"device_id": "hs_\ud83d", "command": "start_mixing", "params": {"speed_rpm": 99999}}'
        )
        result = await tools.call("execute_command", bad, ctx)
        assert result.data["error"]["code"] == "invalid_parameters"
        assert "surrogate" in result.data["error"]["message"]
        assert result.data["error"]["hint"]
        nested = {"device_id": "hs_1", "command": "start_mixing", "params": {f"speed{LONE}": 1}}
        assert (await tools.call("execute_command", nested, ctx)).data["error"][
            "code"
        ] == "invalid_parameters"
        await tools.call("execute_command", {"device_id": "hs_1", "command": "stop_mixing"}, ctx)
        assert not any("audit log write failed" in warning for warning in lab.warnings)
    assert verify_audit_file(path).ok  # before the fix: sequence jumps


async def test_a_request_to_stop_is_carried_out_whatever_its_text_is_made_of(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    lab = make_lab(audit=AuditLog(path))
    async with lab:
        result = await Toolset(lab).call("emergency_stop", {"reason": f"smoke{LONE}"})
        assert not result.is_error
        assert lab.estop.engaged
        assert not any("audit log write failed" in warning for warning in lab.warnings)
    assert verify_audit_file(path).ok


async def test_text_that_cannot_be_encoded_is_recorded_escaped_when_it_comes_past_the_tools(
    tmp_path: Path,
) -> None:
    # Front ends and scripts call the Lab directly; the log must not depend on their manners.
    path = tmp_path / "audit.jsonl"
    lab = make_lab(SafetyPolicy(confirm_at="high"), audit=AuditLog(path))
    async with lab:
        ctx = CallContext(actor=f"mod{LONE}el", session_id=f"s{LONE}")
        with pytest.raises(LabmuxError):
            await lab.execute(f"hs_{LONE}", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
        job = await lab.execute("hs_1", "stop_mixing", {}, ctx=ctx)
        await job.wait(10)
        # before the fix: "audit log write failed (command.rejected)"
        assert not any("audit log write failed" in warning for warning in lab.warnings)
    check = verify_audit_file(path)
    assert check.ok, check
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    rejected = next(record for record in records if record["event"] == "command.rejected")
    assert rejected["device"] == "hs_\\ud83d"  # the six characters backslash, u, d, 8, 3, d
    assert rejected["actor"] == "mod\\ud83del"


# ---------------------------------------------------------------------------
# Decision 12 (e): a second writer does not fork the chain


def test_a_second_writer_does_not_fork_the_chain(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    ours = AuditLog(path)
    ours.record("ours.1")
    theirs = AuditLog(path)  # another program, started later
    theirs.record("theirs.1")
    theirs.record("theirs.2")
    ours.record("ours.2")  # before the fix: seq 2 again, chained to ours.1
    theirs.record("theirs.3")
    ours.close()
    theirs.close()
    check = verify_audit_file(path)
    assert check.ok, check
    names = [json.loads(line)["event"] for line in path.read_text().splitlines()]
    assert [name for name in names if not name.startswith("audit.")] == [
        "ours.1",
        "theirs.1",
        "theirs.2",
        "ours.2",
        "theirs.3",
    ]
    # Each instance says in the log that the file was not as it had left it.
    notes = [json.loads(line) for line in path.read_text().splitlines() if '"audit.resumed"' in line]
    assert len(notes) == 2
    assert notes[0]["expected"]["seq"] == 1 and notes[0]["found"]["seq"] == 3


def test_a_writer_that_was_built_before_another_wrote_starts_from_the_others_head(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    late = AuditLog(path)  # reads the head now: an empty log
    early = AuditLog(path)
    early.record("early.1")
    early.close()
    late.record("late.1")
    late.close()
    check = verify_audit_file(path)
    assert check.ok and check.records == 3, check


#: Windows does not let another program remove or rename a file that is open, and the log keeps its file open.
OPEN_FILES_CANNOT_BE_REMOVED = pytest.mark.skipif(
    sys.platform == "win32", reason="Windows refuses to remove or rename a file another handle holds open"
)


@pytest.mark.parametrize(
    "what",
    [
        pytest.param("removed", marks=OPEN_FILES_CANNOT_BE_REMOVED),
        "cut",
        pytest.param("replaced", marks=OPEN_FILES_CANNOT_BE_REMOVED),
    ],
)
def test_a_log_that_was_removed_or_cut_is_continued_with_a_note(tmp_path: Path, what: str) -> None:
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    for name in ("one", "two", "three"):
        log.record(name)
    lines = path.read_text().splitlines(keepends=True)
    if what == "removed":
        path.rename(tmp_path / "audit.1.jsonl")  # rotated away by somebody
    elif what == "cut":
        path.write_text("".join(lines[:2]))
    else:
        path.unlink()
        path.write_text("")
    log.record("four")
    log.close()
    check = verify_audit_file(path)
    assert check.ok, check
    records = [json.loads(line) for line in path.read_text().splitlines()]
    note = records[-2]
    assert note["event"] == "audit.resumed"
    assert note["expected"]["seq"] == 3  # what this instance had written last: evidence of the cut
    assert note["found"]["seq"] == (2 if what == "cut" else 0)
    assert records[-1]["event"] == "four"


@OPEN_FILES_CANNOT_BE_REMOVED  # and so a log cannot lose its file while it holds it open
def test_a_record_is_not_written_into_a_file_that_is_no_longer_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Found by a random probe: the first write of a new log failed, the file was removed, and
    # the next record went into the removed file - reported as written, to be found nowhere.
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    real_fsync = os.fsync
    failures = [OSError(5, "Input/output error")]

    def fsync(fd: int) -> None:
        if failures:
            raise failures.pop()
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    with pytest.raises(OSError):
        log.record("lost")
    path.unlink()
    log.record("one")
    log.close()
    assert [entry.split(":")[1] for entry in events_on_disk(path)][-1] == "one"
    assert verify_audit_file(path).ok


class Unreliable:
    """A log file that fails in the ways the random test below asks for."""

    def __init__(self, real: Any, cut: int | None) -> None:
        self.real = real
        self.cut = cut

    def fileno(self) -> int:
        return int(self.real.fileno())

    def write(self, data: bytes) -> int:
        if self.cut is None:  # a short write, which is legal: the writer has to go on
            return int(self.real.write(data[: max(1, len(data) // 3)]))
        self.real.write(data[: self.cut % len(data)])
        raise OSError(28, "No space left on device")

    def close(self) -> None:
        self.real.close()


@pytest.mark.parametrize("seed", range(12))
def test_whatever_goes_wrong_the_file_holds_exactly_the_records_that_were_reported_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    import random

    rng = random.Random(seed)
    path = tmp_path / "audit.jsonl"
    anchors = tmp_path / "anchors.jsonl"
    log = AuditLog(path, fsync=seed % 2 == 0, anchor_path=anchors, anchor_every=7)
    written: list[str] = []
    real_fsync, real_truncate = os.fsync, os.ftruncate
    broken: set[str] = set()

    def fsync(fd: int) -> None:
        if "fsync" in broken:
            raise OSError(5, "Input/output error")
        real_fsync(fd)

    def ftruncate(fd: int, length: int) -> None:
        if "truncate" in broken:
            raise OSError(5, "Input/output error")
        real_truncate(fd, length)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "ftruncate", ftruncate)
    actions = ["write"] * 6 + ["full", "short", "fsync", "torn", "other", "cut", "restart", "remove", "odd"]
    for number in range(120):
        name, action = f"event.{number}", rng.choice(actions)
        tidy = log._torn is None  # no half line on disk that could not be taken back
        broken.clear()
        if action in ("other", "cut", "restart", "remove") and not tidy:
            action = "write"
        if action == "other":  # another program appends
            other = AuditLog(path)
            other.record(name)
            other.close()
            written.append(name)
        elif action == "cut":
            lines = path.read_text().splitlines(keepends=True) if path.exists() else []
            if len(lines) > 2:
                keep = rng.randrange(1, len(lines))
                path.write_text("".join(lines[:keep]))
                gone = {json.loads(line)["event"] for line in lines[keep:]}
                written = [event for event in written if event not in gone]
        elif action == "remove":
            try:
                path.unlink(missing_ok=True)
            except PermissionError:
                # Windows: the log holds its file open, and an open file cannot be removed;
                # the attempt changes nothing.  Elsewhere this is a failure of the test.
                if sys.platform != "win32":
                    raise
            else:
                written = []
        elif action == "restart":
            log.close()
            log = AuditLog(path, fsync=seed % 2 == 0, anchor_path=anchors, anchor_every=7)
        else:
            fields: dict[str, Any] = {"pad": "p" * rng.randrange(200)}
            stand_in = None
            if action in ("full", "short", "torn"):
                real = log._handle()
                stand_in = Unreliable(real, None if action == "short" else rng.randrange(1000))
                log._file = stand_in  # type: ignore[assignment]
            if action in ("fsync", "torn"):
                broken.add("fsync" if action == "fsync" else "truncate")
            if action == "odd":
                fields = {f"key{LONE}": [f"a{LONE}", float("nan"), {1: Unprintable()}]}
            try:
                log.record(name, **fields)
                written.append(name)
            except (OSError, AuditError):
                pass
            finally:
                if stand_in is not None and log._file is stand_in:
                    log._file = stand_in.real
        if log._torn is None and path.exists():
            check = verify_audit_file(path)
            assert check.ok, (number, action, check)
            on_disk = [json.loads(line)["event"] for line in path.read_text().splitlines()]
            assert [event for event in on_disk if not event.startswith("audit.")] == written, (number, action)
    log.close()


def test_a_log_that_another_program_left_damaged_is_not_written_to(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    log.record("one")
    with path.open("a") as handle:
        handle.write('{"seq": 2, "event": "half a rec')
    before = path.read_bytes()
    with pytest.raises(AuditError) as caught:
        log.record("two")
    assert caught.value.hint
    assert path.read_bytes() == before
    log.close()


# ---------------------------------------------------------------------------
# Decision 12 (a): one lab, one process


def persistent_lab(state: Path, **kwargs: Any) -> Lab:
    return make_lab(
        SafetyPolicy(confirm_at="high"), state_dir=state, audit=AuditLog(state / "audit.jsonl"), **kwargs
    )


def latch_file(state: Path) -> Any:
    return json.loads((state / "estop.json").read_text())


async def test_a_second_lab_on_the_same_state_directory_is_refused(tmp_path: Path) -> None:
    first = persistent_lab(tmp_path)
    async with first:
        second = persistent_lab(tmp_path)
        with pytest.raises(ConfigurationError) as caught:
            await second.start()
        assert f"pid {os.getpid()}" in caught.value.message
        assert "console" in (caught.value.hint or "") and "MCP" in (caught.value.hint or "")
        # Nothing of the second lab came to life: no device was touched, nothing was recorded.
        assert all(device.state is DeviceState.DISCONNECTED for device in second.devices.values())
        await second.close()
        job = await first.execute("hs_1", "stop_mixing", {})  # the first is not disturbed
        await job.wait(10)
    names = [json.loads(line)["event"] for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert names.count("lab.started") == 1
    assert verify_audit_file(tmp_path / "audit.jsonl").ok


OTHER_PROCESS = """
import asyncio, sys
sys.path.insert(0, sys.argv[2])
from pathlib import Path
from conftest import make_lab
from labmux.audit import AuditLog
from labmux.errors import ConfigurationError

async def main() -> None:
    state = Path(sys.argv[1])
    lab = make_lab(state_dir=state, audit=AuditLog(state / "audit.jsonl"))
    try:
        async with lab:
            await lab.emergency_stop("operator pressed STOP in a second program")
            print("STOPPED")
    except ConfigurationError as exc:
        print("REFUSED", exc.message, "|", exc.hint)

asyncio.run(main())
"""


async def test_a_second_process_on_the_same_lab_directory_is_refused(tmp_path: Path) -> None:
    # The reviewer's case: an operator's CLI, or a second chat client's server, on the lab
    # directory of a server that is running.  Two real processes.
    state = tmp_path / ".labmux"
    script = tmp_path / "other.py"
    script.write_text(textwrap.dedent(OTHER_PROCESS))
    command = [sys.executable, "-B", str(script), str(state), str(Path(__file__).parent)]
    lab = persistent_lab(state)
    async with lab:
        other = await asyncio.to_thread(subprocess.run, command, capture_output=True, text=True, timeout=60)
        assert other.returncode == 0, other.stderr
        assert other.stdout.startswith("REFUSED"), other.stdout
        assert f"pid {os.getpid()}" in other.stdout
        assert not lab.estop.engaged and latch_file(state) == {"engaged": False}
        job = await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 30})
        await job.wait(10)
        assert job.state.value == "succeeded"
    # Once the lab is closed the directory is free, and what the other process then does holds.
    other = await asyncio.to_thread(subprocess.run, command, capture_output=True, text=True, timeout=60)
    assert other.stdout.startswith("STOPPED"), other.stdout + other.stderr
    again = persistent_lab(state)
    async with again:
        assert again.estop.engaged
    assert verify_audit_file(state / "audit.jsonl").ok  # written by both, one after the other


async def test_the_state_directory_is_free_again_when_the_lab_is_closed(tmp_path: Path) -> None:
    first = persistent_lab(tmp_path)
    await first.start()
    await first.close()
    second = persistent_lab(tmp_path)
    async with second:
        third = persistent_lab(tmp_path)
        with pytest.raises(ConfigurationError):
            await third.start()
    async with first:  # a lab can be started again after it was closed
        pass
    assert (tmp_path / "lab.lock").exists()  # the file stays; only the lock on it comes and goes


class Hanging(ToyScale):
    """An instrument that takes its time to answer when it is connected."""

    async def on_connect(self) -> None:
        await asyncio.sleep(10)


async def test_a_lab_whose_start_is_given_up_holds_nothing(tmp_path: Path) -> None:
    lab = persistent_lab(tmp_path)
    lab.add_device(Hanging("slow_1"))
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1):  # a front end's limit on starting up, or Ctrl-C
            async with lab:
                pass
    # Before the fix the lock stayed with the abandoned lab until the process ended: every
    # later attempt in this process - a front end that tries again - was told that pid N (its
    # own) operates the lab.  And the devices that had connected stayed connected.
    assert all(device.state is DeviceState.DISCONNECTED for device in lab.devices.values())
    async with persistent_lab(tmp_path) as again:
        assert not again.estop.engaged


class Clinging(ToyScale):
    """An instrument that connects at once but does not let go when it is disconnected."""

    async def on_disconnect(self) -> None:
        await asyncio.sleep(30)


async def test_a_start_that_is_given_up_ends_even_if_a_device_does_not_let_go(tmp_path: Path) -> None:
    # Found in verification: the clean-up of a start that was given up waited for every
    # driver's on_disconnect without a limit, and held the state directory meanwhile.
    lab = make_lab(SafetyPolicy(confirm_at="high", stop_timeout_s=0.2), state_dir=tmp_path)
    lab.add_device(Clinging("clinging_1"))  # connected when the start is given up
    lab.add_device(Hanging("slow_1"))  # keeps the start waiting
    started = asyncio.get_running_loop().time()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1):
            await lab.start()
    assert asyncio.get_running_loop().time() - started < 5
    async with persistent_lab(tmp_path):  # the directory is free
        pass


async def test_a_stop_from_an_object_that_does_not_operate_the_lab_says_so(tmp_path: Path) -> None:
    # Found in verification: a Lab object that was built but not started - a script, a second
    # program - could engage the emergency stop of a lab that another process operates and
    # was told that the lab was stopped, while that process went on acting.
    operating = persistent_lab(tmp_path)
    async with operating:
        bystander = persistent_lab(tmp_path)
        summary = await bystander.emergency_stop("seen from another program")
        assert "THIS LAB IS OPERATED BY ANOTHER LABMUX PROCESS" in summary["warning"]
        assert f"pid {os.getpid()}" in summary["warning"]
        assert not operating.estop.engaged  # nothing reached the lab that runs ...
        assert latch_file(tmp_path)["engaged"] is True  # ... but its next start comes up stopped
        bystander.audit.close()
        # The same from a thread (a stop button), on a lab object that was never started.
        button = persistent_lab(tmp_path)
        pressed = await asyncio.to_thread(lambda: button.emergency_stop_threadsafe("button").result(5))
        assert "THIS LAB IS OPERATED BY ANOTHER LABMUX PROCESS" in pressed["warning"]
        button.audit.close()
    assert persistent_lab(tmp_path).estop.engaged
    # A lab that nobody operates gets no such warning.
    alone = persistent_lab(tmp_path / "alone")
    summary = await alone.emergency_stop("nobody runs this lab")
    assert "OPERATED BY ANOTHER" not in summary.get("warning", "")
    alone.audit.close()


async def test_labs_without_a_state_directory_take_no_lock() -> None:
    async with make_lab(), make_lab():
        pass


async def test_a_state_directory_that_cannot_be_used_is_a_configuration_error(tmp_path: Path) -> None:
    (tmp_path / "state").write_text("a file where the directory should be")
    lab = make_lab(state_dir=tmp_path / "state" / "inner")
    with pytest.raises(ConfigurationError) as caught:
        await lab.start()
    assert caught.value.hint
    await lab.close()


async def test_the_latch_is_read_again_once_the_lab_holds_the_state_directory(tmp_path: Path) -> None:
    late = persistent_lab(tmp_path)  # built while nothing is latched, started later
    assert not late.estop.engaged
    other = persistent_lab(tmp_path)
    async with other:
        await other.emergency_stop("smoke")
    async with late:
        assert late.estop.engaged and late.estop.reason == "smoke"
        with pytest.raises(EmergencyStopActiveError):
            await late.execute("hs_1", "set_target_temperature", {"temperature_c": 30})
        # Under the latch nothing was connected (G1): a stop command meets a device that is not.
        with pytest.raises(DeviceNotConnectedError, match="the emergency stop is engaged"):
            await late.execute("hs_1", "stop_mixing", {})
    assert verify_audit_file(tmp_path / "audit.jsonl").ok  # and it wrote after the other's records


async def test_the_latch_cannot_be_reset_behind_the_back_of_the_process_that_operates_the_lab(
    tmp_path: Path,
) -> None:
    running = persistent_lab(tmp_path)
    async with running:
        await running.emergency_stop("smoke")
        outsider = persistent_lab(tmp_path)  # built, never started: an operator's one-off script
        assert outsider.estop.engaged
        with pytest.raises(ConfigurationError) as caught:
            await outsider.reset_emergency_stop(operator="kim")
        assert f"pid {os.getpid()}" in caught.value.message
        assert latch_file(tmp_path)["engaged"] is True
        assert running.estop.engaged
        await outsider.close()
    # With nobody operating the lab, the same script may reset it - under the lock, for that moment.
    outsider = persistent_lab(tmp_path)
    await outsider.reset_emergency_stop(operator="kim")
    await outsider.close()
    assert latch_file(tmp_path) == {"engaged": False}
    async with persistent_lab(tmp_path) as free:  # the lock was given back
        assert not free.estop.engaged


# ---------------------------------------------------------------------------
# Decision 12 (b), (c), (d): the latch file fails safe, is always there, and no release goes unrecorded


@pytest.mark.parametrize(
    "content",
    [
        b"[]",
        b"null",
        b"\xff\xfe{",
        b"",
        b'{"engaged": tru',
        b'{"engaged": "false"}',
        b'{"engaged": 0}',
        b'{"reason": "no word about the latch itself"}',
        b'"engaged"',
        b"7",
    ],
    ids=repr,
)
async def test_a_latch_file_that_cannot_be_understood_means_engaged(tmp_path: Path, content: bytes) -> None:
    lab = persistent_lab(tmp_path)
    async with lab:
        await lab.emergency_stop("smoke from the shaker")
    (tmp_path / "estop.json").write_bytes(content)
    again = persistent_lab(tmp_path)  # before the fix: AttributeError or UnicodeDecodeError for some
    assert again.estop.engaged
    assert again.estop.reason == "emergency-stop state file is unreadable"
    async with again:
        with pytest.raises(EmergencyStopActiveError):
            await again.execute("hs_1", "set_target_temperature", {"temperature_c": 80})
        assert again.status()["emergency_stop"]["engaged"] is True
        await again.reset_emergency_stop(operator="pat", note="checked the file and the lab")
        assert latch_file(tmp_path) == {"engaged": False}


async def test_a_latch_file_that_is_not_a_file_means_engaged(tmp_path: Path) -> None:
    (tmp_path / "estop.json").mkdir()
    lab = persistent_lab(tmp_path)
    assert lab.estop.engaged
    assert lab.estop.reason == "emergency-stop state file is unreadable"


@pytest.mark.skipif(sys.platform == "win32", reason="named pipes and /dev/zero are POSIX")
@pytest.mark.parametrize("kind", ["named pipe", "endless device", "huge file"])
def test_a_latch_file_that_would_block_or_never_end_means_engaged(tmp_path: Path, kind: str) -> None:
    # Found in verification: reading the file whole hung the lab where it must come up stopped
    # (a named pipe blocks until somebody writes to it; /dev/zero never ends).
    path = tmp_path / "estop.json"
    if kind == "named pipe":
        os.mkfifo(path)
    elif kind == "endless device":
        path.symlink_to("/dev/zero")
    else:
        path.write_bytes(b'{"engaged": false}' + b" " * 1_000_000)
    # In a process of its own, so that a read that never ends fails this test, not the suite.
    probe = textwrap.dedent(
        """
        import os, resource, sys, threading, time

        LIMIT = 1 << 30
        try:
            resource.setrlimit(resource.RLIMIT_AS, (LIMIT, LIMIT))
        except ValueError:
            pass  # macOS refuses an address-space limit; the watch below does the job there

        def watch():
            # Peak memory in use: ru_maxrss counts bytes on macOS, kilobytes elsewhere.
            unit = 1 if sys.platform == "darwin" else 1024
            while resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * unit < LIMIT:
                time.sleep(0.01)
            print("the probe took more than 1 GiB of memory", file=sys.stderr, flush=True)
            os._exit(3)

        threading.Thread(target=watch, daemon=True).start()
        from labmux.safety.estop import EmergencyStop as E

        e = E(sys.argv[1])
        print(e.engaged, e.reason)
        """
    )
    try:  # with a memory limit: before the fix, reading /dev/zero took all there was
        done = subprocess.run(
            [sys.executable, "-c", probe, str(path)], capture_output=True, text=True, timeout=30
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"reading a latch file that is a {kind} did not end")
    assert done.stdout.strip() == "True emergency-stop state file is unreadable", done.stderr


def test_only_an_explicit_false_releases(tmp_path: Path) -> None:
    path = tmp_path / "estop.json"
    path.write_text('{"engaged": false}')
    assert not EmergencyStop(path).engaged
    path.write_text('{"engaged": true, "reason": "smoke", "engaged_by": "pat", "engaged_at": "yesterday"}')
    latch = EmergencyStop(path)
    assert latch.engaged and latch.reason == "smoke" and latch.engaged_by == "pat"
    assert latch.engaged_at is None  # not a time: left out rather than passed on
    assert latch.to_dict()["engaged"] is True
    for odd in ("1" + "0" * 400, "1e999", "NaN", "true", "[1]"):
        path.write_text('{"engaged": true, "reason": ' + json.dumps("x" * 5000) + f', "engaged_at": {odd}}}')
        latch = EmergencyStop(path)
        assert latch.engaged and latch.engaged_at is None and len(latch.reason) == 500


async def test_deleting_the_latch_file_does_not_release_the_latch(tmp_path: Path) -> None:
    lab = persistent_lab(tmp_path)
    async with lab:
        await lab.emergency_stop("smoke from the shaker", ctx=CallContext(actor="model"))
    (tmp_path / "estop.json").unlink()  # "it was stuck, so I deleted the file"
    again = persistent_lab(tmp_path)
    assert again.estop.engaged  # before the fix: released, without a word in the log
    assert again.estop.reason.startswith("latch file missing; restored from the audit log")
    assert "smoke from the shaker" in again.estop.reason
    assert again.estop.engaged_by == "model"
    assert any("estop.json" in warning and "missing" in warning for warning in again.warnings)
    async with again:
        with pytest.raises(EmergencyStopActiveError):
            await again.execute("hs_1", "set_target_temperature", {"temperature_c": 80})
        assert latch_file(tmp_path)["engaged"] is True  # and the file is back
        assert len([w for w in again.warnings if "estop.json" in w]) == 1
        await again.reset_emergency_stop(operator="pat")
        job = await again.execute("hs_1", "set_target_temperature", {"temperature_c": 80})
        await job.wait(10)
        assert job.state.value == "succeeded"
    names = [json.loads(line)["event"] for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert names.index("estop.reset") < names.index("command.succeeded")
    assert verify_audit_file(tmp_path / "audit.jsonl").ok


async def test_a_latch_file_that_is_missing_after_a_reset_is_reported_and_releases_nothing_new(
    tmp_path: Path,
) -> None:
    lab = persistent_lab(tmp_path)
    async with lab:
        await lab.emergency_stop("smoke")
        await lab.reset_emergency_stop(operator="pat")
    (tmp_path / "estop.json").unlink()
    again = persistent_lab(tmp_path)
    assert not again.estop.engaged  # the newest word in the log is the reset
    assert any("estop.json" in warning and "missing" in warning for warning in again.warnings)
    async with again:
        assert latch_file(tmp_path) == {"engaged": False}


async def test_a_latch_file_rewritten_to_released_does_not_release_the_latch(tmp_path: Path) -> None:
    lab = persistent_lab(tmp_path)
    async with lab:
        await lab.emergency_stop("smoke from the shaker", ctx=CallContext(actor="model"))
    (tmp_path / "estop.json").write_text('{"engaged": false}')  # the same as deleting it, only quieter
    again = persistent_lab(tmp_path)
    assert again.estop.engaged  # before: released, with no estop.reset anywhere
    assert again.estop.reason.startswith("latch file says released; restored from the audit log")
    assert "smoke from the shaker" in again.estop.reason and again.estop.engaged_by == "model"
    assert any("says that the emergency stop is released" in warning for warning in again.warnings)
    async with again:
        with pytest.raises(EmergencyStopActiveError):
            await again.execute("hs_1", "set_target_temperature", {"temperature_c": 80})
        assert latch_file(tmp_path)["engaged"] is True
        await again.reset_emergency_stop(operator="pat")
    assert not persistent_lab(tmp_path).estop.engaged  # the reset is in the log: released for good
    assert persistent_lab(tmp_path).warnings == []


def unwritable_latch_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing about estop.json can be written, as on a read-only file system.

    Replacing it, writing over it in place and emptying it all fail: an engaged
    latch tries each of them (see EmergencyStop._save).
    """
    real_replace, real_open, real_truncate = os.replace, os.open, os.truncate

    def refuse() -> None:
        raise OSError(30, "Read-only file system")

    def replace(source: Any, target: Any) -> None:
        if str(target).endswith("estop.json"):
            refuse()
        real_replace(source, target)

    def open_(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if str(path).endswith("estop.json") and flags & (os.O_WRONLY | os.O_RDWR):
            refuse()
        return real_open(path, flags, *args, **kwargs)

    def truncate(path: Any, length: int) -> None:
        if str(path).endswith("estop.json"):
            refuse()
        real_truncate(path, length)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(os, "open", open_)
    monkeypatch.setattr(os, "truncate", truncate)


async def test_a_stop_that_could_not_be_saved_to_its_file_survives_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = persistent_lab(tmp_path)
    async with lab:
        with monkeypatch.context() as patch:
            unwritable_latch_file(patch)
            summary = await lab.emergency_stop("smoke")
        assert "will not survive a restart" in summary["emergency_stop"]["warning"]
    assert latch_file(tmp_path) == {"engaged": False}  # the file never heard of the stop
    again = persistent_lab(tmp_path)
    assert again.estop.engaged  # but the log did
    async with again:
        assert latch_file(tmp_path)["engaged"] is True


async def test_a_reset_that_failed_is_not_taken_for_a_release_when_the_file_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = persistent_lab(tmp_path)
    async with lab:
        await lab.emergency_stop("smoke")
        with monkeypatch.context() as patch:
            unwritable_latch_file(patch)
            with pytest.raises(LabmuxError):
                await lab.reset_emergency_stop(operator="kim")
    (tmp_path / "estop.json").unlink()
    again = persistent_lab(tmp_path)  # the newest word in the log is estop.reset_failed
    assert again.estop.engaged
    assert again.estop.reason == "latch file missing; restored from the audit log: its last reset failed"


async def test_the_latch_file_is_always_kept(tmp_path: Path) -> None:
    lab = persistent_lab(tmp_path)
    assert lab.warnings == []  # a first start: nothing is missing
    assert not (tmp_path / "estop.json").exists()  # building a lab writes nothing
    async with lab:
        assert latch_file(tmp_path) == {"engaged": False}
        await lab.emergency_stop("smoke")
        assert latch_file(tmp_path)["engaged"] is True
        await lab.reset_emergency_stop(operator="pat")
        assert latch_file(tmp_path) == {"engaged": False}
    assert persistent_lab(tmp_path).warnings == []


class Watching(AuditLog):
    """An audit log that notes the state of the latch at the moment a record is written."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.lab: Lab | None = None
        self.broken = False
        self.seen: dict[str, bool] = {}

    def record(self, event: str, **fields: Any) -> dict[str, Any]:
        if self.lab is not None:
            self.seen[event] = self.lab.estop.engaged
        if self.broken:
            raise OSError(28, "No space left on device")
        return super().record(event, **fields)


async def test_the_reset_is_recorded_before_the_latch_is_released() -> None:
    audit = Watching(None)
    lab = make_lab(audit=audit)
    audit.lab = lab
    async with lab:
        await lab.emergency_stop("x")
        await lab.reset_emergency_stop(operator="kim", note="all clear")
        assert audit.seen["estop.reset"] is True  # written while the latch still held
        assert not lab.estop.engaged
        record = next(r for r in audit.recent() if r["event"] == "estop.reset")
        assert record["actor"] == "kim" and record["note"] == "all clear"


async def test_a_reset_that_cannot_be_recorded_does_not_release_the_latch(tmp_path: Path) -> None:
    audit = Watching(None)
    lab = make_lab(audit=audit, state_dir=tmp_path)
    async with lab:
        await lab.emergency_stop("x")
        audit.broken = True
        with pytest.raises(AuditError) as caught:
            await lab.reset_emergency_stop(operator="kim")
        audit.broken = False
        assert "stays engaged" in caught.value.message and caught.value.hint
        assert lab.estop.engaged  # before the fix: released, and no estop.reset anywhere
        assert latch_file(tmp_path)["engaged"] is True
        assert not any(r["event"] == "estop.reset" for r in audit.recent())
        await lab.reset_emergency_stop(operator="kim")  # with the log working again it goes through
        assert not lab.estop.engaged


async def test_a_reset_that_cannot_be_saved_does_not_release_the_latch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = persistent_lab(tmp_path)
    async with lab:
        await lab.emergency_stop("x")
        real_replace = os.replace

        def replace(source: Any, target: Any) -> None:
            if str(target).endswith("estop.json"):
                raise OSError(30, "Read-only file system")
            real_replace(source, target)

        monkeypatch.setattr(os, "replace", replace)
        with pytest.raises(LabmuxError) as caught:
            await lab.reset_emergency_stop(operator="kim")
        assert "stays engaged" in caught.value.message and caught.value.hint
        assert lab.estop.engaged
        assert latch_file(tmp_path)["engaged"] is True
        monkeypatch.setattr(os, "replace", real_replace)
        events = [record["event"] for record in lab.audit.recent()]
        assert events[-2:] == ["estop.reset", "estop.reset_failed"]  # the log says what became of it
        await lab.reset_emergency_stop(operator="kim")
        assert not lab.estop.engaged and latch_file(tmp_path) == {"engaged": False}
