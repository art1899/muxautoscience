"""Raw TCP transport: instruments with an Ethernet port, and serial device servers.

A SCPI instrument listening on port 5025, a vendor ASCII protocol on some other
port, a serial-to-Ethernet converter in "raw socket" mode: each of them is one
TCP connection carrying a stream of bytes, and :class:`TcpTransport` is that
stream.

The connection is made with :func:`asyncio.open_connection`, but the read
primitives do not read from its stream reader.  One *pump* task per open
connection moves whatever arrives into a buffer that labmux owns (the
:class:`~labmux.transports._stream.Inbox`, shared with the serial transport),
and reads wait on that buffer.  The detour is what makes the failure paths
work:

* A read that is cancelled or times out loses nothing and misplaces nothing.
  It never held any bytes; they are all still in the inbox for the next read.
* Old input can really be thrown away before a new command goes out
  (``_discard_input``), so the late reply to a command that timed out is not
  taken for the answer to the next one.  A stream reader cannot be emptied
  without waiting for more.  The base class uses the same call, again and
  again, while it waits for the line to fall silent after an exchange that
  was cut short.
* Replies of any length work.  ``StreamReader.readuntil`` gives up at 64 KiB;
  binary blocks and long curves are longer than that.
* The pump sees the end of the connection when it happens, not when somebody
  next reads.  From then on every call fails at once with a
  :class:`~labmux.errors.CommunicationError` that says what happened.

There is no automatic reconnect, on purpose.  An instrument that restarted has
lost its settings, so the driver's ``on_connect`` has to run again, and that is
the Lab's decision: it closes the transport and opens it again.

Nothing here has been run against a real instrument.  The tests talk to small
servers on ``127.0.0.1``.
"""

from __future__ import annotations

import asyncio
import contextlib
import select
import socket
import sys
import weakref
from typing import Any

from labmux.errors import CommandTimeoutError, CommunicationError
from labmux.transports._stream import ONE_LOOP, Inbox, Settings
from labmux.transports.base import StreamTransport, dropped_too

__all__ = ["TcpTransport"]

#: Bytes taken from the stream reader in one go.
_CHUNK = 64 * 1024
#: With this many bytes unread and nobody reading, no more are taken in (see :class:`Inbox`).
_UNREAD_LIMIT = 4 * 1024 * 1024
#: The longest ``_discard_input`` keeps at it when the instrument never stops sending.
_DISCARD_LIMIT_S = 0.2
#: The longest ``close`` waits for unsent bytes to leave (the reply timeout, if that is shorter).
_CLOSE_GRACE_S = 1.0
#: Keepalive probing: seconds of silence before the first probe, seconds between probes,
#: unanswered probes before the connection counts as dead.  About a minute and a half in all.
_KEEPALIVE_IDLE_S, _KEEPALIVE_INTERVAL_S, _KEEPALIVE_PROBES = 30, 10, 6

_ONE_CLIENT = (
    "Many instruments accept only one client at a time: close other programs (vendor software, "
    "another labmux process) that are connected to it."
)
_RECONNECT = (
    "labmux does not reconnect on its own, because an instrument that restarted has lost its "
    "settings: reconnect the device so that it is initialised again."
)


# --------------------------------------------------------------------------


def _without_login(host: str) -> str:
    """``host`` as a message may repeat it: what stands before an ``@`` could be a password."""
    return "***@" + host.rpartition("@")[2] if "@" in host else host


def _os_holds_input(sock: Any) -> bool:
    """Ask the operating system, without waiting, whether unread input (or the end of the stream) is queued."""
    try:
        if sys.platform == "win32":
            readable, _, _ = select.select([sock], [], [], 0)
            return bool(readable)
        else:
            poller = select.poll()
            poller.register(sock.fileno(), select.POLLIN)
            return bool(poller.poll(0))
    except (AttributeError, OSError, ValueError):  # no socket to ask, or it is closed already
        return False


