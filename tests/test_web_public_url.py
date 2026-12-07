"""The console behind a forwarding proxy that ends TLS (GitHub Codespaces): ``public_url``, end to end.

No Codespace is available to the tests, so a small reverse proxy written
here stands in for GitHub's: it listens on its own port, forwards every
request to the console, and - like the proxies that forward a port under
another name - may rewrite ``Host`` to the console's own address and adds
``X-Forwarded-*`` and ``Forwarded`` headers.  The browser's side is played by
an HTTP client that sends what a browser on
``https://<codespace>-8765.app.github.dev`` sends: that ``Origin``, and that
``Host`` (which the proxy keeps or rewrites).

What must hold: with ``public_url`` set, signing in with the link, reading
the status, engaging and resetting the emergency stop and reading the event
stream all work through the proxy; without it, or from any other origin,
they are refused; and the forwarded headers change nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import urllib.parse
from collections.abc import AsyncIterator
from typing import Any

import httpx2
import pytest

from labmux import Lab, Toolset
from labmux.web import ConsoleServer, create_app, default_allowed_hosts

pytestmark = pytest.mark.anyio

TOKEN = "Pu8licUrl-4f9c1e0b2a7d-operator-token-for-tests"
PUBLIC_HOST = "fluffy-space-guide-8765.app.github.dev"
PUBLIC = f"https://{PUBLIC_HOST}"
#: What the proxy adds to every request; none of it may matter to the console.
FORGED = {
    "X-Forwarded-Host": "evil.example",
    "X-Forwarded-Proto": "https",
    "X-Forwarded-For": "203.0.113.7",
    "X-Forwarded-Port": "443",
    "Forwarded": f"for=203.0.113.7;host={PUBLIC_HOST};proto=https",
}


class ReverseProxy:
    """A minimal HTTP/1.1 reverse proxy: one request per connection, ``Host`` kept or rewritten."""

    def __init__(self, upstream_port: int, *, rewrite_host: bool, extra: dict[str, str]) -> None:
        self.upstream_port = upstream_port
        self.rewrite_host = rewrite_host
        self.extra = extra
        self.seen_hosts: list[str] = []
        self._server: asyncio.Server | None = None
        self.port = 0

    async def __aenter__(self) -> ReverseProxy:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self._server is not None
        self._server.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._server.wait_closed(), 10.0)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream_writer: asyncio.StreamWriter | None = None
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            request_line, *lines = [line for line in head.split("\r\n") if line]
            kept = [
                line for line in lines if line.split(":", 1)[0].strip().lower() not in ("host", "connection")
            ]
            original = next(
                line.split(":", 1)[1].strip() for line in lines if line.lower().startswith("host:")
            )
            host = f"127.0.0.1:{self.upstream_port}" if self.rewrite_host else original
            self.seen_hosts.append(host)
            out = [request_line, f"Host: {host}", *kept, *(f"{k}: {v}" for k, v in self.extra.items())]
            out.append("Connection: close")
            # The body goes with the head, in one write: the console answers a refusal from the head
            # alone and closes; a body arriving after that makes the close a reset, which on Windows
            # throws away the answer (see labmux._local_http).
            length = sum(
                int(line.split(":", 1)[1]) for line in lines if line.lower().startswith("content-length:")
            )
            body = await reader.readexactly(length)
            upstream_reader, upstream_writer = await asyncio.open_connection("127.0.0.1", self.upstream_port)
            upstream_writer.write(("\r\n".join(out) + "\r\n\r\n").encode("latin-1") + body)
            await upstream_writer.drain()

            async def pipe(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
                with contextlib.suppress(ConnectionError):
                    while chunk := await source.read(65536):
                        sink.write(chunk)
                        await sink.drain()

            upload = asyncio.create_task(pipe(reader, upstream_writer))
            try:
                await pipe(upstream_reader, writer)
            finally:
                upload.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await upload
        except (asyncio.IncompleteReadError, ConnectionError, StopIteration):
            pass
        finally:
            for w in (upstream_writer, writer):
                if w is not None:
                    w.close()
                    with contextlib.suppress(Exception):
                        await w.wait_closed()


@contextlib.asynccontextmanager
async def through_proxy(
    lab: Lab, *, public_url: str | None, rewrite_host: bool
) -> AsyncIterator[tuple[httpx2.AsyncClient, ReverseProxy, Any]]:
    """A served console (port picked by the system), a proxy in front, and a client of the proxy."""
    app = create_app(
        lab,
        Toolset(lab),
        operator_token=TOKEN,
        allowed_hosts=default_allowed_hosts("127.0.0.1", 0),
        public_url=public_url,
        heartbeat_s=0.2,
    )
    server = ConsoleServer(app, host="127.0.0.1", port=0, shutdown_grace_s=1.0)
    info = await server.start()
    try:
        async with (
            ReverseProxy(info.port, rewrite_host=rewrite_host, extra=FORGED) as proxy,
            httpx2.AsyncClient(
                base_url=f"http://127.0.0.1:{proxy.port}",
                headers={"host": PUBLIC_HOST},
                trust_env=False,
                timeout=5.0,
                limits=httpx2.Limits(max_keepalive_connections=0),
            ) as client,
        ):
            yield client, proxy, info
    finally:
        await server.stop()


#: What the console's page in the browser sends with a state change, and with a GET.
PAGE = {"origin": PUBLIC, "sec-fetch-site": "same-origin"}
PAGE_GET = {"sec-fetch-site": "same-origin"}


def token_of(link: str) -> str:
    fragment = urllib.parse.urlsplit(link).fragment
    return urllib.parse.unquote(fragment.removeprefix("token="))


async def sign_in(client: httpx2.AsyncClient, token: str) -> dict[str, str]:
    response = await client.post("/api/session", json={"token": token, "operator": "sam"}, headers=PAGE)
    assert response.status_code == 200, response.text
    set_cookie = response.headers["set-cookie"]
    assert "; Secure" in set_cookie and "HttpOnly" in set_cookie
    value = set_cookie.split(";", 1)[0].split("=", 1)[1]
    # A browser sends a Secure cookie to the https address; the test client talks http to the proxy.
    return {"cookie": f"labmux_session={value}"}


@pytest.mark.parametrize("rewrite_host", [True, False], ids=["host-rewritten", "host-kept"])
async def test_the_console_works_through_a_forwarding_proxy(lab: Lab, rewrite_host: bool) -> None:
    async with through_proxy(lab, public_url=PUBLIC + "/", rewrite_host=rewrite_host) as (
        client,
        proxy,
        info,
    ):
        # The page itself, as the sign-in link opens it (a top-level navigation).
        page = await client.get("/", headers={"sec-fetch-site": "none", "sec-fetch-mode": "navigate"})
        assert page.status_code == 200 and "text/html" in page.headers["content-type"]
        link = f"{PUBLIC}/#token={urllib.parse.quote(TOKEN, safe='')}"  # what the CLI prints
        cookie = await sign_in(client, token_of(link))

        status = await client.get("/api/status", headers={**cookie, **PAGE_GET})
        assert status.status_code == 200, status.text
        assert "hs_1" in json.dumps(status.json())

        async with client.stream("GET", "/api/events", headers={**cookie, **PAGE_GET}) as events:
            assert events.status_code == 200
            assert events.headers["content-type"].startswith("text/event-stream")
            lines = events.aiter_lines()

            async def until(name: str) -> dict[str, Any]:
                async with asyncio.timeout(5.0):
                    async for line in lines:
                        if line == f"event: {name}":
                            return {"event": name}
                raise AssertionError(f"the stream ended before {name!r}")

            await until("hello")
            engaged = await client.post("/api/estop", json={"reason": "demo"}, headers={**cookie, **PAGE})
            assert engaged.status_code == 200, engaged.text
            assert lab.estop.engaged
            reset = await client.post(
                "/api/estop/reset",
                json={"note": "bench checked", "acknowledged": True},
                headers={**cookie, **PAGE},
            )
            assert reset.status_code == 200 and reset.json()["reset"] is True
            assert reset.json()["emergency_stop"]["engaged"] is False

        expected = f"127.0.0.1:{info.port}" if rewrite_host else PUBLIC_HOST
        assert set(proxy.seen_hosts) == {expected}


@pytest.mark.parametrize("rewrite_host", [True, False], ids=["host-rewritten", "host-kept"])
async def test_without_a_public_url_the_proxied_page_is_refused(lab: Lab, rewrite_host: bool) -> None:
    async with through_proxy(lab, public_url=None, rewrite_host=rewrite_host) as (client, _proxy, _info):
        response = await client.post("/api/session", json={"token": TOKEN, "operator": "sam"}, headers=PAGE)
        # Kept, the public host is unknown (421); rewritten, the public origin is foreign (403).
        assert response.status_code == (403 if rewrite_host else 421)
        assert "set-cookie" not in response.headers


@pytest.mark.parametrize("origin", ["https://evil.example", f"http://{PUBLIC_HOST}", "null"])
async def test_another_origin_is_refused_through_the_proxy(lab: Lab, origin: str) -> None:
    async with through_proxy(lab, public_url=PUBLIC, rewrite_host=True) as (client, _proxy, _info):
        response = await client.post(
            "/api/session",
            json={"token": TOKEN, "operator": "sam"},
            headers={"origin": origin, "sec-fetch-site": "same-origin"},
        )
        assert response.status_code == 403
        assert response.json()["error"]["type"] == "foreign_origin"
        assert not lab.estop.engaged


async def test_forwarded_headers_cannot_name_an_allowed_host(lab: Lab) -> None:
    """A request to the console's socket under a foreign Host stays refused, whatever it forwards."""
    app = create_app(
        lab,
        Toolset(lab),
        operator_token=TOKEN,
        allowed_hosts=default_allowed_hosts("127.0.0.1", 0),
        public_url=PUBLIC,
    )
    server = ConsoleServer(app, host="127.0.0.1", port=0, shutdown_grace_s=1.0)
    info = await server.start()
    try:
        async with httpx2.AsyncClient(base_url=info.url, trust_env=False, timeout=5.0) as client:
            forged = {
                "host": "evil.example",
                "x-forwarded-host": PUBLIC_HOST,
                "x-forwarded-proto": "https",
                "forwarded": f"host={PUBLIC_HOST};proto=https",
                "origin": PUBLIC,
            }
            response = await client.post(
                "/api/session", json={"token": TOKEN, "operator": "x"}, headers=forged
            )
            assert response.status_code == 421
    finally:
        await server.stop()


