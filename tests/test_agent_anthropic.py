"""AnthropicBackend against an offline stand-in for the Claude Messages API.

Every request goes through the real ``anthropic`` SDK (request building, SSE
decoding, error mapping, retries) into :class:`fake_anthropic.FakeAnthropic`;
nothing leaves the process.  The fixtures below make sure of it: no test can
open a network connection, and none can see a credential of the machine it
runs on.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
import socket
import sys
import threading
from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("anthropic")
pytest.importorskip("httpx2")

import anthropic
import httpx2

from conftest import make_lab
from fake_anthropic import (
    FakeAnthropic,
    error_event,
    error_response,
    fallback,
    stream_body,
    stream_events,
    text,
    thinking,
    tool_use,
)
from labmux import CallContext, SafetyPolicy, Toolset
from labmux.agent import (
    Agent,
    AgentLimits,
    Notice,
    TextDelta,
    ToolCall,
    ToolFinished,
    ToolOutcome,
    ToolStarted,
    TurnFinished,
)
from labmux.agent.anthropic import AnthropicBackend
from labmux.agent.backend import BackendUsageError
from labmux.agent.testing import check_backend_contract
from labmux.errors import ConfigurationError
from labmux.tools import ToolResult, ToolSpec
from toys import ToyHeaterShaker

pytestmark = pytest.mark.anyio

AMBIENT = ("ANTHROPIC_", "AWS_", "GOOGLE_", "CLOUD_ML_", "AZURE_", "XDG_CONFIG_HOME")


@pytest.fixture(autouse=True)
def no_ambient_credentials(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The SDK looks for keys, base URLs and sign-in profiles in the environment and in $HOME.

    Whatever is there belongs to the machine, not to these tests: the names are
    removed for the duration of a test (their values are never looked at).
    """
    for name in list(os.environ):
        if name.startswith(AMBIENT):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    # Windows finds the home directory through USERPROFILE (HOME is not looked at), and the
    # SDK keeps its sign-in profiles under APPDATA there.
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "home" / "AppData" / "Roaming"))


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    # Windows has no native socket pair: socket.socketpair() makes one by connecting two
    # sockets over 127.0.0.1, and every asyncio event loop makes such a pair when it starts.
    # That connection stays inside the process, so it is let through, in the thread that
    # makes the pair and only while it does; every other connection is refused.
    real_connect = socket.socket.connect
    real_socketpair = socket.socketpair
    pairing = threading.local()

    def refuse(self: socket.socket, address: Any) -> None:
        if getattr(pairing, "active", False):
            return real_connect(self, address)
        raise AssertionError(f"a test tried to open a network connection to {address!r}")

    def socketpair(*args: Any, **kwargs: Any) -> tuple[socket.socket, socket.socket]:
        pairing.active = True
        try:
            return real_socketpair(*args, **kwargs)
        finally:
            pairing.active = False

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "socketpair", socketpair)


@pytest.fixture
async def api() -> AsyncIterator[Callable[..., FakeAnthropic]]:
    """Builds fake APIs and closes the SDK clients they handed out."""
    made: list[FakeAnthropic] = []

    def make(*script: Any) -> FakeAnthropic:
        fake = FakeAnthropic(*script)
        made.append(fake)
        return fake

    yield make
    for fake in made:
        await fake.close()


SYSTEM = "You operate lab hardware through tools."
READ_SCHEMA = {
    "type": "object",
    "properties": {"device_id": {"type": "string"}, "properties": {"type": "array"}},
    "required": ["device_id"],
    "additionalProperties": False,
}
COMMAND_SCHEMA = {
    "type": "object",
    "properties": {
        "device_id": {"type": "string"},
        "command": {"type": "string"},
        "params": {"type": "object"},
    },
    "required": ["device_id", "command"],
    "additionalProperties": False,
}
SPECS = [  # deliberately not sorted: the backend sorts by name so that the cached prefix is stable
    ToolSpec(
        "read_properties", "Read properties", "Read properties of a device.", READ_SCHEMA, read_only=True
    ),
    ToolSpec("execute_command", "Execute a command", "Run one command on one device.", COMMAND_SCHEMA),
]
SIGN_IN = "Run `ant auth login` (browser sign-in to the Claude Console), or set ANTHROPIC_API_KEY."


