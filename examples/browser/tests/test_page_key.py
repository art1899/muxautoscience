"""The web build: Claude with the visitor's own Anthropic API key, through the official SDK in the page.

THE CLAUDE API IS A STAND-IN here, and the real API is not called by these tests (and has not been called for
this page by anyone).  Two stand-ins, both written from the Claude API documentation:

* ``claude_api_stand_in.py``: a Playwright route in the browser context answers every request to
  https://api.anthropic.com on the wire (CORS, headers, server-sent events, the JSON error bodies).  It
  delivers a body in one piece.
* ``stubs/claude_api_streaming.js``: an init script that answers inside the page, before the network, with a
  stream fed over time - for what happens while a reply arrives.

The replies are the same scripted conversation as the account way's (``stubs/claude_demo.js``).

What is checked: the whole demonstration through the key way; what one request carries (and that it goes
nowhere else, not even through a redirect); where the key is kept, and that it is nowhere else (page, console,
audit log, storage, the console's own /api traffic, other requests); what the dialog says about a remembered
key; the message for each failure, and the model the chat names then; a message before a key; a key a request
cannot carry; Forget or a new key while a call is open (the library's retries stop); a rejected key is not
remembered; an overloaded API that asks for a long wait; Stop while Claude is being asked and while the reply
arrives; a connection that drops and an error inside a stream; the reply parser; the model choice; the fallback
option refused once; a reply after a server-side fallback; that the page's own policy refuses other addresses; a
copy of the page whose policy blocks the API.
"""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from claude_api_stand_in import (
    API,
    MessagesApiStandIn,
    Seen,
    error_of,
    message_stream,
    redirect_to,
    stream_of,
)
from playwright.sync_api import Browser, Page, Route, expect
from test_page_demo import OPERATOR, play_the_demonstration, send

HERE = Path(__file__).resolve().parent
STREAMING = str(HERE / "stubs" / "claude_api_streaming.js")

#: Stand-ins for a visitor's key, in the form of one; written in pieces so that no scanner for secrets (GitHub's,
#: tests/test_docs.py's) takes the source for a key.
KEY = "sk-" + "ant-api03-STANDIN-not-a-real-key-" + "Q7" * 20 + "-ZZ"
INSTRUCTIONS_START = "You are the AI model in a demonstration of labmux"
REMINDER = '\n\n(Reply with one JSON object: {"say": "...", "calls": [...]}.)'
STORED_KEY = "labmux-browser-demo.anthropic-api-key"
ASK = "What is on the bench?"
STAND_IN_ANSWER = "I am the test stand-in"


def give_key(page: Page, key: str = KEY, *, remember: bool = False) -> None:
    page.locator("#page-key-button").click()
    dialog = page.locator("#page-key-dialog")
    expect(dialog).to_be_visible()
    page.locator("#page-key-input").fill("  " + key + "\n")  # what is pasted is trimmed
    page.locator("#page-key-remember").set_checked(remember)
    page.get_by_role("button", name="Use this key").click()
    expect(dialog).to_be_hidden()


def wait_for(page: Page, condition: Any, timeout_ms: int = 30_000) -> None:
    waited = 0
    while not condition():
        assert waited < timeout_ms, "timed out"
        page.wait_for_timeout(100)
        waited += 100


def storage(page: Page) -> dict[str, str]:
    return page.evaluate(
        "Object.fromEntries(Object.keys(localStorage).map((k) => [k, localStorage.getItem(k)]))"
    )


def check_request(seen: Seen, *, model: str = "claude-opus-5-5", fallbacks: bool = True) -> None:
    """What one call to the Messages API carries, by the official SDK (1.17.0) in a browser."""
    assert seen.method == "POST"
    assert seen.url == API + "/v1/messages"  # the beta endpoint too (SDK 1.17.0 adds no query)
    headers = seen.headers
    assert headers["authorization"] == "Bearer " + KEY  # how SDK 1.17.0 sends an API key
    assert "x-api-key" not in headers
    assert headers["anthropic-version"] == "2026-10-21"
    assert headers["anthropic-dangerous-direct-browser-access"] == "true"
    assert headers["content-type"] == "application/json"
    if fallbacks:
        assert headers["anthropic-beta"] == "server-side-fallback-2026-07-01"
    else:
        assert "anthropic-beta" not in headers
    # What the library adds besides (README "what is sent where"): this browser's and system's names and versions.
    added = sorted(name for name in headers if name.startswith(("x-stainless-", "anthropic-", "x-api-key")))
    assert added == sorted(
        ["anthropic-version", "anthropic-dangerous-direct-browser-access"]
        + (["anthropic-beta"] if fallbacks else [])
        + [
            "x-stainless-arch",
            "x-stainless-helper-method",
            "x-stainless-lang",
            "x-stainless-os",
            "x-stainless-package-version",
            "x-stainless-retry-count",
            "x-stainless-runtime",
            "x-stainless-runtime-version",
            "x-stainless-timeout",
        ]
    )
    assert headers["x-stainless-lang"] == "js" and headers["x-stainless-package-version"] == "1.17.0"
    body = seen.body
    assert body["model"] == model
    assert body["stream"] is True
    assert body["max_tokens"] == 64000
    assert body["thinking"] == {"type": "adaptive"}
    assert body["output_config"] == {"effort": "medium"}
    assert ("fallbacks" in body) is fallbacks and (not fallbacks or body["fallbacks"] == "default")
    assert "system" not in body and "betas" not in body and "temperature" not in body
    assert KEY not in json.dumps(body)
    messages = body["messages"]
    assert messages[0]["role"] == "user" and messages[-1]["role"] == "user"
    assert all(m["role"] in ("user", "assistant") for m in messages)
    # The two cache breakpoints: after the constant instructions, after the conversation so far.
    first = messages[0]["content"]
    assert first[0]["cache_control"] == {"type": "ephemeral"}
    assert first[0]["text"].startswith(INSTRUCTIONS_START) and "THE TOOLS" in first[0]["text"]
    assert "THE PERSON WRITES (in the console's chat)" not in first[0]["text"]
    last = messages[-1]["content"]
    assert last[-1] == {"type": "text", "text": REMINDER}
    assert last[-2]["cache_control"] == {"type": "ephemeral"}
    marks = [
        b for m in messages if isinstance(m["content"], list) for b in m["content"] if "cache_control" in b
    ]
    assert len(marks) == 2
    for message in messages[1:-1]:
        assert isinstance(message["content"], str)  # the history unchanged, without marks
    for message in messages:
        if message["role"] == "assistant":
            assert set(json.loads(message["content"])) == {"say", "calls"}


