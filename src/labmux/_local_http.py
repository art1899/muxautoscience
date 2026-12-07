"""HTTP requests to a console on this machine that leave in one piece.

:mod:`http.client` puts a request on the wire in two sends, the head and then the
body (with ``TCP_NODELAY``: two segments), and :mod:`urllib.request` always asks
the server to close the connection after its answer.  A server that answers from
the head alone - the console refusing a wrong token or a bad name - closes the
connection before it has read the body, or before the body has even arrived.
Closing a socket with unread data, or receiving data on a closed one, makes the
server's system reset the connection.  Linux and macOS still let the client read
the answer that came before the reset; Windows discards it, and the client sees
``ConnectionAbortedError`` (WinError 10053) or ``ConnectionResetError`` instead
of the answer.

Here the head and the body are held while :meth:`http.client.HTTPConnection.request`
builds them, then sent together: the server reads the body with the head, nothing
is left unread when it closes, the close is orderly, and the answer can be read
on every system.  Connecting still happens inside ``request()``, so an error to
connect or to send is reported as before (``urllib.error.URLError``).
"""

from __future__ import annotations

import http.client
import urllib.request
from typing import Any

__all__ = ["OnePieceHTTPConnection", "local_opener"]


class OnePieceHTTPConnection(http.client.HTTPConnection):
    """An :class:`http.client.HTTPConnection` whose ``request()`` puts head and body on the wire at once."""

    _held: list[bytes] | None = None

    def request(self, *args: Any, **kwargs: Any) -> None:
        """Build the request as :class:`~http.client.HTTPConnection` does, then send it in one piece."""
        self._held = []
        try:
            super().request(*args, **kwargs)
            held, self._held = self._held, None
            if held:
                super().send(b"".join(held))
        finally:
            self._held = None

    def send(self, data: Any) -> None:
        """Hold ``data`` while ``request()`` runs (connecting first, as the stock ``send`` does)."""
        if self._held is None:
            super().send(data)
            return
        if self.sock is None:
            if not self.auto_open:
                raise http.client.NotConnected()
            self.connect()
        try:
            self._held.append(bytes(memoryview(data)))
        except TypeError:
            # Not bytes-like: a chunk of an iterable body that is itself an iterable of bytes, which
            # the stock send() also takes.  (A file body never arrives here: http.client reads it in
            # blocks of bytes, which are held.)  What is held goes first, then this as usual.
            held, self._held = self._held, None
            if held:
                super().send(b"".join(held))
            super().send(data)
            self._held = []


class _OnePieceHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(OnePieceHTTPConnection, req)


def local_opener() -> urllib.request.OpenerDirector:
    """A :mod:`urllib` opener that never goes through a proxy and sends each request in one piece."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _OnePieceHTTPHandler())
