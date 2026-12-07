"""Serving the console: uvicorn inside the event loop that owns the lab.

One process owns a lab, and that process hosts the console - ``labmux serve``,
but also ``labmux mcp --console``, where standard output belongs to the MCP
protocol, and ``labmux chat --console``, where the terminal belongs to a
conversation.  So this module serves the application *inside the caller's
running event loop* and stays out of the caller's way:

* it installs no signal handlers unless asked to (the embedding program has
  its own idea of what Ctrl-C means);
* it does not touch the logging configuration and writes no access log
  (uvicorn's default access log goes to standard output);
* the listening socket is bound here, before uvicorn starts, so that "the
  port is taken" is an error with a hint - or, if the caller allowed it
  (``port_fallback=True``), another port - instead of an exit from deep
  inside the server;
* cancelling :func:`run_console` shuts down in order: the console ends its
  event streams (a server waits for open responses, and those would stay open
  for ever), uvicorn stops accepting and finishes what is in flight, and the
  application's lifespan closes the console.  No task is left behind.

Nothing here prints anything: :class:`ConsoleInfo` says where the console is,
and the caller decides what to show - the sign-in link included.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import ipaddress
import logging
import math
import os
import socket
import urllib.parse
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from labmux.errors import ConfigurationError

__all__ = ["DEFAULT_PORT", "ConsoleInfo", "ConsoleServer", "default_allowed_hosts", "run_console"]

log = logging.getLogger(__name__)

DEFAULT_PORT = 8765
_START_TIMEOUT_S = 10.0


@dataclass(frozen=True)
class ConsoleInfo:
    """Where a running console is."""

    #: The address the socket is bound to.
    host: str
    #: The port that was actually bound.
    port: int
    #: What to type into a browser on the same machine, e.g. ``http://127.0.0.1:8765``.
    url: str
    #: The port that was asked for; differs from :attr:`port` after a fallback (or for port 0).
    requested_port: int

    @property
    def port_changed(self) -> bool:
        return self.port != self.requested_port

    def sign_in_url(self, token: str) -> str:
        """The sign-in link for the operator's own terminal: the token rides in the URL *fragment*.

        A fragment is never sent to a server and never appears in a
        ``Referer`` header; the page reads it and removes it from the address
        bar at once.  Show this link only where the operator alone can see it.
        """
        return f"{self.url}/#token={urllib.parse.quote(token, safe='')}"


def _is_unspecified(host: str) -> bool:
    try:
        return ipaddress.ip_address(host.strip("[]")).is_unspecified
    except ValueError:
        return False


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _in_url(host: str) -> str:
    bare = host.strip("[]")
    return f"[{bare}]" if ":" in bare else bare


def default_allowed_hosts(host: str, port: int, *, secure: bool = False) -> list[str]:
    """The ``Host`` values a console bound to ``host:port`` is normally reached under.

    For a loopback address: ``127.0.0.1:PORT`` and ``localhost:PORT`` (and
    ``[::1]:PORT`` when bound to it).  For any other address: that address.
    For the unspecified addresses (``0.0.0.0``) only the loopback names -
    add the names people really use; the console never answers to
    ``0.0.0.0`` itself.  On the scheme's default port a browser sends the
    name without a port, so that form is included.
    """
    if _is_loopback(host) or _is_unspecified(host):
        names = ["127.0.0.1", "localhost"]
        if ":" in host:
            names.insert(0, "[::1]")
    else:
        names = [_in_url(host)]
    hosts = [f"{name}:{port}" for name in names]
    if port == (443 if secure else 80):
        hosts += names
    return hosts


def _require_uvicorn() -> Any:
    try:
        import uvicorn
    except ImportError as exc:
        raise ConfigurationError(
            "serving the operator console needs the uvicorn package, which is not installed",
            hint="Install it with: pip install 'labmux[web]'",
        ) from exc
    return uvicorn


def _listen(host: str, port: int) -> socket.socket:
    """A bound, non-blocking TCP socket.  Raises ``OSError`` as the system gives it."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE)
    family, kind, proto, _, address = infos[0]
    sock = socket.socket(family, kind, proto)
    try:
        if os.name == "posix":
            # Rebind right after a restart.  Not on Windows, where the same option lets a
            # second program take a port that is in use.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(address)
        sock.setblocking(False)
    except BaseException:
        sock.close()
        raise
    return sock


