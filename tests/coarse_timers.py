"""Coarse event-loop timers: find the tests that need a timer to fire on time.

On Windows a wait with a timeout ends on a tick of the system timer - 64 a
second, 15.625 ms apart - unless the process asks for a finer timer, which
Python does not.  ``asyncio.sleep(0.001)`` takes up to 15.6 ms there, and a
busy CI runner adds more.  A test that needs a timer to fire within a few
milliseconds passes on Linux and macOS and fails on Windows now and then.

The rule: no test may depend on a timer firing less than 50 ms late.  To
check it on Linux or macOS, set ``LABMUX_COARSE_TIMERS`` to a tick in seconds::

    LABMUX_COARSE_TIMERS=0.05 python -m pytest tests -q

``tests/conftest.py`` then gives anyio's asyncio backend an event loop whose
selector stretches every positive timeout to the next multiple of the tick,
as Windows does with its own tick.  Input and output still wake the loop at
once, as there.

What this emulates, and what it does not.  Only the timers of the event loop
that runs the tests are coarse: ``asyncio.sleep``, ``loop.call_later``,
``asyncio.timeout``, anyio's ``fail_after`` / ``move_on_after`` and every
wait with a timeout inside that loop end on a tick.  It is not Windows: it
does not slow down ``time.sleep``, threads (``anyio.to_thread``, a blocking
serial or VISA call), other event loops a test starts itself (``asyncio.run``
in a thread, a server in its own thread), or subprocesses, and it does not
emulate the proactor event loop, Windows sockets or anything else about
Windows.  A larger tick than Windows' (0.05 s rather than 1/64 s) makes a
test that depends on timer luck fail nearly every time instead of one run in
five.

On Windows itself the setting is refused: its timers are coarse already, and
its default event loop (the proactor) has no selector to stretch.
"""

from __future__ import annotations

import asyncio
import functools
import math
import selectors
import sys
import time
from collections.abc import Callable, Mapping
from typing import Any

#: The environment variable that switches the mode on: a tick in seconds, such as 0.05.
VARIABLE = "LABMUX_COARSE_TIMERS"
#: The tick of a Windows system timer that nobody asked to make finer.
WINDOWS_TICK_S = 1 / 64
#: Longer ticks than this are surely a mistake (and would make the suite take hours).
LONGEST_TICK_S = 1.0


def tick_from(environ: Mapping[str, str], platform: str = sys.platform) -> float | None:
    """The tick that ``environ`` asks for, or ``None`` when the mode is off (unset or empty).

    :raises ValueError: with a message for the person who set it - not a
        number, not above 0 or above :data:`LONGEST_TICK_S`, or on Windows.
    """
    text = environ.get(VARIABLE, "").strip()
    if not text:
        return None
    if platform == "win32":
        raise ValueError(
            f"{VARIABLE} emulates Windows' coarse timers on Linux and macOS; on Windows the timers are "
            "coarse already, and the default event loop (the proactor) has no selector to stretch. "
            f"Unset {VARIABLE} to run the tests here."
        )
    try:
        tick = float(text)
    except ValueError:
        tick = math.nan
    if not 0 < tick <= LONGEST_TICK_S:  # also false for nan
        raise ValueError(
            f"{VARIABLE} must be a tick in seconds above 0 and at most {LONGEST_TICK_S:g} "
            f"(for example 0.05, or {WINDOWS_TICK_S} as on Windows), not {text!r}"
        )
    return tick


def stretched(timeout: float | None, now: float, tick: float) -> float | None:
    """``timeout`` stretched so that the wait ends on the first tick at or after ``now + timeout``.

    ``None`` (wait for input or output only) and ``0`` or less (only look) stay
    as they are.  Ticks are multiples of ``tick`` on the ``time.monotonic``
    clock, which is the event loop's clock too.
    """
    if timeout is None or timeout <= 0:
        return timeout
    return max(math.ceil((now + timeout) / tick) * tick - now, timeout)


class CoarseSelector(selectors.DefaultSelector):
    """The platform's default selector, except that every positive timeout ends on a tick."""

    def __init__(self, tick: float) -> None:
        super().__init__()
        #: Seconds between two ticks.
        self.tick = tick

    def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
        """Wait as the default selector does, until the first tick after ``timeout`` at the earliest."""
        return super().select(stretched(timeout, time.monotonic(), self.tick))


def new_event_loop(tick: float) -> asyncio.AbstractEventLoop:
    """A selector event loop whose timers end on multiples of ``tick`` seconds."""
    return asyncio.SelectorEventLoop(CoarseSelector(tick))


def anyio_backend(
    environ: Mapping[str, str], platform: str = sys.platform
) -> str | tuple[str, dict[str, Any]]:
    """What the ``anyio_backend`` fixture returns: plain asyncio, or asyncio with coarse timers.

    anyio's asyncio backend takes a ``loop_factory`` option (anyio 4.0 and
    later), so no event loop policy is needed - those are deprecated from
    Python 3.14.
    """
    tick = tick_from(environ, platform)
    if tick is None:
        return "asyncio"
    factory: Callable[[], asyncio.AbstractEventLoop] = functools.partial(new_event_loop, tick)
    return ("asyncio", {"loop_factory": factory})
