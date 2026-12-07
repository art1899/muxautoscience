"""Human approval of risky requests.

The one property this module exists to guarantee: **an approval can only come
from a human, over a channel the model cannot write to.**  The model-facing
tools can *cause* an approval request, and can see that one is pending, but
nothing they can call resolves it.  Decisions arrive either through the
caller's own interactive channel (a terminal prompt, a dialog, an MCP
elicitation - see :data:`labmux.context.Approver`) or through an operator
console calling :meth:`ApprovalBroker.resolve`.

Silence is a "no": a request nobody answers expires and nothing runs.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import hashlib
import hmac
import json
import logging
import secrets
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from labmux.context import Approver
from labmux.errors import (
    ApprovalAlreadyDecidedError,
    ApprovalDeniedError,
    ApprovalTimeoutError,
    ApprovalUnavailableError,
    LabmuxError,
    SafetyViolationError,
)
from labmux.events import EventBus
from labmux.safety.estop import utc_text

__all__ = [
    "ApprovalBroker",
    "ApprovalDecision",
    "ApprovalItem",
    "ApprovalRequest",
    "duration_text",
    "format_call",
    "one_line",
    "plain",
    "printable",
    "show_value",
]

log = logging.getLogger(__name__)

_RISK_ORDER = ["safe", "low", "moderate", "high"]


def printable(text: str) -> str:
    """``text`` with every character that is not printable written as an escape.

    Control and format characters, bidirectional overrides, the line and
    paragraph separators (U+2028, U+2029), NEL (U+0085), unassigned and
    private-use code points and lone surrogates become ``\\uXXXX``
    (``\\UXXXXXXXX`` beyond the basic plane): visible, harmless, and still
    exactly identifiable.  Ordinary text in any script is left as it is.
    """
    if text.isprintable():
        return text
    return "".join(
        ch if ch.isprintable() else f"\\u{ord(ch):04x}" if ord(ch) <= 0xFFFF else f"\\U{ord(ch):08x}"
        for ch in text
    )


def show_value(value: Any) -> str:
    """A parameter value as a person should read it: JSON, in full, on one line.

    Unlike :func:`plain` this drops and shortens nothing - the value is what
    will run - but no character in it can act on the display: a line break,
    a right-to-left override or an escape sequence inside a string shows up
    as the escape it is (see :func:`printable`) instead of rearranging the
    prompt around it.
    """
    try:
        text = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        try:
            text = repr(value)
        except RecursionError:
            text = f"<{type(value).__name__} nested too deeply to show>"
    except RecursionError:  # parameters are refused long before this depth; never crash a prompt
        text = f"<{type(value).__name__} nested too deeply to show>"
    return printable(text)


def format_call(device_id: str, command: str, params: Mapping[str, Any], units: Mapping[str, str]) -> str:
    """One command as a person should read it: every parameter, with its unit.

    Nothing is abbreviated - what a human approves must be what runs - and
    nothing a requester put into a value or a parameter name can pose as
    part of the prompt: the result is one line of printable characters.
    """
    parts = []
    for name, value in params.items():
        key = show_value(str(name))[1:-1]
        if value is None:
            parts.append(f"{key}=<not set>")
            continue
        text = show_value(value)
        is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
        parts.append(f"{key}={text} {units[name]}" if is_number and name in units else f"{key}={text}")
    return f"{device_id}.{command}({', '.join(parts)})"


def duration_text(seconds: float) -> str:
    """A duration in the units a person thinks in: ``90`` -> ``1 min 30 s``, ``86400`` -> ``1 d``."""
    if seconds < 60:
        return f"{seconds:g} s"
    whole = int(seconds)
    days, rest = divmod(whole, 86_400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    left = secs + (seconds - whole)
    parts = [f"{days} d" if days else "", f"{hours} h" if hours else "", f"{minutes} min" if minutes else ""]
    parts.append(f"{left:g} s" if left else "")
    return " ".join(part for part in parts if part)


def one_line(text: object, limit: int = 120) -> str:
    """What a requester wrote about itself or its request, for an approval prompt.

    Its name, where it calls from, the name of its protocol, the note on a
    step: one line of at most ``limit`` characters in which every character
    that is not printable is shown as its escape (see :func:`printable`) -
    so that it cannot pose as part of the prompt, and so that the person
    reading it sees that something was hidden in it.  Ordinary text in any
    script stays as it is; spaces at either end are dropped.  Text that is too
    long is cut, never in the middle of an escape, and ends in an ellipsis.
    """
    raw = str(text).strip(" ")
    pieces = [printable(ch) for ch in raw[: limit + 1]]
    if len(raw) <= limit and sum(len(piece) for piece in pieces) <= limit:
        return "".join(pieces)
    kept: list[str] = []
    used = 0
    for piece in pieces:
        if used + len(piece) > limit - 1:
            break
        kept.append(piece)
        used += len(piece)
    return "".join(kept) + "\u2026"


def plain(text: str, limit: int = 120) -> str:
    """Text supplied by the requester, made safe to show next to labmux's own words.

    One line, bounded, no control characters: whatever is not printable
    becomes a space.  For what a requester wrote that goes into an approval
    prompt, use :func:`one_line`, which shows such characters as escapes
    instead of hiding that they were there.
    """
    cleaned = " ".join("".join(ch if ch.isprintable() else " " for ch in str(text)).split())
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1] + "\u2026"


@dataclass(frozen=True)
class ApprovalItem:
    """One command a human is being asked to allow, with everything spelled out.

    Every field is produced by labmux from the validated request and the
    device's own description - none of it is text written by the requester.
    """

    device_id: str
    device_name: str
    command: str
    #: Fully resolved parameters - defaults included, nothing implicit.
    params: dict[str, Any]
    risk: str
    #: Why approval is needed (risk level, thresholds crossed).  Empty for a
    #: step of a protocol that would not need approval on its own.
    reasons: tuple[str, ...] = ()
    #: ``{parameter: unit}`` for the numeric parameters.
    units: dict[str, str] = field(default_factory=dict)
    #: ``{parameter: "100 to 3000 rpm"}``: what the device accepts.
    ranges: dict[str, str] = field(default_factory=dict)
    #: What the approver should verify in person, because software cannot.
    checks: tuple[str, ...] = ()
    simulated: bool = False
    #: Maturity of the driver: ``experimental``, ``community``, ``verified``, ``simulated``.
    maturity: str = ""
    #: First line of the command's documentation.
    summary: str = ""
    #: Position in the protocol (1-based); ``None`` for a single command.
    step: int | None = None
    #: For a step of a protocol: how long after the approval it can start at
    #: the earliest (the fixed waits before it) ...
    earliest_start_s: float = 0.0
    #: ... and how long the waits before it can take at most (fixed waits
    #: plus the time limits of conditions).  Commands take their own time on top.
    latest_start_s: float = 0.0
    #: What the instrument itself says about this command (``Device.approval_context``):
    #: at most 10 printable lines.  Text from the driver, not from labmux - shown as such -
    #: and part of what is approved.
    instrument_notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "device_id": self.device_id,
            # The site's free text: shown like everything else in a prompt, on one printable line.
            "device_name": printable(self.device_name),
            "command": self.command,
            # The call on one printable line (see format_call): the form to show.
            "call": format_call(self.device_id, self.command, self.params, self.units),
            "params": self.params,
            "units": self.units,
            "ranges": self.ranges,
            "risk": self.risk,
            "reasons": list(self.reasons),
            "checks": list(self.checks),
            "simulated": self.simulated,
            "maturity": self.maturity,
            "summary": self.summary,
        }
        if self.step is not None:
            out["step"] = self.step
        if self.latest_start_s:
            out["earliest_start_s"] = self.earliest_start_s
            out["latest_start_s"] = self.latest_start_s
        if self.instrument_notes:
            out["instrument_notes"] = list(self.instrument_notes)
        return out

    def _when(self) -> str:
        """When this step of a protocol can start, counted from the approval; ``""`` if at once."""
        parts = []
        if self.earliest_start_s:
            parts.append(f"no earlier than {duration_text(self.earliest_start_s)} after your approval")
        if self.latest_start_s > self.earliest_start_s:
            parts.append(f"the waits before it can take up to {duration_text(self.latest_start_s)}")
        return "; ".join(parts)

    def render(self) -> str:
        sim = " [SIMULATED]" if self.simulated else ""
        call = format_call(self.device_id, self.command, self.params, self.units)
        lines = [f"{call}  risk: {self.risk.upper()}{sim}"]
        if self.summary:
            lines.append(f"what:   {plain(self.summary, 200)}")
        lines += [f"the instrument says: {note}" for note in self.instrument_notes]
        if self.reasons:
            lines.append("why:    " + "; ".join(self.reasons))
        if self._when():
            lines.append(f"when:   {self._when()}")
        if self.ranges:
            lines.append("limits: " + "; ".join(f"{name} {text}" for name, text in self.ranges.items()))
        lines += [f"check:  {check}" for check in self.checks]
        return "\n    ".join(lines)


@dataclass
class ApprovalRequest:
    """What a person is asked to approve: one command, or a whole protocol with its steps.

    It carries everything the person needs to decide (the items with their
    risk, limits and reasons, the plan, the time the approval is valid for)
    and a digest of it, so that what runs is what was approved.
    """

    id: str
    #: ``"command"`` or ``"protocol"``.
    kind: str
    #: ``device.command`` for a command; for a protocol the name its requester
    #: gave it (requester's text: shown as such, never as a description).
    title: str
    items: list[ApprovalItem]
    actor: str
    source: str
    job_id: str | None
    created_at: float
    expires_at: float
    #: For protocols: every step in order, one line each, including the waits
    #: and reads that need no approval themselves.  A human approves the whole.
    plan: list[str] = field(default_factory=list)
    #: Reasons that concern the request as a whole (e.g. it repeats a recent one).
    reasons: tuple[str, ...] = ()
    #: Set by the broker: only a labmux-controlled channel (its terminal chat
    #: or web console) may approve this request; a dialog relayed by a
    #: third-party client is not accepted for its level of risk.
    operator_only: bool = False
    #: For protocols: what the fixed waits of the plan add up to ...
    min_duration_s: float = 0.0
    #: ... and how long its waits can take at most, the time limits of its
    #: conditions included.  Time is part of what is approved.
    max_duration_s: float = 0.0
    #: Per-request secret mixed into :attr:`digest`.  Never shown, never
    #: serialised: the id is visible to the requester (``approval_id`` in its
    #: job), so a digest of id and content alone could be worked out by it.
    _nonce: bytes = field(default_factory=lambda: secrets.token_bytes(16), init=False, repr=False)

    @classmethod
    def new(
        cls,
        *,
        kind: str,
        title: str,
        items: list[ApprovalItem],
        actor: str,
        source: str,
        job_id: str | None,
        timeout_s: float,
        plan: list[str] | None = None,
        reasons: tuple[str, ...] = (),
        min_duration_s: float = 0.0,
        max_duration_s: float = 0.0,
    ) -> ApprovalRequest:
        """Create a request.  ``actor`` and ``source`` are the requester's own words
        about itself: they are kept to one bounded, printable line (:func:`one_line`)."""
        now = time.time()
        return cls(
            id=f"apr-{uuid.uuid4().hex[:8]}",
            kind=kind,
            title=title,
            items=items,
            actor=one_line(actor, 80) or "(unnamed)",
            source=one_line(source, 40) or "(unnamed)",
            job_id=job_id,
            created_at=now,
            expires_at=now + timeout_s,
            plan=list(plan or []),
            reasons=tuple(reasons),
            min_duration_s=min_duration_s,
            max_duration_s=max_duration_s,
        )

    @property
    def max_risk(self) -> str:
        return max((item.risk for item in self.items), key=_RISK_ORDER.index, default="safe")

    @property
    def needing_approval(self) -> list[ApprovalItem]:
        """The items that are the reason a human is being asked."""
        return [item for item in self.items if item.reasons]

    @property
    def digest(self) -> str:
        """Short fingerprint of exactly what is being approved, and of this request.

        Eight lowercase hex digits.  The same request shows the same digest on
        every channel, so a person can match the prompt in front of them with
        the one on the console; and the broker compares it before and after
        the answer, so a request whose content changed meanwhile approves
        nothing.  It is keyed with a secret of this request (and its id):
        two requests with identical content still have different digests, so
        a requester that saw one cannot tell a person what to type for the
        next (high-risk approvals ask for it to be typed or sent back).
        """
        content = json.dumps(
            [
                self.id,
                self.kind,
                [
                    [
                        i.device_id,
                        i.command,
                        i.params,
                        *([list(i.instrument_notes)] if i.instrument_notes else []),
                    ]
                    for i in self.items
                ],
                self.plan,
            ],
            sort_keys=True,
            default=repr,
        )
        return hmac.new(self._nonce, content.encode(), hashlib.sha256).hexdigest()[:8]

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "approval_id": self.id,
            "kind": self.kind,
            "title": self.title,
            "actor": self.actor,
            "source": self.source,
            "job_id": self.job_id,
            "max_risk": self.max_risk,
            "digest": self.digest,
            "operator_only": self.operator_only,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            # For a reader: the same two times in words, and how long the request stays open
            # (real seconds: a person's time).
            "created_at_utc": utc_text(self.created_at),
            "expires_at_utc": utc_text(self.expires_at),
            "expires_in_s": round(max(0.0, self.expires_at - time.time()), 1),
            "reasons": list(self.reasons),
            "items": [item.to_dict() for item in self.items],
            "plan": list(self.plan),
        }
        if self.kind == "protocol":
            out["min_duration_s"] = self.min_duration_s
            out["max_duration_s"] = self.max_duration_s
        return out

    def _time_note(self) -> str:
        """How long the plan's waits take, in words; ``""`` for a plan without waits."""
        if not self.max_duration_s:
            return ""
        note = f"The waits in this plan add up to at least {duration_text(self.min_duration_s)}"
        if self.max_duration_s > self.min_duration_s:
            note += (
                f"; with the time limits of its conditions it can take up to "
                f"{duration_text(self.max_duration_s)}"
            )
        return note + ". The commands take their own time on top."

    def render(self) -> str:
        """Plain-text form for terminals and for MCP elicitation messages."""
        simulated = bool(self.items) and all(item.simulated for item in self.items)
        where = "SIMULATED devices only" if simulated else "REAL HARDWARE"
        lines: list[str] = []
        actor, source = one_line(self.actor, 80), one_line(self.source, 40)
        if self.kind == "protocol":
            lines.append(
                f"{actor} (via {source}) asks to run a protocol of {len(self.plan)} step(s) "
                f"on {where}. Highest risk: {self.max_risk.upper()}."
            )
            lines.append(f'  Requester\'s name for it: "{one_line(self.title)}"')
            lines += [f"  Note: {reason}" for reason in self.reasons]
            if self._time_note():
                lines.append(f"  Time: {self._time_note()}")
            flagged = self.needing_approval
            if flagged:
                lines.append("Steps that need your attention:")
                for item in flagged:
                    number = f"step {item.step}: " if item.step is not None else ""
                    lines.append(f"  {number}{item.render()}")
            lines.append("The whole plan, in order:")
            lines += [f"  {n:>2}. {printable(line)}" for n, line in enumerate(self.plan, 1)]
        else:
            lines.append(f"{actor} (via {source}) asks to run on {where}:")
            lines += [f"  {item.render()}" for item in self.items]
            lines += [f"  Note: {reason}" for reason in self.reasons]
        lines.append(f"Request {self.id}, digest {self.digest}. Unanswered requests are refused.")
        return "\n".join(lines)


