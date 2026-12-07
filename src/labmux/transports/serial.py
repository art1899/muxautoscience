"""Serial transport: RS-232, RS-485 and USB virtual COM ports, through pyserial.

Most bench instruments still have a serial port, and many USB instruments
show up as one (a virtual COM port).  :class:`SerialTransport` is that port as
a byte stream.  pyserial also understands URLs, so the same class reaches a
serial device server (``socket://``, ``rfc2217://``) and a loopback for tests
(``loop://``).

pyserial blocks, and asyncio must not.  So every open port has two threads of
its own:

* a *reader* that does nothing but move received bytes into a buffer on the
  event loop's side (the ``Inbox`` shared with the TCP transport), through
  ``loop.call_soon_threadsafe``.  The read primitives wait on that buffer, never
  on pyserial, so a read that is cancelled or times out loses nothing and
  misplaces nothing: it never held any bytes.
* a *worker* that runs everything else that blocks - opening, writing (with a
  write timeout), and closing - one call at a time.  A call whose caller has
  given up (timed out, was cancelled) before the worker got to it is dropped:
  a command must not go out after its sender was told that it did not.

pyserial's URL handlers differ in what they can do, and two of them need
their own treatment (see ``_Kind``): ``rfc2217://`` cannot be opened with a
write timeout, and ``socket://`` can neither say how many bytes wait nor
interrupt a read, so its reader waits with ``select`` and takes what there is.
``rfc2217://`` also has a reader thread of pyserial's own, which closing has to
end too: see ``_ShortReads``.

Throwing old input away (``_discard_input``: before every ``ask``/``query``,
and again and again while the base class waits for the line to fall silent
after an exchange that was cut short) has to find bytes wherever they are: in
the inbox, in a callback that the reader has posted and the loop has not run
yet, in the reader's hands, and in the operating system's buffer.  It asks
the reader thread for a sync: the reader hands over what the operating system
holds and then answers, and since the loop runs callbacks in the order they
were posted, everything received before the answer is in the inbox by the
time the answer arrives.  This is repeated until a pass finds nothing, for at
most a fifth of a second.

When the reader fails - the USB adapter was unplugged, the device server went
away - it records why, and every read, pending or later, and every write
raises :class:`~labmux.errors.CommunicationError` with that reason.  There is
no automatic reopen: an instrument that restarted has lost its settings, so
the driver's ``on_connect`` has to run again, and that is the Lab's decision.

Closing stops both threads (the tests count threads) and never raises.  Nothing
that the event loop does here waits for the port or for a thread that is busy
with it: opening has a time limit, and closing gives up on threads that do not
come back.

Nothing here has been run against a real instrument.  The tests use pyserial's
``loop://`` URL, pseudo-terminal pairs, and small device servers on
``127.0.0.1`` for ``socket://`` and ``rfc2217://``.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import dataclasses
import errno
import os
import queue
import re
import select
import socket
import sys
import threading
import time
import weakref
from collections.abc import Callable
from typing import Any, TypeVar

from labmux.errors import CommandTimeoutError, CommunicationError, ConfigurationError
from labmux.transports._stream import ONE_LOOP, Inbox, Settings
from labmux.transports.base import StreamTransport, dropped_too

__all__ = ["SerialTransport"]

#: Most bytes taken from pyserial in one read.
_CHUNK = 64 * 1024
#: With this many bytes unread and nobody reading, the reader stops taking input (see ``Inbox``).
_UNREAD_LIMIT = 4 * 1024 * 1024
#: Longest a reader thread waits for input in one go.  Ports that cannot interrupt a read
#: (``rfc2217://``) notice a sync or a stop request only this often.
_POLL_S = 0.05
#: Longest that opening a port may take.  pyserial's own limits for device servers (5 s to
#: connect, 3 s for each step of an RFC 2217 negotiation) are shorter and say more: they come first.
_OPEN_LIMIT_S = 15.0
#: The longest ``_discard_input`` keeps at it when the instrument never stops sending.
_DISCARD_LIMIT_S = 0.2
#: The longest ``close`` waits for unsent bytes to leave (the reply timeout, if that is shorter).
_CLOSE_GRACE_S = 1.0
#: Unsent bytes that have not moved for this long when closing are given up on.
_STUCK_S = 0.1
#: How long ``close`` waits for the threads beyond the grace time before it leaves them behind.
_STOP_LIMIT_S = 3.0
#: How long the worker waits for the reader thread to end before it closes the port regardless.
#: The reader looks up every ``_POLL_S``; one that does not is stuck inside pyserial.
_READER_LIMIT_S = 1.0
#: Times the reader asks the operating system again during one sync before it reports "not quiet".
_SYNC_PASSES = 4

_PARITY = {
    "n": "N",
    "none": "N",
    "e": "E",
    "even": "E",
    "o": "O",
    "odd": "O",
    "m": "M",
    "mark": "M",
    "s": "S",
    "space": "S",
}
_STOPBITS = {"1": 1, "1.5": 1.5, "2": 2}

_RECONNECT = (
    "labmux does not reopen the port on its own, because an instrument that restarted has lost its "
    "settings: reconnect the device so that it is initialised again."
)
_INSTALL = "pip install 'labmux[serial]'"

_E = TypeVar("_E", bound=Exception)


def _import_serial() -> Any:
    try:
        import serial
    except ImportError as exc:
        raise ConfigurationError(
            "serial transport: pyserial is not installed", hint=f"Install it with: {_INSTALL}"
        ) from exc
    return serial


@dataclasses.dataclass(frozen=True)
class _Kind:
    """Where pyserial's handler for a port differs from a plain serial port (pyserial 3.5)."""

    #: ``rfc2217://`` raises ``NotImplementedError`` on opening when a write timeout is set.  It
    #: sends through a socket with a 5 s timeout of its own, so a write still cannot hang.
    write_timeout: bool
    #: ``socket://`` only says *whether* input waits (not how much, so reading what waits would
    #: go byte by byte) and cannot interrupt a read.  The reader thread does the waiting itself,
    #: with ``select`` on the socket and on a wake-up socket, and reads without blocking.
    selected: bool

    @classmethod
    def of(cls, port: str) -> _Kind:
        scheme = port.partition("://")[0].lower() if "://" in port else ""
        return cls(write_timeout=scheme != "rfc2217", selected=scheme == "socket")