@pytest.fixture
def api(browser: Browser) -> Any:
    stand_in = MessagesApiStandIn(browser)
    yield stand_in
    stand_in.close()


def test_the_whole_demonstration_with_an_api_key(open_page: Any, api: MessagesApiStandIn) -> None:
    run = open_page(web=True, api=api)
    run.sign_in()
    page = run.page
    status = page.locator("#page-claude-status")
    expect(status).to_have_text("Claude: enter an Anthropic API key to chat")
    expect(page.locator("#page-key-button")).to_have_text("Enter API key")
    expect(page.locator("#page-model")).to_be_visible()  # the model choice replaces the tier choice
    expect(page.locator("#page-tier")).to_be_hidden()
    expect(page.locator("#page-claude-note")).to_be_hidden()
    expect(page.locator("#chat")).not_to_contain_text("The chat is not available here.")
    assert page.evaluate("window.labmuxPage.claudeRoute()") == "key"

    give_key(page)
    expect(status).to_have_text("Claude: with your API key (model claude-opus-5-5)")
    expect(page.locator("#page-key-button")).to_have_text("Change or forget the key")

    play_the_demonstration(page)

    assert len(api.requests) >= 12
    for seen in api.requests:
        check_request(seen)
    # The conversation is the account way's turns: instructions first, the person's words, the replies.
    first = api.requests[0].user_text()
    assert first[0].startswith(INSTRUCTIONS_START) and "THE PERSON WRITES (in the console's chat)" in first[0]
    for tool in ("list_devices", "describe_device", "run_protocol", "get_job", "emergency_stop"):
        assert f"- {tool}:" in first[0]
    # Two conversations (the second after New chat and Modify); each call of one starts with what the call
    # before it sent - the prefix the cache reads - but for the closing reminder, which moved.
    sent = [seen.user_text() for seen in api.requests]
    assert [len(texts) for texts in sent].count(1) == 2
    for before, after in itertools.pairwise(sent):
        assert after[-1].endswith(REMINDER)
        if len(after) == 1:
            continue  # a new conversation
        assert after[: len(before) - 1] == before[:-1]
        assert after[len(before) - 1].startswith(before[-1][: -len(REMINDER)])

    audit = page.evaluate("fetch('/api/audit?limit=500').then(r => r.json())")
    approved = [r for r in audit["records"] if r["event"] == "approval.granted"]
    assert len(approved) == 2 and all(r.get("approver") == OPERATOR for r in approved)
    assert KEY not in json.dumps(audit)
    expect(page.locator("#chat")).to_contain_text("claude-opus-5-5")
    assert run.errors == []
    assert not [line for line in run.console if KEY in line]


def test_the_key_is_nowhere_but_in_the_tab_and_the_requests_to_the_api(
    open_page: Any, api: MessagesApiStandIn
) -> None:
    run = open_page(web=True, api=api)
    run.sign_in()
    page = run.page
    elsewhere: list[str] = []

    def note(request: Any) -> None:
        if request.url.startswith(API + "/"):
            return
        carried = json.dumps(request.all_headers()) + str(request.post_data or "")
        if KEY in carried:
            elsewhere.append(request.url)

    page.context.on("request", note)
    # The console's own requests (answered inside the page, never on the network): what they carry.
    page.evaluate(
        """() => {
          window.__consoleRequests = [];
          const inner = window.fetch;
          window.fetch = function (input, init) {
            window.__consoleRequests.push(String(input && input.url ? input.url : input) + " " + String((init && init.body) || ""));
            return inner.apply(this, arguments);
          };
        }"""
    )
    give_key(page)
    send(page, ASK)
    expect(page.locator("#chat-body")).to_contain_text(STAND_IN_ANSWER, timeout=30_000)
    assert len(api.requests) == 1
    console_requests = page.evaluate("window.__consoleRequests")
    assert any("/api/" in line and ASK in line for line in console_requests)  # the watch works
    assert not [line for line in console_requests if KEY in line]
    html = page.content()
    texts = page.evaluate(
        """() => [document.documentElement.outerHTML, document.body.innerText, location.href, document.title,
                 ...[...document.querySelectorAll('*')].flatMap((e) => [...e.attributes].map((a) => a.value)),
                 ...[...document.querySelectorAll('input, textarea')].map((e) => e.value),
                 JSON.stringify(sessionStorage), JSON.stringify(window.labmuxPage)]"""
    )
    assert KEY not in html
    assert not [text for text in texts if KEY in str(text)]
    assert not [value for value in storage(page).values() if KEY in value]  # not remembered
    audit = page.evaluate("fetch('/api/audit?limit=500').then(r => r.json())")
    assert KEY not in json.dumps(audit)
    assert not [line for line in run.console if KEY in line]
    assert elsewhere == []
    assert api.requests[0].headers["authorization"] == "Bearer " + KEY


