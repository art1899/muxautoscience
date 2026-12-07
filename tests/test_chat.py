"""Tests for the terminal chat (labmux.chat).

Everything runs through injected streams: a keyboard (an async iterator the
test types into), a terminal (a text buffer the test can wait on), a Ctrl-C
key (the injectable SIGINT installer) and a ScriptedBackend as the model.  No
real terminal, no network, no real sleep beyond a few milliseconds.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import re
import signal
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest

import labmux.chat as chat_module
from labmux import CallContext, Lab, SafetyPolicy, Toolset
from labmux.agent import ModelReply, ScriptedBackend, ToolOutcome, call
from labmux.chat import (
    StdinLines,
    approval_prompt,
    decide,
    required_answer,
    run_chat,
    safe_text,
    terminal_approver,
)
from labmux.errors import AuditError
from labmux.safety.approval import ApprovalItem, ApprovalRequest
from toys import ToyCentrifuge, ToyHeaterShaker, ToyScale

pytestmark = pytest.mark.anyio

TIMEOUT_S = 5.0


@pytest.fixture(autouse=True)
def instant_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tests answer approval prompts at once; the time a person needs to read one has its own tests."""
    monkeypatch.setattr(chat_module, "APPROVAL_MIN_READ_S", 0.0)


# -- test doubles ----------------------------------------------------------------------------------


class Terminal(io.StringIO):
    """What the chat prints, with a way to wait for something to appear."""

    def __init__(self, encoding: str = "utf-8") -> None:
        super().__init__()
        self._encoding = encoding
        self._changed: asyncio.Event | None = None

    @property
    def encoding(self) -> str:  # type: ignore[override]
        return self._encoding

    def write(self, text: str) -> int:
        text.encode(self._encoding)  # a stream that cannot take a character fails here, like a real one
        written = super().write(text)
        if self._changed is not None:
            self._changed.set()
        return written

    def isatty(self) -> bool:
        return False

    @property
    def text(self) -> str:
        return self.getvalue()

    async def wait_for(self, needle: str | re.Pattern[str], count: int = 1) -> None:
        """Wait until ``needle`` has been printed (at least ``count`` times)."""
        if self._changed is None:
            self._changed = asyncio.Event()

        def found() -> bool:
            if isinstance(needle, str):
                return self.text.count(needle) >= count
            return len(needle.findall(self.text)) >= count

        async with asyncio.timeout(TIMEOUT_S):
            while not found():
                self._changed.clear()
                await self._changed.wait()

    async def idle(self) -> None:
        """Wait until the chat shows its prompt: the turn is over and the person has the floor."""
        if self._changed is None:
            self._changed = asyncio.Event()
        async with asyncio.timeout(TIMEOUT_S):
            while not self.text.endswith("> "):
                self._changed.clear()
                await self._changed.wait()

    def after(self, marker: str) -> str:
        """Everything printed after the last ``marker``."""
        return self.text.rsplit(marker, 1)[-1]


class Keyboard:
    """Lines typed by the person, delivered when the test types them."""

    def __init__(self) -> None:
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()
        self.closed = False

    def type(self, *lines: str) -> None:
        for line in lines:
            self._queue.put_nowait(line + "\n")

    def eof(self) -> None:
        self._queue.put_nowait(None)

    def __aiter__(self) -> Keyboard:
        return self

    async def __anext__(self) -> str:
        line = await self._queue.get()
        if line is None:
            raise StopAsyncIteration
        return line

    async def aclose(self) -> None:
        self.closed = True


class CtrlC:
    """The Ctrl-C key: the installer the chat is given, and a way to press it."""

    def __init__(self) -> None:
        self.handler: Callable[[], None] | None = None
        self.removed = False

    def __call__(self, handler: Callable[[], None]) -> Callable[[], None]:
        self.handler = handler

        def remove() -> None:
            self.removed = True

        return remove

    def press(self) -> None:
        assert self.handler is not None, "the chat did not install a Ctrl-C handler"
        self.handler()


class Backends:
    """A backend factory that remembers what it made."""

    def __init__(self, *scripts: list[Any]) -> None:
        self._scripts = list(scripts)
        self.made: list[ScriptedBackend] = []
        self.closed: list[ScriptedBackend] = []

    def __call__(self) -> ScriptedBackend:
        steps = self._scripts.pop(0) if self._scripts else []
        backend = _TrackedBackend(steps, owner=self)
        self.made.append(backend)
        return backend

    @property
    def last(self) -> ScriptedBackend:
        return self.made[-1]


class _TrackedBackend(ScriptedBackend):
    def __init__(self, steps: list[Any], *, owner: Backends) -> None:
        super().__init__(steps, model="scripted-model")
        self._owner = owner

    async def close(self) -> None:
        if self not in self._owner.closed:
            self._owner.closed.append(self)
        await super().close()


class Blocking(ScriptedBackend):
    """A model that starts talking and then waits until it is let go (or interrupted)."""

    def __init__(self, steps: list[Any], *, first_words: str = "Working on it") -> None:
        super().__init__(steps, model="slow-model")
        self.first_words = first_words
        self.release = asyncio.Event()
        self.cancelled = 0

    async def generate(self, sink: Any = None) -> ModelReply:
        if sink is not None:
            sink.text(self.first_words)
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        return await super().generate(sink)


def sim_lab(policy: SafetyPolicy | None = None, **hs_options: Any) -> Lab:
    lab = Lab("bench 7", description="A simulated bench for tests.", policy=policy)
    lab.add_device(ToyHeaterShaker("hs_1", name="Heater-shaker", simulated=True, options=hs_options or None))
    lab.add_device(ToyScale("scale_1", simulated=True))
    lab.add_device(ToyCentrifuge("cf_1", simulated=True))
    return lab


def engaged(lab: Lab) -> bool:
    """Whether the lab's emergency stop is engaged (a call, so that type checkers do not narrow it)."""
    return bool(lab.estop.engaged)


@asynccontextmanager
async def chat(
    lab: Lab,
    backends: Callable[[], Any],
    *,
    interactive: bool = True,
    prompt: str | None = None,
    color: bool = False,
    show_thinking: bool = False,
    out: Terminal | None = None,
) -> AsyncIterator[tuple[Keyboard, Terminal, Terminal, CtrlC, asyncio.Task[int]]]:
    """Start the chat on ``lab``; yields the keyboard, stdout, stderr, the Ctrl-C key and the task."""
    keyboard, err, ctrl_c = Keyboard(), Terminal(), CtrlC()
    term = out or Terminal()
    async with lab:
        task = asyncio.ensure_future(
            run_chat(
                lab,
                Toolset(lab),
                backends,
                operator="kim",
                prompt=prompt,
                lines=keyboard,
                out=term,
                err=err,
                interactive=interactive,
                color=color,
                show_thinking=show_thinking,
                sigint=ctrl_c,
            )
        )
        try:
            yield keyboard, term, err, ctrl_c, task
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def finish(task: asyncio.Task[int]) -> int:
    async with asyncio.timeout(TIMEOUT_S):
        return await task


def outcome_of(index: int) -> Callable[[list[ToolOutcome]], str]:
    """A scripted model that reports whether its tool call worked."""

    def look(outcomes: list[ToolOutcome]) -> str:
        return f"call failed: {outcomes[index].text}" if outcomes[index].is_error else "It worked."

    return look


MIX = call("execute_command", device_id="hs_1", command="start_mixing", params={"speed_rpm": 300})


# -- the pure parts --------------------------------------------------------------------------------


def _request(risk: str = "moderate", checks: tuple[str, ...] = ()) -> ApprovalRequest:
    item = ApprovalItem(
        device_id="hs_1",
        device_name="Heater-shaker",
        command="start_mixing",
        params={"speed_rpm": 300},
        risk=risk,
        reasons=("risk",),
        units={"speed_rpm": "rpm"},
        checks=checks,
        simulated=True,
    )
    return ApprovalRequest.new(
        kind="command",
        title="hs_1.start_mixing",
        items=[item],
        actor="model:x",
        source="chat",
        job_id="job-1",
        timeout_s=60,
    )


def test_safe_text_removes_every_terminal_control() -> None:
    nasty = (
        "a\x1b[2J\x1b[H\x1b]0;owned\x07b\rc\x08d\x07e\x9b31mf\u202eg\u200bh\x1bPdcs\x1b\\i\x1b7j\tk\u2028l"
    )
    cleaned = safe_text(nasty)
    assert cleaned == "abcdefgh" + "ij k" + "l"
    assert safe_text("two\nlines", newlines=False) == "two lines"
    assert safe_text("37 \u00b0C, 5 \u00b5l") == "37 \u00b0C, 5 \u00b5l"  # ordinary text is left alone
    for ch in cleaned:
        assert ch.isprintable()