def _tune(sock: Any, *, nodelay: bool, keepalive: bool) -> None:
    """Apply the socket options.  An option the platform does not have keeps its default."""
    if sock is None:
        return
    options = [
        (socket.IPPROTO_TCP, socket.TCP_NODELAY, int(nodelay)),
        (socket.SOL_SOCKET, socket.SO_KEEPALIVE, int(keepalive)),
    ]
    if keepalive:
        # Left alone, most systems send the first probe after two hours.  A lab wants to know
        # sooner, and frequent probes also keep a firewall from forgetting an idle connection.
        idle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)
        timing = (
            (idle, _KEEPALIVE_IDLE_S),
            (getattr(socket, "TCP_KEEPINTVL", None), _KEEPALIVE_INTERVAL_S),
            (getattr(socket, "TCP_KEEPCNT", None), _KEEPALIVE_PROBES),
        )
        options += [(socket.IPPROTO_TCP, option, value) for option, value in timing if option is not None]
    for level, option, value in options:
        with contextlib.suppress(OSError):
            sock.setsockopt(level, option, value)


def _cannot_connect(where: str, exc: BaseException) -> CommunicationError:
    if isinstance(exc, (socket.gaierror, UnicodeError)):
        cause = "The host name cannot be resolved: check its spelling, or use the IP address."
    elif isinstance(exc, ConnectionRefusedError):
        cause = (
            "Nothing accepts connections there: check the address and the port, that the instrument is "
            "switched on, and that its remote (LAN / socket) interface is enabled."
        )
    else:
        cause = "Check the address, the cabling, and that the instrument is switched on and reachable from this network."
    return CommunicationError(
        f"cannot connect to {where}: {type(exc).__name__}: {exc}", hint=f"{cause} {_ONE_CLIENT}"
    )