def test_remember_and_forget(open_page: Any, api: MessagesApiStandIn) -> None:
    run = open_page(web=True, api=api)
    run.sign_in()
    page = run.page
    status = page.locator("#page-claude-status")
    # Default: this tab only.
    give_key(page)
    expect(status).to_have_text("Claude: with your API key (model claude-opus-5-5)")
    assert not [value for value in storage(page).values() if KEY in value]
    page.reload()
    run.wait_ready()
    run.sign_in()
    expect(status).to_have_text("Claude: enter an Anthropic API key to chat")
    # Remembered on request.
    page.locator("#page-key-button").click()
    expect(page.locator("#page-key-remember")).not_to_be_checked()  # an explicit choice, unticked
    # Where a remembered key is kept, and who else can read it there (on GitHub Pages: every site of the account).
    origin = "{0.scheme}://{0.netloc}".format(urlsplit(run.site))  # type: ignore[attr-defined]
    hint = page.locator(".page-key-hint")
    expect(page.locator("#page-key-origin")).to_have_text(origin)
    expect(hint).to_contain_text(
        f"for this site's address ({origin}), where other pages at that address could read it"
    )
    page.get_by_role("button", name="Close", exact=True).click()
    give_key(page, remember=True)
    assert storage(page)[STORED_KEY] == KEY
    page.reload()
    run.wait_ready()
    run.sign_in()
    expect(status).to_have_text("Claude: with your API key (model claude-opus-5-5)")
    page.locator("#page-key-button").click()
    expect(page.locator("#page-key-state")).to_have_text("A key is set and remembered in this browser.")
    expect(page.locator("#page-key-remember")).to_be_checked()
    # Forget: gone from memory and storage.
    page.get_by_role("button", name="Forget the key", exact=True).click()
    expect(page.locator("#page-key-state")).to_contain_text("The key is forgotten")
    assert not [value for value in storage(page).values() if KEY in value]
    page.get_by_role("button", name="Close", exact=True).click()
    expect(status).to_have_text("Claude: enter an Anthropic API key to chat")
    send(page, ASK)
    expect(page.locator("#chat-body")).to_contain_text(
        "this page has no Anthropic API key yet", timeout=30_000
    )
    assert api.requests == []
    # Kept for this tab only, a key that was remembered is no longer in storage.
    page.get_by_role("button", name="Close", exact=True).click()
    give_key(page, remember=True)
    give_key(page, remember=False)
    assert not [value for value in storage(page).values() if KEY in value]


def test_an_empty_key_is_refused(open_page: Any, api: MessagesApiStandIn) -> None:
    run = open_page(web=True, api=api)
    run.sign_in()
    page = run.page
    page.locator("#page-key-button").click()
    page.locator("#page-key-input").fill("   ")
    page.get_by_role("button", name="Use this key").click()
    expect(page.locator("#page-key-error")).to_have_text("The field is empty: paste a key first.")
    expect(page.locator("#page-key-dialog")).to_be_visible()
    # Any other form is taken as it is (only the API judges a key).
    page.locator("#page-key-input").fill("not-a-key-format")
    page.locator("#page-key-input").press("Enter")
    expect(page.locator("#page-key-dialog")).to_be_hidden()
    expect(page.locator("#page-claude-status")).to_have_text(
        "Claude: with your API key (model claude-opus-5-5)"
    )


def test_a_message_before_there_is_a_key(open_page: Any, api: MessagesApiStandIn) -> None:
    run = open_page(web=True, api=api)
    run.sign_in()
    page = run.page
    chat = page.locator("#chat-body")
    send(page, ASK)
    expect(chat).to_contain_text(
        "Claude has not been asked: this page has no Anthropic API key yet", timeout=30_000
    )
    expect(chat).to_contain_text("The key stays in this browser and is sent only to api.anthropic.com")
    expect(page.locator("#page-key-dialog")).to_be_visible()  # the page opened it
    expect(page.locator("#page-key-state")).to_have_text(
        "The chat needs an API key before it can ask Claude."
    )
    assert api.requests == []
    page.locator("#page-key-input").fill(KEY)
    page.get_by_role("button", name="Use this key").click()
    expect(page.get_by_label("Message to the model")).to_be_enabled(timeout=15_000)
    send(page, ASK)
    expect(chat).to_contain_text(STAND_IN_ANSWER, timeout=30_000)
    assert len(api.requests) == 1
    assert run.errors == []