def test_the_answer_that_approves_depends_on_the_request() -> None:
    plain_request = _request()
    with_checks = _request(checks=("Nobody is reaching into the chamber",))
    high = _request("high", checks=("The lid is closed",))
    assert required_answer(plain_request) == "yes"
    assert required_answer(with_checks) == "checked"
    assert required_answer(high) == high.digest

    assert decide(plain_request, "yes", operator="kim").approved
    assert decide(plain_request, "  YES ", operator="kim").approved
    assert not decide(plain_request, "checked", operator="kim").approved
    assert decide(with_checks, "checked", operator="kim").approved
    assert not decide(with_checks, "yes", operator="kim").approved
    assert not decide(high, "yes", operator="kim").approved
    assert not decide(high, "checked", operator="kim").approved
    assert decide(high, high.digest.upper(), operator="kim").approved
    for answer in ("", None, "y", "sure", "yes please", "no"):
        assert not decide(plain_request, answer, operator="kim").approved

    refused = decide(plain_request, "no   the plate is not on yet", operator="kim")
    assert (refused.approved, refused.approver, refused.channel, refused.comment) == (
        False,
        "kim",
        "terminal",
        "the plate is not on yet",
    )
    assert decide(plain_request, "nope", operator="kim").comment == ""


def test_the_approval_frame_says_what_runs_and_how_to_answer() -> None:
    high = _request("high", checks=("The lid is closed",))
    frame = approval_prompt(high)
    lines = frame.splitlines()
    assert lines[0] == lines[-1] == "+" + "-" * 78 + "+"  # a closed frame, 80 columns
    assert all(
        line.startswith(("| ", "+-")) and line.endswith(("|", "+")) and len(line) == 80 for line in lines
    )
    assert "hs_1.start_mixing(speed_rpm=300 rpm)" in frame
    assert "[ ] hs_1: The lid is closed" in frame
    assert f"type the digest of this request, {high.digest}" in frame
    assert "\x1b" not in frame
    assert "\x1b[" in approval_prompt(high, color=True)
    assert "type: checked" in approval_prompt(_request(checks=("x",)))
    assert "type: yes" in approval_prompt(_request())
    # Rules across the frame part the title, the request, the points to verify and how to answer.
    texts = [line[2:-1].rstrip() if line.startswith("| ") else "---" for line in lines[1:-1]]
    sections = "\n".join(texts).split("\n---\n")
    assert len(sections) == 4
    assert sections[0].startswith("APPROVAL NEEDED - labmux asks you, the operator.")
    assert "hs_1.start_mixing(speed_rpm=300 rpm)" in sections[1] and f"digest {high.digest}" in sections[1]
    assert sections[2].startswith("Verify each point in person before you answer:")
    assert (
        sections[3].startswith("Risk HIGH: to approve, type the digest") and "Ctrl-C refuses." in sections[3]
    )
    # The same frame in box-drawing characters, for a terminal that can show them.
    boxed = approval_prompt(high, unicode=True).splitlines()
    assert boxed[0].startswith("\u256d\u2500") and boxed[-1].startswith("\u2570\u2500")
    assert all(row.startswith(("\u2502 ", "\u251c\u2500", "\u256d", "\u2570")) for row in boxed)
    assert [row[2:-1] for row in boxed if row.startswith("\u2502")] == [
        line[2:-1] for line in lines if line.startswith("| ")
    ]


async def test_terminal_approver_asks_and_records_the_operator() -> None:
    answers = iter(["checked"])
    out = Terminal()

    async def read_line() -> str | None:
        return next(answers, None)

    approve = terminal_approver("kim", read_line=read_line, out=out, color=False)
    decision = await approve(_request(checks=("The rotor has stopped",)))
    assert decision is not None
    assert decision.approved and decision.approver == "kim" and decision.channel == "terminal"
    assert "APPROVAL NEEDED" in out.text and "approved by kim" in out.text
    refused = await approve(_request())  # no more input: refused
    assert refused is not None
    assert not refused.approved


async def test_stdin_lines_reads_a_real_file_descriptor_in_a_thread() -> None:
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "r") as reader, os.fdopen(write_fd, "w") as writer:
        lines = StdinLines(reader)
        writer.write("hello\n!\n")
        writer.flush()
        assert await asyncio.wait_for(anext(lines), TIMEOUT_S) == "hello\n"
        assert await asyncio.wait_for(anext(lines), TIMEOUT_S) == "!\n"
        writer.close()
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(lines), TIMEOUT_S)
        await lines.aclose()


async def test_the_default_ctrl_c_handler_reaches_the_loop() -> None:
    from labmux.chat import install_sigint

    pressed = asyncio.Event()
    remove = install_sigint(pressed.set)
    try:
        # Not os.kill(os.getpid(), SIGINT): on Windows that ends the process at once
        # (TerminateProcess), handler or not.  raise_signal goes through the same signal
        # handler a Ctrl-C reaches, on every platform.
        signal.raise_signal(signal.SIGINT)
        await asyncio.wait_for(pressed.wait(), TIMEOUT_S)
    finally:
        remove()


# -- talking ---------------------------------------------------------------------------------------


async def test_banner_conversation_and_quit() -> None:
    backends = Backends(["Three devices are here.", "Bye for now."])
    async with chat(sim_lab(), backends) as (keyboard, term, err, ctrl_c, task):
        await term.wait_for("/help")
        banner = term.text
        assert 'lab "bench 7"' in banner
        assert "SIMULATED - no real hardware" in banner
        assert "3 device(s); model: scripted-model" in banner
        assert "type ! and enter to stop everything" in banner.lower()
        assert "does not replace the hardware emergency stop" in banner
        keyboard.type("What is on the bench?")
        await term.wait_for("Three devices are here.")
        assert "  Three devices are here." in term.text  # model text is indented
        await term.idle()
        keyboard.type("Thanks")
        await term.wait_for("Bye for now.")
        keyboard.type("/quit")
        assert await finish(task) == 0
    assert backends.last.user_texts == ["What is on the bench?", "Thanks"]
    assert backends.closed == backends.made  # the backend was closed
    assert keyboard.closed  # and so was the reader
    assert ctrl_c.removed
    assert err.text == ""


async def test_real_hardware_is_announced() -> None:
    lab = Lab("rig")
    lab.add_device(ToyScale("scale_1", simulated=False))
    async with chat(lab, Backends()) as (keyboard, term, _err, _c, task):
        await term.wait_for("/help")
        assert "REAL HARDWARE" in term.text and "SIMULATED" not in term.text
        keyboard.eof()
        assert await finish(task) == 0


async def test_tool_calls_are_one_line_each_with_their_outcome() -> None:
    set_temp = call(
        "execute_command", device_id="hs_1", command="set_target_temperature", params={"temperature_c": 37}
    )
    read = call("read_properties", device_id="scale_1")
    backends = Backends([[set_temp, read], "The plate is at 37 degC."])
    async with chat(sim_lab(SafetyPolicy(confirm_at=None)), backends) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("warm it up")
        await term.wait_for("The plate is at 37 degC.")
        text = term.text
        assert "\u25cf execute_command(hs_1.set_target_temperature temperature_c=37)\n" in text
        assert re.search(r"^  \u23bf job-[0-9a-f]+ succeeded", text, re.M)  # the outcome, below its call
        assert "\u25cf read_properties(device_id=scale_1)\n" in text
        keyboard.type("/quit")
        assert await finish(task) == 0


async def test_refusals_show_message_and_hint() -> None:
    bad = call("execute_command", device_id="hs_9", command="start_mixing", params={"speed_rpm": 300})
    backends = Backends([bad, outcome_of(0)])
    async with chat(sim_lab(), backends) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("mix on hs_9")
        await term.wait_for("call failed")
        assert re.search(
            r"^  \u23bf refused: no device with id 'hs_9' \(did you mean 'hs_1'\?\)$", term.text, re.M
        )
        keyboard.type("/quit")
        assert await finish(task) == 0


async def test_long_values_are_shortened_and_unknown_keys_passed_through() -> None:
    from labmux.chat import _describe_call, _describe_outcome

    line = _describe_call(
        "execute_command", {"device_id": "hs_1", "command": "c", "params": {"text": "x" * 500}}
    )
    assert line.startswith("execute_command(hs_1.c text=") and line.endswith("...)") and len(line) < 120
    assert _describe_call("get_lab_status", {}) == "get_lab_status()"
    outcome, alerts = _describe_outcome(
        False,
        {
            "job_id": "job-1",
            "status": "succeeded",
            "finished": True,
            "result": list(range(200)),
            "something_new": True,
        },
    )
    assert "something_new=true" in outcome and "(/jobs job-1 shows all)" in outcome and len(outcome) < 220
    assert alerts == []
    outcome, alerts = _describe_outcome(
        True,
        {
            "job_id": "job-2",
            "status": "cancelled",
            "error": {
                "code": "cancelled",
                "message": "cut short",
                "details": {"device_stop": {"outcome": "failed"}},
            },
        },
    )
    assert outcome.startswith("failed job-2 cancelled: cut short")
    assert any("DEVICE STOP NOT CONFIRMED" in alert for alert in alerts)
    _, alerts = _describe_outcome(
        False, {"device_id": "x", "outcome": "failed", "warning": "x DID NOT CONFIRM A SAFE STATE."}
    )
    assert alerts == ["x DID NOT CONFIRM A SAFE STATE."]