class _ShortReads:
    """The socket of an ``rfc2217://`` port, as pyserial uses it: no read on it waits longer than ``_POLL_S``.

    pyserial's ``rfc2217://`` port has a reader thread of its own, which ends
    when the port is closed - but notices only when its read on the socket
    returns.  pyserial's close counts on shutting the socket down to make that
    read return, and then waits up to 7 s for the thread.  That wake-up does
    not always come: on macOS CI the thread was seen to end only when its read
    ran into the socket's own 5 s timeout, with close() waiting behind it and
    both threads outliving the port.  A read that gives up every ``_POLL_S`` lets
    the thread notice the close within that time whatever the system does.
    Everything else - writing, with its 5 s timeout, shutting down, closing -
    goes to the socket as it is.
    """

    def __init__(self, sock: socket.socket) -> None:
        self.socket = sock

    def recv(self, size: int) -> bytes:
        try:
            if hasattr(select, "poll"):  # not select() where it can: that takes no descriptor above 1023
                poller = select.poll()
                poller.register(self.socket, select.POLLIN)
                readable = bool(poller.poll(_POLL_S * 1000))
            else:
                readable = bool(select.select([self.socket], [], [], _POLL_S)[0])
        except (OSError, ValueError) as exc:  # closed meanwhile: it cannot be waited on any more
            raise OSError(errno.EBADF, "the socket is closed") from exc
        if not readable:
            raise TimeoutError("nothing has come yet")  # pyserial looks up, and reads again
        return self.socket.recv(size)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.socket, name)


def _rfc2217_port_class(base: Any) -> Any:
    """pyserial's ``rfc2217://`` port class ``base``, with the socket wrapped the moment pyserial makes it."""

    class _Rfc2217Port(base):  # type: ignore[misc]
        @property
        def _socket(self) -> Any:
            return self.__dict__.get("_short_reads")

        @_socket.setter
        def _socket(self, sock: Any) -> None:
            self.__dict__["_short_reads"] = _ShortReads(sock) if isinstance(sock, socket.socket) else sock

    return _Rfc2217Port


#: Made once, when the first ``rfc2217://`` port is (pyserial is imported only then).
_rfc2217_port: Any = None


def _with_short_reads(serial_port: Any) -> Any:
    """``serial_port`` with :class:`_ShortReads` for its reader thread, if it is pyserial's ``rfc2217://`` port.

    Done before the port is opened, so that the reader thread never waits on
    the bare socket.  Any other port (and anything that stands in for
    pyserial) is left as it is.
    """
    global _rfc2217_port
    rfc2217: Any = sys.modules.get("serial.rfc2217")
    if rfc2217 is not None and type(serial_port) is rfc2217.Serial:
        if _rfc2217_port is None:
            _rfc2217_port = _rfc2217_port_class(rfc2217.Serial)
        serial_port.__class__ = _rfc2217_port
    return serial_port


#: In a URL, what stands between ``://`` and the last ``@``: a login.
_LOGIN = re.compile(r"(?<=://).*@", re.DOTALL)


def _redact(port: str) -> str:
    """The port for display, without a login.

    No pyserial URL takes a user name or password, but somebody may write one
    (``socket://user:password@host:port``).  Whatever stands before the last
    ``@`` of a URL is hidden, without parsing it first: a URL that does not
    parse must not be the one that shows its password.
    """
    return _LOGIN.sub("***@", port, count=1)


def _has_login(port: str) -> bool:
    return _redact(port) != port


def _errno_of(exc: BaseException) -> int | None:
    """pyserial does not always fill in ``errno``; the message usually carries it."""
    number = getattr(exc, "errno", None)
    if isinstance(number, int):
        return number
    found = re.search(r"\[Errno (\d+)\]", str(exc))
    return int(found.group(1)) if found else None


