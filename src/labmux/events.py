"""A small in-process event bus.

The lab publishes what happens - jobs changing state, approvals being asked
for, an emergency stop - and front ends (the terminal chat, the web console,
tests) subscribe.  Publishing never blocks and never fails because of a slow
or broken subscriber: hardware control must not wait on a web page.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import itertools
import logging
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

__all__ = ["Event", "EventBus", "Subscription"]

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Event:
    """One thing that happened in the lab, as front ends receive it: a type, data and a sequence number."""

    #: Dotted name, e.g. ``job.updated``, ``approval.requested``, ``estop.engaged``.
    type: str
    data: dict[str, Any]
    seq: int
    #: Wall-clock time (seconds since the epoch).
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type, "seq": self.seq, "ts": self.ts, "data": self.data}


#: Put into a subscription's queue when the bus closes it.
_END = object()


class Subscription:
    """An async iterator over events; use as a context manager to unsubscribe.

    It ends when the bus is closed (:meth:`EventBus.close`, when the lab
    closes): iteration stops, and :meth:`get` returns ``None`` at once from
    then on - check :attr:`ended` to tell that from a time-out.
    """

    def __init__(self, bus: EventBus, maxsize: int) -> None:
        self._bus = bus
        self._queue: asyncio.Queue[Event | object] = asyncio.Queue(maxsize=maxsize + 1)
        self._maxsize = maxsize
        #: Events discarded because this subscriber fell behind.
        self.dropped = 0
        #: ``True`` once the bus has ended this subscription.
        self.ended = False

    def _offer(self, event: Event) -> None:
        if self.ended:
            return
        if self._queue.qsize() >= self._maxsize:
            with contextlib.suppress(asyncio.QueueEmpty):
                self._queue.get_nowait()
            self.dropped += 1
        self._queue.put_nowait(event)

    def _end(self) -> None:
        if not self.ended:
            self.ended = True
            self._queue.put_nowait(_END)  # the queue keeps one place free for this

    def __aiter__(self) -> AsyncIterator[Event]:
        return self

    async def __anext__(self) -> Event:
        event = await self.get()
        if event is None:
            raise StopAsyncIteration
        return event

    async def get(self, timeout_s: float | None = None) -> Event | None:
        """Next event, or ``None`` if none arrives within ``timeout_s`` or the subscription has ended."""
        if self.ended and self._queue.empty():
            return None
        try:
            async with asyncio.timeout(timeout_s):
                item = await self._queue.get()
        except TimeoutError:
            return None
        if item is _END:
            self._queue.put_nowait(_END)  # stays ended for whoever asks next
            return None
        assert isinstance(item, Event)
        return item

    def close(self) -> None:
        self._bus._subscriptions.discard(self)

    def __enter__(self) -> Subscription:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class EventBus:
    """Hands every event of the lab to its subscribers (queues) and listeners (callbacks).

    Publishing never blocks: a subscriber that falls behind loses its oldest
    events, so a slow front end cannot hold up the lab.
    """

    def __init__(self) -> None:
        self._subscriptions: set[Subscription] = set()
        self._listeners: list[Callable[[Event], None]] = []
        self._seq = itertools.count(1)

    def subscribe(self, *, maxsize: int = 1000) -> Subscription:
        """Start receiving events.  A subscriber that falls behind loses the oldest."""
        subscription = Subscription(self, maxsize)
        self._subscriptions.add(subscription)
        return subscription

    def add_listener(self, callback: Callable[[Event], None]) -> Callable[[], None]:
        """Call ``callback`` synchronously for every event; returns an unsubscribe function."""
        self._listeners.append(callback)

        def remove() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(callback)

        return remove

    def close(self) -> None:
        """End every subscription: iteration stops and ``get()`` returns ``None``.

        The bus itself stays usable: a later subscription (a lab that is
        started again) receives what is published after it.
        """
        for subscription in list(self._subscriptions):
            subscription._end()
        self._subscriptions.clear()

    def publish(self, type: str, data: dict[str, Any] | None = None) -> Event:
        """Publish an event.  ``data`` is copied deeply: no listener sees or changes live state."""
        event = Event(type=type, data=_copied(data), seq=next(self._seq))
        for listener in list(self._listeners):
            try:
                listener(event)
            except Exception:
                log.exception("event listener failed for %s", type)
        for subscription in list(self._subscriptions):
            subscription._offer(event)
        return event


def _copied(data: dict[str, Any] | None) -> dict[str, Any]:
    """A deep copy of an event's payload; what cannot be copied is kept as it is."""
    try:
        return copy.deepcopy(dict(data or {}))
    except Exception:
        return dict(data or {})
