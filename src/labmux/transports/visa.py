"""VISA transport: GPIB, USBTMC, VXI-11, HiSLIP and whatever else a VISA library reaches.

VISA is the instrument industry's common I/O library.  It is message based
and blocking, and a VISA session must not be used from two threads at once.
This transport therefore gives every open session one dedicated worker thread
and makes every call into the VISA library on it; the event loop hands the
worker one call at a time and waits for the result.

The hard part is what happens when the event loop stops waiting - a time
limit expires or the task is cancelled - while the worker is still inside a
VISA call.  A blocking VISA call cannot be interrupted, so:

* the call is left to finish, and bytes it returns go to the transport's
  buffer: a cancelled read never loses data;
* no second call is started meanwhile.  The next operation first waits, within
  its own time limit, for the worker to come back, so nothing is written
  "behind" a blocked read, and a write whose caller gave up before it started
  is never sent later;
* the base class notes that an exchange was cut short, and before anything is
  written again the transport resynchronises: it reads, and throws away, until
  the instrument has been silent for ``resync_settle_s``.  This is what keeps
  a late reply from becoming the answer to the next command.  The note
  outlives the session: closing and opening a VISA session, which is how a
  device is reconnected after a timeout, does not empty the instrument's
  output queue.

A VISA call that reports a lost connection poisons the session: every later
call fails at once with the same explanation until the transport is closed
and opened again.  Nothing reconnects by itself, because a rebooted
instrument has lost its settings and the driver has to set it up again.

PyVISA is an optional dependency (``pip install 'labmux[visa]'``) and is
imported only when a transport is built.  None of this has been run against
real instruments: it was developed against PyVISA's simulation backend
(pyvisa-sim) and by reading the source of PyVISA and pyvisa-py.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import math
import queue
import re
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any

from labmux.errors import (
    CommandTimeoutError,
    CommunicationError,
    ConfigurationError,
    DriverError,
    LabmuxError,
)
from labmux.transports.base import StreamTransport, dropped_too

__all__ = ["VisaTransport"]

_log = logging.getLogger(__name__)

#: Bytes asked for per VISA read while looking for a terminator (PyVISA's own default).
_CHUNK_SIZE = 20 * 1024
#: How often an idle worker checks that its event loop still exists.
_IDLE_POLL_S = 1.0
#: How long ``close()`` waits for a VISA call that is still in progress.
_CLOSE_WAIT_S = 2.0
#: Loading a VISA library is local work, but slow on small computers.
_LOAD_TIMEOUT_S = 30.0
#: How long to wait for the list of instruments that goes into a "not found" hint.
_LIST_TIMEOUT_S = 2.0
#: Internal deadlines end this much before the caller's, so that the more specific error wins.
_HEADROOM_S = 0.005
#: The share of ``resync_timeout_s`` that this transport uses itself, so that its own account of
#: what is wrong comes before the base class gives up with a less specific one.
_RESYNC_SHARE = 0.9
#: Largest finite VISA timeout in milliseconds (0xFFFFFFFF means "wait forever").
_MAX_TIMEOUT_MS = 0xFFFFFFFE
#: VISA status codes after which the session cannot be used any more.
_FATAL_STATUS = (
    "error_connection_lost",
    "error_invalid_object",
    "error_machine_not_available",
    "error_resource_not_found",
    "error_no_listeners",
)

#: An escape as YAML reads it in double quotes only; elsewhere it stays these very characters.
_ESCAPE = re.compile(r"\\(?:[0abefnrtv]|x[0-9A-Fa-f]{2}|u[0-9A-Fa-f]{4})")

#: PyVISA shares one resource manager per VISA library and creates it without
#: locking; a lab opens its devices concurrently, each on its own worker thread.
_LIBRARY_LOCK = threading.Lock()

_LOST_HINT = (
    "The instrument was switched off, unplugged or rebooted, or the adapter or network dropped out. "
    "Check power and cabling, then reconnect the device; a rebooted instrument has lost its settings."
)
_IO_HINT = (
    "Check the cabling and that no other program is talking to the instrument, then retry. "
    "Reconnect the device if the error persists."
)
_BUSY_HINT = (
    "A blocking VISA call cannot be interrupted: it returns when its own time limit expires. "
    "Retry after that, and keep read time limits short (poll instead of waiting in one long read) "
    "so that urgent commands are never stuck behind a blocked read."
)
_SLOW_HINT = (
    "A blocking VISA call cannot be interrupted: it returns when the VISA library lets it, which can be "
    "later than the time limit it was given (GPIB drivers round time limits up). Retry in a moment; "
    "what that read finds still counts. If it happens regularly, raise resync_timeout_s."
)
_CLOSED_HINT = "Another task closed or disconnected this device; reconnect it before using it again."
_LOOP_HINT = (
    "A transport belongs to the event loop it was opened in. Do all work with a lab inside one event "
    "loop (a single asyncio.run call) and close its devices before that loop ends."
)


def _pyvisa() -> Any:
    """Import PyVISA on first use: it is an optional dependency."""
    try:
        import pyvisa
    except ImportError as exc:
        raise ConfigurationError(
            "the visa transport needs the PyVISA package, which is not installed",
            hint="Install it with: pip install 'labmux[visa]'",
        ) from exc
    return pyvisa


def _text(setting: str, value: object, example: str) -> str:
    if not isinstance(value, str):
        raise ConfigurationError(
            f"visa transport: {setting} must be text, not {type(value).__name__}",
            hint=f"For example {setting}: {example}",
        )
    return value


def _shown(value: object, limit: int = 80) -> str:
    """``repr(value)`` for a message, cut when the value is of absurd size."""
    try:
        text = repr(value)
    except Exception:  # a whole number too long for Python to print, or a broken __repr__
        text = f"<{type(value).__name__}>"
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _positive(setting: str, value: object) -> float:
    """A positive, finite number of seconds.

    A number may also come as text, as it does for the other transports:
    ``${NAME}`` substitution in a lab configuration and YAML's reading of
    ``5e-1`` both deliver strings.
    """
    number = math.nan
    with contextlib.suppress(ValueError, OverflowError):
        if isinstance(value, int | float | str) and not isinstance(value, bool):
            number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ConfigurationError(
            f"visa transport: {setting} must be a positive number of seconds, not {_shown(value)}",
            hint=f"For example {setting}: 2.0",
        )
    return number


def _termination(setting: str, value: object, codec: str) -> str:
    """A termination as text that ``codec`` can write."""
    text = _text(setting, value, '"\\n"')
    if _ESCAPE.search(text):
        # In YAML, escapes work only inside double quotes; '\r\n' and a bare \r\n are four
        # ordinary characters, which no instrument sends, so every reply would time out.
        raise ConfigurationError(
            f"visa transport: {setting} is {_shown(text)}: a backslash and what follows it as they "
            "stand, not the control character they are meant to be",
            hint=f'In YAML, escapes work in double quotes only: {setting}: "\\r\\n"',
        )
    try:
        text.encode(codec)
    except (UnicodeError, LookupError) as exc:
        raise ConfigurationError(
            f"visa transport: the terminations cannot be written in {codec}",
            hint="Use plain characters such as '\\n' or '\\r\\n', or another text encoding.",
        ) from exc
    return text


def _milliseconds(seconds: float) -> int:
    """A VISA timeout attribute for ``seconds``: never 0 ("do not wait") and never infinite."""
    if seconds >= _MAX_TIMEOUT_MS / 1000:
        return _MAX_TIMEOUT_MS
    return max(1, math.ceil(seconds * 1000))


def _brief(exc: BaseException) -> str:
    """One bounded line describing an exception from a VISA backend."""
    # Backends wrap the real reason in a traceback, sometimes as its repr; it is on the last line.
    lines = [line.strip() for line in str(exc).replace("\\n", "\n").splitlines()]
    lines = [line for line in lines if any(character.isalnum() for character in line)]
    text = lines[0] if lines else ""
    if len(lines) > 1:
        text = f"{text} ... {lines[-1]}"
    if len(text) > 300:
        text = text[:297] + "..."
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


class _NotAnInstrumentError(Exception):
    """The resource opened, but it is not something one exchanges messages with."""


class _Call:
    """One call into the VISA library, made by the worker thread.

    The event loop may stop waiting for a call, but it cannot take a call back
    once the worker is inside the VISA library.  The two-step state here
    records which of the two happened first.
    """

    __slots__ = ("_lock", "_state", "deliver", "done", "error", "function", "label", "result", "silence")

    def __init__(
        self,
        label: str,
        function: Callable[[], Any],
        deliver: Callable[[Any], None] | None = None,
        silence: Callable[[], None] | None = None,
    ) -> None:
        self.label = label
        self.function = function
        #: Called on the event loop with the result, whether or not anybody still waits for it.
        self.deliver = deliver
        #: Called on the event loop when the call ended with a VISA timeout, likewise.
        self.silence = silence
        self.done = asyncio.Event()
        self.result: Any = None
        self.error: BaseException | None = None
        self._lock = threading.Lock()
        self._state = "queued"

    def begin(self) -> bool:
        """Worker thread: claim the call.  False when its caller withdrew it first."""
        with self._lock:
            if self._state != "queued":
                return False
            self._state = "running"
            return True

    def withdraw(self) -> bool:
        """Event loop: take the call back.  False when the worker has already begun it."""
        with self._lock:
            if self._state != "queued":
                return False
            self._state = "withdrawn"
            return True


class _Session:
    """One open VISA session: the worker thread and the event-loop side of its state.

    A new object is made for every ``open()``, so a VISA call that returns for
    a session closed long ago cannot disturb its successor.  Methods and
    attributes whose names start with ``_w_`` belong to the worker thread;
    everything else is used on the event loop only.
    """

    def __init__(
        self, name: str, backend: str | None, open_timeout_s: float, loop: asyncio.AbstractEventLoop
    ) -> None:
        self.name = name
        self.backend = backend
        self.open_timeout_s = open_timeout_s
        self.loop = loop
        #: Bytes received from the instrument and not yet handed to a caller.
        self.buffer = bytearray()
        #: The instrument ended its message (END) right after the buffered bytes.
        self.ended = False
        #: A resynchronising read found the instrument silent, and no VISA call was made since.
        self.settled = False
        self.closed = False
        #: Why the session is unusable, once a VISA call reported the connection gone.
        self.failure: str | None = None
        #: Why the operation in progress gave up, when the base class's time limit came at the same
        #: moment as the session's own and won (see ``_settle`` and ``resync``); the transport
        #: reports this instead.
        self.busy: CommandTimeoutError | None = None
        self._calls: queue.SimpleQueue[_Call | None] = queue.SimpleQueue()
        #: The call handed to the worker and not yet returned by it.
        self._current: _Call | None = None
        #: A read that was still in progress when input was to be discarded (see ``discard``).
        self._unasked: _Call | None = None
        self._exited = asyncio.Event()
        self._thread = threading.Thread(target=self._w_run, name=f"labmux-visa:{name}", daemon=True)
        self._w_manager: Any = None
        self._w_resource: Any = None
        self._w_timeout_ms: int | None = None
        self._w_termchar: int | None = None
        self._w_termchar_known = False

    # -- worker thread ------------------------------------------------------

    def _w_run(self) -> None:
        try:
            while True:
                try:
                    call = self._calls.get(timeout=_IDLE_POLL_S)
                except queue.Empty:
                    if self.loop.is_closed():
                        # Nobody can use or close this session any more.
                        break
                    continue
                if call is None:
                    break
                if not call.begin():
                    continue
                try:
                    call.result = call.function()
                except BaseException as exc:
                    call.error = exc
                try:
                    self.loop.call_soon_threadsafe(self._finished, call)
                except RuntimeError:
                    break  # the event loop is closed
        finally:
            self._w_release()
            with contextlib.suppress(RuntimeError):
                self.loop.call_soon_threadsafe(self._exited.set)

    def _w_release(self) -> None:
        resource, self._w_resource = self._w_resource, None
        if resource is None:
            return
        try:
            resource.close()
        except Exception as exc:
            # Closing a session whose connection is already gone fails; nothing is left to undo.
            _log.debug("closing VISA resource %s failed: %s", self.name, _brief(exc))

    def _w_load(self) -> None:
        pyvisa = _pyvisa()
        with _LIBRARY_LOCK:
            self._w_manager = pyvisa.ResourceManager(self.backend or "")

    def _w_open(self) -> None:
        pyvisa = _pyvisa()
        manager = self._w_manager
        timeout_ms = _milliseconds(self.open_timeout_s)
        resource = manager.open_resource(self.name, open_timeout=timeout_ms)
        # From here on the worker closes the session when it stops, whatever happens next.
        self._w_resource = resource
        if not resource.session:
            # pyvisa-sim hands out session 0 for a resource it does not know instead of raising.
            handle, status = manager.open_bare_resource(self.name, open_timeout=timeout_ms)
            if handle:
                manager.visalib.close(handle)
            if status >= 0:
                status = pyvisa.constants.StatusCode.error_resource_not_found
            raise pyvisa.errors.VisaIOError(int(status))
        if not isinstance(resource, pyvisa.resources.MessageBasedResource):
            raise _NotAnInstrumentError(type(resource).__name__)

    def _w_list(self) -> list[str]:
        return [str(name) for name in self._w_manager.list_resources()]

    def _w_configure(self, timeout_ms: int, termchar: int | None, *, keep_termchar: bool = False) -> None:
        pyvisa = _pyvisa()
        resource = self._w_resource
        attribute = pyvisa.constants.ResourceAttribute
        status_code = pyvisa.constants.StatusCode
        # A backend that rounds a time limit to the nearest value it supports says so with a warning.
        with resource.ignore_warning(status_code.warning_nonsupported_attribute_state):
            if timeout_ms != self._w_timeout_ms:
                self._w_timeout_ms = None
                self._w_set(resource, attribute.timeout_value, timeout_ms)
                self._w_timeout_ms = timeout_ms
            if keep_termchar or (self._w_termchar_known and termchar == self._w_termchar):
                return
            self._w_termchar_known = False
            if termchar is None:
                self._w_set(resource, attribute.termchar_enabled, pyvisa.constants.VI_FALSE)
            else:
                self._w_set(resource, attribute.termchar, termchar)
                self._w_set(resource, attribute.termchar_enabled, pyvisa.constants.VI_TRUE)
            self._w_termchar, self._w_termchar_known = termchar, True

    @staticmethod
    def _w_set(resource: Any, attribute: Any, value: Any) -> None:
        status = resource.set_visa_attribute(attribute, value)
        if status < 0:  # backends written in Python may return the error instead of raising it
            raise _pyvisa().errors.VisaIOError(int(status))

    def _w_read(self, count: int, termchar: int | None, timeout_ms: int) -> tuple[bytes, bool]:
        """One ``viRead``.  Returns the bytes and whether the instrument ended its message."""
        pyvisa = _pyvisa()
        resource = self._w_resource
        status_code = pyvisa.constants.StatusCode
        self._w_configure(timeout_ms, termchar)
        with resource.ignore_warning(
            status_code.success_device_not_present, status_code.success_max_count_read
        ):
            data, status = resource.visalib.read(resource.session, count)
        if status < 0:
            raise pyvisa.errors.VisaIOError(int(status))
        return bytes(data), status == status_code.success

    def _w_write(self, data: bytes, timeout_ms: int) -> int:
        """One ``viWrite``: one VISA message, END asserted with the last byte."""
        pyvisa = _pyvisa()
        resource = self._w_resource
        self._w_configure(timeout_ms, None, keep_termchar=True)
        count, status = resource.visalib.write(resource.session, data)
        if status < 0:
            raise pyvisa.errors.VisaIOError(int(status))
        return len(data) if count is None else int(count)

    # -- event loop: plumbing -------------------------------------------------

    def _finished(self, call: _Call) -> None:
        if self._current is call:
            self._current = None
        unasked = call is self._unasked
        if unasked:
            self._unasked = None
        try:
            if call.error is None:
                if call.deliver is not None and not unasked:
                    call.deliver(call.result)
            elif self._is_timeout(call.error):
                if call.silence is not None:
                    call.silence()
            elif call.label in ("read", "write"):
                # Remember a lost connection even when nobody waits for this call any more.
                self._failure(call.error, call.label)
        finally:
            call.done.set()

    def _absorb(self, result: tuple[bytes, bool]) -> None:
        data, ended = result
        self.buffer += data
        self.ended = ended

    def _take(self, count: int) -> bytes:
        data = bytes(self.buffer[:count])
        del self.buffer[:count]
        if not self.buffer:
            self.ended = False
        return data

    def _drop(self) -> bytes:
        dropped = bytes(self.buffer)
        self.buffer.clear()
        self.ended = False
        return dropped

    def _check(self, what: str) -> None:
        if self.closed:
            raise CommunicationError(f"{what}: the transport has been closed", hint=_CLOSED_HINT)
        if self.failure is not None:
            raise CommunicationError(f"{what}: {self.failure}", hint=_LOST_HINT)
        if self._elsewhere():
            raise CommunicationError(
                f"{what}: VISA resource {self.name} was opened in another event loop, which cannot be "
                "reached from this one",
                hint=_LOOP_HINT,
            )

    def _elsewhere(self) -> bool:
        """Called from another event loop than the one the worker thread reports to.

        A program that forgot to close the transport before its event loop ended
        and carries on in a new loop gets here.  Nothing the worker did could
        ever be delivered, so every call would run into its time limit.
        """
        return asyncio.get_running_loop() is not self.loop

    async def _run(self, call: _Call, what: str) -> None:
        """Hand ``call`` to the worker and wait for it.  The outcome is left on the call."""
        self._current = call
        self.settled = False
        self._calls.put(call)
        try:
            await call.done.wait()
        except BaseException:
            # The caller gave up: its time limit expired or its task was cancelled.
            if call.withdraw() and self._current is call:
                self._current = None  # the worker never began it: nothing was sent or read
            raise
        if self.closed:
            self._check(what)

    async def _settle(self, deadline: float, what: str) -> None:
        """Wait for a call that an earlier caller gave up on while the worker was inside it."""
        call = self._current
        if call is None:
            return
        limit = deadline - _HEADROOM_S
        try:
            async with asyncio.timeout_at(limit):
                await call.done.wait()
        except TimeoutError:
            raise self._still_busy(what, call) from None
        except asyncio.CancelledError:
            if not call.done.is_set() and self.loop.time() >= limit:
                # This wait's own limit had run out as well.  An event loop that wakes up late (on
                # a busy computer) handles both limits in the same pass, and then the caller's own
                # wins: it would say that the instrument did not answer, when it was this session
                # that was still busy.  The transport reports this instead (see VisaTransport._guard).
                self.busy = self._still_busy(what, call)
            raise
        self._check(what)

    def _slow_read(self, what: str, quiet_s: float) -> CommandTimeoutError:
        return CommandTimeoutError(
            f"{what}: the read that waits {quiet_s:g} s for VISA resource {self.name} to fall "
            "silent has not come back yet",
            hint=_SLOW_HINT,
        )

    def _still_busy(self, what: str, call: _Call) -> CommandTimeoutError:
        return CommandTimeoutError(
            f"{what}: the VISA session of {self.name} is still inside an earlier {call.label} "
            "that was cancelled or timed out",
            hint=_BUSY_HINT,
        )

    def _is_timeout(self, exc: BaseException) -> bool:
        pyvisa = _pyvisa()
        return (
            isinstance(exc, pyvisa.errors.VisaIOError)
            and exc.error_code == pyvisa.constants.StatusCode.error_timeout
        )

    def _failure(self, exc: BaseException, what: str) -> CommunicationError:
        """Translate what a VISA call raised; remember it when the session is gone for good."""
        pyvisa = _pyvisa()
        if isinstance(exc, pyvisa.errors.VisaIOError):
            reason = f"{exc.abbreviation}: {exc.description}"
            fatal = any(
                exc.error_code == getattr(pyvisa.constants.StatusCode, name, None) for name in _FATAL_STATUS
            )
        elif isinstance(exc, pyvisa.errors.InvalidSession):
            reason, fatal = "the VISA session was closed underneath the transport", True
        else:
            # Backends let their own exceptions through (a USB or socket error, typically
            # when the device is gone).  The state of the session is unknown: fail closed.
            reason, fatal = _brief(exc), True
        if not fatal:
            return CommunicationError(f"{what}: VISA error on {self.name}: {reason}", hint=_IO_HINT)
        self.failure = f"VISA resource {self.name}: the connection to the instrument is gone ({reason})"
        return CommunicationError(f"{what}: {self.failure}", hint=_LOST_HINT)

    def _silence(self) -> None:
        """A resynchronising read ended in silence: nothing of an earlier exchange is still to come.

        That holds whether or not its caller waited for the end of it.  Without this, a VISA library
        that outstays its time limits would be asked to resynchronise again by every new exchange
        and never get there.  (No other call can have been started meanwhile: every operation first
        waits for the call in progress.)
        """
        self.settled = True

    async def _read_once(
        self, count: int, termchar: int | None, timeout_s: float, what: str, *, quiet: bool = False
    ) -> bool:
        """One VISA read; its bytes go to the buffer.  False when VISA reports a timeout.

        ``quiet`` marks a read whose only purpose is to find the instrument silent.
        """
        function = functools.partial(self._w_read, count, termchar, _milliseconds(timeout_s))
        call = _Call("read", function, self._absorb, self._silence if quiet else None)
        await self._run(call, what)
        if call.error is None:
            return True
        if self._is_timeout(call.error):
            return False
        raise self._failure(call.error, what) from call.error

    # -- event loop: operations -------------------------------------------------

    async def open(self) -> None:
        """Start the worker, load the VISA library and open the resource."""
        try:
            self._thread.start()
        except RuntimeError as exc:
            raise CommunicationError(
                f"cannot start a worker thread for VISA resource {self.name}: {exc}",
                hint="The process is out of threads or memory; close other programs and retry.",
            ) from exc
        try:
            await self._open()
        except BaseException:
            # Do not leave a thread or a half-open session behind.  When the VISA library
            # is still inside the open call, the worker closes the session once it returns.
            await self.shutdown(0.0 if self._current is not None else _CLOSE_WAIT_S)
            raise

    async def _open(self) -> None:
        what = f"cannot open VISA resource {self.name}"
        load = _Call("library load", self._w_load)
        try:
            async with asyncio.timeout(_LOAD_TIMEOUT_S):
                await self._run(load, what)
        except TimeoutError:
            raise CommunicationError(
                f"{what}: loading the VISA library did not finish within {_LOAD_TIMEOUT_S:g} s",
                hint="The VISA installation appears to hang; check it with the vendor's own tools.",
            ) from None
        if load.error is not None:
            if isinstance(load.error, LabmuxError):
                raise load.error
            raise ConfigurationError(
                f"{what}: cannot load the VISA backend {self.backend or 'system VISA library'!r}: "
                f"{_brief(load.error)}",
                hint=self._backend_hint(),
            ) from load.error

        limit = self.open_timeout_s + min(1.0, self.open_timeout_s)
        attempt = _Call("open", self._w_open)
        try:
            async with asyncio.timeout(limit):
                await self._run(attempt, what)
        except TimeoutError:
            raise CommunicationError(
                f"{what}: the VISA library did not answer within {limit:g} s",
                hint="The instrument or its network address does not respond. Check power, cabling "
                "and the address in the resource string.",
            ) from None
        if attempt.error is not None:
            raise await self._open_failure(attempt.error, what) from attempt.error

    def _backend_hint(self) -> str:
        backend = self.backend or ""
        if backend.endswith("@py"):
            return "The pyvisa-py backend is missing or failed to load. Install it with: pip install 'labmux[visa]'"
        if backend.endswith("@sim"):
            return (
                "The simulation backend needs pyvisa-sim (pip install pyvisa-sim) and, before the '@', "
                "the path of a readable YAML device definition."
            )
        if not backend:
            return (
                "No system VISA library (NI-VISA, Keysight IO Libraries, R&S VISA) was found. Install one, "
                "or use the pure-Python backend: pip install 'labmux[visa]' and set backend: '@py'."
            )
        return (
            "backend is a PyVISA library specifier: leave it out for the system VISA library, '@py' for "
            "pyvisa-py, or '/path/to/the/visa/library@ivi' for a particular library file."
        )

    async def _open_failure(self, exc: BaseException, what: str) -> LabmuxError:
        pyvisa = _pyvisa()
        status = pyvisa.constants.StatusCode
        if isinstance(exc, _NotAnInstrumentError):
            return ConfigurationError(
                f"{what}: it is a {exc} resource, not a message-based instrument",
                hint="Use an INSTR or SOCKET resource, for example GPIB0::12::INSTR.",
            )
        if not isinstance(exc, pyvisa.errors.VisaIOError):
            return CommunicationError(
                f"{what}: {_brief(exc)}",
                hint="Check the resource string and that the VISA backend supports this kind of interface.",
            )
        reason = f"{exc.abbreviation}: {exc.description}"
        if exc.error_code == status.error_invalid_resource_name:
            return ConfigurationError(
                f"{what}: {reason}",
                hint="resource must be a VISA resource string such as TCPIP0::192.168.1.20::INSTR, "
                "USB0::0x1AB1::0x0E11::DP8C1234::INSTR or GPIB0::12::INSTR.",
            )
        if exc.error_code == status.error_resource_not_found:
            return CommunicationError(f"{what}: {reason}", hint=await self._not_found_hint())
        if exc.error_code in (status.error_resource_busy, status.error_resource_locked):
            hint = (
                "Another program or another VISA session holds the instrument. Close the vendor software "
                "or the other session, then reconnect."
            )
        elif exc.error_code == status.error_timeout:
            hint = "The instrument did not answer in time. Check power, cabling and the address."
        else:
            hint = (
                "Check that the instrument is powered and connected, that the address in the resource "
                "string is right and that no other program is using it."
            )
        return CommunicationError(f"{what}: {reason}", hint=hint)

    async def _not_found_hint(self) -> str:
        """Say what the VISA library does see: the usual cause is a wrong address or serial number."""
        advice = "Check power, cabling and the address or serial number in the resource string."
        listing = _Call("resource scan", self._w_list)
        try:
            async with asyncio.timeout(_LIST_TIMEOUT_S):
                await self._run(listing, "resource scan")
        except TimeoutError:
            return advice
        if listing.error is not None or not listing.result:
            return f"This VISA library sees no instruments at all. {advice}"
        seen = ", ".join(listing.result[:20])
        return f"This VISA library sees: {seen}. {advice}"

    async def shutdown(self, patience_s: float) -> None:
        """Stop the worker and let it close the VISA session.  Raises nothing but cancellation."""
        self.closed = True
        current = self._current
        if current is not None:
            # A call the worker has not begun must not be made any more.
            current.withdraw()
        self._calls.put(None)
        if current is not None:
            # Whoever waits for a call in progress finds the session closed instead.  A waiter left
            # behind by an event loop that was closed under it cannot be woken; that is no reason
            # for close() to fail.
            with contextlib.suppress(RuntimeError):
                current.done.set()
        if not self._thread.is_alive():
            return
        if self._elsewhere():
            # The worker announces its end to the loop it was started for, which is not this one,
            # and an asyncio.Event cannot be shared between loops: watch the thread instead.
            limit = time.monotonic() + patience_s
            while self._thread.is_alive() and time.monotonic() < limit:  # noqa: ASYNC110
                await asyncio.sleep(_HEADROOM_S)
            return
        try:
            async with asyncio.timeout(patience_s):
                await self._exited.wait()
        except TimeoutError:
            if patience_s > 0:
                _log.warning(
                    "VISA resource %s: a %s is still in progress %g s after closing; the session "
                    "is closed as soon as the VISA library returns",
                    self.name,
                    current.label if current is not None else "close",
                    patience_s,
                )
            return
        # The worker's last act was to announce its exit; give the thread itself the moment it
        # needs to finish, so that a closed transport has verifiably no thread left.
        self._thread.join(0.2)

    async def write(self, data: bytes, deadline: float) -> None:
        self._check("write")
        if not data:
            # Nothing to send (VISA would make an empty message of it), but a session that is
            # closed or lost has been reported above, as for every other call.
            return
        try:
            await self._settle(deadline, "write")
        finally:
            # Given up waiting: the request does not go out, so what the read in progress brings
            # is not older than a request any more.  It is kept for whoever reads next.
            self._unasked = None
        remaining = deadline - self.loop.time()
        if remaining <= 0:
            raise TimeoutError
        call = _Call("write", functools.partial(self._w_write, data, _milliseconds(remaining)))
        await self._run(call, "write")
        if call.error is not None:
            if self._is_timeout(call.error):
                raise TimeoutError
            raise self._failure(call.error, "write") from call.error
        if call.result != len(data):
            raise CommunicationError(
                f"write: VISA resource {self.name} accepted only {call.result} of {len(data)} bytes",
                hint=_IO_HINT,
            )

    async def read_until(self, terminator: bytes, deadline: float) -> bytes:
        """One message: through ``terminator`` if it is there, else to the instrument's END."""
        termchar = terminator[-1] if terminator else None
        searched = 0
        self._unasked = None  # whoever reads wants what there is
        while True:
            self._check("read")
            if terminator:
                index = self.buffer.find(terminator, searched)
                if index >= 0:
                    return self._take(index + len(terminator))
                searched = max(0, len(self.buffer) - len(terminator) + 1)
            if self.ended:
                return self._take(len(self.buffer))
            await self._fill(_CHUNK_SIZE, termchar, deadline)

    async def read_exactly(self, count: int, deadline: float) -> bytes:
        self._unasked = None
        while True:
            self._check("read")
            if len(self.buffer) >= count:
                return self._take(count)
            await self._fill(count - len(self.buffer), None, deadline)

    async def _fill(self, count: int, termchar: int | None, deadline: float) -> None:
        """Get more bytes into the buffer: from a read still in progress, else from a new one."""
        if self._current is not None:
            # An earlier caller gave up on this call.  If it is a read, its bytes are the
            # next bytes of the stream and land in the buffer; either way it has to end first.
            await self._settle(deadline, "read")
            return
        remaining = deadline - self.loop.time()
        if remaining <= 0 or not await self._read_once(count, termchar, remaining, "read"):
            raise TimeoutError

    def discard(self) -> None:
        """Forget every byte that arrived unasked, without waiting for anything.

        A read that its caller gave up on may still be inside the VISA library.  What it brings
        came unasked too, but it cannot be waited for here.  The request that follows waits for
        that read in any case, and what the read returns until then is dropped as it comes in.
        That holds until the next operation: a write that gives up waiting, or a read, leaves
        those bytes to whoever reads next.
        """
        self._drop()
        self._unasked = self._current

    async def resync(self, quiet_s: float, budget_s: float) -> bytes | None:
        """Bring the session back into step with the instrument after an exchange was cut short.

        VISA cannot say whether a reply is still waiting in the instrument; the only way to find
        out is to read.  So this reads, and throws away, until one read has found the instrument
        silent for ``quiet_s``.  It writes nothing.  A call that an earlier caller gave up on is
        waited for first; all of it together may take ``budget_s``.

        Returns what it threw away (``None``: more than is worth an account), the bytes that
        the call an earlier caller gave up on brought included.  Raises when the session is not
        back in step: the caller must not write then.
        """
        what = "resynchronising"
        self._check(what)
        started = self.loop.time()
        deadline = started + budget_s
        self._unasked = None
        await self._settle(deadline, what)
        data = self._drop()
        dropped = len(data)
        account = dropped_too(bytearray(), data)
        while not self.settled:
            try:
                # The read is told to give up after quiet_s, but only the VISA library can make
                # it do so.  The caller is not left waiting for a library that does not.
                async with asyncio.timeout_at(deadline):
                    more = await self._read_once(_CHUNK_SIZE, None, quiet_s, what, quiet=True)
            except TimeoutError:
                raise self._slow_read(what, quiet_s) from None
            except asyncio.CancelledError:
                if self.loop.time() >= deadline:
                    # This wait's own limit had run out as well, and a late event loop let the base
                    # class's limit win (as in _settle).  The transport reports this instead (see
                    # VisaTransport._late_resync_account).
                    self.busy = self._slow_read(what, quiet_s)
                raise
            except CommunicationError as exc:
                if self.failure is not None or self.closed:
                    raise
                # Some instruments answer a read they did not expect with an error instead of
                # silence.  That is no reason to refuse the next exchange.
                _log.debug("VISA resource %s: resynchronising read failed: %s", self.name, exc.message)
                break
            data = self._drop()
            dropped += len(data)
            account = dropped_too(account, data)
            if not more:
                break
            if self.loop.time() + quiet_s > deadline:
                raise CommunicationError(
                    f"VISA resource {self.name} keeps sending data nobody asked for ({dropped} bytes "
                    f"discarded in {self.loop.time() - started:.1f} s)",
                    hint="An instrument that streams readings by itself cannot be queried reliably; "
                    "switch it to polled (query/response) operation.",
                )
        if dropped:
            _log.info(
                "VISA resource %s: discarded %d bytes left over from an earlier exchange", self.name, dropped
            )
        return None if account is None else bytes(account)