def _windows_error_of(exc: BaseException) -> int | None:
    """The Windows error code of ``exc`` (``[WinError 10061]``), which Windows reports instead of an errno."""
    number = getattr(exc, "winerror", None)
    if isinstance(number, int):
        return number
    found = re.search(r"\[WinError (\d+)\]", str(exc))
    return int(found.group(1)) if found else None


def _windows_meaning(number: int) -> str:
    """What Windows says error ``number`` means, in its own words."""
    if sys.platform == "win32":
        import ctypes

        try:
            return ctypes.FormatError(number).strip() or "unknown error"
        except (ValueError, OverflowError, OSError):
            pass
    return "unknown error"


def _ports_found() -> str:
    try:
        from serial.tools import list_ports

        found = [f"{p.device} ({p.description})" for p in list_ports.comports()]
    except Exception:  # listing is a courtesy; any failure just means no list
        return "The serial ports present could not be listed."
    if not found:
        return "No serial ports were found at all: check that the adapter is plugged in."
    return f"Serial ports found: {', '.join(found)}."


def _said(exc: BaseException, port: str) -> str:
    """``exc`` for a message: its type and what it says.

    Not in its own words when the port has a login.  pyserial quotes the port
    in what it raises, and pieces of a port that it could not make sense of;
    no cleaning of such a text is sure to find them all.  The system's error
    number (on Windows its error code), where there is one, says what happened.
    """
    name = type(exc).__name__
    if not _has_login(port):
        return f"{name}: {exc}"
    windows = _windows_error_of(exc)  # a socket error on Windows has a code of its own
    if windows is not None:
        return f"{name}: [WinError {windows}] {_windows_meaning(windows)}"
    number = _errno_of(exc)
    if number is None:
        return f"{name} (what it says is left out, because it may repeat the login written in the port)"
    try:
        meaning = os.strerror(number)
    except (ValueError, OverflowError):  # not a number that the system knows
        meaning = "unknown error"
    return f"{name}: [Errno {number}] {meaning}"


def _chained(error: _E, exc: BaseException, port: str) -> _E:
    """``error`` with ``exc`` as its cause - unless the port has a login (see :func:`_said`).

    Errors made here are raised outside the ``except`` block that caught
    ``exc``, so that it does not come along as their context either.
    """
    error.__cause__ = None if _has_login(port) else exc
    return error


def _cannot_use(port: str, exc: ValueError, hint: str) -> ConfigurationError:
    text = _said(exc, port) if _has_login(port) else str(exc)
    error = ConfigurationError(f"serial transport: cannot use port {_redact(port)}: {text}", hint=hint)
    return _chained(error, exc, port)


def _hide_login_in_thread_names(port: str) -> None:
    """pyserial names its own threads (``rfc2217://`` has one) after the port, login and all."""
    if _has_login(port):
        for thread in threading.enumerate():
            if port in thread.name:
                thread.name = thread.name.replace(port, _redact(port))


def _cannot_open(port: str, exc: BaseException) -> CommunicationError:
    where = _redact(port)
    number = _errno_of(exc)
    text = str(exc)  # to choose the hint by; what the message repeats of it is up to _said
    if (
        number in (errno.EBUSY, errno.EAGAIN, errno.EWOULDBLOCK)
        or "exclusively lock" in text
        or (sys.platform == "win32" and (number == errno.EACCES or "PermissionError" in text))
    ):
        hint = (
            "The port is busy: another program has it open (vendor software, a terminal program, "
            "another labmux process, ModemManager). Close that program and try again."
        )
    elif number in (errno.EACCES, errno.EPERM):
        hint = (
            "Permission denied: this user may not open the port. On Linux, add the user to the group "
            "that owns it (usually dialout: sudo usermod -aG dialout $USER) and log in again."
        )
    elif number in (errno.ENOENT, errno.ENODEV, errno.ENXIO) or "FileNotFoundError" in text:
        hint = (
            f"There is no such port. {_ports_found()} USB adapters get their name when they are "
            "plugged in, and it can change; on Linux the names under /dev/serial/by-id/ do not."
        )
    elif number == errno.ECONNREFUSED or "://" in where:
        hint = (
            "Check the address and port of the device server, that it is switched on and reachable, "
            "and that no other client holds its serial port."
        )
    else:
        hint = "Check the port name, that the adapter is plugged in, and that no other program uses the port."
    error = CommunicationError(f"cannot open serial port {where}: {_said(exc, port)}", hint=hint)
    return _chained(error, exc, port)


def _resolve(future: asyncio.Future[Any], value: Any) -> None:
    if not future.done():
        future.set_result(value)


def _reject(future: asyncio.Future[Any], exc: BaseException) -> None:
    if not future.done():
        future.set_exception(exc)


#: What the worker is asked to do: the call, where its outcome goes, and whether the caller has given up.
_Job = tuple[Callable[[], Any], "asyncio.Future[Any]", threading.Event]


