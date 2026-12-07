"""What the TCP and the serial transport share: the inbox of received bytes and the settings checks.

Both transports receive in the background - a pump task for TCP, a reader
thread for a serial port - into an :class:`Inbox`, and their reads wait on
it; both check constructor arguments that come straight from a lab
configuration with :class:`Settings`.  The pieces live here, in a private
module that both import, so that neither imports the other's private names.
See :mod:`labmux.transports.tcp` for why reads go through an inbox.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import math
from collections.abc import Callable, Iterator
from typing import Any

from labmux.errors import CommunicationError, ConfigurationError

__all__ = ["ONE_LOOP", "Failure", "Inbox", "Settings"]

#: What to do about a transport that is used outside the event loop it was opened in.  The
#: TCP and the serial transport say the same.
ONE_LOOP = (
    "A transport belongs to the event loop it was opened in - one asyncio.run() - and that loop "
    "may be over. Close the transport, once for every time it was opened, and open it again in "
    "the loop that uses it."
)


class Settings:
    """Checks for constructor arguments, which usually come straight from a lab configuration.

    YAML delivers numbers, booleans and strings; ``${NAME}`` substitution and
    exponent notation deliver strings only.  So numbers and booleans are also
    accepted as text, and everything else is refused with a message that names
    the setting and shows a valid example.
    """

    _TRUE = frozenset({"true", "yes", "on", "1"})
    _FALSE = frozenset({"false", "no", "off", "0"})

    def __init__(self, kind: str) -> None:
        self._kind = kind

    def error(self, name: str, value: object, expected: str, example: str) -> ConfigurationError:
        return ConfigurationError(
            f"{self._kind} transport: {name} must be {expected}, got {value!r}",
            hint=f"For example: {example}",
        )

    def text(self, name: str, value: object, *, example: str, shown: Callable[[str], str] = str) -> str:
        """A non-empty string without surrounding or embedded whitespace.

        ``shown`` turns the value into what the error message may repeat.  The
        settings checked here are addresses, and somebody may have written a
        password into one.
        """
        if not isinstance(value, str) or not value or any(c.isspace() or not c.isprintable() for c in value):
            repeated = shown(value) if isinstance(value, str) else value
            raise self.error(name, repeated, "a non-empty text without spaces", example)
        return value

    def flag(self, name: str, value: object, *, example: str) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        if isinstance(value, str) and value.strip().lower() in self._TRUE | self._FALSE:
            return value.strip().lower() in self._TRUE
        raise self.error(name, value, "true or false", example)

    def number(self, name: str, value: object, *, example: str, zero_ok: bool = False) -> float:
        """A finite number of seconds: positive, or not negative with ``zero_ok``."""
        number = math.nan
        if isinstance(value, (int, float, str)) and not isinstance(value, bool):
            with contextlib.suppress(ValueError, OverflowError):  # OverflowError: a huge whole number
                number = float(value)
        if not math.isfinite(number) or number < 0 or (number == 0 and not zero_ok):
            expected = "a number of seconds, zero or more" if zero_ok else "a positive number of seconds"
            raise self.error(name, value, expected, example)
        return number

    def whole(self, name: str, value: object, *, low: int, high: int, example: str) -> int:
        number: int | None = None
        if isinstance(value, int) and not isinstance(value, bool):
            number = value
        elif isinstance(value, float) and value.is_integer():
            number = int(value)
        elif isinstance(value, str):
            with contextlib.suppress(ValueError):
                number = int(value)
        if number is None or not low <= number <= high:
            raise self.error(name, value, f"a whole number from {low} to {high}", example)
        return number

    def stream(
        self,
        *,
        timeout_s: object,
        write_termination: object,
        read_termination: object,
        encoding: object,
        resync_settle_s: object,
        resync_timeout_s: object,
    ) -> dict[str, Any]:
        """Check the settings every stream transport has; returns them for ``StreamTransport.__init__``.

        The two ``resync_`` settings are passed on only when they were given.  Their defaults
        are the base class's, and so is the rule that ties one to the other.
        """
        if not isinstance(encoding, str):
            raise self.error("encoding", encoding, "the name of a text encoding", "encoding: ascii")
        checked: dict[str, Any] = {
            "timeout_s": self.number("timeout_s", timeout_s, example="timeout_s: 2"),
            "encoding": encoding,
        }
        for name, value, example in (
            ("resync_settle_s", resync_settle_s, "resync_settle_s: 0.2"),
            ("resync_timeout_s", resync_timeout_s, "resync_timeout_s: 2"),
        ):
            if value is not None:
                checked[name] = self.number(name, value, example=example)
        for name, value in (("write_termination", write_termination), ("read_termination", read_termination)):
            example = f'{name}: "\\r\\n"'
            if not isinstance(value, str) or (name == "read_termination" and not value):
                expected = "text" if name == "write_termination" else "at least one character"
                raise self.error(name, value, expected, example)
            if "\\r" in value or "\\n" in value:
                # In YAML, escapes work only inside double quotes; '\r\n' and a bare \r\n are four
                # ordinary characters, which no instrument sends, so every reply would time out.
                raise ConfigurationError(
                    f"{self._kind} transport: {name} is {value!r}: a backslash and a letter, "
                    "not a control character",
                    hint=f"In YAML, write it in double quotes: {example}",
                )
            try:
                value.encode(encoding)
            except LookupError:
                raise self.error(
                    "encoding",
                    encoding,
                    "a text encoding that Python knows",
                    "encoding: ascii (or latin-1, utf-8)",
                ) from None
            except UnicodeError:
                raise ConfigurationError(
                    f"{self._kind} transport: {name} {value!r} cannot be written in the encoding {encoding!r}",
                    hint="Use characters that exist in the encoding, or choose another encoding.",
                ) from None
            checked[name] = value
        return checked


@dataclasses.dataclass(frozen=True)
class Failure:
    """Why no more bytes will come."""

    message: str
    hint: str
    cause: BaseException | None


class Inbox:
    """Received bytes waiting to be read, and the reason if no more will come.

    Whatever receives - a pump task, or a reader thread through
    ``call_soon_threadsafe`` - only appends, with :meth:`feed`.  The read
    primitives wait here and take bytes out only at the moment they can return
    them, so cancelling a read or timing it out cannot lose or reorder a byte.

    The first failure reported with :meth:`fail` sticks.  Reads still hand out
    what arrived before it; after that they, and everything else that calls
    :meth:`check`, raise :class:`~labmux.errors.CommunicationError`.

    ``on_room(False)`` is called when ``limit`` bytes wait unread and nobody is
    reading, ``on_room(True)`` when that is over.  The receiver stops taking
    input from the operating system in between, which then applies its own flow
    control: an instrument that keeps talking to a driver that never listens
    must not be able to fill the memory.  While a read is waiting there is no
    limit, because the reply it waits for may be long.
    """

    def __init__(self, limit: int, on_room: Callable[[bool], None]) -> None:
        self._data = bytearray()
        self._limit = limit
        self._on_room = on_room
        self._room = True
        self._reading = False
        # Bytes at the front that read_until has searched already (without finding its terminator).
        self._searched = 0
        self._changed = asyncio.Event()
        self._failure: Failure | None = None

    def __len__(self) -> int:
        return len(self._data)

    @property
    def failed(self) -> bool:
        return self._failure is not None

    def feed(self, data: bytes) -> None:
        self._data += data
        self._changed.set()
        self._balance()

    def fail(self, message: str, hint: str, cause: BaseException | None = None) -> None:
        """Record that the connection is gone.  Only the first reason is kept."""
        if self._failure is None:
            self._failure = Failure(message, hint, cause)
        self._changed.set()

    def failure(self) -> CommunicationError | None:
        """A new exception for the recorded failure, or ``None`` while all is well."""
        if self._failure is None:
            return None
        error = CommunicationError(self._failure.message, hint=self._failure.hint)
        error.__cause__ = self._failure.cause
        return error

    def check(self) -> None:
        error = self.failure()
        if error is not None:
            raise error

    def clear(self) -> bytes:
        """Drop everything that has arrived and has not been read, and return it."""
        dropped = bytes(self._data)
        self._data.clear()
        self._searched = 0
        self._balance()
        return dropped

    async def read_until(self, terminator: bytes) -> bytes:
        """Return the bytes up to and including ``terminator``."""
        with self._wanted():
            self._searched = 0
            while True:
                index = self._data.find(terminator, self._searched)
                if index >= 0:
                    return self._take(index + len(terminator))
                # A long reply arrives in many pieces; the next search need not look again at
                # bytes that cannot start a match.
                self._searched = max(0, len(self._data) - len(terminator) + 1)
                await self._more()

    async def read_exactly(self, count: int) -> bytes:
        with self._wanted():
            while len(self._data) < count:
                await self._more()
            return self._take(max(count, 0))

    async def _more(self) -> None:
        """Wait until more bytes have arrived; raise if none will."""
        self.check()
        self._changed.clear()
        await self._changed.wait()

    def _take(self, count: int) -> bytes:
        data = bytes(self._data[:count])
        del self._data[:count]
        self._searched = 0
        return data

    @contextlib.contextmanager
    def _wanted(self) -> Iterator[None]:
        self._reading = True
        self._balance()
        try:
            yield
        finally:
            self._reading = False
            self._balance()

    def _balance(self) -> None:
        room = self._reading or len(self._data) < self._limit
        if room != self._room:
            self._room = room
            self._on_room(room)