@dataclass(frozen=True)
class ApprovalDecision:
    """A person's answer to an approval request.

    The answer crosses a trust boundary - it comes out of a web form, a JSON
    body, a dialog in somebody else's program - so it checks itself:
    ``approved`` must be a real ``bool`` (the string ``"false"`` is truthy,
    and a "no" must never become a "yes" on its way in), and the decision
    must say who made it and where.  Anything else raises, and a decision
    that cannot be constructed approves nothing.
    """

    approved: bool
    #: Identity of the human who decided, as far as the channel knows it.
    approver: str
    #: Where the decision was made: ``terminal``, ``web``, ``mcp-elicitation``, ``console``.
    channel: str
    comment: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.approved, bool):
            raise TypeError(
                f"approved must be True or False, not a {type(self.approved).__name__} "
                f"({plain(repr(self.approved), 40)}): convert the form or JSON value explicitly"
            )
        for name in ("approver", "channel"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise TypeError(f"{name} must be a string, not a {type(value).__name__}")
            if not value.strip():
                raise ValueError(f"{name} must not be empty: a decision says who made it and where")
        if not isinstance(self.comment, str):
            raise TypeError(f"comment must be a string, not a {type(self.comment).__name__}")


class ApprovalBroker:
    """Holds pending approval requests and matches them with human decisions."""

    def __init__(
        self,
        events: EventBus,
        *,
        timeout_s: float = 300.0,
        client_max_risk: str | None = "moderate",
        record: Callable[..., None] | None = None,
    ) -> None:
        self._events = events
        self.timeout_s = timeout_s
        #: Writes an audit record (``record(event, **fields)``); the lab passes its own.
        self._record = record
        #: The event loop the broker serves (see :meth:`bind_loop`).
        self._loop: asyncio.AbstractEventLoop | None = None
        #: The answers to recently decided requests: a second answer is compared with them.
        self._decided: OrderedDict[str, ApprovalDecision] = OrderedDict()
        #: Highest risk label a client-attested channel may approve; ``None``
        #: means such channels are not accepted at all.
        self.client_max_risk = client_max_risk
        self._pending: dict[str, tuple[ApprovalRequest, asyncio.Future[ApprovalDecision]]] = {}
        self._channels: list[str] = []

    # -- operator side ----------------------------------------------------

    def attach_channel(self, name: str) -> Callable[[], None]:
        """Declare that an out-of-band approval channel (an operator console) is listening.

        While at least one is attached, requests from callers without their
        own interactive approver wait for it instead of failing immediately.
        Returns a function that detaches the channel.
        """
        self._channels.append(name)

        def detach() -> None:
            with contextlib.suppress(ValueError):
                self._channels.remove(name)

        return detach

    @property
    def channels(self) -> list[str]:
        return list(self._channels)

    def pending(self) -> list[ApprovalRequest]:
        return [request for request, _ in self._pending.values()]

    def bind_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        """Serve requests of ``loop``; the lab calls this when it starts (``None`` when it closes)."""
        self._loop = loop

    def _require_loop(self, what: str) -> None:
        loop = self._loop
        if loop is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not loop:
            raise LabmuxError(
                f"{what} was called from another thread or event loop than the one the lab runs in",
                hint="One lab, one event loop. From another thread use "
                "lab.approvals.resolve_threadsafe(...), which hands the answer to the lab's loop.",
            )

    def resolve_threadsafe(
        self,
        approval_id: str,
        *,
        approved: bool,
        approver: str,
        channel: str = "console",
        comment: str = "",
    ) -> concurrent.futures.Future[ApprovalRequest | None]:
        """:meth:`resolve` from another thread: hands the answer to the lab's event loop.

        Returns a :class:`concurrent.futures.Future` with what :meth:`resolve`
        returns or raises.  Do not wait for it on the lab's own loop thread.
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            raise LabmuxError(
                "the lab is not running, so there is no request to answer",
                hint="Start the lab first; an approval can only be answered while its request waits.",
            )
        outcome: concurrent.futures.Future[ApprovalRequest | None] = concurrent.futures.Future()

        def answer() -> None:
            try:
                outcome.set_result(
                    self.resolve(
                        approval_id, approved=approved, approver=approver, channel=channel, comment=comment
                    )
                )
            except BaseException as exc:
                outcome.set_exception(exc)

        loop.call_soon_threadsafe(answer)
        return outcome

    def resolve(
        self,
        approval_id: str,
        *,
        approved: bool,
        approver: str,
        channel: str = "console",
        comment: str = "",
    ) -> ApprovalRequest | None:
        """Record a human's decision.  Only operator-facing code may call this.

        ``approved`` must be ``True`` or ``False``.  Anything else - the text
        of a form field, a number, nothing - is refused with a
        :class:`LabmuxError` and not recorded: the request stays open.

        Must be called in the lab's event loop (from another thread:
        :meth:`resolve_threadsafe`); anything else raises :class:`LabmuxError`.

        The first answer counts.  The same answer again is accepted quietly
        (and returns ``None`` once the request has been dealt with); a
        *different* second answer raises :class:`ApprovalAlreadyDecidedError`,
        which carries the first decision, and is recorded as
        ``approval.late_answer`` - also when it comes in the same turn of the
        event loop as the first: two consoles do not race, the first to call
        this decides.  Only an answer through this method and one from the
        caller's own prompt (``request(approver=...)``) that are both in when
        the broker looks count as simultaneous; of those, a "no" wins.
        """
        self._require_loop("ApprovalBroker.resolve()")
        try:
            decision = ApprovalDecision(
                approved=approved, approver=approver, channel=channel, comment=comment
            )
        except (TypeError, ValueError) as exc:
            raise LabmuxError(
                f"this is not a decision that can be recorded: {exc}",
                hint="Pass approved=True or approved=False and the identity of the person who "
                "decided. Nothing was recorded; the request is still open.",
            ) from None
        entry = self._pending.get(approval_id)
        first: ApprovalDecision | None = None
        if entry is not None and entry[1].done() and not entry[1].cancelled():
            first = entry[1].result()
        elif entry is None:
            first = self._decided.get(approval_id)
            if first is None:
                raise LabmuxError(
                    f"no pending approval {approval_id!r}",
                    hint="It may have expired, been answered already, or been cancelled.",
                )
        if first is not None:
            if first.approved == decision.approved:
                return entry[0] if entry is not None else None  # the same answer again
            self._late_answer(approval_id, first, decision)
        assert entry is not None
        request, future = entry
        if not future.done():
            future.set_result(decision)
        return request

    def _late_answer(self, approval_id: str, first: ApprovalDecision, late: ApprovalDecision) -> None:
        """A second, different answer: recorded, and refused with the first decision."""
        said = {"approved": first.approved, "approver": first.approver, "channel": first.channel}
        if self._record is not None:
            try:
                self._record(
                    "approval.late_answer",
                    approval=approval_id,
                    first=said,
                    late={"approved": late.approved, "approver": late.approver, "channel": late.channel},
                )
            except Exception:
                log.exception("could not record a late answer to %s", approval_id)
        verdict = "approved" if first.approved else "declined"
        raise ApprovalAlreadyDecidedError(
            f"approval {approval_id} was already {verdict} by {first.approver} ({first.channel}); "
            "this answer was not taken",
            hint="The first answer stands. If it was wrong, stop the job (stop_device or emergency_stop) "
            "or cancel it, and talk to whoever answered first.",
            details={"first": said},
        )

    # -- requesting side --------------------------------------------------

    def client_may_approve(self, request: ApprovalRequest) -> bool:
        """Whether a dialog relayed by a third-party client may answer ``request``."""
        if self.client_max_risk is None:
            return False
        return _RISK_ORDER.index(request.max_risk) <= _RISK_ORDER.index(self.client_max_risk)

    async def request(
        self,
        request: ApprovalRequest,
        *,
        approver: Approver | None = None,
        trust: str = "client",
    ) -> ApprovalDecision:
        """Ask for a human decision and wait for it.

        Returns the decision if it is an approval - which only a real
        :class:`ApprovalDecision` whose ``approved`` is exactly ``True`` is.
        Raises :class:`ApprovalDeniedError`, :class:`ApprovalTimeoutError` or
        :class:`ApprovalUnavailableError` otherwise, and
        :class:`SafetyViolationError` if what the request shows was changed
        while it was being answered (its digest is taken before anybody is
        asked and compared when the answer is in) - in every such case the
        caller must not act.

        :param approver: the caller's own interactive channel, if it has one.
            Whatever it returns that is not a well-formed decision counts as
            "could not ask" and is logged.
        :param trust: ``"client"`` (the default) when a third-party program
            relays the question: such a channel is not asked about requests
            riskier than :attr:`client_max_risk`; those wait for an operator
            console.  ``"operator"`` when the channel is controlled by labmux
            and answered by an authenticated person.
        """
        what = "the protocol" if request.kind == "protocol" else request.title
        if approver is not None and trust != "operator" and not self.client_may_approve(request):
            request.operator_only = True
            approver = None
            if not self._channels:
                limit = self.client_max_risk or "none"
                raise ApprovalUnavailableError(
                    f"{what} needs approval at risk level {request.max_risk}, which this lab "
                    f"accepts only from its own operator console, not from a dialog in the "
                    f"client program (limit for those: {limit}); no console is attached",
                    hint="Ask the operator to open the labmux console (labmux serve) and approve "
                    "it there. Do not retry until then.",
                )
        if approver is None and not self._channels:
            raise ApprovalUnavailableError(
                f"{what} needs human approval (risk: {request.max_risk}), "
                "but no approval channel is attached",
                hint="Ask the operator to run the labmux console, to use an interactive "
                "chat, or to add a standing approval for this command to the lab's "
                "safety policy. Do not retry until then.",
            )
        loop = asyncio.get_running_loop()
        future: asyncio.Future[ApprovalDecision] = loop.create_future()
        # What is being approved, fixed before anybody sees the request.
        shown = request.digest
        self._pending[request.id] = (request, future)
        self._events.publish("approval.requested", request.to_dict())
        inline: asyncio.Task[ApprovalDecision | None] | None = None
        decision: ApprovalDecision | None = None
        outcome = "expired"
        try:
            if approver is not None:
                inline = asyncio.ensure_future(self._ask_inline(approver, request))
            waiting: set[asyncio.Future[Any]] = {future} | ({inline} if inline else set())
            while decision is None:
                remaining = request.expires_at - time.time()
                if remaining <= 0:
                    break
                done, waiting = await asyncio.wait(
                    waiting, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
                )
                if not done:
                    break
                answers: list[ApprovalDecision] = []
                if future in done:
                    answers.append(future.result())
                said = inline.result() if inline is not None and inline in done else None
                if said is not None:
                    answers.append(said)
                if answers:
                    # Two answers in the same moment - the console's and the caller's own prompt's,
                    # both in before this line runs: a "no" wins.  (Two answers through resolve()
                    # are not two here: the first counts and a different second is refused.)
                    decision = next((a for a in answers if a.approved is not True), answers[0])
                elif inline is not None and inline in done:
                    decision = inline.result()
                    if decision is None and not self._channels:
                        outcome = "unavailable"
                        raise ApprovalUnavailableError(
                            f"{what} needs human approval, but this client could "
                            "not ask its user and no operator console is attached",
                            hint="Ask the operator to approve from the labmux console or an "
                            "interactive chat. Do not retry until then.",
                        )
            if decision is None:
                raise ApprovalTimeoutError(
                    f"nobody answered the approval request for {what} "
                    f"within {request.expires_at - request.created_at:.0f} s; nothing was executed",
                    hint="Ask the operator whether they still want this before requesting again.",
                )
            if decision.approved is not True:
                outcome = "denied"
                reason = f": {decision.comment}" if decision.comment else ""
                raise ApprovalDeniedError(
                    f"{decision.approver} declined {what}{reason}",
                    hint="Do not retry the same request. Ask the operator how they want to proceed.",
                    details={"approver": decision.approver, "comment": decision.comment},
                )
            now = request.digest
            if now != shown:
                # The request object went through the hands of a channel and
                # came back different: the "yes" may be to something else.
                outcome = "altered"
                raise SafetyViolationError(
                    f"the approval request for {what} changed while it was being answered "
                    f"(digest {shown} became {now}); the approval is void and nothing was executed",
                    hint="An approval channel must show a request, not edit it. To run something "
                    "else, submit that as a new request.",
                    details={"digest_shown": shown, "digest_answered": now, "approver": decision.approver},
                )
            outcome = "approved"
            return decision
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            self._pending.pop(request.id, None)
            if decision is not None:
                self._decided[request.id] = decision
                while len(self._decided) > 1000:
                    self._decided.popitem(last=False)
            if inline is not None and not inline.done():
                inline.cancel()
            if not future.done():
                future.cancel()
            self._events.publish(
                "approval.resolved",
                {
                    "approval_id": request.id,
                    "job_id": request.job_id,
                    "outcome": outcome,
                    "approver": decision.approver if decision else None,
                    "channel": decision.channel if decision else None,
                },
            )

    @staticmethod
    async def _ask_inline(approver: Approver, request: ApprovalRequest) -> ApprovalDecision | None:
        """Ask the caller's own channel; ``None`` unless it gives a well-formed decision."""
        try:
            answer: Any = await approver(request)
            if answer is None:
                return None
            if not isinstance(answer, ApprovalDecision):
                raise TypeError(f"the approver returned a {type(answer).__name__}, not an ApprovalDecision")
            # Checked again here: the decision was made outside labmux.
            return ApprovalDecision(answer.approved, answer.approver, answer.channel, answer.comment)
        except asyncio.CancelledError:
            raise
        except Exception:
            # A broken prompt must never turn into an approval.
            log.exception("interactive approver failed for %s", request.id)
            return None