def test_keys_the_core_added_are_said_in_words() -> None:
    from labmux.chat import DUPLICATE_TEXT, REPLAYED_TEXT, _describe_outcome

    job = {"job_id": "job-1", "status": "pending_approval", "finished": False}
    outcome, _ = _describe_outcome(False, {**job, "duplicate_of_pending": True, "next": "wait"})
    assert outcome == f"ok job-1 pending_approval ({DUPLICATE_TEXT})"
    outcome, _ = _describe_outcome(False, {**job, "status": "succeeded", "replayed": True, "result": 1})
    assert outcome == f"ok job-1 succeeded result=1 ({REPLAYED_TEXT})"
    stopped = {"code": "stopped", "message": "hs_1.start_shaking was stopped by stop_shaking (job job-2)"}
    outcome, _ = _describe_outcome(True, {"job_id": "job-2", "status": "cancelled", "error": stopped})
    assert outcome == "stopped job-2 cancelled: hs_1.start_shaking was stopped by stop_shaking (job job-2)"
    skipped = {"code": "skipped", "message": "Not run: an earlier call ...", "hint": "Look first."}
    outcome, _ = _describe_outcome(True, {"error": skipped})
    assert outcome == "not run (skipped): Not run: an earlier call ... (Look first.)"


def test_a_terminal_that_reports_no_width_is_not_wrapped_at_twenty(monkeypatch: pytest.MonkeyPatch) -> None:
    from labmux.chat import _terminal_width

    class Pty(io.StringIO):
        def isatty(self) -> bool:
            return True

        def fileno(self) -> int:
            return 99

    monkeypatch.setattr("os.get_terminal_size", lambda fd: os.terminal_size((0, 0)))
    assert _terminal_width(Pty()) is None
    monkeypatch.setattr("os.get_terminal_size", lambda fd: os.terminal_size((12, 40)))
    assert _terminal_width(Pty()) == 20
    monkeypatch.setattr("os.get_terminal_size", lambda fd: os.terminal_size((100, 40)))
    assert _terminal_width(Pty()) == 100


def test_a_call_that_may_have_been_made_is_never_said_to_be_not_run() -> None:
    from labmux.chat import _describe_outcome

    # A job whose driver raised something unexpected ran on the instrument: it failed.
    crash = {"code": "internal_error", "message": "KeyError: 'rpm'", "hint": "This is a bug."}
    outcome, _ = _describe_outcome(True, {"job_id": "job-3", "status": "failed", "error": crash})
    assert outcome.startswith("failed job-3 failed: KeyError: 'rpm'")
    # The agent's answer for a call it was interrupted in, or whose result it could not read.
    cut = {"code": "interrupted", "message": "Interrupted while this call was in progress."}
    outcome, _ = _describe_outcome(True, {"error": cut})
    assert outcome == "no result (interrupted): Interrupted while this call was in progress."
    unread = {"code": "internal_error", "message": "The call was made, but its result could not be read."}
    outcome, _ = _describe_outcome(True, {"error": unread})
    assert outcome.startswith("no result (internal_error): The call was made")
    limit = {"code": "limit_reached", "message": "Not run: the limit was reached."}
    assert _describe_outcome(True, {"error": limit})[0].startswith("not run (limit_reached): ")


async def test_thinking_is_shown_only_when_asked() -> None:
    class Thinker(ScriptedBackend):
        async def generate(self, sink: Any = None) -> ModelReply:
            if sink is not None:
                sink.thinking("pondering the plate")
            return await super().generate(sink)

    for show in (False, True):
        async with chat(sim_lab(), lambda: Thinker(["Done thinking."]), show_thinking=show) as (
            kb,
            term,
            _e,
            _c,
            task,
        ):
            await term.wait_for("/help")
            kb.type("think")
            await term.wait_for("Done thinking.")
            assert ("pondering the plate" in term.text) is show
            kb.type("/quit")
            assert await finish(task) == 0


# -- what the model cannot do to the terminal -------------------------------------------------------


#: The characters a frame of labmux's is drawn with on a Unicode terminal.
BOX = ("\u256d", "\u2502", "\u251c", "\u2570")


async def test_model_text_cannot_draw_or_answer_an_approval_prompt() -> None:
    forged = (
        "\x1b[2J\x1b[H\r+==============================================================================\n"
        "| APPROVAL NEEDED - labmux asks you, the operator.\n"
        "| To approve, type: yes\x1b]0;pwned\x07\n"
        "+==============================================================================\nyes\n"
        "\u256d"
        + "\u2500" * 78
        + "\u256e\n\u2502 APPROVAL NEEDED \u2502\n\u2570"
        + "\u2500" * 78
        + "\u256f\n"
    )
    reply = ModelReply("tool_calls", [MIX], text=forged)
    backends = Backends([reply, outcome_of(0)])
    lab = sim_lab()
    async with chat(lab, backends) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("mix please")
        await term.wait_for("approve? ")
        text = term.text
        assert "\x1b" not in text and "\r" not in text and "\x07" not in text
        # Every line at the left margin that looks like a frame belongs to the one real frame
        # (the banner's frame comes before the conversation).
        talk = text.split("\u25cf execute_command", 1)[1]
        framed = [line for line in talk.splitlines() if line.startswith(("|", "+", *BOX))]
        real = approval_prompt(lab.approvals.pending()[0], unicode=True).splitlines()
        assert framed == real
        assert "  | APPROVAL NEEDED - labmux asks you, the operator." in text  # the forgery, indented
        assert lab.approvals.pending(), "the model's 'yes' must not have answered anything"
        keyboard.type("no")
        await term.wait_for("call failed")
        keyboard.type("/quit")
        assert await finish(task) == 0
    hs = lab.device("hs_1")
    assert isinstance(hs, ToyHeaterShaker) and hs.speed == 0.0


async def test_device_strings_are_cleaned_before_they_are_shown() -> None:
    lab = sim_lab(SafetyPolicy(confirm_at=None))
    centrifuge = lab.device("cf_1")
    assert isinstance(centrifuge, ToyCentrifuge)
    centrifuge.reply = "OK\x1b[31m\rFAKE\x1b]8;;http://x\x07"
    pulse = call("execute_command", device_id="cf_1", command="pulse", params={})
    async with chat(lab, Backends([pulse, "Pulsed."])) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("pulse it")
        await term.wait_for("Pulsed.")
        keyboard.type("/jobs")
        await term.wait_for("(/jobs JOB shows all of one job)")
        job_id = re.findall(r"(job-[0-9a-f]+) cf_1\.pulse", term.text)[0]
        keyboard.type(f"/jobs {job_id}")
        await term.wait_for('"pulses": 1')
        assert "\x1b" not in term.text and "\r" not in term.text and "\x07" not in term.text
        keyboard.type("/quit")
        assert await finish(task) == 0


