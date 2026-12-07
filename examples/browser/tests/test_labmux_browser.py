"""The page's Python glue outside the browser: the backend contract, rendering, errors, the bridge."""

from __future__ import annotations

import asyncio
import itertools
import json
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent / "page"))

import labmux_browser as lb  # noqa: E402
from build import default_repo  # noqa: E402

from labmux.agent.backend import ToolOutcome  # noqa: E402
from labmux.agent.testing import check_backend_contract  # noqa: E402

pytestmark = pytest.mark.anyio
REPO = default_repo()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class FakePage:
    """The page's ask(): replies from a list, records what it was sent."""

    def __init__(self, replies: list[Any]) -> None:
        self.replies = list(replies)
        self.sent: list[list[dict[str, str]]] = []
        self.aborted: list[str] = []

    async def ask(self, request_json: str, on_text: Any) -> str:
        request = json.loads(request_json)
        self.sent.append(request["turns"])
        reply = self.replies.pop(0)
        if isinstance(reply, dict) and reply.get("ok") is False:
            return json.dumps(reply)
        if reply == "hang":
            await asyncio.sleep(60)
        raw = json.dumps(reply)
        for cut in range(5, len(raw) + 1, 7):
            on_text(raw[:cut])
        on_text(raw)
        return json.dumps({"ok": True, "value": reply, "tier": "default"})

    def abort(self, request_id: str) -> None:
        self.aborted.append(request_id)


def make(page: FakePage) -> Any:
    return lb.PageClaudeBackend(lb.ClaudeChannel(page.ask, page.abort))


async def test_backend_contract() -> None:
    def good() -> Any:
        return make(
            FakePage(
                [
                    {"say": "Looking.", "calls": [{"tool": "get_lab_status", "args": {}}]},
                    {"say": "All idle.", "calls": []},
                ]
            )
        )

    def failing() -> Any:
        return make(
            FakePage(
                [
                    {"ok": False, "code": "upstream_error", "message": "boom"},
                    {"say": "Fine now.", "calls": []},
                ]
            )
        )

    report = await check_backend_contract(good, make_failing=failing)
    assert report.ok, report.summary()


async def test_turns_say_what_is_whose_and_end_on_a_user_turn() -> None:
    page = FakePage(
        [
            {"say": "Let me look.", "calls": [{"tool": "list_devices", "args": {}}]},
            {"say": "Two.", "calls": []},
        ]
    )
    backend = make(page)
    await backend.start(system="SYSTEM PROMPT HERE", tools=[])
    backend.add_user_text("What is on the bench?")
    reply = await backend.generate()
    assert reply.stop == "tool_calls" and reply.tool_calls[0].name == "list_devices"
    backend.add_note("The emergency stop was engaged.")
    backend.add_tool_results([ToolOutcome(reply.tool_calls[0].id, '{"devices": []}')])
    await backend.generate()
    turns = page.sent[-1]
    assert [t["role"] for t in turns] == ["user", "assistant", "user"]
    assert "SYSTEM PROMPT HERE" in turns[0]["content"] and "THE PERSON WRITES" in turns[0]["content"]
    assert json.loads(turns[1]["content"]) == {
        "say": "Let me look.",
        "calls": [{"tool": "list_devices", "args": {}}],
    }
    assert "NOTE FROM THE CONSOLE" in turns[2]["content"] and "TOOL RESULTS" in turns[2]["content"]
    assert '1. list_devices (ok): {"devices": []}' in turns[2]["content"]
    assert turns[2]["content"].endswith('"calls": [...]}.)')


async def test_oldest_tool_results_are_shortened_first(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lb, "MAX_PROMPT_BYTES", 30_000)
    replies = [{"say": "", "calls": [{"tool": "get_job", "args": {}}]} for _ in range(3)] + [
        {"say": "ok", "calls": []}
    ]
    page = FakePage(replies)
    backend = make(page)
    await backend.start(system="s", tools=[])
    backend.add_user_text("go")
    for number in range(3):
        reply = await backend.generate()
        backend.add_tool_results([ToolOutcome(reply.tool_calls[0].id, f"R{number}" + "x" * 12_000)])
    await backend.generate()
    sent = "\n".join(t["content"] for t in page.sent[-1])
    # Over the limit: the oldest shortened until the whole is under three quarters of it; the newest whole.
    assert sent.count("shortened by the page") == 2
    assert len(sent.encode("utf-8")) <= 30_000 * 0.75
    assert "R0xxx" in sent and ("R0" + "x" * 2000) not in sent and ("R1" + "x" * 2000) not in sent
    assert ("R2" + "x" * 11_000) in sent
    # Those stay shortened on the next call (the conversation so far does not change).
    backend.add_user_text("and?")
    await backend.generate()
    again = "\n".join(t["content"] for t in page.sent[-1])
    assert again.count("shortened by the page") == 2 and again.startswith(sent[: -len(lb._REMINDER)])


