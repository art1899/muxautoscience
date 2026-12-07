"""An offline stand-in for the Claude Messages API, for tests.

The fake is a handler for ``httpx2.MockTransport`` (the ``anthropic`` SDK 2.x is
built on ``httpx2``), so every request travels through the *real* SDK code:
request building, headers, SSE decoding, event accumulation, error mapping and
retries.  Nothing touches the network and no credential is read from the
environment - the client is always built with the literal key ``test-key``::

    fake = FakeAnthropic(
        stream_body([text("Checking."), tool_use("toolu_1", "list_devices", {})], stop_reason="tool_use"),
        stream_body([text("Two devices.")]),
    )
    backend = AnthropicBackend(client=fake.client())
    ...
    assert fake.requests[1].body["messages"][-1]["content"][0]["type"] == "tool_result"

Script items are served in order, one per HTTP request: ``bytes`` is a 200
``text/event-stream`` body, a ``dict`` a 200 JSON body, an ``httpx2.Response``
is sent as it is, an ``Exception`` is raised from the transport (a connection
failure, a timeout), and a callable receives the request and returns a response.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx2
from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient

__all__ = [
    "FakeAnthropic",
    "RecordedRequest",
    "error_event",
    "error_response",
    "fallback",
    "sse",
    "stream_body",
    "stream_events",
    "text",
    "thinking",
    "tool_use",
]

Json = dict[str, Any]

# -- content blocks, as they appear in the final message; stream_events() derives the events --------


def thinking(summary: str, signature: str = "ZmFrZS1zaWduYXR1cmU=") -> Json:
    return {"type": "thinking", "thinking": summary, "signature": signature}


def text(value: str) -> Json:
    return {"type": "text", "text": value}


def tool_use(id: str, name: str, input: Json, *, raw_json: str | None = None) -> Json:
    """``raw_json`` replaces the streamed input JSON (to simulate cut-off or malformed tool input)."""
    block: Json = {"type": "tool_use", "id": id, "name": name, "input": input}
    if raw_json is not None:
        block["_raw_json"] = raw_json
    return block


def fallback(from_model: str, to_model: str, category: str | None = "bio") -> Json:
    """The ``fallback`` content block of a server-side refusal fallback."""
    return {
        "type": "fallback",
        "from": {"model": from_model},
        "to": {"model": to_model},
        "trigger": {"type": "refusal", "category": category},
    }


# -- wire encoding ---------------------------------------------------------------------------------


def sse(event: str, data: Json) -> bytes:
    """One server-sent-event frame."""
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()


def _chunks(value: str, size: int) -> list[str]:
    return [value[i : i + size] for i in range(0, len(value), size)]


def stream_events(
    blocks: list[Json],
    *,
    stop_reason: str | None = "end_turn",
    stop_details: Json | None = None,
    model: str = "claude-opus-5-5",
    message_id: str = "msg_fake_0001",
    usage: Json | None = None,
    final_usage: Json | None = None,
    chunk: int = 9,
    finish: bool = True,
) -> list[bytes]:
    """The SSE frames of one streamed assistant message, in the documented order.

    ``finish=False`` ends the stream after the last content block (no
    ``message_delta``, no ``message_stop``): what a cleanly closed connection
    looks like.  A block carrying ``"_open": True`` ends the stream inside it.
    """
    start_usage = {
        "input_tokens": 1200,
        "output_tokens": 1,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
    }
    start_usage.update(usage or {})
    message = {
        "id": message_id,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": start_usage,
    }
    frames = [sse("message_start", {"type": "message_start", "message": message})]
    for index, block in enumerate(blocks):
        kind = block["type"]
        deltas: list[Json] = []
        start: Json
        if kind == "thinking":
            start = {"type": "thinking", "thinking": "", "signature": ""}
            deltas = [
                {"type": "thinking_delta", "thinking": part} for part in _chunks(block["thinking"], chunk)
            ]
            deltas.append({"type": "signature_delta", "signature": block["signature"]})
        elif kind == "text":
            start = {"type": "text", "text": ""}
            deltas = [{"type": "text_delta", "text": part} for part in _chunks(block["text"], chunk)]
        elif kind == "tool_use":
            start = {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}
            raw = block.get("_raw_json")
            raw = json.dumps(block["input"]) if raw is None else raw
            # The real API opens every tool_use block with an empty fragment.
            deltas = [
                {"type": "input_json_delta", "partial_json": part} for part in ["", *_chunks(raw, chunk)]
            ]
        else:  # blocks that arrive whole, with no deltas: fallback, redacted_thinking, ...
            start = {key: value for key, value in block.items() if not key.startswith("_")}
        frames.append(
            sse(
                "content_block_start", {"type": "content_block_start", "index": index, "content_block": start}
            )
        )
        if index == 0:
            frames.append(sse("ping", {"type": "ping"}))
        frames += [
            sse("content_block_delta", {"type": "content_block_delta", "index": index, "delta": delta})
            for delta in deltas
        ]
        if block.get("_open"):  # the stream is cut inside this block
            return frames
        frames.append(sse("content_block_stop", {"type": "content_block_stop", "index": index}))
    if not finish:
        return frames
    delta: Json = {"stop_reason": stop_reason, "stop_sequence": None}
    if stop_details is not None:
        delta["stop_details"] = stop_details
    end_usage = {"output_tokens": 87, **(final_usage or {})}
    frames.append(sse("message_delta", {"type": "message_delta", "delta": delta, "usage": end_usage}))
    frames.append(sse("message_stop", {"type": "message_stop"}))
    return frames


def stream_body(blocks: list[Json], **kwargs: Any) -> bytes:
    return b"".join(stream_events(blocks, **kwargs))


def error_event(error_type: str = "overloaded_error", message: str = "Overloaded") -> bytes:
    """An ``error`` frame inside a running stream (the HTTP status is already 200 by then)."""
    return sse("error", {"type": "error", "error": {"type": error_type, "message": message}})


def error_response(
    status: int,
    error_type: str,
    message: str = "fake error",
    *,
    headers: dict[str, str] | None = None,
    details: Json | None = None,
) -> httpx2.Response:
    """An API error response in the documented envelope."""
    error: Json = {"type": error_type, "message": message}
    if details is not None:
        error["details"] = details
    body = {"type": "error", "error": error, "request_id": "req_fake_error"}
    return httpx2.Response(status, json=body, headers={"request-id": "req_fake_error", **(headers or {})})


# -- the fake server -------------------------------------------------------------------------------


@dataclass
class RecordedRequest:
    method: str
    path: str
    query: str
    headers: dict[str, str]
    body: Json  # {} when the request had no body


Scripted = bytes | Json | httpx2.Response | Exception | Callable[[httpx2.Request], httpx2.Response]


class FakeAnthropic:
    """Serves scripted responses in order and records every request it receives.

    A script that has run out answers with a 500, so a test that makes more
    requests than it planned fails visibly.
    """

    def __init__(self, *script: Scripted) -> None:
        self.script: list[Scripted] = list(script)
        self.requests: list[RecordedRequest] = []
        self.clients: list[AsyncAnthropic] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content) if request.content else {}
        self.requests.append(
            RecordedRequest(
                method=request.method,
                path=request.url.path,
                query=request.url.query.decode(),
                headers=dict(request.headers),
                body=body,
            )
        )
        if not self.script:
            return error_response(500, "api_error", "FakeAnthropic: script exhausted")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, httpx2.Response):
            return item
        request_id = f"req_fake_{len(self.requests):04d}"
        if isinstance(item, bytes):
            return httpx2.Response(
                200, headers={"content-type": "text/event-stream", "request-id": request_id}, content=item
            )
        if callable(item):
            return item(request)
        return httpx2.Response(200, json=item, headers={"request-id": request_id})

    def http_client(self) -> httpx2.AsyncClient:
        # The SDK's own httpx2.AsyncClient subclass (its timeouts and limits), with the transport swapped.
        return DefaultAsyncHttpxClient(transport=httpx2.MockTransport(self.handler))

    def client(self, **kwargs: Any) -> AsyncAnthropic:
        """A real ``AsyncAnthropic`` wired to this fake.

        The key is a literal and the base URL points at a closed local port,
        so neither comes from the environment; ``max_retries`` is 0 unless
        given, which keeps tests deterministic.
        """
        kwargs.setdefault("max_retries", 0)
        kwargs.setdefault("api_key", "test-key")
        client = AsyncAnthropic(base_url="http://127.0.0.1:9", http_client=self.http_client(), **kwargs)
        self.clients.append(client)
        return client

    async def close(self) -> None:
        """Close every client this fake handed out."""
        for client in self.clients:
            await client.close()
        self.clients.clear()