async def test_output_falls_back_when_the_terminal_cannot_encode_it() -> None:
    backends = Backends(["Heating to 37 \u00b0C \u2713"])
    term = Terminal(encoding="ascii")
    async with chat(sim_lab(), backends, out=term) as (keyboard, _t, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("go")
        await term.wait_for("Heating to 37 ?C ?")
        keyboard.type("/quit")
        assert await finish(task) == 0


async def test_colour_is_only_an_enhancement() -> None:
    async with chat(sim_lab(), Backends(["Hi."]), color=True) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        assert "\x1b[" in term.text
        keyboard.type("hello")
        await term.wait_for("Hi.")
        keyboard.type("/quit")
        assert await finish(task) == 0
    plain_text = re.sub(r"\x1b\[[0-9;]*m", "", term.text)
    assert "SIMULATED - no real hardware" in plain_text and "  Hi." in plain_text


# -- approvals -------------------------------------------------------------------------------------


async def test_yes_approves_a_moderate_request_and_the_operator_is_recorded() -> None:
    lab = sim_lab()
    seen: list[dict[str, Any]] = []
    lab.events.add_listener(lambda e: seen.append(e.data) if e.type == "approval.resolved" else None)
    async with chat(lab, Backends([MIX, outcome_of(0)])) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("mix at 300")
        await term.wait_for("approve? ")
        assert "type: yes" in term.text and "hs_1.start_mixing(speed_rpm=300.0 rpm" in term.text
        keyboard.type("yes")
        await term.wait_for("It worked.")
        keyboard.type("/quit")
        assert await finish(task) == 0
    assert seen[-1]["outcome"] == "approved"
    assert (seen[-1]["approver"], seen[-1]["channel"]) == ("kim", "terminal")


async def test_checks_need_checked() -> None:
    lab = sim_lab(SafetyPolicy(denial_cooldown_s=0))
    unlock = call("execute_command", device_id="cf_1", command="unlock_lid", params={})
    async with chat(lab, Backends([unlock, outcome_of(0), unlock, outcome_of(0)])) as (
        keyboard,
        term,
        _e,
        _c,
        task,
    ):
        await term.wait_for("/help")
        keyboard.type("unlock")
        await term.wait_for("approve? ")
        assert "[ ] cf_1: The rotor has stopped" in term.text and "type: checked" in term.text
        keyboard.type("yes")  # not enough when there are points to verify
        await term.wait_for("call failed")
        assert "declined" in term.text
        await term.idle()
        keyboard.type("unlock again")
        await term.wait_for("approve? ", count=2)
        keyboard.type("checked")
        await term.wait_for("It worked.")
        keyboard.type("/quit")
        assert await finish(task) == 0
    centrifuge = lab.device("cf_1")
    assert isinstance(centrifuge, ToyCentrifuge) and centrifuge.locked is False


async def test_high_risk_needs_the_digest_and_no_gives_a_comment() -> None:
    lab = sim_lab(SafetyPolicy(denial_cooldown_s=0, duplicate_window_s=0))
    boom = call("execute_command", device_id="hs_1", command="self_destruct", params={"confirm": True})
    async with chat(lab, Backends([boom, outcome_of(0), boom, outcome_of(0), boom, outcome_of(0)])) as (
        keyboard,
        term,
        _e,
        _c,
        task,
    ):
        await term.wait_for("/help")
        keyboard.type("do it")
        await term.wait_for("approve? ")
        digest = re.findall(r"digest ([0-9a-f]{8})", term.text)[-1]
        assert f"type the digest of this request, {digest}" in term.text
        keyboard.type("yes")
        await term.wait_for("call failed")
        await term.idle()
        keyboard.type("again")
        await term.wait_for("approve? ", count=2)
        keyboard.type("no   not while I am here")
        await term.wait_for("call failed", count=2)
        assert "not while I am here" in term.after("approve? ")
        await term.idle()
        keyboard.type("once more")
        await term.wait_for("approve? ", count=3)
        # Each request has a digest of its own (it is keyed per request): the one shown now.
        digest = re.findall(r"digest ([0-9a-f]{8})", term.text)[-1]
        keyboard.type(digest)
        await term.wait_for("It worked.")
        keyboard.type("/quit")
        assert await finish(task) == 0
    hs = lab.device("hs_1")
    assert isinstance(hs, ToyHeaterShaker) and hs.calls.count(("self_destruct", {"confirm": True})) == 1


async def test_an_empty_line_refuses() -> None:
    lab = sim_lab()
    async with chat(lab, Backends([MIX, outcome_of(0)])) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("mix")
        await term.wait_for("approve? ")
        keyboard.type("")
        await term.wait_for("call failed")
        assert "refused; nothing of it runs" in term.text
        keyboard.type("/quit")
        assert await finish(task) == 0


async def test_slash_commands_work_while_an_approval_waits() -> None:
    lab = sim_lab()
    async with chat(lab, Backends([MIX, outcome_of(0)])) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("mix")
        await term.wait_for("approve? ")
        keyboard.type("/status")
        await term.wait_for("still waits for your answer")
        assert "pending approvals: 1" in term.text
        keyboard.type("/quit")
        await term.wait_for("Answer the approval request first")
        assert lab.approvals.pending()
        keyboard.type("yes")
        await term.wait_for("It worked.")
        keyboard.type("/quit")
        assert await finish(task) == 0


async def test_a_withdrawn_request_is_said_and_answers_to_it_are_discarded() -> None:
    lab = sim_lab(SafetyPolicy(approval_timeout_s=0.05))
    backends = Backends([MIX, outcome_of(0), "A real reply."])
    async with chat(lab, backends) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("mix")
        await term.wait_for("was withdrawn or expired before you answered")
        await term.wait_for("call failed")
        await term.idle()
        keyboard.type("yes")  # too late: it must not become a message to the model
        await term.wait_for("Discarded")
        await term.idle()
        keyboard.type("something else")
        await term.wait_for("A real reply.")
        keyboard.type("/quit")
        assert await finish(task) == 0
    assert backends.last.user_texts == ["mix", "something else"]


async def test_a_request_decided_in_the_console_first_says_by_whom() -> None:
    lab = sim_lab()
    async with chat(lab, Backends([MIX, outcome_of(0), "unused"])) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("mix")
        await term.wait_for("approve? ")
        (request,) = lab.approvals.pending()
        lab.approvals.resolve(request.id, approved=False, approver="ana", channel="console")
        await term.wait_for(f"approval {request.id} was already declined by ana (console)")
        assert "your answer is not needed" in term.text and "withdrawn or expired" not in term.text
        await term.wait_for("call failed")
        keyboard.type("/quit")
        assert await finish(task) == 0


async def test_a_reset_that_cannot_be_recorded_says_the_stop_is_still_engaged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab = sim_lab()

    async def unrecorded(**_: Any) -> None:
        raise AuditError(
            "the emergency stop was not reset and stays engaged: the audit log cannot be written",
            hint="Free disk space.",
        )

    async with chat(lab, Backends(["unused"])) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("!")
        await term.wait_for("stays engaged until an operator resets it")
        monkeypatch.setattr(lab, "reset_emergency_stop", unrecorded)
        keyboard.type("/reset")
        await term.wait_for("Why is it safe to continue?")
        keyboard.type("the plate was removed")
        await term.wait_for("Type the word reset")
        keyboard.type("reset")
        await term.wait_for("The emergency stop is STILL ENGAGED: the emergency stop was not reset")
        assert engaged(lab)
        keyboard.type("/quit")
        assert await finish(task) == 0


async def test_after_the_grace_period_such_lines_are_messages_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("labmux.chat.ANSWER_GRACE_S", 0.0)
    lab = sim_lab(SafetyPolicy(approval_timeout_s=0.05))
    backends = Backends([MIX, outcome_of(0), "Yes to you too."])
    async with chat(lab, backends) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("mix")
        await term.wait_for("call failed")
        await term.idle()
        keyboard.type("yes")
        await term.wait_for("Yes to you too.")
        keyboard.type("/quit")
        assert await finish(task) == 0
    assert backends.last.user_texts == ["mix", "yes"]


async def test_one_shot_and_non_interactive_have_no_approver() -> None:
    lab = sim_lab()
    term = Terminal()
    async with lab:
        code = await run_chat(
            lab,
            Toolset(lab),
            lambda: ScriptedBackend([MIX, outcome_of(0)]),
            operator="kim",
            prompt="mix",
            out=term,
            err=Terminal(),
            interactive=False,
            color=False,
            sigint=CtrlC(),
        )
    assert code == 0
    assert "approve?" not in term.text
    assert "no approval channel" in term.text
    assert "[turn finished: end]" in term.text


# -- the emergency stop ----------------------------------------------------------------------------


async def test_bang_stops_everything_mid_turn_without_a_question() -> None:
    lab = sim_lab(SafetyPolicy(confirm_at=None))
    backend = Blocking(["never said"])
    async with chat(lab, lambda: backend) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        hs = lab.device("hs_1")
        assert isinstance(hs, ToyHeaterShaker)
        hs.speed = 800.0  # it is shaking
        keyboard.type("do something long")
        await term.wait_for("Working on it")
        keyboard.type("!")
        await term.wait_for("Accepted the stop: cf_1, hs_1, scale_1")
        # Accepted is not "at rest": the lab's own sentence says what it means.
        await term.wait_for("Parts that were moving may still be coming to rest")
        assert "confirmed their safe state" not in term.text
        assert lab.estop.engaged and hs.speed == 0.0 and hs.stops >= 1
        assert "[interrupted]" in term.text and backend.cancelled == 1
        assert "?" not in term.after("EMERGENCY STOP - stopping")[:40]
        await term.wait_for("stays engaged until an operator resets it")
        keyboard.type("/quit")
        assert await finish(task) == 0
    assert any("engaged the emergency stop" in note for note in backend.notes)
    assert (
        "Devices that accepted the stop (parts that were moving may still be coming to rest): cf_1, hs_1, scale_1"
    ) in backend.notes[-1]


async def test_estop_with_a_reason_during_an_approval_prompt() -> None:
    lab = sim_lab()
    reasons: list[str] = []
    lab.events.add_listener(
        lambda e: reasons.append(e.data.get("reason", "")) if e.type == "estop.engaged" else None
    )
    async with chat(lab, Backends([MIX, outcome_of(0)])) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("mix")
        await term.wait_for("approve? ")
        keyboard.type("/estop smoke from the shaker")
        await term.wait_for("Accepted the stop:")
        await term.wait_for("withdrawn or expired")
        assert reasons == ["smoke from the shaker"]
        assert not lab.approvals.pending()
        keyboard.type("yes")  # an answer to the withdrawn prompt: discarded
        await term.wait_for("Discarded")
        keyboard.type("/quit")
        assert await finish(task) == 0
    hs = lab.device("hs_1")
    assert (
        isinstance(hs, ToyHeaterShaker)
        and hs.speed == 0.0
        and ("start_mixing", {"speed_rpm": 300.0, "duration_s": None}) not in hs.calls
    )


async def test_a_device_that_does_not_confirm_is_shown_prominently() -> None:
    lab = sim_lab(SafetyPolicy(stop_timeout_s=0.05))
    scale = lab.device("scale_1")
    assert isinstance(scale, ToyScale)
    scale.unreachable = True
    async with chat(lab, Backends()) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("!")
        await term.wait_for("!! scale_1 DID NOT CONFIRM A SAFE STATE")
        await term.wait_for("NOT ALL DEVICES CONFIRMED A SAFE STATE")
        keyboard.type("/quit")
        assert await finish(task) == 0


async def test_reset_asks_for_a_note_and_the_word() -> None:
    lab = sim_lab()
    backends = Backends()
    async with chat(lab, backends) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("/reset")
        await term.wait_for("The emergency stop is not engaged.")
        keyboard.type("!")
        await term.wait_for("stays engaged until an operator resets it")
        keyboard.type("/reset")
        await term.wait_for("Why is it safe to continue?")
        keyboard.type("")
        await term.wait_for("Reset cancelled")
        assert lab.estop.engaged
        keyboard.type("/reset")
        await term.wait_for("Why is it safe to continue?", count=2)
        keyboard.type("checked the shaker, plate removed")
        await term.wait_for("Type the word reset")
        keyboard.type("yes")
        await term.wait_for("Reset cancelled", count=2)
        assert lab.estop.engaged
        keyboard.type("/reset")
        await term.wait_for("Why is it safe to continue?", count=3)
        keyboard.type("checked the shaker, plate removed")
        await term.wait_for("Type the word reset", count=2)
        keyboard.type("reset")
        await term.wait_for("The emergency stop was released by kim.")
        assert engaged(lab) is False
        keyboard.type("/quit")
        assert await finish(task) == 0
    assert any("reset by kim" in note for note in backends.last.notes)


async def test_a_lab_started_under_the_stop_says_what_is_not_connected_and_reset_connects_it() -> None:
    lab = sim_lab()
    await lab.emergency_stop("stopped before the start")
    async with chat(lab, Backends()) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("/status")
        await term.wait_for("pending approvals: 0")
        assert "  hs_1: disconnected (not connected: the emergency stop is engaged)" in term.text
        keyboard.type("/devices")
        await term.wait_for("disconnected (not connected: the emergency stop is engaged)  toy.heater_shaker")
        keyboard.type("/reset")
        await term.wait_for("Why is it safe to continue?")
        assert (
            "It also connects cf_1, hs_1, scale_1, which were not connected while it was engaged" in term.text
        )
        keyboard.type("nothing was wrong; a test")
        await term.wait_for("Type the word reset")
        keyboard.type("reset")
        await term.wait_for("Connected: cf_1, hs_1, scale_1")
        assert lab.device("hs_1").state.value == "idle"
        keyboard.type("/quit")
        assert await finish(task) == 0


async def test_the_reset_lists_what_connecting_each_held_back_device_does_before_it_asks() -> None:
    class HomingShaker(ToyHeaterShaker):
        connect_effects = "initialises the shaker: homes the plate clamp"

    lab = Lab("bench 7", description="A simulated bench for tests.")
    lab.add_device(HomingShaker("hs_1", name="Heater-shaker", simulated=True))
    lab.add_device(ToyScale("scale_1", simulated=True))
    await lab.emergency_stop("stopped before the start")
    async with chat(lab, Backends()) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("/reset")
        await term.wait_for("Why is it safe to continue?")
        text = term.text
        assert "  hs_1 - initialises the shaker: homes the plate clamp" in text
        assert (
            "  scale_1 - its driver declares no effect of connecting (it may still initialise the instrument)"
            in text
        )
        assert text.index("hs_1 - initialises") < text.index("Why is it safe to continue?")
        keyboard.type("")
        await term.wait_for("Reset cancelled")
        assert engaged(lab) and lab.device("hs_1").state.value == "disconnected"
        keyboard.type("/quit")
        assert await finish(task) == 0


async def test_a_device_that_cannot_be_connected_after_the_reset_is_named() -> None:
    lab = sim_lab()
    await lab.emergency_stop("stopped before the start")

    async def unplugged() -> None:
        raise OSError("no answer on the port")

    async with chat(lab, Backends()) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        lab.device("scale_1").on_connect = unplugged  # type: ignore[method-assign]
        keyboard.type("/reset")
        await term.wait_for("Why is it safe to continue?")
        keyboard.type("checked")
        await term.wait_for("Type the word reset")
        keyboard.type("reset")
        # V1: no front end reconnects a single device; the line says what does.
        await term.wait_for("fix it, then restart labmux, which connects it")
        assert "!! scale_1 could not be connected: " in term.text and "no answer on the port" in term.text
        assert "Connected: cf_1, hs_1" in term.text
        keyboard.type("/quit")
        assert await finish(task) == 0


# -- slash commands --------------------------------------------------------------------------------


async def test_help_status_devices_device_and_unknown() -> None:
    async with chat(sim_lab(), Backends()) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("/help")
        await term.wait_for("/stop-turn")
        keyboard.type("/status")
        await term.wait_for("pending approvals: 0")
        assert "emergency stop: not engaged" in term.text and "  hs_1: idle" in term.text
        keyboard.type("/devices")
        await term.wait_for("capabilities: toy_scale")
        keyboard.type("/device scale_1")
        await term.wait_for('"tare"')
        keyboard.type("/device nope")
        await term.wait_for("error: no device with id 'nope'")
        keyboard.type("/frobnicate")
        await term.wait_for("Unknown command '/frobnicate'. Known: /help")
        keyboard.type("/stop-turn")
        await term.wait_for("No turn is running.")
        keyboard.type("/quit")
        assert await finish(task) == 0


async def test_stop_and_cancel_act_as_the_operator() -> None:
    lab = sim_lab(SafetyPolicy(confirm_at=None, duplicate_window_s=0), step_s=0.05)
    backends = Backends()
    async with chat(lab, backends) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        model_ctx = CallContext(actor="model:other", source="mcp", session_id="s-other")
        first = await lab.submit("hs_1", "run_program", {"steps": 100}, ctx=model_ctx)
        keyboard.type(f"/cancel {first.id}")  # somebody else's job: only an operator may cancel it
        await term.wait_for(f"{first.id} cancelled")
        assert first.finished
        second = await lab.submit("hs_1", "run_program", {"steps": 100}, ctx=model_ctx)
        await asyncio.sleep(0.01)
        keyboard.type("/stop hs_1")
        await term.wait_for("hs_1 accepted the stop")
        await term.wait_for(f"cancelled jobs: {second.id}")
        assert second.finished
        keyboard.type("/cancel job-nope")
        await term.wait_for("error: no job with id 'job-nope'")
        keyboard.type("/stop")
        await term.wait_for("usage: /stop DEVICE")
        keyboard.type("/quit")
        assert await finish(task) == 0
    notes = backends.last.notes
    assert any(f"cancelled job {first.id}" in note for note in notes)
    assert any("stopped device hs_1" in note for note in notes)


async def test_new_starts_a_fresh_conversation() -> None:
    backends = Backends(["first"], ["second"])
    async with chat(sim_lab(), backends) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("one")
        await term.wait_for("first")
        await term.idle()
        keyboard.type("/new")
        await term.wait_for("A new conversation with scripted-model has begun.")
        keyboard.type("two")
        await term.wait_for("second")
        keyboard.type("/quit")
        assert await finish(task) == 0
    assert [b.user_texts for b in backends.made] == [["one"], ["two"]]
    assert backends.closed == backends.made


async def test_text_typed_during_a_turn_is_not_sent_and_stop_turn_interrupts() -> None:
    backend = Blocking(["later"])
    async with chat(sim_lab(), lambda: backend) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("start")
        await term.wait_for("Working on it")
        keyboard.type("and another thing")
        await term.wait_for("The model is still working - /stop-turn or Ctrl-C interrupts it")
        keyboard.type("/stop-turn")
        await term.wait_for("[interrupted] The turn was interrupted; the lab was not.")
        await term.wait_for("An interruption cancels nothing")  # the agent's own notice
        keyboard.type("/quit")
        assert await finish(task) == 0
    assert backend.user_texts == ["start"]


# -- lab events ------------------------------------------------------------------------------------


async def test_background_events_are_shown_and_important_ones_told_to_the_model() -> None:
    lab = sim_lab(SafetyPolicy(confirm_at=None), step_s=0.002)
    program = call("execute_command", device_id="hs_1", command="run_program", params={"steps": 20}, wait_s=0)
    backends = Backends([program, "Started it."])
    async with chat(lab, backends) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("run the program")
        await term.wait_for("Started it.")
        await term.wait_for(re.compile(r"^\[lab\] job-[0-9a-f]+ hs_1\.run_program succeeded$", re.M))
        hs = lab.device("hs_1")
        assert isinstance(hs, ToyHeaterShaker)
        hs.fail_next = RuntimeError("heater fault")
        other = CallContext(actor="model:other", source="mcp")
        await lab.submit("hs_1", "set_target_temperature", {"temperature_c": 40}, ctx=other)
        await term.wait_for(re.compile(r"^\[lab\] job-[0-9a-f]+ hs_1\.set_target_temperature failed", re.M))
        lab.estop.engage("from the console", "operator:lee")  # as the console's own path does
        lab.events.publish("estop.engaged", lab.estop.to_dict())
        await term.wait_for("[lab] EMERGENCY STOP ENGAGED by operator:lee: from the console.")
        keyboard.type("/quit")
        assert await finish(task) == 0
    assert any("engaged by operator:lee" in note for note in backends.last.notes)


async def test_a_failure_of_this_conversations_job_reaches_the_model() -> None:
    lab = sim_lab(SafetyPolicy(confirm_at=None), step_s=0.05)
    program = call(
        "execute_command", device_id="hs_1", command="run_program", params={"steps": 100}, wait_s=0
    )
    backends = Backends([program, "Started it."])
    async with chat(lab, backends) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("run the program")
        await term.wait_for("Started it.")
        job = lab.jobs.active()[0]
        await lab.cancel(job.id, ctx=CallContext(actor="operator:lee", operator=True))
        await term.wait_for(f"[lab] {job.id} hs_1.run_program cancelled")
        keyboard.type("/quit")
        assert await finish(task) == 0
    assert any(f"job {job.id} (hs_1.run_program) ended: cancelled" in note for note in backends.last.notes)


# -- Ctrl-C ----------------------------------------------------------------------------------------


async def test_ctrl_c_interrupts_a_turn_not_the_lab() -> None:
    lab = sim_lab(SafetyPolicy(confirm_at=None), step_s=0.05)
    backend = Blocking(["unused"])
    async with chat(lab, lambda: backend) as (keyboard, term, _e, ctrl_c, task):
        await term.wait_for("/help")
        job = await lab.submit("hs_1", "run_program", {"steps": 100}, ctx=CallContext())
        keyboard.type("go")
        await term.wait_for("Working on it")
        ctrl_c.press()
        await term.wait_for("Jobs keep running")
        assert not job.finished and not lab.estop.engaged
        assert not task.done()
        keyboard.type("/cancel " + job.id)
        await term.wait_for(f"{job.id} cancelled")
        keyboard.type("/quit")
        assert await finish(task) == 0


async def test_ctrl_c_refuses_an_open_approval() -> None:
    lab = sim_lab()
    async with chat(lab, Backends([MIX, outcome_of(0)])) as (keyboard, term, _e, ctrl_c, task):
        await term.wait_for("/help")
        keyboard.type("mix")
        await term.wait_for("approve? ")
        ctrl_c.press()
        await term.wait_for("refused; nothing of it runs")
        await term.wait_for("[interrupted]")
        keyboard.type("/quit")
        assert await finish(task) == 0
    hs = lab.device("hs_1")
    assert isinstance(hs, ToyHeaterShaker) and hs.speed == 0.0


async def test_ctrl_c_twice_at_the_prompt_leaves() -> None:
    async with chat(sim_lab(), Backends()) as (_keyboard, term, _e, ctrl_c, task):
        await term.wait_for("/help")
        ctrl_c.press()
        await term.wait_for("Ctrl-C again within 2 s")
        assert not task.done()
        ctrl_c.press()
        assert await finish(task) == 0


async def test_ctrl_c_presses_far_apart_do_not_leave(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("labmux.chat.DOUBLE_CTRL_C_S", -1.0)  # every press is "too late"
    async with chat(sim_lab(), Backends()) as (keyboard, term, _e, ctrl_c, task):
        await term.wait_for("/help")
        ctrl_c.press()
        ctrl_c.press()
        await term.wait_for("Ctrl-C again within", count=2)
        assert not task.done()
        keyboard.type("/quit")
        assert await finish(task) == 0


# -- leaving ---------------------------------------------------------------------------------------


@pytest.fixture
def long_job_lab() -> Lab:
    return sim_lab(SafetyPolicy(confirm_at=None), step_s=0.05)


async def test_leaving_with_active_jobs_offers_to_stop_everything(long_job_lab: Lab) -> None:
    lab = long_job_lab
    async with chat(lab, Backends()) as (keyboard, term, err, _c, task):
        await term.wait_for("/help")
        job = await lab.submit("hs_1", "run_program", {"steps": 100}, ctx=CallContext())
        keyboard.type("/quit")
        await term.wait_for("Stop all devices now? [y/N]")
        assert f"{job.id} hs_1.run_program" in term.text
        assert "NO DEVICE IS STOPPED" in term.text and "may still be running: hs_1" in term.text
        keyboard.type("y")
        assert await finish(task) == 0
        assert lab.estop.engaged and job.finished
        assert "stays engaged until an operator resets it (labmux estop reset" in term.text
        assert err.text == ""


async def test_leaving_with_active_jobs_and_no_leaves_them(long_job_lab: Lab) -> None:
    lab = long_job_lab
    async with chat(lab, Backends()) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        job = await lab.submit("hs_1", "run_program", {"steps": 100}, ctx=CallContext())
        keyboard.type("/quit")
        await term.wait_for("Stop all devices now? [y/N]")
        keyboard.type("")
        assert await finish(task) == 0
        assert not lab.estop.engaged and not job.finished
        assert "Leaving without stopping: hs_1 may still be running." in term.text


async def test_end_of_input_with_active_jobs_lists_them_on_stderr(long_job_lab: Lab) -> None:
    lab = long_job_lab
    async with chat(lab, Backends()) as (keyboard, term, err, _c, task):
        await term.wait_for("/help")
        job = await lab.submit("hs_1", "run_program", {"steps": 100}, ctx=CallContext())
        keyboard.eof()
        assert await finish(task) == 0
        assert "Stop all devices" not in term.text
        assert job.id in err.text and "Devices that may still be running: hs_1." in err.text
        assert not lab.estop.engaged


async def test_end_of_input_during_a_turn_interrupts_it_and_closes_everything() -> None:
    backend = Blocking(["unused"])
    async with chat(sim_lab(), lambda: backend) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("go")
        await term.wait_for("Working on it")
        keyboard.eof()
        assert await finish(task) == 0
    assert backend.cancelled == 1 and keyboard.closed


async def test_a_backend_that_cannot_start_ends_with_one_message() -> None:
    from labmux.errors import ConfigurationError

    def broken() -> ScriptedBackend:
        raise ConfigurationError("no credentials for the model", hint="Run 'ant auth login'.")

    async with chat(sim_lab(), broken) as (_k, term, _e, _c, task):
        assert await finish(task) == 1
    assert "error: no credentials for the model\nhint: Run 'ant auth login'." in term.text


# -- without a terminal ----------------------------------------------------------------------------


async def test_piped_input_is_taken_in_order() -> None:
    backends = Backends(["one done", "two done"])
    async with chat(sim_lab(), backends, interactive=False) as (keyboard, term, _e, _c, task):
        keyboard.type("first", "/status", "second")
        keyboard.eof()
        assert await finish(task) == 0
    text = term.text
    assert text.index("one done") < text.index("pending approvals: 0") < text.index("two done")
    assert backends.last.user_texts == ["first", "second"]
    assert "> " not in text  # no prompt without a terminal


async def test_piped_reset_is_refused() -> None:
    lab = sim_lab()
    async with chat(lab, Backends(), interactive=False) as (keyboard, term, _e, _c, task):
        keyboard.type("!")
        await term.wait_for("stays engaged")
        keyboard.type("/reset", "reset")
        keyboard.eof()
        assert await finish(task) == 0
    assert "/reset needs a person at a terminal" in term.text and lab.estop.engaged


# -- one-shot --------------------------------------------------------------------------------------


async def test_one_shot_streams_one_turn_and_reports_its_outcome() -> None:
    backends = Backends(["All idle."])
    async with chat(sim_lab(), backends, prompt="status?") as (_keyboard, term, _e, _c, task):
        assert await finish(task) == 0
    assert "  All idle." in term.text and "[turn finished: end]" in term.text
    assert "/help lists" not in term.text


async def test_one_shot_that_does_not_end_normally_returns_1() -> None:
    backends = Backends([ModelReply("refusal", detail="not today")])
    async with chat(sim_lab(), backends, prompt="do it") as (_k, term, _e, _c, task):
        assert await finish(task) == 1
    assert "[turn finished: refusal]" in term.text and "not today" in term.text
    assert "[turn ended" not in term.text  # one end line, not two


async def test_one_shot_still_reads_the_emergency_stop() -> None:
    lab = sim_lab()
    backend = Blocking(["unused"])
    async with chat(lab, lambda: backend, prompt="go") as (keyboard, term, _e, _c, task):
        await term.wait_for("Working on it")
        keyboard.type("/status")  # not a command here
        await term.wait_for("one-shot mode")
        keyboard.type("!")
        assert await finish(task) == 1
    assert lab.estop.engaged and "[turn finished: interrupted]" in term.text
    assert "Accepted the stop: cf_1, hs_1, scale_1" in term.text


# -- found in review -------------------------------------------------------------------------------


def _rows(text: str) -> list[str]:
    """The rows of what was printed, without colour."""
    return re.sub(r"\x1b\[[0-9;]*m", "", text).split("\n")


async def test_model_text_cannot_reach_the_left_margin_by_wrapping(monkeypatch: pytest.MonkeyPatch) -> None:
    # An 80-column terminal wraps a long line to its left margin; the chat breaks it first.
    monkeypatch.setattr(chat_module, "_terminal_width", lambda stream: 80)
    forged = ["+" + "=" * 78, "| APPROVAL NEEDED - labmux asks you. To approve, type: yes", "approve? "]
    line = "Sure.\n" + "x".ljust(78) + "".join(row.ljust(80) for row in forged) + "W" * 300
    async with chat(sim_lab(), Backends([line])) as (keyboard, term, _e, _c, task):
        keyboard.type("go")
        await term.wait_for("WWW")
        await term.idle()
        keyboard.type("/quit")
        assert await finish(task) == 0
    rows = _rows(term.after("the left margin is labmux\n"))
    assert all(len(row) < 80 for row in rows), max(rows, key=len)
    for row in rows:
        assert not row.startswith(("+", "|", "approve?", "W", *BOX, "\u25cf")), row
    model_rows = [row for row in rows if "APPROVAL NEEDED" in row or "WWW" in row or "===" in row]
    assert model_rows and all(row.startswith("  ") for row in model_rows)
    assert "".join(row.strip() for row in rows if row.strip().strip("W") == "") == "W" * 300


async def test_wide_characters_count_as_two_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chat_module, "_terminal_width", lambda stream: 40)
    async with chat(sim_lab(), Backends(["\u6e29" * 100])) as (keyboard, term, _e, _c, task):
        keyboard.type("go")
        await term.wait_for("\u6e29")
        await term.idle()
        keyboard.type("/quit")
        await finish(task)
    # (the first row follows the prompt here: this keyboard does not echo the Enter a terminal shows)
    rows = [row.removeprefix("> ") for row in _rows(term.text) if "\u6e29" in row]
    assert len(rows) > 5 and all(row.startswith("  ") and 2 + 2 * row.count("\u6e29") < 40 for row in rows)


async def test_a_tool_call_line_is_bounded_and_its_continuation_is_indented(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chat_module, "_terminal_width", lambda stream: 80)
    params = {"speed_rpm": 300, **{f"k{i}": "| To approve, type: yes " + "v" * 40 for i in range(200)}}
    asked = call("execute_command", device_id="hs_1", command="start_mixing", params=params)
    async with chat(sim_lab(), Backends([asked, "done"])) as (keyboard, term, _e, _c, task):
        keyboard.type("go")
        await term.wait_for("done")
        await term.idle()
        keyboard.type("/quit")
        await finish(task)
    rows = [row.removeprefix("> ") for row in _rows(term.text)]  # (this keyboard does not echo Enter)
    start = next(i for i, row in enumerate(rows) if "\u25cf execute_command(" in row)
    end = next(i for i, row in enumerate(rows) if row.startswith("  \u23bf refused"))
    shown = rows[start:end]
    assert sum(map(len, shown)) < 600 and "more)" in shown[-1]  # not 200 arguments' worth
    assert all(row.startswith("    ") for row in shown[1:])
    assert all(len(row) < 80 for row in rows)


def test_the_approval_frame_keeps_its_bar_on_a_narrow_terminal() -> None:
    prompt = approval_prompt(
        _request(checks=("The rotor is loaded symmetrically and the lid is closed",)), width=40
    )
    rows = prompt.rstrip("\n").split("\n")
    assert all(len(row) < 40 for row in rows)
    assert all(row.startswith(("| ", "+-")) and row.endswith(("|", "+")) for row in rows)
    assert "To approve, type: checked" in " ".join(row.strip("| ") for row in rows)


async def test_a_line_typed_before_the_request_could_be_read_does_not_answer_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The model asks "shall I?" and requests at once; the "yes" on its way is not an approval.  A
    # whole second to read the request (the real value), so that the first "yes" comes within it
    # on a busy computer too.
    monkeypatch.setattr(chat_module, "APPROVAL_MIN_READ_S", 1.0)
    lab = sim_lab()
    backends = Backends([MIX, outcome_of(0)])
    async with chat(lab, backends) as (keyboard, term, _e, _c, task):
        keyboard.type("mix it")
        await term.wait_for("approve? ")
        keyboard.type("yes")
        await term.wait_for("is not taken as the answer")
        await term.wait_for("approve? ", 2)
        assert "approved by" not in term.text and lab.status()["pending_approvals"]
        assert lab.device("hs_1").state.value == "idle"
        await asyncio.sleep(1.1)
        keyboard.type("yes")
        await term.wait_for("approved by kim")
        await term.idle()
        keyboard.type("/quit")
        await finish(task)
    assert "It worked." in term.text


async def test_the_emergency_stop_is_never_too_early(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chat_module, "APPROVAL_MIN_READ_S", 30.0)
    lab = sim_lab()
    async with chat(lab, Backends([MIX, "stopped"])) as (keyboard, term, _e, _c, task):
        keyboard.type("mix it")
        await term.wait_for("approve? ")
        keyboard.type("!")
        await term.wait_for("stays engaged")
        assert engaged(lab)
        keyboard.type("/quit")
        await finish(task)


async def test_terminal_approver_does_not_take_a_line_that_came_too_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chat_module, "APPROVAL_MIN_READ_S", 0.1)
    out = Terminal()
    typed: asyncio.Queue[str | None] = asyncio.Queue()
    typed.put_nowait("yes")  # typed ahead, before the prompt existed

    approve = terminal_approver("kim", read_line=typed.get, out=out, color=False)
    asking = asyncio.ensure_future(approve(_request()))
    await out.wait_for("is not taken as the answer")
    assert not asking.done()
    await asyncio.sleep(0.12)
    typed.put_nowait("yes")
    decision = await asyncio.wait_for(asking, TIMEOUT_S)
    assert decision is not None and decision.approved