class _Port:
    """One open port: the pyserial object, its reader and worker threads, and the inbox the reader fills.

    Only the worker thread opens, writes and closes; only the reader thread
    reads.  The event loop talks to them through a job queue, a deque of sync
    requests and two events, and they answer through ``call_soon_threadsafe``.
    The event loop never waits for the port or for a lock, and for a thread
    only when that thread has said that it is done.
    """

    def __init__(self, serial_port: Any, port: str, kind: _Kind) -> None:
        self.where = where = _redact(port)
        self._name = port
        self._kind = kind
        self._serial = serial_port
        self._loop = asyncio.get_running_loop()
        self.inbox = Inbox(_UNREAD_LIMIT, self._room_changed)
        self.finished: asyncio.Future[None] = self._loop.create_future()
        self._room = threading.Event()
        self._room.set()
        self._stopping = threading.Event()
        self._stop_requested = False
        self._grace_s = 0.0
        # Held while the port is being closed, so that waking the threads from outside never
        # touches a closed port (pyserial's wake-up pipes would be closed, their numbers reused).
        self._guard = threading.Lock()
        self._closed = False
        self._syncs: collections.deque[asyncio.Future[bool]] = collections.deque()
        self._jobs: queue.SimpleQueue[_Job | None] = queue.SimpleQueue()
        # For a port that the reader waits on with select (see _Kind): the pair that wakes it.
        self._wake: tuple[socket.socket, socket.socket] | None = None
        if kind.selected:
            self._wake = socket.socketpair()
            for end in self._wake:
                end.setblocking(False)
        self._reader = threading.Thread(
            target=self._read_loop, name=f"labmux serial reader {where}", daemon=True
        )
        self._worker = threading.Thread(target=self._work, name=f"labmux serial worker {where}", daemon=True)
        try:
            self._worker.start()
        except BaseException:
            self._close_wake()
            raise

    # -- event loop side -------------------------------------------------

    def _room_changed(self, room: bool) -> None:
        if room:
            self._room.set()
        else:
            self._room.clear()

    def _closed_error(self) -> CommunicationError:
        return CommunicationError(f"serial port {self.where} is closed", hint="Open it again before use.")

    def check_loop(self) -> None:
        """Raise unless called in the event loop that opened the port.

        The threads answer to that loop.  A command handed to the worker from
        another one would go out, and its caller would never hear of it.
        """
        if asyncio.get_running_loop() is not self._loop:
            raise CommunicationError(
                f"serial port {self.where} was opened in another event loop than the one using it now",
                hint=ONE_LOOP,
            )

    async def call(self, job: Callable[[], Any]) -> Any:
        """Run ``job`` on the worker thread.

        A caller that gives up - cancelled, or out of time - before the worker
        has started the job takes the job with it: it never runs.  A caller
        that gives up later leaves the job to finish on the worker.
        """
        if self._stop_requested:
            self.inbox.check()
            raise self._closed_error()
        future: asyncio.Future[Any] = self._loop.create_future()
        given_up = threading.Event()
        self._jobs.put((job, future, given_up))
        try:
            return await future
        except asyncio.CancelledError:
            given_up.set()
            raise

    def start_reading(self) -> None:
        self._reader.start()

    async def _hear_the_reader_out(self) -> None:
        """Let the event loop run what a reader thread that has ended posted last.

        Its last words - bytes, and why it ended - are callbacks queued in the
        loop; until they run, the inbox does not know that the port has failed.
        A thread that has ended has posted everything, so one pass is enough.
        """
        if self._reader.ident is not None and not self._reader.is_alive() and not self.inbox.failed:
            await asyncio.sleep(0)

    async def write(self, data: bytes, limit_s: float) -> None:
        await self._hear_the_reader_out()
        self.inbox.check()
        if limit_s <= 0:
            # Nothing can be sent in no time.  (pyserial reads a write timeout of zero as "do not
            # wait" and then tries again without a pause, for ever, while the port takes nothing.)
            raise TimeoutError("no time to write in")
        try:
            await self.call(lambda: self._write_now(data, limit_s))
        except CommunicationError:
            raise
        except TimeoutError:
            self.inbox.check()  # cut short because the port is being closed: say that instead
            raise
        except Exception as exc:  # pyserial: SerialException, OSError, and odder things on odd ports
            self._lost(exc)
            self.inbox.check()

    async def discard(self) -> bytes | None:
        """Drop every byte that has arrived so far, wherever it is by now (see the module docstring).

        Returns them, or ``None`` when more was dropped than is worth an account
        (``DROPPED_KEPT_MAX``).
        """
        inbox = self.inbox
        give_up = self._loop.time() + _DISCARD_LIMIT_S
        await self._hear_the_reader_out()
        dropped = dropped_too(bytearray(), inbox.clear())
        while not inbox.failed and self._reader.is_alive():
            remaining = give_up - self._loop.time()
            if remaining <= 0:
                break
            answer: asyncio.Future[bool] = self._loop.create_future()
            self._syncs.append(answer)
            self._wake_reader()
            done, _ = await asyncio.wait({answer}, timeout=remaining)
            if not done:
                break
            found = len(inbox) > 0
            dropped = dropped_too(dropped, inbox.clear())
            if answer.result() and not found:
                break
        return None if dropped is None else bytes(dropped)

    def _lost(self, exc: BaseException) -> None:
        self.inbox.fail(
            f"serial port {self.where} failed: {_said(exc, self._name)}",
            "The USB adapter may have been unplugged, the instrument switched off or restarted, or the "
            f"device server dropped the connection. {_RECONNECT}",
            None if _has_login(self._name) else exc,
        )

    def stop(self, grace_s: float = 0.0) -> None:
        """Ask both threads to finish and the port to close.  Safe from any thread; does not wait."""
        if self._stop_requested:
            return
        self._stop_requested = True
        self._grace_s = grace_s
        self._stopping.set()
        # Wake the threads first and tell the worker to finish second.  The other way round, the
        # worker could already be closing the port - which can take seconds, with the lock that
        # waking needs - while this thread, usually the event loop's, still comes to wake them.
        self._wake_reader(write_too=True)
        self._jobs.put(None)

    async def close(self, grace_s: float) -> None:
        """Fail waiting reads, stop the threads and close the port.  Never raises, except when cancelled."""
        loop = asyncio.get_running_loop()
        if loop is not self._loop:
            # Closed from another event loop than the one that opened the port, which may be
            # over: the threads have to say their last words here now.
            self._loop, self.finished = loop, loop.create_future()
        with contextlib.suppress(RuntimeError):  # a read that was left waiting in a loop that is closed
            self.inbox.fail(
                f"serial port {self.where} is closed",
                "The transport was closed while this was waiting. Open it again before use.",
            )
        self.stop(grace_s)
        if self._worker.is_alive():
            await asyncio.wait({self.finished}, timeout=grace_s + _STOP_LIMIT_S)
        if self.finished.done():
            # The worker posts its last word just before it ends: this join is over in microseconds.
            self._worker.join(1.0)

    def _wake_reader(self, *, write_too: bool = False) -> None:
        """Make a read (and a write) that is waiting return now.  Does not wait itself."""
        if not self._guard.acquire(blocking=False):
            # The port is being closed, which ends every wait, or another thread is waking them
            # this instant.  Should a wake-up ever be missed, the reader looks up within _POLL_S.
            return
        try:
            if self._closed or not getattr(self._serial, "is_open", False):
                return
            if self._wake is not None:
                with contextlib.suppress(OSError):  # full: it has been told often enough
                    self._wake[1].send(b"\0")
            names = ("cancel_read", "cancel_write") if write_too else ("cancel_read",)
            for name in names:
                cancel = getattr(self._serial, name, None)
                if cancel is not None:
                    with contextlib.suppress(Exception):
                        cancel()
        finally:
            self._guard.release()

    def _close_wake(self) -> None:
        for end in self._wake or ():
            with contextlib.suppress(OSError):
                end.close()

    def _finish(self) -> None:
        _resolve(self.finished, None)

    # -- threads -----------------------------------------------------------

    def _post(self, callback: Callable[..., None], *args: Any) -> None:
        try:
            self._loop.call_soon_threadsafe(callback, *args)
        except RuntimeError:  # the loop is closed: nobody is left to tell
            self._stopping.set()

    def _write_now(self, data: bytes, limit_s: float) -> None:
        """Worker thread: write with a time limit, so that a port that does not take bytes cannot hold it."""
        serial_port = self._serial
        if self._kind.write_timeout and serial_port.write_timeout != limit_s:
            serial_port.write_timeout = limit_s
        try:
            written = serial_port.write(data)
        except Exception as exc:
            if type(exc).__name__ == "SerialTimeoutException":
                raise TimeoutError("write timeout") from exc
            raise
        if isinstance(written, int) and written < len(data):
            raise TimeoutError(f"write interrupted after {written} of {len(data)} bytes")

    def _work(self) -> None:
        try:
            while True:
                item = self._jobs.get()
                if item is None:
                    break
                job, future, given_up = item
                if given_up.is_set():
                    # Its caller has been told that it did not happen.  Running it now would make
                    # that untrue - for a write: a command sent behind its sender's back.
                    continue
                if self._stopping.is_set():
                    self._post(_reject, future, self._closed_error())
                    continue
                try:
                    result = job()
                except BaseException as exc:
                    self._post(_reject, future, exc)
                else:
                    self._post(_resolve, future, result)
        finally:
            self._shut_down()

    def _shut_down(self) -> None:
        """Worker thread, last thing it does: stop the reader, let unsent bytes go, close the port."""
        self._stopping.set()
        self._wake_reader()
        if self._reader.is_alive():
            # Over at once, normally, and then the reader never sees a closed port.  But a reader
            # stuck inside pyserial must not keep the port, and its lock, for ever.
            self._reader.join(_READER_LIMIT_S)
        serial_port = self._serial
        with contextlib.suppress(Exception):
            if serial_port.is_open:
                # Wait while the bytes are leaving, not while they are stuck (flow control holding
                # them back; and loop:// counts unread input here, which never leaves).
                now = time.monotonic()
                deadline, stuck_at = now + self._grace_s, now + _STUCK_S
                left = serial_port.out_waiting
                while left and now < min(deadline, stuck_at):
                    time.sleep(0.005)
                    now, before, left = time.monotonic(), left, serial_port.out_waiting
                    if left < before:
                        stuck_at = now + _STUCK_S
                # Whatever is still unsent must not keep close() waiting (Linux waits up to 30 s).
                serial_port.reset_output_buffer()
        with self._guard:
            self._closed = True
            # pyserial 3.5 leaves the socket of a device server open when the connection was reset:
            # its close() gives up after the shutdown that fails then.  Closing it again is harmless.
            leftover = getattr(serial_port, "_socket", None)
            if isinstance(leftover, _ShortReads):
                leftover = leftover.socket
            with contextlib.suppress(Exception):
                serial_port.close()
            if isinstance(leftover, socket.socket):
                with contextlib.suppress(OSError):
                    leftover.close()
            self._close_wake()
        # Jobs that were queued behind the stop request will not run.
        while True:
            try:
                item = self._jobs.get_nowait()
            except queue.Empty:
                break
            if item is not None:
                self._post(_reject, item[1], self._closed_error())
        self._post(self._finish)

    def _read_loop(self) -> None:
        try:
            while not self._stopping.is_set():
                self._answer_syncs()
                if not self._room.wait(_POLL_S):
                    continue
                data = self._next_bytes()
                if data:
                    self._post(self.inbox.feed, data)
        except Exception as exc:  # pyserial raises SerialException, OSError, and odder things
            if not self._stopping.is_set():
                self._post(self._lost, exc)
        finally:
            # Nothing more comes from here, so whoever waits for a sync may stop waiting.
            while self._syncs:
                self._post(_resolve, self._syncs.popleft(), True)

    def _next_bytes(self) -> bytes:
        """Reader thread: wait a moment for input, or a wake-up, and return what has come (maybe nothing)."""
        serial_port = self._serial
        if self._wake is None:
            waiting = serial_port.in_waiting
            return bytes(serial_port.read(min(max(waiting, 1), _CHUNK)))
        wake = self._wake[0]
        readable, _, _ = select.select([serial_port.fileno(), wake], [], [], _POLL_S)
        if wake in readable:
            with contextlib.suppress(OSError):
                wake.recv(4096)
        return bytes(serial_port.read(_CHUNK)) if readable else b""

    def _answer_syncs(self) -> None:
        """Reader thread: hand over what the operating system holds, then answer every waiting sync."""
        if not self._syncs:
            return
        asked: list[asyncio.Future[bool]] = []
        while self._syncs:
            asked.append(self._syncs.popleft())
        quiet = False
        try:
            quiet = self._take_what_is_waiting()
        finally:
            for answer in asked:
                self._post(_resolve, answer, quiet)

    def _take_what_is_waiting(self) -> bool:
        """``True`` once the operating system holds nothing more.

        A read may come back empty although bytes wait: a wake-up meant for an
        earlier read is still pending.  It is used up by then, so ask again.
        """
        serial_port = self._serial
        for _ in range(_SYNC_PASSES):
            if self._wake is None:
                waiting = serial_port.in_waiting
                if not waiting:
                    return True
                data = serial_port.read(min(waiting, _CHUNK))
            else:
                data = serial_port.read(_CHUNK)  # does not wait: everything there is, or nothing
                if not data:
                    return True
            if data:
                self._post(self.inbox.feed, data)
        return False


