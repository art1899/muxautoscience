"""Requests to a console on this machine leave in one piece (labmux._local_http).

The console answers some requests from their head alone (a wrong token, a bad name) and, as
urllib asks it to, closes the connection at once.  When the body arrived in a second piece it is
left unread, the close becomes a reset, and on Windows a reset throws away the answer the client
had not read yet (ConnectionAbortedError, WinError 10053).  These tests hold on every system.
"""

from __future__ import annotations

import io
import json
import socket
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

import pytest

from labmux import cli
from labmux._local_http import OnePieceHTTPConnection, local_opener
from labmux.errors import LabmuxError


def _answer(status: int, reason: str, body: object) -> bytes:
    raw = json.dumps(body).encode()
    return (
        f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(raw)}\r\nConnection: close\r\n\r\n"
    ).encode() + raw


def _read_request(conn: socket.socket) -> bytes:
    """The whole request: the head, then as many bytes as Content-Length says."""
    data = b""
    while b"\r\n\r\n" not in data and (chunk := conn.recv(65536)):
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value)
    while len(body) < length and (chunk := conn.recv(65536)):
        body += chunk
    return head + b"\r\n\r\n" + body  # the body may have come in later reads than the head


class _Server:
    """One connection on a raw socket: what the server read, and the answer it gave."""

    def __init__(self, answer: bytes, *, one_recv: bool) -> None:
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.listener.getsockname()[1]}"
        self.answer, self.one_recv = answer, one_recv
        self.received = b""
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        conn, _ = self.listener.accept()
        with conn:
            conn.settimeout(10)
            # one_recv: like the console refusing from the head, then closing at once
            self.received = conn.recv(65536) if self.one_recv else _read_request(conn)
            conn.sendall(self.answer)
        self.listener.close()

    def join(self) -> None:
        self.thread.join(10)
        assert not self.thread.is_alive()