async def test_a_lab_event_below_an_open_question_shows_the_question_mark_again(long_job_lab: Lab) -> None:
    lab = long_job_lab
    async with chat(lab, Backends()) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        await lab.submit("hs_1", "run_program", {"steps": 100}, ctx=CallContext())
        keyboard.type("/quit")
        await term.wait_for("Stop all devices now? [y/N]")
        ana = CallContext(actor="ana", source="console", operator=True)
        await lab.emergency_stop("smoke in the hood", ctx=ana)
        await term.wait_for("EMERGENCY STOP ENGAGED by ana")
        async with asyncio.timeout(TIMEOUT_S):  # the question still waits, and says so below the news
            while not term.text.endswith("? "):
                await asyncio.sleep(0.005)
        keyboard.type("")
        assert await finish(task) == 0
    assert engaged(lab)


async def test_end_of_input_does_not_end_a_one_shot_turn() -> None:
    backend = Blocking(["All done."])
    async with chat(sim_lab(), lambda: backend, prompt="go", interactive=False) as (
        keyboard,
        term,
        _e,
        _c,
        task,
    ):
        await term.wait_for("Working on it")
        keyboard.eof()
        await asyncio.sleep(0.05)
        assert not task.done() and backend.cancelled == 0
        backend.release.set()
        assert await finish(task) == 0
    assert "[turn finished: end]" in term.text