class SerialTransport(StreamTransport):
    """A serial port: RS-232, RS-485, a USB virtual COM port, or a pyserial URL.

    Needs pyserial (``pip install 'labmux[serial]'``).  In a lab configuration::

        transport: {type: serial, port: /dev/ttyUSB0, baudrate: 9600}

    :param port: the device (``/dev/ttyUSB0``, ``/dev/serial/by-id/...``,
        ``COM3``) or a pyserial URL: ``socket://host:port`` (a serial device
        server in raw mode), ``rfc2217://host:port`` (one that also takes the
        port settings), ``loop://`` (a loopback, for tests).  pyserial has no
        use for a login in a URL (``socket://user:password@host:port``); one
        that is written anyway is kept out of messages and ``describe()``.
    :param baudrate: bits per second, as set on the instrument.
    :param bytesize: data bits, 5 to 8.
    :param parity: ``N``, ``E``, ``O``, ``M`` or ``S``, or the words none, even,
        odd, mark, space (any case).
    :param stopbits: 1, 1.5 or 2.
    :param xonxoff: software flow control.
    :param rtscts: hardware flow control on RTS/CTS.  With it, an instrument
        that holds CTS low makes writes time out.
    :param dsrdtr: hardware flow control on DSR/DTR.
    :param dtr: set the DTR line on (``true``) or off (``false``) when the port
        opens; empty leaves pyserial's default (on).  Some adapters and
        instruments reset when DTR changes; set ``dtr: false`` for those.
    :param rts: the same for the RTS line.
    :param exclusive: ask the operating system for sole use of the port, so
        that a second program cannot interleave bytes with this one.  Applies
        on Linux and macOS (an advisory lock that cooperating programs such as
        pyserial respect); Windows ports are always exclusive.
    :param settle_s: seconds to wait after opening before the port is used,
        for instruments that restart when the port opens.  Whatever they send
        meanwhile (a start-up banner) is thrown away.
    :param timeout_s: default time to wait for a reply, and for a write to be
        taken by the port (``rfc2217://`` ports: see below).
    :param write_termination: appended to every ``send`` / ``ask``.
    :param read_termination: marks the end of a reply line.
    :param encoding: text encoding for the string helpers.
    :param resync_settle_s: after an exchange that was cut short - no reply in
        time, a request that was cancelled - how long the line must have been
        silent before the next command is written, so that the late reply is
        not taken for that command's answer.  0.2 s unless set (see
        :class:`~labmux.transports.base.StreamTransport`); raise it for an
        instrument that sends a late reply in pieces with longer pauses
        between them.  Not to be confused with ``settle_s``, the pause after
        opening.
    :param resync_timeout_s: how long to wait for that silence before the
        command is refused with a :class:`~labmux.errors.CommunicationError`
        (2 s unless set).  Must be longer than ``resync_settle_s``.

    The port is opened once and kept.  Opening that has not come to an end
    after 15 s fails with :class:`~labmux.errors.CommandTimeoutError`.  When
    the open port fails - the adapter is unplugged, the device server goes
    away - every call raises :class:`~labmux.errors.CommunicationError` until
    the transport has been closed and opened again; it never reopens by
    itself.

    Limits that no transport can lift: a reply still on the wire when the next
    command goes out cannot be told from that command's answer (the wait for
    silence after an exchange that was cut short, ``resync_settle_s``, makes
    that rare, not impossible), and a write that timed out may have reached
    the instrument in part.  A write that had not begun when its caller ran
    out of time, or was cancelled, is not sent at all.

    Device servers, as pyserial drives them: closing a ``socket://`` or
    ``rfc2217://`` port takes a third of a second.  On ``rfc2217://`` ports a
    write has pyserial's own time limit (5 s) instead of ``timeout_s``, and
    every ``ask`` takes up to 50 ms longer (the check for old input cannot
    interrupt a read).  For a device server in raw mode, prefer the ``tcp``
    transport to ``socket://``.
    """

    def __init__(
        self,
        *,
        port: str,
        baudrate: int = 9600,
        bytesize: int = 8,
        parity: str = "N",
        stopbits: float = 1,
        xonxoff: bool = False,
        rtscts: bool = False,
        dsrdtr: bool = False,
        dtr: bool | None = None,
        rts: bool | None = None,
        exclusive: bool = True,
        settle_s: float = 0.0,
        timeout_s: float = 2.0,
        write_termination: str = "\n",
        read_termination: str = "\n",
        encoding: str = "ascii",
        resync_settle_s: float | None = None,
        resync_timeout_s: float | None = None,
    ) -> None:
        check = Settings("serial")
        super().__init__(
            **check.stream(
                timeout_s=timeout_s,
                write_termination=write_termination,
                read_termination=read_termination,
                encoding=encoding,
                resync_settle_s=resync_settle_s,
                resync_timeout_s=resync_timeout_s,
            )
        )
        self.port = check.text(
            "port", port, example="port: /dev/ttyUSB0 (or COM3, socket://10.0.0.5:4001)", shown=_redact
        )
        self.baudrate = check.whole("baudrate", baudrate, low=50, high=20_000_000, example="baudrate: 9600")
        self.bytesize = check.whole("bytesize", bytesize, low=5, high=8, example="bytesize: 8")
        letter = _PARITY.get(parity.strip().lower()) if isinstance(parity, str) else None
        if letter is None:
            raise check.error("parity", parity, "N, E, O, M or S (none, even, odd, mark, space)", "parity: N")
        self.parity = letter
        given: object = stopbits  # YAML may deliver anything here, whatever the annotation says
        key = None
        if isinstance(given, (int, float, str)) and not isinstance(given, bool):
            with contextlib.suppress(ValueError, OverflowError):  # OverflowError: a huge whole number
                key = f"{float(given):g}"
        if key not in _STOPBITS:
            raise check.error("stopbits", stopbits, "1, 1.5 or 2", "stopbits: 1")
        self.stopbits: float = _STOPBITS[key]
        self.xonxoff = check.flag("xonxoff", xonxoff, example="xonxoff: false")
        self.rtscts = check.flag("rtscts", rtscts, example="rtscts: false")
        self.dsrdtr = check.flag("dsrdtr", dsrdtr, example="dsrdtr: false")
        self.dtr = None if dtr is None else check.flag("dtr", dtr, example="dtr: false")
        self.rts = None if rts is None else check.flag("rts", rts, example="rts: false")
        # Not ``self.exclusive``: that name is StreamTransport.exclusive(), which drivers use.
        self.exclusive_access = check.flag("exclusive", exclusive, example="exclusive: true")
        self.settle_s = check.number("settle_s", settle_s, example="settle_s: 2", zero_ok=True)
        self._port: _Port | None = None
        self._finalizer: weakref.finalize[Any, Any] | None = None
        # Fail when the configuration is loaded ('labmux check'), not when the port is opened - as
        # the http transport does for httpx2.  A simulated device is not given this transport.
        _import_serial()

    @property
    def _where(self) -> str:
        return _redact(self.port)

    def _make_port(self, serial: Any, kind: _Kind) -> Any:
        options: dict[str, Any] = {
            "do_not_open": True,
            "baudrate": self.baudrate,
            "bytesize": self.bytesize,
            "parity": self.parity,
            "stopbits": self.stopbits,
            "xonxoff": self.xonxoff,
            "rtscts": self.rtscts,
            "dsrdtr": self.dsrdtr,
            # A port that the reader waits on with select is read without waiting.
            "timeout": 0 if kind.selected else _POLL_S,
        }
        if kind.write_timeout:
            options["write_timeout"] = self.timeout_s
        if sys.platform != "win32":
            options["exclusive"] = self.exclusive_access
        failure: Exception
        try:
            serial_port = _with_short_reads(serial.serial_for_url(self.port, **options))
            if self.dtr is not None:
                serial_port.dtr = self.dtr
            if self.rts is not None:
                serial_port.rts = self.rts
        except ValueError as exc:
            failure = _cannot_use(
                self.port,
                exc,
                "A port is a device (/dev/ttyUSB0, COM3) or a pyserial URL "
                "(socket://host:port, rfc2217://host:port, loop://).",
            )
        except Exception as exc:
            failure = _cannot_open(self.port, exc)
        else:
            return serial_port
        raise failure  # out here, pyserial's exception is not its context (see _chained)

    async def _open_port(self, port: _Port, serial_port: Any) -> None:
        """Have the worker open the port, with a time limit: pyserial's open has none of its own."""
        deadline = asyncio.timeout(_OPEN_LIMIT_S)
        failure: Exception | None = None
        try:
            async with deadline:
                await port.call(serial_port.open)
        except ValueError as exc:
            failure = _cannot_use(
                self.port, exc, "Check the port settings against what the port or URL supports."
            )
        except Exception as exc:
            if deadline.expired():
                failure = CommandTimeoutError(
                    f"cannot open serial port {port.where}: no answer within {_OPEN_LIMIT_S:g} s",
                    hint="The port did not open. A device server may be unreachable or busy with another "
                    "client; a Bluetooth or modem port may be waiting for its other end. Check the port "
                    "name and the device, then connect again.",
                )
            else:
                failure = _cannot_open(self.port, exc)
        if failure is not None:
            raise failure  # out here, pyserial's exception is not its context (see _chained)
        _hide_login_in_thread_names(self.port)

    async def _open(self) -> None:
        serial = _import_serial()
        kind = _Kind.of(self.port)
        serial_port = self._make_port(serial, kind)
        port = _Port(serial_port, self.port, kind)
        try:
            await self._open_port(port, serial_port)
            port.start_reading()
            if self.settle_s:
                await asyncio.sleep(self.settle_s)
                await port.discard()
                # An adapter that went away meanwhile (some restart with their instrument, and come
                # back under another name) is not an open port.
                port.inbox.check()
        except (asyncio.CancelledError, CommandTimeoutError):
            # Not waited for: a cancelled caller wants out now, and an open that took this long
            # is not about to come back.  The threads end on their own, and close the port.
            port.stop()
            raise
        except BaseException:
            await port.close(0.0)
            raise
        self._port = port
        self._finalizer = weakref.finalize(self, port.stop)
        self._finalizer.atexit = False

    async def _close(self) -> None:
        port, self._port = self._port, None
        if self._finalizer is not None:
            self._finalizer.detach()
            self._finalizer = None
        if port is not None:
            await port.close(min(self.timeout_s, _CLOSE_GRACE_S))

    def _current(self) -> _Port:
        if self._port is None:
            raise CommunicationError(
                f"serial port {self._where} is not open", hint="Connect the device before using it."
            )
        self._port.check_loop()
        return self._port

    async def _write(self, data: bytes) -> None:
        await self._current().write(data, self.current_timeout_s)

    async def _read_until(self, terminator: bytes) -> bytes:
        return await self._current().inbox.read_until(terminator)

    async def _read_exactly(self, count: int) -> bytes:
        return await self._current().inbox.read_exactly(count)

    async def _discard_input(self) -> bytes | None:
        if self._port is None:
            return b""
        return await self._current().discard()

    def describe(self) -> dict[str, Any]:
        info: dict[str, Any] = {
            "type": "serial",
            "port": self._where,
            "open": self.is_open,
            "timeout_s": self.timeout_s,
            "baudrate": self.baudrate,
            "bytesize": self.bytesize,
            "parity": self.parity,
            "stopbits": self.stopbits,
            "xonxoff": self.xonxoff,
            "rtscts": self.rtscts,
            "dsrdtr": self.dsrdtr,
            "dtr": self.dtr,
            "rts": self.rts,
            "exclusive": self.exclusive_access,
            "settle_s": self.settle_s,
            "write_termination": self.write_termination,
            "read_termination": self.read_termination,
            "encoding": self.encoding,
        }
        failure = self._port.inbox.failure() if self._port is not None else None
        if failure is not None:
            info["failure"] = failure.message
        return info
