"""Transport base classes.

A transport is the pipe between a driver and its instrument.  Drivers never
open sockets or serial ports themselves: they are handed a transport, which
means the same driver code runs over RS-232, over a serial-to-Ethernet
converter, or against an emulator in a test.

Two shapes exist:

* :class:`StreamTransport` - an ordered stream of bytes (serial, TCP, VISA,
  emulators).  Offers byte-level and line-oriented text exchanges.
* ``HttpTransport`` (:mod:`labmux.transports.http`) - request / response.

A transport may be shared by several devices - an RS-485 bus, a multi-channel
controller - so every exchange takes the transport's lock, and opening is
reference-counted.  The lock belongs to the exchange, not to a task: what a
driver starts inside ``async with transport.exclusive():`` - a shielded
stop, a ``gather``, ``wait_for``, the clean-up of ``run_for`` - is part of
the exchange and uses the transport; everything else waits, at most as long
as the operation's own time limit ("transport busy").  The locks belong to
the event loop that uses them: a transport object may be used in one event
loop after another.

A stream has no notion of which reply belongs to which request: the driver
pairs them by order.  That order is lost the moment a request is given up -
its time limit expired, its task was cancelled - because the instrument
answers it all the same, a little later, and the next request would be handed
that answer.  :class:`StreamTransport` therefore remembers that an exchange
was cut short and *resynchronises* before it writes again: it reads and
discards until the line has been silent for a while (see
:meth:`StreamTransport._resync`).  The request that comes first after a
timeout is very often the ``stop()`` that labmux sends itself, and what the
instrument says to that must not be another command's reply.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import contextvars
import inspect
import logging
import math
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import Any, ClassVar, Self

from labmux.errors import CommandTimeoutError, CommunicationError, ConfigurationError, LabmuxError

__all__ = ["BaseTransport", "StreamTransport", "excerpt", "settings_named"]

log = logging.getLogger(__name__)

_NOT_RESYNCHRONISED = (
    "nothing was sent, because the transport could not be resynchronised after an exchange that was cut short"
)
_CHECK = "Check the instrument and its connection, then reconnect the device."
#: The most bytes a resynchronisation keeps an account of (see
#: :meth:`StreamTransport.dropped_in_resync`); one that drops more reports that it cannot tell.
DROPPED_KEPT_MAX = 4096
#: How much of what an instrument sent is quoted in a message.
_EXCERPT_BYTES = 200


def excerpt(data: bytes | bytearray | memoryview, limit: int = _EXCERPT_BYTES) -> str:
    """Received bytes as they may appear in a message: the first ``limit``, escaped, and the length.

    What an instrument sends is quoted to help find what is wrong - wrong
    baud rate, wrong encoding - and the message goes to a model, to the
    audit log and to an operator's screen.  So it is bounded (a line of a
    megabyte must not make a megabyte of error) and escaped (``\\xNN``:
    nothing in it can act on a terminal).  Every place in the transport
    layer that puts received bytes into a message uses this.
    """
    raw = bytes(data)
    shown = repr(raw[:limit])
    if len(raw) <= limit:
        return f"{shown} ({len(raw)} bytes)"
    return f"{shown}... ({len(raw)} bytes in all; the first {limit} shown)"


class BaseTransport(ABC):
    """Lifecycle shared by every transport."""

    #: ``"stream"`` or ``"http"``; drivers declare which kind they need.
    kind: ClassVar[str] = ""
    #: ``True`` when nothing physical is on the other end (emulators).
    simulated: bool = False
    #: The name its type was given in the lab configuration (``serial``,
    #: ``./bridge.py:Bridge``); set by :mod:`labmux.config`, which builds it.
    #: ``None`` for a transport built in Python.  A driver's
    #: ``transport_types`` are checked against it (or, without it, against the
    #: names the class is registered under).
    type_name: str | None = None

    def __init__(self) -> None:
        self._users = 0
        self._lifecycle = _PerLoopLock()

    @property
    def is_open(self) -> bool:
        return self._users > 0

    async def open(self) -> None:
        """Open the connection.  Reference-counted: shared transports open once."""
        async with self._lifecycle.get():
            if self._users == 0:
                await self._open()
                self._opened()
            self._users += 1

    async def close(self) -> None:
        """Release one reference; the connection closes when the last user leaves."""
        async with self._lifecycle.get():
            if self._users == 0:
                return
            self._users -= 1
            if self._users == 0:
                await self._close()

    @abstractmethod
    async def _open(self) -> None: ...

    @abstractmethod
    async def _close(self) -> None: ...

    def _opened(self) -> None:
        """Called when the connection has been opened anew (not for a further user of an open one)."""
        return

    def describe(self) -> dict[str, Any]:
        """Non-secret description for status displays and logs."""
        return {"type": type(self).__name__}

    @classmethod
    def from_config(cls, params: Mapping[str, Any]) -> Self:
        """Build the transport from the ``transport:`` section of a lab configuration.

        The default passes the section's keys to the constructor as keyword
        arguments, which is all most transports need.
        """
        accepted = sorted(settings_named(cls))
        takes_any = any(p.kind is p.VAR_KEYWORD for p in inspect.signature(cls.__init__).parameters.values())
        unknown = sorted(set(params) - set(accepted))
        if unknown and not takes_any:
            raise ConfigurationError(
                f"transport {cls.__name__}: unknown setting(s) {', '.join(unknown)}",
                hint=f"Accepted settings: {', '.join(accepted) or '(none)'}.",
            )
        try:
            return cls(**dict(params))
        except LabmuxError:
            raise
        except Exception as exc:  # plugin code: whatever it raises is a configuration problem
            raise ConfigurationError(
                f"transport {cls.__name__}: the settings were not accepted: {type(exc).__name__}: {exc}",
                hint=f"Accepted settings: {', '.join(accepted) or '(none)'}.",
            ) from exc


def settings_named(transport_cls: type) -> set[str]:
    """The settings a transport class takes by name.

    The keyword parameters of its constructor - and, as long as a constructor
    passes on ``**kwargs``, those of the next constructor along the MRO,
    which is where such arguments end up.
    """
    named: set[str] = set()
    keyword = (inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    for klass in transport_cls.__mro__:
        if klass is object or "__init__" not in vars(klass):
            continue
        try:
            parameters = inspect.signature(vars(klass)["__init__"]).parameters
        except (TypeError, ValueError):
            break
        named |= {name for name, p in parameters.items() if name != "self" and p.kind in keyword}
        if not any(p.kind is p.VAR_KEYWORD for p in parameters.values()):
            break
    return named


class _PerLoopLock:
    """An asyncio lock for whichever event loop is running.

    An ``asyncio.Lock`` belongs to the loop in which a task first had to wait
    for it; a transport object can outlive a loop (a script that calls
    ``asyncio.run`` once per step), so each loop gets a lock of its own.
    Whatever held the previous one ended with its loop.
    """

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = asyncio.Lock()

    def get(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop, self._lock = loop, asyncio.Lock()
        return self._lock


class _ExchangeLock:
    """The lock of a stream transport: one exchange at a time.

    Who holds the transport is recorded in a context variable, not as a task.
    Tasks created while it is held - ``asyncio.shield``, ``gather``,
    ``wait_for``, the clean-up that ``labmux.run_for`` runs in a task of its
    own - inherit the context, are part of the exchange and use the
    transport without waiting; tasks that were not started from within wait
    their turn.  Within the exchange, operations still run one at a time
    (re-entrant for the task that runs one): two of its tasks cannot
    interleave a request with the other's reply.

    Waiting is bounded: whoever does not get the transport within ``limit``
    gets :class:`~labmux.errors.CommandTimeoutError` ("transport busy")
    instead of hanging behind an exchange that does not end.  The locks are
    made anew for each event loop (see :class:`_PerLoopLock`).
    """

    def __init__(self) -> None:
        self._holder: contextvars.ContextVar[object | None] = contextvars.ContextVar(
            f"labmux_transport_{id(self):x}", default=None
        )
        self._loop: asyncio.AbstractEventLoop | None = None
        self._exchange = asyncio.Lock()
        self._step = asyncio.Lock()
        #: The exchange that holds the transport, as seen in the holder's context.
        self._token: object | None = None
        self._step_owner: asyncio.Task[Any] | None = None
        self._step_depth = 0

    def _for_this_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop = loop
            self._exchange, self._step = asyncio.Lock(), asyncio.Lock()
            self._token, self._step_owner, self._step_depth = None, None, 0

    def held_here(self) -> bool:
        """Whether the code running now is part of the exchange that holds the transport."""
        return self._token is not None and self._holder.get() is self._token

    @contextlib.asynccontextmanager
    async def take(self, limit: float, *, step: bool) -> AsyncIterator[bool]:
        """Hold the transport (and, with ``step``, the right to run one operation).

        Yields ``True`` if this call took the transport - it was not part of
        an exchange that held it already.
        """
        self._for_this_loop()
        # The locks of this loop, kept: what was taken is given back, even if the transport
        # has meanwhile moved on to another loop (a task of an old loop ended late).
        exchange, stepping = self._exchange, self._step
        task = asyncio.current_task()
        if step and task is not None and self._step_owner is task:
            # Inside an operation already (ask -> send -> write): part of it, whatever became
            # of the exchange around it - it never waits for the transport a second time.
            self._step_depth += 1
            try:
                yield False
            finally:
                self._step_depth -= 1
            return
        took = stepped = False
        try:
            async with asyncio.timeout(limit):
                if not self.held_here():
                    await exchange.acquire()
                    took = True
                if step and not (task is not None and self._step_owner is task):
                    await stepping.acquire()
                    stepped = True
        except BaseException as exc:
            if took:
                exchange.release()
            if isinstance(exc, TimeoutError):
                raise CommandTimeoutError(
                    f"transport busy for {limit:g} s: another exchange holds it",
                    hint="Another device on the same connection, or another request to this one, "
                    "kept the line. Try again; if it keeps happening, the exchange that holds it "
                    "does not end - check that device.",
                ) from None
            raise
        reset: contextvars.Token[object | None] | None = None
        token = object()
        if took:
            self._token = token
            reset = self._holder.set(token)
        if stepped:
            self._step_owner, self._step_depth = task, 1
        try:
            yield took
        finally:
            current = stepping is self._step  # else the transport has moved on to another loop
            if stepped:
                if current:
                    self._step_owner, self._step_depth = None, 0
                stepping.release()
            if took:
                if current and self._token is token:
                    self._token = None
                if reset is not None:
                    with contextlib.suppress(ValueError):  # reset in another context: nothing to undo
                        self._holder.reset(reset)
                exchange.release()


class StreamTransport(BaseTransport):
    """An ordered byte stream to an instrument.

    Subclasses implement six primitives (:meth:`_open`, :meth:`_close`,
    :meth:`_write`, :meth:`_read_until`, :meth:`_read_exactly`,
    :meth:`_discard_input`); this class adds locking, timeouts, error
    translation, resynchronisation and text conveniences.

    :param timeout_s: default time to wait for a reply.
    :param write_termination: appended to every :meth:`send` / :meth:`ask`.
    :param read_termination: marks the end of a reply line.
    :param encoding: text encoding for the string helpers.
    :param resync_settle_s: after an exchange was cut short, how long the line
        must have been silent before the next request is written.
    :param resync_timeout_s: how long to wait for that silence before giving
        up with a :class:`~labmux.errors.CommunicationError`.

    **Exchanges that are cut short.**  The transport is *out of step* when a
    reply may still arrive that nobody waits for:

    * a write ended by a timeout, a cancellation or an error after it began
      (the instrument may have the command, or part of it);
    * a read ended that way while a request was unanswered - within the same
      :meth:`exclusive` block, :meth:`ask` or :meth:`query`, or after a
      :meth:`send` that nothing has been read for since;
    * an :meth:`exclusive` block in which something was written ended with an
      exception, whatever raised it.

    A read that times out while nothing was asked (a driver listening for
    what the instrument may send by itself) is not such a case.

    Before the next write the transport then resynchronises
    (:meth:`_resync`), and it stays out of step until that has succeeded:
    while it has not, nothing is written - not a stop command either.  Reads
    are not held up - a driver that knows which reply is late may still read
    it - only writes are.  The time this takes is not part of the write's own
    time limit.

    Closing and opening the transport does not put it back into step: the
    instrument knows nothing of that, and its late reply still comes.  But on
    a connection that was opened anew the first resynchronisation may fail
    without holding up the write behind it: the driver's ``on_connect`` is
    about to bring the instrument into a known state, and it has to be able
    to write for that - to an instrument that streams data by itself, for
    one, which would otherwise never be silent enough to be told to stop.

    Resynchronising by silence cannot help against a reply that comes later
    than ``resync_settle_s`` after the line fell silent; a driver that knows
    how long its instrument can take should keep waiting for the reply it
    gave up on, as some drivers do.
    """

    kind = "stream"

    def __init__(
        self,
        *,
        timeout_s: float = 2.0,
        write_termination: str = "\n",
        read_termination: str = "\n",
        encoding: str = "ascii",
        resync_settle_s: float = 0.2,
        resync_timeout_s: float = 2.0,
    ) -> None:
        super().__init__()
        if timeout_s <= 0:
            raise ConfigurationError("transport timeout_s must be positive")
        if not read_termination:
            raise ConfigurationError("transport read_termination must not be empty")
        for name, value in (("resync_settle_s", resync_settle_s), ("resync_timeout_s", resync_timeout_s)):
            given: object = value  # a lab configuration may deliver anything
            try:
                if isinstance(given, bool) or not isinstance(given, (int, float)):
                    raise ValueError
                if not math.isfinite(given) or given <= 0:  # OverflowError: a whole number beyond floats
                    raise ValueError
            except (ValueError, OverflowError):
                shown = repr(given) if len(repr(given)) <= 40 else repr(given)[:40] + "..."
                raise ConfigurationError(
                    f"transport {name} must be a positive number of seconds, not {shown}",
                    hint="For example resync_settle_s: 0.2 and resync_timeout_s: 2.",
                ) from None
        if resync_timeout_s <= resync_settle_s:
            raise ConfigurationError(
                f"transport resync_timeout_s ({resync_timeout_s:g} s) must be longer than "
                f"resync_settle_s ({resync_settle_s:g} s)",
                hint="The line has to be silent for resync_settle_s within resync_timeout_s; "
                "the defaults are 0.2 and 2 seconds.",
            )
        self.timeout_s = timeout_s
        #: Silence that ends a resynchronisation, and the longest one may take.
        #: (Not ``settle_s``: the serial transport has a setting of that name
        #: with another meaning, the pause after opening a port.)
        self.resync_settle_s = float(resync_settle_s)
        self.resync_timeout_s = float(resync_timeout_s)
        #: Time limit of the operation in progress.  The base class enforces it
        #: by cancelling the primitive; subclasses whose backend blocks in
        #: another thread (pyserial, VISA) read it to give that call the same limit.
        self.current_timeout_s = timeout_s
        self.write_termination = write_termination
        self.read_termination = read_termination
        self.encoding = encoding
        self._io = _ExchangeLock()
        #: An exchange was cut short: resynchronise before the next write.
        self._stale = False
        #: Something was written and nothing has been read since.
        self._unanswered = False
        #: The exchange in progress (the outermost hold of the lock) has written.
        self._wrote = False
        self._resyncing = False
        #: The connection was opened out of step: its first resynchronisation may fail.
        self._lenient = False
        #: Resynchronisations begun so far, and what the latest of them threw away
        #: (see :meth:`dropped_in_resync`).
        self._resyncs = 0
        self._resync_drops: collections.deque[tuple[int, bytes | None]] = collections.deque(maxlen=8)

    def _opened(self) -> None:
        self._lenient = self._stale

    # -- primitives for subclasses --------------------------------------

    @abstractmethod
    async def _write(self, data: bytes) -> None: ...

    @abstractmethod
    async def _read_until(self, terminator: bytes) -> bytes:
        """Return bytes up to and including ``terminator``."""

    @abstractmethod
    async def _read_exactly(self, count: int) -> bytes: ...

    @abstractmethod
    async def _discard_input(self) -> bytes | None:
        """Drop every byte that has arrived and was not read, and return them.

        Required: a transport that cannot throw input away cannot be brought
        back into step after an exchange was cut short.  Must return promptly
        and must not wait for more to arrive.  Returning ``None`` means that
        the transport cannot tell what it dropped; a resynchronisation that
        used it then reports that it cannot tell either (see
        :meth:`dropped_in_resync`).
        """

    async def _resync(self) -> bytes | None:
        """Bring the line back into step after an exchange was cut short.

        The default knows nothing about the protocol: it discards what has
        arrived and reads on, a byte at a time, until nothing has come for
        ``resync_settle_s``.  It does not write.  The caller gives up on it
        after ``resync_timeout_s`` - an instrument that never stops sending
        cannot be queried reliably - with a
        :class:`~labmux.errors.CommunicationError`, which takes the device
        out of service.  Whatever this method raises is reported as one too,
        except that a :class:`~labmux.errors.CommandTimeoutError` stays one:
        that is the transport saying that it needs more time, not that the
        line is lost.  Either way nothing is written, the transport stays out
        of step, and the next write tries again.

        A transport whose ``_read_exactly`` raises :class:`NotImplementedError`
        (a line-oriented one that left it out) is listened to line by line
        instead.  That is weaker - a line still being transmitted when the
        settle period ends goes unnoticed - so implement ``_read_exactly``.

        Override it for a protocol that can do better (an echoed token, a
        sequence number, a device clear).  An override may use the transport's
        own methods (``send``, ``receive``, ...); those calls are not
        resynchronised again.  It is called with the transport held.

        It returns every byte it threw away, in the order they arrived, or
        ``None`` when it cannot tell (an override that returns nothing).  A
        driver that gave up on an answer learns from this whether the answer
        has come and gone (see :meth:`dropped_in_resync`); ``None`` tells it
        nothing, which is always safe.
        """
        dropped: bytearray | None = bytearray()
        while True:
            dropped = dropped_too(dropped, await self._discard_input())
            self.current_timeout_s = self.resync_settle_s
            try:
                async with asyncio.timeout(self.resync_settle_s):
                    dropped = dropped_too(dropped, await self._listen())
            except TimeoutError:
                # An event loop that wakes up late (on a busy computer) handles the arrival of a
                # byte and the end of the settle period in the same pass, and then the time limit
                # wins over the read that had its byte: the byte is still waiting.  Silence is a
                # settle period without a byte, so look once more before believing in it.
                waiting = await self._waiting()
                if waiting is None:
                    return None if dropped is None else bytes(dropped)  # a whole settle period without a byte
                dropped = dropped_too(dropped, waiting)

    async def _listen(self) -> bytes:
        """Wait for the next byte, or the next line where bytes cannot be read one by one; return it."""
        try:
            return await self._read_exactly(1)
        except NotImplementedError:
            return await self._read_until(self.read_termination.encode(self.encoding))

    async def _waiting(self) -> bytes | None:
        """Input that is waiting already, read by a read that completes without waiting for more.

        ``None`` when there is none.  What the read took is gone from the input.
        """
        probe = asyncio.ensure_future(self._listen())
        probe.add_done_callback(lambda task: task.cancelled() or task.exception())
        try:
            # The probe takes its first step before this task resumes; a read that finds its
            # bytes there returns in that step.
            await asyncio.sleep(0)
            if not probe.done():
                probe.cancel()  # a cancelled read leaves the input as it was
            await asyncio.wait({probe})
        except BaseException:
            probe.cancel()
            raise
        if probe.cancelled():
            return None
        return probe.result()  # a read that failed raises: the line is not in a state to be written to

    def _late_resync_account(self) -> CommunicationError | None:
        """Why :meth:`_resync` had not finished when ``resync_timeout_s`` ran out, if the transport knows.

        For a transport whose ``_resync`` keeps a shorter time limit of its own, so that its account
        of what is wrong comes first.  An event loop that wakes up late (on a busy computer) handles
        both limits in the same pass, and then this class's wins.  What this returns is reported
        instead, as if ``_resync`` had raised it; ``None`` (the default) leaves the general account.
        """
        return None

    # -- byte-level API ---------------------------------------------------

    def exclusive(self, *, timeout_s: float | None = None) -> contextlib.AbstractAsyncContextManager[None]:
        """Hold the transport for an exchange of several messages.

        ::

            async with self.transport.exclusive():
                await self.transport.send("MEAS:START")
                header = await self.transport.receive()
                payload = await self.transport.read_exactly(int(header))

        What runs inside the block is part of the exchange, also in tasks
        started there (``asyncio.shield``, ``gather``, ``wait_for``,
        ``run_for``); everything else waits until the block ends.  Waiting
        to get the transport takes at most ``timeout_s`` (default: the
        transport's ``timeout_s``), then raises
        :class:`~labmux.errors.CommandTimeoutError` ("transport busy").

        If the block ends with an exception after something was written in
        it, the transport counts as out of step - the rest of the reply may
        still come - and resynchronises before its next write.
        """
        return self._hold(timeout_s, step=False)

    @contextlib.asynccontextmanager
    async def _hold(self, timeout_s: float | None = None, *, step: bool = True) -> AsyncIterator[None]:
        """Take the transport for one exchange, and note it if the exchange is cut short.

        Waiting for it is bounded by ``timeout_s`` (default: the transport's).
        ``step``: this is one operation, run one at a time within the exchange.
        """
        limit = self.timeout_s if timeout_s is None else timeout_s
        async with self._io.take(limit, step=step) as outermost:
            if not outermost:  # part of the exchange that holds the transport already
                yield
                return
            self._wrote = False
            try:
                yield
            except BaseException:
                if self._wrote:
                    self._stale = True
                raise

    async def _ensure_in_step(self) -> None:
        """Resynchronise if an earlier exchange was cut short.  Called with the transport held."""
        if not self._stale or self._resyncing or not self.is_open:
            return  # a transport that is not open is reported by the write that follows
        try:
            await self._resynchronise()
        except CommunicationError as exc:
            if not self._lenient:
                raise
            # A new connection: the write goes ahead (see the class documentation).
            log.warning(
                "%s was reconnected out of step and could not be resynchronised (%s); writing anyway",
                type(self).__name__,
                exc.message,
            )
        self._lenient = False
        self._stale = False
        self._unanswered = False

    def resync_mark(self) -> int:
        """A mark for :meth:`dropped_in_resync`: the resynchronisation that begins next."""
        return self._resyncs

    def dropped_in_resync(self, mark: int) -> bytes | None:
        """What the resynchronisation that began at ``mark`` threw away (see :meth:`resync_mark`).

        ``b""`` when it threw nothing away.  ``None`` when there is nothing to
        tell: it has not run yet, it did not end in step (it failed or was
        cancelled), the transport could not tell what it dropped
        (:meth:`_resync`), or it was too long ago.  A driver that gave up on an
        answer may count a line found here as that answer only when the line
        is whole and has the shape the answer would have: this tells what was
        dropped, not why it was sent.
        """
        for began, dropped in self._resync_drops:
            if began == mark:
                return dropped
        return None

    async def _resynchronise(self) -> None:
        """Run :meth:`_resync` within its time limit; every failure is a ``CommunicationError``."""
        self._resyncing = True
        began = self._resyncs
        self._resyncs += 1
        record: bytes | None = None  # what it dropped, once it has ended in step
        try:
            async with asyncio.timeout(self.resync_timeout_s):
                dropped = await self._resync()
            if isinstance(dropped, (bytes, bytearray)) and len(dropped) <= DROPPED_KEPT_MAX:
                record = bytes(dropped)
        except TimeoutError:
            account = self._late_resync_account()
            if account is not None:
                kind = CommandTimeoutError if isinstance(account, CommandTimeoutError) else CommunicationError
                raise kind(
                    f"{_NOT_RESYNCHRONISED}: {account.message}",
                    hint=account.hint or _CHECK,
                    details=account.details,
                ) from None
            raise CommunicationError(
                f"cannot resynchronise with the instrument: the line did not come to rest within "
                f"{self.resync_timeout_s:g} s after an exchange was cut short; nothing was sent",
                hint="The instrument keeps sending, or does not answer the resynchronisation. One "
                "that streams readings by itself must be switched to polled (query/response) "
                "operation. Check it in person, then reconnect the device.",
            ) from None
        except CommunicationError as exc:
            # The transport's own account of what is wrong.  Its kind is kept - a time limit
            # stays a time limit, which does not take the device out of service - and the
            # message says first what matters to the caller: the request never went out.
            kind = CommandTimeoutError if isinstance(exc, CommandTimeoutError) else CommunicationError
            raise kind(
                f"{_NOT_RESYNCHRONISED}: {exc.message}", hint=exc.hint or _CHECK, details=exc.details
            ) from exc
        except LabmuxError:
            raise
        except Exception as exc:
            raise CommunicationError(
                f"{_NOT_RESYNCHRONISED}: {type(exc).__name__}: {exc}", hint=_CHECK
            ) from exc
        finally:
            self._resyncing = False
            self._resync_drops.append((began, record))

    def _cut_short(self, writing: bool) -> None:
        """An operation ended without its result: is a reply now on its way to nobody?"""
        if writing or self._unanswered or self._wrote:
            self._stale = True

    async def _guard(
        self,
        operation: Callable[[], Awaitable[Any]],
        timeout_s: float | None,
        what: str,
        *,
        writing: bool = False,
    ) -> Any:
        if not self.is_open:
            raise CommunicationError(f"{what}: transport is not open")
        limit = self.timeout_s if timeout_s is None else timeout_s
        self.current_timeout_s = limit
        try:
            async with asyncio.timeout(limit):
                result = await operation()
        except TimeoutError:
            self._cut_short(writing)
            raise CommandTimeoutError(
                f"{what}: no response within {limit:g} s",
                hint="Check that the instrument is powered, connected and set to the "
                "expected communication settings.",
            ) from None
        except (OSError, EOFError, asyncio.IncompleteReadError) as exc:
            self._cut_short(writing)
            raise CommunicationError(f"{what}: {type(exc).__name__}: {exc}") from exc
        except LabmuxError as exc:
            # Raised by the subclass itself.  Trouble on the line counts as an interruption;
            # a refusal of what the caller passed (a DriverError) means that nothing happened.
            if isinstance(exc, CommunicationError):
                self._cut_short(writing)
            raise
        except BaseException:  # a cancellation above all
            self._cut_short(writing)
            raise
        if writing:
            self._unanswered = self._wrote = True
        else:
            self._unanswered = False
        return result

    async def write(self, data: bytes, *, timeout_s: float | None = None) -> None:
        """Write ``data``.  Resynchronises first if an earlier exchange was cut short."""
        async with self._hold(timeout_s):
            await self._ensure_in_step()
            await self._guard(lambda: self._write(data), timeout_s, "write", writing=True)

    async def read_until(self, terminator: bytes | None = None, *, timeout_s: float | None = None) -> bytes:
        """Read up to and including ``terminator`` (default: the read termination)."""
        end = self.read_termination.encode(self.encoding) if terminator is None else terminator
        async with self._hold(timeout_s):
            data: bytes = await self._guard(lambda: self._read_until(end), timeout_s, "read")
            return data

    async def read_exactly(self, count: int, *, timeout_s: float | None = None) -> bytes:
        async with self._hold(timeout_s):
            data: bytes = await self._guard(lambda: self._read_exactly(count), timeout_s, "read")
            return data

    async def query(
        self,
        data: bytes,
        *,
        terminator: bytes | None = None,
        timeout_s: float | None = None,
    ) -> bytes:
        """Write ``data`` and read one terminated reply, atomically.

        Input that arrived unasked is dropped first; after an exchange that
        was cut short the transport resynchronises before that.
        """
        async with self._hold(timeout_s):
            await self._ensure_in_step()
            await self._discard_input()
            await self.write(data, timeout_s=timeout_s)
            return await self.read_until(terminator, timeout_s=timeout_s)

    # -- text-level API ---------------------------------------------------

    async def send(self, text: str, *, timeout_s: float | None = None) -> None:
        """Send one line of text; the write termination is appended."""
        await self.write((text + self.write_termination).encode(self.encoding), timeout_s=timeout_s)

    async def receive(self, *, timeout_s: float | None = None) -> str:
        """Read one line of text; the read termination is stripped."""
        raw = await self.read_until(timeout_s=timeout_s)
        try:
            line = raw.decode(self.encoding)
        except UnicodeDecodeError as exc:
            raise CommunicationError(
                f"reply is not valid {self.encoding}: {excerpt(raw)}",
                hint="Wrong baud rate or framing usually shows up as garbage like this.",
                details={"bytes": len(raw)},
            ) from exc
        if line.endswith(self.read_termination):
            line = line[: -len(self.read_termination)]
        return line

    async def ask(self, text: str, *, timeout_s: float | None = None) -> str:
        """Send one line and return the one-line reply, atomically (see :meth:`query`)."""
        async with self._hold(timeout_s):
            await self._ensure_in_step()
            await self._discard_input()
            await self.send(text, timeout_s=timeout_s)
            return await self.receive(timeout_s=timeout_s)

    def describe(self) -> dict[str, Any]:
        return {"type": type(self).__name__, "timeout_s": self.timeout_s}


def dropped_too(dropped: bytearray | None, more: object) -> bytearray | None:
    """``dropped`` with ``more`` added; ``None`` (cannot tell) once either cannot tell, or past the limit."""
    if dropped is None or not isinstance(more, (bytes, bytearray)):
        return None
    if len(dropped) + len(more) > DROPPED_KEPT_MAX:
        return None
    dropped += more
    return dropped