class Sink:
    """Records what a front end would have been shown."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    def text(self, delta: str) -> None:
        self.events.append(("text", delta))

    def thinking(self, delta: str) -> None:
        self.events.append(("thinking", delta))

    def discard(self, reason: str) -> None:
        self.events.append(("discard", reason))

    def joined(self, kind: str) -> str:
        return "".join(value for name, value in self.events if name == kind)


async def started(fake: FakeAnthropic, *, client: Any = None, **options: Any) -> AnthropicBackend:
    options.setdefault("fallbacks", "off")
    backend = AnthropicBackend(client=client or fake.client(), **options)
    await backend.start(system=SYSTEM, tools=SPECS)
    return backend


async def ask(backend: AnthropicBackend, question: str, sink: Sink | None = None) -> Any:
    backend.add_user_text(question)
    return await backend.generate(sink)


def roles(backend: AnthropicBackend) -> list[str]:
    return [message["role"] for message in backend.history()]


def sent(fake: FakeAnthropic, index: int = -1) -> list[dict[str, Any]]:
    """The ``messages`` of one recorded request."""
    messages = fake.requests[index].body["messages"]
    assert isinstance(messages, list)
    return messages


READ_1 = tool_use("toolu_01A", "read_properties", {"device_id": "balance-1", "properties": ["mass_g"]})
READ_2 = tool_use("toolu_01B", "read_properties", {"device_id": "balance-2"})
TURN_1 = [thinking("Read both balances before answering."), text("Checking both balances."), READ_1, READ_2]
DISPENSE = {"device_id": "pump-1", "command": "dispense", "params": {"volume_ul": 1500}}
# The model was cut off inside the number: 15 instead of 1500.  The SDK's tolerant parser makes a
# complete-looking object of it.
CUT_TOOL = tool_use(
    "toolu_1",
    "execute_command",
    {},
    raw_json='{"device_id": "pump-1", "command": "dispense", "params": {"volume_ul": 15',
)
REFUSED = {"type": "refusal", "category": "bio", "explanation": "Declined."}


# -- the request, and one complete exchange ----------------------------------------------------------


async def test_a_tool_round_trip_through_the_real_streaming_path(api: Callable[..., FakeAnthropic]) -> None:
    fake = api(stream_body(TURN_1, stop_reason="tool_use"), stream_body([text("balance-1 reads 12.5 g.")]))
    backend, sink = await started(fake), Sink()
    assert backend.name == "anthropic" and backend.model == "claude-opus-5-5"

    reply = await ask(backend, "What do the balances read?", sink)

    assert reply.stop == "tool_calls" and reply.text == "Checking both balances."
    assert reply.tool_calls == [
        ToolCall("toolu_01A", "read_properties", {"device_id": "balance-1", "properties": ["mass_g"]}),
        ToolCall("toolu_01B", "read_properties", {"device_id": "balance-2"}),
    ]
    assert backend.pending_tool_calls() == reply.tool_calls
    assert reply.model == "claude-opus-5-5"
    assert reply.usage == {
        "input_tokens": 1200,
        "output_tokens": 87,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
    }
    # The reply reached the front end while it streamed.
    assert sink.joined("thinking") == "Read both balances before answering."
    assert sink.joined("text") == "Checking both balances." and len(sink.events) > 4

    failed = '{"error":{"code":"communication_error","message":"no reply"}}'
    backend.add_tool_results(
        [ToolOutcome("toolu_01B", failed, is_error=True), ToolOutcome("toolu_01A", '{"mass_g":12.5}')]
    )
    assert backend.pending_tool_calls() == []
    reply = await backend.generate(sink)

    assert reply.stop == "end" and reply.text == "balance-1 reads 12.5 g." and reply.tool_calls == []
    assert sink.joined("text") == "Checking both balances.balance-1 reads 12.5 g."
    first, second = fake.requests
    assert (first.method, first.path) == ("POST", "/v1/messages")
    assert first.headers["authorization"] == "Bearer test-key" and "anthropic-beta" not in first.headers
    body = first.body
    assert body["model"] == "claude-opus-5-5" and body["max_tokens"] == 64000 and body["stream"] is True
    assert body["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert body["output_config"] == {"effort": "medium"}
    assert body["cache_control"] == {"type": "ephemeral"}
    assert body["system"] == [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}]
    assert [tool["name"] for tool in body["tools"]] == ["execute_command", "read_properties"]  # sorted
    assert body["tools"][1] == {
        "name": "read_properties",
        "description": "Read properties of a device.",
        "input_schema": READ_SCHEMA,
    }
    assert not any("eager_input_streaming" in tool or "strict" in tool for tool in body["tools"])
    assert not {"temperature", "top_p", "top_k", "tool_choice", "fallbacks", "betas"} & set(body)
    assert body["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "What do the balances read?"}]}
    ]

    # Request 2: the same prefix, the assistant turn echoed unchanged, ALL results in ONE user message.
    assert (
        json.dumps(second.body["tools"]) == json.dumps(body["tools"])
        and second.body["system"] == body["system"]
    )
    messages = second.body["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user"] and messages[0] == body["messages"][
        0
    ]
    assert messages[1]["content"] == [
        {
            "type": "thinking",
            "thinking": "Read both balances before answering.",
            "signature": "ZmFrZS1zaWduYXR1cmU=",
        },
        {"type": "text", "text": "Checking both balances."},
        {
            "type": "tool_use",
            "id": "toolu_01A",
            "name": "read_properties",
            "input": {"device_id": "balance-1", "properties": ["mass_g"]},
        },
        {
            "type": "tool_use",
            "id": "toolu_01B",
            "name": "read_properties",
            "input": {"device_id": "balance-2"},
        },
    ]
    assert messages[2]["content"] == [  # in the order of the calls, whatever order they were handed in
        {"type": "tool_result", "tool_use_id": "toolu_01A", "content": '{"mass_g":12.5}'},
        {"type": "tool_result", "tool_use_id": "toolu_01B", "content": failed, "is_error": True},
    ]
    assert roles(backend) == ["user", "assistant", "user", "assistant"]
    json.dumps(backend.history())  # a plain copy, for a debugger or a test


async def test_options_reach_the_request(api: Callable[..., FakeAnthropic]) -> None:
    fake = api(stream_body([text("ok")]))
    backend = await started(
        fake,
        model="claude-sonnet-5",
        max_tokens=2048,
        effort="high",
        cache_ttl="1h",
        thinking_display="omitted",
    )

    reply = await ask(backend, "hi")

    body = fake.requests[0].body
    assert reply.stop == "end" and backend.model == "claude-sonnet-5"
    assert (body["model"], body["max_tokens"], body["output_config"]) == (
        "claude-sonnet-5",
        2048,
        {"effort": "high"},
    )
    assert body["thinking"] == {"type": "adaptive", "display": "omitted"}
    # The one-hour lifetime goes on both cache breakpoints.
    assert body["cache_control"] == body["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}


@pytest.mark.parametrize(
    "options",
    [
        {"model": ""},
        {"max_tokens": 0},
        {"effort": ""},
        {"cache_ttl": "2h"},
        {"fallbacks": "sometimes"},
        {"fallbacks": "retry"},  # needs the model to retry on
        {"thinking_display": "loud"},
    ],
)
def test_options_are_checked_when_the_backend_is_built(options: dict[str, Any]) -> None:
    with pytest.raises(ConfigurationError) as refused:
        AnthropicBackend(**options)
    assert refused.value.hint


async def test_the_moving_cache_breakpoint_is_set_by_hand_where_the_top_level_field_is_not_accepted(
    api: Callable[..., FakeAnthropic],
) -> None:
    fake = api(
        stream_body(TURN_1, stop_reason="tool_use"),
        stream_body([text("balance-2 is offline.")]),
        stream_body([text("Still open.")]),
    )
    backend = await started(fake, auto_cache=False, cache_ttl="1h")
    await ask(backend, "What do the balances read?")
    backend.add_tool_results([ToolOutcome("toolu_01A", "{}"), ToolOutcome("toolu_01B", "{}", is_error=True)])
    await backend.generate()
    backend.add_note("Operator event: door interlock open.")
    await ask(backend, "And the door?")

    marker = {"type": "ephemeral", "ttl": "1h"}
    where = []  # per request: (message index, block index) of every marked message block
    for request in fake.requests:
        assert "cache_control" not in request.body and request.body["system"][0]["cache_control"] == marker
        blocks = [
            (m, b, block)
            for m, message in enumerate(request.body["messages"])
            if isinstance(message["content"], list)
            for b, block in enumerate(message["content"])
        ]
        where.append([(m, b) for m, b, block in blocks if block.get("cache_control") == marker])
        assert not any("cache_control" in block for m, b, block in blocks if (m, b) not in where[-1])
    # One marker per request, on the last block of the last user turn: the question, the second
    # tool result, the new question.
    assert where == [[(0, 0)], [(2, 1)], [(4, 0)]]
    last = sent(fake, 2)
    assert [m["role"] for m in last] == ["user", "assistant", "user", "assistant", "user", "system"]
    assert last[0] == {"role": "user", "content": [{"type": "text", "text": "What do the balances read?"}]}
    assert "cache_control" not in json.dumps(backend.history())  # the stored history never carries a marker


# -- stop reasons: nothing is handed out, nothing is kept, unless the reply completed ------------------


@pytest.mark.parametrize(
    ("body", "stop", "discarded"),
    [
        (stream_body([text("Dispensing."), CUT_TOOL], stop_reason="max_tokens"), "max_tokens", "max_tokens"),
        (
            stream_body([text("Dispensing."), CUT_TOOL], stop_reason="model_context_window_exceeded"),
            "context_full",
            "model_context_window_exceeded",
        ),
        # The stream ends without an error, in the middle of the tool input ...
        (
            b"".join(stream_events([text("Dispensing."), {**CUT_TOOL, "_open": True}])),
            "error",
            "incomplete_stream",
        ),
        # ... or after a complete tool call, but before the message said how it stopped.
        (
            stream_body(
                [text("Dispensing."), tool_use("toolu_1", "execute_command", DISPENSE)], finish=False
            ),
            "error",
            "incomplete_stream",
        ),
        # A stop reason this version does not know.
        (
            stream_body(
                [text("Dispensing."), tool_use("toolu_1", "execute_command", DISPENSE)],
                stop_reason="quantum_flux",
            ),
            "error",
            "quantum_flux",
        ),
        # Tool calls in a reply that did not stop for them.
        (
            stream_body([text("Dispensing."), tool_use("toolu_1", "execute_command", DISPENSE)]),
            "error",
            "inconsistent_reply",
        ),
    ],
)
async def test_a_reply_that_did_not_complete_hands_out_no_tool_calls_and_leaves_the_history_alone(
    api: Callable[..., FakeAnthropic], body: bytes, stop: str, discarded: str
) -> None:
    fake = api(body, stream_body([text("Nothing was dispensed.")]))
    backend, sink = await started(fake), Sink()

    reply = await ask(backend, "Dispense 1.5 mL from pump-1.", sink)

    assert reply.stop == stop and reply.detail
    assert reply.tool_calls == [] and backend.pending_tool_calls() == []
    assert sink.joined("text") == "Dispensing." and sink.events[-1] == ("discard", discarded)
    assert roles(backend) == ["user"]  # nothing of the unusable reply entered the history ...

    retried = await backend.generate(sink)  # ... so the same request can simply be made again

    assert retried.stop == "end" and retried.text == "Nothing was dispensed."
    assert sent(fake, 1) == sent(fake, 0)
    assert roles(backend) == ["user", "assistant"]


async def test_a_stop_sequence_ends_a_reply_like_any_other(api: Callable[..., FakeAnthropic]) -> None:
    fake = api(stream_body([text("Done.")], stop_reason="stop_sequence"))
    reply = await ask(await started(fake), "go")
    assert (reply.stop, reply.text) == ("end", "Done.")


async def test_a_reply_that_stopped_before_anything_was_shown_discards_nothing(
    api: Callable[..., FakeAnthropic],
) -> None:
    fake = api(stream_body([tool_use("toolu_1", "execute_command", DISPENSE)], finish=False))
    backend, sink = await started(fake), Sink()

    reply = await ask(backend, "Dispense.", sink)

    assert reply.stop == "error" and "cut off" in reply.detail
    assert sink.events == []  # there is nothing on the screen to take back


async def test_a_paused_reply_is_continued_inside_the_backend(api: Callable[..., FakeAnthropic]) -> None:
    fake = api(stream_body([text("Let me ")], stop_reason="pause_turn"), stream_body([text("think.")]))
    backend = await started(fake)

    reply = await ask(backend, "go")

    assert (reply.stop, reply.text) == ("end", "Let me think.")
    assert [m["role"] for m in sent(fake, 1)] == ["user", "assistant"]  # resent as it is, nothing in between
    assert reply.usage["input_tokens"] == 2400 and reply.usage["output_tokens"] == 174  # both responses
    assert roles(backend) == ["user", "assistant", "assistant"]


async def test_a_reply_that_keeps_pausing_ends_as_an_error_and_can_be_resumed(
    api: Callable[..., FakeAnthropic],
) -> None:
    pause = stream_body([text("...")], stop_reason="pause_turn")
    fake = api(*[pause] * 6, stream_body([text("Here.")]))
    backend = await started(fake)

    reply = await ask(backend, "go")

    assert reply.stop == "error" and "paused" in reply.detail and len(fake.requests) == 6
    assert (
        await backend.generate()
    ).text == "Here."  # the paused reply is on the record: it continues from there


# -- refusals ----------------------------------------------------------------------------------------


async def test_a_refused_message_is_taken_back(
    api: Callable[..., FakeAnthropic], caplog: pytest.LogCaptureFixture
) -> None:
    refusal = stream_body([text("I")], stop_reason="refusal", stop_details=REFUSED)
    fake = api(refusal, stream_body([text("ok")]))
    backend, sink = await started(fake), Sink()
    caplog.set_level("INFO", logger="labmux.agent.anthropic")

    reply = await ask(backend, "first try", sink)

    assert reply.stop == "refusal" and reply.tool_calls == []
    assert reply.detail.startswith("Declined.") and "taken out of the conversation" in reply.detail
    assert sink.events[-1] == ("discard", "refusal")
    assert backend.history() == []  # otherwise every later request would carry the declined text again
    assert "bio" in caplog.text and "first try" not in caplog.text  # the category is logged, the text is not
    with pytest.raises(BackendUsageError):
        await backend.generate()  # there is nothing to answer any more

    assert (await ask(backend, "second try")).stop == "end"
    assert sent(fake, 1) == [{"role": "user", "content": [{"type": "text", "text": "second try"}]}]


async def test_a_refusal_without_an_explanation_says_so(api: Callable[..., FakeAnthropic]) -> None:
    details = {"type": "refusal", "category": None, "explanation": None}
    fake = api(
        stream_body([], stop_reason="refusal", stop_details=details), stream_body([], stop_reason="refusal")
    )
    backend, sink = await started(fake), Sink()

    for _ in range(2):  # with empty stop details, and with none at all
        reply = await ask(backend, "hm", sink)
        assert reply.stop == "refusal" and "no explanation" in reply.detail
    assert sink.events == []


async def test_a_refusal_after_tools_ran_keeps_the_record(api: Callable[..., FakeAnthropic]) -> None:
    quiet = {"type": "refusal", "category": None, "explanation": None}
    fake = api(
        stream_body([READ_1], stop_reason="tool_use"),
        stream_body([text("The")], stop_reason="refusal", stop_details=quiet),
        stream_body([text("No")], stop_reason="refusal", stop_details=quiet),
        stream_body([text("12.5 g")]),
    )
    backend = await started(fake)
    await ask(backend, "mass?")
    backend.add_tool_results([ToolOutcome("toolu_01A", '{"mass_g":12.5}')])

    assert (await backend.generate()).stop == "refusal"
    assert roles(backend) == ["user", "assistant", "user"]  # what ran stays on the record

    refused_again = await ask(backend, "just the number please")
    assert refused_again.stop == "refusal"
    last = sent(fake, 2)[-1]
    assert [block["type"] for block in last["content"]] == [
        "tool_result",
        "text",
    ]  # results first, text after
    # The new text is taken back; the tool results are not.
    assert [block["type"] for block in backend.history()[-1]["content"]] == ["tool_result"]

    assert (await ask(backend, "the mass in grams")).stop == "end"
    assert [block.get("text") for block in sent(fake, 3)[-1]["content"]] == [None, "the mass in grams"]


async def test_an_empty_reply_keeps_nothing_and_the_note_that_went_with_it_stays_queued(
    api: Callable[..., FakeAnthropic],
) -> None:
    fake = api(
        stream_body([READ_1], stop_reason="tool_use"),
        stream_body([]),  # a documented corner: the model ends its turn with no content at all
        stream_body([text("12.5 g")]),
    )
    backend = await started(fake)
    await ask(backend, "mass?")
    backend.add_note("Operator event: door interlock open.")
    backend.add_tool_results([ToolOutcome("toolu_01A", '{"mass_g":12.5}')])

    reply = await backend.generate()

    assert reply.stop == "end" and reply.text == "" and "without saying anything" in reply.detail
    assert roles(backend) == ["user", "assistant", "user"]  # no empty assistant message
    assert (await ask(backend, "and in words?")).stop == "end"
    assert [m["role"] for m in sent(fake, 2)] == ["user", "assistant", "user", "system"]
    assert [block["type"] for block in sent(fake, 2)[2]["content"]] == ["tool_result", "text"]
    assert roles(backend) == ["user", "assistant", "user", "system", "assistant"]


# -- tool input that cannot be trusted -----------------------------------------------------------------


UNPARSEABLE = tool_use("toolu_1", "read_properties", {}, raw_json='{"device_id": balance-1}')
GOOD = stream_body(
    [tool_use("toolu_2", "read_properties", {"device_id": "balance-1"})], stop_reason="tool_use"
)


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        (stream_body([text("Reading."), UNPARSEABLE], stop_reason="tool_use"), "unparseable_tool_input"),
        # Cut-off JSON that the SDK turned into a complete-looking object: volume 15 instead of 1500.
        (stream_body([text("Reading."), CUT_TOOL], stop_reason="tool_use"), "damaged_tool_input"),
        # Input that is JSON, but not an object.
        (
            stream_body(
                [text("Reading."), tool_use("toolu_1", "read_properties", {}, raw_json='["balance-1"]')],
                stop_reason="tool_use",
            ),
            "damaged_tool_input",
        ),
        # Two calls under one id: no result could be matched to them.
        (
            stream_body(
                [
                    text("Reading."),
                    tool_use("toolu_1", "read_properties", {}),
                    tool_use("toolu_1", "read_properties", {}),
                ],
                stop_reason="tool_use",
            ),
            "damaged_tool_input",
        ),
    ],
)
async def test_tool_input_that_cannot_be_trusted_is_never_handed_out(
    api: Callable[..., FakeAnthropic], bad: bytes, reason: str
) -> None:
    fake = api(bad, GOOD)
    backend, sink = await started(fake), Sink()

    reply = await ask(backend, "mass?", sink)

    # The model was asked again, with the same request, and the second answer was used.
    assert reply.stop == "tool_calls" and [call.id for call in reply.tool_calls] == ["toolu_2"]
    assert ("discard", reason) in sink.events and reply.text == ""
    assert len(fake.requests) == 2 and fake.requests[0].body == fake.requests[1].body
    # The discarded attempt was paid for too.  Its output count is the last thing a response
    # reports: a stream the SDK gave up on had only reported what it began with (1 token).
    assert reply.usage["input_tokens"] == 2400
    assert reply.usage["output_tokens"] == (88 if reason == "unparseable_tool_input" else 174)

    fake = api(bad, bad, bad, GOOD)  # it keeps happening: give up, having run nothing
    backend = await started(fake)

    reply = await ask(backend, "mass?")

    assert reply.stop == "error" and "tool input" in reply.detail and len(fake.requests) == 3
    assert reply.tool_calls == [] and backend.pending_tool_calls() == [] and roles(backend) == ["user"]
    assert (await backend.generate()).stop == "tool_calls"  # and asking again is possible


@pytest.mark.parametrize(
    ("raw", "arguments"),
    [
        ('{"reason": "the plate is smo', {}),  # cut off inside the reason
        ('"smoke"', {}),  # JSON, but not an object
        ('{"reason": "smoke"}', {"reason": "smoke"}),  # intact; the damage is in the other call
    ],
)
async def test_damaged_tool_input_does_not_hold_back_a_request_to_stop(
    api: Callable[..., FakeAnthropic], raw: str, arguments: dict[str, Any]
) -> None:
    stop = tool_use("toolu_2", "emergency_stop", {}, raw_json=raw)
    fake = api(
        stream_body([text("Stopping."), CUT_TOOL, stop], stop_reason="tool_use"),
        stream_body([text("The lab is stopped.")]),
    )
    backend, sink = await started(fake), Sink()

    reply = await ask(backend, "It is smoking!", sink)

    # The reply is not thrown away and asked for again: the stop is handed out at once, as far
    # as it could be read (the toolset carries it out in any shape) ...
    assert reply.stop == "tool_calls" and len(fake.requests) == 1
    assert reply.tool_calls == [ToolCall("toolu_2", "emergency_stop", arguments)]
    assert backend.pending_tool_calls() == reply.tool_calls
    assert sink.events and not any(kind == "discard" for kind, _ in sink.events)

    # ... and the call that was cut off inside its volume is never handed out: the backend
    # answers it itself, so the history stays one the API accepts.
    stopped = '{"emergency_stop":{"engaged":true}}'
    backend.add_tool_results([ToolOutcome("toolu_2", stopped)])
    assert (await backend.generate()).stop == "end"
    assistant, results = sent(fake, 1)[1:]
    assert [block["type"] for block in assistant["content"]] == ["text", "tool_use", "tool_use"]
    assert all(isinstance(block["input"], dict) for block in assistant["content"][1:])
    not_run, carried_out = results["content"]
    assert not_run["tool_use_id"] == "toolu_1" and not_run["is_error"] is True
    assert json.loads(not_run["content"])["error"]["code"] == "not_run"
    assert carried_out == {"type": "tool_result", "tool_use_id": "toolu_2", "content": stopped}
    assert roles(backend) == ["user", "assistant", "user", "assistant"]


async def test_a_request_to_stop_one_device_is_handed_out_as_far_as_it_could_be_read(
    api: Callable[..., FakeAnthropic],
) -> None:
    cut = tool_use("toolu_1", "stop_device", {}, raw_json='{"device_id": "hs_1", "reason": "it sha')
    fake = api(stream_body([cut], stop_reason="tool_use"))

    reply = await ask(await started(fake), "Stop the shaker!")

    assert reply.tool_calls == [ToolCall("toolu_1", "stop_device", {"device_id": "hs_1"})]
    assert len(fake.requests) == 1


async def test_a_stream_that_ends_before_it_began_is_a_reply_that_was_cut_off(
    api: Callable[..., FakeAnthropic],
) -> None:
    fake = api(b"", stream_body([text("ok")]))  # a proxy closed the connection without a word
    backend, sink = await started(fake), Sink()

    reply = await ask(backend, "hi", sink)

    assert reply.stop == "error" and "cut off" in reply.detail and reply.usage == {}
    assert sink.events == [] and roles(backend) == ["user"]
    assert (await backend.generate()).stop == "end"


async def test_a_corrupt_stream_frame_is_treated_the_same_way(api: Callable[..., FakeAnthropic]) -> None:
    frames = stream_events([text("12.5 g")])
    corrupt = (
        frames[0] + b'event: content_block_delta\ndata: {"type":"content_block_del\n\n' + b"".join(frames[1:])
    )
    fake = api(corrupt, stream_body([text("12.5 g")]))

    reply = await ask(await started(fake), "mass?")

    assert (reply.stop, reply.text) == ("end", "12.5 g") and len(fake.requests) == 2


async def test_an_error_in_the_front_end_is_not_mistaken_for_a_bad_reply(
    api: Callable[..., FakeAnthropic],
) -> None:
    class BrokenSink(Sink):
        def text(self, delta: str) -> None:
            raise ValueError("bug in the front end")

    fake = api(stream_body([text("12.5 g")]), stream_body([text("12.5 g")]))
    backend = await started(fake)

    with pytest.raises(ValueError, match="bug in the front end"):  # not swallowed, and not asked again
        await ask(backend, "mass?", BrokenSink())

    assert len(fake.requests) == 1 and roles(backend) == ["user"]
    assert (await backend.generate()).stop == "end"  # the backend itself is intact


# -- notes: what the model should know and the user did not type ---------------------------------------


async def test_a_note_is_sent_as_a_system_message_right_after_the_tool_results(
    api: Callable[..., FakeAnthropic],
) -> None:
    fake = api(
        stream_body(
            [tool_use("toolu_1", "execute_command", {"device_id": "arm-1", "command": "home"})],
            stop_reason="tool_use",
        ),
        stream_body([text("The arm is stopped; I will not move it.")]),
        stream_body([text("Yes.")]),
    )
    backend = await started(fake)
    await ask(backend, "Home the arm.")
    backend.add_note("Operator event: the emergency stop was engaged at 14:02:11.")
    backend.add_note("All motion is halted.")
    backend.add_tool_results([ToolOutcome("toolu_1", '{"status":"cancelled"}')])

    await backend.generate()

    messages = sent(fake, 1)
    assert [m["role"] for m in messages] == [
        "user",
        "assistant",
        "user",
        "system",
    ]  # legal: follows a user turn
    assert messages[3] == {
        "role": "system",
        "content": "Operator event: the emergency stop was engaged at 14:02:11.\nAll motion is halted.",
    }
    assert "system" not in [m["role"] for m in sent(fake, 0)]
    assert roles(backend) == ["user", "assistant", "user", "system", "assistant"]

    await ask(backend, "Is it still stopped?")  # sent once: later requests carry it unchanged, in its place

    assert sent(fake, 2)[:4] == messages
    assert [m["role"] for m in sent(fake, 2)] == ["user", "assistant", "user", "system", "assistant", "user"]


async def test_notes_ride_in_the_user_turn_where_system_messages_are_not_accepted(
    api: Callable[..., FakeAnthropic],
) -> None:
    fake = api(
        stream_body([READ_1], stop_reason="tool_use"), stream_body([text("The door is open; stopping here.")])
    )
    backend = await started(fake, system_notes=False)
    reminder = {
        "type": "text",
        "text": "<system-reminder>\nOperator event: door interlock open.\n</system-reminder>",
    }

    backend.add_note("Operator event: door interlock open.")
    await ask(backend, "mass of balance-1?")
    backend.add_tool_results([ToolOutcome("toolu_01A", '{"mass_g":12.5}')])
    await backend.generate()

    first, second = sent(fake, 0), sent(fake, 1)
    assert first == [{"role": "user", "content": [{"type": "text", "text": "mass of balance-1?"}, reminder]}]
    assert second[:1] == first and [m["role"] for m in second] == [
        "user",
        "assistant",
        "user",
    ]  # never edited
    assert [block["type"] for block in second[2]["content"]] == ["tool_result"]

    backend.add_note("Operator event: door interlock closed.")  # while idle: goes out with the next user turn
    fake.script.append(stream_body([text("ok")]))
    await ask(backend, "continue")
    assert [block["type"] for block in sent(fake, 2)[-1]["content"]] == ["text", "text"]
    assert "system" not in [m["role"] for request in fake.requests for m in request.body["messages"]]


async def test_a_400_on_a_request_with_a_note_switches_to_the_user_turn_form_once(
    api: Callable[..., FakeAnthropic],
) -> None:
    rejected = error_response(400, "invalid_request_error", "role 'system' is not supported on this model")
    fake = api(rejected, stream_body([text("Stopping.")]))
    backend = await started(fake)
    backend.add_note("Operator event: the emergency stop is engaged.")

    reply = await ask(backend, "status?")

    assert reply.stop == "end" and backend.system_notes is False
    first, second = sent(fake, 0), sent(fake, 1)
    assert [m["role"] for m in first] == ["user", "system"] and [m["role"] for m in second] == ["user"]
    assert second[0]["content"][-1]["text"] == (
        "<system-reminder>\nOperator event: the emergency stop is engaged.\n</system-reminder>"
    )

    # No note attached, and no plainer form of the request is accepted either: the first rejection is reported.
    fake = api(
        error_response(400, "invalid_request_error", "tools.0.input_schema: invalid"),
        error_response(400, "invalid_request_error", "still invalid"),
        error_response(400, "invalid_request_error", "and again"),
    )
    reply = await ask(await started(fake), "status?")

    assert reply.stop == "error" and len(fake.requests) == 3
    assert reply.detail == "The API rejected the request: tools.0.input_schema: invalid"


async def test_a_first_request_the_api_rejects_is_sent_again_in_a_plainer_form(
    api: Callable[..., FakeAnthropic],
) -> None:
    rejected = error_response(400, "invalid_request_error", "fallbacks: Extra inputs are not permitted")
    fake = api(rejected, stream_body([text("Eleven instruments.")]))
    backend = await started(fake, fallbacks="server")

    reply = await ask(backend, "What is on the bench?")

    assert reply.stop == "end" and reply.text == "Eleven instruments."
    first, second = fake.requests[0].body, fake.requests[1].body
    assert first.get("fallbacks") == "default" and "cache_control" in first
    assert "fallbacks" not in second and "cache_control" not in second  # the newest parts are given up first
    assert second["thinking"] == first["thinking"] and second["output_config"] == first["output_config"]
    assert second["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}  # set by hand now
    assert (backend.fallbacks, backend.auto_cache, backend.system_notes) == ("off", False, False)

    fake.script.append(stream_body([text("ok")]))
    await ask(backend, "and now?")  # the backend stays in the form that was accepted
    assert "fallbacks" not in fake.requests[2].body and "cache_control" not in fake.requests[2].body


async def test_the_plainest_form_has_no_thinking_no_effort_and_no_cache_marker(
    api: Callable[..., FakeAnthropic],
) -> None:
    no = error_response(400, "invalid_request_error", "thinking: adaptive is not supported on this model")
    fake = api(no, no, stream_body([text("ok")]))
    backend = await started(fake)

    reply = await ask(backend, "hi")

    assert reply.stop == "end" and len(fake.requests) == 3
    plain = fake.requests[2].body
    assert "thinking" not in plain and "output_config" not in plain and "cache_control" not in plain
    assert "cache_control" not in json.dumps(plain)
    assert (
        plain["system"] == [{"type": "text", "text": SYSTEM}]
        and plain["tools"] == fake.requests[0].body["tools"]
    )


async def test_a_400_after_a_request_was_accepted_is_reported_as_it_is(
    api: Callable[..., FakeAnthropic],
) -> None:
    fake = api(
        stream_body([text("ok")]),
        error_response(400, "invalid_request_error", "messages.2: something is wrong"),
    )
    backend = await started(fake)
    await ask(backend, "hi")

    reply = await ask(backend, "again")

    assert reply.stop == "error" and len(fake.requests) == 2  # the form worked before: not what this is about
    assert reply.detail == "The API rejected the request: messages.2: something is wrong"
    assert backend.auto_cache is True


# -- refusal fallbacks ---------------------------------------------------------------------------------


async def test_on_the_claude_api_the_server_is_asked_to_retry_refusals_unless_told_otherwise(
    api: Callable[..., FakeAnthropic],
) -> None:
    fake = api(stream_body([text("ok")]))
    backend = AnthropicBackend(client=fake.client())  # no ``fallbacks`` given
    await backend.start(system=SYSTEM, tools=SPECS)

    await ask(backend, "hi")

    request = fake.requests[0]
    assert backend.fallbacks == "server" and request.path == "/v1/messages"
    assert request.headers["anthropic-beta"] == "server-side-fallback-2026-07-01"
    assert request.body["fallbacks"] == "default" and "betas" not in request.body

    other = AnthropicBackend(client=SimpleNamespace())  # some other platform's client: nothing is assumed
    await other.start(system=SYSTEM, tools=SPECS)
    assert other.fallbacks == "off"


async def test_a_reply_that_was_taken_over_by_another_model_keeps_only_what_that_model_said(
    api: Callable[..., FakeAnthropic],
) -> None:
    iterations = [
        {"type": "message", "model": "claude-opus-5-5", "input_tokens": 1200, "output_tokens": 40},
        {"type": "fallback_message", "model": "claude-opus-4-8", "input_tokens": 1240, "output_tokens": 60},
    ]
    served = [
        thinking("declining model's reasoning"),
        text("I will prime the pump first."),
        tool_use(
            "toolu_old", "execute_command", {"device_id": "pump-1", "command": "prime"}
        ),  # declined model
        fallback("claude-opus-5-5", "claude-opus-4-8", "bio"),
        text("Continuing: reading the balance."),
        tool_use("toolu_new", "read_properties", {"device_id": "balance-1"}),
    ]
    fake = api(
        stream_body(
            served, stop_reason="tool_use", final_usage={"iterations": iterations}, model="claude-opus-4-8"
        ),
        stream_body([text("12.5 g")], model="claude-opus-4-8"),
    )
    backend = await started(fake, fallbacks="server")

    reply = await ask(backend, "Prime the pump, then read the balance.")

    # The call the declining model made before the hand-over is not handed out, and never answered.
    assert [call.id for call in reply.tool_calls] == ["toolu_new"] and reply.model == "claude-opus-4-8"
    assert backend.pending_tool_calls() == reply.tool_calls
    assert reply.text == "I will prime the pump first.Continuing: reading the balance."
    assert reply.usage["input_tokens"] == 1200  # nested per-model figures are not added on top
    backend.add_tool_results([ToolOutcome("toolu_new", '{"mass_g":12.5}')])
    await backend.generate()
    echoed = sent(fake, 1)[1]["content"]
    assert [block["type"] for block in echoed] == ["text", "fallback", "text", "tool_use"]
    assert echoed[1] == {
        "type": "fallback",
        "from": {"model": "claude-opus-5-5"},
        "to": {"model": "claude-opus-4-8"},
        "trigger": {"type": "refusal", "category": "bio"},
    }
    assert [r["tool_use_id"] for r in sent(fake, 1)[2]["content"]] == ["toolu_new"]


async def test_retry_mode_resends_a_declined_request_on_the_other_model_and_stays_on_it(
    api: Callable[..., FakeAnthropic],
) -> None:
    quiet = {"type": "refusal", "category": "bio", "explanation": None}
    refusal = stream_body([text("I")], stop_reason="refusal", stop_details=quiet)
    fake = api(
        refusal,
        stream_body([text("12.5 g")], model="claude-opus-4-8"),
        stream_body([text("ok")], model="claude-opus-4-8"),
        refusal,
    )
    backend, sink = await started(fake, fallbacks="retry", retry_model="claude-opus-4-8"), Sink()

    reply = await ask(backend, "mass?", sink)

    assert (reply.stop, reply.model, reply.text) == ("end", "claude-opus-4-8", "12.5 g")
    assert ("discard", "refusal") in sink.events and backend.model == "claude-opus-4-8"
    assert sent(fake, 0) == sent(fake, 1)  # re-sent as it was
    assert reply.usage["output_tokens"] == 174
    await ask(backend, "thanks")
    assert [request.body["model"] for request in fake.requests] == [
        "claude-opus-5-5",
        "claude-opus-4-8",
        "claude-opus-4-8",
    ]
    again = await ask(backend, "again")  # the other model declines too: no loop
    assert again.stop == "refusal" and len(fake.requests) == 4


async def test_the_retry_model_is_a_backstop_for_a_refusal_the_server_hands_back(
    api: Callable[..., FakeAnthropic],
) -> None:
    # A documented gap: a decline that fires while a tool_use block is open is returned, not retried.
    quiet = {"type": "refusal", "category": "bio", "explanation": None}
    open_tool = b"".join(stream_events([text("Priming."), {**CUT_TOOL, "_open": True}])) + b"".join(
        stream_events([], stop_reason="refusal", stop_details=quiet)[-2:]
    )
    fake = api(open_tool, stream_body([text("Done.")], model="claude-opus-4-8"))
    backend = await started(fake, fallbacks="server", retry_model="claude-opus-4-8")

    reply = await ask(backend, "Prime pump-1.")

    assert (reply.stop, reply.model) == ("end", "claude-opus-4-8") and backend.pending_tool_calls() == []
    declined, resent = fake.requests
    assert [request.body["model"] for request in fake.requests] == ["claude-opus-5-5", "claude-opus-4-8"]
    assert resent.body["messages"] == declined.body["messages"] and resent.body["fallbacks"] == "default"
    assert resent.headers["anthropic-beta"] == "server-side-fallback-2026-07-01"


async def test_refusal_fallbacks_through_the_sdks_middleware(api: Callable[..., FakeAnthropic]) -> None:
    """The path for platforms without server-side fallbacks: the SDK re-sends a declined request itself."""
    declined = stream_body(
        [], stop_reason="refusal", stop_details={**REFUSED, "fallback_credit_token": "fct_test"}
    )
    fake = api(
        declined,
        stream_body(
            [tool_use("toolu_1", "read_properties", {"device_id": "balance-1"})],
            stop_reason="tool_use",
            model="claude-opus-4-8",
        ),
        stream_body([text("12.5 g")], model="claude-opus-4-8"),
    )
    middleware = anthropic.BetaRefusalFallbackMiddleware([{"model": "claude-opus-4-8"}])
    backend = await started(fake, client=fake.client(middleware=[middleware]), fallbacks="client")

    reply = await ask(backend, "mass of balance-1?")

    assert reply.stop == "tool_calls" and reply.model == "claude-opus-4-8"
    backend.add_tool_results([ToolOutcome("toolu_1", '{"mass_g":12.5}')])
    assert (await backend.generate()).text == "12.5 g"
    models = [request.body["model"] for request in fake.requests]
    assert models == [
        "claude-opus-5-5",
        "claude-opus-4-8",
        "claude-opus-4-8",
    ]  # pinned to the one that accepted
    assert "fallbacks" not in fake.requests[0].body
    assert [block["type"] for block in sent(fake, 2)[1]["content"]] == ["tool_use"]


# -- provider errors become replies --------------------------------------------------------------------


async def test_provider_errors_become_replies_and_the_same_request_can_be_made_again(
    api: Callable[..., FakeAnthropic],
) -> None:
    fake = api(
        error_response(529, "overloaded_error", "Overloaded"),
        b"".join(stream_events([text("Dispens")], finish=False))
        + error_event("overloaded_error", "Overloaded"),
        b"".join(stream_events([text("Dispens")], finish=False))
        + error_event("api_error", "Internal server error"),
        error_response(401, "authentication_error", "invalid x-api-key"),
        stream_body([text("Hello.")]),
    )
    backend, sink = await started(fake), Sink()

    overloaded = await ask(backend, "hi", sink)  # HTTP 529
    assert overloaded.stop == "error" and overloaded.detail.startswith("Claude is overloaded")
    assert "retry shortly" in overloaded.detail and sink.events == []
    in_stream = await backend.generate(sink)  # an ``error`` event in a stream that had begun
    assert in_stream.stop == "error" and in_stream.detail.startswith("Claude is overloaded")
    assert sink.events == [("text", "Dispens"), ("discard", "error")]
    other = await backend.generate(sink)
    assert other.detail == "Claude API error api_error: Internal server error"
    unauthorized = await backend.generate(sink)  # HTTP 401
    assert unauthorized.detail == f"Not signed in to the Claude API (invalid x-api-key). {SIGN_IN}"
    assert unauthorized.detail.index("ant auth login") < unauthorized.detail.index("ANTHROPIC_API_KEY")
    assert "test-key" not in "".join(reply.detail for reply in (overloaded, in_stream, other, unauthorized))

    assert roles(backend) == ["user"] and backend.pending_tool_calls() == []  # the history is as it was
    # A response that had begun was paid for as far as it got; one that never began reported nothing.
    assert overloaded.usage == {} and in_stream.usage["input_tokens"] == 1200
    assert (await backend.generate(sink)).stop == "end"
    assert [request.body["messages"] for request in fake.requests] == [sent(fake, 0)] * 5


@pytest.mark.parametrize(
    ("response", "stop", "detail"),
    [
        (
            error_response(402, "billing_error", "credit balance too low"),
            "error",
            "Billing problem on the Claude API account: credit balance too low",
        ),
        (
            error_response(403, "permission_error", "not allowed"),
            "error",
            "This credential may not use claude-opus-5-5: not allowed",
        ),
        (
            error_response(404, "not_found_error", "model: claude-opus-5-5"),
            "error",
            "Model 'claude-opus-5-5' was not found on this platform: model: claude-opus-5-5",
        ),
        (
            error_response(413, "request_too_large", "Request exceeds the maximum size"),
            "error",
            "The request is too large to send (Request exceeds the maximum size). Start a new conversation.",
        ),
        (
            error_response(
                429, "rate_limit_error", "spend cap", details={"error_code": "enforced_spend_limit_reached"}
            ),
            "error",
            "The organization's spend limit is reached: spend cap",
        ),
        (
            error_response(429, "rate_limit_error", "slow down"),
            "error",
            "Rate limited (request req_fake_error). Wait a moment, then retry.",
        ),
        (
            error_response(
                400, "invalid_request_error", "prompt is too long: 1200000 tokens > 1000000 maximum"
            ),
            "context_full",
            "The conversation no longer fits the model's context window "
            "(prompt is too long: 1200000 tokens > 1000000 maximum). Start a new conversation.",
        ),
        (
            error_response(500, "api_error", "Internal server error"),
            "error",
            "Claude API server error 500 (request req_fake_error). Retry shortly.",
        ),
        (
            httpx2.ReadTimeout("slow"),
            "error",
            "The request to Claude timed out. No new action was started; retry.",
        ),
        (
            httpx2.ConnectError("connection refused"),
            "error",
            "Could not reach the Claude API: Connection to 127.0.0.1:9 failed: connection refused",
        ),
    ],
)
async def test_each_kind_of_failure_says_what_to_do(
    api: Callable[..., FakeAnthropic], response: Any, stop: str, detail: str
) -> None:
    fake = api(response, stream_body([text("ok")]))
    backend = await started(fake)

    reply = await ask(backend, "hi")

    assert (reply.stop, reply.detail) == (stop, detail)
    assert reply.tool_calls == [] and roles(backend) == ["user"]
    assert (await backend.generate()).stop == "end"


async def test_a_connection_lost_in_the_middle_of_a_reply(api: Callable[..., FakeAnthropic]) -> None:
    frames = stream_events(
        [text("Dispensing now."), tool_use("toolu_1", "execute_command", DISPENSE)], stop_reason="tool_use"
    )

    async def broken() -> AsyncIterator[bytes]:
        for frame in frames[:5]:
            yield frame
        raise httpx2.ReadError("peer closed connection")

    def respond(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=broken())

    fake = api(respond, stream_body([text("ok")]))
    backend, sink = await started(fake), Sink()

    reply = await ask(backend, "Dispense 1.5 mL.", sink)

    assert reply.stop == "error" and reply.detail.startswith("Could not reach the Claude API")
    assert sink.events[-1] == ("discard", "error") and sink.joined("text") == "Dispensing now."
    assert roles(backend) == ["user"] and backend.pending_tool_calls() == []


async def test_the_sdk_retries_transient_failures_before_the_backend_reports_one(
    api: Callable[..., FakeAnthropic],
) -> None:
    soon = {"retry-after-ms": "1"}  # the SDK waits as long as the server asks
    busy = [
        error_response(529, "overloaded_error", "Overloaded", headers=soon),
        error_response(500, "api_error", "Internal server error", headers=soon),
    ]
    fake = api(*busy, stream_body([text("Hello.")]))
    backend = await started(fake, client=fake.client(max_retries=2))

    reply = await ask(backend, "hi")

    assert reply.stop == "end" and len(fake.requests) == 3  # one model call, three requests
    assert sent(fake, 0) == sent(fake, 1) == sent(fake, 2)

    fake = api(
        *busy,
        error_response(529, "overloaded_error", "Overloaded", headers=soon),
        stream_body([text("late")]),
    )
    backend = await started(fake, client=fake.client(max_retries=2))

    reply = await ask(backend, "hi")

    assert (
        reply.stop == "error" and reply.detail.startswith("Claude is overloaded") and len(fake.requests) == 3
    )


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (
            anthropic.CredentialsError("Credentials file not found (profile 'default')."),
            f"Sign-in problem: Credentials file not found (profile 'default'). {SIGN_IN}",
        ),
        (
            anthropic.WorkloadIdentityError("user_oauth refresh failed"),
            f"Sign-in problem: user_oauth refresh failed. {SIGN_IN}",
        ),
        (
            TypeError('"Could not resolve authentication method. Expected one of api_key, auth_token, ..."'),
            f"No credentials for the Claude API were found. {SIGN_IN}",
        ),
        (
            anthropic.AnthropicError("something the chain has no clause for"),
            "Claude SDK error (AnthropicError): something the chain has no clause for",
        ),
    ],
)
async def test_sdk_errors_that_are_not_api_errors_are_reported_too(
    api: Callable[..., FakeAnthropic], failure: Exception, expected: str
) -> None:
    def stream(**params: Any) -> Any:
        raise failure

    client = SimpleNamespace(messages=SimpleNamespace(stream=stream))
    backend = await started(api(), client=client)

    reply = await ask(backend, "hi")

    assert (reply.stop, reply.detail) == ("error", expected)
    assert roles(backend) == ["user"]  # still usable once the cause is fixed


async def test_without_credentials_the_reply_says_how_to_sign_in_and_nothing_is_sent(
    api: Callable[..., FakeAnthropic],
) -> None:
    fake = api(stream_body([text("never served")]))
    backend = await started(
        fake, client=fake.client(api_key=None)
    )  # and the environment has none (see above)

    reply = await ask(backend, "hi")

    assert reply.stop == "error" and fake.requests == []
    assert reply.detail == f"No credentials for the Claude API were found. {SIGN_IN}"
    assert reply.detail.index("ant auth login") < reply.detail.index("ANTHROPIC_API_KEY")


async def test_a_bug_is_not_dressed_up_as_a_provider_problem(api: Callable[..., FakeAnthropic]) -> None:
    def stream(**params: Any) -> Any:
        raise TypeError("stream() got an unexpected keyword argument 'thinking'")

    backend = await started(api(), client=SimpleNamespace(messages=SimpleNamespace(stream=stream)))

    with pytest.raises(TypeError, match="unexpected keyword"):
        await ask(backend, "hi")
    assert roles(backend) == ["user"]


async def test_nothing_that_looks_like_a_credential_reaches_an_error_detail(
    api: Callable[..., FakeAnthropic],
) -> None:
    leaky = "invalid x-api-key sk-ant-api03-SECRETSECRETSECRET, sent as Authorization: Bearer abc.DEF-123"
    fake = api(
        error_response(401, "authentication_error", leaky),
        error_response(400, "invalid_request_error", "x" * 5000),
    )
    backend = await started(fake)

    reply = await ask(backend, "hi")

    assert "SECRET" not in reply.detail and "abc.DEF-123" not in reply.detail
    assert "ant auth login" in reply.detail
    assert len((await backend.generate()).detail) < 1000  # and a novel of an error message is cut short


# -- interruption ----------------------------------------------------------------------------------


async def test_cancelling_while_the_reply_streams_keeps_and_hands_out_nothing(
    api: Callable[..., FakeAnthropic],
) -> None:
    frames = stream_events(
        [text("Dispensing now."), tool_use("toolu_1", "execute_command", DISPENSE)], stop_reason="tool_use"
    )
    half_way = asyncio.Event()

    async def stalled() -> AsyncIterator[bytes]:
        for frame in frames[:5]:
            yield frame
        half_way.set()
        await asyncio.Event().wait()

    def respond(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=stalled())

    fake = api(respond, stream_body([text("ok")]))
    backend, sink = await started(fake), Sink()
    task = asyncio.ensure_future(ask(backend, "Dispense 1.5 mL.", sink))
    await half_way.wait()
    async with asyncio.timeout(10):  # the frames have reached the sink
        while sink.joined("text") != "Dispensing now.":
            await asyncio.sleep(0.005)

    task.cancel()  # the person pressed stop while text was still arriving
    with pytest.raises(asyncio.CancelledError):
        await task

    assert sink.joined("text") == "Dispensing now."
    assert roles(backend) == ["user"] and backend.pending_tool_calls() == []  # still a valid history
    backend.add_user_text("Never mind.")
    assert (await backend.generate()).stop == "end"
    assert [block["text"] for block in sent(fake, 1)[0]["content"]] == ["Dispense 1.5 mL.", "Never mind."]


# -- using the backend wrongly is an error, not a reply ------------------------------------------------


async def test_programming_errors_raise(api: Callable[..., FakeAnthropic]) -> None:
    fake = api(stream_body([READ_1, READ_2], stop_reason="tool_use"), stream_body([text("ok")]))
    backend = AnthropicBackend(client=fake.client(), fallbacks="off")
    for misuse in (
        lambda: backend.add_user_text("too early"),
        lambda: backend.add_note("too early"),
        lambda: backend.add_tool_results([]),
        backend.pending_tool_calls,
    ):
        with pytest.raises(BackendUsageError, match="start"):
            misuse()
    with pytest.raises(BackendUsageError, match="start"):
        await backend.generate()
    await backend.start(system=SYSTEM, tools=SPECS)
    with pytest.raises(BackendUsageError, match="twice"):
        await backend.start(system=SYSTEM, tools=SPECS)
    with pytest.raises(BackendUsageError, match="nothing"):
        await backend.generate()
    with pytest.raises(BackendUsageError, match="empty"):
        backend.add_user_text("")

    await ask(backend, "What do the balances read?")

    one = ToolOutcome("toolu_01A", "{}")
    with pytest.raises(BackendUsageError, match="waiting for"):
        await backend.generate()
    with pytest.raises(BackendUsageError, match="waiting for"):
        backend.add_user_text("and another thing")
    with pytest.raises(BackendUsageError, match="toolu_01B"):
        backend.add_tool_results([one])  # one is missing
    with pytest.raises(BackendUsageError, match="toolu_99"):
        backend.add_tool_results([one, ToolOutcome("toolu_01B", "{}"), ToolOutcome("toolu_99", "{}")])
    with pytest.raises(BackendUsageError, match="more than one"):
        backend.add_tool_results([one, one, ToolOutcome("toolu_01B", "{}")])
    assert [call.id for call in backend.pending_tool_calls()] == ["toolu_01A", "toolu_01B"]  # nothing changed
    assert len(fake.requests) == 1

    backend.add_tool_results([one, ToolOutcome("toolu_01B", "{}")])
    assert (await backend.generate()).stop == "end"
    with pytest.raises(BackendUsageError, match="toolu_01A"):
        backend.add_tool_results([one])  # nothing is waiting for it any more


async def test_the_backend_keeps_the_contract_every_backend_must_keep(
    api: Callable[..., FakeAnthropic],
) -> None:
    def working() -> AnthropicBackend:
        fake = api(
            stream_body(TURN_1, stop_reason="tool_use"), stream_body([text("balance-1 reads 12.5 g.")])
        )
        return AnthropicBackend(client=fake.client(), fallbacks="off")

    def failing() -> AnthropicBackend:
        fake = api(error_response(529, "overloaded_error", "Overloaded"), stream_body([text("Hello.")]))
        return AnthropicBackend(client=fake.client(), fallbacks="off")

    report = await check_backend_contract(working, make_failing=failing, tools=SPECS)

    assert report.ok, report.summary()
    assert len(report.checked) > 10 and "anthropic" in report.summary()


# -- building the client -------------------------------------------------------------------------------


async def test_without_a_client_the_sdks_default_one_is_built_with_no_arguments_and_closed_again(
    api: Callable[..., FakeAnthropic], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = api(stream_body([text("ok")]))
    built: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def construct(*args: Any, **kwargs: Any) -> Any:
        built.append((args, kwargs))
        return fake.client()

    monkeypatch.setattr(anthropic, "AsyncAnthropic", construct)
    backend = AnthropicBackend()
    assert built == []  # nothing happens before start()

    await backend.start(system=SYSTEM, tools=SPECS)

    # No key, no token, no base URL is passed along: finding the credential is the SDK's business.
    assert built == [((), {})]
    assert (await ask(backend, "hi")).stop == "end"
    (client,) = fake.clients
    await backend.close()
    await backend.close()  # harmless
    assert client.is_closed()

    injected = fake.client()
    backend = await started(fake, client=injected)
    await backend.close()
    assert not injected.is_closed()  # a client that was handed in belongs to whoever built it


async def test_a_sign_in_profile_the_sdk_cannot_use_is_reported_when_the_backend_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def construct() -> Any:
        raise anthropic.CredentialsError("Credentials file is not valid JSON (profile 'default').")

    monkeypatch.setattr(anthropic, "AsyncAnthropic", construct)

    with pytest.raises(ConfigurationError, match="Credentials file is not valid JSON") as refused:
        await AnthropicBackend().start(system=SYSTEM, tools=SPECS)

    assert refused.value.hint == SIGN_IN


async def test_a_missing_sdk_is_reported_with_the_extra_to_install(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "anthropic", None)  # what "not installed" looks like to an import

    with pytest.raises(ConfigurationError, match="anthropic") as refused:
        await AnthropicBackend().start(system=SYSTEM, tools=SPECS)

    assert "pip install 'labmux[chat]'" in (refused.value.hint or "")


# -- with the agent in front -----------------------------------------------------------------------


@pytest.fixture
def lab_tools() -> Toolset:
    lab = make_lab(SafetyPolicy(confirm_at=None))
    return Toolset(lab, default_wait_s=2, max_wait_s=5)


async def test_a_turn_from_the_person_to_the_instrument_and_back(
    api: Callable[..., FakeAnthropic], lab_tools: Toolset
) -> None:
    heat = {"device_id": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": 37}}
    fake = api(
        stream_body([text("Heating."), tool_use("toolu_1", "execute_command", heat)], stop_reason="tool_use"),
        stream_body([text("The plate is at 37 degC.")]),
    )
    lab = lab_tools.lab
    async with lab:
        agent = Agent(lab_tools, AnthropicBackend(client=fake.client(), fallbacks="off"))
        await agent.start()

        events = [event async for event in agent.ask("Heat the plate to 37 degrees.")]

        device = lab.device("hs_1")
        assert isinstance(device, ToyHeaterShaker) and device.target == 37
        kinds = [event.type for event in events]
        assert kinds.index("tool_started") < kinds.index("tool_finished") < kinds.index("turn_finished")
        assert (
            "".join(e.text for e in events if isinstance(e, TextDelta)) == "Heating.The plate is at 37 degC."
        )
        (started_event,) = [e for e in events if isinstance(e, ToolStarted)]
        (finished,) = [e for e in events if isinstance(e, ToolFinished)]
        assert (started_event.call_id, started_event.name, started_event.arguments) == (
            "toolu_1",
            "execute_command",
            heat,
        )
        assert not finished.is_error and finished.data["status"] == "succeeded"
        assert events[-1] == TurnFinished(
            stop="end",
            usage={
                "input_tokens": 2400,
                "output_tokens": 174,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
            },
            model="claude-opus-5-5",
        )
        # The lab saw who asked, and the tool-call id as the idempotency key.
        record = next(r for r in lab.audit.recent(50) if r["event"] == "command.requested")
        assert (record["actor"], record["source"], record["request_id"]) == (
            "model:claude-opus-5-5",
            "chat",
            "toolu_1",
        )
        # The model saw the lab's own instructions and tools, and the result exactly as the toolset gave it.
        first, second = fake.requests
        assert first.body["system"][0]["text"] == lab_tools.instructions()
        assert [tool["name"] for tool in first.body["tools"]] == sorted(
            spec.name for spec in lab_tools.specs()
        )
        (result,) = second.body["messages"][2]["content"]
        assert result["tool_use_id"] == "toolu_1" and "is_error" not in result
        assert json.loads(result["content"])["status"] == "succeeded" and ": " not in result["content"]
        await agent.close()


async def test_a_damaged_reply_still_stops_the_lab_and_does_nothing_else(
    api: Callable[..., FakeAnthropic], lab_tools: Toolset
) -> None:
    mix = tool_use(
        "toolu_1",
        "execute_command",
        {},
        raw_json='{"device_id": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 15',
    )
    stop = tool_use("toolu_2", "emergency_stop", {}, raw_json='{"reason": "the plate is smo')
    fake = api(stream_body([mix, stop], stop_reason="tool_use"), stream_body([text("I stopped the lab.")]))
    lab = lab_tools.lab
    async with lab:
        agent = Agent(lab_tools, AnthropicBackend(client=fake.client(), fallbacks="off"))
        await agent.start()

        events = [event async for event in agent.ask("It is smoking!")]

        device = lab.device("hs_1")
        assert isinstance(device, ToyHeaterShaker)
        assert lab.estop.engaged and device.stops == 1 and device.calls == []
        assert [e.name for e in events if isinstance(e, ToolStarted)] == ["emergency_stop"]
        assert len(fake.requests) == 2 and events[-1].type == "turn_finished"
        await agent.close()


async def test_a_cut_off_reply_reaches_the_person_and_not_the_instrument(
    api: Callable[..., FakeAnthropic], lab_tools: Toolset
) -> None:
    mix = tool_use(
        "toolu_1",
        "execute_command",
        {},
        raw_json='{"device_id": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 15',
    )
    fake = api(
        stream_body([text("Mixing at 1500 rpm."), mix], stop_reason="max_tokens"), stream_body([text("ok")])
    )
    lab = lab_tools.lab
    async with lab:
        agent = Agent(lab_tools, AnthropicBackend(client=fake.client(), fallbacks="off"))
        await agent.start()

        events = [event async for event in agent.ask("Mix at 1500 rpm.")]

        device = lab.device("hs_1")
        assert isinstance(device, ToyHeaterShaker) and device.calls == [] and device.speed == 0
        assert not [e for e in events if isinstance(e, ToolStarted)]
        (notice,) = [e for e in events if isinstance(e, Notice)]
        assert notice.level == "warning" and "cut off" in notice.text
        assert [event.type for event in events][-3:] == ["reply_discarded", "notice", "turn_finished"]
        assert events[-1].stop == "max_tokens"  # type: ignore[attr-defined]
        assert [e.type for e in [event async for event in agent.ask("Go on.")]][-1] == "turn_finished"
        await agent.close()


# -- after every way a turn can end, the next request is a valid conversation ---------------------------


def assert_valid_messages(messages: list[dict[str, Any]]) -> None:
    """The API's rules for ``messages``, as far as the agent and this backend could break them."""
    turns = [message for message in messages if message["role"] != "system"]
    assert turns and turns[0]["role"] == "user"
    assert all(a["role"] != b["role"] for a, b in itertools.pairwise(turns)), [m["role"] for m in messages]
    for index, message in enumerate(messages):
        if message["role"] == "system":  # a note: only directly after a user turn
            assert messages[index - 1]["role"] == "user"
    for index, message in enumerate(turns):
        asked = [block["id"] for block in message["content"] if block["type"] == "tool_use"]
        if message["role"] == "assistant":
            assert all(isinstance(b["input"], dict) for b in message["content"] if b["type"] == "tool_use")
            if asked:  # every call answered in the very next message, results first, in order
                answer = turns[index + 1]["content"]
                results = [block for block in answer if block["type"] == "tool_result"]
                assert [block["tool_use_id"] for block in results] == asked
                assert all(block["type"] == "tool_result" for block in answer[: len(results)])
        else:  # no result without the call it answers, in the message right before
            answered = [
                block["tool_use_id"] for block in message["content"] if block["type"] == "tool_result"
            ]
            before = turns[index - 1]["content"] if index > 0 else []
            assert not answered or answered == [
                block["id"] for block in before if block["type"] == "tool_use"
            ]