def test_with_a_public_url_the_page_may_be_opened_from_another_sites_link() -> None:
    """The link in a Codespace's terminal is opened by the editor's page: a cross-site navigation."""
    from labmux.web.security import GatePolicy, check_request

    public = GatePolicy.create(["127.0.0.1:8765"], public_url="https://demo-8765.app.github.dev")
    local = GatePolicy.create(["127.0.0.1:8765"])

    def navigation(site: str, path: str = "/", **extra: str) -> dict[str, str]:
        headers = {
            "host": "demo-8765.app.github.dev",
            "sec-fetch-site": site,
            "sec-fetch-mode": "navigate",
            "sec-fetch-dest": "document",
        }
        return headers | extra

    for site in ("none", "same-site", "cross-site", "same-origin"):
        assert check_request("GET", "/", navigation(site), public) is None, site
    # Only the page itself, only as a top-level document, only with a safe method.
    refused = check_request("GET", "/api/status", navigation("cross-site"), public)
    assert refused is not None and refused.status == 403
    framed = navigation("cross-site") | {"sec-fetch-dest": "iframe"}
    assert check_request("GET", "/", framed, public) is not None
    fetched = navigation("cross-site") | {"sec-fetch-mode": "cors", "sec-fetch-dest": "empty"}
    assert check_request("GET", "/", fetched, public) is not None
    posted = navigation("cross-site") | {"content-type": "application/json"}
    assert check_request("POST", "/", posted, public) is not None
    # Without a public address nothing changes: another site cannot even open the page.
    at_home = navigation("cross-site") | {"host": "127.0.0.1:8765"}
    refused = check_request("GET", "/", at_home, local)
    assert refused is not None and refused.type == "cross_site_request"
