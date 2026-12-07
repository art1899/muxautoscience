"""The operator console's server: one application, the page and a JSON API behind one gate.

The console is the surface that belongs to the *operator* - the person
responsible for the lab - and that a model cannot write to.  Here a person
sees what the lab is doing, approves or refuses what a model asked for, stops
things and resets the emergency stop; and here the browser chat lives.
:func:`create_app` builds it; :mod:`labmux.web.server` serves it.

Design, in short:

* Every request passes the gate in :mod:`labmux.web.security` before anything
  in this module runs (Host, Origin, fetch metadata, method and content type,
  authentication).  Every handler below checks once more that the gate left
  an identity: a routing mistake must fail closed.
* The handlers are thin.  They validate the request, call the lab's public
  methods with ``CallContext(actor=<operator>, source="console",
  operator=True)`` and return what the lab said.  Nothing here approves by
  itself, nothing resets the emergency stop without a signed-in person's
  explicit request, and nothing is reported as done that was not observed.
* A request to stop is never refused over the form of its body.
* Requests under ``/mcp`` go to the MCP application the caller passed in,
  untouched.  It has its own gate and its own token.

The API
=======

Everything is JSON (UTF-8).  State changes are POST or DELETE with
``Content-Type: application/json`` and a JSON *object* as body (``{}`` or an
empty body if there is nothing to say); a body may be at most 64 KiB; unknown
fields are refused (400), as are fields given twice.  The two requests to stop
(``POST /api/estop``, ``POST /api/devices/{id}/stop``) are the exception: they
are carried out whatever their body - its content type, size and form are not
judged, and a ``reason`` is taken from it only if it is a JSON object of at
most 64 KiB (see :mod:`labmux.web.security`, step 4).  Errors have the shape
``{"error": {"type": str, "message": str, "hint": str, "details"?: {...}}}``
with a fitting status and never a traceback; ``type`` is the lab's error code
where the lab refused (``unknown_device``, ``not_cancellable``, ...).  Statuses
of the gate: 400 (ambiguous headers), 401 ``unauthenticated``, 403
``foreign_origin`` / ``cross_site_request`` / ``preflight_refused``, 405, 413
``body_too_large``, 415 ``unsupported_media_type``, 421
``misdirected_request``, 429 ``too_many_attempts`` (with ``Retry-After``).

Other statuses: 404 ``unknown_endpoint`` (an ``/api`` path that does not
exist), 404 ``not_found`` (a file that is not there), 405
``method_not_allowed``, 500 ``internal_error`` (a bug; the lab keeps running),
503 ``shutting_down`` (everything except the two stop endpoints while the
console or the lab closes).  The lab's refusals keep its code as ``type``:
429 ``rate_limited`` (``details.scope``: ``session``, ``refusals``, ...; with
``Retry-After`` when the lab says how long), 409 ``device_busy`` (also "is
being stopped": try again shortly), 502 ``outcome_unknown`` (sent, outcome not
known: read the instrument before repeating), 504 ``timeout``.

A page authenticates with the session cookie, which the browser sends by
itself: ``fetch(url, {method: "POST", headers: {"Content-Type":
"application/json"}, body: JSON.stringify({...})})`` for changes (the browser
adds ``Origin``, which a cookie on a change needs), ``fetch(url)`` and
``new EventSource(url)`` for reading (the browser adds
``Sec-Fetch-Site: same-origin``, which a cookie on a read needs if there is
no ``Origin``).  No custom header and no ``credentials`` option are needed.  A
program sends ``Authorization: Bearer <operator token>`` and may name the
person it acts for with ``X-Labmux-Operator: <name>`` (default: ``operator``).

Signing in: the operator's terminal shows ``http://HOST:PORT/#token=<token>``.
The page reads the token from ``location.hash``, removes it from the address
bar at once (``history.replaceState``), asks for the operator's name and posts
both to ``POST /api/session``.  A page opened without a token shows a sign-in
form; ``GET /api/session`` answering 401 is how it knows.

Everything in a response or an event that comes from a model, a device, a
driver or a configuration file is untrusted text - names, messages, results,
a protocol's title, a requester's actor and source: insert it as text, never
as markup.

Session
-------

``POST /api/session`` ``{"token": str, "operator": str}``
    Sign in.  ``operator`` is the person's self-declared name (1-64 printable
    characters, none of ``< > & " '``): a label for the record - the token is
    what authenticates.  200 with the body of ``GET /api/session`` and the
    cookie ``labmux_session`` (HttpOnly, SameSite=Strict, Path=/; Secure over
    TLS).  401 ``unauthenticated`` for a wrong token; 400
    ``invalid_parameters`` for a bad name (looked at only after the token);
    after 5 failures in a minute a wrong token gets 429 ``too_many_attempts``
    with ``Retry-After`` - the right token is accepted at any time, so that
    nobody can lock the operator out by guessing.  A session lives in memory:
    it ends with the process, at sign-out, or after 12 hours without a request
    and without an open event stream (a page that is open keeps its session).
``GET /api/session``
    ``{"operator": str, "via": "cookie" | "bearer", "lab": {"name", "description",
    "simulated": bool, "devices": int}, "version": str, "chat": {"available": bool,
    "reason": str, "remedies": [str]}, "console": {"approve_delay_s": 1.5, "max_message_chars": 8000,
    "max_chats": 8, "heartbeat_s", "presence_grace_s", "unattended_turn_s",
    "mcp": bool}}``.  401 when not signed in: that is how a page finds out.
``DELETE /api/session``
    Sign out: ``{"signed_out": true}``, the cookie is cleared, and the event
    streams of that session end (in every tab).

The lab
-------

``GET /api/lab``
    ``Lab.describe()``: ``{"lab", "description", "emergency_stop", "devices": [{"id",
    "name", "state", "capabilities", "commands", "properties", "driver", "maturity",
    "simulated", "stands_in_for"?, "notes"?, "busy_with"?, "error"?, "connection"?}],
    "simulated"?: str}``.
``GET /api/status``
    ``Lab.status()``: ``{"lab", "simulated"?: str, "persistent"?: false,
    "warnings"?: [str], "emergency_stop": {"engaged": bool, "persistent"?,
    "reason"?, "engaged_by"?, "engaged_at"? (epoch s), "warning"?,
    "engaged_before_start"?: true, "held_back"?: {id: connect_effects | null}}, "devices":
    {id: {"state", "busy_with"?, "error"?, "connection"?}}, "active_jobs": [job
    snapshot, ...], "active_job_count": int, "active_jobs_note"?,
    "pending_approvals": [ApprovalRequest.to_dict(), ...], "pending_approval_count":
    int}``.  Show ``warnings`` and ``persistent: false`` to the operator.  Device
    states: ``idle``, ``busy``, ``error``, ``disconnected`` (and whatever else a
    later version adds).  ``connection`` ("not connected: the emergency stop is
    engaged") marks a device the lab did not connect because the emergency stop is
    engaged; resetting the stop connects it.  ``engaged_before_start`` says that
    the stop was engaged when the lab started (this process carried out no stop for
    it), and ``held_back`` what the reset will connect, with what each driver
    declares connecting does (``Lab.held_back_effects``): show it before the reset.
``GET /api/devices/{id}``
    ``Lab.describe_device(id)``: the full interface (commands with parameters,
    units, ranges and risk; properties; identity; driver; maturity) plus ``state``.
    404 ``unknown_device``.
``POST /api/devices/{id}/read`` ``{"names"?: [str]}``
    ``{"device_id", "state", "properties": {name: {"value", "unit"?} | {"error":
    {"code", "message", "retryable"}}}}`` - a property that could not be read
    has an ``error`` instead of a value.  404 ``unknown_device`` /
    ``unknown_property``, 409 ``device_not_connected``, 504 ``timeout`` (no
    answer within 30 s).  Poll no faster than every 2 s, and only for a device
    panel that is open.
``POST /api/devices/{id}/stop`` ``{"reason"?: str}``
    Stops the device at once (``Lab.stop_device``) and returns its summary:
    ``{"device_id", "outcome": "stopped" | "failed" | "not_connected", "error"?,
    "cancelled_jobs": [...], "jobs_still_running"?, "warning"?, "problems"?}``.
    200 also when the device did not confirm: show ``warning`` (it contains
    ``DID NOT CONFIRM A SAFE STATE``) where it cannot be missed.  The body is
    taken as it comes: one of another content type, a larger or malformed one
    does not hold a stop back (it is a stop without a reason), nor does one
    that fails to arrive within a second.
``POST /api/estop`` ``{"reason"?: str}``
    Engages the emergency stop (``Lab.emergency_stop``); no confirmation step.
    ``{"emergency_stop": {...}, "devices": {id: {"outcome", "error"?}},
    "cancelled_jobs": [...], "jobs_still_running"?, "warning"?, "message"?,
    "problems"?}``.  May take up to about three times the lab's stop timeout;
    the stop is carried out even if the request is abandoned.  The body is taken
    as it comes.
``POST /api/estop/reset`` ``{"note": str, "acknowledged": true}``
    Resets the emergency stop in the name of the signed-in operator.  ``note``
    (1-500 characters: what was wrong and why it is safe to continue) and
    ``acknowledged`` (exactly ``true``) are required.  ``{"reset": bool,
    "emergency_stop": {...}, "devices": {id: error | null}}``; ``reset`` is false
    if it was not engaged.  ``devices`` lists the devices the lab had not
    connected while the stop was engaged and connected now: ``null`` for each
    that connected, the error of each that could not be connected (it is left in
    ``error``; an operator fixes it, then restarts labmux, which connects it - the
    console has no reconnect of a single device).  If
    the lab cannot release or record the reset, the error's message begins
    "the emergency stop is STILL ENGAGED" (503 ``audit_unavailable``, or the
    lab's code) and ``details.emergency_stop`` is the latch as it is.

Jobs and the audit log
----------------------

``GET /api/jobs?limit=50``
    ``{"jobs": [...]}``: active jobs first (newest first), then finished ones
    (most recently finished first).  Each is ``Job.snapshot()`` (``job_id``,
    ``kind``, ``status``, ``finished``, ``device_id``?, ``command``?, ``params``?,
    ``risk``, ``progress``?, ``message``?, ``result``?, ``error``?, ``approval_id``?,
    ``steps``?, ``cancellable``?, ``elapsed_s``) plus ``actor``, ``source``,
    ``created_at``, ``started_at``, ``finished_at``.  ``limit``: 1 to 500.
``GET /api/jobs/{id}``
    One job, same shape.  404 ``unknown_job``.
``POST /api/jobs/{id}/cancel``
    ``Lab.cancel`` as the operator (who may cancel anyone's job).  Returns the
    job; if it has not ended yet a ``next`` field says so.  409
    ``not_cancellable`` for a running command that cannot be interrupted.
``GET /api/audit?limit=100``
    ``{"records": [...]}``: the newest audit records, newest last (``seq``, ``ts``,
    ``event``, and the event's own fields).  ``limit``: 1 to 500.

Approvals
---------

``GET /api/approvals``
    ``{"approvals": [...]}``: the pending requests.  Each is
    ``ApprovalRequest.to_dict()`` (``approval_id``, ``kind``, ``title`` - for a
    protocol the requester's own words -, ``actor``, ``source``, ``job_id``,
    ``max_risk``, ``digest``, ``operator_only``, ``created_at``, ``expires_at``,
    ``reasons``, ``items``: [{``device_id``, ``device_name``, ``command``, ``params``,
    ``units``, ``ranges``, ``risk``, ``reasons``, ``checks``, ``simulated``,
    ``maturity``, ``summary``, ``call`` (the command on one printable line: the
    form to show), ``step``?, ``earliest_start_s``? / ``latest_start_s``? (when
    a step behind waits can start), ``instrument_notes``? (lines from the
    instrument)}], ``plan``, and for a protocol ``min_duration_s`` /
    ``max_duration_s``) plus ``seconds_left``,
    ``required_checks`` (every operator check of every item, in order, without
    repeats) and ``approve_in_s`` (how long this session must still wait before
    it may approve; 0 unless the risk is high).
``POST /api/approvals/{id}`` ``{"approved": bool, "comment"?: str, "confirmed_checks"?: [str], "digest"?: str}``
    The operator's decision.  ``approved`` must be a JSON boolean (400
    ``invalid_decision`` otherwise, as for a ``comment`` that is not text of at
    most 500 characters, or ``confirmed_checks`` that is not a list of text).
    To approve, ``confirmed_checks`` must be exactly the ``required_checks``,
    verbatim (any order): 409 ``checks_not_confirmed`` with ``details``
    {``required_checks``, ``missing``} otherwise.  A request whose ``max_risk``
    is ``high`` cannot be approved earlier than 1.5 s after this session was
    first sent it (by ``GET /api/approvals``, ``GET /api/status`` or its event
    stream): 409 ``not_shown``, or 409 ``too_early`` with ``details``
    {``approve_in_s``}.  ``digest``, if given, must be the request's (409
    ``digest_mismatch``): send the one the card shows.  A denial needs none of
    this.  Every refusal leaves the request open and records nothing.
    200 ``{"approval_id", "outcome": "approved" | "denied", "approver",
    "channel": "console", "job_id"}`` once the lab has taken the decision; 202
    ``{"approval_id", "outcome": null, "job_id", "message"}`` if the lab has not
    confirmed it within 2 s (look at the job); 409 ``superseded`` (``details``:
    {``outcome``, ``job_id``}) if the request ended otherwise in the same moment
    (somebody else answered, it expired); 409 ``already_answering`` while
    another answer to it is being handed over; 409 ``approval_already_decided``
    (``details.first``: {``approved``, ``approver``?, ``channel``?}) if it was
    decided already - the first decision stands, and the message says by whom
    ("approval apr-... was already approved by ana (console)"); 404
    ``unknown_approval`` for an id that is not pending and not known
    (unknown, expired, withdrawn).  There is no approve-all.

Events
------

``GET /api/events`` - ``text/event-stream``
    The lab's events, live.  Each message has ``id: <seq>``, ``event: <type>``
    and ``data: {"type", "seq", "ts", "data": {...}}`` (``Event.to_dict()``).
    First comes ``hello`` with ``data.status`` = ``Lab.status()`` and
    ``data.operator``, so a page can render without a race; a comment line
    (``: keep-alive``) follows every 15 s of silence.  If this stream fell behind
    and events were dropped, ``resync`` (``data.dropped``, ``data.status``) tells
    the page to refetch what it shows.  Types (``data.data`` holds): ``lab.started``
    {lab, failed: [device id]}, ``device.state`` {device_id, state},
    ``job.created`` / ``job.updated`` (a job snapshot, as in ``GET /api/jobs``
    without ``actor`` and the times), ``job.progress`` {job_id, progress,
    message}, ``approval.requested`` (``ApprovalRequest.to_dict()``; fetch
    ``GET /api/approvals`` for ``seconds_left`` and ``required_checks``),
    ``approval.resolved`` {approval_id, job_id, outcome: approved | denied |
    expired | cancelled | unavailable | altered, approver, channel},
    ``estop.engaged`` (the latch: engaged, reason, engaged_by, engaged_at),
    ``estop.reset`` {operator}, ``lab.stopped`` {lab, abandoned_jobs?} (the lab
    was closed: its jobs were cancelled and no device was stopped by that; the
    stream ends after it), ``chat.created`` / ``chat.updated`` /
    ``chat.closed`` (a chat summary), ``chat.notice`` {chat_id, level, text} -
    every ``error`` notice of any chat (the lab saying that an instrument may
    not be in its safe state) and whatever a chat had to say when it was
    closed: show it whether or not that chat is open.  Treat unknown types as
    "something changed".
    While at least one such stream is open the console counts as *attached*
    (requests that need an operator wait for it); see
    :mod:`labmux.web.presence`.  The stream ends when the console shuts down
    or its session ends (reconnecting then answers 401); while it is open, its
    session does not idle out.

Chats
-----

Without a model (``backend_factory=None``) every chat request is answered 409
``chat_unavailable`` with the reason as ``hint``.

``POST /api/chats`` ``{}``
    201 with the chat's summary: ``{"chat_id", "title", "created_by",
    "created_at", "model", "busy", "first_index", "next_index"}``.  429
    ``chat_limit`` beyond 8 chats; 409 ``chat_unavailable`` if the model cannot
    be started (the message says why, the hint what to do).  The chat's model
    acts as ``model:<model name>`` with source ``web-chat``; what it asks for
    that needs a person's decision appears in ``GET /api/approvals`` like any
    other request - the transcript only says that the tool call is waiting.
``GET /api/chats``
    ``{"chats": [summary, ...]}``, oldest first.
``DELETE /api/chats/{id}``
    Closes the chat and its agent: ``{"closed": true}``.
``POST /api/chats/{id}/messages`` ``{"text": str}``
    202 ``{"chat_id", "index"}`` (the index of the message in the transcript);
    the turn runs on the server.  409 ``chat_busy`` while a turn is running, 429
    ``chat_limit`` when two turns are running already, 409 ``nobody_watching``
    when no event stream has been open for ``unattended_turn_s``, 400 for an
    empty text or one longer than 8000 characters.
``POST /api/chats/{id}/stop``
    Interrupts the turn: ``{"stopped": bool}`` (false: none was running).  Jobs
    keep running, and requests of the chat that wait for a decision stay in
    the approvals panel.  404 ``unknown_chat`` for every chat endpoint and an
    id that does not exist.
``GET /api/chats/{id}/events?after=<n>`` - ``text/event-stream``
    The transcript from index ``n`` on (default 0: all of it), then live.  The
    header ``Last-Event-ID`` (which a browser's ``EventSource`` sends when it
    reconnects) takes precedence: the stream then continues after that index.
    First ``hello`` {"chat": summary}; if entries before ``n`` or from ``n`` on
    were dropped (a transcript keeps 5000), ``truncated`` {"first_index",
    "dropped"}; then one message per entry with ``id: <index>``, ``event:
    <entry type>``, ``data: <entry>``.  Entries: ``user_message`` {text,
    operator, ts}, then the agent's events - ``text_delta`` {text},
    ``thinking_delta`` {text}, ``reply_discarded`` {reason}, ``tool_started``
    {call_id, name, arguments}, ``tool_finished`` {call_id, name, is_error,
    data}, ``notice`` {level: info | warning | error, text} - and, last of every
    turn, ``turn_finished`` {stop: end | max_tokens | refusal | context_full |
    error | limit | interrupted, usage, model}.  Every entry carries its
    ``index``.  Show a ``notice`` of level ``error`` where it cannot be missed,
    wherever it appears (it may concern an earlier, interrupted turn).  A
    ``tool_finished`` whose ``data.error.code`` is one the agent writes itself
    - ``skipped``, ``limit_reached``, ``interrupted``, ``not_run``,
    ``duplicate_call_id``, ``internal_error`` - was not carried out (or not to
    the end) because of the conversation, not because of an instrument: show
    it as "not run".  ``data`` is the lab's answer, an open dictionary: show
    keys you do not know rather than dropping them.  Anything nested deeper
    than 48 levels - in any response or event - arrives as the text
    ``(nested too deeply to be shown)``.  ``closed`` {"chat_id"}
    ends the stream when the chat is closed.

Saved automations
-----------------

A protocol's steps kept under a name in ``automations/<name>.yaml`` next to
``lab.yaml`` (:mod:`labmux.automations`).  Nothing runs from them: "Run
again" and "Modify" post a chat message that contains the ``handback`` text,
and the model submits the steps with ``run_protocol`` - every check and
approval applies.  Without a configuration file (a lab built in Python) every
route answers 404 ``automations_unavailable``; ``GET /api/session`` has
``"automations": bool``.

``GET /api/automations``
    ``{"automations": [{"name", "description", "saved_at", "saved_by",
    "step_count", "devices": [str], "error"?}, ...]}`` by name; ``error`` marks
    a file that cannot be used (its message says why).
``GET /api/automations/{name}``
    ``{"name", "description", "saved_at", "saved_by", "source_job", "steps":
    [...], "handback": str}``.  404 ``unknown_automation``; 500
    ``configuration_error`` for a file that cannot be understood.
``POST /api/automations`` ``{"name", "job_id", "description"?, "replace"?}``
    Saves the steps of protocol job ``job_id`` exactly as ``run_protocol``
    took them.  201 ``{"name", "step_count", "source_job"}``.  400
    ``invalid_parameters`` for a bad name (``^[a-z0-9][a-z0-9_-]{0,62}$``) or a
    job that is not a protocol; 404 ``unknown_job``; 409 ``automation_exists``
    when the name is taken and ``replace`` is not ``true``.
``DELETE /api/automations/{name}``
    ``{"deleted": true, "name"}``.  404 ``unknown_automation``.

Everything else
---------------

``GET /`` and ``GET /index.html`` serve the page; any other path serves the
file of that name under ``labmux/web/static/`` (``/app.js``, ``/app.css``,
sub-directories allowed; names of letters, digits, ``.``, ``_`` and ``-``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    MutableMapping,
    Sequence,
)
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from labmux import __version__
from labmux.agent import AgentLimits, ModelBackend
from labmux.automations import AutomationStore, handback_text
from labmux.context import CallContext
from labmux.errors import (
    ApprovalAlreadyDecidedError,
    CommandTimeoutError,
    ConfigurationError,
    InvalidParametersError,
    LabmuxError,
)
from labmux.events import Event
from labmux.jobs import Job
from labmux.lab import Lab
from labmux.safety.approval import ApprovalRequest, one_line, plain
from labmux.schema import json_safe
from labmux.tools import Toolset
from labmux.web.chats import MAX_CHATS, MAX_MESSAGE_CHARS, ChatManager
from labmux.web.presence import CHANNEL, Presence
from labmux.web.security import (
    IDENTITY_KEY,
    MAX_BODY_BYTES,
    Authenticator,
    GateMiddleware,
    GatePolicy,
    Identity,
    Refusal,
    Session,
    SessionStore,
    SignInLimiter,
    clear_cookie_header,
    session_cookie_header,
    validate_token,
)

try:
    from starlette.applications import Starlette
    from starlette.exceptions import HTTPException
    from starlette.middleware import Middleware
    from starlette.requests import ClientDisconnect, Request
    from starlette.responses import Response
    from starlette.routing import Route
except ImportError as _exc:  # the web framework is optional: create_app() says how to get it
    _STARLETTE_MISSING: ImportError | None = _exc
else:
    _STARLETTE_MISSING = None

if TYPE_CHECKING:
    from starlette.types import ASGIApp

__all__ = ["APPROVE_DELAY_S", "Console", "create_app"]

log = logging.getLogger(__name__)

#: A high-risk request cannot be approved sooner than this after a session was first sent it.
APPROVE_DELAY_S = 1.5
#: Longest wait for the lab to take a decision that was just handed to it.
_SETTLE_S = 2.0
#: Longest wait for a device to answer when its properties are read for the page.
_READ_TIMEOUT_S = 30.0
_MAX_NOTE_CHARS = 500
_MAX_COMMENT_CHARS = 500
_MAX_LIST_LIMIT = 500
#: Deepest nesting of what is sent to a page; see :func:`_bounded`.
_MAX_DEPTH = 48
_TOO_DEEP = "(nested too deeply to be shown)"
#: Longest wait for the body of a stop request; the stop is carried out without it after that.
_STOP_BODY_S = 1.0
_STATIC_DIR = Path(__file__).parent / "static"
_STATIC_SEGMENT = re.compile(r"[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*")
_STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
    ".woff2": "font/woff2",
}
#: HTTP status for the lab's error codes; anything not listed is a 400.
_STATUS = {
    "unknown_device": 404,
    "unknown_command": 404,
    "unknown_property": 404,
    "unknown_job": 404,
    "unknown_chat": 404,
    "unknown_automation": 404,
    "automation_exists": 409,
    "not_cancellable": 409,
    "device_busy": 409,
    "device_not_connected": 409,
    "emergency_stop_active": 409,
    "interlock": 409,
    "not_supported": 409,
    "chat_unavailable": 409,
    "chat_busy": 409,
    "agent_busy": 409,
    "conversation_closed": 409,
    "nobody_watching": 409,
    "approval_already_decided": 409,
    "safety_violation": 403,
    "rate_limited": 429,
    "chat_limit": 429,
    "communication_error": 502,
    "outcome_unknown": 502,
    "device_error": 502,
    "driver_error": 502,
    "timeout": 504,
    "audit_unavailable": 503,
    "shutting_down": 503,
    "configuration_error": 500,
    "internal_error": 500,
}

_T = TypeVar("_T")
_Scope = MutableMapping[str, Any]
_Message = MutableMapping[str, Any]
_Receive = Callable[[], Awaitable[_Message]]
_Send = Callable[[_Message], Awaitable[None]]


class _Stop:
    """Marks that a stream must end (the client left, the console is shutting down)."""


_STOP = _Stop()


# -- small helpers ----------------------------------------------------------------------------------


def _bounded(value: Any, depth: int = 0) -> Any:
    """``value`` with nothing nested deeper than :data:`_MAX_DEPTH` and no float JSON cannot say.

    What goes out is partly written by models and instruments (tool arguments,
    results).  Data nested a thousand levels deep would make the encoder give
    up - and one such tool call would end every event stream that carries it,
    again at each reconnection.  Beyond the limit a sentence stands in for the
    value, so that the page shows that something is there which it cannot show.
    """
    if isinstance(value, (dict, list, tuple)):
        if depth >= _MAX_DEPTH:
            return _TOO_DEEP
        if isinstance(value, dict):
            return {str(key): _bounded(item, depth + 1) for key, item in value.items()}
        return [_bounded(item, depth + 1) for item in value]
    return json_safe(value)


def _dumps(data: Any) -> str:
    """JSON on one line, ASCII only - so that it can be an SSE ``data:`` line whatever it holds."""
    return json.dumps(_bounded(data), separators=(",", ":"), default=repr)


def _json(data: Any, status: int = 200, headers: Mapping[str, str] | None = None) -> Response:
    return Response(_dumps(data), status_code=status, media_type="application/json", headers=headers)


class _ApiError(Exception):
    """A request the API refuses; becomes the JSON error body."""

    def __init__(
        self,
        status: int,
        kind: str,
        message: str,
        hint: str,
        *,
        details: dict[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.kind = kind
        self.message = message
        self.hint = hint
        self.details = details
        self.headers = headers

    def response(self) -> Response:
        error: dict[str, Any] = {"type": self.kind, "message": self.message, "hint": self.hint}
        if self.details:
            error["details"] = self.details
        return _json({"error": error}, self.status, self.headers)


def _refused(refusal: Refusal) -> Response:
    return _json(refusal.body(), refusal.status, dict(refusal.headers))


def _lab_error(exc: LabmuxError) -> Response:
    error: dict[str, Any] = {"type": exc.code, "message": exc.message, "hint": exc.hint or ""}
    if exc.details:
        error["details"] = exc.details
    headers: dict[str, str] = {}
    wait = exc.details.get("retry_after_s") if isinstance(exc.details, Mapping) else None
    if exc.code == "rate_limited" and isinstance(wait, (int, float)) and not isinstance(wait, bool):
        headers["Retry-After"] = str(max(1, math.ceil(wait)))
    return _json({"error": error}, _STATUS.get(exc.code, 400), headers or None)


_INTERNAL = _ApiError(
    500,
    "internal_error",
    "the console failed while handling this request",
    "This is a bug in labmux; the server's log has the details. The lab itself keeps running: "
    "check its state before repeating the request.",
)


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """``object_pairs_hook`` that refuses a field given twice: which "approved" was meant?"""
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"the field {key!r} is given more than once")
        out[key] = value
    return out


async def _read_object(request: Request, allowed: Collection[str] | None) -> dict[str, Any]:
    """The request body as a JSON object with nothing but the ``allowed`` fields (``None``: any)."""
    size = 0
    chunks: list[bytes] = []
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise _ApiError(
                413,
                "body_too_large",
                f"the request body is larger than {MAX_BODY_BYTES} bytes",
                "No request to the console needs that much; check how the body was built.",
            )
        chunks.append(chunk)
    raw = b"".join(chunks)
    if not raw.strip():
        return {}
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        reason = (
            str(exc) if isinstance(exc, ValueError) and "more than once" in str(exc) else "it does not parse"
        )
        raise _ApiError(
            400,
            "malformed_json",
            f"the request body is not valid JSON: {plain(reason, 120)}",
            "Send one JSON object, encoded as UTF-8, with every field given once.",
        ) from None
    if not isinstance(value, dict):
        raise _ApiError(
            400,
            "not_an_object",
            "the request body must be a JSON object",
            "Send {...} - an object with the fields this endpoint takes, or {} if there are none.",
        )
    if allowed is not None:
        unknown = sorted(str(name) for name in value if name not in allowed)
        if unknown:
            raise _ApiError(
                400,
                "unknown_field",
                f"this endpoint does not take the field(s): {plain(', '.join(unknown), 200)}",
                f"Fields it takes: {', '.join(sorted(allowed)) or '(none)'}.",
            )
    return value


def _limit(request: Request, default: int) -> int:
    raw = request.query_params.get("limit")
    if raw is None:
        return default
    if not raw.isascii() or not raw.isdigit() or not 1 <= int(raw) <= _MAX_LIST_LIMIT:
        raise _ApiError(
            400,
            "invalid_parameters",
            "limit must be a whole number between 1 and 500",
            f"For example ?limit={default}.",
        )
    return int(raw)


def _job(job: Job) -> dict[str, Any]:
    """A job as the page shows it: its snapshot plus who asked and when."""
    return {
        **job.snapshot(),
        "actor": job.actor,
        "source": job.source,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
    }


def _required_checks(request: ApprovalRequest) -> list[str]:
    """Every operator check of every item, in order, each once."""
    checks: list[str] = []
    for item in request.items:
        for check in item.checks:
            if check not in checks:
                checks.append(check)
    return checks


def _sse(event: str, data: Any, event_id: int | None = None) -> bytes:
    """One server-sent event."""
    lines = [f"id: {event_id}"] if event_id is not None else []
    lines.append("event: " + re.sub(r"[^A-Za-z0-9._-]", "_", event))
    lines.append("data: " + _dumps(data))
    return ("\n".join(lines) + "\n\n").encode("ascii")


_KEEP_ALIVE = b": keep-alive\n\n"


def _stream_head() -> Response:
    """The answer to HEAD on an event stream: its headers, no stream."""
    return Response(status_code=200, media_type="text/event-stream")


async def _race(waiting: Awaitable[_T], stop: asyncio.Future[Any]) -> _T | _Stop:
    """Wait for ``waiting`` unless ``stop`` completes first (then ``waiting`` is cancelled)."""
    task = asyncio.ensure_future(waiting)
    try:
        await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        task.cancel()
        raise
    if task.done():
        return task.result()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    return _STOP


async def _set_within(event: asyncio.Event, timeout_s: float) -> bool | None:
    """``True`` when ``event`` is set, ``None`` if ``timeout_s`` passes first."""
    try:
        async with asyncio.timeout(timeout_s):
            await event.wait()
    except TimeoutError:
        return None
    return True


class _EventStream:
    """A ``text/event-stream`` response that ends when the client leaves or the console says so.

    ``produce`` is given an event that is set in either case and returns the
    chunks to send.  Not Starlette's ``StreamingResponse``: that one notices a
    client that left only when it next writes, and for the console "is
    somebody still watching?" is a question with consequences.
    """

    def __init__(
        self,
        produce: Callable[[asyncio.Event], AsyncIterator[bytes]],
        streams: dict[asyncio.Event, Session],
        session: Session,
    ) -> None:
        self._produce = produce
        self._streams = streams
        self._session = session

    async def __call__(self, scope: _Scope, receive: _Receive, send: _Send) -> None:
        ended = asyncio.Event()

        async def watch() -> None:
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    ended.set()
                    return

        self._streams[ended] = self._session
        watcher = asyncio.ensure_future(watch())
        try:
            headers = [
                (b"content-type", b"text/event-stream; charset=utf-8"),
                (b"x-accel-buffering", b"no"),
            ]
            await send({"type": "http.response.start", "status": 200, "headers": headers})
            async with contextlib.aclosing(self._produce(ended)) as chunks:  # type: ignore[type-var]
                async for chunk in chunks:
                    await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        except OSError:
            pass  # the client went away in the middle of a write
        finally:
            self._streams.pop(ended, None)
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher


# -- the console ------------------------------------------------------------------------------------


class Console:
    """Everything one console holds: sessions, presence, chats, and the handlers of the API.

    Made by :func:`create_app` and reachable as ``app.state.console``.  What
    a caller needs of it: :meth:`begin_shutdown` and :meth:`aclose` (the
    application's lifespan calls the latter; a caller that drives the
    application without a lifespan calls it itself), :meth:`retarget`, and
    for tests the parts (:attr:`presence`, :attr:`chats`, :attr:`sessions`).
    """

    def __init__(
        self,
        lab: Lab,
        toolset: Toolset,
        *,
        operator_token: str,
        policy: GatePolicy,
        backend_factory: Callable[[], ModelBackend] | None,
        chat_unavailable_reason: str,
        chat_unavailable_remedies: Sequence[str],
        agent_limits: AgentLimits | None,
        extra_instructions: str,
        presence_grace_s: float,
        unattended_turn_s: float,
        heartbeat_s: float,
        has_mcp: bool,
        clock: Callable[[], float],
        sleep: Callable[[float], Awaitable[None]],
    ) -> None:
        self.lab = lab
        self.toolset = toolset
        self.policy = policy
        self.heartbeat_s = heartbeat_s
        self.has_mcp = has_mcp
        #: Where saved automations are kept; ``None``: none can be saved (a lab built in Python).
        self.automations: AutomationStore | None = None
        self._clock = clock
        self.sessions = SessionStore(clock=clock)
        self.authenticator = Authenticator(
            operator_token,
            sessions=self.sessions,
            limiter=SignInLimiter(clock=clock),
            on_failure=self._signin_failed,
        )
        self.presence = Presence(
            lab.approvals,
            grace_s=presence_grace_s,
            unattended_s=unattended_turn_s,
            on_unattended=self._nobody_watching,
            on_change=self._attachment_changed,
            clock=clock,
            sleep=sleep,
        )
        #: What the operator can do about a chat that is not available (matching its reason).
        self.chat_unavailable_remedies = [str(r) for r in chat_unavailable_remedies if str(r).strip()]
        self.chats = ChatManager(
            toolset,
            backend_factory,
            unavailable_reason=chat_unavailable_reason,
            limits=agent_limits,
            extra_instructions=extra_instructions,
            may_start_turn=self._may_start_turn,
        )
        #: One event per open stream, with the session it was opened in; setting it ends the stream.
        self._streams: dict[asyncio.Event, Session] = {}
        self._closing = False
        self._closed = False
        #: Approval id -> where the handler that answered it waits to see what became of it.
        self._resolutions: dict[str, asyncio.Future[dict[str, Any]]] = {}
        #: The gate in front of this console, once the application has built it.
        self._gate: GateMiddleware | None = None
        self._remove_listener: Callable[[], None] | None = lab.events.add_listener(self._on_lab_event)

    # -- life cycle ---------------------------------------------------------------------------------

    def retarget(self, allowed_hosts: Iterable[str]) -> None:
        """Replace the accepted ``Host`` values - for a server that had to bind another port."""
        self.policy = GatePolicy.create(
            allowed_hosts,
            secure=self.policy.secure,
            max_body_bytes=self.policy.max_body_bytes,
            public_url=self.policy.public_origin,
        )
        if self._gate is not None:
            self._gate.policy = self.policy

    def begin_shutdown(self) -> None:
        """End every event stream and take no new work.  Synchronous: a server calls it before it stops."""
        self._closing = True
        for ended in list(self._streams):
            ended.set()

    async def aclose(self) -> None:
        """Shut the console down: stop turns, close agents and backends, detach the channel, end streams.

        Leaves no task behind.  Safe to call twice.  The lab is the caller's and is not closed.
        """
        if self._closed:
            return
        self._closed = True
        self.begin_shutdown()
        await self.chats.close()
        await self.presence.close()
        if self._remove_listener is not None:
            self._remove_listener()
            self._remove_listener = None
        for waiting in self._resolutions.values():
            waiting.cancel()
        self._resolutions.clear()
        self.sessions.clear()

    # -- wiring -------------------------------------------------------------------------------------

    def _signin_failed(self, via: str) -> None:
        # What was attempted is not recorded: a mistyped token is nearly the token.
        self.lab.record("console.signin_failed", via=via, source="console")

    def _attachment_changed(self, attached: bool) -> None:
        self.lab.record("console.attached" if attached else "console.detached", source="console")

    def _nobody_watching(self, idle_s: float) -> None:
        interrupted = self.chats.interrupt_all(
            f"The turn was interrupted because nobody has had the console open for {idle_s:.0f} s: "
            "a model is not left to act unwatched."
        )
        if interrupted:
            self.lab.record(
                "console.unattended", source="console", idle_s=round(idle_s, 1), turns=interrupted
            )

    def _may_start_turn(self) -> str | None:
        if self.presence.unattended:
            return f"nobody has had the console open for {self.presence.idle_s:.0f} s"
        self.presence.arm()
        return None

    def _on_lab_event(self, event: Event) -> None:
        if event.type == "approval.resolved":
            waiting = self._resolutions.pop(str(event.data.get("approval_id")), None)
            if waiting is not None and not waiting.done():
                waiting.set_result(dict(event.data))
        self.chats.on_event(event)

    def _ctx(self, identity: Identity) -> CallContext:
        """How the lab is told that the signed-in operator is asking."""
        return CallContext(actor=identity.operator, source="console", operator=True)

    def _shown(self, session: Session, requests: Iterable[ApprovalRequest | str]) -> None:
        """Note that ``session`` has now been sent these requests (the first time counts)."""
        now = self._clock()
        pending = {request.id for request in self.lab.approvals.pending()}
        for approval_id in [known for known in session.shown if known not in pending]:
            del session.shown[approval_id]
        for request in requests:
            approval_id = request if isinstance(request, str) else request.id
            if approval_id in pending:
                session.shown.setdefault(approval_id, now)

    def _approve_in(self, session: Session, request: ApprovalRequest) -> float:
        """Seconds until ``session`` may approve ``request`` (only high risk has to wait)."""
        if request.max_risk != "high":
            return 0.0
        since = session.shown.get(request.id)
        if since is None:
            return APPROVE_DELAY_S
        return max(0.0, APPROVE_DELAY_S - (self._clock() - since))

    def _approval(self, session: Session, request: ApprovalRequest) -> dict[str, Any]:
        return {
            **request.to_dict(),
            "seconds_left": max(0.0, round(request.expires_at - time.time(), 1)),
            "required_checks": _required_checks(request),
            "approve_in_s": round(self._approve_in(session, request), 2),
        }

    def _session_info(self, operator: str, via: str) -> dict[str, Any]:
        lab = self.lab
        return {
            "operator": operator,
            "via": via,
            "lab": {
                "name": lab.name,
                "description": lab.description,
                "simulated": lab.simulated,
                "devices": len(lab.devices),
            },
            "version": __version__,
            "automations": self.automations is not None,
            "chat": {
                "available": self.chats.available,
                "reason": "" if self.chats.available else self.chats.unavailable_reason,
                "remedies": [] if self.chats.available else list(self.chat_unavailable_remedies),
            },
            "console": {
                "approve_delay_s": APPROVE_DELAY_S,
                "max_message_chars": MAX_MESSAGE_CHARS,
                "max_chats": MAX_CHATS,
                "heartbeat_s": self.heartbeat_s,
                "presence_grace_s": self.presence.grace_s,
                "unattended_turn_s": self.presence.unattended_s,
                "mcp": self.has_mcp,
            },
        }

    # -- routes -------------------------------------------------------------------------------------

    def routes(self) -> list[Route]:
        get, post, delete = ["GET"], ["POST"], ["DELETE"]
        return [
            Route("/api/session", self._public(self.sign_in), methods=post),
            Route("/api/session", self._operator(self.session), methods=get),
            Route("/api/session", self._operator(self.sign_out), methods=delete),
            Route("/api/lab", self._operator(self.describe_lab), methods=get),
            Route("/api/status", self._operator(self.status), methods=get),
            Route("/api/devices/{device_id}", self._operator(self.describe_device), methods=get),
            Route("/api/devices/{device_id}/read", self._operator(self.read_device), methods=post),
            Route(
                "/api/devices/{device_id}/stop", self._operator(self.stop_device, always=True), methods=post
            ),
            Route("/api/estop", self._operator(self.emergency_stop, always=True), methods=post),
            Route("/api/estop/reset", self._operator(self.reset_emergency_stop), methods=post),
            Route("/api/jobs", self._operator(self.jobs), methods=get),
            Route("/api/jobs/{job_id}", self._operator(self.job), methods=get),
            Route("/api/jobs/{job_id}/cancel", self._operator(self.cancel_job), methods=post),
            Route("/api/approvals", self._operator(self.approvals), methods=get),
            Route("/api/approvals/{approval_id}", self._operator(self.answer_approval), methods=post),
            Route("/api/audit", self._operator(self.audit), methods=get),
            Route("/api/events", self._operator(self.events), methods=get),
            Route("/api/chats", self._operator(self.create_chat), methods=post),
            Route("/api/chats", self._operator(self.list_chats), methods=get),
            Route("/api/chats/{chat_id}", self._operator(self.delete_chat), methods=delete),
            Route("/api/chats/{chat_id}/messages", self._operator(self.post_message), methods=post),
            Route("/api/chats/{chat_id}/stop", self._operator(self.stop_chat), methods=post),
            Route("/api/chats/{chat_id}/events", self._operator(self.chat_events), methods=get),
            Route("/api/automations", self._operator(self.list_automations), methods=get),
            Route("/api/automations", self._operator(self.save_automation), methods=post),
            Route("/api/automations/{name}", self._operator(self.get_automation), methods=get),
            Route("/api/automations/{name}", self._operator(self.delete_automation), methods=delete),
            Route("/api", self._operator(self.no_such_endpoint), methods=["GET", "POST", "DELETE"]),
            Route(
                "/api/{rest:path}", self._operator(self.no_such_endpoint), methods=["GET", "POST", "DELETE"]
            ),
            Route("/", self._public(self.static), methods=get),
            Route("/{path:path}", self._public(self.static), methods=get),
        ]

    def _operator(
        self, handler: Callable[[Request, Identity], Awaitable[Any]], *, always: bool = False
    ) -> Callable[[Request], Awaitable[Any]]:
        """Wrap a handler that needs the authenticated operator.

        ``always``: the handler is a stop and runs even while the console is shutting down.
        """

        async def endpoint(request: Request) -> Any:
            identity = request.scope.get(IDENTITY_KEY)
            if not isinstance(identity, Identity):
                # The gate lets nothing under /api through without one; if routing and gate
                # ever disagree, this is where it fails closed.
                return _ApiError(
                    401,
                    "unauthenticated",
                    "this request is not signed in",
                    "Sign in on the console's page, or send 'Authorization: Bearer <operator token>'.",
                ).response()
            return await self._guarded(lambda: handler(request, identity), always)

        return endpoint

    def _public(self, handler: Callable[[Request], Awaitable[Any]]) -> Callable[[Request], Awaitable[Any]]:
        async def endpoint(request: Request) -> Any:
            return await self._guarded(lambda: handler(request), False)

        return endpoint

    async def _guarded(self, handle: Callable[[], Awaitable[Any]], always: bool) -> Any:
        """Run a handler; whatever goes wrong becomes a JSON error, never a traceback."""
        try:
            if self._closing and not always:
                raise _ApiError(
                    503,
                    "shutting_down",
                    "the console is shutting down",
                    "Start labmux again and sign in with the new link.",
                )
            return await handle()
        except _ApiError as exc:
            return exc.response()
        except LabmuxError as exc:
            return _lab_error(exc)
        except ClientDisconnect:
            return Response(status_code=400)  # nobody is there to read it
        except Exception:
            log.exception("a console request failed unexpectedly")
            return _INTERNAL.response()

    # -- session ------------------------------------------------------------------------------------

    async def sign_in(self, request: Request) -> Response:
        body = await _read_object(request, {"token", "operator"})
        outcome = self.authenticator.sign_in(body.get("token"), body.get("operator"))
        if isinstance(outcome, Refusal):
            return _refused(outcome)
        self.lab.record("console.signin", operator=outcome.operator, source="console")
        cookie = session_cookie_header(outcome.id, secure=self.policy.cookies_secure)
        return _json(self._session_info(outcome.operator, "cookie"), headers={"Set-Cookie": cookie})

    async def session(self, request: Request, identity: Identity) -> Response:
        return _json(self._session_info(identity.operator, identity.via))

    async def sign_out(self, request: Request, identity: Identity) -> Response:
        await _read_object(request, ())
        if identity.via == "cookie":
            self.sessions.end(identity.session.id)
            # Whoever signed out is not watching any more, in whatever tab the stream is open.
            for ended, session in list(self._streams.items()):
                if session is identity.session:
                    ended.set()
        self.lab.record("console.signout", operator=identity.operator, source="console")
        cookie = clear_cookie_header(secure=self.policy.cookies_secure)
        return _json({"signed_out": True}, headers={"Set-Cookie": cookie})

    # -- looking ------------------------------------------------------------------------------------

    async def describe_lab(self, request: Request, identity: Identity) -> Response:
        return _json(self.lab.describe())

    async def status(self, request: Request, identity: Identity) -> Response:
        self._shown(identity.session, self.lab.approvals.pending())
        return _json(self.lab.status())

    async def describe_device(self, request: Request, identity: Identity) -> Response:
        return _json(self.lab.describe_device(request.path_params["device_id"]))

    async def read_device(self, request: Request, identity: Identity) -> Response:
        body = await _read_object(request, {"names"})
        names = body.get("names")
        if names is not None and (
            not isinstance(names, list)
            or len(names) > 200
            or not all(isinstance(name, str) for name in names)
        ):
            raise InvalidParametersError(
                "names must be a list of property names",
                hint='Send {"names": ["temperature_c"]}, or {} to read every property.',
            )
        device = self.lab.device(request.path_params["device_id"])
        try:
            async with asyncio.timeout(_READ_TIMEOUT_S):
                values = await self.lab.read(device.id, names)
        except TimeoutError:
            raise CommandTimeoutError(
                f"{device.id} did not answer within {_READ_TIMEOUT_S:g} s",
                hint="The device may be busy or disconnected; look at its state before trying again.",
            ) from None
        return _json({"device_id": device.id, "state": device.state.value, "properties": values})

    async def jobs(self, request: Request, identity: Identity) -> Response:
        limit = _limit(request, 50)
        known = self.lab.jobs.recent(_MAX_LIST_LIMIT * 4)
        active = sorted((job for job in known if not job.finished), key=lambda job: -job.created_at)
        finished = sorted(
            (job for job in known if job.finished), key=lambda job: -(job.finished_at or job.created_at)
        )
        return _json({"jobs": [_job(job) for job in (active + finished)[:limit]]})

    async def job(self, request: Request, identity: Identity) -> Response:
        return _json(_job(self.lab.jobs.get(request.path_params["job_id"])))

    async def audit(self, request: Request, identity: Identity) -> Response:
        return _json({"records": self.lab.audit.recent(_limit(request, 100))})

    # -- stopping -----------------------------------------------------------------------------------

    @staticmethod
    async def _reason(request: Request) -> object:
        """The ``reason`` of a stop request, whatever shape the body is in.  Never refuses.

        Nor does it wait: a body that does not arrive within a second, or
        whose sender has gone, is a stop without a reason - the request was an
        authenticated request to stop, and that is carried out.
        """
        try:
            async with asyncio.timeout(_STOP_BODY_S):
                return (await _read_object(request, None)).get("reason")
        except (_ApiError, ClientDisconnect, TimeoutError):
            return None  # a stop is not held back over its body

    async def cancel_job(self, request: Request, identity: Identity) -> Response:
        await _read_object(request, ())
        job = await self.lab.cancel(request.path_params["job_id"], ctx=self._ctx(identity))
        out = _job(job)
        if not job.finished:
            out["next"] = (
                "Cancellation is requested, but the job has not ended yet: a step that cannot be "
                "interrupted finishes first, and an interrupted command ends only when its device "
                "has answered the stop."
            )
        return _json(out)

    async def stop_device(self, request: Request, identity: Identity) -> Response:
        reason = await self._reason(request)
        summary = await self.lab.stop_device(
            request.path_params["device_id"], reason, ctx=self._ctx(identity)
        )
        return _json(summary)

    async def emergency_stop(self, request: Request, identity: Identity) -> Response:
        reason = await self._reason(request)
        return _json(await self.lab.emergency_stop(reason, ctx=self._ctx(identity)))

    async def reset_emergency_stop(self, request: Request, identity: Identity) -> Response:
        body = await _read_object(request, {"note", "acknowledged"})
        note = body.get("note")
        if not isinstance(note, str) or not note.strip() or len(note) > _MAX_NOTE_CHARS:
            raise _ApiError(
                400,
                "note_required",
                f"resetting the emergency stop needs a note of 1 to {_MAX_NOTE_CHARS} characters",
                "Say what was wrong and why it is safe to continue; the note goes into the audit log.",
            )
        if body.get("acknowledged") is not True:
            raise _ApiError(
                400,
                "acknowledgement_required",
                "resetting the emergency stop needs an explicit acknowledgement",
                'Send "acknowledged": true only after a person has checked that the lab is safe to '
                "run again.",
            )
        was_engaged = self.lab.estop.engaged
        connected: dict[str, Any] = {}
        if was_engaged:
            try:
                connected = await self.lab.reset_emergency_stop(
                    operator=identity.operator, note=plain(note, _MAX_NOTE_CHARS)
                )
            except LabmuxError as exc:
                # AuditError included: a reset that is not on record did not happen.
                raise _ApiError(
                    _STATUS.get(exc.code, 503),
                    exc.code,
                    f"the emergency stop is STILL ENGAGED: {exc.message}",
                    exc.hint or "Nothing was released. Try again, or keep the lab stopped.",
                    details={"emergency_stop": self.lab.estop.to_dict()},
                ) from None
        engaged_now = self.lab.estop.engaged
        return _json(
            {
                "reset": was_engaged and not engaged_now,
                "emergency_stop": self.lab.estop.to_dict(),
                "devices": connected or {},
            }
        )

    # -- approvals ----------------------------------------------------------------------------------

    async def approvals(self, request: Request, identity: Identity) -> Response:
        pending = self.lab.approvals.pending()
        self._shown(identity.session, pending)
        return _json({"approvals": [self._approval(identity.session, item) for item in pending]})

    async def answer_approval(self, request: Request, identity: Identity) -> Response:
        approval_id = request.path_params["approval_id"]
        body = await _read_object(request, {"approved", "comment", "confirmed_checks", "digest"})
        approved = body.get("approved")
        if not isinstance(approved, bool):
            raise _ApiError(
                400,
                "invalid_decision",
                "approved must be the JSON value true or false",
                'Send {"approved": true} or {"approved": false}; text and numbers are not a decision. '
                "Nothing was recorded; the request is still open.",
            )
        comment = body.get("comment", "")
        if not isinstance(comment, str) or len(comment) > _MAX_COMMENT_CHARS:
            raise _ApiError(
                400,
                "invalid_decision",
                f"comment must be text of at most {_MAX_COMMENT_CHARS} characters",
                "Shorten the comment. Nothing was recorded; the request is still open.",
            )
        comment = plain(comment, _MAX_COMMENT_CHARS)
        confirmed = body.get("confirmed_checks", [])
        if not isinstance(confirmed, list) or not all(isinstance(check, str) for check in confirmed):
            raise _ApiError(
                400,
                "invalid_decision",
                "confirmed_checks must be a list of the checks the operator ticked",
                "Send the text of each check exactly as the request lists it.",
            )
        digest = body.get("digest")
        if digest is not None and not isinstance(digest, str):
            raise _ApiError(400, "invalid_decision", "digest must be text", "Send the digest the card shows.")

        pending = next((item for item in self.lab.approvals.pending() if item.id == approval_id), None)
        if pending is None:
            self._decided_before(approval_id, approved, identity.operator, comment)
            # Said here, not by asking the broker to resolve an id it does not know: nothing in
            # this handler hands a decision over before every rule above and below has passed.
            raise _ApiError(
                404,
                "unknown_approval",
                f"no pending approval {plain(repr(approval_id), 80)}",
                "It may have expired, been answered already, or been cancelled. Nothing was "
                "recorded; reload the approvals to see what is pending now.",
            )
        if approval_id in self._resolutions:
            raise _ApiError(
                409,
                "already_answering",
                f"{approval_id} is being answered right now",
                "Wait a moment and look at the request again: it has probably been decided.",
            )
        if digest is not None and digest != pending.digest:
            raise _ApiError(
                409,
                "digest_mismatch",
                "the digest does not belong to this request",
                "Reload the approvals and decide on what is shown now. Nothing was recorded.",
            )
        if approved:
            self._may_approve(identity.session, pending, confirmed)

        observed: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._resolutions[approval_id] = observed
        try:
            self._resolve(approval_id, approved, identity.operator, comment)
            # The decision is with the broker; what became of the request is what the lab
            # says, not what this handler assumes.
            try:
                async with asyncio.timeout(_SETTLE_S):
                    outcome = await observed
            except TimeoutError:
                outcome = None
        finally:
            self._resolutions.pop(approval_id, None)
            observed.cancel()
        wanted = "approved" if approved else "denied"
        if outcome is None:
            return _json(
                {
                    "approval_id": approval_id,
                    "outcome": None,
                    "job_id": pending.job_id,
                    "message": "The decision was handed to the lab, which has not confirmed it yet. "
                    "Look at the job to see what became of it.",
                },
                202,
            )
        mine = outcome.get("approver") == identity.operator and outcome.get("channel") == CHANNEL
        if outcome.get("outcome") != wanted or not mine:
            ended = one_line(outcome.get("outcome"), 40)
            who = outcome.get("approver")
            by = f" by {one_line(who, 80)} via {one_line(outcome.get('channel'), 40)}" if who else ""
            raise _ApiError(
                409,
                "superseded",
                f"your answer was not used: the request ended as {ended}{by}",
                "Look at the job to see what became of it.",
                details={"outcome": outcome.get("outcome"), "job_id": pending.job_id},
            )
        return _json(
            {
                "approval_id": approval_id,
                "outcome": wanted,
                "approver": identity.operator,
                "channel": CHANNEL,
                "job_id": pending.job_id,
            }
        )

    def _decided_before(self, approval_id: str, approved: bool, operator: str, comment: str) -> None:
        """Refuse an answer to a request that was decided already, saying the first decision.

        Only for an id that is no longer pending: the broker can then hand
        nothing over - it either knows the first decision (a different answer
        raises :class:`ApprovalAlreadyDecidedError`, which it records as a late
        answer; the same answer changes nothing) or does not know the id.
        """
        try:
            agreed = self.lab.approvals.resolve(
                approval_id, approved=approved, approver=operator, channel=CHANNEL, comment=comment
            )
        except ApprovalAlreadyDecidedError as exc:
            raise _ApiError(409, exc.code, exc.message, exc.hint or "", details=exc.details or None) from None
        except LabmuxError:
            return  # not known (any more): the caller says so
        verdict = "approved" if approved else "declined"
        raise _ApiError(
            409,
            ApprovalAlreadyDecidedError.code,
            f"approval {one_line(approval_id, 40)} was already {verdict}; your answer agrees and changed nothing",
            "Look at the job to see what became of it.",
            details={"first": {"approved": approved}, "job_id": agreed.job_id if agreed else None},
        )

    def _resolve(self, approval_id: str, approved: bool, operator: str, comment: str) -> None:
        try:
            self.lab.approvals.resolve(
                approval_id, approved=approved, approver=operator, channel=CHANNEL, comment=comment
            )
        except ApprovalAlreadyDecidedError as exc:
            # Decided on another channel in the moment before this answer: the first one stands.
            raise _ApiError(409, exc.code, exc.message, exc.hint or "", details=exc.details or None) from None
        except LabmuxError as exc:
            # The request ended between the check above and now (it cannot today: nothing is
            # awaited in between), or the decision was not one the broker can record.
            raise _ApiError(404, "unknown_approval", exc.message, exc.hint or "") from None

    def _may_approve(self, session: Session, request: ApprovalRequest, confirmed: Sequence[str]) -> None:
        """The server's side of the approve button: every check ticked, and not on reflex."""
        required = _required_checks(request)
        missing = [check for check in required if check not in confirmed]
        if missing or any(check not in required for check in confirmed):
            raise _ApiError(
                409,
                "checks_not_confirmed",
                "to approve, every operator check of the request must be confirmed, word for word"
                if missing
                else "confirmed_checks names a check that is not part of this request",
                "Tick every check on the card after verifying it in person, then approve. "
                "Nothing was recorded; the request is still open.",
                details={"required_checks": required, "missing": missing},
            )
        if request.max_risk != "high":
            return
        if request.id not in session.shown:
            raise _ApiError(
                409,
                "not_shown",
                "this session has not been shown the request yet",
                "Load the approvals (GET /api/approvals), read the request, then decide. "
                "Nothing was recorded; the request is still open.",
            )
        wait = self._approve_in(session, request)
        if wait > 0:
            raise _ApiError(
                409,
                "too_early",
                f"a high-risk request cannot be approved within {APPROVE_DELAY_S:g} s of being shown",
                f"Read the request, then approve again in {wait:.1f} s. Nothing was recorded; the "
                "request is still open.",
                details={"approve_in_s": round(wait, 2)},
            )

    # -- the lab's event stream ---------------------------------------------------------------------

    async def events(self, request: Request, identity: Identity) -> _EventStream | Response:
        if request.method == "HEAD":
            return _stream_head()  # a HEAD is not somebody watching
        return _EventStream(lambda ended: self._lab_events(identity, ended), self._streams, identity.session)

    async def _lab_events(self, identity: Identity, ended: asyncio.Event) -> AsyncIterator[bytes]:
        lab = self.lab
        subscription = lab.events.subscribe()
        self.presence.enter()
        stop = asyncio.ensure_future(ended.wait())
        try:
            self._shown(identity.session, lab.approvals.pending())
            hello = {"status": lab.status(), "operator": identity.operator}
            yield _sse("hello", {"type": "hello", "seq": 0, "ts": time.time(), "data": hello})
            dropped = 0
            # keep(): an open stream is the session in use - it does not idle out under a page
            # that is open - and a session that has ended takes its streams with it.
            while not ended.is_set() and self.sessions.keep(identity.session):
                if subscription.dropped != dropped:
                    lost, dropped = subscription.dropped - dropped, subscription.dropped
                    self._shown(identity.session, lab.approvals.pending())
                    resync = {"dropped": lost, "status": lab.status()}
                    yield _sse("resync", {"type": "resync", "seq": 0, "ts": time.time(), "data": resync})
                event = await _race(subscription.get(self.heartbeat_s), stop)
                if isinstance(event, _Stop):
                    break
                if event is None:
                    if subscription.ended:
                        # The lab closed its event bus (it was stopped under a running console).
                        # Nothing will ever arrive here: end the stream instead of spinning on
                        # it; a page that reconnects follows the lab's next life.
                        break
                    yield _KEEP_ALIVE
                    continue
                if event.type == "approval.requested":
                    self._shown(identity.session, [str(event.data.get("approval_id"))])
                yield _sse(event.type, event.to_dict(), event.seq)
        finally:
            stop.cancel()
            subscription.close()
            self.presence.leave()

    # -- chats --------------------------------------------------------------------------------------

    async def create_chat(self, request: Request, identity: Identity) -> Response:
        self.chats.require_available()
        await _read_object(request, ())
        chat = await self.chats.create(identity.operator)
        return _json(chat.summary(), 201)

    async def list_chats(self, request: Request, identity: Identity) -> Response:
        return _json({"chats": self.chats.summaries()})

    async def delete_chat(self, request: Request, identity: Identity) -> Response:
        self.chats.require_available()
        await _read_object(request, ())
        await self.chats.delete(request.path_params["chat_id"], identity.operator)
        return _json({"closed": True})

    async def post_message(self, request: Request, identity: Identity) -> Response:
        self.chats.require_available()
        chat_id = request.path_params["chat_id"]
        self.chats.get(chat_id)  # an unknown chat is a 404 whatever the body says
        body = await _read_object(request, {"text"})
        entry = self.chats.post(chat_id, body.get("text"), identity.operator)
        return _json({"chat_id": chat_id, "index": entry["index"]}, 202)

    async def stop_chat(self, request: Request, identity: Identity) -> Response:
        self.chats.require_available()
        chat_id = request.path_params["chat_id"]
        self.chats.get(chat_id)
        await _read_object(request, ())
        return _json({"stopped": self.chats.stop(chat_id, identity.operator)})

    async def chat_events(self, request: Request, identity: Identity) -> _EventStream | Response:
        chat = self.chats.get(request.path_params["chat_id"])
        if request.method == "HEAD":
            return _stream_head()
        raw = request.headers.get("last-event-id")
        resumed = raw is not None and raw.isascii() and raw.isdigit()
        if not resumed:
            raw = request.query_params.get("after", "0")
            if not raw.isascii() or not raw.isdigit():
                raise _ApiError(
                    400,
                    "invalid_parameters",
                    "after must be the index of the first transcript entry wanted",
                    "For example ?after=0 for the whole conversation.",
                )
        assert raw is not None
        start = min(int(raw) + (1 if resumed else 0), chat.transcript.next_index)
        transcript = chat.transcript
        session = identity.session

        async def produce(ended: asyncio.Event) -> AsyncIterator[bytes]:
            stop = asyncio.ensure_future(ended.wait())
            position = start
            try:
                yield _sse("hello", {"type": "hello", "chat": chat.summary()})
                while not ended.is_set() and self.sessions.keep(session):
                    if position < transcript.first_index:
                        gone = {
                            "type": "truncated",
                            "first_index": transcript.first_index,
                            "dropped": transcript.first_index - position,
                        }
                        yield _sse("truncated", gone)
                        position = transcript.first_index
                    changed = transcript.changed()  # taken before reading, so that nothing is missed
                    entries = transcript.since(position)
                    for entry in entries:
                        yield _sse(str(entry["type"]), entry, entry["index"])
                        position = entry["index"] + 1
                    if entries:
                        continue  # more may have arrived while these were being sent
                    if transcript.closed:
                        yield _sse("closed", {"type": "closed", "chat_id": chat.id})
                        break
                    woke = await _race(_set_within(changed, self.heartbeat_s), stop)
                    if isinstance(woke, _Stop):
                        break
                    if woke is None:
                        yield _KEEP_ALIVE
            finally:
                stop.cancel()

        return _EventStream(produce, self._streams, session)

    # -- saved automations --------------------------------------------------------------------------

    def _store(self) -> AutomationStore:
        if self.automations is None:
            raise _ApiError(
                404,
                "automations_unavailable",
                "this console has no place to keep saved automations",
                "Saved automations live in an 'automations' directory next to the lab's configuration "
                "file: start the console with 'labmux serve --config lab.yaml'.",
            )
        return self.automations

    async def list_automations(self, request: Request, identity: Identity) -> Response:
        store = self._store()
        return _json({"automations": await asyncio.to_thread(store.list)})

    async def get_automation(self, request: Request, identity: Identity) -> Response:
        store = self._store()
        automation = await asyncio.to_thread(store.load, request.path_params["name"])
        return _json({**automation, "handback": handback_text(automation)})

    async def save_automation(self, request: Request, identity: Identity) -> Response:
        store = self._store()
        body = await _read_object(request, {"name", "job_id", "description", "replace"})
        name, job_id = body.get("name"), body.get("job_id")
        description, replace = body.get("description", ""), body.get("replace", False)
        if not isinstance(description, str) or len(description) > _MAX_NOTE_CHARS:
            raise InvalidParametersError(
                "description must be text of at most 500 characters", hint="Describe it in a sentence."
            )
        if not isinstance(replace, bool):
            raise InvalidParametersError(
                "replace must be true or false", hint='Send "replace": true to overwrite.'
            )
        if not isinstance(name, str) or not name:
            raise InvalidParametersError(
                "name is required", hint='Send {"name": "elisa-dilution", "job_id": "job-..."}.'
            )
        if not isinstance(job_id, str) or not job_id:
            raise InvalidParametersError(
                "job_id is required: the protocol job whose steps are saved",
                hint="Save a job of kind 'protocol' from the jobs list.",
            )
        job = self.lab.jobs.get(job_id)
        if job.kind != "protocol" or not job.protocol_steps:
            raise InvalidParametersError(
                f"{job.id} is not a protocol, so it has no steps to save",
                hint="Only a job made by run_protocol can be saved; a single command or a dry run cannot. "
                "Ask the model to run the steps as a protocol first.",
            )
        saved = await asyncio.to_thread(
            lambda: store.save(
                name,
                job.protocol_steps,
                description=description or job.title,
                saved_by=identity.operator,
                source_job=job.id,
                replace=replace,
            )
        )
        self.lab.record(
            "automation.saved",
            name=saved["name"],
            job=job.id,
            operator=identity.operator,
            source="console",
            steps=len(saved["steps"]),
        )
        return _json({"name": saved["name"], "step_count": len(saved["steps"]), "source_job": job.id}, 201)

    async def delete_automation(self, request: Request, identity: Identity) -> Response:
        store = self._store()
        await _read_object(request, ())
        name = request.path_params["name"]
        await asyncio.to_thread(store.delete, name)
        self.lab.record("automation.deleted", name=name, operator=identity.operator, source="console")
        return _json({"deleted": True, "name": name})

    # -- everything else ----------------------------------------------------------------------------

    async def no_such_endpoint(self, request: Request, identity: Identity) -> Response:
        raise _ApiError(
            404,
            "unknown_endpoint",
            "the console's API has no such endpoint (or not with this method)",
            "The endpoints are listed in the documentation of labmux.web.app.",
        )

    async def static(self, request: Request) -> Response:
        path = request.path_params.get("path", "") or "index.html"
        segments = path.split("/")
        media_type = _STATIC_TYPES.get(Path(segments[-1]).suffix.lower())
        missing = _ApiError(404, "not_found", "there is no such page or file here", "The console is at /.")
        if media_type is None or not all(_STATIC_SEGMENT.fullmatch(segment) for segment in segments):
            raise missing
        root = _STATIC_DIR.resolve()
        candidate = root.joinpath(*segments).resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file():
            raise missing
        try:
            content = await asyncio.to_thread(candidate.read_bytes)
        except OSError:
            raise missing from None
        return Response(content, media_type=media_type)