class _Connection:
    """One open connection: asyncio's stream pair, the pump task, and the inbox it fills."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, where: str) -> None:
        loop = asyncio.get_running_loop()
        self._loop = loop
        self.where = where
        self._reader = reader
        self._writer = writer
        self._socket = writer.get_extra_info("socket")
        self._room = asyncio.Event()
        self._room.set()
        self.inbox = Inbox(_UNREAD_LIMIT, self._room_changed)
        # A selector loop reads a socket only when it polls, so the operating system knows exactly
        # what has not been delivered yet (see discard()).  Other loops - the proactor loop on
        # Windows - collect input in the background; they get two more passes to hand it over.
        self._quiet_passes = 1 if isinstance(loop, asyncio.SelectorEventLoop) else 3
        self._pump = loop.create_task(self._run(), name=f"labmux tcp pump {where}")

    def _room_changed(self, room: bool) -> None:
        if room:
            self._room.set()
        else:
            self._room.clear()

    def check_loop(self) -> None:
        """Raise unless called in the event loop that made the connection.

        asyncio's streams work in no other: what is written from another loop
        may well go out, but nothing that comes back is ever seen.
        """
        if asyncio.get_running_loop() is not self._loop:
            raise CommunicationError(
                f"connection to {self.where} was opened in another event loop than the one using it now",
                hint=ONE_LOOP,
            )

    async def _run(self) -> None:
        """The pump: move received bytes into the inbox until the connection ends."""
        try:
            while True:
                # Neither line suspends while there is room and the stream reader holds bytes, so
                # one step of this task empties the stream reader.  discard() counts on that.
                await self._room.wait()
                chunk = await self._reader.read(_CHUNK)
                if not chunk:
                    self._closed_by_peer()
                    return
                self.inbox.feed(chunk)
        except Exception as exc:  # asyncio hands over whatever ended the connection
            self._lost(exc)

    def _closed_by_peer(self) -> None:
        self.inbox.fail(
            f"connection to {self.where} was closed by the instrument",
            "It may have restarted, been switched off, dropped an idle connection, or given its "
            f"only client slot to another program. {_RECONNECT}",
        )

    def _lost(self, exc: BaseException) -> None:
        cause = "The instrument or the network path failed (power, cable, switch, a restart)."
        if isinstance(exc, TimeoutError):
            cause = (
                "The instrument stopped answering at the network level (power, cable, switch). If it "
                "is merely deaf while busy for more than a minute, set keepalive: false."
            )
        self.inbox.fail(
            f"connection to {self.where} was lost: {type(exc).__name__}: {exc}", f"{cause} {_RECONNECT}", exc
        )

    async def write(self, data: bytes) -> None:
        self.inbox.check()
        if _os_holds_input(self._socket):
            # Something has arrived that the event loop has not looked at yet - perhaps the end of
            # the stream.  Let the loop take it in first (a few passes: the socket's callback, then
            # the pump), so that a peer that has hung up is known before a command goes to it.
            for _ in range(2 + 2 * self._quiet_passes):
                await asyncio.sleep(0)
                if self.inbox.failed or self._reader.at_eof():
                    break
            self.inbox.check()
        if self._reader.at_eof():
            # The end of the stream has arrived and the pump has not got round to it.  Writing now
            # would look like a success while the bytes go to a peer that has hung up.
            self._closed_by_peer()
            self.inbox.check()
        try:
            self._writer.write(data)
            await self._writer.drain()
        except (OSError, RuntimeError) as exc:
            self._lost(exc)
        # Not only after an error.  A wait for the instrument to take the bytes also ends, without
        # a word, when the connection goes meanwhile - closed here, or by the instrument - and
        # the bytes that were still waiting go with it.  That is not a command that went out.
        self.inbox.check()

    async def discard(self) -> bytes | None:
        """Drop every byte that has arrived so far, wherever it is by now, and return them.

        Arrived bytes can be in three places: in the inbox, in the stream reader
        (with the pump already woken to fetch them), and in the operating
        system's socket buffer, where the event loop has not looked yet.  The
        last ones are the dangerous ones - a late reply sitting there would be
        delivered right after the next command is written.  So: ask the
        operating system, let the event loop run once, drop what turned up,
        and repeat until a pass finds nothing anywhere.  ``None`` when more was
        dropped than is worth an account (``DROPPED_KEPT_MAX``).
        """
        inbox = self.inbox
        loop = asyncio.get_running_loop()
        give_up = loop.time() + _DISCARD_LIMIT_S
        dropped = dropped_too(bytearray(), inbox.clear())
        quiet = 0
        while quiet < self._quiet_passes and not inbox.failed and loop.time() < give_up:
            pending = _os_holds_input(self._socket)
            # Callbacks run in the order they were scheduled: a pump that has been woken already
            # runs, and empties the stream reader, before this coroutine continues.
            await asyncio.sleep(0)
            if pending or len(inbox):
                dropped = dropped_too(dropped, inbox.clear())
                quiet = 0
            else:
                quiet += 1
        return None if dropped is None else bytes(dropped)

    def _stop(self) -> None:
        self.inbox.fail(
            f"connection to {self.where} is closed",
            "The transport was closed while this was waiting. Open it again before use.",
        )
        self._pump.cancel()

    def abort(self) -> None:
        """Drop the connection at once.  Unsent bytes are lost."""
        self._stop()
        self._writer.transport.abort()

    def drop(self) -> None:
        """Hang up from outside the connection's event loop, which may be over.  Unsent bytes are lost."""
        try:
            self._loop.call_soon_threadsafe(self.abort)  # where that loop still runs, it does the rest
        except RuntimeError:
            # The loop is closed, and asyncio can do nothing with this connection any more - not
            # even close it.  Hang up at the socket itself, so that the instrument has its client
            # slot back now and not only when the last reference to the connection has gone.
            with contextlib.suppress(RuntimeError):  # a read that was left waiting in that loop
                self.inbox.fail(
                    f"connection to {self.where} is closed",
                    "The transport was closed. Open it again before use.",
                )
            if self._socket is not None:
                with contextlib.suppress(OSError):
                    self._socket.shutdown(socket.SHUT_RDWR)

    async def close(self, grace_s: float) -> None:
        """Send what is still unsent (for at most ``grace_s``), then close.  Never raises."""
        if asyncio.get_running_loop() is not self._loop:
            self.drop()
            return
        self._stop()
        self._writer.close()
        # A task of its own, because a wait_closed() that is cancelled cannot be awaited again.
        gone = asyncio.get_running_loop().create_task(self._gone())
        try:
            await asyncio.wait({gone}, timeout=grace_s)
        finally:
            if not gone.done():
                # The peer does not take the rest, or the caller was cancelled.  Either way,
                # unsent bytes must not keep the socket open for ever.
                self._writer.transport.abort()
        await asyncio.wait({gone, self._pump})

    async def _gone(self) -> None:
        with contextlib.suppress(Exception):  # it reports again what ended the connection
            await self._writer.wait_closed()