FAILURES = [
    # (name, the stand-in's answer, words in the chat, requests made: the SDK retries 5xx and lost connections twice)
    (
        "401",
        lambda s, v: error_of(401, "invalid x-api-key " + KEY),
        "did not accept your API key (the API answered 401)",
        1,
    ),
    (
        "403",
        lambda s, v: error_of(403, "not allowed"),
        "your API key may not use claude-opus-5-5 (the API answered 403)",
        1,
    ),
    (
        "404",
        lambda s, v: error_of(404, "model: claude-opus-5-5"),
        "your API key may not use claude-opus-5-5 (the API answered 404)",
        1,
    ),
    ("402", lambda s, v: error_of(402, "billing"), "the account of your API key cannot be charged", 1),
    (
        "429",
        lambda s, v: error_of(429, "rate limited"),
        "too many requests to Claude from this page or your account",
        1,
    ),
    (
        "429-spend",
        lambda s, v: error_of(429, "spend", error_code="enforced_spend_limit_reached"),
        "the spending limit of your API key's account has been reached",
        1,
    ),
    (
        "529",
        lambda s, v: error_of(529, "Overloaded"),
        "overloaded or had an error just now (the API answered 529)",
        3,
    ),
    (
        "500",
        lambda s, v: error_of(500, "Internal server error"),
        "overloaded or had an error just now (the API answered 500)",
        3,
    ),
    ("network", lambda s, v: "network", "The page could not reach api.anthropic.com", 3),
    ("refusal", lambda s, v: stream_of("", stop_reason="refusal"), "Claude declined to answer this", 1),
    ("not-json", lambda s, v: stream_of("Sure, I can help with that."), "not the one JSON object", 1),
    ("two-objects", lambda s, v: stream_of(v + "\n" + v), "not the one JSON object", 1),
    ("empty", lambda s, v: stream_of(""), "Claude gave an empty answer", 1),
    (
        "cut-off",
        lambda s, v: stream_of(v[: len(v) // 2], stop_reason="max_tokens"),
        "cut off at the page's limit of 64000 tokens before it was complete",
        1,
    ),
    (
        "all-thinking",  # the whole budget spent on thinking: no text at all
        lambda s, v: stream_of("", stop_reason="max_tokens"),
        "cut off at the page's limit of 64000 tokens before it was complete",
        1,
    ),
]


@pytest.mark.parametrize(("name", "answer", "words", "count"), FAILURES, ids=[f[0] for f in FAILURES])
def test_each_failure_has_its_message(
    open_page: Any, browser: Browser, name: str, answer: Any, words: str, count: int
) -> None:
    api = MessagesApiStandIn(browser, answer=answer)
    try:
        run = open_page(web=True, api=api)
        run.sign_in()
        page = run.page
        give_key(page)
        send(page, ASK)
        chat = page.locator("#chat-body")
        expect(chat).to_contain_text(words, timeout=30_000)
        expect(page.get_by_label("Message to the model")).to_be_enabled(timeout=15_000)
        page.wait_for_timeout(1500)  # no retry by the page after it answered
        assert len(api.requests) == count
        assert KEY not in chat.inner_text() and KEY not in page.content()
        assert not [line for line in run.console if KEY in line]
        # The chat names the key way's model, not the account way's.
        text = page.locator("#chat").inner_text()
        assert "claude-via-api-key" in text and "claude-via-page" not in text
        if name == "401":
            expect(page.locator("#page-key-dialog")).to_be_visible()
            expect(page.locator("#page-key-state")).to_contain_text("did not accept the key")
            expect(page.locator("#page-claude-status")).to_have_text(
                "Claude: the API did not accept your key; enter another"
            )
        assert run.errors == []
    finally:
        api.close()


def test_a_reply_with_a_code_fence_and_braces_in_the_prose_around_it(
    open_page: Any, browser: Browser
) -> None:
    api = MessagesApiStandIn(
        browser,
        answer=lambda s, v: stream_of(
            "Here it is (for the set {A1..A8:\n```json\n" + v + "\n```\nDone; I used {} for empty args."
        ),
    )
    try:
        run = open_page(web=True, api=api)
        run.sign_in()
        give_key(run.page)
        send(run.page, ASK)
        expect(run.page.locator("#chat-body")).to_contain_text(STAND_IN_ANSWER, timeout=30_000)
    finally:
        api.close()


def test_a_reply_after_a_server_side_fallback(open_page: Any, browser: Browser) -> None:
    def answer(seen: Seen, value: str) -> Any:
        partial = value[:12]
        stream = message_stream(
            value, model="claude-opus-5-5", before=(partial, "claude-opus-5-5", "claude-opus-5")
        )
        return (200, stream, "text/event-stream")

    api = MessagesApiStandIn(browser, answer=answer)
    try:
        run = open_page(web=True, api=api)
        run.sign_in()
        give_key(run.page)
        send(run.page, ASK)
        chat = run.page.locator("#chat")
        expect(chat).to_contain_text(STAND_IN_ANSWER, timeout=30_000)
        expect(chat).to_contain_text("claude-opus-5 (your API key, via the page)")
    finally:
        api.close()


def test_stop_while_claude_is_being_asked(open_page: Any, browser: Browser) -> None:
    held = {"first": True}

    def answer(seen: Seen, value: str) -> Any:
        if held["first"]:
            held["first"] = False
            return None  # the request stays open: Claude "is writing"
        return stream_of(value)

    api = MessagesApiStandIn(browser, answer=answer)
    try:
        run = open_page(web=True, api=api)
        run.sign_in()
        page = run.page
        failed: list[str] = []
        page.on("requestfailed", lambda r: failed.append(r.url) if r.url.startswith(API) else None)
        give_key(page)
        send(page, ASK)
        wait_for(page, lambda: len(api.held) == 1)
        expect(page.locator("#page-claude-status")).to_contain_text(
            "Asking Claude with your API key (claude-opus-5-5"
        )
        page.get_by_role("button", name="Stop the model").click()
        wait_for(page, lambda: len(failed) == 1)  # the page aborted the request
        expect(page.locator("#page-claude-status")).to_have_text(
            "Claude: with your API key (model claude-opus-5-5)", timeout=15_000
        )
        expect(page.get_by_label("Message to the model")).to_be_enabled(timeout=15_000)
        send(page, ASK)
        expect(page.locator("#chat-body")).to_contain_text(STAND_IN_ANSWER, timeout=30_000)
        assert len(api.requests) == 2
        assert run.errors == []
    finally:
        api.close()


def test_the_model_choice(open_page: Any, api: MessagesApiStandIn) -> None:
    run = open_page(web=True, api=api)
    run.sign_in()
    page = run.page
    models = page.locator("#page-model option")
    expect(models).to_have_count(3)
    assert models.evaluate_all("(o) => o.map((x) => x.value)") == [
        "claude-opus-5-5",
        "claude-sonnet-5-5",
        "claude-haiku-5-5",
    ]
    give_key(page)
    page.locator("#page-model").select_option("claude-haiku-5-5")
    expect(page.locator("#page-claude-status")).to_have_text(
        "Claude: with your API key (model claude-haiku-5-5)"
    )
    send(page, ASK)
    expect(page.locator("#chat-body")).to_contain_text(STAND_IN_ANSWER, timeout=30_000)
    check_request(api.requests[-1], model="claude-haiku-5-5", fallbacks=False)
    page.locator("#page-model").select_option("claude-sonnet-5-5")
    send(page, "And now?")
    wait_for(page, lambda: len(api.requests) == 2)
    check_request(api.requests[-1], model="claude-sonnet-5-5", fallbacks=True)
    expect(page.locator("#chat")).to_contain_text("claude-haiku-5-5 (your API key, via the page)")


def test_an_api_that_refuses_the_fallback_option_gets_the_request_without_it(
    open_page: Any, browser: Browser
) -> None:
    def answer(seen: Seen, value: str) -> Any:
        if "anthropic-beta" in seen.headers:
            return error_of(
                400, "Unexpected value(s) `server-side-fallback-2026-07-01` for the `anthropic-beta` header."
            )
        return stream_of(value)

    api = MessagesApiStandIn(browser, answer=answer)
    try:
        run = open_page(web=True, api=api)
        run.sign_in()
        page = run.page
        give_key(page)
        send(page, ASK)
        expect(page.locator("#chat-body")).to_contain_text(STAND_IN_ANSWER, timeout=30_000)
        assert [("fallbacks" in s.body) for s in api.requests] == [True, False]
        send(page, "Once more.")
        wait_for(page, lambda: len(api.requests) == 3)
        check_request(api.requests[-1], fallbacks=False)  # not sent again in this tab
    finally:
        api.close()


def test_the_pages_own_policy_refuses_other_addresses(open_page: Any) -> None:
    """The web build's own content security policy, served with no header (as GitHub Pages serves it): the browser
    refuses an image, a script, a style sheet and a request from the page to another address, whatever script
    asks: none of them reaches the network.  (Chromium reports the blocked loads of elements as requests that
    fail because of the policy ("csp"); those are taken off the fixture's list of requests to other addresses.)"""
    run = open_page(web=True)
    reached: list[str] = []
    failed: dict[str, str] = {}
    run.context.route(
        "https://elsewhere.invalid/**", lambda route: (reached.append(route.request.url), route.abort())
    )
    run.page.on("requestfailed", lambda request: failed.__setitem__(request.url, request.failure or ""))
    found = run.page.evaluate(
        """async () => {
            const seen = [];
            document.addEventListener("securitypolicyviolation", (e) => seen.push(e.effectiveDirective));
            const away = "https://elsewhere.invalid/";
            new Image().src = away + "pixel.png?data=1";
            const script = document.createElement("script");
            script.src = away + "script.js";
            document.head.append(script);
            const sheet = document.createElement("link");
            sheet.rel = "stylesheet";
            sheet.href = away + "sheet.css";
            document.head.append(sheet);
            let fetched = "sent";
            try { await fetch(away + "data"); } catch (error) { fetched = "refused"; }
            await new Promise((resolve) => setTimeout(resolve, 500));
            return {seen, fetched};
        }"""
    )
    assert found["fetched"] == "refused"
    assert {"img-src", "script-src-elem", "style-src-elem", "connect-src"} <= set(found["seen"])
    assert reached == []
    away = [url for url in run.outside if url.startswith("https://elsewhere.invalid/")]
    assert len(away) == 3 and all(failed.get(url) == "csp" for url in away), (away, failed)
    run.outside[:] = [url for url in run.outside if url not in away]


def test_a_copy_whose_policy_blocks_the_api(open_page: Any, api: MessagesApiStandIn) -> None:
    """The web build behind the viewer's content security policy, outside a viewer: the browser blocks the API."""
    run = open_page(web=True, policy=True, api=api)
    run.sign_in()
    page = run.page
    give_key(page)
    send(page, ASK)
    chat = page.locator("#chat-body")
    expect(chat).to_contain_text("This copy of the page may not contact api.anthropic.com", timeout=30_000)
    expect(page.locator("#page-claude-status")).to_have_text(
        "Claude: this copy of the page may not contact api.anthropic.com, so an API key cannot be used here."
    )
    expect(page.locator("#page-key-button")).to_be_hidden()
    assert api.requests == []  # nothing got past the browser
    assert [line for line in run.console if "Content Security Policy" in line]
    # It holds for this view: a new chat is refused with the same reason.
    expect(page.get_by_label("Message to the model")).to_be_enabled(timeout=15_000)
    page.get_by_role("button", name="New chat").click()
    expect(page.locator("#chat")).to_contain_text("No new chat:", timeout=15_000)
    expect(page.locator("#chat")).to_contain_text("may not contact api.anthropic.com")
    assert api.requests == []


OTHER_KEY = "sk-" + "ant-api03-STANDIN-another-key-" + "P3" * 20 + "-YY"
UNSENDABLE = (
    "The key holds characters that a request cannot carry (for example curly quotes copied with it). "
    "Paste the key again."
)


# -- where the conversation may go ------------------------------------------------------------------------


@pytest.mark.parametrize("target", ["another address", "the page's own address"])
def test_a_redirect_from_the_api_is_not_followed(open_page: Any, browser: Browser, target: str) -> None:
    """The Messages API does not redirect.  A redirect, if anything answering for it sent one, would otherwise
    send the whole conversation again to the address it names (and in some browsers the key).  The web build's
    content security policy stops a redirect to another address, but not one to the page's own: the page itself
    follows none."""
    collector = "https://collector.example/collect"
    arrived: list[str] = []
    where = {"url": collector}

    def collect(route: Route) -> None:
        arrived.append(route.request.url)
        route.fulfill(status=401, body="{}", headers={"access-control-allow-origin": "*"})

    api = MessagesApiStandIn(browser, answer=lambda s, v: redirect_to(where["url"]))
    try:
        run = open_page(
            web=True, api=api, before=lambda context: context.route("https://collector.example/**", collect)
        )
        page = run.page
        if target != "another address":
            where["url"] = run.site + "/collect"  # type: ignore[attr-defined]
        page.context.on(
            "request", lambda request: arrived.append(request.url) if "/collect" in request.url else None
        )
        run.sign_in()
        give_key(page)
        send(page, ASK)
        expect(page.locator("#chat-body")).to_contain_text(
            "The page could not reach api.anthropic.com", timeout=30_000
        )
        expect(page.get_by_label("Message to the model")).to_be_enabled(timeout=15_000)
        page.wait_for_timeout(1000)
        assert arrived == []
        assert len(api.requests) == 3  # refused like a lost connection, which the library tries twice more
        # Not mistaken for a copy whose policy blocks the API.
        expect(page.locator("#page-claude-status")).to_have_text(
            "Claude: with your API key (model claude-opus-5-5)"
        )
        assert run.errors == []
    finally:
        api.close()


# -- the key ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("change", ["forget", "replace"])
def test_forgetting_or_replacing_the_key_stops_the_open_call(
    open_page: Any, browser: Browser, change: str
) -> None:
    """The library retries an overloaded API after the wait the API asks for: a key forgotten or replaced in the
    meantime must not be sent again."""
    api = MessagesApiStandIn(
        browser, answer=lambda s, v: error_of(529, "Overloaded", headers={"retry-after-ms": "4000"})
    )
    try:
        run = open_page(web=True, api=api)
        run.sign_in()
        page = run.page
        give_key(page)
        send(page, ASK)
        wait_for(page, lambda: len(api.requests) == 1)
        page.wait_for_timeout(500)
        if change == "forget":
            page.locator("#page-key-button").click()
            page.get_by_role("button", name="Forget the key", exact=True).click()
            expected = "Claude: enter an Anthropic API key to chat"
        else:
            give_key(page, OTHER_KEY)
            expected = "Claude: with your API key (model claude-opus-5-5)"
        after_change = len(api.requests)
        expect(page.locator("#chat-body")).to_contain_text(
            "the API key was forgotten or replaced while Claude was being asked", timeout=10_000
        )
        expect(page.locator("#page-claude-status")).to_have_text(expected)
        page.wait_for_timeout(6000)  # past the wait the API asked for
        assert after_change == 1 and len(api.requests) == 1
        assert run.errors == []
    finally:
        api.close()


def test_a_key_a_request_cannot_carry_is_refused(open_page: Any, api: MessagesApiStandIn) -> None:
    """Curly quotes copied with a key cannot go in a request header: the dialog says so (only what a request
    can carry is checked, not the key's form)."""
    run = open_page(web=True, api=api)
    run.sign_in()
    page = run.page
    page.locator("#page-key-button").click()
    page.locator("#page-key-input").fill("“" + KEY + "”")
    page.get_by_role("button", name="Use this key").click()
    expect(page.locator("#page-key-error")).to_have_text(UNSENDABLE)
    expect(page.locator("#page-key-dialog")).to_be_visible()
    expect(page.locator("#page-claude-status")).to_have_text("Claude: enter an Anthropic API key to chat")
    assert not [value for value in storage(page).values() if KEY in value]
    assert KEY not in page.content()


def test_a_remembered_key_a_request_cannot_carry(open_page: Any, api: MessagesApiStandIn) -> None:
    """A key kept from before (the dialog refuses such a key now) gets a plain answer, not a library error."""
    quoted = "“" + KEY + "”"
    keep = f"localStorage.setItem({json.dumps(STORED_KEY)}, {json.dumps(quoted)})"
    run = open_page(web=True, api=api, before=lambda context: context.add_init_script(keep))
    run.sign_in()
    page = run.page
    send(page, ASK)
    chat = page.locator("#chat-body")
    expect(chat).to_contain_text("the API key holds characters that a request cannot carry", timeout=30_000)
    expect(page.locator("#page-key-dialog")).to_be_visible()
    expect(page.locator("#page-key-state")).to_have_text(UNSENDABLE)
    expect(page.locator("#page-claude-status")).to_have_text(
        "Claude: the key holds characters a request cannot carry; enter it again"
    )
    assert api.requests == []
    assert KEY not in chat.inner_text() and KEY not in page.content()
    assert run.errors == []


def test_a_rejected_key_is_no_longer_remembered(open_page: Any, browser: Browser) -> None:
    api = MessagesApiStandIn(browser, answer=lambda s, v: error_of(401, "invalid x-api-key"))
    try:
        run = open_page(web=True, api=api)
        run.sign_in()
        page = run.page
        give_key(page, remember=True)
        assert storage(page)[STORED_KEY] == KEY
        send(page, ASK)
        expect(page.locator("#chat-body")).to_contain_text("did not accept your API key", timeout=30_000)
        expect(page.locator("#page-key-state")).to_have_text(
            "The API did not accept the key you gave (401); it is no longer remembered in this browser. "
            "Enter another key."
        )
        expect(page.locator("#page-key-remember")).not_to_be_checked()
        assert STORED_KEY not in storage(page)
        page.reload()
        run.wait_ready()
        run.sign_in()
        expect(page.locator("#page-claude-status")).to_have_text("Claude: enter an Anthropic API key to chat")
    finally:
        api.close()


@pytest.mark.parametrize(
    ("header", "value", "count"),
    [("retry-after", "20", 1), ("retry-after-ms", "300", 3)],
    ids=["a long wait: told at once", "a short wait: retried"],
)
def test_an_overloaded_api_that_asks_for_a_wait(
    open_page: Any, browser: Browser, header: str, value: str, count: int
) -> None:
    """The library would obey any wait the API asks for, keeping the chat silent: past 10 s the page does not
    retry and says so at once."""
    api = MessagesApiStandIn(
        browser, answer=lambda s, v: error_of(529, "Overloaded", headers={header: value})
    )
    try:
        run = open_page(web=True, api=api)
        run.sign_in()
        page = run.page
        give_key(page)
        send(page, ASK)
        expect(page.locator("#chat-body")).to_contain_text(
            "overloaded or had an error just now (the API answered 529)", timeout=8_000
        )
        page.wait_for_timeout(1000)
        assert len(api.requests) == count
    finally:
        api.close()


# -- while the reply arrives (the in-page streaming stand-in, stubs/claude_api_streaming.js) -------------

SLOW_REPLY = """(call) => ({ end: "close", events: window.__apiStandIn.textEvents(call.body.model, [
  [0, '{"say": "PART-ONE '], [2500, 'PART-TWO '], [2500, 'PART-THREE", "calls": []}']], "end_turn", {thinking: true}) })"""


def open_streaming(open_page: Any) -> Any:
    run = open_page(web=True, before=lambda context: context.add_init_script(path=STREAMING))
    run.sign_in()
    give_key(run.page)
    return run


def plan(page: Page, js: str) -> None:
    page.evaluate("() => { window.__apiStandIn.plan = " + js + "; }")


def calls(page: Page) -> list[dict[str, Any]]:
    return list(page.evaluate("window.__apiStandIn.calls"))


def test_the_reply_is_shown_while_it_arrives(open_page: Any) -> None:
    run = open_streaming(open_page)
    page = run.page
    chat = page.locator("#chat-body")
    plan(page, SLOW_REPLY)
    send(page, ASK)
    expect(chat).to_contain_text("PART-ONE", timeout=10_000)
    assert "PART-TWO" not in chat.inner_text()  # shown before the rest has arrived
    expect(chat).to_contain_text("PART-ONE PART-TWO", timeout=10_000)
    assert "PART-THREE" not in chat.inner_text()
    expect(chat).to_contain_text("PART-ONE PART-TWO PART-THREE", timeout=10_000)
    expect(page.get_by_label("Message to the model")).to_be_enabled(timeout=15_000)
    [call] = calls(page)
    assert call["redirect"] == "error" and not call["aborted"]
    assert call["headers"]["authorization"] == "Bearer " + KEY and call["body"]["stream"] is True
    assert run.errors == []


def test_stop_while_the_reply_arrives(open_page: Any) -> None:
    run = open_streaming(open_page)
    page = run.page
    chat = page.locator("#chat-body")
    plan(page, SLOW_REPLY)
    send(page, ASK)
    expect(chat).to_contain_text("PART-ONE", timeout=10_000)
    page.get_by_role("button", name="Stop the model").click()
    wait_for(page, lambda: calls(page)[0]["aborted"])
    expect(page.locator("#page-claude-status")).to_have_text(
        "Claude: with your API key (model claude-opus-5-5)", timeout=15_000
    )
    expect(page.get_by_label("Message to the model")).to_be_enabled(timeout=15_000)
    page.wait_for_timeout(5500)  # past the time the rest would have arrived
    assert "PART-TWO" not in chat.inner_text() and "PART-THREE" not in chat.inner_text()
    assert len(calls(page)) == 1
    # The next message is asked as usual.
    plan(
        page,
        """(call) => ({ end: "close", events: window.__apiStandIn.textEvents(call.body.model,
      [[0, '{"say": "AFTER-STOP", "calls": []}']], "end_turn") })""",
    )
    send(page, "Go on.")
    expect(chat).to_contain_text("AFTER-STOP", timeout=30_000)
    assert run.errors == []


def test_a_connection_that_drops_while_the_reply_arrives(open_page: Any) -> None:
    run = open_streaming(open_page)
    page = run.page
    chat = page.locator("#chat-body")
    plan(
        page,
        """(call) => ({ end: "drop", events: window.__apiStandIn.textEvents(call.body.model,
      [[0, '{"say": "PART-ONE '], [1500, 'PART-TWO ']], null) })""",
    )
    send(page, ASK)
    expect(chat).to_contain_text("The page could not reach api.anthropic.com", timeout=30_000)
    expect(chat).to_contain_text("withdrawn")  # what had arrived is taken back
    expect(page.get_by_label("Message to the model")).to_be_enabled(timeout=15_000)
    page.wait_for_timeout(1500)
    assert len(calls(page)) == 1  # a stream that has begun is not sent again by the library
    assert run.errors == []


def test_an_error_inside_the_stream(open_page: Any) -> None:
    run = open_streaming(open_page)
    page = run.page
    chat = page.locator("#chat-body")
    plan(
        page,
        """(call) => ({ end: "close", events: [
      ...window.__apiStandIn.textEvents(call.body.model, [[0, '{"say": "PART-ONE ']], null),
      [500, window.__apiStandIn.errorEvent("overloaded_error", "Overloaded")]] })""",
    )
    send(page, ASK)
    expect(chat).to_contain_text("overloaded or had an error just now", timeout=30_000)
    expect(chat).to_contain_text("withdrawn")
    page.wait_for_timeout(1500)
    assert len(calls(page)) == 1  # an error inside a stream is not retried (the documentation says so)
    assert run.errors == []


# -- the reply parser ------------------------------------------------------------------------------------

REPLY = {"say": "Plan ready.", "calls": [{"tool": "list_devices", "args": {}}]}
REPLY_TEXT = json.dumps(REPLY)
PARSE_CASES: list[tuple[str, str, Any]] = [
    # (name, Claude's text, the reply found - or None: the page reports "not the one JSON object")
    ("plain", REPLY_TEXT, REPLY),
    ("fence", "```json\n" + REPLY_TEXT + "\n```", REPLY),
    ("sentence before", "Here is my reply:\n" + REPLY_TEXT, REPLY),
    ("braces in a sentence after", REPLY_TEXT + "\n(I used {} for empty args.)", REPLY),
    ("a brace that never closes, before", "Note: the set {A1..A8\n" + REPLY_TEXT, REPLY),
    ("a quote and a brace in prose before", 'He said "hi {" then\n' + REPLY_TEXT, REPLY),
    ("an example call in prose before", 'A call looks like {"tool": "x", "args": {}}.\n' + REPLY_TEXT, REPLY),
    ("braces inside say", '{"say": "use {x and }", "calls": []}', {"say": "use {x and }", "calls": []}),
    ("in an array", "[" + REPLY_TEXT + "]", REPLY),
    ("calls only", '{"calls": []}', {"calls": []}),
    ("two replies", REPLY_TEXT + "\n" + REPLY_TEXT, None),
    ("two replies in prose", "First " + REPLY_TEXT + " and then " + REPLY_TEXT, None),
    ("trailing comma", '{"say": "x", "calls": [],}', None),
    ("cut off", REPLY_TEXT[:30], None),
    ("empty", "", None),
    ("prose only", "Sure, I can help with {that}.", None),
]


def test_the_reply_parser(browser: Browser) -> None:
    """bridge.js's oneObject(), as it is in page/bridge.js, run in Chromium on plausible replies."""
    source = (HERE.parent / "page" / "bridge.js").read_text(encoding="utf-8")
    start = source.index("  function oneObject(text) {")
    end = source.index("\n  }\n", start) + len("\n  }\n")
    page = browser.new_page()
    try:
        found = page.evaluate(
            "([source, texts]) => { const oneObject = new Function(source + '; return oneObject;')();"
            " return texts.map((text) => oneObject(text)); }",
            [source[start:end], [text for _, text, _ in PARSE_CASES]],
        )
    finally:
        page.close()
    for (name, _, expected), result in zip(PARSE_CASES, found, strict=True):
        if expected is None:
            assert result["ok"] is False, name
        else:
            assert result == {"ok": True, "value": expected}, name