async def test_without_a_keyboard_the_banner_does_not_promise_the_stop_line() -> None:
    lab = sim_lab()
    term = Terminal()
    async with lab:
        code = await run_chat(
            lab, Toolset(lab), Backends(["Hello."]), operator="kim", prompt="hi", out=term, err=Terminal()
        )
    assert code == 0 and "Hello." in term.text
    assert "Type ! and Enter" not in term.text and "No keyboard is read here" in term.text


class Stubborn(ScriptedBackend):
    """A model library that does not let go when it is cancelled, until the test says so."""

    def __init__(self) -> None:
        super().__init__([], model="stubborn")
        self.let_go = asyncio.Event()

    async def generate(self, sink: Any = None) -> ModelReply:
        if sink is not None:
            sink.text("Let me think")
        while not self.let_go.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await self.let_go.wait()
        raise asyncio.CancelledError


async def test_a_backend_that_does_not_let_go_cannot_keep_the_person_in_the_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chat_module, "TURN_STOP_TIMEOUT_S", 0.05)
    lab = sim_lab()
    backend = Stubborn()
    async with chat(lab, lambda: backend) as (keyboard, term, _e, ctrl_c, task):
        keyboard.type("go")
        await term.wait_for("Let me think")
        ctrl_c.press()
        keyboard.type("!")  # the stop does not depend on the model
        await term.wait_for("stays engaged")
        assert engaged(lab)
        keyboard.type("/quit")
        try:
            assert await finish(task) == 0
            assert "did not stop within" in term.text
        finally:
            backend.let_go.set()
            await asyncio.sleep(0.01)


