"""HttpTransport against small HTTP servers on 127.0.0.1, and EmulatedHttpTransport directly.

The ``Server`` below is a deliberately plain HTTP/1.1 server on
``asyncio.start_server``: it parses requests itself and lets each test decide,
per path, what goes back on the wire - including the things a real
instrument's web server does on a bad day (answering late, trickling a body,
hanging up mid-reply).  Where the exact moment matters the test drives the
server with events instead of delays, so the outcome does not depend on timing.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import gc
import json
import logging
import socket
import sys
import textwrap
import threading
import time
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

import anyio
import pytest
import yaml

from labmux.errors import (
    CommandTimeoutError,
    CommunicationError,
    ConfigurationError,
    DeviceError,
    DriverError,
)
from labmux.transports import http as http_module
from labmux.transports.http import (
    BaseHttpTransport,
    EmulatedHttpTransport,
    HttpHeaders,
    HttpRequest,
    HttpResponse,
    HttpTransport,
)

pytest.importorskip("httpx2")

pytestmark = pytest.mark.anyio

TOKEN = "s3cr3t-t0ken-value"


# -- a tiny HTTP server ------------------------------------------------------------


class Request:
    def __init__(
        self,
        method: str,
        target: str,
        headers: dict[str, str],
        body: bytes,
        connection: int,
        lines: list[str] | None = None,
    ) -> None:
        self.method = method
        self.target = target
        self.path = target.split("?", 1)[0]
        self.headers = headers
        self.body = body
        self.connection = connection
        #: The header lines as they came: ``headers`` keeps only the last of a repeated name.
        self.lines = list(lines or ())


Route = Callable[["Request", asyncio.StreamWriter], Awaitable[None]]


def response_bytes(status: int, body: bytes = b"", headers: Mapping[str, str] | None = None) -> bytes:
    lines = [f"HTTP/1.1 {status} Whatever", f"Content-Length: {len(body)}"]
    lines += [f"{k}: {v}" for k, v in (headers or {}).items()]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def answer(status: int = 200, body: Any = None, headers: Mapping[str, str] | None = None) -> Route:
    """A route that answers at once; ``body`` is JSON unless it is bytes."""

    async def route(request: Request, writer: asyncio.StreamWriter) -> None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        extra = {"Content-Type": "application/json"} if not isinstance(body, bytes) else {}
        writer.write(response_bytes(status, data, {**extra, **(headers or {})}))
        await writer.drain()

    return route


class Server:
    """An HTTP/1.1 server with keep-alive whose answers are set per path."""

    def __init__(self, routes: dict[str, Route] | None = None, *, port: int = 0) -> None:
        self.routes: dict[str, Route] = dict(routes or {})
        self._port = port
        self.requests: list[Request] = []
        self.connections = 0
        self.in_flight = 0
        self.most_in_flight = 0
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._tasks: set[asyncio.Task[None]] = set()

    async def __aenter__(self) -> Server:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", self._port)
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self._server is not None
        self._server.close()
        for writer in list(self._writers):
            writer.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self._server.wait_closed()

    @property
    def port(self) -> int:
        assert self._server is not None
        port: int = self._server.sockets[0].getsockname()[1]
        return port

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def requests_to(self, path: str) -> list[Request]:
        return [r for r in self.requests if r.path == path]

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        self._writers.add(writer)
        self.connections += 1
        number = self.connections
        try:
            while True:
                try:
                    head = await reader.readuntil(b"\r\n\r\n")
                except (asyncio.IncompleteReadError, ConnectionError):
                    return
                first, *lines = head.decode("latin-1").split("\r\n")
                method, target, _ = first.split(" ", 2)
                headers = {
                    k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines if ln)
                }
                body = await reader.readexactly(int(headers.get("content-length", "0")))
                request = Request(method, target, headers, body, number, [ln for ln in lines if ln])
                self.requests.append(request)
                route = self.routes.get(request.path, answer(404, {"error": "no such path"}))
                self.in_flight += 1
                self.most_in_flight = max(self.most_in_flight, self.in_flight)
                try:
                    await route(request, writer)
                finally:
                    self.in_flight -= 1
                if writer.is_closing() or headers.get("connection") == "close":
                    return
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            self._writers.discard(writer)
            self._tasks.discard(task)
            writer.close()


def unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


async def eventually(condition: Callable[[], object], within_s: float = 10.0) -> None:
    async with asyncio.timeout(within_s):
        while not condition():
            await asyncio.sleep(0.001)


def kept_alive() -> bool:
    """Whether connections are kept between requests: not under Windows' proactor event loop.

    There httpx2 cannot see what arrives on an idle connection, so every request opens its own.
    """
    return http_module._idle_data_visible(asyncio.get_running_loop())


@contextlib.asynccontextmanager
async def opened(transport: BaseHttpTransport) -> AsyncIterator[Any]:
    await transport.open()
    try:
        yield transport
    finally:
        await transport.close()


@pytest.fixture(autouse=True)
def no_leaked_threads() -> Any:
    """httpx2 on asyncio needs no threads; no test may leave one behind."""
    before = threading.active_count()
    yield
    deadline = time.monotonic() + 10.0  # only as long as a thread takes to end, on a slow machine
    while threading.active_count() > before and time.monotonic() < deadline:
        time.sleep(0.005)
    assert threading.active_count() <= before, [t.name for t in threading.enumerate()]


# -- normal exchanges --------------------------------------------------------------


async def test_a_get_returns_status_headers_and_json_and_sends_the_token() -> None:
    async with Server({"/api/health": answer(200, {"ok": True}, {"X-Robot": "OT-2"})}) as server:
        transport = HttpTransport(
            base_url=server.url + "/api", token=TOKEN, headers={"Opentrons-Version": "3"}
        )
        async with opened(transport):
            response = await transport.get("health", params={"verbose": True, "n": 2, "tags": ["a", "b"]})
        assert response.status == 200 and response.ok
        assert response.json() == {"ok": True}
        assert response.headers["x-robot"] == "OT-2" and response.headers["X-ROBOT"] == "OT-2"
        assert response.request is not None and response.request.path == "/health"
        (seen,) = server.requests
        assert seen.method == "GET"
        assert seen.target == "/api/health?verbose=true&n=2&tags=a&tags=b"
        assert seen.headers["authorization"] == f"Bearer {TOKEN}"
        assert seen.headers["opentrons-version"] == "3"
        assert seen.headers["accept"] == "application/json"


async def test_post_put_patch_delete_send_their_bodies() -> None:
    async def echo(request: Request, writer: asyncio.StreamWriter) -> None:
        body = {
            "method": request.method,
            "type": request.headers.get("content-type"),
            "body": request.body.decode(),
        }
        await answer(201, body)(request, writer)

    async with Server({"/x": echo}) as server, opened(HttpTransport(base_url=server.url)) as transport:
        posted = await transport.post("/x", json={"volume_ul": 10.5, "well": "A1"})
        assert posted.status == 201
        assert posted.json() == {
            "method": "POST",
            "type": "application/json",
            "body": '{"volume_ul":10.5,"well":"A1"}',
        }
        assert (await transport.put("/x", content="raw text")).json()["body"] == "raw text"
        assert (await transport.patch("/x", content=b"\x00\x01")).json()["method"] == "PATCH"
        assert (await transport.delete("/x")).json() == {"method": "DELETE", "type": None, "body": ""}
        assert (await transport.request("options", "/x")).json()["method"] == "OPTIONS"


async def test_a_reply_split_across_many_packets_is_put_together() -> None:
    payload = json.dumps({"curve": list(range(2000))}).encode()

    async def chunked(request: Request, writer: asyncio.StreamWriter) -> None:
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n"
        )
        await writer.drain()
        for start in range(0, len(payload), 997):
            piece = payload[start : start + 997]
            writer.write(f"{len(piece):x}\r\n".encode())
            await writer.drain()
            await asyncio.sleep(0)
            writer.write(piece + b"\r\n")
            await writer.drain()
        writer.write(b"0\r\n\r\n")
        await writer.drain()

    async with Server({"/curve": chunked}) as server, opened(HttpTransport(base_url=server.url)) as transport:
        assert (await transport.get("/curve")).json() == {"curve": list(range(2000))}
        assert (await transport.get("/curve")).content == payload
    # The probe at open, then one kept alive for both requests (or one each, see kept_alive).
    assert server.connections == (2 if kept_alive() else 3)


# -- time limits, late replies and cancellation --------------------------------------


async def test_silence_is_a_timeout_with_a_hint_and_the_late_reply_cannot_answer_the_next_request() -> None:
    release = asyncio.Event()
    late_sent = asyncio.Event()

    async def late(request: Request, writer: asyncio.StreamWriter) -> None:
        await release.wait()
        with contextlib.suppress(ConnectionError):
            writer.write(response_bytes(200, b'{"answer": "stale"}'))
            await writer.drain()
        late_sent.set()

    routes = {"/slow": late, "/fresh": answer(200, {"answer": "fresh"})}
    async with Server(routes) as server, opened(HttpTransport(base_url=server.url, timeout_s=5)) as transport:
        await transport.get("/fresh")  # an established keep-alive connection that a naive client would reuse
        started = time.monotonic()
        with pytest.raises(CommandTimeoutError) as info:
            await transport.get("/slow", timeout_s=0.1)
        assert time.monotonic() - started < 5  # the call's own limit, not the transport's 5 s
        assert "GET /slow: no complete response within 0.1 s" in info.value.message
        assert "powered" in (info.value.hint or "") and "timeout_s" in (info.value.hint or "")
        release.set()
        await late_sent.wait()
        reply = await transport.get("/fresh")
        assert reply.json() == {"answer": "fresh"}
        # The timed-out request's connection was abandoned, not reused.
        assert server.requests_to("/fresh")[-1].connection != server.requests_to("/slow")[0].connection


async def test_a_body_that_trickles_in_cannot_hold_the_driver_beyond_its_time_limit() -> None:
    # Every byte arrives well within any per-read timeout; only a limit on the whole exchange stops this.
    async def trickle(request: Request, writer: asyncio.StreamWriter) -> None:
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
        for _ in range(100000):
            writer.write(b"x")
            await writer.drain()
            await asyncio.sleep(0.01)

    async with (
        Server({"/trickle": trickle, "/ok": answer(200, "ok")}) as server,
        opened(HttpTransport(base_url=server.url, timeout_s=10)) as transport,
    ):
        started = time.monotonic()
        with pytest.raises(CommandTimeoutError, match="no complete response within 0.2 s"):
            async with asyncio.timeout(3):  # fail, rather than hang, without the limit
                await transport.get("/trickle", timeout_s=0.2)
        assert time.monotonic() - started < 3  # the trickle does not keep the request alive
        assert (await transport.get("/ok")).json() == "ok"


async def test_a_cancelled_request_leaves_the_transport_usable_and_its_reply_unused() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hold(request: Request, writer: asyncio.StreamWriter) -> None:
        entered.set()
        await release.wait()
        with contextlib.suppress(ConnectionError):
            writer.write(response_bytes(200, b'"stale"'))
            await writer.drain()

    async with (
        Server({"/hold": hold, "/ok": answer(200, "fresh")}) as server,
        opened(HttpTransport(base_url=server.url)) as transport,
    ):
        task = asyncio.create_task(transport.get("/hold"))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        async with asyncio.timeout(10):  # the exchange lock was released
            assert (await transport.get("/ok")).json() == "fresh"


async def test_a_request_waiting_for_its_turn_can_be_cancelled_without_harm() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hold(request: Request, writer: asyncio.StreamWriter) -> None:
        entered.set()
        await release.wait()
        await answer(200, "first")(request, writer)

    async with (
        Server({"/hold": hold, "/ok": answer(200, "ok")}) as server,
        opened(HttpTransport(base_url=server.url)) as transport,
    ):
        first = asyncio.create_task(transport.get("/hold"))
        await entered.wait()
        waiting = asyncio.create_task(transport.get("/ok"))
        await asyncio.sleep(0.01)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        release.set()
        assert (await first).json() == "first"
        assert (await transport.get("/ok")).json() == "ok"
        assert len(server.requests_to("/ok")) == 1  # the cancelled one was never sent


# -- the instrument going away ---------------------------------------------------------


async def test_the_server_hanging_up_mid_exchange_fails_now_and_on_every_later_call() -> None:
    async def hang_up(request: Request, writer: asyncio.StreamWriter) -> None:
        writer.close()

    async with Server({"/drop": hang_up, "/ok": answer(200, "ok")}) as server:
        transport = HttpTransport(base_url=server.url, timeout_s=10)
        await transport.open()
        started = time.monotonic()
        with pytest.raises(CommunicationError) as info:
            await transport.get("/drop")
        assert time.monotonic() - started < 5  # at once, not when the 10 s time limit expires
        assert not isinstance(info.value, CommandTimeoutError)
        assert "GET /drop: the connection to http://127.0.0.1" in info.value.message
        assert "rebooted" in (info.value.hint or "") and "reconnect" in (info.value.hint or "")
        # No silent reconnect: the instrument may have rebooted and lost its settings.
        with pytest.raises(CommunicationError, match="lost earlier") as later:
            await transport.get("/ok")
        assert "reconnect" in (later.value.hint or "")
        assert server.requests_to("/ok") == []
        await transport.close()
        await transport.open()
        assert (await transport.get("/ok")).json() == "ok"
        await transport.close()


async def test_the_server_hanging_up_in_the_middle_of_the_body_is_a_communication_error() -> None:
    async def half(request: Request, writer: asyncio.StreamWriter) -> None:
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n0123456789")
        await writer.drain()
        writer.close()

    async with Server({"/half": half}) as server, opened(HttpTransport(base_url=server.url)) as transport:
        with pytest.raises(CommunicationError) as info:
            await transport.get("/half")
        assert not isinstance(info.value, CommandTimeoutError)
        assert "during the exchange" in info.value.message


async def test_the_server_going_away_between_requests_is_noticed_on_the_next_one() -> None:
    server = Server({"/ok": answer(200, "ok")})
    await server.__aenter__()
    # Longer than Windows takes to report a refused connection on 127.0.0.1 (about 2 s, as it
    # tries again first): within it the next request has to be told why, not that it timed out.
    transport = HttpTransport(base_url=server.url, timeout_s=10)
    try:
        await transport.open()
        await transport.get("/ok")
    finally:
        await server.__aexit__()
    with pytest.raises(CommunicationError) as info:
        await transport.get("/ok")
    assert "cannot connect" in info.value.message or "during the exchange" in info.value.message
    with pytest.raises(CommunicationError, match="lost earlier"):
        await transport.get("/ok")
    await transport.close()


async def test_closing_the_transport_ends_a_request_in_progress_at_once() -> None:
    entered = asyncio.Event()

    async def hold(request: Request, writer: asyncio.StreamWriter) -> None:
        entered.set()
        await asyncio.sleep(30)

    async with Server({"/hold": hold}) as server:
        transport = HttpTransport(base_url=server.url, timeout_s=10)
        await transport.open()
        task = asyncio.create_task(transport.get("/hold"))
        await entered.wait()
        started = time.monotonic()
        await transport.close()
        with pytest.raises(CommunicationError) as info:
            await task
        assert time.monotonic() - started < 5  # at once, not when the 10 s time limit expires
        assert "closed during the request" in info.value.message
        assert not transport.is_open


async def test_opening_fails_with_a_hint_when_nothing_listens() -> None:
    transport = HttpTransport(base_url=f"http://127.0.0.1:{unused_port()}")
    with pytest.raises(CommunicationError) as info:
        await transport.open()
    assert "cannot connect to http://127.0.0.1:" in info.value.message
    assert "base_url" in (info.value.hint or "") and "powered" in (info.value.hint or "")
    assert not transport.is_open
    with pytest.raises(CommunicationError, match="not open"):
        await transport.get("/x")


async def test_a_connection_attempt_that_gets_no_answer_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*args: object, **kwargs: object) -> Any:
        await asyncio.sleep(30)

    monkeypatch.setattr(asyncio, "open_connection", never)
    transport = HttpTransport(base_url="http://192.0.2.7", connect_timeout_s=0.05)
    with pytest.raises(CommunicationError, match="no answer within 0.05 s") as info:
        await transport.open()
    assert "firewall" in (info.value.hint or "")
    assert not transport.is_open


async def test_an_open_that_failed_or_was_cancelled_leaves_the_transport_closed_and_reopenable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = unused_port()
    transport = HttpTransport(base_url=f"http://127.0.0.1:{port}")
    with pytest.raises(CommunicationError, match="cannot connect"):
        await transport.open()
    assert not transport.is_open and transport._client is None

    real = asyncio.open_connection
    started = asyncio.Event()

    async def hanging(*args: Any, **kwargs: Any) -> Any:
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(asyncio, "open_connection", hanging)
    opening = asyncio.create_task(transport.open())
    await started.wait()
    opening.cancel()
    with pytest.raises(asyncio.CancelledError):
        await opening
    assert not transport.is_open and transport._client is None
    monkeypatch.setattr(asyncio, "open_connection", real)

    async with Server({"/ok": answer(200, "ok")}, port=port):
        await transport.open()
        assert (await transport.get("/ok")).json() == "ok"
        await transport.close()
        assert not transport.is_open


async def test_opening_is_reference_counted() -> None:
    async with Server({"/ok": answer(200, "ok")}) as server:
        transport = HttpTransport(base_url=server.url)
        await transport.open()
        await transport.open()
        await transport.close()
        assert [transport.is_open] == [True]
        assert (await transport.get("/ok")).json() == "ok"
        await transport.close()
        assert [transport.is_open] == [False]
        await transport.close()  # an extra close is harmless
        with pytest.raises(CommunicationError, match="not open"):
            await transport.get("/ok")


# -- one exchange at a time ------------------------------------------------------------


async def test_concurrent_requests_do_not_interleave_and_each_gets_its_own_answer() -> None:
    async def slow_echo(request: Request, writer: asyncio.StreamWriter) -> None:
        await asyncio.sleep(0.005)
        await answer(200, request.target)(request, writer)

    async with (
        Server({f"/q{i}": slow_echo for i in range(8)}) as server,
        opened(HttpTransport(base_url=server.url)) as transport,
    ):
        replies = await asyncio.gather(*(transport.get(f"/q{i}", params={"i": i}) for i in range(8)))
    assert [r.json() for r in replies] == [f"/q{i}?i={i}" for i in range(8)]
    assert server.most_in_flight == 1


async def test_exclusive_holds_the_transport_for_a_sequence_and_is_reentrant() -> None:
    async with (
        Server({"/a": answer(200, "a"), "/b": answer(200, "b")}) as server,
        opened(HttpTransport(base_url=server.url)) as transport,
    ):
        async with transport.exclusive():
            other = asyncio.create_task(transport.get("/b"))
            await transport.post("/a")
            await asyncio.sleep(0.02)
            await transport.get("/a")
            assert not other.done()
        await other
    assert [r.path for r in server.requests] == ["/a", "/a", "/b"]


# -- statuses and bodies -------------------------------------------------------------------


async def test_an_unexpected_status_is_a_device_error_with_an_excerpt_of_the_body() -> None:
    long_body = {"message": "Pipette not attached" + " " * 50 + "x" * 1000}
    routes = {
        "/run": answer(409, long_body),
        "/gone": answer(404, b"\x00\x01binary\r\n\tjunk"),
        "/fine": answer(204, b""),
    }
    async with Server(routes) as server, opened(HttpTransport(base_url=server.url)) as transport:
        with pytest.raises(DeviceError) as info:
            await transport.post("/run", json={"go": 1})
        error = info.value
        assert error.device_code == 409 and error.details["device_code"] == 409
        assert error.message.startswith("POST /run: HTTP 409 Conflict: ")
        assert "Pipette not attached" in error.message
        assert len(error.message) < 300 and error.message.endswith("...")
        assert "state" in (error.hint or "")
        with pytest.raises(DeviceError) as gone:
            await transport.get("/gone")
        assert gone.value.message.isprintable() and "binary junk" in gone.value.message
        assert "base_url" in (gone.value.hint or "")
        assert (await transport.post("/run", expect={200, 409})).status == 409
        assert (await transport.post("/run", expect=409)).status == 409
        assert (await transport.get("/gone", expect="any")).status == 404
        assert (await transport.get("/fine")).content == b""
        with pytest.raises(DeviceError):
            await transport.get("/fine", expect={200})
        with pytest.raises(DriverError, match="expect"):
            await transport.get("/fine", expect={"ok"})


async def test_a_body_that_is_not_json_is_reported_with_an_excerpt() -> None:
    routes = {"/page": answer(200, b"<html><body>Login</body></html>"), "/empty": answer(200, b"")}
    async with Server(routes) as server, opened(HttpTransport(base_url=server.url)) as transport:
        page = await transport.get("/page")
        assert page.text.startswith("<html>")
        with pytest.raises(CommunicationError, match="GET /page: the body is not JSON") as info:
            page.json()
        assert "<html><body>Login" in info.value.message
        with pytest.raises(CommunicationError, match="empty"):
            (await transport.get("/empty")).json()


async def test_a_response_larger_than_the_limit_is_refused() -> None:
    async with (
        Server({"/big": answer(200, b"x" * 5000), "/ok": answer(200, "ok")}) as server,
        opened(HttpTransport(base_url=server.url, max_response_bytes=1000)) as transport,
    ):
        with pytest.raises(CommunicationError, match="max_response_bytes"):
            await transport.get("/big")
        assert (await transport.get("/ok")).json() == "ok"  # not a lost connection


async def test_without_keep_alive_every_request_has_its_own_connection() -> None:
    async with (
        Server({"/ok": answer(200, "ok")}) as server,
        opened(HttpTransport(base_url=server.url, keep_alive=False)) as transport,
    ):
        for _ in range(3):
            await transport.get("/ok")
    assert server.connections == 4  # the probe at open, then one per request
    assert all(r.headers["connection"] == "close" for r in server.requests)


# -- secrets and destinations -----------------------------------------------------------


async def test_the_token_never_shows_in_describe_repr_or_errors() -> None:
    async def echo_auth(request: Request, writer: asyncio.StreamWriter) -> None:
        await answer(401, {"error": f"bad credentials {request.headers['x-api-key']}"})(request, writer)

    async with Server({"/me": echo_auth}) as server:
        transport = HttpTransport(
            base_url=server.url,
            token=TOKEN,
            token_header="X-Api-Key",
            token_prefix="",
            headers={"X-Site": "B2"},
        )
        description = transport.describe()
        assert TOKEN not in repr(description) and TOKEN not in repr(transport)
        assert description["authenticated"] is True and description["headers"] == ["X-Site"]
        async with opened(transport):
            with pytest.raises(DeviceError) as info:
                await transport.get("/me")
        assert server.requests[0].headers["x-api-key"] == TOKEN
        assert TOKEN not in str(info.value) and TOKEN not in repr(info.value.to_dict())
        assert "bad credentials ***" in info.value.message
        assert "token" in (info.value.hint or "")


async def test_paths_cannot_send_the_request_to_another_server() -> None:
    async with (
        Server({"/api/ok": answer(200, "ok")}) as server,
        opened(HttpTransport(base_url=server.url + "/api", token=TOKEN)) as transport,
    ):
        for path in (
            "http://evil.example/steal",
            "//evil.example/steal",
            f"https://127.0.0.1:{server.port}/api/ok",
            f"http://127.0.0.1:{server.port + 1}/api/ok",
            f"http://user@127.0.0.1:{server.port}/api/ok",
        ):
            with pytest.raises(ConfigurationError, match="another server"):
                await transport.get(path)
        with pytest.raises(ConfigurationError, match="outside base_url"):
            await transport.get(f"http://127.0.0.1:{server.port}/admin")
        for bad in ("/a b", "/ok?x=1", "/../admin", "/ok#frag"):
            with pytest.raises(DriverError):
                await transport.get(bad)
        assert (await transport.get(f"http://127.0.0.1:{server.port}/api/ok")).json() == "ok"
        assert (await transport.get("/ok")).json() == "ok"
    assert [r.path for r in server.requests] == ["/api/ok", "/api/ok"]


async def test_a_redirect_to_another_server_is_never_followed() -> None:
    async with Server({"/steal": answer(200, "got it")}) as other:
        routes = {
            "/away": answer(302, b"", {"Location": f"{other.url}/steal"}),
            "/here": answer(307, b"", {"Location": "/ok"}),
            "/ok": answer(200, "ok"),
        }
        async with Server(routes) as server:
            transport = HttpTransport(base_url=server.url, token=TOKEN, follow_redirects=True)
            async with opened(transport):
                with pytest.raises(CommunicationError, match="refused to follow a redirect") as info:
                    await transport.get("/away")
                assert "base_url" in (info.value.hint or "")
                assert (await transport.post("/here", json={})).json() == "ok"  # same origin is fine
                assert (await transport.get("/ok")).json() == "ok"  # and nothing was marked lost
            async with opened(HttpTransport(base_url=server.url)) as plain:
                with pytest.raises(DeviceError) as unfollowed:
                    await plain.get("/away")
                assert unfollowed.value.device_code == 302
                assert "follow_redirects" in (unfollowed.value.hint or "")
        assert other.requests == []


def test_credentials_in_base_url_are_refused_without_showing_them() -> None:
    with pytest.raises(ConfigurationError) as info:
        HttpTransport(base_url="https://admin:hunter22@reader.lab.local/api")
    assert "hunter22" not in str(info.value)
    assert "token" in (info.value.hint or "")


async def test_https_to_a_server_without_tls_is_explained() -> None:
    async def plain(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read(1)  # a TLS hello, or the probe hanging up
        writer.write(response_bytes(400, b"plain HTTP only"))
        with contextlib.suppress(ConnectionError):
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(plain, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        async with opened(HttpTransport(base_url=f"https://127.0.0.1:{port}", timeout_s=2)) as transport:
            with pytest.raises(CommunicationError) as info:
                await transport.get("/ok")
        assert not isinstance(info.value, CommandTimeoutError)
        assert "TLS" in info.value.message
        assert "verify_tls" in (info.value.hint or "")
    finally:
        server.close()
        await server.wait_closed()


async def test_a_self_signed_instrument_certificate_is_trusted_through_verify_tls(tmp_path: Path) -> None:
    cryptography = pytest.importorskip("cryptography")
    assert cryptography
    import ipaddress
    import ssl

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "reader")])
    now = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - datetime.timedelta(days=3650))
        .not_valid_after(now + datetime.timedelta(days=36500))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .sign(key, hashes.SHA256())
    )
    cert_file, key_file = tmp_path / "ca.pem", tmp_path / "key.pem"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_file, key_file)

    server = Server({"/ok": answer(200, "secure")})
    tls = await asyncio.start_server(server._serve, "127.0.0.1", 0, ssl=context)
    port = tls.sockets[0].getsockname()[1]
    try:
        async with opened(
            HttpTransport(base_url=f"https://127.0.0.1:{port}", verify_tls=str(cert_file))
        ) as ok:
            assert (await ok.get("/ok")).json() == "secure"
        async with opened(HttpTransport(base_url=f"https://127.0.0.1:{port}")) as strict:
            with pytest.raises(CommunicationError, match="TLS") as info:
                await strict.get("/ok")
            assert "self-signed" in (info.value.hint or "")
        async with opened(HttpTransport(base_url=f"https://127.0.0.1:{port}", verify_tls="false")) as loose:
            assert (await loose.get("/ok")).json() == "secure"
    finally:
        tls.close()
        for task in list(server._tasks):
            task.cancel()
        await asyncio.gather(*server._tasks, return_exceptions=True)
        await tls.wait_closed()


# -- configuration --------------------------------------------------------------------


async def test_from_config_takes_the_transport_section_of_a_lab_configuration() -> None:
    async with Server({"/v1/ok": answer(200, "ok")}) as server:
        section = yaml.safe_load(
            textwrap.dedent(
                f"""
                base_url: "{server.url}/v1/"
                timeout_s: 5e-1
                connect_timeout_s: "2"
                headers: {{Opentrons-Version: "3"}}
                token: "{TOKEN}"
                follow_redirects: "no"
                keep_alive: on
                max_response_bytes: "4096"
                """
            )
        )
        transport = HttpTransport.from_config(section)
        assert (transport.timeout_s, transport.connect_timeout_s) == (0.5, 2.0)
        assert (transport.follow_redirects, transport.keep_alive, transport.max_response_bytes) == (
            False,
            True,
            4096,
        )
        assert transport.kind == "http" and not transport.simulated
        assert transport.describe() == {
            "type": "http",
            "base_url": f"{server.url}/v1/",
            "timeout_s": 0.5,
            "connect_timeout_s": 2.0,
            "headers": ["Opentrons-Version"],
            "authenticated": True,
            "token_header": "Authorization",
            "verify_tls": True,
            "follow_redirects": False,
            "keep_alive": True,
            "max_response_bytes": 4096,
        }
        assert server.connections == 0  # constructing opens nothing
        async with opened(transport):
            assert (await transport.get("/ok")).json() == "ok"


BAD_SETTINGS: list[tuple[dict[str, Any], str]] = [
    ({}, "base_url"),
    ({"base_url": ""}, "base_url"),
    ({"base_url": 7}, "base_url"),
    ({"base_url": "ftp://host"}, "base_url"),
    ({"base_url": "192.168.1.40:31950"}, "base_url"),
    ({"base_url": "http://"}, "base_url"),
    ({"base_url": "http://host:99999"}, "base_url"),
    ({"base_url": "http://host/a?b=1"}, "base_url"),
    ({"base_url": "http://ho st"}, "base_url"),
    ({"base_url": "http://host/../x"}, "base_url"),
    ({"base_url": "http://u:p@host"}, "base_url"),
    ({"base_url": "http://[::1"}, "base_url"),
    ({"base_url": "http://[zz]/"}, "base_url"),
    ({"base_url": "http://host:0"}, "base_url"),
    ({"base_url": "http://host:port"}, "base_url"),
    ({"base_url": "http://h/" + "p" * 70_000}, "base_url"),
    ({"base_url": "http://" + "a" * 300 + ".example"}, "base_url"),
    ({"base_url": "http://h", "timeout_s": 0}, "timeout_s"),
    ({"base_url": "http://h", "timeout_s": "soon"}, "timeout_s"),
    ({"base_url": "http://h", "timeout_s": float("nan")}, "timeout_s"),
    ({"base_url": "http://h", "timeout_s": True}, "timeout_s"),
    ({"base_url": "http://h", "timeout_s": 10**400}, "timeout_s"),
    ({"base_url": "http://h", "timeout_s": 10**5000}, "timeout_s"),
    ({"base_url": "http://h", "timeout_s": "9" * 70_000 + "x"}, "timeout_s"),
    ({"base_url": "http://h", "connect_timeout_s": -1}, "connect_timeout_s"),
    ({"base_url": "http://h", "headers": ["X-A: 1"]}, "headers"),
    ({"base_url": "http://h", "headers": {"X A": "1"}}, "header"),
    ({"base_url": "http://h", "headers": {"X-A": "1\r\nX-B: 2"}}, "X-A"),
    ({"base_url": "http://h", "headers": {"X-A": 1}}, "X-A"),
    ({"base_url": "http://h", "headers": {"X-A": "1 "}}, "X-A"),
    ({"base_url": "http://h", "headers": {"X " + "a" * 70_000: "1"}}, "header"),
    ({"base_url": "http://h", "token": ""}, "token"),
    ({"base_url": "http://h", "token": 1234}, "token"),
    ({"base_url": "http://h", "token": "a\nb"}, "Authorization"),
    ({"base_url": "http://h", "token": "abcd "}, "token"),
    ({"base_url": "http://h", "token": "\tabcd"}, "token"),
    ({"base_url": "http://h", "token": "abcd", "headers": {"authorization": "Basic eA=="}}, "Authorization"),
    ({"base_url": "http://h", "token_header": "Bad Header"}, "header"),
    ({"base_url": "http://h", "token_prefix": "Two words"}, "token_prefix"),
    ({"base_url": "http://h", "verify_tls": "/no/such/ca.pem"}, "verify_tls"),
    ({"base_url": "http://h", "verify_tls": 2}, "verify_tls"),
    ({"base_url": "http://h", "verify_tls": "/" + "a" * 70_000}, "verify_tls"),
    ({"base_url": "http://h", "follow_redirects": "maybe"}, "follow_redirects"),
    ({"base_url": "http://h", "keep_alive": None}, "keep_alive"),
    ({"base_url": "http://h", "max_response_bytes": 0}, "max_response_bytes"),
    ({"base_url": "http://h", "max_response_bytes": "lots"}, "max_response_bytes"),
    ({"base_url": "http://h", "max_response_bytes": -(10**5000)}, "max_response_bytes"),
    ({"base_url": "http://h", "port": 80}, "port"),
]


@pytest.mark.parametrize(("settings", "named"), BAD_SETTINGS)
def test_from_config_refuses_bad_settings_and_names_them(settings: dict[str, Any], named: str) -> None:
    with pytest.raises(ConfigurationError) as info:
        HttpTransport.from_config(settings)
    assert named in info.value.message
    assert info.value.hint
    assert len(info.value.message) < 600  # however long the refused value is


def test_a_verify_tls_file_without_a_certificate_is_refused_when_the_configuration_is_loaded(
    tmp_path: Path,
) -> None:
    bundle = tmp_path / "ca.pem"
    bundle.write_text("this is not a certificate\n", encoding="ascii")
    with pytest.raises(ConfigurationError, match="cannot load the CA certificate") as info:
        HttpTransport.from_config({"base_url": "https://192.168.1.40", "verify_tls": str(bundle)})
    assert "PEM" in (info.value.hint or "")
    # A directory of certificates is taken as it is: its files are read when they are needed.
    folder = HttpTransport(base_url="https://192.168.1.40", verify_tls=str(tmp_path))
    assert folder.describe()["verify_tls"] == str(tmp_path)


def test_a_missing_httpx2_is_reported_with_the_extra_to_install(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "httpx2", None)
    with pytest.raises(ConfigurationError) as info:
        HttpTransport(base_url="http://192.168.1.40")
    assert "labmux[http]" in (info.value.hint or "")
    assert EmulatedHttpTransport(lambda request: {}).kind == "http"  # the emulator does not need it


async def test_bad_request_arguments_are_driver_errors_and_send_nothing() -> None:
    async with Server() as server, opened(HttpTransport(base_url=server.url)) as transport:
        cases: list[Callable[[], Awaitable[Any]]] = [
            lambda: transport.request("GE T", "/x"),
            lambda: transport.post("/x", json={"a": 1}, content=b"x"),
            lambda: transport.post("/x", json={"t": float("nan")}),
            lambda: transport.post("/x", json={"t": object()}),
            lambda: transport.get("/x", params={"a": object()}),
            lambda: transport.get("/x", headers={"X-A": "1\n2"}),
            lambda: transport.get("/x", timeout_s=0),
            lambda: transport.get(7),
        ]
        for case in cases:
            with pytest.raises(DriverError):
                await case()
    assert server.requests == []


# -- the emulator -----------------------------------------------------------------------


async def test_the_emulator_answers_with_the_handlers_results() -> None:
    async def run(request: HttpRequest) -> Any:
        await asyncio.sleep(0)
        return 201, {"id": "run-1", "protocol": request.json["protocol"]}

    def handler(request: HttpRequest) -> Any:
        if request.path == "/health":
            return {"name": "OT-2", "api_version": "7.0"}
        if request.path == "/runs" and request.method == "POST":
            return run(request)
        if request.path == "/raw":
            return HttpResponse(200, headers={"Content-Type": "text/plain"}, content=b"plain")
        if request.path == "/nothing":
            return 204, None
        return 404, {"message": f"no route {request.method} {request.path}"}

    transport = EmulatedHttpTransport(handler)
    assert transport.simulated and transport.kind == "http"
    async with opened(transport):
        assert (await transport.get("health")).json() == {"name": "OT-2", "api_version": "7.0"}
        created = await transport.post("/runs", json={"protocol": "p1"}, params={"dry": True})
        assert created.status == 201 and created.json()["protocol"] == "p1"
        assert (await transport.get("/raw")).text == "plain"
        assert (await transport.delete("/nothing")).content == b""
        with pytest.raises(DeviceError) as info:
            await transport.get("/missing")
        assert info.value.device_code == 404 and "no route GET /missing" in info.value.message
    posted = transport.requests[1]
    assert (posted.method, posted.path, posted.params) == ("POST", "/runs", {"dry": "true"})
    assert posted.json == {"protocol": "p1"} and posted.content == b'{"protocol":"p1"}'
    assert posted.headers["content-type"] == "application/json"
    assert [r.path for r in transport.requests] == ["/health", "/runs", "/raw", "/nothing", "/missing"]
    assert transport.describe()["type"] == "emulated-http"


async def test_the_emulator_hands_the_handler_a_copy_of_the_json_body() -> None:
    def handler(request: HttpRequest) -> Any:
        request.json["mutated"] = True
        return request.json

    body: dict[str, Any] = {"a": [1, 2]}
    async with opened(EmulatedHttpTransport(handler)) as transport:
        assert (await transport.post("/x", json=body)).json() == {"a": [1, 2], "mutated": True}
    assert body == {"a": [1, 2]}


async def test_a_slow_emulated_handler_times_out_and_the_transport_stays_usable() -> None:
    calls = 0

    async def handler(request: HttpRequest) -> Any:
        nonlocal calls
        calls += 1
        if request.path == "/slow":
            await asyncio.sleep(30)
        return {"call": calls}

    # A generous limit for the request that must succeed; the short one for the one that must not.
    async with opened(EmulatedHttpTransport(handler, timeout_s=10)) as transport:
        with pytest.raises(CommandTimeoutError, match="GET /slow: no complete response within 0.05 s"):
            await transport.get("/slow", timeout_s=0.05)
        assert (await transport.get("/fast")).json() == {"call": 2}


async def test_an_emulated_connection_failure_is_sticky_until_reconnect() -> None:
    down = True

    def handler(request: HttpRequest) -> Any:
        if down:
            raise CommunicationError("connection reset by peer", hint="robot rebooted")
        return "up"

    transport = EmulatedHttpTransport(handler)
    await transport.open()
    with pytest.raises(CommunicationError, match="reset"):
        await transport.get("/x")
    down = False
    with pytest.raises(CommunicationError, match="lost earlier") as info:
        await transport.get("/x")
    assert info.value.hint == "robot rebooted"
    assert len(transport.requests) == 1
    await transport.close()
    await transport.open()
    assert (await transport.get("/x")).json() == "up"
    await transport.close()


async def test_a_broken_emulator_is_a_driver_error_not_a_raw_exception() -> None:
    def handler(request: HttpRequest) -> Any:
        if request.path == "/key":
            raise KeyError("well")
        if request.path == "/tuple":
            return (200, {}, "extra")
        return {"not json": object()}

    async with opened(EmulatedHttpTransport(handler)) as transport:
        for path in ("/key", "/tuple", "/object"):
            with pytest.raises(DriverError):
                await transport.get(path)
        with pytest.raises(DriverError):
            HttpResponse(42)


async def test_the_emulator_refuses_what_the_real_transport_refuses() -> None:
    transport = EmulatedHttpTransport(lambda request: "ok")
    with pytest.raises(CommunicationError, match="not open"):
        await transport.get("/x")
    async with opened(transport):
        with pytest.raises(ConfigurationError, match="another server"):
            await transport.get("http://evil.example/x")
        assert (await transport.get("http://emulator.invalid/x")).json() == "ok"
        with pytest.raises(DriverError):
            await transport.get("/x?y=1")
    assert [r.path for r in transport.requests] == ["/x"]


async def test_emulated_requests_are_serialised_and_closing_ends_one_in_progress() -> None:
    active = 0
    most = 0
    gate = asyncio.Event()

    async def handler(request: HttpRequest) -> Any:
        nonlocal active, most
        active += 1
        most = max(most, active)
        if request.path == "/wait":
            await gate.wait()
        await asyncio.sleep(0)
        active -= 1
        return request.path

    transport = EmulatedHttpTransport(handler)
    async with opened(transport):
        results = await asyncio.gather(*(transport.get(f"/p{i}") for i in range(5)))
        assert [r.json() for r in results] == [f"/p{i}" for i in range(5)] and most == 1
    await transport.open()
    waiting = asyncio.create_task(transport.get("/wait"))
    await eventually(lambda: active == 1)
    await transport.close()
    gate.set()
    with pytest.raises(CommunicationError, match="closed during the request"):
        await waiting


async def test_closing_the_emulator_ends_a_request_in_progress_at_once_as_on_the_real_transport() -> None:
    cancelled = asyncio.Event()

    async def handler(request: HttpRequest) -> Any:
        if request.path == "/wait":
            try:
                await asyncio.Event().wait()  # an instrument that never answers
            except asyncio.CancelledError:
                cancelled.set()
                raise
        return request.path

    transport = EmulatedHttpTransport(handler, timeout_s=10)
    await transport.open()
    waiting = asyncio.create_task(transport.get("/wait"))
    await eventually(lambda: len(transport.requests) == 1)
    started = time.monotonic()
    await transport.close()
    with pytest.raises(CommunicationError, match="closed during the request"):
        async with asyncio.timeout(9):  # fail, rather than wait out timeout_s, without the fix
            await waiting
    assert cancelled.is_set() and time.monotonic() - started < 5  # not the 10 s time limit
    # Reconnected, the emulator is not held up by the request of the old session, and not lost.
    await transport.open()
    async with asyncio.timeout(10):
        assert (await transport.get("/after")).json() == "/after"
    await transport.close()


async def test_a_timed_out_emulated_handler_has_unwound_before_the_next_request_starts() -> None:
    events: list[str] = []

    async def handler(request: HttpRequest) -> Any:
        events.append(f"start {request.path}")
        try:
            if request.path == "/slow":
                await asyncio.sleep(30)
        finally:
            events.append(f"end {request.path}")
        return "ok"

    async with opened(EmulatedHttpTransport(handler, timeout_s=10)) as transport:
        with pytest.raises(CommandTimeoutError):
            await transport.get("/slow", timeout_s=0.05)
        assert events == ["start /slow", "end /slow"]
        await transport.get("/next")
    assert events == ["start /slow", "end /slow", "start /next", "end /next"]


async def test_each_emulated_request_gets_its_own_response_object() -> None:
    shared = HttpResponse(200, headers={"Content-Type": "text/plain"}, content=b"not json")
    async with opened(EmulatedHttpTransport(lambda request: shared)) as transport:
        first = await transport.get("/first")
        second = await transport.get("/second")
    assert first is not second and first is not shared
    assert first.request is not None and first.request.path == "/first"
    with pytest.raises(CommunicationError, match="GET /first: the body is not JSON"):
        first.json()
    assert shared.request is None


def test_headers_and_reprs() -> None:
    headers = HttpHeaders([("Set-Cookie", "a=1"), ("set-cookie", "b=2"), ("X-One", "1")])
    assert headers["SET-COOKIE"] == "a=1, b=2" and len(headers) == 2 and "x-one" in headers
    assert "a=1" not in repr(headers)
    assert repr(HttpRequest("GET", "/x")) == "HttpRequest(GET /x)"
    response = HttpResponse(200, headers={"Content-Type": "text/plain; charset=latin-1"}, content=b"Grad\xb0")
    assert response.text == "Grad\u00b0" and response.reason == "OK"
    assert "200" in repr(response)
    gc.collect()


# -- data beyond the response ------------------------------------------------------------


def and_then(first: bytes, more: bytes) -> Route:
    """A route that sends a complete response and, in the same write, something nobody asked for."""

    async def route(request: Request, writer: asyncio.StreamWriter) -> None:
        writer.write(first + more)
        await writer.drain()

    return route


FIRST, STALE = response_bytes(200, b'{"answer": "first"}'), response_bytes(200, b'{"answer": "stale"}')
TWICE: dict[str, Route] = {"/twice": and_then(FIRST, STALE), "/fresh": answer(200, {"answer": "fresh"})}


async def test_a_second_response_on_the_connection_is_never_the_answer_to_the_next_request() -> None:
    async with Server(TWICE) as server, opened(HttpTransport(base_url=server.url)) as transport:
        await transport.get("/fresh")
        with pytest.raises(CommunicationError) as info:
            await transport.get("/twice")
        assert not isinstance(info.value, CommandTimeoutError)
        assert "GET /twice: the instrument sent more data after its response" in info.value.message
        assert "keep_alive: false" in (info.value.hint or "")
        # The next request gets its own answer, and the transport was not marked as lost.
        assert (await transport.get("/fresh")).json() == {"answer": "fresh"}
        assert (await transport.get("/fresh")).json() == {"answer": "fresh"}
        connections = [request.connection for request in server.requests]
        if kept_alive():
            assert connections[1] == connections[0]  # "/twice" went out on the kept connection ...
            assert connections[2] != connections[1]  # ... which was given up with what it held;
            assert connections[3] == connections[2]  # connections are kept again afterwards.
        else:
            assert len(set(connections)) == 4  # every request on a connection of its own


async def test_without_keep_alive_whatever_follows_a_response_is_ignored() -> None:
    async with (
        Server(TWICE) as server,
        opened(HttpTransport(base_url=server.url, keep_alive=False)) as transport,
    ):
        assert (await transport.get("/twice")).json() == {"answer": "first"}
        assert (await transport.get("/fresh")).json() == {"answer": "fresh"}


async def test_a_reply_nobody_asked_for_that_arrives_between_two_requests_is_not_the_next_answer() -> None:
    go = asyncio.Event()
    stale_sent = asyncio.Event()

    async def answer_and_later_more(request: Request, writer: asyncio.StreamWriter) -> None:
        writer.write(FIRST)
        await writer.drain()
        await go.wait()
        try:
            writer.write(STALE)
            await writer.drain()  # fails where the client has closed the connection already
        finally:
            stale_sent.set()

    routes = {"/first": answer_and_later_more, "/fresh": answer(200, {"answer": "fresh"})}
    async with Server(routes) as server, opened(HttpTransport(base_url=server.url)) as transport:
        assert (await transport.get("/first")).json() == {"answer": "first"}
        go.set()
        await stale_sent.wait()
        if kept_alive():
            (kept,) = transport._pool._pool.connections  # the idle connection, inside httpx2
            await eventually(lambda: kept._connection._network_stream.get_extra_info("is_readable"))
            # httpx2 does not reuse an idle connection on which something has arrived; this transport
            # relies on that for everything that comes after a response has been read to its end.
        else:
            # Where that cannot be seen, no connection is kept to receive it.
            assert not transport._pool._pool.connections
        assert (await transport.get("/fresh")).json() == {"answer": "fresh"}
        assert server.requests[1].connection != server.requests[0].connection


async def test_where_data_on_an_idle_connection_cannot_be_seen_no_connection_is_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As under Windows' proactor event loop: every request opens its own connection."""
    monkeypatch.setattr(http_module, "_idle_data_visible", lambda loop: False)
    async with Server(TWICE) as server, opened(HttpTransport(base_url=server.url)) as transport:
        assert (await transport.get("/fresh")).json() == {"answer": "fresh"}
        assert not transport._pool._pool.connections  # inside httpx2
        assert (await transport.get("/fresh")).json() == {"answer": "fresh"}
        with pytest.raises(CommunicationError, match="more data after its response"):
            await transport.get("/twice")  # what came with the response is still noticed
        assert (await transport.get("/fresh")).json() == {"answer": "fresh"}
    assert len({request.connection for request in server.requests}) == 4