@pytest.fixture
def client_sends(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """What this thread hands to its sockets' ``sendall``, one entry per call."""
    sends: list[bytes] = []
    me = threading.get_ident()
    stock = socket.socket.sendall

    def sendall(self: socket.socket, data: Any, *args: Any) -> None:
        if threading.get_ident() == me:
            sends.append(bytes(data))
        stock(self, data, *args)

    monkeypatch.setattr(socket.socket, "sendall", sendall)
    return sends


def _delete(url: str, opener: urllib.request.OpenerDirector) -> tuple[int, Any]:
    request = urllib.request.Request(
        url + "/api/automations/..",
        data=b"{}",
        method="DELETE",
        headers={"Content-Type": "application/json", "Authorization": "Bearer t"},
    )
    try:
        with opener.open(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, json.loads(exc.read())


def test_stock_urllib_sends_head_and_body_apart(client_sends: list[bytes]) -> None:
    # Why this module exists (and a check that the counting below sees the sends).
    server = _Server(_answer(200, "OK", {}), one_recv=False)
    _delete(server.url, urllib.request.build_opener(urllib.request.ProxyHandler({})))
    server.join()
    assert len(client_sends) == 2 and client_sends[1] == b"{}"
    assert b"Connection: close" in client_sends[0]


@pytest.mark.parametrize(("status", "reason"), [(200, "OK"), (201, "Created"), (400, "Bad Request")])
def test_a_request_with_a_body_leaves_in_one_send(
    client_sends: list[bytes], status: int, reason: str
) -> None:
    server = _Server(_answer(status, reason, {"error": {"message": "no such name"}}), one_recv=False)
    assert _delete(server.url, local_opener()) == (status, {"error": {"message": "no such name"}})
    server.join()
    assert client_sends == [server.received]
    assert server.received.startswith(b"DELETE /api/automations/.. HTTP/1.1\r\n")
    assert server.received.endswith(b"\r\n\r\n{}")
    assert b"\r\nAuthorization: Bearer t\r\n" in server.received


def test_a_request_without_a_body_leaves_in_one_send(client_sends: list[bytes]) -> None:
    server = _Server(_answer(200, "OK", {"ok": True}), one_recv=False)
    with local_opener().open(server.url + "/api/status", timeout=10) as response:
        assert (response.status, json.loads(response.read())) == (200, {"ok": True})
    server.join()
    assert client_sends == [server.received] and server.received.endswith(b"\r\n\r\n")


def test_a_server_that_reads_once_answers_and_closes_is_still_heard(client_sends: list[bytes]) -> None:
    # The console's shape: it answers from the head and closes at once.  The whole request was in
    # its one read, so nothing is left unread and the close is an orderly one.  _http is the helper
    # the console's tests send their requests with (tests/test_automations_hostile.py ...).
    from test_cli import _http

    server = _Server(_answer(404, "Not Found", {"error": {"message": "no automation"}}), one_recv=True)
    status, answer = _http("DELETE", server.url + "/api/automations/..", token="t", body={})
    server.join()
    assert (status, answer) == (404, {"error": {"message": "no automation"}})
    assert server.received.startswith(b"DELETE /api/automations/.. HTTP/1.1\r\n")
    assert server.received.endswith(b"\r\n\r\n{}")
    # Whether the server's one read holds a request sent in two pieces depends on timing; what
    # was handed to the socket does not.
    assert client_sends == [server.received]


@pytest.mark.parametrize(
    "make", [local_opener, lambda: urllib.request.build_opener(urllib.request.ProxyHandler({}))]
)
def test_a_dead_server_is_reported_as_urllib_reports_it(
    make: Callable[[], urllib.request.OpenerDirector],
) -> None:
    with socket.socket() as probe:  # nothing listens on this port
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/estop", data=b"{}", method="POST")
    with pytest.raises(urllib.error.URLError) as caught:
        make().open(request, timeout=10)
    assert isinstance(caught.value.reason, ConnectionRefusedError)


def test_a_body_from_a_file_still_goes_out_whole() -> None:
    server = _Server(_answer(200, "OK", {}), one_recv=False)
    connection = OnePieceHTTPConnection("127.0.0.1", int(server.url.rsplit(":", 1)[1]), timeout=10)
    try:
        connection.request("POST", "/x", body=io.BytesIO(b'{"a": 1}'), headers={"Content-Length": "8"})
        assert connection.getresponse().status == 200
    finally:
        connection.close()
    server.join()
    assert server.received.endswith(b'\r\n\r\n{"a": 1}')


def test_a_chunk_that_is_not_bytes_still_goes_out_as_the_stock_send_sends_it() -> None:
    # http.client's send() also takes an iterable of bytes as one chunk of an iterable body.
    server = _Server(_answer(200, "OK", {}), one_recv=False)
    connection = OnePieceHTTPConnection("127.0.0.1", int(server.url.rsplit(":", 1)[1]), timeout=10)
    try:
        connection.request("POST", "/x", body=[[b'{"a"', b": 1}"]], headers={"Content-Length": "8"})
        assert connection.getresponse().status == 200
    finally:
        connection.close()
    server.join()
    assert server.received.endswith(b'\r\n\r\n{"a": 1}')


def test_console_request_shows_the_refusal_the_console_gave_from_the_head(client_sends: list[bytes]) -> None:
    refusal = {"error": {"message": "this token is not the operator's", "hint": "Use the console's token."}}
    server = _Server(_answer(401, "Unauthorized", refusal), one_recv=True)
    with pytest.raises(LabmuxError) as caught:
        cli._console_request(server.url + "/api/estop", "t" * 43, "pat", {"reason": "smoke"})
    server.join()
    assert str(caught.value).startswith("the running lab refused: this token is not the operator's")
    assert caught.value.hint == "Use the console's token."
    assert client_sends == [server.received] and server.received.endswith(b'{"reason": "smoke"}')


def test_console_request_says_a_dead_console_did_not_answer() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with pytest.raises(LabmuxError, match="the running lab's console did not answer at") as caught:
        cli._console_request(f"http://127.0.0.1:{port}/api/estop", "t" * 43, "pat", {"reason": "smoke"})
    assert "refused" in str(caught.value).lower()  # the reason urllib gave: connection refused