class TcpTransport(StreamTransport):
    """A raw TCP connection to an instrument.

    For instruments with an Ethernet port that speak a byte protocol on a TCP
    port (SCPI on 5025, vendor ASCII protocols) and for serial device servers
    in raw-socket mode.  In a lab configuration::

        transport: {type: tcp, host: 192.168.1.20, port: 5025}

    :param host: IP address or host name of the instrument, and nothing else:
        the port is a setting of its own, and a raw TCP connection has no
        login, so ``user:password@`` is refused rather than carried around.
    :param port: TCP port, 1 to 65535.
    :param connect_timeout_s: how long opening may take before it fails.
    :param nodelay: send every command at once instead of letting the
        operating system collect small writes (``TCP_NODELAY``).  Leave it on
        for command/reply protocols.
    :param keepalive: probe a connection that has been silent for 30 s, so that
        an instrument which vanished without saying goodbye (power cut, cable
        pulled) is noticed after about a minute and a half instead of hours,
        and so that firewalls do not forget an idle connection.  Where the
        operating system does not allow setting the timing, its own (often two
        hours) applies.  Switch it off for an instrument whose network stack
        goes deaf for minutes while it is busy.
    :param timeout_s: default time to wait for a reply, and for a write to be
        taken by the operating system.
    :param write_termination: appended to every ``send`` / ``ask``.
    :param read_termination: marks the end of a reply line.
    :param encoding: text encoding for the string helpers.
    :param resync_settle_s: after an exchange that was cut short - no reply in
        time, a request that was cancelled - how long the line must have been
        silent before the next command is written, so that the late reply is
        not taken for that command's answer.  0.2 s unless set (see
        :class:`~labmux.transports.base.StreamTransport`); raise it for an
        instrument or a network that delivers a late reply in pieces with
        longer pauses between them.
    :param resync_timeout_s: how long to wait for that silence before the
        command is refused with a :class:`~labmux.errors.CommunicationError`
        (2 s unless set).  Must be longer than ``resync_settle_s``.

    The connection is opened once and kept.  When it ends - the instrument
    closes it, the network fails - every call raises
    :class:`~labmux.errors.CommunicationError` until the transport has been
    closed and opened again; it never reconnects by itself.  Many instruments
    serve one client at a time, so a transport that stays open also keeps
    other programs out.

    Two limits of TCP that no transport can lift: a command that was written
    is delivered late, not dropped, when the instrument is slow to read (so a
    write that timed out may still take effect); and a late reply that is
    still on its way when the next command goes out cannot be told from that
    command's answer.  The wait for silence after an exchange that was cut
    short (``resync_settle_s``) makes the second one rare, not impossible.
    """

    def __init__(
        self,
        *,
        host: str,
        port: int,
        connect_timeout_s: float = 5.0,
        nodelay: bool = True,
        keepalive: bool = True,
        timeout_s: float = 2.0,
        write_termination: str = "\n",
        read_termination: str = "\n",
        encoding: str = "ascii",
        resync_settle_s: float | None = None,
        resync_timeout_s: float | None = None,
    ) -> None:
        check = Settings("tcp")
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
        self.host = check.text("host", host, example="host: 192.168.1.20", shown=_without_login)
        if "/" in self.host or "@" in self.host:
            # A raw TCP connection has no login, so a name and password written here would only
            # be carried into status pages and error messages.
            raise check.error(
                "host",
                _without_login(self.host),
                "an address or host name, not a URL, and without a user name or password",
                "host: 192.168.1.20",
            )
        if self.host.count(":") == 1:
            # One colon is "address:port"; an IPv6 address has at least two.
            raise check.error(
                "host",
                self.host,
                "an address or host name without the port, which is a setting of its own",
                "host: 192.168.1.20 with port: 5025",
            )
        self.port = check.whole("port", port, low=1, high=65535, example="port: 5025")
        self.connect_timeout_s = check.number(
            "connect_timeout_s", connect_timeout_s, example="connect_timeout_s: 5"
        )
        self.nodelay = check.flag("nodelay", nodelay, example="nodelay: true")
        self.keepalive = check.flag("keepalive", keepalive, example="keepalive: true")
        self._connection: _Connection | None = None
        self._finalizer: weakref.finalize[Any, Any] | None = None

    @property
    def _where(self) -> str:
        # An IPv6 address goes in brackets, as in a URL: its own colons would hide the port.
        host = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        return f"{host}:{self.port}"

    async def _open(self) -> None:
        where = self._where
        deadline = asyncio.timeout(self.connect_timeout_s)
        try:
            async with deadline:
                reader, writer = await asyncio.open_connection(self.host, self.port)
        except (OSError, UnicodeError) as exc:
            if not deadline.expired():
                raise _cannot_connect(where, exc) from exc
            raise CommandTimeoutError(
                f"cannot connect to {where}: no answer within {self.connect_timeout_s:g} s",
                hint="The instrument may be switched off, still starting, at another address, or on a "
                f"network that cannot be reached from here. {_ONE_CLIENT}",
            ) from None
        _tune(writer.get_extra_info("socket"), nodelay=self.nodelay, keepalive=self.keepalive)
        connection = _Connection(reader, writer, where)
        self._connection = connection
        # Last resort for a transport that is dropped while open: the instrument's client slot
        # must not stay taken.
        self._finalizer = weakref.finalize(self, connection.drop)
        self._finalizer.atexit = False

    async def _close(self) -> None:
        connection, self._connection = self._connection, None
        if self._finalizer is not None:
            self._finalizer.detach()
            self._finalizer = None
        if connection is not None:
            await connection.close(min(self.timeout_s, _CLOSE_GRACE_S))

    def _current(self) -> _Connection:
        if self._connection is None:
            raise CommunicationError(
                f"connection to {self._where} is not open", hint="Connect the device before using it."
            )
        self._connection.check_loop()
        return self._connection

    async def _write(self, data: bytes) -> None:
        await self._current().write(data)

    async def _read_until(self, terminator: bytes) -> bytes:
        return await self._current().inbox.read_until(terminator)

    async def _read_exactly(self, count: int) -> bytes:
        return await self._current().inbox.read_exactly(count)

    async def _discard_input(self) -> bytes | None:
        if self._connection is None:
            return b""
        return await self._current().discard()

    def describe(self) -> dict[str, Any]:
        info: dict[str, Any] = {
            "type": "tcp",
            "host": self.host,
            "port": self.port,
            "open": self.is_open,
            "timeout_s": self.timeout_s,
            "connect_timeout_s": self.connect_timeout_s,
            "nodelay": self.nodelay,
            "keepalive": self.keepalive,
            "write_termination": self.write_termination,
            "read_termination": self.read_termination,
            "encoding": self.encoding,
        }
        failure = self._connection.inbox.failure() if self._connection is not None else None
        if failure is not None:
            info["failure"] = failure.message
        return info