async def _http_error(request: Request, exc: Exception) -> Response:
    """Starlette's own refusals (a method a route does not take) in the API's error shape."""
    status = exc.status_code if isinstance(exc, HTTPException) else 500
    if status == 405:
        return _ApiError(
            405,
            "method_not_allowed",
            "this path does not take this method",
            "The endpoints and their methods are listed in the documentation of labmux.web.app.",
        ).response()
    if status == 404:
        return _ApiError(
            404, "not_found", "there is no such page or file here", "The console is at /."
        ).response()
    return _ApiError(status, "http_error", "the request could not be served", "Check the request.").response()


def create_app(
    lab: Lab,
    toolset: Toolset,
    *,
    operator_token: str,
    backend_factory: Callable[[], ModelBackend] | None = None,
    chat_unavailable_reason: str = "",
    chat_unavailable_remedies: Sequence[str] = (),
    allowed_hosts: Sequence[str],
    mcp_app: ASGIApp | None = None,
    agent_limits: AgentLimits | None = None,
    extra_instructions: str = "",
    automations: AutomationStore | None = None,
    presence_grace_s: float = 10.0,
    unattended_turn_s: float = 30.0,
    secure_cookies: bool = False,
    public_url: str | None = None,
    heartbeat_s: float = 15.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> Starlette:
    """Build the operator console for ``lab`` as a Starlette application.

    The lab is the caller's: start it before serving, close it after.  This
    binds nothing; :func:`labmux.web.server.run_console` serves the result.

    :param lab: the lab the console operates.
    :param toolset: the lab as the chat's models see it (``Toolset(lab)``).
    :param operator_token: the operator's credential (:func:`labmux.web.create_token`
        makes one).  Whoever holds it can approve, stop and reset.  It must
        never be the token of the MCP endpoint, and nothing in this package
        prints or logs it: the caller decides where it is shown.
    :param backend_factory: makes a fresh model backend for each browser
        chat.  ``None``: the chat is unavailable, and the page says why.
    :param chat_unavailable_reason: what the page shows when there is no backend.
    :param chat_unavailable_remedies: what the operator can do about it, one
        sentence each, matching the reason (the page shows exactly these, and
        that an MCP client can operate the lab).
    :param allowed_hosts: the exact ``host:port`` values the console is
        reached under, e.g. ``["127.0.0.1:8765", "localhost:8765"]``
        (:func:`labmux.web.server.default_allowed_hosts` builds the usual list).
    :param mcp_app: an ASGI application that is handed every request under
        ``/mcp`` untouched (``labmux.mcp_server.http_app(...)`` with its
        default path).  It has its own gate and its own token.  If it has a
        ``lifespan()`` method, the console's lifespan runs it.
    :param agent_limits: per-turn limits of the chat agents.
    :param extra_instructions: appended to the lab's instructions for the model.
    :param automations: where saved automations are kept (``automations/``
        next to ``lab.yaml``); ``None``: the ``/api/automations`` routes
        answer 404 ``automations_unavailable``.
    :param presence_grace_s: how long after the last page disconnects the
        console still counts as attached.
    :param unattended_turn_s: a chat turn is interrupted when nobody has
        watched for this long.
    :param secure_cookies: the console is served over TLS: the cookie is
        ``Secure`` and the console's origin is ``https://``.
    :param public_url: the address people open when a proxy forwards the
        console under another name (GitHub Codespaces:
        ``https://<codespace>-8765.app.github.dev``).  Its host joins
        ``allowed_hosts``, its origin the accepted origins, and an https
        address makes the cookie ``Secure``.  Nothing else changes, and no
        proxy header is trusted (see :mod:`labmux.web.security`).
    :param heartbeat_s: silence after which an event stream sends a comment line.
    :param clock: monotonic seconds, for sessions, the sign-in limit, the
        approval delay and presence.  Tests inject their own.
    :param sleep: ``asyncio.sleep`` or a stand-in, for the presence timers.
    :raises ConfigurationError: Starlette is not installed, the token is not
        usable, or ``allowed_hosts`` would not match what it seems to.

    The :class:`Console` behind the application is ``app.state.console``.  The
    application's lifespan shuts it down; whoever drives the application
    without a lifespan (a test with an ASGI transport) calls
    ``await app.state.console.aclose()``.
    """
    if _STARLETTE_MISSING is not None:
        raise ConfigurationError(
            "the operator console needs the starlette package, which is not installed",
            hint="Install it with: pip install 'labmux[web]'",
        ) from _STARLETTE_MISSING
    if toolset.lab is not lab:
        raise ConfigurationError(
            "the toolset given to the console belongs to another lab",
            hint="Pass Toolset(lab) for the same lab object.",
        )
    validate_token(operator_token)
    policy = GatePolicy.create(allowed_hosts, secure=secure_cookies, public_url=public_url)
    console = Console(
        lab,
        toolset,
        operator_token=operator_token,
        policy=policy,
        backend_factory=backend_factory,
        chat_unavailable_reason=chat_unavailable_reason,
        chat_unavailable_remedies=chat_unavailable_remedies,
        agent_limits=agent_limits,
        extra_instructions=extra_instructions,
        presence_grace_s=presence_grace_s,
        unattended_turn_s=unattended_turn_s,
        heartbeat_s=heartbeat_s,
        has_mcp=mcp_app is not None,
        clock=clock,
        sleep=sleep,
    )
    console.automations = automations

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        async with contextlib.AsyncExitStack() as stack:
            # A mounted application's own lifespan never runs: the MCP sessions are run here.
            mcp_lifespan = getattr(mcp_app, "lifespan", None)
            if callable(mcp_lifespan):
                await stack.enter_async_context(mcp_lifespan())
            try:
                yield
            finally:
                await console.aclose()

    def gate(app: ASGIApp) -> GateMiddleware:
        console._gate = GateMiddleware(
            app,
            policy=console.policy,
            authenticator=console.authenticator,
            mcp_app=mcp_app,
        )
        return console._gate

    app = Starlette(
        routes=console.routes(),
        middleware=[Middleware(gate)],
        exception_handlers={HTTPException: _http_error},
        lifespan=lifespan,
    )
    app.router.redirect_slashes = False
    app.state.console = console
    return app
