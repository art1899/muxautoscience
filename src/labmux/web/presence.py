"""Who is watching: when the console counts as attached, and when nobody is there any more.

An approval request that needs an operator should wait only if an operator
can see it.  The lab's approval broker therefore knows which out-of-band
channels are listening (``ApprovalBroker.attach_channel``), and a request
that has nobody to ask fails at once with "no console is attached" instead of
waiting five minutes for nobody.

For the console, "listening" means: a signed-in page has the event stream
(``GET /api/events``) open.  This module turns the opening and closing of
those streams into two facts:

* **attached** - at least one stream is open, or the last one closed less
  than ``grace_s`` ago (a page that reloads is not an operator who left).
  While attached, the console holds its channel at the broker; when the grace
  period runs out, the channel is detached.
* **unattended** - no stream has been open for ``unattended_s``.  A chat is a
  conversation with a person; when the person has gone, the model stops
  taking new actions: the console interrupts the running chat turns
  (``on_unattended``) and starts no new one.  Jobs that are already running
  belong to the lab and go on.

Time comes from an injected clock and an injected sleep, so the tests decide
when ten seconds have passed.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable, Iterator

from labmux.safety.approval import ApprovalBroker

__all__ = ["CHANNEL", "Presence"]

log = logging.getLogger(__name__)

#: The name under which the console attaches to the approval broker, and the
#: channel recorded with every decision made in it.
CHANNEL = "console"


class Presence:
    """Counts open event streams and keeps the approval channel in step with them.

    :param approvals: the lab's approval broker.
    :param grace_s: how long after the last stream closes the console still counts as attached.
    :param unattended_s: after this long without a stream, ``on_unattended`` is called.
    :param on_unattended: called once each time the console becomes unattended,
        with the number of seconds nobody has been watching.
    :param on_change: called with ``True`` when the channel is attached and
        ``False`` when it is detached (the console notes both in the audit log).
    :param clock: monotonic seconds.
    :param sleep: ``asyncio.sleep`` or a stand-in.
    """

    def __init__(
        self,
        approvals: ApprovalBroker,
        *,
        grace_s: float = 10.0,
        unattended_s: float = 30.0,
        on_unattended: Callable[[float], None] | None = None,
        on_change: Callable[[bool], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._approvals = approvals
        self.grace_s = max(0.0, grace_s)
        self.unattended_s = max(0.0, unattended_s)
        self._on_unattended = on_unattended
        self._on_change = on_change
        self._clock = clock
        self._sleep = sleep
        self._watchers = 0
        self._detach: Callable[[], None] | None = None
        #: When the last watcher left; before the first one arrives, when this object was made.
        self._idle_since = clock()
        self._timer: asyncio.Task[None] | None = None
        self._closed = False

    # -- what is the case ---------------------------------------------------------------------------

    @property
    def watchers(self) -> int:
        """How many event streams are open right now."""
        return self._watchers

    @property
    def attached(self) -> bool:
        """Is the console's channel attached to the approval broker?"""
        return self._detach is not None

    @property
    def idle_s(self) -> float:
        """For how long nobody has been watching (``0.0`` while somebody is)."""
        return 0.0 if self._watchers else max(0.0, self._clock() - self._idle_since)

    @property
    def unattended(self) -> bool:
        """Has nobody been watching for ``unattended_s`` or longer?"""
        return self._watchers == 0 and self._clock() - self._idle_since >= self.unattended_s

    # -- streams come and go ------------------------------------------------------------------------

    def enter(self) -> None:
        """An authenticated event stream has opened."""
        if self._closed:
            return
        self._watchers += 1
        self._cancel_timer()
        if self._detach is None:
            self._detach = self._approvals.attach_channel(CHANNEL)
            self._changed(True)

    def leave(self) -> None:
        """An event stream has closed."""
        if self._watchers == 0:
            return
        self._watchers -= 1
        if self._watchers == 0 and not self._closed:
            self._idle_since = self._clock()
            self._start_timer()

    @contextlib.contextmanager
    def watching(self) -> Iterator[None]:
        """Count one watcher for the duration of the block."""
        self.enter()
        try:
            yield
        finally:
            self.leave()

    def arm(self) -> None:
        """Make sure the clock is running against an empty room.

        Called when something starts that must not go on unwatched (a chat
        turn): if nobody is watching, and no stream ever was, the countdown
        to ``on_unattended`` starts from when this object was made.
        """
        if not self._closed and self._watchers == 0 and (self._timer is None or self._timer.done()):
            self._start_timer()

    async def close(self) -> None:
        """Stop the clock and detach the channel.  Safe to call twice."""
        self._closed = True
        timer, self._timer = self._timer, None
        if timer is not None and not timer.done():
            timer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await timer
        self._watchers = 0
        self._detach_now()

    # -- the clock against an empty room ------------------------------------------------------------

    def _start_timer(self) -> None:
        self._cancel_timer()
        self._timer = asyncio.get_running_loop().create_task(
            self._lapse(self._idle_since), name="labmux:console-presence"
        )

    def _cancel_timer(self) -> None:
        timer, self._timer = self._timer, None
        if timer is not None and not timer.done():
            timer.cancel()

    async def _lapse(self, since: float) -> None:
        deadlines = sorted(
            [(since + self.grace_s, self._detach_now), (since + self.unattended_s, self._nobody_there)],
            key=lambda entry: entry[0],
        )
        for deadline, act in deadlines:
            delay = deadline - self._clock()
            if delay > 0:
                await self._sleep(delay)
            if self._closed or self._watchers > 0 or self._idle_since != since:
                return  # somebody came back; enter() normally cancels this task first
            act()

    def _detach_now(self) -> None:
        detach, self._detach = self._detach, None
        if detach is not None:
            detach()
            self._changed(False)

    def _nobody_there(self) -> None:
        if self._on_unattended is None:
            return
        try:
            self._on_unattended(self.idle_s)
        except Exception:
            log.exception("could not act on the console being unattended")

    def _changed(self, attached: bool) -> None:
        if self._on_change is None:
            return
        try:
            self._on_change(attached)
        except Exception:
            log.exception("could not note that the console was %s", "attached" if attached else "detached")
