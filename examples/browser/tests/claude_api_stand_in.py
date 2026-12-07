"""A STAND-IN for the Claude API (the Messages API at https://api.anthropic.com), for the browser tests.

THE REAL API IS NOT CALLED by these tests, and has not been called by anyone for this page: every request
the page makes to https://api.anthropic.com/** is answered by a Playwright route in the browser context
(:meth:`MessagesApiStandIn.install`), before it leaves the browser.  The answers are written from the
Claude API documentation (the claude-api skill's ``typescript/claude-api/streaming.md`` "Raw SSE Format",
``shared/error-codes.md`` for the error bodies and the status of each error type), not from a recording of
the real service:

* a streamed message is ``text/event-stream``: ``message_start``, a ``ping``, a thinking block with empty
  text (adaptive thinking with the default display, "omitted"), the text block in ``text_delta`` pieces,
  ``message_delta`` with ``stop_reason`` and usage, ``message_stop``;
* an error is the status with ``{"type": "error", "error": {"type": ..., "message": ...}, "request_id": ...}``
  (401 ``authentication_error``, 403 ``permission_error``, 404 ``not_found_error``, 429
  ``rate_limit_error``, 500 ``api_error``, 529 ``overloaded_error``, 400 ``invalid_request_error``);
* CORS headers, as the API sends them to a browser that asks with
  ``anthropic-dangerous-direct-browser-access: true`` (assumed; a browser drops a response without them);
  a test's extra headers (``retry-after``, ``retry-after-ms``) are exposed to the page as well, which the real
  API may or may not do;
* a redirect (:func:`redirect_to`), which the real API does not send: for the test that the page follows none.

A Playwright route delivers a body in one piece; for replies that arrive over time see
``stubs/claude_api_streaming.js``.

The replies themselves come from the same script as the account way's stand-in
(``stubs/claude_demo.js``, loaded into a separate helper page), so both ways are tested with the same
conversation.  Every request is recorded (:attr:`MessagesApiStandIn.requests`) for the tests to inspect.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from playwright.sync_api import Browser, BrowserContext, Page, Route

API = "https://api.anthropic.com"
STUBS = Path(__file__).resolve().parent / "stubs"

ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    402: "billing_error",
    403: "permission_error",
    404: "not_found_error",
    413: "request_too_large",
    429: "rate_limit_error",
    500: "api_error",
    529: "overloaded_error",
}


def sse(event: str, data: dict[str, Any]) -> str:
    """One server-sent event, as the API writes it."""
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def message_stream(
    text: str,
    *,
    model: str,
    stop_reason: str = "end_turn",
    piece: int = 40,
    before: tuple[str, str, str] | None = None,
) -> str:
    """A whole streamed message whose text is ``text``.

    ``before``: ``(partial text, from model, to model)`` - a server-side fallback in the middle of the
    stream: the requested model's partial text, then a ``fallback`` block (shape from the SDK's types,
    ``BetaFallbackBlock``), then ``text`` from the model that took over.
    """
    usage = {
        "input_tokens": 12,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "output_tokens": 1,
    }
    start = {
        "id": "msg_standin_" + secrets.token_hex(8),
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": usage,
    }
    parts = [
        sse("message_start", {"type": "message_start", "message": start}),
        sse("ping", {"type": "ping"}),
        sse(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": "", "signature": ""},
            },
        ),
        sse(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": "standin"},
            },
        ),
        sse("content_block_stop", {"type": "content_block_stop", "index": 0}),
    ]
    index = 1

    def text_block(content: str) -> None:
        nonlocal index
        start = {"type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}}
        parts.append(sse("content_block_start", start))
        for at in range(0, len(content), piece):
            delta = {"type": "text_delta", "text": content[at : at + piece]}
            parts.append(
                sse("content_block_delta", {"type": "content_block_delta", "index": index, "delta": delta})
            )
        parts.append(sse("content_block_stop", {"type": "content_block_stop", "index": index}))
        index += 1

    if before is not None:
        partial, from_model, to_model = before
        text_block(partial)
        block = {
            "type": "fallback",
            "from": {"model": from_model},
            "to": {"model": to_model},
            "trigger": {"type": "refusal", "category": None},
        }
        parts.append(
            sse(
                "content_block_start", {"type": "content_block_start", "index": index, "content_block": block}
            )
        )
        parts.append(sse("content_block_stop", {"type": "content_block_stop", "index": index}))
        index += 1
    text_block(text)
    parts += [
        sse(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                "usage": {"output_tokens": max(1, len(text) // 4)},
            },
        ),
        sse("message_stop", {"type": "message_stop"}),
    ]
    return "".join(parts)


def error_body(status: int, message: str, *, error_code: str | None = None) -> str:
    error: dict[str, Any] = {"type": ERROR_TYPES.get(status, "api_error"), "message": message}
    if error_code:
        error["details"] = {"error_code": error_code}
    return json.dumps({"type": "error", "error": error, "request_id": "req_standin_" + secrets.token_hex(6)})


@dataclass
class Seen:
    """One request the page made to the API, as it arrived."""

    method: str
    url: str
    headers: dict[str, str]
    body: Any

    def user_text(self) -> list[str]:
        """The text of each message, its blocks joined - what the account way would send as the turns."""
        out = []
        for message in self.body["messages"]:
            content = message["content"]
            out.append(content if isinstance(content, str) else "".join(block["text"] for block in content))
        return out


#: A reply: (status, body, content type) or (status, body, content type, extra headers) - extra headers (such as
#: retry-after, or location for a redirect) are also exposed to the page through CORS, since whether the real API
#: exposes them to a browser is not known; None holds the request unanswered; "network" fails it as a lost
#: connection would.
Reply = tuple[int, str, str] | tuple[int, str, str, dict[str, str]] | str | None


@dataclass
class MessagesApiStandIn:
    """Plays https://api.anthropic.com/v1/messages in a browser context.

    :param browser: for the helper page that runs ``stubs/claude_demo.js``'s replies.
    :param answer: optional ``answer(seen, value_json) -> Reply`` that overrides the normal answer
        (an error, a different text, a held request); ``value_json`` is the demo script's reply.
    """

    browser: Browser
    answer: Callable[[Seen, str], Reply] | None = None
    requests: list[Seen] = field(default_factory=list)
    preflights: list[str] = field(default_factory=list)
    held: list[Route] = field(default_factory=list)
    _helper: Page | None = None

    def install(self, context: BrowserContext) -> None:
        context.route(API + "/**", self._handle)

    def decide(self, turns: list[dict[str, str]]) -> str:
        """The demo script's reply to these turns, as JSON text."""
        if self._helper is None:
            self._helper = self.browser.new_page()
            self._helper.evaluate("window.__claudeStubDecideOnly = true")
            self._helper.add_script_tag(path=str(STUBS / "claude_demo.js"))
        return str(
            self._helper.evaluate("(turns) => JSON.stringify(window.__claudeDemoDecide(turns))", turns)
        )

    def close(self) -> None:
        if self._helper is not None:
            self._helper.close()

    def _cors(self, route: Route) -> dict[str, str]:
        origin = route.request.headers.get("origin", "*")
        return {"access-control-allow-origin": origin, "access-control-expose-headers": "request-id"}

    def _handle(self, route: Route) -> None:
        request = route.request
        if request.method == "OPTIONS":
            self.preflights.append(request.url)
            asked = request.headers.get("access-control-request-headers", "")
            route.fulfill(
                status=204,
                headers={
                    **self._cors(route),
                    "access-control-allow-methods": "POST, OPTIONS",
                    "access-control-allow-headers": asked or "*",
                    "access-control-max-age": "600",
                },
            )
            return
        try:
            body = request.post_data_json
        except Exception:
            body = request.post_data
        seen = Seen(request.method, request.url, dict(request.all_headers()), body)
        self.requests.append(seen)
        if request.method != "POST" or not request.url.startswith(API + "/v1/messages"):
            route.fulfill(
                status=404,
                content_type="application/json",
                headers=self._cors(route),
                body=error_body(404, "Not found"),
            )
            return
        turns = [
            {"role": m["role"], "content": t} for m, t in zip(body["messages"], seen.user_text(), strict=True)
        ]
        value = self.decide(turns)
        reply = (
            self.answer(seen, value)
            if self.answer
            else (200, message_stream(value, model=body["model"]), "text/event-stream")
        )
        if reply is None:
            self.held.append(route)
            return
        if reply == "network":
            route.abort("internetdisconnected")
            return
        assert not isinstance(reply, str)
        status, text, kind, *more = reply
        extra = dict(more[0]) if more else {}
        headers = {**self._cors(route), "request-id": "req_standin_" + secrets.token_hex(6), **extra}
        if extra:
            headers["access-control-expose-headers"] += ", " + ", ".join(extra)
        if kind == "text/event-stream":
            headers["cache-control"] = "no-cache"
        route.fulfill(status=status, content_type=kind, headers=headers, body=text)


def stream_of(text: str, model: str = "claude-opus-5-5", **kwargs: Any) -> Reply:
    return (200, message_stream(text, model=model, **kwargs), "text/event-stream")


def error_of(
    status: int, message: str = "stand-in error", *, headers: dict[str, str] | None = None, **kwargs: Any
) -> Reply:
    body = error_body(status, message, **kwargs)
    return (status, body, "application/json", headers) if headers else (status, body, "application/json")


def redirect_to(location: str, status: int = 307) -> Reply:
    """A redirect, which the Messages API does not send: the page must not follow it."""
    return (status, "", "text/plain", {"location": location})