def _bind(host: str, port: int, port_fallback: bool) -> socket.socket:
    try:
        return _listen(host, port)
    except OSError as exc:
        taken = exc.errno in (errno.EADDRINUSE, errno.EACCES)
        if not (port_fallback and taken and port != 0):
            why = exc.strerror or type(exc).__name__
            raise ConfigurationError(
                f"the console cannot listen on {_in_url(host)}:{port}: {why}",
                hint="Another program is using the port - perhaps another labmux for another lab. "
                "Choose another port, or stop that program."
                if taken
                else "Check the host name or address the console is told to listen on.",
            ) from None
    try:
        return _listen(host, 0)
    except OSError as exc:
        raise ConfigurationError(
            f"the console cannot listen on {_in_url(host)}: {exc.strerror or type(exc).__name__}",
            hint="Check the host name or address the console is told to listen on.",
        ) from None


class ConsoleServer:
    """A console being served.  ``async with ConsoleServer(app, ...) as info: ...``

    :param app: the application from :func:`labmux.web.create_app`.
    :param host: the address to bind.  Keep it a loopback address unless the
        lab's network is meant to reach the console - labmux provides no TLS.
    :param port: the port to bind; ``0`` for any free port.
    :param port_fallback: if ``port`` is taken, bind a free port instead of failing.
    :param install_signal_handlers: let uvicorn handle SIGINT and SIGTERM
        (it shuts down, restores the previous handlers and raises the signal
        again).  Off by default: an embedding program handles its own signals
        and cancels the task that serves.
    :param shutdown_grace_s: how long requests in flight get to finish at shutdown.

    When the port that was bound is not the one asked for, the application's
    allowed ``Host`` values are moved to the new port (``name:OLD`` becomes
    ``name:NEW``), so that the console answers where it actually is.
    """

    def __init__(
        self,
        app: Any,
        *,
        host: str = "127.0.0.1",
        port: int = DEFAULT_PORT,
        port_fallback: bool = False,
        install_signal_handlers: bool = False,
        shutdown_grace_s: float = 5.0,
    ) -> None:
        self.app = app
        self.host = host
        self.port = port
        self.port_fallback = port_fallback
        self.install_signal_handlers = install_signal_handlers
        self.shutdown_grace_s = shutdown_grace_s
        self.info: ConsoleInfo | None = None
        self._server: Any = None
        self._task: asyncio.Task[None] | None = None

    @property
    def _console(self) -> Any:
        return getattr(getattr(self.app, "state", None), "console", None)

    async def start(self) -> ConsoleInfo:
        """Bind, start serving, and return where.  Raises :class:`ConfigurationError` if that fails."""
        if self._task is not None:
            raise ConfigurationError(
                "this console server was started already", hint="Create a new ConsoleServer."
            )
        uvicorn = _require_uvicorn()
        sock = _bind(self.host, self.port, self.port_fallback)
        try:
            bound = int(sock.getsockname()[1])
            shown = "127.0.0.1" if _is_unspecified(self.host) else _in_url(self.host)
            info = ConsoleInfo(self.host, bound, f"http://{shown}:{bound}", self.port)
            console = self._console
            if bound != self.port and console is not None:
                old, new = f":{self.port}", f":{bound}"
                console.retarget(
                    [h[: -len(old)] + new if h.endswith(old) else h for h in console.policy.allowed_hosts]
                )

            class Server(uvicorn.Server):  # type: ignore[name-defined, misc]
                @contextlib.contextmanager
                def capture_signals(self) -> Iterator[None]:
                    yield  # the embedding program handles its own signals

            config = uvicorn.Config(
                self.app,
                lifespan="on",
                log_config=None,  # the caller's logging stays as it is
                access_log=False,  # and nothing is written to standard output
                server_header=False,
                proxy_headers=False,
                ws="none",
                timeout_graceful_shutdown=max(1, math.ceil(self.shutdown_grace_s)),
            )
            server = uvicorn.Server(config) if self.install_signal_handlers else Server(config)
        except BaseException:
            sock.close()
            raise
        self._server = server
        self._task = asyncio.get_running_loop().create_task(
            self._serve(server, sock), name="labmux:console-server"
        )
        try:
            async with asyncio.timeout(_START_TIMEOUT_S):
                # uvicorn says it has started only with a flag, not with an event to wait on.
                while not server.started and not self._task.done():  # noqa: ASYNC110
                    await asyncio.sleep(0.005)
        except TimeoutError:
            await self.stop()
            raise ConfigurationError(
                f"the console did not start within {_START_TIMEOUT_S:g} s",
                hint="Something blocks the event loop or the application's start-up; see the log.",
            ) from None
        except asyncio.CancelledError:
            await self.stop()
            raise
        if self._task.done():
            task, self._task = self._task, None
            failure = None if task.cancelled() else task.exception()
            if isinstance(failure, ConfigurationError):
                raise failure
            raise ConfigurationError(
                "the console stopped while it was starting", hint="The log has the details."
            ) from failure
        self.info = info
        return info

    @staticmethod
    async def _serve(server: Any, sock: socket.socket) -> None:
        try:
            await server.serve(sockets=[sock])
        except SystemExit:
            # uvicorn leaves through sys.exit() when the application's start-up fails; inside
            # somebody else's event loop that must stay an ordinary error.
            raise ConfigurationError(
                "the console could not start: its application failed while starting up",
                hint="The log has the details (for a console with an MCP endpoint, look there first).",
            ) from None
        finally:
            with contextlib.suppress(OSError):
                sock.close()

    async def wait(self) -> None:
        """Return when the server has ended (it was stopped, or a handled signal arrived)."""
        if self._task is not None:
            await asyncio.shield(self._task)

    async def stop(self) -> None:
        """Shut down in order and wait until nothing is left running.  Safe to call twice."""
        task, self._task = self._task, None
        if task is None:
            return
        console = self._console
        if console is not None:
            # First: a server waits for open responses, and event streams never end by themselves.
            console.begin_shutdown()
        if self._server is not None:
            self._server.should_exit = True
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if not task.done():  # this wait was cancelled, not the server: hurry it and leave
                self._server.force_exit = True
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
                raise
        except Exception:
            log.exception("the console's server ended with an error")
        finally:
            if console is not None:
                await console.aclose()  # normally done by the lifespan already; makes sure

    async def __aenter__(self) -> ConsoleInfo:
        return await self.start()

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()


async def run_console(
    app: Any,
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    port_fallback: bool = False,
    ready: Callable[[ConsoleInfo], object] | None = None,
    install_signal_handlers: bool = False,
    shutdown_grace_s: float = 5.0,
) -> None:
    """Serve the console until this coroutine is cancelled.

    Runs uvicorn inside the running event loop.  ``ready`` is called once,
    with the :class:`ConsoleInfo`, when the console accepts connections: that
    is the moment to print where it is.  Cancelling shuts down cleanly (see
    the module docstring) before the cancellation is passed on.  With
    ``install_signal_handlers=True`` the function also returns - normally -
    after SIGINT or SIGTERM.

    The parameters are those of :class:`ConsoleServer`.  The lab is not
    touched: closing it is the caller's business, after this returns.

    :raises ConfigurationError: uvicorn is missing, or the address cannot be bound.
    """
    server = ConsoleServer(
        app,
        host=host,
        port=port,
        port_fallback=port_fallback,
        install_signal_handlers=install_signal_handlers,
        shutdown_grace_s=shutdown_grace_s,
    )
    info = await server.start()
    try:
        if ready is not None:
            ready(info)
        await server.wait()
    finally:
        await server.stop()