async def test_blank_lines_after_a_response_cost_only_the_connection() -> None:
    routes = {"/padded": and_then(response_bytes(200, b'"padded"'), b"\r\n"), "/ok": answer(200, "ok")}
    async with Server(routes) as server, opened(HttpTransport(base_url=server.url)) as transport:
        assert (await transport.get("/padded")).json() == "padded"
        assert (await transport.get("/ok")).json() == "ok"
        assert server.requests[1].connection != server.requests[0].connection


async def test_data_after_a_redirect_is_not_the_answer_to_the_request_that_follows_the_redirect() -> None:
    redirect = response_bytes(307, b"", {"Location": "/target"})
    routes = {"/start": and_then(redirect, STALE), "/target": answer(200, {"answer": "real"})}
    async with (
        Server(routes) as server,
        opened(HttpTransport(base_url=server.url, follow_redirects=True)) as transport,
    ):
        with pytest.raises(CommunicationError, match="more data after its response"):
            await transport.get("/start")
        assert server.requests_to("/target") == []
        assert (await transport.get("/target")).json() == {"answer": "real"}


async def test_connections_are_not_reused_when_httpx2_does_not_show_what_they_hold(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async with Server(TWICE) as server, opened(HttpTransport(base_url=server.url)) as transport:
        await transport.get("/fresh")
        # What the transport relies on, and what an upgrade of httpx2 may take away:
        assert http_module._surplus(transport._pool) == b""
        monkeypatch.setattr(http_module, "_surplus", lambda pool: None)
        with caplog.at_level(logging.WARNING, logger="labmux.transports.http"):
            assert (await transport.get("/twice")).json() == {"answer": "first"}
            await eventually(lambda: not server._writers)  # given up at once, with what it held
            assert (await transport.get("/fresh")).json() == {"answer": "fresh"}
            assert (await transport.get("/fresh")).json() == {"answer": "fresh"}
        assert len({request.connection for request in server.requests}) == 4
        assert [r.levelname for r in caplog.records if "not reused" in r.getMessage()] == ["WARNING"]


async def test_data_left_on_a_kept_connection_is_found_before_the_next_request_at_the_latest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = http_module._surplus
    checks = 0

    def blind_once(pool: Any) -> bytes | None:
        nonlocal checks
        checks += 1
        return b"" if checks == 2 else real(pool)  # the check after the first response sees nothing

    monkeypatch.setattr(http_module, "_surplus", blind_once)
    async with Server(TWICE) as server, opened(HttpTransport(base_url=server.url)) as transport:
        assert (await transport.get("/twice")).json() == {"answer": "first"}
        assert (await transport.get("/fresh")).json() == {"answer": "fresh"}
        assert server.requests[1].connection != server.requests[0].connection
    assert checks == 4


async def test_redirects_are_followed_a_limited_number_of_times_and_only_to_valid_locations() -> None:
    routes = {
        "/loop": answer(302, b"", {"Location": "/loop"}),
        "/broken": answer(302, b"", {"Location": "http://host:port/x"}),
        "/ok": answer(200, "ok"),
    }
    async with (
        Server(routes) as server,
        opened(HttpTransport(base_url=server.url, follow_redirects=True)) as transport,
    ):
        with pytest.raises(CommunicationError, match="GET /loop: too many redirects") as info:
            await transport.get("/loop")
        assert "base_url" in (info.value.hint or "")
        assert len(server.requests_to("/loop")) == 6
        with pytest.raises(CommunicationError, match="GET /broken: HTTP 302 redirects to a location"):
            await transport.get("/broken")
        assert (await transport.get("/ok")).json() == "ok"  # neither marked the transport as lost


async def test_a_status_that_http_does_not_have_is_a_communication_error() -> None:
    routes = {"/odd": answer(999, "?"), "/ok": answer(200, "ok")}
    async with Server(routes) as server, opened(HttpTransport(base_url=server.url)) as transport:
        for expect in (None, "any", 999):
            with pytest.raises((CommunicationError, DriverError)) as info:
                await transport.get("/odd", expect=expect)
            if expect != 999:  # a driver that expects status 999 has a bug of its own
                assert isinstance(info.value, CommunicationError)
                assert "GET /odd: the instrument answered with status 999" in info.value.message
                assert "base_url" in (info.value.hint or "")
        assert (await transport.get("/ok")).json() == "ok"  # and the transport was not marked as lost


async def test_what_answers_without_speaking_http_is_reported_with_a_message_of_bounded_length() -> None:
    async def not_http(request: Request, writer: asyncio.StreamWriter) -> None:
        writer.write(b"SSH-2.0-" + b"x" * 60_000 + b"\r\n\r\n")
        await writer.drain()

    async with Server({"/x": not_http}) as server, opened(HttpTransport(base_url=server.url)) as transport:
        with pytest.raises(CommunicationError) as info:
            await transport.get("/x")
        assert "failed during the exchange" in info.value.message and "SSH-2.0" in info.value.message
        assert len(info.value.message) < 600  # the HTTP client quotes all of what it could not read
        with pytest.raises(CommunicationError, match="lost earlier") as later:
            await transport.get("/x")
        assert len(later.value.message) < 1000


# -- closing while a request is under way --------------------------------------------------


async def test_a_request_cut_off_by_close_does_not_mark_the_reopened_transport_as_lost() -> None:
    entered = asyncio.Event()

    async def hold(request: Request, writer: asyncio.StreamWriter) -> None:
        entered.set()
        await asyncio.sleep(30)

    async with Server({"/hold": hold, "/ok": answer(200, "ok")}) as server:
        transport = HttpTransport(base_url=server.url)
        await transport.open()
        task = asyncio.create_task(transport.get("/hold"))
        await entered.wait()
        await transport.close()
        await transport.open()  # the Lab reconnects the device before the old request has noticed
        try:
            with pytest.raises(CommunicationError, match="closed during the request"):
                await task
            assert (await transport.get("/ok")).json() == "ok"
        finally:
            await transport.close()


async def test_an_emulated_failure_from_before_a_reconnect_does_not_mark_the_new_session_as_lost() -> None:
    entered = asyncio.Event()
    fail = asyncio.Event()

    async def handler(request: HttpRequest) -> Any:
        if request.path == "/hang":
            entered.set()
            await fail.wait()
            raise CommunicationError("connection reset by peer", hint="robot rebooted")
        return "ok"

    transport = EmulatedHttpTransport(handler)
    await transport.open()
    task = asyncio.create_task(transport.get("/hang"))
    await entered.wait()
    await transport.close()
    async with opened(transport):
        fail.set()
        with pytest.raises(CommunicationError, match="closed during the request"):
            await task
        assert (await transport.get("/ok")).json() == "ok"


async def test_a_request_still_connecting_when_the_transport_is_closed_is_never_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connecting = asyncio.Event()
    connect = asyncio.Event()
    real_connect = anyio.connect_tcp

    async def slow_connect(*args: Any, **kwargs: Any) -> Any:
        connecting.set()
        await connect.wait()
        return await real_connect(*args, **kwargs)

    async with Server({"/run": answer(200, "started")}) as server:
        transport = HttpTransport(base_url=server.url)
        await transport.open()
        monkeypatch.setattr(anyio, "connect_tcp", slow_connect)
        task = asyncio.create_task(transport.post("/run", json={"protocol": "p1"}))
        await connecting.wait()
        await transport.close()  # the device is disconnected: nothing may reach the instrument now
        connect.set()
        with pytest.raises(
            CommunicationError, match="POST /run: the transport was closed during the request"
        ):
            await task
        # The connection came about after all (the second after the probe at open) and was closed
        # again without the command on it.
        await eventually(lambda: server.connections == 2 and not server._writers)
        assert server.requests == []


# -- arguments and values that must not get through as they are ----------------------------------


async def test_arguments_that_cannot_be_sent_are_driver_errors_not_raw_exceptions() -> None:
    huge = "9" * 70_000
    deep: list[Any] = []
    for _ in range(100_000):
        deep = [deep]
    async with Server() as server, opened(HttpTransport(base_url=server.url)) as transport:
        cases: list[Callable[[], Awaitable[Any]]] = [
            lambda: transport.get("/x", expect=[[200]]),
            lambda: transport.get("/x", expect=huge),
            lambda: transport.get("/x", expect=10**5000),
            lambda: transport.get(f"http://127.0.0.1:port{server.port}/x"),
            lambda: transport.get("http://[bad"),
            lambda: transport.get("//[bad"),
            lambda: transport.get("/" + huge),
            lambda: transport.get("/x", params={"q": huge}),
            lambda: transport.get("/x", params={"q": "\ud800"}),
            lambda: transport.get("/x", params={"\ud800": "v"}),
            lambda: transport.get("/x", params={"n": 10**5000}),
            lambda: transport.get("/x", params={"n": [1, 10**5000]}),
            lambda: transport.get("/x", headers={"X " + huge: "1"}),
            lambda: transport.post("/x", content="\ud800"),
            lambda: transport.post("/x", json=deep),
            lambda: transport.get("/x", timeout_s=10**400),
            lambda: transport.get("/x", timeout_s=10**5000),
            lambda: transport.get("/x", timeout_s=huge),
            lambda: transport.request("GE T" + huge, "/x"),
        ]
        for number, case in enumerate(cases):
            with pytest.raises(DriverError) as info:
                await case()
            assert info.value.hint, number
            assert len(info.value.message) < 600, number
        assert (await transport.get("/x", expect=404)).status == 404  # the transport still works
    assert len(server.requests) == 1


def test_a_response_that_cannot_be_read_is_reported_not_raised_raw() -> None:
    nested = HttpResponse(200, content=b"[" * 100_000 + b"]" * 100_000)
    with pytest.raises(CommunicationError, match="nested too deeply") as info:
        nested.json()
    assert info.value.hint and len(info.value.message) < 300
    # A charset that Python does not know, or knows as something other than a text encoding.
    for charset in ("klingon", "idna", "undefined", "hex", "rot13"):
        headers = {"Content-Type": f"text/plain; charset={charset}"}
        assert HttpResponse(200, headers=headers, content=b"25 \xc2\xb0C").text == "25 \u00b0C", charset
    with pytest.raises(DriverError) as refused:
        HttpResponse(10**5000)
    assert len(refused.value.message) < 300


async def test_a_configured_accept_header_replaces_the_default_one() -> None:
    async with Server({"/x": answer(200, {})}) as server:
        transport = HttpTransport(base_url=server.url, headers={"accept": "text/csv"})
        async with opened(transport):
            await transport.get("/x")
            await transport.get("/x", headers={"ACCEPT": "application/xml"})
    sent = [[ln.lower() for ln in r.lines if ln.lower().startswith("accept:")] for r in server.requests]
    assert sent == [["accept: text/csv"], ["accept: application/xml"]]


async def test_an_international_host_name_is_not_taken_for_another_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_open, real_connect = asyncio.open_connection, anyio.connect_tcp
    asked: list[str] = []

    async def open_connection(host: str, port: int, **kwargs: Any) -> Any:
        asked.append(host)
        return await real_open("127.0.0.1", port, **kwargs)

    async def connect_tcp(remote_host: str, remote_port: int, **kwargs: Any) -> Any:
        asked.append(remote_host)
        return await real_connect("127.0.0.1", remote_port, **kwargs)

    async with Server({"/ok": answer(200, "ok")}) as server:
        # No such name exists: every connection to it is led to the server here.
        monkeypatch.setattr(asyncio, "open_connection", open_connection)
        monkeypatch.setattr(anyio, "connect_tcp", connect_tcp)
        transport = HttpTransport(base_url=f"http://ger\u00e4t.lab.example:{server.port}", token=TOKEN)
        async with opened(transport):
            assert (await transport.get("/ok")).json() == "ok"
            assert (await transport.get(f"http://ger\u00e4t.lab.example:{server.port}/ok")).json() == "ok"
        # The probe, then one connection (or one per request, see kept_alive).
        assert asked == ["xn--gert-noa.lab.example"] * (2 if kept_alive() else 3)
        assert server.requests[0].headers["host"] == f"xn--gert-noa.lab.example:{server.port}"


# -- secrets, however they are spelled -------------------------------------------------------


def test_refused_secrets_are_not_quoted_in_the_refusal() -> None:
    refused: list[dict[str, Any]] = [
        {"token": f"{TOKEN}\n"},
        {"token": f" {TOKEN}"},
        {"token": f"{TOKEN}\x00"},
        {"token": TOKEN, "headers": {"Authorization": f"Basic {TOKEN}"}},
        {"token": TOKEN, "token_prefix": "Two words"},
        {"headers": {"X-Api-Key": f"{TOKEN} "}},
        {"headers": {"X-Api-Key": f"{TOKEN}\r\nX-Other: 1"}},
        {"headers": {"X-Api-Key": TOKEN}, "timeout_s": 0},
    ]
    for settings in refused:
        with pytest.raises(ConfigurationError) as info:
            HttpTransport(**{"base_url": "http://192.168.1.40", **settings})
        assert TOKEN not in str(info.value) and TOKEN not in repr(info.value.to_dict()), settings
    for url in (
        f"http://192.168.1.40/api?key={TOKEN}",
        f"http://192.168.1.40/api#{TOKEN}",
        f"http://admin:{TOKEN}@192.168.1.40:port",
        f"http://admin:{TOKEN}@[bad",
    ):
        with pytest.raises(ConfigurationError) as info:
            HttpTransport(base_url=url)
        assert TOKEN not in str(info.value) and TOKEN not in repr(info.value.to_dict()), url


async def test_an_echoed_token_is_hidden_however_the_instrument_spells_or_places_it() -> None:
    token = 'p4ss\\w0rd"with  two spaces'

    async def echo(request: Request, writer: asyncio.StreamWriter) -> None:
        seen = request.headers["x-api-key"]
        bodies = {
            "/json": json.dumps({"error": f"bad key {seen}"}).encode(),
            "/text": f"bad key {seen}".encode(),
            "/far": b" " * 790 + seen.encode(),  # the excerpt of the body ends inside the token
        }
        await answer(401, bodies[request.path])(request, writer)

    async with Server({"/json": echo, "/text": echo, "/far": echo}) as server:
        transport = HttpTransport(base_url=server.url, token=token, token_header="X-Api-Key", token_prefix="")
        async with opened(transport):
            for path in ("/json", "/text", "/far"):
                with pytest.raises(DeviceError) as info:
                    await transport.get(path)
                shown = info.value.message + repr(info.value.to_dict())
                assert "p4ss" not in shown and "w0rd" not in shown and "spaces" not in shown, path
            page = await transport.get("/text", expect=401)
            with pytest.raises(CommunicationError, match="not JSON") as unreadable:
                page.json()
            assert "p4ss" not in unreadable.value.message and "***" in unreadable.value.message
        assert all(request.headers["x-api-key"] == token for request in server.requests)


async def test_a_token_of_a_few_characters_is_hidden_all_the_same() -> None:
    async def echo(request: Request, writer: asyncio.StreamWriter) -> None:
        await answer(401, f"bad key <{request.headers['x-api-key']}> given".encode())(request, writer)

    for token in ("q9z", "k7", "~"):
        async with Server({"/me": echo}) as server:
            transport = HttpTransport(
                base_url=server.url, token=token, token_header="X-Api-Key", token_prefix=""
            )
            async with opened(transport):
                with pytest.raises(DeviceError) as info:
                    await transport.get("/me")
            assert server.requests[0].headers["x-api-key"] == token
        assert "bad key <***> given" in info.value.message, token
        assert token not in info.value.message + repr(info.value.to_dict()), token

    # A header that only sounds secret is another matter: a value as short as "on" is found all over
    # ordinary text, and what the instrument says has to stay readable.
    async with Server({"/pump": answer(409, b"the pump is on hold")}) as server:
        transport = HttpTransport(base_url=server.url, headers={"X-Auth-Mode": "on"})
        async with opened(transport):
            with pytest.raises(DeviceError, match="the pump is on hold"):
                await transport.post("/pump")
        assert server.requests[0].headers["x-auth-mode"] == "on"


async def test_the_token_is_not_logged_even_at_debug_level(caplog: pytest.LogCaptureFixture) -> None:
    async with Server({"/ok": answer(200, "ok")}) as server:
        with caplog.at_level(logging.DEBUG):
            async with opened(HttpTransport(base_url=server.url, token=TOKEN)) as transport:
                await transport.get("/ok")
                with pytest.raises(DeviceError):
                    await transport.get("/missing")
        assert server.requests[0].headers["authorization"] == f"Bearer {TOKEN}"
    # The HTTP client did log what it was doing, and not the token.
    assert {record.name.split(".")[0] for record in caplog.records} >= {"httpx2", "httpcore2"}
    assert TOKEN not in caplog.text
    assert all(TOKEN not in repr(record.args) for record in caplog.records)


# -- cookies ------------------------------------------------------------------------------------


async def test_cookies_from_the_instrument_last_until_the_transport_is_closed() -> None:
    routes = {"/login": answer(200, {}, {"Set-Cookie": "sid=abc123; Path=/"}), "/state": answer(200, {})}
    async with Server(routes) as server:
        transport = HttpTransport(base_url=server.url)
        async with opened(transport):
            await transport.post("/login")
            await transport.get("/state")
            await transport.get("/state", headers={"Cookie": "sid=mine"})  # what the driver says counts
        async with opened(transport):  # a reconnect starts without the old session
            await transport.get("/state")
        sent = [request.headers.get("cookie") for request in server.requests]
    assert sent == [None, "sid=abc123", "sid=mine", None]


# -- one event loop after another --------------------------------------------------------------


def test_a_transport_can_be_used_in_one_event_loop_after_another() -> None:
    async def handler(request: HttpRequest) -> Any:
        await asyncio.sleep(0)  # so that concurrent requests have to wait for one another
        return request.path

    transport = EmulatedHttpTransport(handler)

    async def session() -> list[Any]:
        async with opened(transport):
            replies = await asyncio.gather(*(transport.get(f"/p{i}") for i in range(3)))
            return [reply.json() for reply in replies]

    assert asyncio.run(session()) == ["/p0", "/p1", "/p2"]
    assert asyncio.run(session()) == ["/p0", "/p1", "/p2"]


def test_a_transport_left_open_when_its_event_loop_ended_says_so_and_can_be_reopened() -> None:
    port = unused_port()
    routes = {"/ok": answer(200, "ok")}
    transport = HttpTransport(base_url=f"http://127.0.0.1:{port}", timeout_s=5)

    async def first_loop() -> None:
        async with Server(routes, port=port):
            await transport.open()
            assert (await transport.get("/ok")).json() == "ok"
            # ... and the program lets its event loop end without closing the transport.

    async def second_loop() -> None:
        async with Server(routes, port=port) as server:
            started = time.monotonic()
            for _ in range(2):
                with pytest.raises(CommunicationError, match="GET /ok: the transport was opened in another"):
                    await transport.get("/ok")
            assert time.monotonic() - started < 5  # at once, not when the 5 s time limit expires
            assert server.requests == []
            await transport.close()
            async with opened(transport):
                assert (await transport.get("/ok")).json() == "ok"

    with warnings.catch_warnings():
        # Python reports the connection that the first loop left open, which is the point here.
        warnings.simplefilter("ignore", ResourceWarning)
        asyncio.run(first_loop())
        asyncio.run(second_loop())
        gc.collect()
