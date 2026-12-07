"""Browser chats in the operator console: an agent per chat, turns on the server, decisions in the approvals panel.

The model is always a :class:`~labmux.agent.ScriptedBackend` (or a gated
variant that "thinks" until a test lets it answer): nothing here talks to a
real model.  Presence is driven by hand - ``presence.enter()`` stands for a
page with the event stream open - except where the transcript stream itself is
the subject, which runs over a real loopback socket.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any

import httpx2
import pytest

from labmux import Lab
from labmux.agent import ModelBackend, ModelReply, ReplySink, ScriptedBackend, ToolOutcome, call
from labmux.errors import ConfigurationError
from labmux.events import Event
from labmux.jobs import JobState
from labmux.web.chats import Chat, Transcript
from test_web_api import (
    BEARER,
    PAGE,
    EventReader,
    FakeTime,
    build,
    client_for,
    error_of,
    events_of,
    new_lab,
    served,
    serving,
    settle,
    sign_in,
    tasks_now,
    until,
)
from toys import ToyScale

pytestmark = pytest.mark.anyio

MIX = call("execute_command", device_id="hs_1", command="start_mixing", params={"speed_rpm": 300})


def say_how_it_went(outcomes: list[ToolOutcome]) -> str:
    return "It was not done." if outcomes[0].is_error else "The plate is mixing at 300 rpm."


class GatedBackend(ScriptedBackend):
    """A scripted model that thinks until the test lets it answer (``gate.set()``)."""

    def __init__(self, steps: Sequence[Any] = (), **options: Any) -> None:
        super().__init__(steps, **options)
        self.gate = asyncio.Event()
        self.thinking = asyncio.Event()
        self.closed = False

    async def generate(self, sink: ReplySink | None = None) -> ModelReply:
        self.thinking.set()
        await self.gate.wait()
        return await super().generate(sink)

    async def close(self) -> None:
        self.closed = True
        await super().close()


@pytest.fixture
async def lab() -> AsyncIterator[Lab]:
    lab = new_lab(stop_timeout_s=0.05)
    async with lab:
        yield lab


@pytest.fixture
def fake() -> FakeTime:
    return FakeTime()


def factory_of(backends: Sequence[ModelBackend]) -> Callable[[], ModelBackend]:
    queue = list(backends)

    def make() -> ModelBackend:
        return queue.pop(0) if queue else ScriptedBackend(["(no more scripted chats)"])

    return make


@contextlib.asynccontextmanager
async def console(
    lab: Lab, fake: FakeTime, *backends: ModelBackend, watching: bool = True, **options: Any
) -> AsyncIterator[tuple[Any, httpx2.AsyncClient]]:
    """A console whose chats get ``backends`` in turn, with a page watching unless told otherwise."""
    app = build(lab, fake, backend_factory=factory_of(backends), **options)
    if watching:
        app.state.console.presence.enter()
    try:
        async with client_for(app) as http:
            yield app, http
    finally:
        await app.state.console.aclose()


async def new_chat(http: httpx2.AsyncClient, headers: dict[str, str] = BEARER) -> str:
    response = await http.post("/api/chats", json={}, headers=headers)
    assert response.status_code == 201, response.text
    chat_id: str = response.json()["chat_id"]
    return chat_id


async def say(http: httpx2.AsyncClient, chat_id: str, text: str, headers: dict[str, str] = BEARER) -> int:
    response = await http.post(f"/api/chats/{chat_id}/messages", json={"text": text}, headers=headers)
    assert response.status_code == 202, response.text
    index: int = response.json()["index"]
    return index


def chat_of(app: Any, chat_id: str) -> Chat:
    chat: Chat = app.state.console.chats.get(chat_id)
    return chat


def entries(app: Any, chat_id: str) -> list[dict[str, Any]]:
    return chat_of(app, chat_id).transcript.since(0)


def kinds(app: Any, chat_id: str) -> list[str]:
    return [entry["type"] for entry in entries(app, chat_id)]


def said(app: Any, chat_id: str) -> str:
    return "".join(entry["text"] for entry in entries(app, chat_id) if entry["type"] == "text_delta")


async def turn_over(app: Any, chat_id: str) -> None:
    await until(lambda: not chat_of(app, chat_id).busy and kinds(app, chat_id)[-1] == "turn_finished")


# -- no model -----------------------------------------------------------------------------------------------


async def test_without_a_model_every_chat_request_says_why(lab: Lab, fake: FakeTime) -> None:
    reason = "Install labmux[chat] and sign in, or use an MCP client."
    remedy = "Install it with: pip install 'labmux[chat]'"
    app = build(lab, fake, chat_unavailable_reason=reason, chat_unavailable_remedies=[remedy, "  "])
    try:
        async with client_for(app) as http:
            info = (await http.get("/api/session", headers=BEARER)).json()
            # What to do about it comes with the reason, and only what fits it (blank ones are dropped).
            assert info["chat"] == {"available": False, "reason": reason, "remedies": [remedy]}
            for method, path in (
                ("POST", "/api/chats"),
                ("GET", "/api/chats"),
                ("DELETE", "/api/chats/chat-1"),
                ("POST", "/api/chats/chat-1/messages"),
                ("POST", "/api/chats/chat-1/stop"),
                ("GET", "/api/chats/chat-1/events"),
            ):
                body = {"text": "hello"} if path.endswith("messages") else {}
                response = await http.request(
                    method, path, json=None if method == "GET" else body, headers=BEARER
                )
                assert response.status_code == 409, path
                error = error_of(response)
                assert error["type"] == "chat_unavailable" and error["hint"] == reason
    finally:
        await app.state.console.aclose()


async def test_a_model_that_cannot_start_is_reported_and_leaves_nothing_behind(
    lab: Lab, fake: FakeTime
) -> None:
    def broken() -> ModelBackend:
        raise ConfigurationError("no credentials for the model", hint="Run 'ant auth login'.")

    app = build(lab, fake, backend_factory=broken)
    try:
        async with client_for(app) as http:
            response = await http.post("/api/chats", json={}, headers=BEARER)
            assert response.status_code == 409
            error = error_of(response)
            assert error["type"] == "chat_unavailable" and "no credentials" in error["message"]
            assert error["hint"] == "Run 'ant auth login'."
            assert (await http.get("/api/chats", headers=BEARER)).json() == {"chats": []}
    finally:
        await app.state.console.aclose()


# -- a turn whose command waits for the operator ---------------------------------------------------------------


async def test_a_chat_command_waits_for_the_console_and_runs_once_approved(lab: Lab, fake: FakeTime) -> None:
    backend = ScriptedBackend([MIX, say_how_it_went])
    async with console(lab, fake, backend) as (app, http):
        cookie = await sign_in(http, "pat")
        page = {**cookie, **PAGE}
        created = await http.post("/api/chats", json={}, headers=page)
        assert created.status_code == 201
        chat_id = created.json()["chat_id"]
        assert created.json()["busy"] is False and created.json()["model"] == "scripted"
        assert await say(http, chat_id, "Please mix the plate at 300 rpm.", page) == 0

        await until(lambda: bool(lab.approvals.pending()))
        request = lab.approvals.pending()[0]
        assert (request.source, request.actor) == ("web-chat", "model:scripted")
        # The tool call is blocked on the person: started, not finished.
        assert kinds(app, chat_id) == ["user_message", "tool_started"]
        assert chat_of(app, chat_id).busy
        listed = (await http.get("/api/chats", headers=page)).json()["chats"]
        assert listed[0]["busy"] is True and listed[0]["title"] == "Please mix the plate at 300 rpm."

        card = (await http.get("/api/approvals", headers={**cookie, "sec-fetch-site": "same-origin"})).json()
        approval_id = card["approvals"][0]["approval_id"]
        decided = await http.post(f"/api/approvals/{approval_id}", json={"approved": True}, headers=page)
        assert decided.status_code == 200 and decided.json()["outcome"] == "approved"

        await turn_over(app, chat_id)
        transcript = entries(app, chat_id)
        assert [entry["index"] for entry in transcript] == list(range(len(transcript)))
        assert transcript[0] == {
            "type": "user_message",
            "text": "Please mix the plate at 300 rpm.",
            "operator": "pat",
            "ts": transcript[0]["ts"],
            "index": 0,
        }
        finished = next(entry for entry in transcript if entry["type"] == "tool_finished")
        assert finished["is_error"] is False and finished["data"]["status"] == "succeeded"
        assert said(app, chat_id) == "The plate is mixing at 300 rpm."
        assert transcript[-1]["stop"] == "end"
        assert lab.device("hs_1").speed == 300  # type: ignore[attr-defined]
        assert [r["operator"] for r in events_of(lab, "chat.created")] == ["pat"]
        assert [r["operator"] for r in events_of(lab, "chat.turn")] == ["pat"]
        granted = events_of(lab, "approval.granted")[-1]
        assert (granted["approver"], granted["channel"], granted["session"]) == ("pat", "console", chat_id)


async def test_a_chat_command_that_the_operator_denies_is_not_run_and_the_model_hears_of_it(
    lab: Lab, fake: FakeTime
) -> None:
    backend = ScriptedBackend([MIX, say_how_it_went])
    async with console(lab, fake, backend) as (app, http):
        chat_id = await new_chat(http)
        await say(http, chat_id, "Mix it.")
        await until(lambda: bool(lab.approvals.pending()))
        approval_id = lab.approvals.pending()[0].id
        denied = await http.post(
            f"/api/approvals/{approval_id}",
            json={"approved": False, "comment": "plate not loaded"},
            headers=BEARER,
        )
        assert denied.status_code == 200 and denied.json()["outcome"] == "denied"
        await turn_over(app, chat_id)
        finished = next(entry for entry in entries(app, chat_id) if entry["type"] == "tool_finished")
        assert finished["is_error"] is True and finished["data"]["status"] == "denied"
        assert "plate not loaded" in finished["data"]["error"]["message"]
        assert said(app, chat_id) == "It was not done."
        assert lab.device("hs_1").speed == 0.0  # type: ignore[attr-defined]
        assert any("was not approved" in note and "plate not loaded" in note for note in backend.notes)


async def test_with_nobody_attached_a_chat_command_is_refused_at_once(lab: Lab, fake: FakeTime) -> None:
    backend = ScriptedBackend([MIX, say_how_it_went])
    async with console(lab, fake, backend, watching=False) as (app, http):
        chat_id = await new_chat(http)
        await say(http, chat_id, "Mix it.")  # within the first 30 s nobody has to be watching yet
        await turn_over(app, chat_id)
        finished = next(entry for entry in entries(app, chat_id) if entry["type"] == "tool_finished")
        assert finished["data"]["error"]["code"] == "approval_unavailable"
        assert said(app, chat_id) == "It was not done."


# -- stopping a turn, and nobody watching -----------------------------------------------------------------


async def test_stop_interrupts_a_thinking_model_and_the_chat_goes_on(lab: Lab, fake: FakeTime) -> None:
    backend = GatedBackend(["Never said.", "Second answer."])
    async with console(lab, fake, backend) as (app, http):
        cookie = await sign_in(http, "kim")
        page = {**cookie, **PAGE}
        chat_id = await new_chat(http, page)
        await say(http, chat_id, "Think hard.", page)
        await asyncio.wait_for(backend.thinking.wait(), 10)
        busy = await http.post(f"/api/chats/{chat_id}/messages", json={"text": "And?"}, headers=page)
        assert busy.status_code == 409 and error_of(busy)["type"] == "chat_busy"

        stopped = await http.post(f"/api/chats/{chat_id}/stop", json={}, headers=page)
        assert stopped.status_code == 200 and stopped.json() == {"stopped": True}
        await turn_over(app, chat_id)
        transcript = entries(app, chat_id)
        notices = [entry["text"] for entry in transcript if entry["type"] == "notice"]
        assert any("stopped by kim" in text and "continue" in text for text in notices)
        assert transcript[-1]["type"] == "turn_finished" and transcript[-1]["stop"] == "interrupted"
        again = await http.post(f"/api/chats/{chat_id}/stop", json={}, headers=page)
        assert again.json() == {"stopped": False}

        backend.gate.set()
        await say(http, chat_id, "Try again.", page)
        await turn_over(app, chat_id)
        # The reply that was cut short was never taken from the script: this is its first.
        assert said(app, chat_id) == "Never said."


async def test_stopping_a_turn_leaves_the_lab_s_job_to_the_lab(lab: Lab, fake: FakeTime) -> None:
    backend = ScriptedBackend([MIX, say_how_it_went])
    async with console(lab, fake, backend) as (app, http):
        chat_id = await new_chat(http)
        await say(http, chat_id, "Mix it.")
        await until(lambda: bool(lab.approvals.pending()))
        job_id = lab.approvals.pending()[0].job_id
        assert (await http.post(f"/api/chats/{chat_id}/stop", json={}, headers=BEARER)).json() == {
            "stopped": True
        }
        await turn_over(app, chat_id)
        assert entries(app, chat_id)[-1]["stop"] == "interrupted"
        # The request is the lab's: it still waits for the operator, who can still decide it.
        job = lab.jobs.get(str(job_id))
        assert job.state is JobState.PENDING_APPROVAL
        approval_id = lab.approvals.pending()[0].id
        assert (
            await http.post(f"/api/approvals/{approval_id}", json={"approved": True}, headers=BEARER)
        ).status_code == 200
        await job.wait(10)
        assert job.state is JobState.SUCCEEDED


async def test_when_nobody_watches_a_running_turn_is_interrupted_and_no_new_one_starts(
    lab: Lab, fake: FakeTime
) -> None:
    backend = GatedBackend(["Never said.", "Now I may."])
    async with console(lab, fake, backend) as (app, http):
        presence = app.state.console.presence
        chat_id = await new_chat(http)
        await say(http, chat_id, "Think hard.")
        await asyncio.wait_for(backend.thinking.wait(), 10)
        presence.leave()  # the last page closed
        await fake.advance(29)
        assert chat_of(app, chat_id).busy  # still within the time a reload takes, and more
        await fake.advance(1)
        await turn_over(app, chat_id)
        notices = [entry["text"] for entry in entries(app, chat_id) if entry["type"] == "notice"]
        assert any("nobody has had the console open for 30 s" in text for text in notices)
        assert any("continue" in text for text in notices)
        assert events_of(lab, "console.unattended")[-1]["turns"] == 1

        refused = await http.post(f"/api/chats/{chat_id}/messages", json={"text": "Hello?"}, headers=BEARER)
        assert refused.status_code == 409 and error_of(refused)["type"] == "nobody_watching"
        presence.enter()
        backend.gate.set()
        await say(http, chat_id, "I am back.")
        await turn_over(app, chat_id)


async def test_a_turn_started_with_nobody_watching_runs_against_the_clock(lab: Lab, fake: FakeTime) -> None:
    backend = GatedBackend(["Never said."])
    async with console(lab, fake, backend, watching=False) as (app, http):
        chat_id = await new_chat(http)
        await fake.advance(10)
        await say(http, chat_id, "Think hard.")  # allowed: the console was opened 10 s ago
        await asyncio.wait_for(backend.thinking.wait(), 10)
        await fake.advance(20)
        await turn_over(app, chat_id)
        assert entries(app, chat_id)[-1]["stop"] == "interrupted"
        late = await http.post(f"/api/chats/{chat_id}/messages", json={"text": "Again."}, headers=BEARER)
        assert late.status_code == 409 and error_of(late)["type"] == "nobody_watching"


# -- limits and bad requests --------------------------------------------------------------------------------


async def test_the_limits_of_chats_turns_and_messages(lab: Lab, fake: FakeTime) -> None:
    gated = [GatedBackend(["one"]), GatedBackend(["two"]), GatedBackend(["three"])]
    async with console(lab, fake, *gated) as (app, http):
        chats = [await new_chat(http) for _ in range(8)]
        full = await http.post("/api/chats", json={}, headers=BEARER)
        assert full.status_code == 429 and error_of(full)["type"] == "chat_limit"

        for body in ({"text": ""}, {"text": "   "}, {"text": 5}, {}, {"text": "x" * 8001}):
            refused = await http.post(f"/api/chats/{chats[0]}/messages", json=body, headers=BEARER)
            assert refused.status_code == 400 and error_of(refused)["type"] == "invalid_parameters", body
        extra = await http.post(
            f"/api/chats/{chats[0]}/messages", json={"text": "hi", "role": "system"}, headers=BEARER
        )
        assert extra.status_code == 400 and error_of(extra)["type"] == "unknown_field"
        assert entries(app, chats[0]) == []

        await say(http, chats[0], "x" * 8000)
        await say(http, chats[1], "second")
        third = await http.post(f"/api/chats/{chats[2]}/messages", json={"text": "third"}, headers=BEARER)
        assert third.status_code == 429 and error_of(third)["type"] == "chat_limit"
        assert entries(app, chats[2]) == []

        for backend in gated:
            backend.gate.set()
        await turn_over(app, chats[0])
        await turn_over(app, chats[1])
        await say(http, chats[2], "third")
        await turn_over(app, chats[2])

        closed = await http.request("DELETE", f"/api/chats/{chats[3]}", json={}, headers=BEARER)
        assert closed.status_code == 200 and closed.json() == {"closed": True}
        assert (await http.post("/api/chats", json={}, headers=BEARER)).status_code == 201


async def test_unknown_chats(lab: Lab, fake: FakeTime) -> None:
    async with console(lab, fake) as (_app, http):
        for method, path, body in (
            ("POST", "/api/chats/chat-nope/messages", {"text": "hi"}),
            ("POST", "/api/chats/chat-nope/stop", {}),
            ("DELETE", "/api/chats/chat-nope", {}),
            ("GET", "/api/chats/chat-nope/events", None),
        ):
            response = await http.request(method, path, json=body, headers=BEARER)
            assert response.status_code == 404 and error_of(response)["type"] == "unknown_chat", path
        assert (await http.post("/api/chats", json={"model": "other"}, headers=BEARER)).status_code == 400


async def test_closing_a_chat_closes_its_agent_and_its_turn(lab: Lab, fake: FakeTime) -> None:
    backend = GatedBackend(["Never said."])
    async with console(lab, fake, backend) as (app, http):
        chat_id = await new_chat(http)
        chat = chat_of(app, chat_id)
        await say(http, chat_id, "Think hard.")
        await asyncio.wait_for(backend.thinking.wait(), 10)
        closed = await http.request("DELETE", f"/api/chats/{chat_id}", json={}, headers=BEARER)
        assert closed.status_code == 200
        assert backend.closed and chat.transcript.closed and not chat.busy
        assert chat.transcript.since(0)[-1]["stop"] == "interrupted"
        assert (await http.get("/api/chats", headers=BEARER)).json() == {"chats": []}
        assert events_of(lab, "chat.closed")[-1]["session"] == chat_id
        again = await http.request("DELETE", f"/api/chats/{chat_id}", json={}, headers=BEARER)
        assert again.status_code == 404


async def test_an_instrument_that_may_not_be_safe_is_announced_beyond_the_chat(
    lab: Lab, fake: FakeTime
) -> None:
    scale = lab.device("scale_1")
    assert isinstance(scale, ToyScale)
    scale.unreachable = True  # its stop() never returns
    backend = ScriptedBackend([call("stop_device", device_id="scale_1"), "I asked it to stop."])
    published: list[Event] = []
    remove = lab.events.add_listener(published.append)
    try:
        async with console(lab, fake, backend) as (app, http):
            chat_id = await new_chat(http)
            await say(http, chat_id, "Stop the scale.")
            await turn_over(app, chat_id)
            alerts = [e for e in entries(app, chat_id) if e["type"] == "notice" and e["level"] == "error"]
            assert alerts and "MAY NOT BE IN ITS SAFE STATE" in alerts[0]["text"]
            told = [event.data for event in published if event.type == "chat.notice"]
            assert told == [{"chat_id": chat_id, "level": "error", "text": alerts[0]["text"]}]
            assert events_of(lab, "chat.notice")[-1]["text"] == alerts[0]["text"]
    finally:
        remove()


async def test_a_turn_that_crashes_says_so_and_the_chat_stays_usable(
    lab: Lab, fake: FakeTime, caplog: pytest.LogCaptureFixture
) -> None:
    async with console(lab, fake, ScriptedBackend(["Fine again."])) as (app, http):
        chat_id = await new_chat(http)
        agent = chat_of(app, chat_id).agent
        real_ask = agent.ask

        async def broken(text: str) -> AsyncIterator[Any]:
            raise RuntimeError("bug in a front end")
            yield  # pragma: no cover - makes this a generator

        agent.ask = broken  # type: ignore[method-assign, assignment]
        with caplog.at_level("ERROR", logger="labmux.web.chats"):
            await say(http, chat_id, "Do something.")
            await turn_over(app, chat_id)
        last = entries(app, chat_id)[-2:]
        assert last[0]["type"] == "notice" and last[0]["level"] == "error"
        assert "internal error in labmux (RuntimeError)" in last[0]["text"]
        assert last[1]["stop"] == "error"
        assert events_of(lab, "chat.notice")[-1]["text"] == last[0]["text"]
        assert any("unexpected error" in record.getMessage() for record in caplog.records)
        agent.ask = real_ask  # type: ignore[method-assign]
        await say(http, chat_id, "Again.")
        await turn_over(app, chat_id)
        assert said(app, chat_id) == "Fine again."


# -- what the models are told ---------------------------------------------------------------------------------


async def test_the_models_hear_of_the_emergency_stop_and_its_reset(lab: Lab, fake: FakeTime) -> None:
    first = ScriptedBackend(["ok"])
    second = ScriptedBackend(["ok"])
    async with console(lab, fake, first, second) as (_app, http):
        await new_chat(http)
        named = {**BEARER, "x-labmux-operator": "kim"}
        assert (await http.post("/api/estop", json={"reason": "spill"}, headers=named)).status_code == 200
        assert any("emergency stop was engaged by kim (spill)" in note for note in first.notes)
        await new_chat(http)  # a chat that starts while the lab is stopped is told at once
        assert any("emergency stop was engaged by kim" in note for note in second.notes)
        reset = await http.post(
            "/api/estop/reset", json={"note": "cleaned up", "acknowledged": True}, headers=named
        )
        assert reset.status_code == 200
        for backend in (first, second):
            assert "reset by kim" in backend.notes[-1]
            assert sum("engaged" in note for note in backend.notes) == 1


# -- the transcript stream ---------------------------------------------------------------------------------------


async def test_the_transcript_can_be_replayed_from_any_index_and_followed_live(
    lab: Lab, fake: FakeTime
) -> None:
    app = served(lab, fake, backend_factory=factory_of([ScriptedBackend(["Hello there.", "Bye now."])]))
    app.state.console.presence.enter()
    async with serving(app) as (_server, client):
        chat_id = await new_chat(client)
        await say(client, chat_id, "Hi.")
        await turn_over(app, chat_id)
        recorded = entries(app, chat_id)
        assert recorded[0]["type"] == "user_message"

        async with client.stream("GET", f"/api/chats/{chat_id}/events?after=0", headers=BEARER) as response:
            assert response.headers["content-type"].startswith("text/event-stream")
            reader = EventReader(response)
            hello = await reader.next()
            assert hello["event"] == "hello" and hello["data"]["chat"]["chat_id"] == chat_id
            replayed = [await reader.next() for _ in recorded]
            assert [message["data"] for message in replayed] == recorded
            assert [int(message["id"]) for message in replayed] == [entry["index"] for entry in recorded]
            assert [message["event"] for message in replayed] == [entry["type"] for entry in recorded]

            # Live: the next turn arrives while the stream is open.
            await say(client, chat_id, "Bye.")
            live = []
            while not live or live[-1]["event"] != "turn_finished":
                live.append(await reader.next())
            assert live[0]["data"]["text"] == "Bye." and int(live[0]["id"]) == len(recorded)

            # Closing the chat ends the stream.
            assert (
                await client.request("DELETE", f"/api/chats/{chat_id}", json={}, headers=BEARER)
            ).status_code == 200
            assert (await reader.next())["event"] == "closed"
            assert await reader.next() == {}

    app = served(lab, fake, backend_factory=factory_of([ScriptedBackend(["Hello there."])]))
    app.state.console.presence.enter()
    async with serving(app) as (_server, client):
        chat_id = await new_chat(client)
        await say(client, chat_id, "Hi.")
        await turn_over(app, chat_id)
        async with client.stream("GET", f"/api/chats/{chat_id}/events?after=2", headers=BEARER) as response:
            reader = EventReader(response)
            await reader.next()  # hello
            assert int((await reader.next())["id"]) == 2
        # A browser's EventSource reconnects with the last id it saw: the stream goes on after it.
        resumed = {**BEARER, "last-event-id": "1"}
        async with client.stream("GET", f"/api/chats/{chat_id}/events?after=0", headers=resumed) as response:
            reader = EventReader(response)
            await reader.next()
            assert int((await reader.next())["id"]) == 2
        for bad in ("-1", "x", "1.5"):
            refused = await client.get(f"/api/chats/{chat_id}/events?after={bad}", headers=BEARER)
            assert refused.status_code == 400 and error_of(refused)["type"] == "invalid_parameters"


async def test_a_reader_is_told_what_a_bounded_transcript_dropped(lab: Lab, fake: FakeTime) -> None:
    transcript = Transcript(limit=3)
    for n in range(5):
        transcript.append({"type": "notice", "n": n})
    assert (transcript.first_index, transcript.next_index) == (2, 5)
    assert [entry["n"] for entry in transcript.since(0)] == [2, 3, 4]
    assert [entry["index"] for entry in transcript.since(4)] == [4]
    assert transcript.since(9) == []

    app = served(lab, fake, backend_factory=factory_of([ScriptedBackend(["One two three four five six."])]))
    app.state.console.presence.enter()
    async with serving(app) as (_server, client):
        chat_id = await new_chat(client)
        chat_of(app, chat_id).transcript.limit = 3
        await say(client, chat_id, "Count.")
        await turn_over(app, chat_id)
        kept = entries(app, chat_id)
        assert len(kept) == 3
        async with client.stream("GET", f"/api/chats/{chat_id}/events", headers=BEARER) as response:
            reader = EventReader(response)
            await reader.next()  # hello
            truncated = await reader.next()
            assert truncated["event"] == "truncated"
            assert truncated["data"]["first_index"] == kept[0]["index"]
            assert truncated["data"]["dropped"] == kept[0]["index"]
            assert [(await reader.next())["data"] for _ in kept] == kept


# -- shutdown ------------------------------------------------------------------------------------------------------


async def test_shutdown_stops_turns_closes_agents_and_leaves_no_task(lab: Lab, fake: FakeTime) -> None:
    before = tasks_now()
    thinking = GatedBackend(["Never said."])
    waiting = ScriptedBackend([MIX, say_how_it_went])
    app = build(lab, fake, backend_factory=factory_of([thinking, waiting]))
    console_ = app.state.console
    console_.presence.enter()
    async with client_for(app) as http:
        first = await new_chat(http)
        second = await new_chat(http)
        await say(http, first, "Think hard.")
        await say(http, second, "Mix it.")
        await asyncio.wait_for(thinking.thinking.wait(), 10)
        await until(lambda: bool(lab.approvals.pending()))
        chats = [chat_of(app, first), chat_of(app, second)]
        await console_.aclose()
        await console_.aclose()  # twice is fine
    assert thinking.closed
    for chat in chats:
        assert chat.transcript.closed and not chat.busy
        last = chat.transcript.since(0)
        assert last[-1]["stop"] == "interrupted"
        assert any("shutting down" in entry.get("text", "") for entry in last)
    assert lab.approvals.channels == []
    # The request of the second chat is the lab's, not the console's: it is still pending.
    pending = lab.approvals.pending()
    assert len(pending) == 1
    await lab.cancel(str(pending[0].job_id))
    await settle()
    assert tasks_now() - before == set()


# -- finding of the security review -----------------------------------------------------------------------


async def test_a_transcript_can_be_read_past_a_deeply_nested_tool_call(lab: Lab, fake: FakeTime) -> None:
    """One tool call with arguments nested thousands of levels deep used to end the stream at each attempt.

    The page then showed nothing more of that chat while its model went on working.
    """
    deep: Any = "bottom"
    for _ in range(3000):
        deep = {"a": deep}
    backend = ScriptedBackend(
        [
            call("execute_command", device_id="hs_1", command="start_mixing", params={"x": deep}),
            "That did not work.",
        ]
    )
    app = served(lab, fake, backend_factory=factory_of([backend]))
    app.state.console.presence.enter()
    async with serving(app) as (_server, client):
        chat_id = await new_chat(client)
        await say(client, chat_id, "Mix it.")
        async with client.stream("GET", f"/api/chats/{chat_id}/events", headers=BEARER) as response:
            reader = EventReader(response)
            started = await reader.until("tool_started")
            assert "(nested too deeply to be shown)" in str(started["data"]["arguments"])
            finished = await reader.until("turn_finished")
            assert finished["data"]["stop"] == "end"