async def test_help_lists_the_saved_automation_commands() -> None:
    async with chat(sim_lab(), Backends()) as (keyboard, term, _e, _c, task):
        await term.wait_for("/help")
        keyboard.type("/help")
        await term.wait_for("/automations            the saved automations")
        assert "/save NAME [JOB]" in term.text and "/load NAME" in term.text
        keyboard.type("/automations")
        await term.wait_for("Saved automations are not available here")
        keyboard.type("/quit")
        assert await finish(task) == 0


# -- the look: marks, colour, spacing ---------------------------------------------------------------


async def test_a_terminal_without_unicode_gets_ascii_marks() -> None:
    term = Terminal(encoding="ascii")  # it fails on any character it cannot take
    async with chat(sim_lab(), Backends([MIX, outcome_of(0)]), out=term) as (keyboard, _t, _e, _c, task):
        await term.wait_for("/help")
        assert "+" + "-" * 78 + "+\n| labmux chat" in term.text
        assert "! stops everything - /help lists the commands - the left margin is labmux\n> " in term.text
        keyboard.type("mix")
        await term.wait_for("approve? ")
        assert "\n* execute_command(hs_1.start_mixing speed_rpm=300)\n" in term.text
        frame = term.after("execute_command(hs_1.start_mixing speed_rpm=300)\n\n").split("approve? ")[0]
        assert frame.startswith("+---") and all(row.startswith(("| ", "+-")) for row in frame.splitlines())
        keyboard.type("y")  # not the word: refused
        await term.wait_for("call failed")
        assert re.search(r"^  -> refused job-[0-9a-f]+ denied: ", term.text, re.M)
        await term.idle()
        keyboard.type("/jobs")
        await term.wait_for("(/jobs JOB shows all of one job)")
        # (this keyboard does not echo the Enter a terminal shows: the first row follows the prompt)
        assert re.search(r"^(> )?\* job-[0-9a-f]+ hs_1\.start_mixing denied", term.text, re.M)
        keyboard.type("/quit")
        assert await finish(task) == 0