async def test_past_the_limit_most_calls_send_the_previous_conversation_unchanged() -> None:
    """What is shortened changes in batches, not on every call: between batches each call sends what the previous
    one sent, with only the new end added; each change alters an early turn."""
    replies = [{"say": "", "calls": [{"tool": "get_job", "args": {}}]} for _ in range(70)]
    page = FakePage(replies)
    backend = make(page)
    await backend.start(system="s" * 4000, tools=[])
    backend.add_user_text("go")
    for number in range(70):
        reply = await backend.generate()
        assert reply.stop == "tool_calls"
        backend.add_tool_results([ToolOutcome(reply.tool_calls[0].id, f"R{number} " + "x" * 6000)])
    sent = ["".join(t["role"] + t["content"] for t in turns) for turns in page.sent]
    assert all(len(text.encode("utf-8")) <= lb.MAX_PROMPT_BYTES + 100 for text in sent)
    shortened = sum("shortened by the page" in text for text in sent)
    # The part of a call before its closing reminder, sent again unchanged by the next call.
    broken = sum(
        not after.startswith(before[: -len(lb._REMINDER)]) for before, after in itertools.pairwise(sent)
    )
    assert shortened >= 30
    assert broken <= shortened // 5  # a batch every ~9 calls here (it was every call)


async def test_streamed_say_matches_the_reply() -> None:
    class Sink:
        def __init__(self) -> None:
            self.shown = ""
            self.discarded: list[str] = []

        def text(self, delta: str) -> None:
            self.shown += delta

        def thinking(self, delta: str) -> None:
            pass

        def discard(self, reason: str) -> None:
            self.discarded.append(reason)
            self.shown = ""

    say = 'Line one\nA "quote", a tab\t, é and \U0001f600 end'
    backend = make(FakePage([{"say": say, "calls": []}]))
    await backend.start(system="s", tools=[])
    backend.add_user_text("hi")
    sink = Sink()
    reply = await backend.generate(sink)
    assert reply.text == say and sink.shown == say and not sink.discarded


def test_partial_say() -> None:
    raw = json.dumps({"say": 'a\\b "c" é\U0001f600', "calls": []})
    for cut in range(len(raw) + 1):
        assert lb.partial_say(raw[:cut]) == "" or 'a\\b "c" é\U0001f600'.startswith(lb.partial_say(raw[:cut]))
    assert lb.partial_say(raw) == 'a\\b "c" é\U0001f600'
    assert lb.partial_say('```json\n{"say": "hel') == "hel"


@pytest.mark.parametrize(
    ("code", "stop", "words"),
    [
        ("not_granted", "error", "reload the page and allow it"),
        ("sampling_disabled", "error", "not available to this page for your account or organization"),
        ("capability_disabled", "error", "click the duplicate button on the top left drop down menu"),
        ("not_declared", "error", "click the duplicate button on the top left drop down menu"),
        ("capability_removed", "error", "click the duplicate button on the top left drop down menu"),
        ("rate_limited", "error", "too many requests to Claude from this page or your account just now"),
        ("rate_limited:usage_limit", "error", "your Claude usage limit has been reached"),
        ("refused", "refusal", "Rephrase"),
        ("prompt_too_large", "context_full", "New chat"),
        ("session_expired", "error", "Sign in to claude.ai again"),
        ("invalid_json", "error", "not the one JSON object"),
        ("empty_completion", "error", "Claude gave an empty answer"),
        ("cancelled", "error", "cancelled"),
        ("invalid_request", "error", "refused as malformed (m)"),
        ("upstream_error", "error", "Send your message again"),
        ("something_new", "error", "Claude could not be reached, or its answer broke off (m)."),
    ],
)
async def test_rejections_become_replies_with_a_remedy(code: str, stop: str, words: str) -> None:
    code, _, reason = code.partition(":")
    answer = {"ok": False, "code": code, "message": "m"}
    answer |= {"reason": reason} if reason else {}
    page = FakePage([answer])
    backend = make(page)
    await backend.start(system="s", tools=[])
    backend.add_user_text("hi")
    reply = await backend.generate()
    assert reply.stop == stop and words in reply.detail and reply.tool_calls == []
    assert backend.pending_tool_calls() == []


