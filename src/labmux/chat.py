"""The terminal chat: a person, a model and a lab, in one terminal window.

``labmux chat`` is the plainest way to put a model in front of a lab.  The
person types requests; an :class:`~labmux.agent.Agent` lets the model operate
the lab through the eleven tools; and the same terminal is the *operator
channel*: approvals are answered here, and the emergency stop is one short
line away at every moment.  Because a person who is watching an instrument
must be able to stop it whatever the program is doing, the design starts
from the input side:

* **Input is read all the time.**  Lines arrive from a daemon thread that
  does a blocking ``readline()`` on stdin and hands each line to the event
  loop (portable, no extra dependency).  A line is looked at the moment it
  arrives - while the model is talking, while a tool runs, while an approval
  prompt is open - so ``!`` (or ``/estop [reason]``) engages the lab's
  emergency stop at once, without a question, and only then interrupts the
  turn.  The emergency stop runs in the lab's own task: nothing this module
  does afterwards can take it back.
* **The operator's prompt cannot be forged.**  Everything the model says is
  printed indented, with terminal control characters removed (escape
  sequences, carriage returns, bidirectional overrides ...), so model text can
  neither start at the left margin nor move the cursor.  On a terminal the
  chat breaks long lines itself, before the terminal would, and indents what
  it carried over - otherwise a long enough line of model text would wrap to
  the left margin and could draw a frame there.  Lines at the left margin
  are labmux's own (so is the marked outcome line under a tool call, below):
  the banner, tool calls, notices, and the approval frame,
  which shows :meth:`ApprovalRequest.render` - the request as labmux
  validated it - and is written in one piece.  The answer is the next line
  the person types; what counts as "yes" depends on the risk (``yes``,
  ``checked`` when there are points to verify in person, the request's
  digest when the risk is high), and anything else refuses.  A line that
  arrives before the request could have been read (:data:`APPROVAL_MIN_READ_S`)
  was typed for something else - a model can time its request to catch the
  "yes" a person is typing in reply to its question - and is not an answer.
* **Ctrl-C does one documented thing at each point**: it interrupts a turn
  (not the lab - jobs keep running, and the chat says how to stop them),
  refuses an open approval, cancels a question, and at the idle prompt it
  says how to leave; a second Ctrl-C within two seconds leaves.
* **Leaving is honest.**  Closing a lab cancels its jobs and stops no device.
  When jobs are still active the chat lists them and the devices they use,
  asks once whether to stop everything (``Lab.emergency_stop``, which then
  stays engaged until an operator resets it), and without a terminal prints
  the devices that may still be running to stderr.

The look follows the coding assistants people already know from a terminal,
quietly: the conversation is plain text with a blank line between its parts;
the model's text is indented and lightly rendered where the terminal has
styles (``**bold**``, `` `code` ``; lists and tables as written); a tool call
is one line at the margin - a bullet, the tool's name, its arguments in
parentheses - with its outcome on the next line behind a corner mark.  The
bullet is grey while the call runs and takes the outcome's colour when it is
in: in place (the cursor goes up to it and back) where the call's line is
still the last thing on a colour terminal, else the call's line is shown
again above its outcome (after an approval, say).  An indented row of model
text never starts with the corner mark (it is shown as ``?``), so an outcome
line cannot be imitated by the model.  Frames - the banner, the approval
prompt - and the marks are drawn with Unicode characters where the
terminal's encoding has them all, and with ``+ - | * ->`` where it does not.

Slash commands act as the operator directly on the lab - never through the
model - with ``CallContext(actor=operator, source="terminal", operator=True)``.
Events the current tool call did not cause (a job finishing in the
background, an emergency stop from the console) are printed as one line each,
and the important ones are told to the model with :meth:`Agent.note`.

:func:`terminal_approver` is the approval prompt on its own, for commands
that run one request at a time (``labmux call``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import signal
import sys
import threading
import unicodedata
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, TextIO

from labmux.agent import (
    Agent,
    AgentEvent,
    AgentLimits,
    ModelBackend,
    Notice,
    ReplyDiscarded,
    TextDelta,
    ThinkingDelta,
    ToolFinished,
    ToolStarted,
    TurnFinished,
)
from labmux.agent.loop import DEFAULT_LIMITS
from labmux.automations import AutomationStore, check_name, handback_text, step_lines
from labmux.context import Approver, CallContext
from labmux.errors import LabmuxError
from labmux.events import Event
from labmux.jobs import JobState
from labmux.lab import Lab, connect_effects_line
from labmux.safety.approval import ApprovalDecision, ApprovalRequest, one_line, plain
from labmux.tools import Toolset

__all__ = [
    "APPROVAL_MIN_READ_S",
    "DUPLICATE_TEXT",
    "REPLAYED_TEXT",
    "SigintInstaller",
    "StdinLines",
    "already_decided_text",
    "approval_prompt",
    "decide",
    "required_answer",
    "run_chat",
    "safe_text",
    "still_engaged_text",
    "terminal_approver",
]

log = logging.getLogger(__name__)

#: Installs a Ctrl-C handler (a plain callback, run in the event loop) and
#: returns the function that removes it again.  Injectable so that tests can
#: press Ctrl-C without a terminal.
SigintInstaller = Callable[[Callable[[], None]], Callable[[], None]]

#: For how long after an approval request was withdrawn lines that look like
#: an answer to it are discarded instead of being sent to the model.
ANSWER_GRACE_S = 5.0
#: A line that arrives sooner than this after an approval prompt was shown is
#: not taken as its answer: nobody reads a request that fast, so the line was
#: typed (or its Enter was already on its way) before the prompt existed.
APPROVAL_MIN_READ_S = 1.0
#: A second Ctrl-C at the idle prompt within this many seconds leaves.
DOUBLE_CTRL_C_S = 2.0
#: How long leaving (or ``/new``) waits for an interrupted turn and for the
#: backend to close.  A provider library that does not let go must not keep
#: the person from leaving the chat.
TURN_STOP_TIMEOUT_S = 5.0
#: The most that is shown of one tool call or of one outcome; the rest is in ``/jobs JOB``.
MAX_LINE_CHARS = 400
#: Columns kept for the indentation of a line the chat had to break.
_CONTINUED = "    "
#: How much of a value is shown on a tool line; ``/jobs JOB`` shows all of it.
SHORT_VALUE_CHARS = 60
SHORT_RESULT_CHARS = 100

_ESTOP_DEFAULT_REASON = "emergency stop typed at the terminal"
_TOO_EARLY = (
    "(That line came before the request above could be read, so it is not taken as the answer. "
    "Read the request, then answer.)"
)
_NOT_CONFIRMED = ("DID NOT CONFIRM A SAFE STATE", "NOT ALL DEVICES CONFIRMED A SAFE STATE")
#: Codes of outcomes the agent writes itself for calls it did not hand to the lab: shown as
#: "not run", never as a failure of an instrument.  The console page uses the same sets and words.
_NOT_RUN_CODES = frozenset({"skipped", "limit_reached", "not_run", "duplicate_call_id"})
#: Codes the agent writes for a call whose answer it does not have: the call may have been made
#: (a turn interrupted while it ran, a result that could not be read), so it is not "not run";
#: the message says what is known.
_NO_RESULT_CODES = frozenset({"interrupted", "internal_error"})
#: The colour of a job's bullet in ``/jobs`` by its status (grey for one still under way).
_STATUS_STYLES: dict[str, Style] = {
    "succeeded": "ok",
    "failed": "error",
    "denied": "error",
    "cancelled": "warning",
}
#: What two keys of a tool result mean, in the words every front end uses for them.
REPLAYED_TEXT = (
    "replayed: this request id was used before, so the lab answered with that job and started nothing new"
)
DUPLICATE_TEXT = (
    "already waiting: an identical request of this conversation is still waiting, so the lab answered "
    "with that job and started nothing new"
)
_ANSWER_WORDS = frozenset({"y", "yes", "n", "no", "ok", "checked", "approve", "approved"})
_HEX8 = re.compile(r"[0-9a-f]{8}")
_PLAIN_ARG = re.compile(r"[\w.:/+-]+")

#: Escape sequences as a whole (CSI, OSC, DCS/SOS/PM/APC, two-character
#: escapes, and their 8-bit forms), so that no fragment of one is shown.
_ESCAPES = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]?"
    r"|\x1b\][^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)?"
    r"|\x1b[PX^_][^\x1b\x9c]*(?:\x1b\\|\x9c)?"
    r"|\x1b[ -/]*[0-~]?"
    r"|\x9b[0-?]*[ -/]*[@-~]?"
    r"|[\x90\x98\x9d\x9e\x9f][^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)?"
)
#: Character categories that are never printed as they come: controls,
#: format characters (bidirectional overrides, zero-width marks), surrogates
#: and the Unicode line and paragraph separators.
_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})

_STYLES = {
    "dim": "\x1b[2m",
    "bold": "\x1b[1m",
    "ok": "\x1b[32m",
    "error": "\x1b[1;31m",
    "warning": "\x1b[33m",
    "frame": "\x1b[1;33m",
    "code": "\x1b[36m",
}
_RESET = "\x1b[0m"
#: labmux's own escape sequences (colour, the cursor moves of :meth:`_Chat._recolour`), for
#: telling what an output ended with.  Model text never contains one: :func:`safe_text`.
_OWN_ESCAPES = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\r")

Style = Literal["dim", "bold", "ok", "error", "warning", "frame", "code"] | None


@dataclass(frozen=True)
class _Glyphs:
    """The marks the chat draws: Unicode where the terminal can show it, plain ASCII elsewhere."""

    #: Before a tool call (its colour says how the call went) and before a job of ``/jobs``.
    bullet: str
    #: Before the outcome of a tool call, on the line below it.
    corner: str
    #: Between the parts of the hint above the first prompt.
    dot: str
    top_left: str
    top_right: str
    bottom_left: str
    bottom_right: str
    across: str
    down: str
    tee_left: str
    tee_right: str

    @property
    def text(self) -> str:
        """Every mark, to find out whether a terminal can show them all."""
        return "".join(str(value) for value in self.__dict__.values())


_UNICODE = _Glyphs(
    bullet="\u25cf",
    corner="\u23bf",
    dot="\u00b7",
    top_left="\u256d",
    top_right="\u256e",
    bottom_left="\u2570",
    bottom_right="\u256f",
    across="\u2500",
    down="\u2502",
    tee_left="\u251c",
    tee_right="\u2524",
)
_ASCII = _Glyphs(
    bullet="*",
    corner="->",
    dot="-",
    top_left="+",
    top_right="+",
    bottom_left="+",
    bottom_right="+",
    across="-",
    down="|",
    tee_left="+",
    tee_right="+",
)
#: The width of a frame when the terminal's is not known, and the most a frame takes on a wide one.
_BOX_WIDTH = 80
_BOX_MAX = 100


# -- text that did not come from labmux ------------------------------------------------------------


def safe_text(text: object, *, newlines: bool = True) -> str:
    """``text`` with every terminal control removed, ready to print.

    Model output, device strings and anything else labmux did not write
    itself goes through here: escape sequences are dropped whole, carriage
    returns (which would let a line overwrite the one before), backspaces,
    bells, bidirectional overrides and the other invisible controls are
    removed, and tabs become spaces.  With ``newlines=False`` the result is
    one line.
    """
    cleaned = _ESCAPES.sub("", str(text))
    out: list[str] = []
    for ch in cleaned:
        if ch == "\n":
            out.append("\n" if newlines else " ")
        elif ch == "\t":
            out.append(" ")
        elif unicodedata.category(ch) not in _HIDDEN_CATEGORIES:
            out.append(ch)
    return "".join(out)


def _short(value: object, limit: int = SHORT_VALUE_CHARS) -> str:
    """One value for a tool line: bare if it is a plain word, else compact JSON; shortened."""
    if isinstance(value, str) and _PLAIN_ARG.fullmatch(value):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=repr)
        except (TypeError, ValueError):
            text = repr(value)
    text = safe_text(text, newlines=False)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _cells(ch: str) -> int:
    """How many columns ``ch`` takes on a terminal (0 for combining marks, 2 for wide characters)."""
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _cut(text: str, room: int) -> int:
    """How many characters of ``text`` fit into ``room`` columns."""
    used = 0
    for index, ch in enumerate(text):
        used += _cells(ch)
        if used > room:
            return index
    return len(text)


def _wrapped(line: str, width: int | None, first: str = "", rest: str = _CONTINUED) -> list[str]:
    """``line`` as the rows a terminal ``width`` columns wide shows, broken before the terminal breaks it.

    A terminal wraps a long line to its left margin; there, text that did not
    come from labmux could pose as labmux's.  So the chat breaks lines itself
    - at a space where there is one - and starts each continued row with
    ``rest``.  The last column is left free (terminals differ in when they
    wrap a full row).  Without a known width the line is left alone.
    """
    if width is None:
        return [first + line]
    rows: list[str] = []
    prefix = first
    while True:
        room = max(width - 1 - len(prefix), 8)
        fits = _cut(line, room) or 1  # a row takes at least one character, so that this ends
        if fits >= len(line):
            rows.append(prefix + line)
            return rows
        space = line.rfind(" ", room // 2, fits + 1)
        at = space if space > 0 else fits
        rows.append(prefix + line[:at].rstrip(" "))
        line = line[at:].lstrip(" ")
        prefix = rest


def _terminal_width(stream: object) -> int | None:
    """The width of the terminal ``stream`` writes to, or ``None`` if it is not a terminal.

    ``None`` also for a terminal that reports no width (0 columns: a pty
    nobody set a size on), so that an approval frame is not wrapped at 20.
    """
    try:
        if not stream.isatty():  # type: ignore[attr-defined]
            return None
        columns = os.get_terminal_size(stream.fileno()).columns  # type: ignore[attr-defined]
    except (AttributeError, ValueError, OSError):
        return None
    return max(columns, 20) if columns > 0 else None


def _capped(label: str, parts: list[str], limit: int = MAX_LINE_CHARS) -> str:
    """``label part part ...`` up to ``limit`` characters; what did not fit is counted, not shown."""
    line = label
    for index, part in enumerate(parts):
        if len(line) + 1 + len(part) > limit:
            return f"{line} ... (+{len(parts) - index} more)"
        line += " " + part
    return line


def _glyphs_for(stream: object) -> _Glyphs:
    """The Unicode marks if ``stream``'s encoding can take every one of them, else the ASCII ones.

    The same test :func:`_write` makes for every text: a character the
    encoding lacks would be printed as ``?``.
    """
    encoding = getattr(stream, "encoding", None) or "utf-8"
    try:
        _UNICODE.text.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return _ASCII
    return _UNICODE


def _paint(text: str, style: Style, color: bool) -> str:
    return f"{_STYLES[style]}{text}{_RESET}" if color and style is not None and text else text


#: A row of a frame: its text and style, or ``None`` for a rule across the frame.
_BoxRow = tuple[str, Style] | None


def _box(rows: list[_BoxRow], *, width: int | None, glyphs: _Glyphs, color: bool, border: Style) -> list[str]:
    """``rows`` in a closed frame, one string per terminal row.

    The frame is as wide as the terminal (at most :data:`_BOX_MAX` columns,
    :data:`_BOX_WIDTH` where the width is not known).  A row too long for it
    is broken and continued further indented, inside the frame: no row
    reaches the terminal's last column, so the terminal never wraps one.
    """
    outer = _BOX_WIDTH if width is None else max(min(width - 1, _BOX_MAX), 16)
    inner = outer - 4

    def rule(left: str, right: str) -> str:
        return _paint(left + glyphs.across * (outer - 2) + right, border, color)

    side = _paint(glyphs.down, border, color)
    out = [rule(glyphs.top_left, glyphs.top_right)]
    for row in rows:
        if row is None:
            out.append(rule(glyphs.tee_left, glyphs.tee_right))
            continue
        text, style = row
        # A continued row is indented a step further than the row it continues (as far as there is room).
        lead = len(text) - len(text.lstrip(" "))
        rest = " " * min(lead + len(_CONTINUED), max(inner - 20, len(_CONTINUED)))
        for piece in _wrapped(text, inner + 1, "", rest):
            pad = max(inner - sum(map(_cells, piece)), 0)
            out.append(f"{side} {_paint(piece, style, color)}{' ' * pad} {side}")
    out.append(rule(glyphs.bottom_left, glyphs.bottom_right))
    return out


# -- the approval prompt ---------------------------------------------------------------------------


def required_answer(request: ApprovalRequest) -> str:
    """The one answer that approves ``request``.

    The request's digest when its highest risk is ``high`` (it makes the
    person look at the request), ``checked`` when it lists points the
    operator must verify in person, ``yes`` otherwise.
    """
    if request.max_risk == "high":
        return request.digest
    if any(item.checks for item in request.items):
        return "checked"
    return "yes"


def decide(
    request: ApprovalRequest, answer: str | None, *, operator: str, channel: str = "terminal"
) -> ApprovalDecision:
    """Turn what the person typed into a decision on ``request``.

    Only :func:`required_answer` approves (case and surrounding blanks do not
    matter).  Anything else refuses - an empty line and no answer at all
    (``None``) included; what follows ``no`` becomes the comment.
    """
    text = (answer or "").strip()
    if text and text.lower() == required_answer(request).lower():
        return ApprovalDecision(True, operator, channel)
    comment = ""
    if text.lower().startswith("no "):
        comment = plain(text[3:].strip(), 200)
    return ApprovalDecision(False, operator, channel, comment)


def _checks(request: ApprovalRequest) -> list[str]:
    seen: list[str] = []
    for item in request.items:
        for check in item.checks:
            line = f"{item.device_id}: {check}"
            if line not in seen:
                seen.append(line)
    return seen


def approval_prompt(
    request: ApprovalRequest, *, color: bool = False, width: int | None = None, unicode: bool = False
) -> str:
    """The framed approval prompt for a terminal, ending with a newline.

    Inside the frame there is only what labmux rendered from the validated
    request (:meth:`ApprovalRequest.render`), cleaned of terminal controls,
    and labmux's own instructions - never text as a model wrote it.  Rules
    across the frame part its title, the request, the points to verify and
    how to answer.  Every row starts at the left margin with the frame's
    side, also where a line is too long for the terminal (``width``, the
    terminal's) and is continued.  ``unicode`` draws the frame with
    box-drawing characters; without it, with ``+``, ``-`` and ``|``.
    """
    need = required_answer(request)
    rows: list[_BoxRow] = [
        (
            "APPROVAL NEEDED - labmux asks you, the operator. Nothing the model writes can answer this.",
            "frame",
        ),
        None,
    ]
    rows += [(safe_text(raw, newlines=False), None) for raw in request.render().splitlines()]
    checks = _checks(request)
    if checks:
        rows += [None, ("Verify each point in person before you answer:", "bold")]
        rows += [(f"  [ ] {safe_text(check, newlines=False)}", None) for check in checks]
    rows.append(None)
    if need == request.digest:
        rows.append(
            (
                f"Risk HIGH: to approve, type the digest of this request, {request.digest} "
                "(it makes you read the request above).",
                "bold",
            )
        )
        if checks:
            rows.append(("Typing it also says: I have verified every point above.", "bold"))
    elif need == "checked":
        rows.append(("To approve, type: checked   (it means: I have verified every point above)", "bold"))
    else:
        rows.append(("To approve, type: yes", "bold"))
    rows.append(('Anything else refuses; "no <reason>" refuses with a reason; Ctrl-C refuses.', None))
    glyphs = _UNICODE if unicode else _ASCII
    return "\n".join(_box(rows, width=width, glyphs=glyphs, color=color, border="warning")) + "\n"


def terminal_approver(
    operator: str,
    *,
    read_line: Callable[[], Awaitable[str | None]] | None = None,
    out: TextIO | None = None,
    color: bool | None = None,
) -> Approver:
    """An approver that asks on a terminal, with the chat's rules.

    For commands that run one request at a time (``labmux call``)::

        ctx = CallContext(actor=user, source="terminal", operator=True,
                          approver=terminal_approver(user), approver_trust="operator")

    :param operator: recorded as the approver.
    :param read_line: returns the next line typed, or ``None`` at the end of
        input.  Default: stdin, read by a daemon thread (:class:`StdinLines`).
    :param out: where the prompt goes (default ``sys.stdout``).
    :param color: default: ``out`` is a terminal and ``NO_COLOR`` is not set.
    """
    lines: StdinLines | None = None

    async def from_stdin() -> str | None:
        nonlocal lines
        if lines is None:
            lines = StdinLines()
        try:
            return await anext(lines)
        except StopAsyncIteration:
            return None

    reader = read_line or from_stdin

    async def approve(request: ApprovalRequest) -> ApprovalDecision:
        stream = out or sys.stdout
        colored = _use_color(stream) if color is None else color
        frame = approval_prompt(
            request,
            color=colored,
            width=_terminal_width(stream),
            unicode=_glyphs_for(stream) is _UNICODE,
        )
        _write(stream, frame + _paint("approve? ", "frame", colored))
        clock = asyncio.get_running_loop().time
        shown = clock()
        try:
            answer = await reader()
            while answer is not None and clock() - shown < APPROVAL_MIN_READ_S:
                _write(stream, _TOO_EARLY + "\napprove? ")
                answer = await reader()
        except asyncio.CancelledError:
            _write(
                stream,
                f"\nThe approval request {request.id} was withdrawn or expired; nothing was approved.\n",
            )
            raise
        decision = decide(request, answer, operator=operator)
        verdict = "approved" if decision.approved else "refused"
        _write(stream, f"{request.id} {verdict} by {safe_text(operator, newlines=False)}.\n")
        return decision

    return approve


# -- terminal plumbing -----------------------------------------------------------------------------


class StdinLines:
    """Lines typed on stdin, as an async iterator, read by a daemon thread.

    The thread does a blocking ``readline()`` and hands every line to the
    event loop with ``call_soon_threadsafe``, so reading never blocks the
    lab and works the same on every platform.  The end of input (Ctrl-D, a
    closed pipe) ends the iteration.  The thread cannot be woken from its
    ``readline()``; after :meth:`aclose` it posts nothing more and ends with
    the process.
    """

    def __init__(self, stream: TextIO | None = None) -> None:
        self._stream = stream
        self._queue: asyncio.Queue[str | None] | None = None
        self._closed = False

    def __aiter__(self) -> StdinLines:
        return self

    async def __anext__(self) -> str:
        if self._closed:
            raise StopAsyncIteration
        if self._queue is None:
            self._queue = asyncio.Queue()
            thread = threading.Thread(
                target=self._pump,
                args=(asyncio.get_running_loop(), self._queue, self._stream or sys.stdin),
                name="labmux-stdin",
                daemon=True,
            )
            thread.start()
        line = await self._queue.get()
        if line is None:
            self._closed = True
            raise StopAsyncIteration
        return line

    def _pump(
        self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue[str | None], stream: TextIO
    ) -> None:
        while not self._closed:
            try:
                line: str | None = stream.readline() or None
            except (OSError, ValueError, UnicodeDecodeError):
                line = None
            try:
                loop.call_soon_threadsafe(queue.put_nowait, line)
            except RuntimeError:  # the loop is gone: nobody is listening any more
                return
            if line is None:
                return

    async def aclose(self) -> None:
        """Stop handing lines to the loop."""
        self._closed = True


def install_sigint(callback: Callable[[], None]) -> Callable[[], None]:
    """The default :data:`SigintInstaller`.

    ``loop.add_signal_handler`` where the platform has it; elsewhere (Windows)
    a ``signal.signal`` handler in the main thread that passes the press to
    the loop, so Ctrl-C never surfaces as a ``KeyboardInterrupt`` in the
    middle of the chat.  Outside the main thread nothing is installed.
    """
    loop = asyncio.get_running_loop()
    try:
        loop.add_signal_handler(signal.SIGINT, callback)
    except (NotImplementedError, RuntimeError, ValueError):
        pass
    else:

        def remove() -> None:
            loop.remove_signal_handler(signal.SIGINT)

        return remove
    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    previous = signal.getsignal(signal.SIGINT)

    def handler(signum: int, frame: object) -> None:
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(callback)

    signal.signal(signal.SIGINT, handler)

    def restore() -> None:
        signal.signal(signal.SIGINT, previous)

    return restore


def _use_color(stream: TextIO) -> bool:
    try:
        tty = stream.isatty()
    except (AttributeError, ValueError, OSError):
        tty = False
    return tty and "NO_COLOR" not in os.environ


def _is_tty(stream: object) -> bool:
    try:
        return bool(stream.isatty())  # type: ignore[attr-defined]
    except (AttributeError, ValueError, OSError):
        return False


def _write(stream: TextIO, text: str) -> None:
    """Write and flush; characters the stream's encoding lacks become ``?``."""
    encoding = getattr(stream, "encoding", None) or "utf-8"
    try:
        text.encode(encoding)
    except UnicodeEncodeError:
        text = text.encode(encoding, errors="replace").decode(encoding, errors="replace")
    except LookupError:
        text = text.encode("ascii", errors="replace").decode("ascii")
    try:
        stream.write(text)
        stream.flush()
    except (OSError, ValueError):
        log.debug("could not write to the terminal", exc_info=True)


# -- the chat --------------------------------------------------------------------------------------


@dataclass
class _Question:
    """A line the chat is waiting for: an approval, a reset confirmation, the stop question on leaving."""

    kind: Literal["approval", "reset", "leave"]
    future: asyncio.Future[str | None]
    request: ApprovalRequest | None = None
    #: Why the question ended without a typed answer.
    ended_by: str = ""
    #: When the question was put on the screen (loop time).
    shown_at: float = 0.0
    #: For an approval: the lab's ``approval.resolved`` data if it was decided on another channel
    #: (the operator console) while this prompt was open.
    decided_elsewhere: Mapping[str, Any] | None = None


@dataclass
class _ToolCall:
    """The tool call in progress, and the lab events that arrived while it ran."""

    name: str
    events: list[Event] = field(default_factory=list)
    #: The call as its line shows it (``execute_command(hs_1.start_mixing speed_rpm=300)``).
    text: str = ""
    #: How many terminal rows that line took, and how much had been written and typed after it.
    rows: int = 1
    writes: int = 0
    typed: int = 0


_HELP = """\
Commands (they act as you, the operator, directly on the lab - never through the model):
  !  or  /estop [reason]  emergency stop: every job is cancelled and every device stopped, at once
  /reset                  release the emergency stop (asks why it is safe, then for the word reset)
  /status                 emergency stop, devices, active jobs, pending approvals
  /devices                the devices of this lab
  /device ID              everything about one device
  /jobs [JOB]             recent jobs; with an id, all of that job
  /stop DEVICE            stop one device and cancel its jobs
  /cancel JOB             cancel one job
  /stop-turn              interrupt the model's turn (jobs keep running)
  /save NAME [JOB]        save a protocol's steps as an automation (default: this chat's last protocol)
  /load NAME              show a saved automation and hand its steps to the model with your next message
  /automations            the saved automations
  /new                    start a fresh conversation with the model
  /help                   this list
  /quit                   leave (Ctrl-D too)
Ctrl-C interrupts the model's turn and refuses an open approval; at the prompt, twice within 2 s leaves.
Lines from the model are indented; lines at the left margin come from labmux.
The emergency stop here is a software stop: it does not replace the hardware emergency stop."""

#: The hint above the first prompt, in the way of a list of shortcuts.
_HINT = ("! stops everything", "/help lists the commands", "the left margin is labmux")

_COMMANDS = (
    "/help",
    "/status",
    "/devices",
    "/device",
    "/jobs",
    "/stop",
    "/cancel",
    "/estop",
    "/reset",
    "/new",
    "/stop-turn",
    "/save",
    "/load",
    "/automations",
    "/quit",
)


class _Chat:
    """One run of the terminal chat.  See the module docstring for what it promises."""

    def __init__(
        self,
        lab: Lab,
        toolset: Toolset,
        backend_factory: Callable[[], ModelBackend],
        *,
        operator: str,
        prompt: str | None,
        lines: AsyncIterator[str] | None,
        out: TextIO,
        err: TextIO,
        interactive: bool,
        color: bool,
        limits: AgentLimits,
        extra_instructions: str,
        show_thinking: bool,
        sigint: SigintInstaller,
        automations: AutomationStore | None = None,
    ) -> None:
        self.lab = lab
        self.automations = automations
        #: The newest protocol job the model started in this chat: what /save saves by default.
        self._last_protocol: str | None = None
        #: The saved automation /load attached to the next message: (name, hand-back text).
        self._attached: tuple[str, str] | None = None
        self.toolset = toolset
        self.backend_factory = backend_factory
        self.operator = operator
        self.one_shot = prompt
        self.lines = lines
        self.out = out
        self.err = err
        self.interactive = interactive
        self.color = color
        self.limits = limits
        self.extra_instructions = extra_instructions
        self.show_thinking = show_thinking
        self.sigint = sigint
        #: Only a person at this terminal, in a conversation, answers approvals here.
        self.can_approve = interactive and prompt is None
        self.ctx = CallContext(actor=operator, source="terminal", operator=True)

        self.agent: Agent | None = None
        self.backend: ModelBackend | None = None
        self.turn: asyncio.Task[str] | None = None
        self._interrupted: set[asyncio.Task[Any]] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        #: Reports of emergency stops under way: waited for on leaving, never cancelled.
        self._stops: set[asyncio.Task[Any]] = set()
        self._question: _Question | None = None
        self._question_lock = asyncio.Lock()
        self._leaving = asyncio.Event()
        self._quitting = False
        self._last_sigint: float | None = None
        self._grace_until = 0.0
        self._tool: _ToolCall | None = None
        self._my_jobs: set[str] = set()
        self._shown_jobs: set[str] = set()
        self._own_estop = 0
        self._backlog: deque[str] = deque()
        self._worker: asyncio.Task[None] | None = None
        self._eof = False
        # Where the cursor is: in the middle of a line of model text (or of thinking), after a prompt.
        self._model_line: Literal["", "text", "thinking"] = ""
        self._model_at_start = True
        self._model_col = 0
        self._line_open = False
        #: Model text of this block has been shown (leading blank lines of a block are not).
        self._model_shown = False
        #: Markdown of model text, where the terminal has styles: inside **bold**, `code`, a ``` block,
        #: a heading; at the start of a line; a "*" held back that may be the first of "**".
        self._md_bold = self._md_code = self._md_fence = self._md_heading = False
        self._md_line_start = True
        self._md_carry = ""
        #: How many times :meth:`say` has printed (to tell whether a lab event showed anything).
        self._said = 0
        #: How many writes and typed lines there have been, and what the output ended with
        #: (without styles): to put one blank line between the parts of a conversation, and to
        #: tell whether a tool call's line is still the last thing on the screen.
        self._writes = 0
        self._typed = 0
        self._tail = "\n\n"
        self.glyphs = _glyphs_for(out)
        #: Something of the conversation did not stop when told to (a backend that does not let go).
        self._gave_up = False

    # -- output ------------------------------------------------------------------------------------

    def _styled(self, text: str, style: Style) -> str:
        return _paint(text, style, self.color)

    def _emit(self, text: str) -> None:
        """Write ``text`` to the terminal and remember what the output now ends with."""
        if not text:
            return
        _write(self.out, text)
        self._writes += 1
        self._tail = (self._tail + _OWN_ESCAPES.sub("", text))[-2:]

    def _end_line(self) -> None:
        if self._md_carry and self._model_line == "text":
            carry, self._md_carry = self._md_carry, ""
            self._model_text(carry, "text")
        if self._line_open or self._model_line:
            self._emit("\n")
        self._line_open = False
        self._model_line = ""
        self._model_at_start = True
        self._model_col = 0
        self._md_bold = self._md_code = self._md_fence = self._md_heading = False
        self._md_line_start = True

    def _gap(self) -> None:
        """End the line, and leave one blank line before what comes next (never two)."""
        self._end_line()
        if not self._tail.endswith("\n\n"):
            self._emit("\n")

    def _rows(self, rows: list[str]) -> None:
        """Print rows that are ready for the terminal (labmux's own, styled and broken already)."""
        self._end_line()
        self._emit("\n".join(rows) + "\n")
        self._said += 1

    def say(self, text: str, style: Style = None) -> None:
        """Print labmux's own words at the left margin (each line styled).

        On a terminal, lines too long for it are broken here and continued
        indented: what a line quotes (an argument, a device's answer) never
        reaches the left margin by wrapping.
        """
        width = _terminal_width(self.out)
        rows = [row for line in text.split("\n") for row in _wrapped(line, width)]
        self._rows([self._styled(row, style) for row in rows])

    def _model(self, delta: str, kind: Literal["text", "thinking"]) -> None:
        """Print model text as it streams: indented on every row, controls removed.

        Every row, also the ones a long line is broken into: the chat breaks
        before the terminal's own wrapping would put model text at the margin.
        A new block of text (or of thinking) starts after a blank line.
        """
        text = safe_text(delta)
        if kind == "text" and self.color:
            # "**" split over two pieces of the stream would show as two stars: hold the first back.
            text, self._md_carry = self._md_carry + text, ""
            if text.endswith("*") and not text.endswith("**"):
                text, self._md_carry = text[:-1], "*"
        if not text and not self._md_carry:
            return
        if self._model_line != kind:
            self._gap()
            self._model_line = kind
            self._model_shown = False
        self._model_text(text, kind)

    def _model_text(self, text: str, kind: Literal["text", "thinking"]) -> None:
        indent = "  " if kind == "text" else "  : "
        base: Style = None if kind == "text" else "dim"
        width = _terminal_width(self.out)
        room = None if width is None else max(width - 1 - len(indent), 8)
        for part in re.findall(r"\n|[^\S\n]+|\S+", text):
            if part == "\n":
                if self._model_shown:  # blank lines before a block's first words are not shown
                    self._emit("\n")
                self._model_at_start = True
                self._model_col = 0
                self._md_bold = self._md_code = self._md_heading = False
                self._md_line_start = True
                continue
            styles: list[Style] | None = None
            if kind == "text" and self.color and not part.isspace():
                part, styles = self._markdown(part)
            offset = 0
            while part:
                cells = sum(map(_cells, part))
                left = room - self._model_col if room is not None else None
                if room is not None and left is not None and cells > left:
                    if part.isspace():  # blanks at a break are dropped
                        self._model_row()
                        break
                    if self._model_col and (cells <= room or left <= 0):
                        self._model_row()  # the word goes to the next row
                        continue
                    fits = _cut(part, left)  # a word longer than a row is cut
                    if not fits and self._model_col:
                        self._model_row()
                        continue
                    piece = part[: fits or 1]
                else:
                    piece = part
                shown = piece
                if self._model_at_start:
                    self._emit(indent)
                    self._model_at_start = False
                    if shown.startswith(self.glyphs.corner):
                        # An indented row that starts with the corner mark is the outcome of a tool call:
                        # model text does not get to start one so.
                        shown = "?" + shown[1:]
                self._emit(
                    self._painted(shown, styles[offset : offset + len(piece)] if styles else None, base)
                )
                self._model_shown = True
                self._model_col += sum(map(_cells, piece))
                offset += len(piece)
                part = part[len(piece) :]

    def _painted(self, text: str, styles: list[Style] | None, base: Style) -> str:
        """``text`` with a style for each character (runs of one style painted together)."""
        if styles is None or not self.color:
            return self._styled(text, base)
        out: list[str] = []
        start = 0
        for index in range(1, len(text) + 1):
            if index == len(text) or styles[index] != styles[start]:
                out.append(self._styled(text[start:index], styles[start] or base))
                start = index
        return "".join(out)

    def _markdown(self, word: str) -> tuple[str, list[Style]]:
        """One word of model text as it is shown on a terminal with styles, and the style of each character.

        Light Markdown: ``**bold**`` is bold and `` `code` `` coloured (their
        marks are not shown), a heading line is bold, the lines of a ```
        block are coloured; lists, tables and everything else are left as
        written.  A style ends at the end of its line.
        """
        if self._md_line_start:
            self._md_line_start = False
            if word.startswith("```"):
                self._md_fence = not self._md_fence
                return word, ["code"] * len(word)
            if re.fullmatch(r"#{1,6}", word):
                self._md_heading = True
        if self._md_fence:
            return word, ["code"] * len(word)
        chars: list[str] = []
        styles: list[Style] = []
        index = 0
        while index < len(word):
            if word[index] == "`":
                self._md_code = not self._md_code
                index += 1
                continue
            if not self._md_code and word.startswith("**", index):
                self._md_bold = not self._md_bold
                index += 2
                continue
            chars.append(word[index])
            styles.append("code" if self._md_code else "bold" if self._md_bold or self._md_heading else None)
            index += 1
        return "".join(chars), styles

    def _model_row(self) -> None:
        """Start a new row of model text (the indentation follows with the next piece)."""
        if not self._model_at_start:
            self._emit("\n")
        self._model_at_start = True
        self._model_col = 0

    def _prompt(self, *, gap: bool = True) -> None:
        """The quiet ``> `` the person types after, below a blank line."""
        if self.interactive and self.one_shot is None and not self._quitting:
            if gap:
                self._gap()
            self._end_line()
            self._emit(self._styled("> ", "dim"))
            self._line_open = True

    def _reprompt(self) -> None:
        """Show again that a question waits, after something else was printed below it."""
        question = self._question
        if question is None or question.future.done():
            return
        self._end_line()
        if question.kind == "approval":
            self._emit(self._styled("approve? ", "frame"))
        else:
            self._emit("? ")
        self._line_open = True

    def _error(self, exc: BaseException) -> None:
        if isinstance(exc, LabmuxError):
            self.say(f"error: {safe_text(exc.message, newlines=False)}", "error")
            if exc.hint:
                self.say(f"hint: {safe_text(exc.hint, newlines=False)}")
        else:
            self.say(f"error: {type(exc).__name__}: {safe_text(exc, newlines=False)}", "error")

    def _notice(self, level: str, text: str) -> None:
        text = safe_text(text, newlines=False)
        if level == "error":
            alarm = any(mark in text for mark in _NOT_CONFIRMED) or "SAFE STATE" in text
            if alarm:
                self.say("!" * 79, "error")
            self.say(f"!! {text}", "error")
            if alarm:
                self.say("!" * 79, "error")
        elif level == "warning":
            self.say(f"[warning] {text}", "warning")
        else:
            self.say(f"[note] {text}", "dim")

    # -- start and end -----------------------------------------------------------------------------

    async def run(self) -> int:
        remove_sigint: Callable[[], None] = lambda: None  # noqa: E731
        remove_listener: Callable[[], None] = lambda: None  # noqa: E731
        reader: asyncio.Task[None] | None = None
        try:
            remove_sigint = self.sigint(self._on_sigint)
            try:
                await self._new_conversation()
            except Exception as exc:
                self._error(exc)
                return 1
            remove_listener = self.lab.events.add_listener(self._on_event)
            self._banner()
            if self.lines is not None:
                reader = asyncio.ensure_future(self._read_input(self.lines))
            if self.one_shot is not None:
                code = await self._run_one_shot(self.one_shot)
                await self._leave(ask=self.interactive and self.lines is not None and not self._eof)
                return code
            self._prompt(gap=False)  # right below the hint
            await self._leaving.wait()
            return 0
        except Exception as exc:
            log.exception("the chat ended with an error")
            self._error(exc)
            return 1
        finally:
            remove_listener()
            with contextlib.suppress(Exception):
                remove_sigint()
            await self._shut_down(reader)

    async def _shut_down(self, reader: asyncio.Task[None] | None) -> None:
        """Stop the turn, the reader and the commands; close the agent and the backend.  Never raises."""
        self._quitting = True
        if self._question is not None and not self._question.future.done():
            self._question.ended_by = "the chat is closing"
            self._question.future.set_result(None)
        pending = [task for task in (self.turn, self._worker, reader, *self._tasks) if task is not None]
        for task in pending:
            if not task.done():
                self._interrupted.add(task)
                task.cancel()
        if pending:
            _, stuck = await asyncio.wait(pending, timeout=self._patience())
            if stuck:
                self._gave_up = True
                self.say(
                    f"[warning] {len(stuck)} task(s) of the chat did not stop within {TURN_STOP_TIMEOUT_S:g} s "
                    "(a model backend that does not let go?); leaving them behind.",
                    "warning",
                )
        if self._stops:
            # What a stop did must be shown, however the chat ends; the stop itself is the lab's.
            await asyncio.gather(*list(self._stops), return_exceptions=True)
        await self._close_conversation()
        closer = getattr(self.lines, "aclose", None)
        if closer is not None:
            with contextlib.suppress(Exception):
                await closer()
        self._end_line()

    async def _new_conversation(self) -> None:
        backend = self.backend_factory()
        self.backend = backend
        approver: Approver | None = self._approve if self.can_approve else None
        self.agent = Agent(
            self.toolset,
            backend,
            source="chat",
            approver=approver,
            # labmux's own prompt, answered by the person at this terminal - and only then.
            approver_trust="operator" if approver is not None else "client",
            limits=self.limits,
            extra_instructions=self.extra_instructions,
        )
        await self.agent.start()

    async def _close_conversation(self) -> None:
        agent, backend = self.agent, self.backend
        self.agent = self.backend = None
        if agent is not None:
            try:
                async with asyncio.timeout(self._patience()):
                    await agent.close()
            except TimeoutError:
                self.say("[warning] The conversation did not close in time; it was left behind.", "warning")
            except Exception as exc:
                log.exception("closing the conversation failed")
                self._error(exc)
            for notice in agent.take_notices():
                self._notice(notice.level, notice.text)
        if backend is not None:
            try:
                async with asyncio.timeout(self._patience()):
                    await backend.close()
            except Exception:
                log.exception("closing the model backend failed")

    def _banner(self) -> None:
        """The lab, whether it is simulated, the model; how to stop everything; the hint above the prompt."""
        lab = self.lab
        where = "SIMULATED - no real hardware" if lab.simulated else "REAL HARDWARE"
        model = (self.backend.model or self.backend.name) if self.backend is not None else "?"
        devices = list(lab.devices.values())
        broken = [d.id for d in devices if d.state.value == "error"]
        line = f"{len(devices)} device(s); model: {safe_text(model, newlines=False)}"
        if broken:
            line += f"; out of service: {', '.join(broken)}"
        title = f'labmux chat - lab "{safe_text(lab.name, newlines=False)}" - {where}'
        rows: list[_BoxRow] = [(title, "bold" if lab.simulated else "error"), (line, None)]
        width = _terminal_width(self.out)
        self._rows(_box(rows, width=width, glyphs=self.glyphs, color=self.color, border="dim"))
        if lab.estop.engaged:
            reason = safe_text(lab.estop.reason, newlines=False)
            self.say(
                f"THE EMERGENCY STOP IS ENGAGED ({reason}): nothing that acts will run until /reset.", "error"
            )
        if self.lines is not None:
            self.say(
                "Type ! and Enter to stop everything (software stop; it does not replace the hardware emergency stop)."
            )
        else:
            self.say(
                "No keyboard is read here (the input is not a terminal), so ! is not available: Ctrl-C "
                "interrupts the turn, and only the hardware emergency stop stops the instruments."
            )
        if self.one_shot is None:
            dot = f" {self.glyphs.dot} "
            self._gap()
            self.say(dot.join(_HINT), "dim")

    # -- input -------------------------------------------------------------------------------------

    def _spawn(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        task: asyncio.Task[Any] = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        exc = None if task.cancelled() else task.exception()
        if exc is not None:
            log.error("a chat command failed", exc_info=exc)
            self._error(exc)

    async def _read_input(self, lines: AsyncIterator[str]) -> None:
        try:
            async for raw in lines:
                self._on_line(raw.rstrip("\r\n"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # a broken input stream ends the chat as the end of input would
            log.exception("reading the terminal failed")
            self._error(exc)
        self._on_eof()

    def _on_line(self, line: str) -> None:
        """Every typed line comes here the moment it arrives.  Never awaits."""
        self._line_open = False
        self._typed += 1
        if self.interactive:  # the terminal echoed the line and its Enter: a row has ended
            self._tail = (self._tail + "\n")[-2:]
        stripped = line.strip()
        if stripped == "!" or stripped.startswith("/estop"):
            self._emergency_stop(stripped[len("/estop") :].strip() if stripped.startswith("/estop") else "")
            return
        question = self._question
        if question is not None and not question.future.done():
            self._answer(question, line)
            return
        if self.one_shot is not None:
            self.say("(one-shot mode: only ! is read here; Ctrl-C interrupts the turn)", "dim")
            return
        if not self.interactive:
            self._backlog.append(line)
            if self._worker is None or self._worker.done():
                self._worker = asyncio.ensure_future(self._work_backlog())
            return
        if not stripped:
            self._prompt(gap=False)
            return
        if stripped.startswith("/"):
            self._spawn(self._command(stripped))
            return
        self._message(line)

    def _on_eof(self) -> None:
        self._eof = True
        question = self._question
        if question is not None and not question.future.done():
            question.ended_by = "the input ended"
            question.future.set_result(None)
        if self.one_shot is not None:
            return  # the one turn runs to its end; only its outcome ends a one-shot chat
        if not self.interactive:
            if self._worker is None or self._worker.done():
                self._spawn(self._leave(ask=False))
            return
        self._spawn(self._leave(ask=False))

    async def _work_backlog(self) -> None:
        """Without a terminal, lines are taken in order: each waits for the one before."""
        while self._backlog:
            line = self._backlog.popleft().strip()
            if not line:
                continue
            if line.startswith("/"):
                await self._command(line)
            elif self.agent is not None:
                self.turn = asyncio.ensure_future(self._turn(line))
                await asyncio.wait([self.turn])
            else:
                self.say("There is no conversation with a model; /new starts one.")
        if self._eof:
            await self._leave(ask=False)

    def _answer(self, question: _Question, line: str) -> None:
        stripped = line.strip()
        if question.kind == "approval" and stripped.startswith("/"):
            name = stripped.split()[0]
            if name == "/stop-turn":
                question.ended_by = "/stop-turn"
                question.future.set_result(None)
                self._interrupt()
            elif name in ("/quit", "/new", "/reset"):
                self.say(
                    f"Answer the approval request first ({name} waits): anything but the approving answer refuses."
                )
            else:
                self._spawn(self._command(stripped, reminder=question))
            return
        if (
            question.kind == "approval"
            and asyncio.get_running_loop().time() - question.shown_at < APPROVAL_MIN_READ_S
        ):
            # Typed before the request was on the screen long enough to be read: for something else.
            self.say(_TOO_EARLY)
            self._reprompt()
            return
        question.future.set_result(line)

    def _message(self, line: str) -> None:
        if self.turn is not None and not self.turn.done():
            self.say(
                "The model is still working - /stop-turn or Ctrl-C interrupts it. Your line was not sent."
            )
            return
        word = line.strip().lower()
        if asyncio.get_running_loop().time() < self._grace_until and (
            word in _ANSWER_WORDS or word.startswith("no ") or _HEX8.fullmatch(word)
        ):
            self.say(
                f'Discarded "{safe_text(line.strip(), newlines=False)[:40]}": it looks like an answer to the '
                "approval request that was just withdrawn, so it was not sent to the model."
            )
            self._prompt()
            return
        if self.agent is None:
            self.say("There is no conversation with a model; /new starts one.")
            self._prompt()
            return
        if self._attached is not None:
            # The steps go to the model with the person's words; the model submits them with
            # run_protocol, so every check and approval applies - nothing runs from the file itself.
            name, handback = self._attached
            self._attached = None
            self.say(f"(the steps of the saved automation {name!r} are sent with this message)", "dim")
            line = f"{line}\n\n{handback}"
        self.turn = asyncio.ensure_future(self._turn(line))

    async def _ask(self, kind: Literal["reset", "leave"], text: str) -> str | None:
        """Ask the person a question; the next typed line is the answer (``None``: none came)."""
        async with self._question_lock:
            if self._eof:
                return None
            question = _Question(kind, asyncio.get_running_loop().create_future())
            self._question = question
            try:
                self.say(text, "bold")
                self._emit("? ")
                self._line_open = True
                return await question.future
            finally:
                if self._question is question:
                    self._question = None

    # -- Ctrl-C ------------------------------------------------------------------------------------

    def _on_sigint(self) -> None:
        """Ctrl-C: refuse an open approval, end a question, interrupt a turn, or tell how to leave."""
        try:
            question = self._question
            if question is not None and not question.future.done():
                question.ended_by = "Ctrl-C"
                question.future.set_result(None)
                if question.kind == "approval":
                    self._interrupt()
                return
            if self._interrupt():
                return
            now = asyncio.get_running_loop().time()
            if self._last_sigint is not None and now - self._last_sigint <= DOUBLE_CTRL_C_S:
                self._last_sigint = None
                self._spawn(self._leave(ask=self.interactive and not self._eof))
                return
            self._last_sigint = now
            if not self._quitting:
                self.say(f"(Ctrl-C again within {DOUBLE_CTRL_C_S:g} s, /quit or Ctrl-D leaves.)", "dim")
                self._prompt()
        except Exception:
            log.exception("handling Ctrl-C failed")

    def _interrupt(self) -> bool:
        """Interrupt the model's turn, if one is running.  The lab is not touched."""
        turn = self.turn
        if turn is None or turn.done() or turn in self._interrupted:
            return False
        self._interrupted.add(turn)
        turn.cancel()
        return True

    async def _stop_turn(self) -> bool:
        """Interrupt the running turn and wait for it to end - but not for ever.  ``False``: it has not ended."""
        turn = self.turn
        if turn is None or turn.done():
            return True
        self._interrupt()
        await asyncio.wait([turn], timeout=self._patience())
        if not turn.done():
            self._gave_up = True
        return turn.done()

    def _patience(self) -> float:
        """How long to wait for something to stop: not again for what already did not."""
        return min(TURN_STOP_TIMEOUT_S, 0.2) if self._gave_up else TURN_STOP_TIMEOUT_S

    # -- a turn ------------------------------------------------------------------------------------

    async def _run_one_shot(self, text: str) -> int:
        if not text.strip():
            self.say("error: the prompt is empty", "error")
            return 1
        self.turn = asyncio.ensure_future(self._turn(text))
        await asyncio.wait([self.turn])
        stop = self.turn.result() if not self.turn.cancelled() else "interrupted"
        self._gap()
        self.say(f"[turn finished: {stop}]", "dim" if stop == "end" else "error")
        return 0 if stop == "end" else 1

    async def _turn(self, text: str) -> str:
        """One turn, streamed.  Returns how it ended (``end``, ``limit``, ..., ``interrupted``)."""
        agent = self.agent
        if agent is None:
            return "error"
        stop = "error"
        self._gap()  # the person's line, a blank line, the turn
        try:
            async with contextlib.aclosing(agent.ask(text)) as events:
                async for event in events:
                    self._render(event)
                    if isinstance(event, TurnFinished):
                        stop = event.stop
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is None or task not in self._interrupted:
                raise
            task.uncancel()
            stop = "interrupted"
            self._flush_events()
            self.say(
                "[interrupted] The turn was interrupted; the lab was not. Jobs keep running: /jobs lists "
                "them, /cancel JOB or /stop DEVICE stops one, ! stops everything.",
                "warning",
            )
            for notice in agent.take_notices():
                self._notice(notice.level, notice.text)
        except LabmuxError as exc:
            self._error(exc)
        except Exception as exc:  # a broken backend or plugin: say so, and give the prompt back
            log.exception("the turn ended with an unexpected error")
            self._error(exc)
        finally:
            self._tool = None
            self._flush_events()
        self._prompt()
        return stop

    def _render(self, event: AgentEvent) -> None:
        try:
            if isinstance(event, TextDelta):
                self._model(event.text, "text")
            elif isinstance(event, ThinkingDelta):
                if self.show_thinking:
                    self._model(event.text, "thinking")
            elif isinstance(event, ReplyDiscarded):
                reason = safe_text(event.reason, newlines=False)
                self.say(f"[the reply above was withdrawn ({reason}); none of it counts]", "dim")
            elif isinstance(event, ToolStarted):
                text = _describe_call(event.name, event.arguments)
                self._gap()
                rows = self._call_rows(text, "dim")  # a grey bullet while the call runs
                self._rows(rows)
                self._tool = _ToolCall(
                    event.name, text=text, rows=len(rows), writes=self._writes, typed=self._typed
                )
            elif isinstance(event, ToolFinished):
                self._tool_finished(event)
            elif isinstance(event, Notice):
                self._notice(event.level, event.text)
            elif isinstance(event, TurnFinished):
                self._end_line()
                if event.stop != "end" and self.one_shot is None:  # one-shot: its final line says it
                    self.say(f"[turn ended: {safe_text(event.stop, newlines=False)}]", "dim")
        except Exception:
            log.exception("could not show %s", type(event).__name__)

    def _tool_finished(self, event: ToolFinished) -> None:
        data = event.data if isinstance(event.data, Mapping) else {"result": event.data}
        job_id = data.get("job_id")
        if isinstance(job_id, str):
            self._my_jobs.add(job_id)
            if event.name == "run_protocol" and not event.is_error:
                self._last_protocol = job_id
            if data.get("finished") is True:
                self._shown_jobs.add(job_id)
        line, alerts = _describe_outcome(event.is_error, data)
        if not event.is_error:
            line = line.removeprefix("ok ")  # a call that worked is said by its job's status (or result)
        error = data.get("error")
        code = error.get("code") if isinstance(error, Mapping) else None
        how: Style = "ok"
        if event.is_error:
            how = (
                "warning"
                if code in _NOT_RUN_CODES or code in _NO_RESULT_CODES or code == "stopped"
                else "error"
            )
        call = self._tool
        if call is not None and call.text:
            if call.writes == self._writes and call.typed == self._typed and not self._line_open:
                self._recolour(call, how)  # the call's line is still the last one: colour its bullet
            else:
                # Something came between the call and its outcome (an approval, say): show the call again.
                self._gap()
                self._rows(self._call_rows(call.text, how))
        corner = self.glyphs.corner
        first = f"  {corner} "
        width = _terminal_width(self.out)
        rows = _wrapped(line, width, first, " " * len(first))
        text_style: Style = "error" if event.is_error else None
        styled = [f"  {self._styled(corner, how)} {self._styled(rows[0][len(first) :], text_style)}"]
        styled += [self._styled(row, text_style) for row in rows[1:]]
        self._rows(styled)
        for alert in alerts:
            self.say(f"!! {alert}", "error")
        # Lab events the call itself caused were just reported by its result.
        caused = _job_ids(data)
        call, self._tool = self._tool, None
        held = call.events if call is not None else []
        for held_event in held:
            if held_event.type == "job.updated" and held_event.data.get("job_id") in caused:
                continue
            if held_event.type == "estop.engaged" and event.name == "emergency_stop":
                continue
            self._show_event(held_event)

    def _call_rows(self, text: str, how: Style) -> list[str]:
        """The line of a tool call - bullet, name, arguments - as terminal rows, styled."""
        bullet = self.glyphs.bullet
        rows = _wrapped(text, _terminal_width(self.out), f"{bullet} ")
        name, paren, rest = rows[0][len(bullet) + 1 :].partition("(")
        first = f"{self._styled(bullet, how)} {self._styled(name, 'bold')}{paren}{rest}"
        return [first, *rows[1:]]

    def _recolour(self, call: _ToolCall, how: Style) -> None:
        """Colour the bullet of the call's line, which is still the last thing on the screen.

        Only where colour is shown on a terminal of known width, and for a
        line of a few rows: the cursor goes up to the bullet and comes back.
        Without that the bullet stays grey; the outcome line below says the
        same in any case.
        """
        if not self.color or _terminal_width(self.out) is None or not 1 <= call.rows <= 3:
            return
        n = call.rows
        _write(self.out, f"\x1b[{n}A\r{self._styled(self.glyphs.bullet, how)}\x1b[{n}B\r")

    # -- the approver ------------------------------------------------------------------------------

    async def _approve(self, request: ApprovalRequest) -> ApprovalDecision:
        async with self._question_lock:
            question = _Question("approval", asyncio.get_running_loop().create_future(), request)
            self._question = question
            try:
                self._gap()
                frame = approval_prompt(
                    request,
                    color=self.color,
                    width=_terminal_width(self.out),
                    unicode=self.glyphs is _UNICODE,
                )
                self._emit(frame)
                self._emit(self._styled("approve? ", "frame"))
                self._line_open = True
                question.shown_at = asyncio.get_running_loop().time()
                try:
                    answer = await question.future
                except asyncio.CancelledError:
                    self._grace_until = asyncio.get_running_loop().time() + ANSWER_GRACE_S
                    elsewhere = question.decided_elsewhere
                    if elsewhere is not None:
                        decided = already_decided_text(
                            request.id,
                            elsewhere.get("outcome") == "approved",
                            elsewhere.get("approver"),
                            elsewhere.get("channel"),
                        )
                        self.say(
                            f"{decided}; your answer is not needed, and lines that look like one are "
                            f"discarded for {ANSWER_GRACE_S:g} s.",
                            "warning",
                        )
                        raise
                    self.say(
                        f"The approval request {request.id} was withdrawn or expired before you answered: "
                        f"nothing was approved, and lines that look like an answer are discarded for "
                        f"{ANSWER_GRACE_S:g} s.",
                        "warning",
                    )
                    raise
                decision = decide(request, answer, operator=self.operator)
                if answer is None and question.ended_by:
                    decision = ApprovalDecision(
                        False, self.operator, "terminal", f"refused at the terminal ({question.ended_by})"
                    )
                if decision.approved:
                    self.say(f"{request.id} approved by {safe_text(self.operator, newlines=False)}.", "ok")
                else:
                    self.say(f"{request.id} refused; nothing of it runs.", "bold")
                return decision
            finally:
                if self._question is question:
                    self._question = None

    # -- the operator's commands -------------------------------------------------------------------

    async def _command(self, line: str, reminder: _Question | None = None) -> None:
        name, _, rest = line.partition(" ")
        rest = rest.strip()
        try:
            if name == "/help":
                self.say(_HELP)
            elif name == "/status":
                self._status()
            elif name == "/devices":
                self._devices()
            elif name == "/device":
                if not rest:
                    self.say("usage: /device ID")
                else:
                    self.say(safe_text(json.dumps(self.lab.describe_device(rest), indent=2, default=repr)))
            elif name == "/jobs":
                self._jobs(rest)
            elif name == "/stop":
                if not rest:
                    self.say("usage: /stop DEVICE   (! stops everything)")
                else:
                    await self._stop_device(rest)
            elif name == "/cancel":
                if not rest:
                    self.say("usage: /cancel JOB")
                else:
                    await self._cancel(rest)
            elif name == "/reset":
                await self._reset()
            elif name == "/new":
                await self._renew()
            elif name == "/stop-turn":
                if not self._interrupt():
                    self.say("No turn is running.")
            elif name == "/save":
                self._save(rest)
            elif name == "/load":
                self._load(rest)
            elif name == "/automations":
                self._list_automations()
            elif name == "/quit":
                await self._leave(ask=self.interactive)
                return
            else:
                self.say(
                    f"Unknown command {safe_text(name, newlines=False)!r}. Known: {', '.join(_COMMANDS)}, !"
                )
        except LabmuxError as exc:
            self._error(exc)
        if reminder is not None and not reminder.future.done() and reminder.request is not None:
            self.say(f"The approval request {reminder.request.id} still waits for your answer.", "frame")
            self._reprompt()
        elif self.turn is None or self.turn.done():
            self._prompt()

    def _store(self) -> AutomationStore | None:
        if self.automations is None:
            self.say(
                "Saved automations are not available here: they are kept next to a lab configuration "
                "file (start with 'labmux chat -c lab.yaml')."
            )
        return self.automations

    def _save(self, rest: str) -> None:
        words = rest.split()
        replace = "--replace" in words
        words = [w for w in words if w != "--replace"]
        if not words or len(words) > 2:
            self.say("usage: /save NAME [JOB] [--replace]   (NAME: lower-case letters, digits, - and _)")
            return
        store = self._store()
        if store is None:
            return
        name = check_name(words[0])
        job_id = words[1] if len(words) > 1 else self._last_protocol
        if job_id is None:
            self.say(
                "This chat has not run a protocol yet, so there is nothing to save. Give a job id "
                "(/jobs lists them), or ask the model to run the steps as a protocol first."
            )
            return
        job = self.lab.jobs.get(job_id)
        if job.kind != "protocol" or not job.protocol_steps:
            self.say(
                f"{job.id} is not a protocol, so it has no steps to save. Only a job made by "
                "run_protocol can be saved; a single command or a dry run cannot."
            )
            return
        saved = store.save(
            name,
            job.protocol_steps,
            description=job.title,
            saved_by=self.operator,
            source_job=job.id,
            replace=replace,
        )
        self.lab.record(
            "automation.saved",
            name=name,
            job=job.id,
            operator=self.operator,
            source="terminal",
            steps=len(saved["steps"]),
        )
        where = store.directory / f"{name}.yaml"
        self.say(
            f"Saved the {len(saved['steps'])} steps of {job.id} ({safe_text(job.title, newlines=False)}, "
            f"{job.state.value}) as {name!r} in {safe_text(str(where), newlines=False)}.\n"
            f"/load {name} brings them back to the model."
        )

    def _load(self, rest: str) -> None:
        if not rest:
            self.say("usage: /load NAME   (/automations lists them; /load - drops what /load attached)")
            return
        if rest == "-":
            dropped, self._attached = self._attached, None
            self.say(f"Dropped {dropped[0]!r}." if dropped else "Nothing was attached.")
            return
        store = self._store()
        if store is None:
            return
        automation = store.load(rest)
        lines = [f"Saved automation {automation['name']!r}"]
        if automation["description"]:
            lines.append(f"  {automation['description']}")
        lines.append(
            f"  saved {automation['saved_at'] or '(time unknown)'} by {automation['saved_by'] or '?'}"
            + (f" from {automation['source_job']}" if automation["source_job"] else "")
        )
        lines.append(f"  {len(automation['steps'])} steps:")
        lines += [f"  {line}" for line in step_lines(automation["steps"])]
        self.say("\n".join(safe_text(line, newlines=False) for line in lines))
        self._attached = (automation["name"], handback_text(automation))
        self.say(
            "These steps go to the model with your next message - for example 'run it again' or "
            "'make it a 1:3 dilution and shake first'. The model submits them with run_protocol: every "
            "check and approval applies. (/load - drops them.)",
            "dim",
        )

    def _list_automations(self) -> None:
        store = self._store()
        if store is None:
            return
        found = store.list()
        if not found:
            self.say("No saved automations yet. /save NAME saves this chat's last protocol.")
            return
        lines = []
        for item in found:
            if "error" in item:
                lines.append(f"{item['name']}  (cannot be used: {item['error']})")
                continue
            devices = ", ".join(item["devices"]) or "-"
            about = f"  {item['description']}" if item["description"] else ""
            lines.append(
                f"{item['name']}  {item['step_count']} steps on {devices}  {item['saved_at']}{about}"
            )
        self.say("\n".join(safe_text(line, newlines=False) for line in lines) + "\n(/load NAME to use one)")

    def _status(self) -> None:
        status = self.lab.status()
        estop = status.get("emergency_stop", {})
        lines = [f"lab: {safe_text(status.get('lab', ''), newlines=False)}"]
        if estop.get("engaged"):
            lines.append(
                f"EMERGENCY STOP ENGAGED by {safe_text(estop.get('engaged_by', '?'), newlines=False)}: "
                f"{safe_text(estop.get('reason', ''), newlines=False)}"
            )
        else:
            lines.append("emergency stop: not engaged")
        lines.append("devices:")
        for device_id, info in status.get("devices", {}).items():
            busy = f" (busy with {info['busy_with']})" if "busy_with" in info else ""
            # "not connected: the emergency stop is engaged" - a reset connects it.
            held = f" ({info['connection']})" if info.get("connection") else ""
            lines.append(f"  {device_id}: {info.get('state', '?')}{held}{busy}")
        jobs = status.get("active_jobs", [])
        lines.append(f"active jobs: {status.get('active_job_count', len(jobs))}")
        lines += [f"  {_job_line(job)}" for job in jobs]
        if status.get("active_jobs_note"):
            lines.append(f"  {safe_text(status['active_jobs_note'], newlines=False)}")
        approvals = status.get("pending_approvals", [])
        lines.append(f"pending approvals: {len(approvals)}")
        for approval in approvals:
            lines.append(
                f"  {approval.get('approval_id')} {_short(approval.get('title'))} risk {approval.get('max_risk')} "
                f"digest {approval.get('digest')} - {_short(approval.get('actor'))} via {_short(approval.get('source'))}"
            )
        for warning in self.lab.warnings:
            lines.append(f"warning: {safe_text(warning, newlines=False)}")
        self.say("\n".join(safe_text(line, newlines=False) for line in lines))

    def _devices(self) -> None:
        lines = []
        for device in self.lab.describe().get("devices", []):
            kind = "simulated" if device.get("simulated") else "REAL"
            # A simulation is as mature as the driver it stands in for (a generic twin's own class is not).
            stand_in = device.get("stands_in_for")
            maturity = stand_in.get("maturity") if isinstance(stand_in, Mapping) else device.get("maturity")
            held = f" ({device['connection']})" if device.get("connection") else ""
            lines.append(
                f"{device.get('id')}  {_short(device.get('name'))}  {device.get('state')}{held}  "
                f"{device.get('driver')} ({maturity}, {kind})  "
                f"capabilities: {', '.join(device.get('capabilities', [])) or '-'}"
            )
        self.say("\n".join(safe_text(line, newlines=False) for line in lines) or "No devices.")

    def _jobs(self, job_id: str) -> None:
        if job_id:
            snapshot = self.lab.jobs.get(job_id).snapshot()
            self.say(safe_text(json.dumps(snapshot, indent=2, default=repr, ensure_ascii=False)))
            return
        jobs = self.lab.jobs.recent(20)
        if not jobs:
            self.say("No jobs yet.")
            return
        width = _terminal_width(self.out)
        bullet = self.glyphs.bullet
        rows: list[str] = []
        for job in jobs:
            snapshot = job.snapshot()
            how = _STATUS_STYLES.get(str(snapshot.get("status")), "dim")
            wrapped = _wrapped(_job_line(snapshot), width, f"{bullet} ")
            rows += [f"{self._styled(bullet, how)}{wrapped[0][len(bullet) :]}", *wrapped[1:]]
        rows.append(self._styled("(/jobs JOB shows all of one job)", "dim"))
        self._rows(rows)

    async def _stop_device(self, device_id: str) -> None:
        self.say(f"Stopping {safe_text(device_id, newlines=False)} ...", "bold")
        summary = await self.lab.stop_device(
            device_id, "stopped by the operator at the terminal", ctx=self.ctx
        )
        outcome = summary.get("outcome")
        style: Style = "bold" if outcome == "stopped" else "error"
        what = (
            "accepted the stop (parts that were moving may still be coming to rest: read its state before "
            "anyone reaches in)"
            if outcome == "stopped"
            else f"DID NOT CONFIRM a safe state ({outcome})"
        )
        self.say(f"{safe_text(summary.get('device_id', device_id), newlines=False)} {what}.", style)
        cancelled = summary.get("cancelled_jobs") or []
        if cancelled:
            self.say(f"cancelled jobs: {', '.join(map(str, cancelled))}")
        self._say_extra(summary)
        self._note(
            f"The operator stopped device {device_id} from the terminal (outcome: {outcome}; "
            f"jobs cancelled: {', '.join(map(str, cancelled)) or 'none'})."
        )

    async def _cancel(self, job_id: str) -> None:
        job = await self.lab.cancel(job_id, ctx=self.ctx)
        state = "cancelled" if job.finished else "is being cancelled (it ends when its device has stopped)"
        if job.finished and job.state is not JobState.CANCELLED:
            state = f"had already ended ({job.state.value})"
        self.say(f"{job.id} {state}.")
        if job.device_stop and job.device_stop.get("outcome") != "stopped":
            self.say(f"!! device stop not confirmed: {_short(job.device_stop, 200)}", "error")
        self._note(f"The operator cancelled job {job.id} from the terminal.")

    async def _reset(self) -> None:
        if not self.lab.estop.engaged:
            self.say("The emergency stop is not engaged.")
            return
        if not self.interactive:
            self.say("/reset needs a person at a terminal; it cannot be answered from a pipe.")
            return
        effects = self.lab.held_back_effects()
        held = sorted(effects)
        if held:
            # Before the person confirms: what each driver declares its connecting does.
            self.say("What connecting does, as each driver declares it:")
            for device_id in held:
                self.say(
                    f"  {safe_text(connect_effects_line(device_id, effects[device_id]), newlines=False)}"
                )
        connects = (
            f" It also connects {', '.join(held)}, which were not connected while it was engaged: "
            "connecting initialises an instrument, and for some that makes it move."
            if held
            else ""
        )
        note = await self._ask(
            "reset",
            f"Releasing the emergency stop lets commands run again.{connects} Why is it safe to continue? "
            "(one line; an empty line cancels)",
        )
        if not note or not note.strip():
            self.say("Reset cancelled; the emergency stop stays engaged.")
            return
        word = await self._ask(
            "reset", "Type the word reset to release the emergency stop (anything else cancels)."
        )
        if (word or "").strip() != "reset":
            self.say("Reset cancelled; the emergency stop stays engaged.")
            return
        try:
            connected = await self.lab.reset_emergency_stop(operator=self.operator, note=plain(note, 500))
        except LabmuxError as exc:  # AuditError included: the reset was not recorded, so it did not happen
            self.say(still_engaged_text(exc), "error")
            return
        self.say(f"The emergency stop was released by {safe_text(self.operator, newlines=False)}.", "bold")
        # The devices the lab had not connected while the stop was engaged are connected now.
        ready = sorted(d for d, error in (connected or {}).items() if not error)
        if ready:
            self.say(f"Connected: {', '.join(ready)}")
        for device_id, error in sorted((connected or {}).items()):
            if error:
                message = error.get("message", "") if isinstance(error, Mapping) else error
                self.say(
                    f"!! {safe_text(device_id, newlines=False)} could not be connected: "
                    f"{_short(message, 300)} - fix it, then restart labmux, which connects it "
                    "(no front end reconnects a single device).",
                    "error",
                )

    async def _renew(self) -> None:
        if not await self._stop_turn():
            self.say("The model's turn does not stop; /new has to wait until it has. ! and /quit still work.")
            return
        await self._close_conversation()
        try:
            await self._new_conversation()
        except Exception as exc:
            self._error(exc)
            self.say("There is no conversation with a model now; /new tries again.")
            await self._close_conversation()
            return
        model = (self.backend.model or self.backend.name) if self.backend is not None else "?"
        self.say(f"A new conversation with {safe_text(model, newlines=False)} has begun.", "bold")

    def _note(self, text: str) -> None:
        if self.agent is not None:
            self.agent.note(text)

    def _say_extra(self, summary: Mapping[str, Any]) -> None:
        for key in ("jobs_still_running", "problems"):
            if summary.get(key):
                self.say(f"{key.replace('_', ' ')}: {_short(summary[key], 300)}", "warning")
        if summary.get("warning"):
            self.say(f"!! {safe_text(summary['warning'], newlines=False)}", "error")

    # -- the emergency stop ------------------------------------------------------------------------

    def _emergency_stop(self, reason: str) -> None:
        """``!``: engage the lab's emergency stop now, then interrupt the turn.  No question."""
        self._own_estop += 1
        stopping = asyncio.ensure_future(
            self.lab.emergency_stop(reason or _ESTOP_DEFAULT_REASON, ctx=self.ctx)
        )  # created first: it runs before anything else this line causes
        self.say("EMERGENCY STOP - stopping every device now.", "error")
        self._interrupt()
        report = asyncio.ensure_future(self._report_stop(stopping, reason))
        self._stops.add(report)
        report.add_done_callback(self._stops.discard)
        report.add_done_callback(self._task_done)

    async def _report_stop(
        self, stopping: asyncio.Future[dict[str, Any]], reason: str, *, leaving: bool = False
    ) -> dict[str, Any]:
        try:
            summary = await asyncio.shield(stopping)
        finally:
            self._own_estop -= 1
        devices = summary.get("devices", {})
        confirmed = sorted(
            d for d, r in devices.items() if isinstance(r, Mapping) and r.get("outcome") == "stopped"
        )
        unconfirmed = {d: r for d, r in devices.items() if d not in confirmed}
        self.say(f"Accepted the stop: {', '.join(confirmed) or 'none'}", "bold")
        if summary.get("message"):  # every device accepted: what that does and does not mean
            self.say(safe_text(summary["message"], newlines=False))
        for device_id, answer in sorted(unconfirmed.items()):
            self.say(f"!! {device_id} DID NOT CONFIRM A SAFE STATE: {_short(answer, 200)}", "error")
        cancelled = summary.get("cancelled_jobs") or []
        if cancelled:
            self.say(f"Cancelled jobs: {', '.join(map(str, cancelled))}")
        self._say_extra(summary)
        gone = leaving or self.one_shot is not None  # no prompt comes back to type /reset at
        how = "labmux estop reset, or /reset in the next chat" if gone else "/reset"
        self.say(
            f"The emergency stop stays engaged until an operator resets it ({how}). It is a software "
            "stop: use the hardware emergency stop if anything still moves.",
            "bold",
        )
        unsure = ", ".join(sorted(unconfirmed)) or "none"
        self._note(
            f"The operator engaged the emergency stop at the terminal (reason: {reason or 'none given'}). "
            "Every job was cancelled. Devices that accepted the stop (parts that were moving may still be "
            f"coming to rest): {', '.join(confirmed) or 'none'}; "
            f"devices that did not: {unsure}. Nothing that acts will run until a person resets the stop; "
            "do not try to work around it."
        )
        self._prompt()
        return summary

    # -- lab events --------------------------------------------------------------------------------

    def _on_event(self, event: Event) -> None:
        """Called by the lab for every event, synchronously.  Cheap, and never raises."""
        try:
            if event.type == "approval.resolved":
                self._decided(event.data)
            if event.type == "estop.engaged" and self._own_estop:
                return  # the ! that caused it reports it in full
            if self._tool is not None:
                self._tool.events.append(event)  # shown once the call's own result is in
                return
            said = self._said
            self._show_event(event)
            if self._said != said:
                self._reprompt()  # a question that scrolled up still waits
        except Exception:
            log.exception("could not show lab event %s", event.type)

    def _decided(self, data: Mapping[str, Any]) -> None:
        """An approval was decided: if it was the one this terminal is asking about, keep by whom."""
        question = self._question
        if (
            question is not None
            and question.request is not None
            and question.request.id == data.get("approval_id")
            and data.get("outcome") in ("approved", "denied")
            and data.get("channel") != "terminal"
        ):
            question.decided_elsewhere = dict(data)

    def _flush_events(self) -> None:
        call, self._tool = self._tool, None
        for event in call.events if call is not None else []:
            self._show_event(event)

    def _show_event(self, event: Event) -> None:
        data = event.data
        agent_actor = self.agent.actor if self.agent is not None else ""
        if event.type == "job.updated":
            job_id = data.get("job_id")
            if not data.get("finished") or job_id in self._shown_jobs:
                return
            self._shown_jobs.add(str(job_id))
            status = data.get("status")
            self.say(f"[lab] {_job_line(data)}", "warning" if status in ("failed", "denied") else "dim")
            if job_id in self._my_jobs and status in ("failed", "cancelled") and not self.lab.estop.engaged:
                error = data.get("error") or {}
                message = error.get("message", "") if isinstance(error, Mapping) else ""
                self._note(
                    f"In the background, job {job_id} ({_what(data)}) ended: {status}. {message}".strip()
                )
        elif event.type == "estop.engaged":
            by = data.get("engaged_by", "?")
            self.say(
                f"[lab] EMERGENCY STOP ENGAGED by {_short(by)}: {safe_text(data.get('reason', ''), newlines=False)}. "
                "/reset releases it when it is safe.",
                "error",
            )
            if by != agent_actor:
                self._note(f"The emergency stop was engaged by {by}: {data.get('reason', '')}")
        elif event.type == "estop.reset":
            by = data.get("operator", "?")
            self.say(f"[lab] The emergency stop was reset by {_short(by)}.", "bold")
            self._note(f"The emergency stop was reset by {by}; commands can run again.")
        elif event.type == "device.state" and data.get("state") == "error":
            self.say(f"[lab] device {_short(data.get('device_id'))} is in the error state.", "warning")
        elif event.type == "approval.requested":
            if data.get("actor") == agent_actor and data.get("source") == "chat":
                return
            self.say(
                f"[lab] approval {data.get('approval_id')} requested by {_short(data.get('actor'))} via "
                f"{_short(data.get('source'))}: {_short(data.get('title'))} (risk {data.get('max_risk')}); "
                "it is answered in the operator console.",
                "dim",
            )

    # -- leaving -----------------------------------------------------------------------------------

    async def _leave(self, *, ask: bool) -> None:
        """End the chat; first say what leaving leaves behind, and offer to stop it."""
        if self._quitting:
            return
        self._quitting = True
        try:
            if not await self._stop_turn():
                self.say(
                    f"[warning] The model's turn did not stop within {TURN_STOP_TIMEOUT_S:g} s; leaving anyway.",
                    "warning",
                )
            active = self.lab.jobs.active()
            if active:
                devices = sorted(
                    {device for job in active for device in (job.devices or {job.device_id}) if device}
                )
                listing = [
                    f"{len(active)} job(s) are still active:",
                    *(f"  {_job_line(job.snapshot())}" for job in active),
                    "Leaving closes the lab: these jobs are cancelled and NO DEVICE IS STOPPED.",
                    f"Devices that may still be running: {', '.join(devices) or 'none known'}.",
                ]
                if ask and self.interactive:
                    self.say("\n".join(listing), "warning")
                    answer = await self._ask("leave", "Stop all devices now? [y/N]")
                    if (answer or "").strip().lower() in ("y", "yes"):
                        self._own_estop += 1
                        stopping = asyncio.ensure_future(
                            self.lab.emergency_stop(
                                "the operator stopped everything before leaving", ctx=self.ctx
                            )
                        )
                        await self._report_stop(stopping, "stopped everything before leaving", leaving=True)
                    else:
                        self.say(
                            f"Leaving without stopping: {', '.join(devices) or 'no device'} may still be running."
                        )
                else:
                    _write(self.err, "labmux chat: " + "\n".join(listing) + "\n")
        finally:
            self._leaving.set()


# -- describing tool calls and lab objects ---------------------------------------------------------


def _describe_call(name: str, arguments: object) -> str:
    """``execute_command(shaker_1.start_shaking speed_rpm=300 duration_s=60)``: one line, values shortened."""
    label = safe_text(name, newlines=False)
    if not isinstance(arguments, Mapping):
        return f"{label}({_short(arguments)})"
    args = dict(arguments)
    parts: list[str] = []
    if (
        name == "execute_command"
        and isinstance(args.get("device_id"), str)
        and isinstance(args.get("command"), str)
    ):
        parts.append(f"{_short(args.pop('device_id'))}.{_short(args.pop('command'))}")
        params = args.pop("params", None)
        if isinstance(params, Mapping):
            parts += [f"{_short(key)}={_short(value)}" for key, value in params.items()]
        elif params is not None:
            parts.append(f"params={_short(params)}")
    parts += [f"{_short(key)}={_short(value)}" for key, value in args.items()]
    inside = _capped("", parts, MAX_LINE_CHARS - len(label) - 2).lstrip(" ")
    return f"{label}({inside})"


#: Keys of a tool result that the outcome line already accounts for.
_SHOWN_KEYS = frozenset(
    {
        "job_id",
        "status",
        "finished",
        "error",
        "result",
        "kind",
        "device_id",
        "command",
        "params",
        "risk",
        "elapsed_s",
        "cancellable",
        "next",
        "started",
        "warning",
        "message",
        "title",
        "steps",
        "replayed",
        "duplicate_of_pending",
    }
)


def _describe_outcome(is_error: bool, data: Mapping[str, Any]) -> tuple[str, list[str]]:
    """The outcome line of a tool call, and what must be shown prominently below it."""
    alerts: list[str] = []
    error = data.get("error")
    error_map = error if isinstance(error, Mapping) else {}
    job_id, status = data.get("job_id"), data.get("status")
    code = error_map.get("code")
    if "job_id" not in data and (code in _NOT_RUN_CODES or code in _NO_RESULT_CODES):
        # The agent's own answer for a call it did not run, or whose result it does not have:
        # not a refusal by the lab.  A job of the lab is never this - a job that failed with
        # internal_error (a driver's bug) ran, and is reported as failed below.
        label = "not run" if code in _NOT_RUN_CODES else "no result"
        line = f"{label} ({safe_text(code, newlines=False)}): {_error_text(error_map)}"
        return line, _alerts(data, error_map, alerts)
    if isinstance(job_id, str) and isinstance(status, str):
        verdict = "ok" if not is_error else ("refused" if status == "denied" else "failed")
        if status == "cancelled" and error_map.get("code") == "stopped":
            # Ended by its stop (a stop command, the instrument's stop key): nothing went wrong.
            verdict = "stopped"
        line = f"{verdict} {safe_text(job_id, newlines=False)} {safe_text(status, newlines=False)}"
        if error_map:
            line += f": {_error_text(error_map)}"
        elif "result" in data and data["result"] is not None:
            line += f" result={_short(data['result'], SHORT_RESULT_CHARS)}"
        if len(json.dumps(data.get("result"), default=repr)) > SHORT_RESULT_CHARS:
            line += f" (/jobs {safe_text(job_id, newlines=False)} shows all)"
    elif error_map:
        line = f"refused: {_error_text(error_map)}"
    else:
        line = f"{'error' if is_error else 'ok'} {_short(dict(data), SHORT_RESULT_CHARS)}"
        return line, _alerts(data, error_map, alerts)
    if data.get("replayed") is True:
        line += f" ({REPLAYED_TEXT})"
    if data.get("duplicate_of_pending") is True:
        line += f" ({DUPLICATE_TEXT})"
    extra = [f"{_short(key)}={_short(value)}" for key, value in data.items() if key not in _SHOWN_KEYS]
    if extra:
        line = _capped(line, extra, len(line) + MAX_LINE_CHARS)
    return line, _alerts(data, error_map, alerts)


def _alerts(data: Mapping[str, Any], error: Mapping[str, Any], alerts: list[str]) -> list[str]:
    warning = data.get("warning")
    if isinstance(warning, str) and warning.strip():
        alerts.append(safe_text(warning, newlines=False))
    details = error.get("details")
    stop = details.get("device_stop") if isinstance(details, Mapping) else None
    if isinstance(stop, Mapping):
        if stop.get("outcome") == "stopped":
            alerts.append(f"device stop: {_short(dict(stop), 200)}")
        else:
            alerts.append(f"DEVICE STOP NOT CONFIRMED: {_short(dict(stop), 200)}")
    text = json.dumps(data, default=repr, ensure_ascii=False)
    if any(mark in text for mark in _NOT_CONFIRMED) and not any(
        mark in alert for alert in alerts for mark in _NOT_CONFIRMED
    ):
        alerts.append("AN INSTRUMENT DID NOT CONFIRM A SAFE STATE - see the result above and check it now.")
    return alerts


def already_decided_text(approval_id: object, approved: bool, approver: object, channel: object) -> str:
    """``approval apr-1 was already approved by ana (console)``: a request someone else answered first.

    The lab's own form of the fact (``ApprovalAlreadyDecidedError``); the
    terminal, the command line and the console page all say it this way.
    """
    verdict = "approved" if approved else "declined"
    who = one_line(approver or "someone", 80)
    where = f" ({one_line(channel, 40)})" if channel else ""
    return f"approval {one_line(approval_id, 40)} was already {verdict} by {who}{where}"


def still_engaged_text(exc: LabmuxError) -> str:
    """What a failed reset of the emergency stop means, in the words every front end uses."""
    hint = f" ({safe_text(exc.hint, newlines=False)})" if exc.hint else ""
    return f"The emergency stop is STILL ENGAGED: {safe_text(exc.message, newlines=False)}{hint}"


def _error_text(error: Mapping[str, Any]) -> str:
    message = safe_text(error.get("message", error.get("code", "error")), newlines=False)
    hint = error.get("hint")
    return f"{message} ({safe_text(hint, newlines=False)})" if hint else message


def _job_ids(data: Mapping[str, Any]) -> set[str]:
    ids: set[str] = set()
    if isinstance(data.get("job_id"), str):
        ids.add(data["job_id"])
    for key in ("cancelled_jobs", "jobs_still_running"):
        value = data.get(key)
        if isinstance(value, list):
            ids |= {item for item in value if isinstance(item, str)}
    return ids


def _what(snapshot: Mapping[str, Any]) -> str:
    if snapshot.get("command"):
        return f"{snapshot.get('device_id')}.{snapshot.get('command')}"
    return str(snapshot.get("title") or snapshot.get("kind") or "job")


def _job_line(snapshot: Mapping[str, Any]) -> str:
    line = f"{snapshot.get('job_id')} {_what(snapshot)} {snapshot.get('status')}"
    progress = snapshot.get("progress")
    if isinstance(progress, (int, float)) and not snapshot.get("finished"):
        line += f" {progress:.0%}"
    error = snapshot.get("error")
    if isinstance(error, Mapping):
        line += f": {_error_text(error)}"
    return safe_text(line, newlines=False)


# -- the entry point -------------------------------------------------------------------------------


async def run_chat(
    lab: Lab,
    toolset: Toolset,
    backend_factory: Callable[[], ModelBackend],
    *,
    operator: str,
    prompt: str | None = None,
    lines: AsyncIterator[str] | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
    interactive: bool | None = None,
    color: bool | None = None,
    limits: AgentLimits | None = None,
    extra_instructions: str = "",
    show_thinking: bool = False,
    sigint: SigintInstaller | None = None,
    automations: AutomationStore | None = None,
) -> int:
    """Run the terminal chat on a started lab and return the process exit code.

    :param lab: the lab, started (``async with lab:``).  The chat does not
        close it; whoever started it does, after this returns.
    :param toolset: the lab's tools, as the model gets them.
    :param backend_factory: makes a fresh, unstarted model backend - once at
        the start and again for every ``/new``.
    :param operator: the person at this terminal: recorded as the approver and
        as the actor of every slash command.
    :param prompt: one-shot mode: run this one turn, print its outcome and
        return 0 if it ended normally, 1 otherwise.  No slash commands and no
        approver (requests that need approval fail with the lab's "no
        approval channel" error); ``!`` and Ctrl-C still work.
    :param lines: where input comes from; default: stdin (:class:`StdinLines`).
    :param out: default ``sys.stdout``.  ``err``: default ``sys.stderr``.
    :param interactive: ``None``: stdin and ``out`` are terminals.  Without a
        terminal there is nobody to approve or to ask: typed lines are taken
        one after the other, and on leaving with active jobs their devices are
        listed on ``err``.
    :param color: ``None``: ``out`` is a terminal and ``NO_COLOR`` is not set.
    :param limits: per-turn limits for the model.
    :param extra_instructions: appended to the lab's instructions for the model.
    :param show_thinking: show the model's reasoning where the provider gives it.
    :param sigint: installs the Ctrl-C handler (default :func:`install_sigint`).
    :param automations: where ``/save``, ``/load`` and ``/automations`` keep
        saved automations; ``None``: those commands say they are not available.

    Returns 0 when the person leaves, 1 when an error ends the chat (it is
    printed as ``error:`` and ``hint:``).
    """
    stream = out or sys.stdout
    if interactive is None:
        interactive = _is_tty(sys.stdin) and _is_tty(stream)
    if lines is None and (prompt is None or interactive or _is_tty(sys.stdin)):
        # One-shot mode reads a keyboard (for !) but never a pipe: that is somebody else's input.
        lines = StdinLines()
    chat = _Chat(
        lab,
        toolset,
        backend_factory,
        operator=operator,
        prompt=prompt,
        lines=lines,
        out=stream,
        err=err or sys.stderr,
        interactive=interactive,
        color=_use_color(stream) if color is None else color,
        limits=limits or DEFAULT_LIMITS,
        extra_instructions=extra_instructions,
        show_thinking=show_thinking,
        sigint=sigint or install_sigint,
        automations=automations,
    )
    return await chat.run()
