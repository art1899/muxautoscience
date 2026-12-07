"""The coarse-timer mode of the test suite (tests/coarse_timers.py, LABMUX_COARSE_TIMERS).

None of these tests depends on how quickly the computer runs: they check the
arithmetic as arithmetic, and of real waits only what a coarse timer
guarantees - that a timer never ends before its tick - or that input and
output wake the loop long before a tick far in the future.
"""

from __future__ import annotations

import asyncio
import math
import os
import socket
import sys
import threading
import time
from typing import Any

import pytest

import coarse_timers
from conftest import backend

pytestmark = pytest.mark.anyio


def test_unset_or_empty_the_suite_runs_on_plain_asyncio() -> None:
    assert coarse_timers.tick_from({}) is None
    assert coarse_timers.tick_from({coarse_timers.VARIABLE: ""}) is None
    assert coarse_timers.tick_from({coarse_timers.VARIABLE: "  "}) is None
    assert coarse_timers.anyio_backend({}) == "asyncio"


def test_set_the_backend_is_asyncio_with_a_loop_whose_selector_is_coarse() -> None:
    # As on Linux and macOS, also when this runs on Windows (where the setting itself is refused).
    name, options = coarse_timers.anyio_backend({coarse_timers.VARIABLE: "0.05"}, platform="linux")
    assert name == "asyncio"
    assert set(options) == {"loop_factory"}
    loop = options["loop_factory"]()
    try:
        assert isinstance(loop, asyncio.SelectorEventLoop)
        selector = loop._selector  # type: ignore[attr-defined]
        assert isinstance(selector, coarse_timers.CoarseSelector)
        assert selector.tick == 0.05
    finally:
        loop.close()


async def test_the_fixture_follows_the_variable_of_this_run(anyio_backend: Any) -> None:
    """With the variable unset nothing changes; set, this very test runs on a coarse loop."""
    selector = getattr(asyncio.get_running_loop(), "_selector", None)
    if coarse_timers.tick_from(os.environ) is None:
        assert anyio_backend == "asyncio"
        assert not isinstance(selector, coarse_timers.CoarseSelector)
    else:
        assert anyio_backend[0] == "asyncio"
        assert isinstance(selector, coarse_timers.CoarseSelector)
        assert selector.tick == coarse_timers.tick_from(os.environ)
    # A module that widens the fixture's scope (tests/test_driver_sila2.py) takes the same switch.
    assert type(backend()) is type(anyio_backend)


@pytest.mark.parametrize("value", ["0.05", "0.015625", "1", " 0.1 "])
def test_a_tick_in_seconds(value: str) -> None:
    assert coarse_timers.tick_from({coarse_timers.VARIABLE: value}, platform="linux") == float(value)


@pytest.mark.parametrize("value", ["0", "-0.05", "nan", "inf", "2", "50ms", "fast"])
def test_a_value_that_is_not_a_usable_tick_is_refused(value: str) -> None:
    with pytest.raises(ValueError, match="must be a tick in seconds"):
        coarse_timers.tick_from({coarse_timers.VARIABLE: value}, platform="linux")


def test_on_windows_the_mode_is_refused_with_the_reason() -> None:
    with pytest.raises(ValueError, match="coarse already.*no selector to stretch"):
        coarse_timers.tick_from({coarse_timers.VARIABLE: "0.05"}, platform="win32")
    # Unset, Windows runs the suite as before.
    assert coarse_timers.tick_from({}, platform="win32") is None
    assert coarse_timers.anyio_backend({}, platform="win32") == "asyncio"


#: A tick that binary floating point holds exactly, so that "exactly on a tick" means exactly.
TICK = 1 / 16


@pytest.mark.parametrize(
    ("timeout", "now", "expected"),
    [
        (0.001, 10.0, TICK),  # due just after a tick: to the next one
        (TICK, 10.0, TICK),  # due exactly on a tick: as it is
        (0.03125, 10.03125, 0.03125),  # likewise from between two ticks
        (TICK + 0.001, 10.0, 2 * TICK),  # due just after the next tick: to the one after
        (0.1, 10.03125, 0.15625),  # longer than a tick: to the first tick at or after it
    ],
)
def test_a_positive_timeout_ends_on_the_first_tick_at_or_after_it(
    timeout: float, now: float, expected: float
) -> None:
    got = coarse_timers.stretched(timeout, now, TICK)
    assert got == pytest.approx(expected, abs=1e-12)
    assert got is not None and got >= timeout
    assert math.remainder(now + got, TICK) == pytest.approx(0, abs=1e-12)


@pytest.mark.parametrize("timeout", [None, 0, 0.0, -1.0])
def test_waiting_for_input_only_or_only_looking_is_left_alone(timeout: float | None) -> None:
    assert coarse_timers.stretched(timeout, 10.012, TICK) == timeout


@pytest.mark.skipif(sys.platform == "win32", reason="the mode is for Linux and macOS")
def test_a_short_sleep_lasts_until_the_next_tick() -> None:
    """asyncio.sleep(0.001) on a 50 ms tick ends on the first tick after it was due, never before."""
    tick = 0.05
    loop = coarse_timers.new_event_loop(tick)

    async def sleep() -> tuple[float, float]:
        before = time.monotonic()
        await asyncio.sleep(0.001)
        return before, time.monotonic()

    try:
        for _ in range(3):
            before, after = loop.run_until_complete(sleep())
            # The timer was due at before + 1 ms at the earliest; its tick is the first one after
            # that.  A busy computer can only make the wake-up later.
            first_tick = math.ceil((before + 0.001) / tick) * tick
            assert after >= first_tick - 1e-6, (before, after, first_tick)
    finally:
        loop.close()


@pytest.mark.skipif(sys.platform == "win32", reason="the mode is for Linux and macOS")
def test_input_wakes_the_loop_at_once_even_with_a_timer_due_on_a_far_tick() -> None:
    """A tick of 1 s, a timer due within it, and bytes that arrive meanwhile: they are read at once.

    If input waited for the tick, reading would take the whole second; the
    bound is half of it, far above how long reading a ready socket takes.
    """
    loop = coarse_timers.new_event_loop(1.0)
    ours, theirs = socket.socketpair()

    async def read() -> float:
        arrived = loop.create_future()
        loop.add_reader(ours.fileno(), lambda: arrived.done() or arrived.set_result(ours.recv(10)))
        loop.call_later(0.9, lambda: None)  # what the loop sleeps towards: a tick up to 1 s away
        threading.Timer(0.001, theirs.send, args=(b"x",)).start()
        sent = time.monotonic()
        assert await arrived == b"x"
        return time.monotonic() - sent

    try:
        assert loop.run_until_complete(read()) < 0.5
    finally:
        loop.close()
        ours.close()
        theirs.close()