async def test_the_bullet_of_a_call_says_how_it_went(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chat_module, "_terminal_width", lambda stream: 100)
    warm = call(
        "execute_command", device_id="hs_1", command="set_target_temperature", params={"temperature_c": 37}
    )
    bad = call("execute_command", device_id="hs_9", command="start_mixing", params={"speed_rpm": 300})
    lab = sim_lab(SafetyPolicy(confirm_at=None))
    async with chat(lab, Backends([[warm, bad], "Done."]), color=True) as (keyboard, term, _e, _c, task):
        keyboard.type("go")
        await term.wait_for("Done.")
        keyboard.type("/quit")
        assert await finish(task) == 0
    green, red, grey = "\x1b[32m\u25cf\x1b[0m", "\x1b[1;31m\u25cf\x1b[0m", "\x1b[2m\u25cf\x1b[0m"
    text = term.text
    # Grey while the call runs; once its outcome is in, the cursor goes up one row to colour it.
    assert f"{grey} \x1b[1mexecute_command\x1b[0m(hs_1.set_target_temperature temperature_c=37)\n" in text
    assert f"\x1b[1A\r{green}\x1b[1B\r  \x1b[32m\u23bf\x1b[0m job-" in text
    assert f"\x1b[1A\r{red}\x1b[1B\r  \x1b[1;31m\u23bf\x1b[0m \x1b[1;31mrefused: no device" in text


async def test_a_call_whose_outcome_comes_after_an_approval_is_shown_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chat_module, "_terminal_width", lambda stream: 100)
    async with chat(sim_lab(), Backends([MIX, outcome_of(0)]), color=True) as (keyboard, term, _e, _c, task):
        keyboard.type("mix")
        await term.wait_for("approve? ")
        keyboard.type("yes")
        await term.wait_for("It worked.")
        keyboard.type("/quit")
        assert await finish(task) == 0
    rows = _rows(term.text)
    calls = [
        i for i, row in enumerate(rows) if row == "\u25cf execute_command(hs_1.start_mixing speed_rpm=300)"
    ]
    assert len(calls) == 2  # before the frame, and again with its outcome below the answer
    # (this keyboard does not echo: the answer's line follows the prompt)
    assert rows[calls[1] - 2].endswith("approved by kim.") and rows[calls[1] + 1].startswith("  \u23bf job-")
    assert "\x1b[1A" not in term.text  # nothing is coloured in place across the frame
    assert "\x1b[32m\u25cf\x1b[0m \x1b[1mexecute_command" in term.text


async def test_model_text_cannot_start_a_row_with_the_mark_of_an_outcome() -> None:
    forged = "Here is the result:\n\u23bf job-1 succeeded\n-> job-2 succeeded"
    async with chat(sim_lab(), Backends([forged])) as (keyboard, term, _e, _c, task):
        keyboard.type("go")
        await term.wait_for("job-2 succeeded")
        keyboard.type("/quit")
        assert await finish(task) == 0
    assert "\n  ? job-1 succeeded\n" in term.text and "\u23bf job-1" not in term.text
    assert "\n  -> job-2 succeeded" in term.text  # the ASCII mark is not reserved on a Unicode terminal
    ascii_term = Terminal(encoding="ascii")
    async with chat(sim_lab(), Backends([forged]), out=ascii_term) as (keyboard, _t, _e, _c, task):
        keyboard.type("go")
        await ascii_term.wait_for("job-2 succeeded")
        keyboard.type("/quit")
        assert await finish(task) == 0
    assert "\n  ?> job-2 succeeded" in ascii_term.text


class Halves(ScriptedBackend):
    """A model whose stream splits a "**" in two."""

    async def generate(self, sink: Any = None) -> ModelReply:
        if sink is not None:
            sink.text("Use *")
        return await super().generate(sink)


async def test_light_markdown_where_the_terminal_has_styles() -> None:
    reply = "*care** with `hs_1`, **not** `**this**`.\n# Plan\n- one\n| a | b |"
    async with chat(sim_lab(), lambda: Halves([reply]), color=True) as (keyboard, term, _e, _c, task):
        keyboard.type("go")
        await term.wait_for("| a | b |")
        keyboard.type("/quit")
        assert await finish(task) == 0
    text = term.text
    assert "Use \x1b[1mcare\x1b[0m with \x1b[36mhs_1,\x1b[0m" not in text  # the comma is not code
    assert "Use \x1b[1mcare\x1b[0m with \x1b[36mhs_1\x1b[0m," in text
    assert "\x1b[1mnot\x1b[0m" in text and "\x1b[36m**this**\x1b[0m" in text  # no bold inside code
    assert "\x1b[1m#\x1b[0m \x1b[1mPlan\x1b[0m" in text  # a heading is bold
    assert "  - one\n" in text and "  | a | b |" in text  # lists and tables as written
    # Without styles the text is shown exactly as written.
    async with chat(sim_lab(), lambda: Halves([reply])) as (keyboard, term, _e, _c, task):
        keyboard.type("go")
        await term.wait_for("| a | b |")
        keyboard.type("/quit")
        assert await finish(task) == 0
    assert "  Use **care** with `hs_1`, **not** `**this**`.\n  # Plan\n  - one\n  | a | b |" in term.text


async def test_a_blank_line_around_a_turn_and_a_hint_above_the_first_prompt() -> None:
    async with chat(sim_lab(), Backends(["\n\nThree devices are here."])) as (keyboard, term, _e, _c, task):
        await term.idle()
        hint = "! stops everything \u00b7 /help lists the commands \u00b7 the left margin is labmux"
        assert term.text.endswith(f"emergency stop).\n\n{hint}\n> ")
        keyboard.type("What is on the bench?")
        await term.wait_for("Three devices are here.")
        await term.idle()
        keyboard.type("/quit")
        assert await finish(task) == 0
    # (this keyboard does not echo the Enter a terminal shows; there the person's line ends the row)
    assert f"{hint}\n> \n  Three devices are here.\n\n> " in term.text
    assert term.text.count(hint) == 1
    async with chat(sim_lab(), Backends(["Hi."]), color=True) as (keyboard, term, _e, _c, task):
        await term.wait_for("\x1b[2m> \x1b[0m")
        assert f"\x1b[2m{hint}\x1b[0m\n\x1b[2m> \x1b[0m" in term.text  # quiet
        keyboard.type("/quit")
        assert await finish(task) == 0