async def test_a_declined_consent_is_not_asked_again() -> None:
    page = FakePage([{"ok": False, "code": "not_granted", "message": "m"}])
    channel = lb.ClaudeChannel(page.ask, page.abort)
    backend = lb.PageClaudeBackend(channel)
    await backend.start(system="s", tools=[])
    backend.add_user_text("hi")
    await backend.generate()
    again = await backend.generate()
    assert again.stop == "error" and channel.calls == 1
    with pytest.raises(Exception, match="cannot be asked"):
        lb.PageClaudeBackend(channel)


async def test_cancelling_aborts_the_page_call() -> None:
    page = FakePage(["hang"])
    backend = make(page)
    await backend.start(system="s", tools=[])
    backend.add_user_text("hi")
    task = asyncio.ensure_future(backend.generate())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(page.aborted) == 1


@pytest.mark.parametrize(
    "value",
    [
        ["not", "an", "object"],
        {"say": 3},
        {"calls": [{"args": {}}]},
        {"calls": [{"tool": "execute_command", "args": "x"}]},
    ],
)
async def test_malformed_replies_run_nothing(value: Any) -> None:
    backend = make(FakePage([value]))
    await backend.start(system="s", tools=[])
    backend.add_user_text("hi")
    reply = await backend.generate()
    assert reply.stop == "error" and "Nothing from it was run" in reply.detail


async def test_a_stop_is_not_held_back_over_its_arguments() -> None:
    backend = make(FakePage([{"say": "Stopping.", "calls": [{"tool": "emergency_stop", "args": "now"}]}]))
    await backend.start(system="s", tools=[])
    backend.add_user_text("stop!")
    reply = await backend.generate()
    assert reply.stop == "tool_calls" and reply.tool_calls[0].name == "emergency_stop"


async def test_the_console_answers_through_the_bridge(tmp_path: Path) -> None:
    shutil.copy(REPO / "examples/demo/lab.yaml", tmp_path / "lab.yaml")
    saved = {"kept": "name: kept\nsteps: []\n", "../evil": "x"}
    page_lab = await lb.start(str(tmp_path), "t" * 32, saved_json=json.dumps(saved))
    try:
        host = [
            ["host", lb.ALLOWED_HOST],
            ["origin", f"http://{lb.ALLOWED_HOST}"],
            ["content-type", "application/json"],
        ]

        async def call(method: str, path: str, body: str = "", headers: Any = host) -> list[dict[str, Any]]:
            exchange = page_lab.request(method, path, "", json.dumps(headers), body)
            out = []
            while (message := await exchange.next()) is not None:
                out.append(json.loads(message))
            return out

        signed = await call("POST", "/api/session", json.dumps({"token": "t" * 32, "operator": "Ana"}))
        assert signed[0]["status"] == 200
        cookie = dict(signed[0]["headers"])["set-cookie"].split(";")[0]
        session = json.loads(signed[1]["body"])
        assert session["chat"]["available"] is False and "duplicate button" in " ".join(
            session["chat"]["remedies"]
        )
        reading = [["host", lb.ALLOWED_HOST], ["sec-fetch-site", "same-origin"], ["cookie", cookie]]
        lab = await call("GET", "/api/lab", headers=reading)
        assert len(json.loads(lab[1]["body"])["devices"]) == 11
        listed = json.loads((await call("GET", "/api/automations", headers=reading))[1]["body"])
        assert [a["name"] for a in listed["automations"]] == ["kept"]
        assert json.loads(page_lab.saved_automations()) == {"kept": saved["kept"]}
        foreign = await call("GET", "/api/lab", headers=[["host", "evil.example"], ["cookie", cookie]])
        assert foreign[0]["status"] == 421
        # An event stream: the first event arrives, then the page goes away.
        exchange = page_lab.request("GET", "/api/events", "", json.dumps(reading), "")
        start = json.loads(await exchange.next())
        assert start["status"] == 200
        first = json.loads(await exchange.next())
        assert "event: hello" in first["body"]
        exchange.disconnect()
        while await asyncio.wait_for(exchange.next(), 5) is not None:
            pass
    finally:
        await page_lab.app.state.console.aclose()
        await page_lab.lab.close()