class HeldToolset(Toolset):
    """``execute_command`` waits until released: a command that takes its time."""

    def __init__(self, lab: Any) -> None:
        super().__init__(lab, default_wait_s=2, max_wait_s=5)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def call(
        self, name: str, arguments: Mapping[str, Any] | None = None, ctx: CallContext | None = None
    ) -> ToolResult:
        if name == "execute_command" and not self.release.is_set():
            self.entered.set()
            await self.release.wait()
        return await super().call(name, arguments, ctx)


HEAT_37 = {"device_id": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": 37}}
READ_HS = tool_use("toolu_r1", "read_properties", {"device_id": "hs_1"})
READ_SCALE = tool_use("toolu_r2", "read_properties", {"device_id": "scale_1"})
ENDINGS: dict[str, list[bytes]] = {
    "a failed call and a skipped one": [
        stream_body(
            [
                thinking("Plan."),
                tool_use("toolu_1", "execute_command", {"device_id": "nope", "command": "home"}),
                tool_use("toolu_2", "execute_command", HEAT_37),
            ],
            stop_reason="tool_use",
        ),
        stream_body([text("That device does not exist.")]),
    ],
    "a limit in the middle of a reply": [stream_body([READ_HS, READ_SCALE], stop_reason="tool_use")],
    "an unknown tool": [
        stream_body([tool_use("toolu_1", "launch_rocket", {"now": True})], stop_reason="tool_use"),
        stream_body([text("There is no such tool.")]),
    ],
    "a stop whose input is not an object": [
        stream_body(
            [
                tool_use("toolu_1", "execute_command", HEAT_37),
                tool_use("toolu_2", "emergency_stop", {}, raw_json="[1]"),
            ],
            stop_reason="tool_use",
        ),
        stream_body([text("Stopped.")]),
    ],
    "an interruption at the first call": [
        stream_body([tool_use("toolu_1", "execute_command", HEAT_37), READ_HS], stop_reason="tool_use")
    ],
    "an interruption during a call": [
        stream_body([tool_use("toolu_1", "execute_command", HEAT_37), READ_HS], stop_reason="tool_use")
    ],
    "a refusal after tools ran": [
        stream_body([READ_HS], stop_reason="tool_use"),
        stream_body([text("I won")], stop_reason="refusal", stop_details=REFUSED),
    ],
    "a cut-off reply after tools ran, with a note": [
        stream_body([READ_HS], stop_reason="tool_use"),
        stream_body([text("The temperature is")], stop_reason="max_tokens"),
    ],
}


@pytest.mark.parametrize("ending", list(ENDINGS))
async def test_after_every_way_a_turn_can_end_the_next_turn_sends_a_valid_conversation(
    api: Callable[..., FakeAnthropic], ending: str
) -> None:
    fake = api(*ENDINGS[ending], stream_body([text("Here is where things stand.")]))
    lab = make_lab(SafetyPolicy(confirm_at=None))
    toolset = HeldToolset(lab)
    if "during a call" not in ending:
        toolset.release.set()
    limits = AgentLimits(max_tool_calls_per_turn=1) if "limit" in ending else AgentLimits()
    async with lab:
        agent = Agent(toolset, AnthropicBackend(client=fake.client(), fallbacks="off"), limits=limits)
        await agent.start()

        if "interruption at" in ending:
            async with contextlib.aclosing(agent.ask("Heat to 37.")) as events:
                async for event in events:
                    if isinstance(event, ToolStarted):
                        break
        elif "during a call" in ending:

            async def consume() -> None:
                async for _ in agent.ask("Heat to 37."):
                    pass

            consumer = asyncio.create_task(consume())
            await toolset.entered.wait()
            consumer.cancel()  # the person interrupts while the command is with the lab
            with contextlib.suppress(asyncio.CancelledError):
                await consumer
            toolset.release.set()
        else:
            async for event in agent.ask("Heat to 37."):
                if isinstance(event, ToolStarted) and "note" in ending:
                    agent.note("The operator opened the lid.")
            # the cut-off and refused replies left the note queued: it goes with the next request

        last = [event async for event in agent.ask("Where do things stand?")]

        assert last[-1].type == "turn_finished" and last[-1].stop == "end"  # type: ignore[attr-defined]
        for request in fake.requests:
            assert_valid_messages(request.body["messages"])
        await agent.close()


async def test_damaged_input_kept_with_a_stop_does_not_enter_the_history_as_what_the_model_asked(
    api: Callable[..., FakeAnthropic],
) -> None:
    stop = tool_use("toolu_2", "emergency_stop", {"reason": "it leaks"})
    fake = api(stream_body([CUT_TOOL, stop], stop_reason="tool_use"), stream_body([text("Stopped.")]))
    backend = await started(fake)

    reply = await ask(backend, "Dispense 1500 ul, and stop everything if it leaks.")
    backend.add_tool_results([ToolOutcome("toolu_2", '{"engaged":true}')])
    await backend.generate()

    assert [asked.name for asked in reply.tool_calls] == ["emergency_stop"]
    echoed, answered = sent(fake)[1:3]
    # The cut "1500" became "15" in the SDK's parser; the history must not say the model asked for that.
    assert echoed["content"][0] == {
        "type": "tool_use",
        "id": "toolu_1",
        "name": "execute_command",
        "input": {},
    }
    assert echoed["content"][1]["input"] == {"reason": "it leaks"}  # the stop as it arrived
    not_run = json.loads(answered["content"][0]["content"])["error"]
    assert not_run["code"] == "not_run" and "{}" in not_run["message"] and "conversation" in not_run["hint"]
    assert "15" not in json.dumps(echoed)