class VisaTransport(StreamTransport):
    """Talk to an instrument through a VISA library (GPIB, USBTMC, VXI-11, HiSLIP, ...).

    Configuration::

        transport:
          type: visa
          resource: "TCPIP0::192.168.1.20::INSTR"
          backend: "@py"        # optional
          timeout_s: 2.0

    :param resource: VISA resource string, for example ``TCPIP0::192.168.1.20::INSTR`` (VXI-11),
        ``TCPIP0::192.168.1.20::hislip0::INSTR`` (HiSLIP), ``USB0::0x1AB1::0x0E11::DP8C1234::INSTR``
        (USBTMC) or ``GPIB0::12::INSTR``.  An alias defined in the VISA vendor's configuration tool
        works too.  Required.
    :param backend: PyVISA library specifier.  Leave it out (``None``) for the system VISA library
        (NI-VISA, Keysight IO Libraries, R&S VISA); ``"@py"`` selects the pure-Python pyvisa-py,
        ``"<file>.yaml@sim"`` the simulator pyvisa-sim, ``"/path/to/library@ivi"`` a particular
        library file.
    :param open_timeout_s: how long opening the resource may take (default 5).  It is passed to the
        VISA library and also bounds the wait for it, with a little slack for the library's own error.
    :param timeout_s: default time to wait for a reply (default 2).  Every call passes the time it
        has left to the VISA library as the VISA timeout.
    :param write_termination: appended to every ``send`` / ``ask`` (default ``"\\n"``).  Each write is
        one VISA message with END asserted (EOI on GPIB).
    :param read_termination: marks the end of a reply (default ``"\\n"``); its last byte is used as
        the VISA termination character.  A message that the instrument ends without it (END only,
        common on GPIB) is returned whole.
    :param encoding: text encoding of the string helpers (default ``"ascii"``).  It has to be
        ASCII-compatible, as ``latin-1``, ``utf-8`` and ``cp1252`` are.
    :param resync_settle_s: after an exchange that was cut short - no reply in time, a request that
        was cancelled, a VISA call that failed - how long the instrument must have been silent
        before the next command is written (0.2 s unless set; see
        :class:`~labmux.transports.base.StreamTransport`).  It is the time limit of the VISA read
        that looks for the late reply, so the command that follows a timeout takes this much longer.
    :param resync_timeout_s: how long that may take altogether, the wait for a VISA call still in
        progress included, before the command is refused (2 s unless set).  Must be longer than
        ``resync_settle_s``; leave room for several times of it.

    As for the other transports, the time limits may be written as text (``"2"``, or what
    ``${NAME}`` substitution delivers).  In YAML, write terminations in double quotes
    (``"\\r\\n"``): in single quotes, or bare, the backslashes are ordinary characters, and that
    is refused.

    What to expect:

    * **Time limits and cancellation.**  A blocking VISA call cannot be interrupted.  When a read is
      cancelled or times out while the VISA library is still waiting, the session stays busy until
      the library returns - at the latest when that read's own time limit expires, later if the VISA
      library rounds time limits up, as GPIB drivers do.  Operations arriving meanwhile wait for it
      and otherwise fail with a timeout error that says so; they are never executed late.  A read
      waits within its own time limit, and so does a write - unless a reply to the exchange that
      was cut short may still come: then the write resynchronises first (next point), which may
      take up to ``resync_timeout_s`` and is not part of its own time limit.  A write that was
      already with the VISA library when its caller gave up is another matter: the instrument may
      still have got that command.  Keep read time limits short and poll, rather than parking one
      long read, so that a stop command is never stuck behind it.  But give a read the time its
      message needs: a VISA read that runs into its time limit in the middle of a message hands
      out nothing - the part that had arrived stays inside the VISA library and is lost - and the
      rest is what the next read gets.
    * **Late replies.**  After an exchange was cut short (timeout, cancellation, failed VISA call)
      the transport resynchronises before it writes again, whether through ``ask``, ``query``,
      ``send`` or ``write``: it reads until the instrument has been silent for ``resync_settle_s``
      and throws the bytes away - also when the transport was closed and opened again in between,
      because reconnecting does not empty the instrument's output queue.  When that cannot be done
      within ``resync_timeout_s``, nothing is sent: the command fails with a timeout error if the
      VISA library is still busy (retry), and with a :class:`~labmux.errors.CommunicationError`
      if the instrument does not stop sending.  Reads are not held up, so a driver that knows
      which reply is late may still read it.  A reply that arrives even later can still be
      mistaken for the answer to a newer command; no transport can prevent that without knowing
      the protocol.  On IEEE 488.2 instruments the resynchronising read can leave a
      "-420 Query UNTERMINATED" entry in the instrument's error queue.  The transport never
      sends a device clear by itself, and it does not resynchronise where it knows of no
      interrupted exchange: what another program, or an earlier run of this one, left unread in
      the instrument can answer the first command.
    * **Replies of several lines.**  VISA hands out one line per read and keeps the rest of the
      message in the instrument, out of the transport's sight.  A driver has to read every line
      of such a reply itself (``send`` and several ``receive`` inside ``exclusive()``).  After an
      ``ask`` that took only the first line, the next command is answered with the second,
      unless the instrument discards unread output when a new command arrives, as IEEE 488.2
      instruments do.
    * **Lost connections.**  When the VISA library reports the connection or session gone, or the
      backend fails with an error of its own, every later call fails at once with
      :class:`~labmux.errors.CommunicationError` until the transport is closed and opened again.
      GPIB has no connection: an instrument that was power-cycled between two commands is not
      noticed by this transport.
    * **One event loop.**  The transport belongs to the event loop it was opened in.  Used from
      another one - typically after a program let its loop end without closing the transport - every
      call fails at once with an error that says so.
    * ``read_until(b"")`` returns one whole VISA message.
    * For a raw TCP socket or a serial port the ``tcp`` and ``serial`` transports are the better
      choice: they need no VISA library and their reads can be cancelled at any time.

    Not run against real instruments yet; developed against PyVISA's simulation backend.
    """

    def __init__(
        self,
        *,
        resource: str,
        backend: str | None = None,
        open_timeout_s: float = 5.0,
        timeout_s: float = 2.0,
        write_termination: str = "\n",
        read_termination: str = "\n",
        encoding: str = "ascii",
        resync_settle_s: float | None = None,
        resync_timeout_s: float | None = None,
    ) -> None:
        name = _text("resource", resource, "TCPIP0::192.168.1.20::INSTR").strip()
        if not name or not name.isprintable():
            raise ConfigurationError(
                "visa transport: resource must be a VISA resource string",
                hint="For example resource: TCPIP0::192.168.1.20::INSTR or GPIB0::12::INSTR",
            )
        if backend is not None and not _text("backend", backend, "'@py'").strip():
            raise ConfigurationError(
                "visa transport: backend must not be empty",
                hint="Leave backend out for the system VISA library, or use '@py' for pyvisa-py.",
            )
        opening = _positive("open_timeout_s", open_timeout_s)
        limit = _positive("timeout_s", timeout_s)
        # The defaults of these two, and the rule that ties one to the other, are the base class's.
        resync: dict[str, float] = {}
        if resync_settle_s is not None:
            resync["resync_settle_s"] = _positive("resync_settle_s", resync_settle_s)
        if resync_timeout_s is not None:
            resync["resync_timeout_s"] = _positive("resync_timeout_s", resync_timeout_s)
        codec = _text("encoding", encoding, "ascii")
        try:
            # Unlike codecs.lookup, encoding something also refuses base64, zlib and the like.
            plain = "*IDN? 1.5\r\n".encode(codec) == b"*IDN? 1.5\r\n"
        except (LookupError, ValueError) as exc:
            raise ConfigurationError(
                f"visa transport: encoding {_shown(codec)} is not a text encoding that Python knows",
                hint="For example encoding: ascii (or latin-1, utf-8)",
            ) from exc
        if not plain:
            # UTF-16, EBCDIC and the like: every command would reach the instrument as garbage,
            # and every reply would be waited for in vain.
            raise ConfigurationError(
                f"visa transport: encoding {_shown(codec)} does not write plain commands as ASCII bytes",
                hint="Instruments expect ASCII-compatible text: use ascii, latin-1, utf-8 or the like.",
            )
        ending = _termination("read_termination", read_termination, codec)
        if not ending:
            raise ConfigurationError(
                "visa transport: read_termination must not be empty",
                hint="Give the character(s) that end a reply, usually '\\n'. A message that the "
                "instrument ends without it is still returned whole.",
            )
        beginning = _termination("write_termination", write_termination, codec)
        # Fail when the configuration is loaded, not at the first command.
        _pyvisa()
        super().__init__(
            timeout_s=limit, write_termination=beginning, read_termination=ending, encoding=codec, **resync
        )
        self.resource = name
        self.backend = backend
        self.open_timeout_s = opening
        self._session: _Session | None = None

    async def _open(self) -> None:
        session = _Session(self.resource, self.backend, self.open_timeout_s, asyncio.get_running_loop())
        await session.open()
        self._session = session

    async def _close(self) -> None:
        session, self._session = self._session, None
        if session is not None:
            await session.shutdown(_CLOSE_WAIT_S)

    def _live(self, what: str) -> _Session:
        if self._session is None:
            raise CommunicationError(f"{what}: transport is not open", hint="Connect the device first.")
        return self._session

    def _deadline(self, session: _Session) -> float:
        """When the operation in progress has to be over, on the clock of the session's event loop."""
        limit = self.current_timeout_s
        if math.isnan(limit):
            # Nobody else checks what a driver passes, and no clock ever reaches "not a number".
            raise DriverError(
                "timeout_s must be a number of seconds, not nan", hint="For example timeout_s=2.0"
            )
        return session.loop.time() + limit

    async def _guard(
        self,
        operation: Callable[[], Awaitable[Any]],
        timeout_s: float | None,
        what: str,
        *,
        writing: bool = False,
    ) -> Any:
        # The base class reports an operation that ran out of time as one the instrument did not
        # answer.  When the session was still busy with an earlier call instead, say that.
        session = self._session
        if session is not None:
            session.busy = None
        try:
            return await super()._guard(operation, timeout_s, what, writing=writing)
        except CommandTimeoutError:
            busy = session.busy if session is not None else None
            if session is None or busy is None:
                raise
            session.busy = None
            raise busy from None

    async def _write(self, data: bytes) -> None:
        session = self._live("write")
        given: object = data  # a driver may pass anything, whatever the annotation says
        if not isinstance(given, bytes | bytearray | memoryview):
            # Caught here: inside the VISA library the mistake would look like a lost connection.
            raise DriverError(
                f"write: data must be bytes, not {type(given).__name__}",
                hint="Encode text first, or use send() / ask(), which encode and add the termination.",
            )
        await session.write(bytes(given), self._deadline(session))

    async def _read_until(self, terminator: bytes) -> bytes:
        session = self._live("read")
        given: object = terminator
        if not isinstance(given, bytes | bytearray):
            raise DriverError(
                f"read_until: the terminator must be bytes, not {type(given).__name__}",
                hint="For example read_until(b'\\r\\n'); receive() reads one line of text.",
            )
        return await session.read_until(bytes(given), self._deadline(session))

    async def _read_exactly(self, count: int) -> bytes:
        session = self._live("read")
        given: object = count
        if isinstance(given, bool) or not isinstance(given, int) or given < 0:
            raise DriverError(
                f"read_exactly: cannot read {_shown(given)} bytes",
                hint="Pass the number of bytes to read: a whole number, 0 or more.",
            )
        return await session.read_exactly(given, self._deadline(session))

    async def _discard_input(self) -> None:
        session = self._session
        if session is not None:
            session.discard()

    async def _resync(self) -> bytes | None:
        # The base class knows when an exchange was cut short - also across a reconnect, which does
        # not empty the instrument's output queue - and calls this before the next write.  Returning
        # tells it that the instrument is back in step, so everything else has to raise.
        session = self._live("resynchronising")
        session.busy = None
        return await session.resync(self.resync_settle_s, _RESYNC_SHARE * self.resync_timeout_s)

    def _late_resync_account(self) -> CommunicationError | None:
        # The session's share of resync_timeout_s ran out as well (see _Session.resync): its account
        # of why - a VISA call that has not come back - is the true one, not that the instrument
        # keeps sending.
        session = self._session
        busy = session.busy if session is not None else None
        if session is not None:
            session.busy = None
        return busy

    def describe(self) -> dict[str, Any]:
        return {
            "type": "visa",
            "resource": self.resource,
            "backend": self.backend,
            "timeout_s": self.timeout_s,
            "open_timeout_s": self.open_timeout_s,
            "write_termination": self.write_termination,
            "read_termination": self.read_termination,
            "encoding": self.encoding,
            "resync_settle_s": self.resync_settle_s,
            "resync_timeout_s": self.resync_timeout_s,
        }