async def test_the_model_is_named_until_a_reply_does(tmp_path: Path) -> None:
    """In the chat while a reply streams, on every failure, and in the audit log (the actor)."""
    shutil.copy(REPO / "examples/demo/lab.yaml", tmp_path / "lab.yaml")
    page = FakePage([{"ok": False, "code": "upstream_error", "message": "m"}])
    page_lab = await lb.start(str(tmp_path), "t" * 32, ask=page.ask, abort=page.abort)
    name = "claude-via-page"
    try:
        backend = page_lab.app.state.console.chats._factory()  # what each new chat gets
        assert backend.model == name
        await backend.start(system="s", tools=[])
        backend.add_user_text("hi")
        assert (await backend.generate()).model == name
    finally:
        await page_lab.app.state.console.aclose()
        await page_lab.lab.close()


async def test_a_view_without_claude_holds_for_the_view() -> None:
    page = FakePage([{"ok": False, "code": "capability_disabled", "message": "m"}])
    channel = lb.ClaudeChannel(page.ask, page.abort)
    backend = lb.PageClaudeBackend(channel)
    await backend.start(system="s", tools=[])
    backend.add_user_text("hi")
    await backend.generate()
    assert (await backend.generate()).stop == "error" and channel.calls == 1
    with pytest.raises(Exception, match="cannot be asked"):
        lb.PageClaudeBackend(channel)


async def test_the_request_carries_the_turns_and_nothing_else() -> None:
    class Recording(FakePage):
        async def ask(self, request_json: str, on_text: Any) -> str:
            self.requests.append(json.loads(request_json))
            return await super().ask(request_json, on_text)

    page = Recording([{"say": "One.", "calls": []}])
    page.requests = []  # type: ignore[attr-defined]
    backend = make(page)
    await backend.start(system="s", tools=[])
    backend.add_user_text("hi")
    await backend.generate()
    [request] = page.requests  # type: ignore[attr-defined]
    assert set(request) == {"id", "turns"} and request["turns"] == page.sent[0]


async def test_a_reply_names_the_tier_it_was_asked_with() -> None:
    class QuickPage(FakePage):
        async def ask(self, request_json: str, on_text: Any) -> str:
            answer = json.loads(await super().ask(request_json, on_text))
            return json.dumps({**answer, "tier": "quick"})

    backend = make(QuickPage([{"say": "Hello.", "calls": []}]))
    await backend.start(system="s", tools=[])
    backend.add_user_text("hi")
    reply = await backend.generate()
    assert reply.model == "claude-via-page, quick tier"


def test_the_instructions_describe_this_page() -> None:
    """What the leading turn tells Claude about the page (found when a fresh Claude was run through it)."""
    text = lb._instructions("SYSTEM", [])
    # The form of the reply, unchanged.
    assert (
        '{"say": "<what you tell the person; may be empty>", "calls": [{"tool": "<tool name>", '
        '"args": {<the tool\'s arguments>}}]}\n'
    ) in text
    # The console renders Markdown; use it sparingly, as the bench's own instructions say.
    assert "Markdown is not rendered" not in text and "align a table's columns with spaces" not in text
    assert "The console renders it as Markdown. Use Markdown sparingly" in text
    assert "a table written with | for readings, with the units in its header row" in text
    # No terminal here: saving is the button on a finished protocol job.
    assert "There is no terminal and no command line here" in text and "/save NAME" in text
    assert '"Save as an automation" on its job once the job has finished' in text
    # The calls of one reply run in turn, and an approval holds up the calls after it.
    assert "labmux runs them one after another, each only after the one before it has finished" in text
    assert "A call that waits for the person's approval holds up the calls after it in the same reply" in text
    # Where an approval request appears, and what the person does with it.
    assert "approval card in this conversation, under the tool call" in text
    assert (
        "ticks the card's checks and presses Approve or Deny before the time shown on the card runs out"
        in text
    )
    # labmux's own system prompt follows, then the tools.
    assert text.index("THIS PAGE.") < text.index("HOW TO ANSWER.") < text.index("<<<\nSYSTEM\n>>>")
