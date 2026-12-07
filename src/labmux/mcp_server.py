"""The MCP server: the lab's toolset, offered to any Model Context Protocol client.

This module is a thin adapter.  Tools, descriptions, schemas, validation and
behaviour all come from :class:`labmux.tools.Toolset`; what is added here is
only what the protocol needs: who is calling, how a human is asked, and what
happens when a client goes away.

Three things shape the design.

**The client is a third party.**  labmux cannot verify that a person answered
a dialog shown by another program, so every approval obtained here carries
``approver_trust="client"`` and nothing can raise that: the lab's policy caps
what such a dialog may approve, and riskier requests are never offered to it.
There is deliberately no tool argument that means "confirmed" - the model
writes tool arguments, and the model must not be able to answer for the human.

**One server, two protocol eras.**  Up to 2025-11-25 a server may send a
request to its client while a tool call is in progress, so the question is
asked with ``elicitation/create`` and the call waits for the answer.  From
2026-07-28 it may not: the question is returned *instead of* a result, and the
client calls again with the answer.  Nothing is run twice for that, because
jobs live in the lab and not in the request.  In the first round the lab's
approval broker is given an approver that parks - the approval stays pending,
the job stays in the lab - and the call returns the question with a sealed
note of which approval and which job it concerns.  The second round hands the
answer to the parked approver and then reports that same job with ``get_job``,
which can read a job but never start one.  A declined, dismissed, late,
replayed or tampered answer therefore runs nothing; the command runs once,
when and only when the broker receives an explicit yes.

**Jobs belong to the lab, calls to the client.**  A client that abandons a
call takes nothing with it: the job goes on, a stop is carried out.  What does
end with the call is the client's chance to approve - a dialog whose call is
gone is withdrawn, and the request falls to the operator console or fails
closed.

The ``mcp`` package (2.3 or newer) is an optional dependency; without it this
module still imports, and :func:`build_server` says what to install.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import functools
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import re
import time
import urllib.parse
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping, MutableMapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar

import jsonschema
from pydantic import ValidationError

from labmux import __version__
from labmux.context import Approver, CallContext
from labmux.errors import ConfigurationError, LabmuxError
from labmux.events import Event
from labmux.jobs import JobState
from labmux.safety.approval import ApprovalDecision, ApprovalRequest, plain
from labmux.tools import ToolResult, Toolset, ToolSpec

try:
    import anyio
    import mcp.types as types
    from mcp.server import Server, ServerRequestContext
    from mcp.server.context import CallNext, HandlerResult
    from mcp.server.request_state import RequestStateBoundary, RequestStateSecurity
    from mcp.server.stdio import stdio_server
    from mcp.server.transport_security import TransportSecuritySettings
    from mcp.shared.exceptions import MCPError
    from mcp.shared.tool_name_validation import validate_tool_name
    from mcp.types.version import HANDSHAKE_PROTOCOL_VERSIONS
except ImportError as _exc:  # the SDK is optional: build_server() says how to get it
    _SDK_MISSING: ImportError | None = _exc
else:
    _SDK_MISSING = None

if TYPE_CHECKING:
    from mcp.server.session import ServerSession
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

__all__ = ["McpHttpApp", "build_server", "http_app", "run_stdio"]

log = logging.getLogger(__name__)

_T = TypeVar("_T")

#: The ASGI types, spelled out so that this module needs no web framework to import.
_Scope = MutableMapping[str, Any]
_Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
_Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]
#: The operator console's address, or a function that returns it once it is known.
_ConsoleUrl = str | Callable[[], str | None] | None

_SERVER_NAME = "labmux"
#: Where a decision made through this module is recorded as having come from.
_CHANNEL = "mcp"
#: Key of the one question in an ``InputRequiredResult``, and of its answer.
_QUESTION = "approval"
#: What a client is told about state it may not use - the SDK's own words for
#: state that fails its seal, so that the two cannot be told apart.
_INVALID_STATE = "Invalid or expired requestState"
#: Sealed state outlives the approval it names by this much.  The approval's
#: own lifetime is what bounds a yes; a later answer finds the approval gone
#: and is told what became of the job, which is more use than a protocol error.
_STATE_GRACE_S = 600.0
#: How much longer than the broker a question waits, so that a request nobody
#: answers ends as the broker's "nobody answered", not as "could not ask".
_EXPIRY_GRACE_S = 5.0
#: Longest wait for the lab to act on a decision that was just delivered ...
_SETTLE_S = 2.0
#: ... and on one that another call may have delivered a moment ago.
_MOMENT_S = 0.2
#: How long past its own wait a call may still be waiting before it is looked at (see ``_Adapter._watch``).
_OVERDUE_S = 0.5
#: The tools whose ``wait_s`` argument is the toolset's wait for the job they start.
_WAITING_TOOLS = frozenset({"execute_command", "run_protocol"})
#: How many calls with a job awaiting approval are remembered (see ``_Adapter._asked``).
_ASKED_LIMIT = 256
_NAME_LIMIT = 40
_COMMENT_LIMIT = 200
_URL_LIMIT = 2000
_MIN_TOKEN_CHARS = 16
_LOOPBACK_HOSTS = ("127.0.0.1:*", "localhost:*", "[::1]:*")
#: The two tools the toolset carries out whatever their arguments look like.
_STOP_TOOLS = frozenset({"emergency_stop", "stop_device"})
#: How the lab says that an instrument did not confirm its safe state.
_NOT_CONFIRMED = ("DID NOT CONFIRM A SAFE STATE", "NOT ALL DEVICES CONFIRMED A SAFE STATE")

_ACTOR_RE = re.compile(r"[A-Za-z0-9._-]{1,40}")
_HOST_RE = re.compile(r"(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(:(\*|[0-9]{1,5}))?")
_ORIGIN_RE = re.compile(r"https?://(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(:(\*|[0-9]{1,5}))?")


def _require_sdk() -> None:
    if _SDK_MISSING is not None:
        raise ConfigurationError(
            "the MCP server needs the mcp package (version 2.3 or newer, below 3), "
            "which is not installed or too old",
            hint="Install it with: pip install 'labmux[mcp]'",
        ) from _SDK_MISSING


# -- what one connection, one question and one call are -----------------------------------------


@dataclass(eq=False)
class _Connection:
    """What a client is connected through: one stdio or in-memory connection,
    or - over HTTP, where connections mean nothing - one running application."""

    id: str


@dataclass(eq=False)
class _Parked:
    """An approval the lab's broker is waiting on while the question is with a client."""

    request: ApprovalRequest
    #: The job the approval is for.
    job: str
    #: The connection whose end withdraws the question.
    connection: str
    #: The labmux session that asked, the only one whose answer counts.
    session: str
    #: The request id of the call that asked; the second round is recorded under it too.
    asked_as: str
    answer: asyncio.Future[ApprovalDecision | None]


@dataclass(frozen=True)
class _State:
    """What a question's sealed ``requestState`` says, once the SDK has unsealed it."""

    approval: str
    job: str
    session: str
    request: str

    def dump(self) -> str:
        return json.dumps({"v": 1, **dataclasses.asdict(self)}, separators=(",", ":"))

    @classmethod
    def load(cls, text: str) -> _State | None:
        try:
            raw = json.loads(text)
        except ValueError:
            return None
        if not isinstance(raw, dict) or raw.get("v") != 1:
            return None
        fields: list[str] = []
        for field in dataclasses.fields(cls):
            value = raw.get(field.name)
            if not isinstance(value, str) or not value:
                return None
            fields.append(value)
        return cls(*fields)


#: The call in whose context the lab is creating a job right now.  The event
#: that announces a new job is published from inside ``Toolset.call``, so this
#: tells a call which job is its own without asking the lab anything.
_current_call: contextvars.ContextVar[_Call | None] = contextvars.ContextVar("labmux_mcp_call", default=None)


class _Call:
    """One ``tools/call`` while it is being served.

    It knows the jobs the call is waiting on (for progress), holds the cancel
    scope that lets an approver take the handler out of its wait, and is where
    everything the call must not leave behind is given up.
    """

    def __init__(self, arguments: object, on_pending: Callable[[str], None] | None = None) -> None:
        self.jobs: set[str] = set()
        job_id = arguments.get("job_id") if isinstance(arguments, Mapping) else None
        if isinstance(job_id, str):
            self.jobs.add(job_id)
        #: Told the id of a job of this call when the lab starts waiting for its approval.
        self._on_pending = on_pending
        #: Around the toolset call; cancelling it returns the handler to its own code.
        self.scope: anyio.CancelScope | None = None
        #: Around a question that is with the client right now (handshake era).
        self.asking: anyio.CancelScope | None = None
        #: The approval this call parked (2026-07-28), and whether its question went out.
        self.parked: _Parked | None = None
        self.handed_over = False
        #: A job of this call that is waiting for an approval this client will not give.
        self.gave_up: str | None = None
        #: The jobs the lab created for this very call - not ones it handed back to it.
        self.created: set[str] = set()
        #: Whether the lab put a question to this call's approver.
        self.asked = False
        #: Whether the call was found waiting for a decision about an earlier job of its session.
        self.elsewhere = False
        self.closed = False
        self._update: tuple[float | None, str] | None = None
        self._message = ""
        self._sent: float | None = None
        self._wake = asyncio.Event()

    # -- leaving the wait -------------------------------------------------

    def interrupt(self) -> None:
        """Take the handler out of its wait on the toolset (callable from any task)."""
        if not self.closed and self.scope is not None:
            self.scope.cancel()

    def give_up(self, job_id: str | None) -> None:
        """This client will not decide about ``job_id``: stop waiting for a decision."""
        if job_id is not None and self.gave_up is None:
            self.gave_up = job_id
        self.interrupt()

    def close(self) -> None:
        """The call is over, however it ended: no dialog and no parked approval survives it.

        A question whose ``InputRequiredResult`` did go out is the exception -
        it now waits for the client's second call.
        """
        self.closed = True
        asking, self.asking = self.asking, None
        if asking is not None:
            asking.cancel()
        parked = self.parked
        if parked is not None and not self.handed_over and not parked.answer.done():
            parked.answer.set_result(None)

    # -- progress ---------------------------------------------------------

    def on_event(self, event: Event) -> None:
        """Listener on the lab's event bus.  Runs inside ``publish``: quick, and never raising."""
        data = event.data
        job_id = data.get("job_id")
        if event.type == "job.created":
            if _current_call.get() is self and isinstance(job_id, str):
                self.jobs.add(job_id)
                self.created.add(job_id)
        elif job_id not in self.jobs:
            return
        elif event.type == "approval.requested":
            if self._on_pending is not None and isinstance(job_id, str):
                self._on_pending(job_id)
            if data.get("operator_only"):
                # The broker keeps this request from the client's dialog, so the
                # approver of this call will never be asked - and the lab would
                # have the call wait for the console's decision all the same.
                self.give_up(job_id)
        elif event.type in ("job.progress", "job.updated"):
            fraction, message = data.get("progress"), data.get("message")
            if isinstance(message, str) and message:
                self._message = message
            if isinstance(fraction, bool) or not isinstance(fraction, (int, float)):
                fraction = None
            if fraction is not None or self._message:
                self._update = (fraction, self._message)
                self._wake.set()

    async def pump(self, session: ServerSession) -> None:
        """Forward progress to the client for as long as the call lasts.

        Only the newest state is kept between sends, so a slow client costs
        the lab nothing.  The protocol wants a value that rises with every
        notification: an update that does not move it forward is dropped.
        """
        try:
            while True:
                await self._wake.wait()
                self._wake.clear()
                update, self._update = self._update, None
                if update is None:
                    continue
                fraction, message = update
                if fraction is None:
                    if self._sent is not None:
                        continue
                    value, total = 0.0, None
                elif self._sent is not None and fraction <= self._sent:
                    continue
                else:
                    value, total = fraction, 1.0
                self._sent = value
                await session.report_progress(value, total, message or None)
        except Exception:
            # A client that cannot be told of progress is still owed its result.
            log.debug("progress could not be delivered; no more is sent for this call", exc_info=True)


# -- small pure helpers ----------------------------------------------------------------------------


def _form() -> dict[str, Any]:
    """The form under the question: one box to tick, one line for a remark."""
    return {
        "type": "object",
        "properties": {
            "approve": {
                "type": "boolean",
                "title": "Approve",
                "description": "Tick to allow exactly what is described above. Anything else refuses it.",
                "default": False,
            },
            "comment": {
                "type": "string",
                "title": "Comment (optional)",
                "description": "A remark for the audit log.",
                "maxLength": _COMMENT_LIMIT,
            },
        },
        "required": ["approve"],
    }


def _decision(answer: types.ElicitResult, who: str) -> ApprovalDecision | None:
    """What a client's answer to the question amounts to.

    Only an accepted form whose ``approve`` is the boolean ``true`` approves.
    A decline, an unticked form and a dismissed dialog are a person's "no".
    An answer that cannot be read is no answer (``None``): the request then
    waits for the operator console if there is one, and fails if not.
    """
    if answer.action == "decline":
        return ApprovalDecision(False, who, _CHANNEL)
    if answer.action == "cancel":
        return ApprovalDecision(False, who, _CHANNEL, "closed the question without answering")
    content = answer.content or {}
    approve = content.get("approve")
    if not isinstance(approve, bool):
        return None
    comment = content.get("comment")
    return ApprovalDecision(
        approve, who, _CHANNEL, plain(comment, _COMMENT_LIMIT) if isinstance(comment, str) else ""
    )


def _call_key(name: str, arguments: object) -> str:
    """Digest of what a call asks for: the same tool with the same arguments, the same key."""
    text = json.dumps([name, arguments], sort_keys=True, separators=(",", ":"), default=repr)
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _can_show_form(capabilities: types.ClientCapabilities | None) -> bool:
    """Whether the client declared that it can put a form to its user.

    The SDK's own rule: a bare ``elicitation: {}`` means forms, URL-only does not.
    """
    elicitation = capabilities.elicitation if capabilities is not None else None
    return elicitation is not None and (elicitation.form is not None or elicitation.url is None)


def _client_name(session: ServerSession) -> str:
    """The client program's name for itself, reduced to a short plain token.

    It is the client's own claim and it ends up next to labmux's words - in
    the prompt a human approves, in the audit log - so it gets no room to say
    anything: letters, digits, dot, dash and underscore, forty at most.
    """
    params = session.client_params
    raw = params.client_info.name if params is not None else ""
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", raw)[:_NAME_LIMIT].strip("-._")
    return name or "unknown-client"


def _session_id(connection: _Connection, ctx: ServerRequestContext[_Connection], modern: bool) -> str:
    """One id per client session, as far as the transport knows sessions.

    stdio and in-memory connections are sessions.  Over HTTP the handshake era
    has session ids of the SDK's making (digested here: the id itself is a
    credential and this value is written to the audit log).  2026-07-28 over
    HTTP has no sessions at all, and a header a client is free to invent is
    not allowed to split one caller into many - that would be a way around
    everything the lab counts per session - so there all callers share one.
    """
    headers = getattr(ctx.request, "headers", None)
    if modern or headers is None:
        return connection.id
    transport_session = headers.get("mcp-session-id")
    if not isinstance(transport_session, str) or not transport_session:
        return connection.id
    return f"{connection.id}.{hashlib.sha256(transport_session.encode()).hexdigest()[:12]}"


def _stop_alert(data: object) -> str:
    """What a result says about instruments that may not be in their safe state, or ``""``.

    The lab's own sentences, whole, and every ``device_stop`` record that is
    not a confirmed stop.  The result carries all of it already; it is said
    once more in plain text so that it is not read past inside a JSON object.
    """
    said: list[str] = []
    stops: list[str] = []
    stack: list[object] = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if any(mark in item for mark in _NOT_CONFIRMED) and item not in said:
                said.append(item)
        elif isinstance(item, Mapping):
            stop = item.get("device_stop")
            if isinstance(stop, Mapping) and stop.get("outcome") != "stopped":
                entry = json.dumps(stop, sort_keys=True, default=repr)
                if entry not in stops:
                    stops.append(entry)
            stack.extend(reversed(list(item.values())))
        elif isinstance(item, (list, tuple)):
            stack.extend(reversed(item))
    if not said and not stops:
        return ""
    lines = ["AN INSTRUMENT MAY NOT BE IN ITS SAFE STATE. A person must check it now.", *said]
    lines += [f"Stop not confirmed: {entry}" for entry in stops]
    return "\n".join(lines)


def _failure() -> types.CallToolResult:
    """The answer to a call that failed in a way nobody planned for.  Says nothing internal."""
    result = ToolResult(
        {
            "error": {
                "code": "internal_error",
                "message": "labmux failed while handling this call; whether anything was started is not known",
                "retryable": False,
                "hint": "Call get_lab_status and read the devices concerned before acting again. "
                "The details are in the server's log.",
            }
        },
        is_error=True,
    )
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=result.text)],
        structured_content=result.data,
        is_error=True,
    )


def _check_specs(specs: Sequence[ToolSpec]) -> None:
    """Refuse at start-up a tool list the SDK would choke on at the first ``tools/list``.

    The low-level server checks none of this; a bad name or a schema whose
    root is not an object surfaces as an internal error on every listing,
    which leaves a client with no tools and no explanation.
    """
    seen: set[str] = set()
    for spec in specs:
        name = spec.name
        shown = repr(name)[:80]
        if not isinstance(name, str) or not validate_tool_name(name).is_valid:
            raise ConfigurationError(
                f"the tool name {shown} cannot be offered over MCP",
                hint="MCP tool names have 1 to 128 characters out of A-Z, a-z, 0-9, '_', '-' and '.'. "
                "Rename the device or command it comes from, or serve this lab without expanded tools.",
            )
        if name in seen:
            raise ConfigurationError(
                f"the tool {shown} is in the tool list twice",
                hint="Tool names must be unique. With expanded tools, a device id and a command "
                "name can collide with another tool: rename one of them.",
            )
        seen.add(name)
        schema = spec.input_schema
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise ConfigurationError(
                f"the input schema of tool {shown} is not rooted in an object",
                hint='MCP requires {"type": "object", ...} at the root of every input schema.',
            )
        try:
            jsonschema.Draft202012Validator.check_schema(schema)
        except jsonschema.SchemaError as exc:
            raise ConfigurationError(
                f"the input schema of tool {shown} is not a valid JSON schema: {exc.message[:200]}",
                hint="Fix the parameter declaration of the command this tool comes from.",
            ) from None


def _no_header_schema(name: str) -> None:
    """Answer to the SDK's question which arguments a tool mirrors in HTTP headers: none.

    Without this hook the SDK runs ``tools/list`` once for every ``tools/call``
    over 2026-07-28 HTTP.  No labmux schema declares header parameters, and
    arguments are the toolset's to check - a request to stop least of all is
    to be turned away by a comparison of headers.
    """


class _StopsAsTheyCome:
    """Server middleware: no formality of the protocol keeps a stop from the toolset.

    The toolset takes ``emergency_stop`` and ``stop_device`` with arguments of
    any shape, on purpose.  The SDK would turn such a call away before any
    handler sees it if ``arguments`` is not a JSON object, or if it carries
    state from some other exchange; for these two tools both are set aside.
    """

    async def __call__(self, ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
        params = ctx.params
        # This runs before the SDK has looked at the request: a name that is a
        # list or an object must not get as far as a set lookup, whose
        # TypeError would reach the client as a protocol error in its own words.
        name = params.get("name") if isinstance(params, Mapping) else None
        if (
            ctx.method == "tools/call"
            and isinstance(params, Mapping)
            and isinstance(name, str)
            and name in _STOP_TOOLS
        ):
            cleaned = {
                key: value for key, value in params.items() if key not in ("requestState", "inputResponses")
            }
            arguments = cleaned.get("arguments")
            if arguments is not None and not isinstance(arguments, Mapping):
                cleaned["arguments"] = {}
            ctx = dataclasses.replace(ctx, params=cleaned)
        return await call_next(ctx)


# -- the adapter ---------------------------------------------------------------------------------


class _Adapter:
    """Serves ``tools/list`` and ``tools/call`` for one :class:`Toolset`."""

    def __init__(
        self, toolset: Toolset, *, actor: str, console_url: _ConsoleUrl, confirm_timeout_s: float | None
    ) -> None:
        self._toolset = toolset
        self._lab = toolset.lab
        self._actor = actor
        self._console_url = console_url
        self._confirm_timeout_s = confirm_timeout_s
        specs = toolset.specs()
        _check_specs(specs)
        self._specs = {spec.name: spec for spec in specs}
        self._tools = [
            types.Tool(
                name=spec.name,
                title=spec.title,
                description=spec.description,
                input_schema=spec.input_schema,
                annotations=types.ToolAnnotations(
                    title=spec.title,
                    read_only_hint=spec.read_only,
                    destructive_hint=spec.destructive,
                    idempotent_hint=spec.idempotent,
                    # The lab is a closed world: its devices, nothing beyond.
                    open_world_hint=False,
                ),
            )
            for spec in specs
        ]
        #: Approvals whose question is with a client, by approval id.
        self._parked: dict[str, _Parked] = {}
        #: Calls whose job went to wait for an approval: (session, call digest) -> job id.
        self._asked: dict[tuple[str, str], str] = {}

    @property
    def state_ttl_s(self) -> float:
        return self._lab.approvals.timeout_s + _STATE_GRACE_S

    # -- connections ------------------------------------------------------

    @contextlib.asynccontextmanager
    async def lifespan(self, server: Server[_Connection]) -> AsyncIterator[_Connection]:
        connection = _Connection(f"mcp-{uuid.uuid4().hex[:12]}")
        try:
            yield connection
        finally:
            # Questions that went out through this connection can no longer be answered.
            for parked in list(self._parked.values()):
                if parked.connection == connection.id and not parked.answer.done():
                    parked.answer.set_result(None)

    # -- requests that wait for an approval ---------------------------------

    def _note_pending(self, key: tuple[str, str], job_id: str) -> None:
        self._asked.pop(key, None)
        self._asked[key] = job_id
        while len(self._asked) > _ASKED_LIMIT:
            del self._asked[next(iter(self._asked))]

    def _pending_job(self, key: tuple[str, str]) -> str | None:
        """The job an identical earlier call of the same session is still awaiting approval for."""
        job_id = self._asked.get(key)
        if job_id is None:
            return None
        with contextlib.suppress(LabmuxError):
            if self._lab.jobs.get(job_id).state is JobState.PENDING_APPROVAL:
                return job_id
        del self._asked[key]
        return None

    # -- handlers ---------------------------------------------------------

    async def list_tools(
        self, ctx: ServerRequestContext[_Connection], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=self._tools)

    async def call_tool(
        self, ctx: ServerRequestContext[_Connection], params: types.CallToolRequestParams
    ) -> types.CallToolResult | types.InputRequiredResult:
        try:
            return await self._serve(ctx, params)
        except MCPError:
            raise
        except Exception:
            # Never BaseException: a cancelled call must stay cancelled.  Anything
            # else that got this far would reach the client as a protocol error
            # carrying str(exc); it gets a tool error that gives nothing away.
            log.exception("tools/call %.80r failed inside the MCP server", params.name)
            return _failure()

    async def _serve(
        self, ctx: ServerRequestContext[_Connection], params: types.CallToolRequestParams
    ) -> types.CallToolResult | types.InputRequiredResult:
        session = ctx.session
        modern = ctx.protocol_version not in HANDSHAKE_PROTOCOL_VERSIONS
        client = _client_name(session)
        connection = ctx.lifespan_context
        caller = CallContext(
            actor=f"{self._actor}:{client}",
            source="mcp",
            session_id=_session_id(connection, ctx, modern),
            request_id=f"mcp-{uuid.uuid4().hex}",
            approver_trust="client",
        )
        who = f"user of {client} (via MCP)"
        if modern and params.request_state is not None:
            return await self._second_round(ctx, params, caller, who)

        key = (caller.session_id or "", _call_key(params.name, params.arguments))
        call = _Call(params.arguments, functools.partial(self._note_pending, key))
        approver: Approver | None = None
        waiting = self._pending_job(key)
        if not _can_show_form(session.client_capabilities):
            pass
        elif waiting is not None:
            # The very same call again while the first still waits for its approval -
            # a model that tried once more, a client that lost the state it was given.
            # The lab makes no second job of it.  Nor is there a second question: if
            # the first is with this session's client it is put once more, and if the
            # decision lies elsewhere this call must not be made to wait for it.
            asked = next((p for p in self._parked.values() if p.job == waiting), None)
            if (
                modern
                and asked is not None
                and asked.session == caller.session_id
                and not asked.answer.done()
            ):
                return self._question(asked)
        elif modern:
            approver = functools.partial(self._park, call, connection.id, caller)
        elif session.can_send_request:
            approver = functools.partial(self._ask, call, session, ctx.request_id, who)
        # Without an approver the lab does not wait for a decision: the request
        # goes to the operator console if one is attached, and is refused if not.
        caller = caller.replace(approver=approver)
        watch: Callable[[], Coroutine[Any, Any, None]] | None = None
        if approver is not None and self._may_hand_back(params.name):
            watch = functools.partial(
                self._watch,
                call,
                self._lab.history.owner(caller),
                params.name,
                params.arguments,
                self._toolset_wait(params.name, params.arguments) + _OVERDUE_S,
            )
        try:
            result = await self._attend(
                call,
                session,
                functools.partial(self._interruptible, call, params.name, params.arguments, caller),
                watch,
            )
            if result is not None:
                if result.data.get("duplicate_of_pending") is True or result.data.get("replayed") is True:
                    # The lab answered with an earlier job of this session (it does not wait for
                    # that job's decision on this call's behalf): its open question, if it is
                    # with this session's client, is put again - as for the very same call.
                    return self._reask(result, caller, key, modern)
                return self._result(result)
            parked = call.parked
            if parked is not None and not parked.answer.done():
                question = self._question(parked)
                call.handed_over = True
                return question
            if call.elsewhere and parked is None and call.gave_up is None:
                return await self._handed_back(session, params, caller, key, modern)
            job_id = call.gave_up if parked is None else parked.job
            if job_id is None:
                raise RuntimeError("the call was taken out of its wait for no reason")
            # With no console attached the broker refuses the request at once: let it.
            settle_s = 0.0 if self._lab.approvals.channels else _SETTLE_S
            return self._result(await self._follow(job_id, caller, wait_s=0.0, settle_s=settle_s))
        finally:
            call.close()

    async def _interruptible(
        self, call: _Call, name: str, arguments: dict[str, Any] | None, caller: CallContext
    ) -> ToolResult | None:
        """The toolset call; ``None`` if this call's approver or its watch took it out of its wait.

        Cancelling the wait cancels nothing in the lab: the job has a task of
        its own, and so has a stop.
        """
        with anyio.CancelScope() as scope:
            call.scope = scope
            try:
                return await self._toolset.call(name, arguments, caller)
            finally:
                call.scope = None
        return None

    def _may_hand_back(self, name: str) -> bool:
        """Whether the lab may answer a call of this tool with an earlier job of the session.

        Only a request that changes something can be the duplicate of one
        that waits for approval; readings, stops and look-ups never are.
        """
        spec = self._specs.get(name)
        return spec is not None and not spec.read_only and not spec.idempotent

    def _toolset_wait(self, name: str, arguments: object) -> float:
        """How long the toolset itself waits for the job of such a call."""
        return self._wait_s(arguments) if name in _WAITING_TOOLS else self._toolset.default_wait_s

    def _waits_elsewhere(self, call: _Call, owner: str, name: str, arguments: object) -> bool:
        """Whether ``call`` may be waiting for the decision about an earlier job of its session.

        The lab does not stack requests: an identical request of the same
        session that waits for approval is the answer to this one, and the
        toolset then waits for *that* decision - which this call's approver
        will never be asked for.  Nothing announces it, so it is told from
        what can be seen: the lab neither asked this call's approver nor
        created a job for it, and the session has a job like it waiting.
        """
        if call.asked or call.created or call.closed:
            return False
        fields = arguments if isinstance(arguments, Mapping) else {}
        for job in self._lab.jobs.active():
            if job.state is not JobState.PENDING_APPROVAL or job.session != owner:
                continue
            if name == "run_protocol":
                if job.kind == "protocol":
                    return True
            elif job.kind == "command" and (
                name != "execute_command"
                or (job.device_id == fields.get("device_id") and job.command == fields.get("command"))
            ):
                return True
        return False

    async def _watch(self, call: _Call, owner: str, name: str, arguments: object, after_s: float) -> None:
        """Take ``call`` out of a wait for somebody else's decision once its own wait is over.

        Without this, a request that differs from a waiting one only in form
        (another ``wait_s``, a default spelled out) would hold its call until
        that other request is decided or expires - minutes, or for ever if
        the client that holds its question has moved on.
        """
        await anyio.sleep(after_s)
        while not (call.asked or call.created or call.closed):
            if self._waits_elsewhere(call, owner, name, arguments):
                call.elsewhere = True
                call.interrupt()
                return
            await anyio.sleep(_MOMENT_S)

    async def _handed_back(
        self,
        session: ServerSession,
        params: types.CallToolRequestParams,
        caller: CallContext,
        key: tuple[str, str],
        modern: bool,
    ) -> types.CallToolResult | types.InputRequiredResult:
        """The answer to a call the lab gave an earlier job of its session that waits for approval.

        The call is asked once more under the same request id, without an
        approver and without waiting: the lab hands back the job it gave that
        id and starts nothing (were the first attempt interrupted before the
        lab took it in, this is that request, and without an approver it can
        only wait for the console or be refused).  If the question about the
        job is with this session's client it is put again, as for a retry of
        the very same call; otherwise the job is reported as it is.
        """
        arguments: Any = params.arguments
        if params.name in _WAITING_TOOLS and isinstance(arguments, Mapping):
            arguments = {**arguments, "wait_s": 0}
        again = await self._attend(
            _Call(params.arguments),
            session,
            functools.partial(self._toolset.call, params.name, arguments, caller.replace(approver=None)),
        )
        return self._reask(again, caller, key, modern)

    def _reask(
        self, result: ToolResult, caller: CallContext, key: tuple[str, str], modern: bool
    ) -> types.CallToolResult | types.InputRequiredResult:
        """A call the lab answered with an earlier job: that job's open question, or the job as it is.

        The question is put again only if it is with this session's client
        and still open; a decision that lies elsewhere is not waited for.
        """
        job_id = result.data.get("job_id")
        if isinstance(job_id, str):
            with contextlib.suppress(LabmuxError):
                if self._lab.jobs.get(job_id).state is JobState.PENDING_APPROVAL:
                    self._note_pending(key, job_id)
            asked = next((p for p in self._parked.values() if p.job == job_id), None)
            if (
                modern
                and asked is not None
                and asked.session == caller.session_id
                and not asked.answer.done()
            ):
                return self._question(asked)
        return self._result(result)

    async def _attend(
        self,
        call: _Call,
        session: ServerSession,
        work: Callable[[], Awaitable[_T]],
        watch: Callable[[], Coroutine[Any, Any, None]] | None = None,
    ) -> _T:
        """Run ``work`` while the progress of the call's jobs is forwarded to the client.

        The listener, the forwarding task and the ``watch`` task end with
        ``work``, however it ends - nothing is sent for a call that has been
        answered, and nothing is left on the lab's event bus.
        """
        remove = self._lab.events.add_listener(call.on_event)
        token = _current_call.set(call)
        outcome: list[_T] = []
        try:
            async with anyio.create_task_group() as group:
                group.start_soon(call.pump, session)
                if watch is not None:
                    group.start_soon(watch)
                try:
                    outcome.append(await work())
                finally:
                    group.cancel_scope.cancel()
        finally:
            _current_call.reset(token)
            remove()
        return outcome[0]

    async def _follow(
        self, job_id: str, caller: CallContext, *, wait_s: float, settle_s: float
    ) -> ToolResult:
        """What became of ``job_id``, in the toolset's own words.

        ``get_job`` can read a job and wait for it; it cannot create or start
        one.  That is the point: reporting on a request after the question of
        its approval was dealt with must never be a way to run it.

        :param settle_s: how long to give the lab to act on a decision that
            is on its way to it, so that the report is not a moment too early.
        """
        with contextlib.suppress(LabmuxError):  # a job the lab no longer knows: get_job says so
            job = self._lab.jobs.get(job_id)
            if settle_s > 0:
                await job.wait_decided(settle_s)
            if job.state is JobState.PENDING_APPROVAL:
                # It waits for somebody else's decision; this call does not wait with it.
                wait_s = 0.0
        return await self._toolset.call(
            "get_job", {"job_id": job_id, "wait_s": wait_s}, caller.replace(approver=None)
        )

    def _wait_s(self, arguments: object) -> float:
        """The wait the caller asked for, as far as the toolset allows one."""
        value = arguments.get("wait_s") if isinstance(arguments, Mapping) else None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return self._toolset.default_wait_s
        if not 0 <= value <= self._toolset.max_wait_s:
            return self._toolset.default_wait_s
        return float(value)

    def _console_address(self) -> str | None:
        """The operator console's address as people open it, if it is known (and plain)."""
        url: object = self._console_url
        if callable(url):
            try:
                url = url()
            except Exception:  # the caller's function: no address is better than no answer
                log.exception("console_url could not be worked out")
                return None
        return url if isinstance(url, str) and _plain_url(url) else None

    def _result(self, result: ToolResult) -> types.CallToolResult:
        console_url = self._console_address()
        if (
            console_url is not None
            and result.data.get("status") == "pending_approval"
            and self._lab.approvals.channels
        ):
            # The request waits for the operator console: say where that is.
            result = ToolResult({**result.data, "console_url": console_url}, result.is_error)
        blocks = [types.TextContent(type="text", text=result.text)]
        alert = _stop_alert(result.data)
        if alert:
            blocks.append(types.TextContent(type="text", text=alert))
        return types.CallToolResult(
            content=list(blocks), structured_content=result.data, is_error=result.is_error
        )

    # -- asking a human ---------------------------------------------------

    def _patience(self, request: ApprovalRequest) -> float:
        """How long a question may stay with the client."""
        limit = request.expires_at - time.time() + _EXPIRY_GRACE_S
        if self._confirm_timeout_s is not None:
            limit = min(limit, self._confirm_timeout_s)
        return max(0.0, limit)

    async def _ask(
        self,
        call: _Call,
        session: ServerSession,
        request_id: types.RequestId | None,
        who: str,
        request: ApprovalRequest,
    ) -> ApprovalDecision | None:
        """Approver of the handshake era: put the question to the client and wait.

        Runs in a task of the approval broker, which cancels it when the
        request is decided elsewhere, expires or is withdrawn - that
        cancellation passes through here untouched.
        """
        call.asked = True
        decision: ApprovalDecision | None = None
        if not call.closed:
            with anyio.move_on_after(self._patience(request)) as scope:
                call.asking = scope
                try:
                    answer = await session.elicit_form(
                        request.render(), _form(), related_request_id=request_id
                    )
                    decision = _decision(answer, who)
                except (MCPError, ValidationError) as exc:
                    # The client refused the question, or answered with something else.
                    log.warning(
                        "the client could not put %s to its user (%s)", request.id, type(exc).__name__
                    )
                except Exception:
                    log.exception("asking the client about %s failed", request.id)
                finally:
                    call.asking = None
        if decision is None:
            # No answer will come from here.  If a console is attached the lab
            # keeps the request open for it; this call does not wait that out.
            call.give_up(request.job_id)
        return decision

    async def _park(
        self, call: _Call, connection: str, caller: CallContext, request: ApprovalRequest
    ) -> ApprovalDecision | None:
        """Approver of 2026-07-28: keep the approval pending while the client asks its user.

        Parking is all that happens in the first round.  The broker goes on
        waiting on this coroutine; the handler is taken out of its wait and
        returns the question.  Whatever ends the wait - an answer, the time
        allowed for one, the broker cancelling because the request was decided
        elsewhere or withdrawn - the entry is gone afterwards, and with it any
        way to answer.
        """
        call.asked = True
        job, session, asked_as = request.job_id, caller.session_id, caller.request_id
        if call.closed or call.parked is not None or job is None or session is None or asked_as is None:
            call.give_up(job)
            return None
        answer: asyncio.Future[ApprovalDecision | None] = asyncio.get_running_loop().create_future()
        parked = _Parked(request, job, connection, session, asked_as, answer)
        self._parked[request.id] = parked
        call.parked = parked
        call.interrupt()
        try:
            async with asyncio.timeout(self._patience(request)):
                return await answer
        except TimeoutError:
            return None
        finally:
            self._parked.pop(request.id, None)

    def _question(self, parked: _Parked) -> types.InputRequiredResult:
        request = parked.request
        state = _State(request.id, parked.job, parked.session, parked.asked_as)
        return types.InputRequiredResult(
            input_requests={
                _QUESTION: types.ElicitRequest(
                    params=types.ElicitRequestFormParams(
                        # The lab's own rendering: the exact call, units, risk, reasons, checks.
                        message=request.render(),
                        requested_schema=_form(),
                    )
                )
            },
            # Sealed by the SDK's RequestStateBoundary and bound to this tool and
            # these arguments; what arrives back here is what was written here.
            request_state=state.dump(),
        )

    async def _second_round(
        self,
        ctx: ServerRequestContext[_Connection],
        params: types.CallToolRequestParams,
        caller: CallContext,
        who: str,
    ) -> types.CallToolResult:
        """The call again, with the answer: deliver it, then report the job.

        The answer goes to the approval the state names, if that approval is
        still parked for this session.  If it is not - it expired, the console
        was quicker, the job was cancelled - the answer changes nothing.  In
        both cases the result is the job as it is.
        """
        state = _State.load(params.request_state or "")
        if state is None or state.session != caller.session_id:
            log.warning("a second round came with state that is not this session's; it was refused")
            raise MCPError(types.INVALID_PARAMS, _INVALID_STATE, data={"reason": "invalid_request_state"})
        caller = caller.replace(request_id=state.request)
        # The same question can be answered by two calls at almost the same time
        # (it is put again to a client that asks again).  The second of them finds
        # the approval answered, or just gone, while the job has yet to move: it
        # gives the lab a moment before it reports, or it would report too early.
        settle_s = _MOMENT_S
        parked = self._parked.get(state.approval)
        if parked is not None and parked.session == state.session and parked.job == state.job:
            decided = True
            if not parked.answer.done():
                answer = (params.input_responses or {}).get(_QUESTION)
                decision = _decision(answer, who) if isinstance(answer, types.ElicitResult) else None
                parked.answer.set_result(decision)
                # A decision is acted on at once.  Without one the request waits for
                # the console - or, for want of a console, is refused at once.
                decided = decision is not None or not self._lab.approvals.channels
            settle_s = _SETTLE_S if decided else 0.0
        call = _Call({"job_id": state.job})
        follow = functools.partial(
            self._follow, state.job, caller, wait_s=self._wait_s(params.arguments), settle_s=settle_s
        )
        return self._result(await self._attend(call, ctx.session, follow))


# -- public API ----------------------------------------------------------------------------------


def _plain_url(value: object) -> bool:
    """Whether ``value`` is a plain http(s) address that can be shown to a model and a person."""
    if not (isinstance(value, str) and len(value) <= _URL_LIMIT and value.isprintable() and " " not in value):
        return False
    try:
        parts = urllib.parse.urlsplit(value)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def _check_options(actor: object, console_url: object, confirm_timeout_s: object) -> None:
    if not isinstance(actor, str) or not _ACTOR_RE.fullmatch(actor):
        raise ConfigurationError(
            "the actor prefix of the MCP server is not a short plain name",
            hint="Use up to 40 letters, digits, '.', '_' or '-', for example 'mcp'.",
        )
    # A function is asked for the address when it is needed (a console on a port chosen at start).
    if console_url is not None and not callable(console_url) and not _plain_url(console_url):
        raise ConfigurationError(
            "console_url is not a plain http(s) address",
            hint="Give the address of the operator console as people open it, "
            "for example http://127.0.0.1:8765/ - or leave it out.",
        )
    if confirm_timeout_s is not None and (
        isinstance(confirm_timeout_s, bool)
        or not isinstance(confirm_timeout_s, (int, float))
        or not math.isfinite(confirm_timeout_s)
        or confirm_timeout_s <= 0
    ):
        raise ConfigurationError(
            "confirm_timeout_s must be a positive number of seconds",
            hint="Leave it out to give a client's dialog as long as the lab's approval_timeout_s.",
        )


def build_server(
    toolset: Toolset,
    *,
    actor: str = "mcp",
    console_url: _ConsoleUrl = None,
    confirm_timeout_s: float | None = None,
) -> Server[Any]:
    """Build the MCP server for ``toolset``.  It serves nothing until it is run.

    One tool per :class:`~labmux.tools.ToolSpec`; the server's instructions
    are ``toolset.instructions()``.  The returned ``mcp.server.Server`` works
    on every transport and both protocol eras; :func:`run_stdio` and
    :func:`http_app` are the usual ways to run it.

    Every call reaches the lab as ``CallContext(actor="<actor>:<client name>",
    source="mcp", session_id=<one per connection>, approver_trust="client")``.
    The trust level is not an option: a dialog in a third-party client can
    approve what the lab's ``client_approval_max_risk`` allows and no more.

    :param actor: prefix of the actor name recorded for every request.
    :param console_url: address of the operator console.  Added to results
        about a request that waits for approval there, so that the model can
        tell the user where to go.  Or a function that returns it (``None``
        while it is not known), asked each time: for a console whose port is
        chosen when it starts.
    :param confirm_timeout_s: how long a question may stay with the client's
        user before the client is given up on (the request then waits for the
        operator console, or fails if none is attached).  Default: as long as
        the lab's own ``approval_timeout_s``, after which nothing runs anyway.
    :raises ConfigurationError: the ``mcp`` package is missing, an option makes
        no sense, or the toolset has a tool MCP cannot carry.
    """
    _require_sdk()
    _check_options(actor, console_url, confirm_timeout_s)
    adapter = _Adapter(toolset, actor=actor, console_url=console_url, confirm_timeout_s=confirm_timeout_s)
    server: Server[_Connection] = Server(
        _SERVER_NAME,
        version=__version__,
        title="labmux",
        description="Laboratory instruments behind one safety pipeline.",
        instructions=toolset.instructions(),
        lifespan=adapter.lifespan,
        on_list_tools=adapter.list_tools,
        on_call_tool=adapter.call_tool,
        get_tool_input_schema=_no_header_schema,
    )
    server.middleware.append(_StopsAsTheyCome())
    # Seals the state of a question on its way out and verifies it on its way
    # back (2026-07-28).  The key lives and dies with this server object: a
    # question does not survive a restart, and neither does a pending approval.
    security = RequestStateSecurity.ephemeral(ttl=adapter.state_ttl_s)
    server.middleware.append(RequestStateBoundary(security, default_audience=_SERVER_NAME))
    return server


async def run_stdio(
    toolset: Toolset,
    *,
    actor: str = "mcp",
    console_url: str | None = None,
    confirm_timeout_s: float | None = None,
) -> None:
    """Serve one client on stdin/stdout until it disconnects.

    stdout belongs to the protocol.  While this runs the SDK points file
    descriptor 1 at stderr, so a stray ``print`` in a driver cannot corrupt
    the stream; anything written to stdout *before* this is called can, so
    build and start the lab quietly, and send logging to stderr (the default
    of :func:`logging.basicConfig`).

    The options are those of :func:`build_server`.  The lab is the caller's:
    start it before, close it after.
    """
    server = build_server(toolset, actor=actor, console_url=console_url, confirm_timeout_s=confirm_timeout_s)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


class McpHttpApp:
    """The Streamable HTTP endpoint as an ASGI application.

    Serve it by itself (``uvicorn.run(app, host="127.0.0.1", port=...)``) or
    mount it in a larger app.  A mounted app's own lifespan never runs, so the
    parent must run the sessions::

        @contextlib.asynccontextmanager
        async def lifespan(parent):
            async with mcp_app.lifespan():
                yield

    :attr:`server` is the ``mcp.server.Server`` behind it, :attr:`session_manager`
    the SDK object that owns the HTTP sessions.  Run exactly one worker:
    sessions, pending questions and the instruments all live in this process.
    """

    def __init__(
        self,
        server: Server[Any],
        app: Callable[[_Scope, _Receive, _Send], Awaitable[None]],
        token: str | None,
    ) -> None:
        self.server = server
        self._app = app
        # Only a digest is kept: the token cannot be read back out of this object.
        self._token_digest = None if token is None else hashlib.sha256(token.encode("ascii")).digest()

    @property
    def session_manager(self) -> StreamableHTTPSessionManager:
        return self.server.session_manager

    def lifespan(self) -> AbstractAsyncContextManager[None]:
        """Runs the HTTP sessions for as long as it is entered.  Can be entered once."""
        return self.server.session_manager.run()

    def _authorised(self, scope: _Scope) -> bool:
        if self._token_digest is None:
            # Without a token only this machine may call.  The Host check does
            # not ensure that: any program on the network can send a loopback
            # Host, and the address the server is bound to is somebody else's
            # choice (a console bound to the lab's network, say).  The peer's
            # own address is what tells; where there is none, nobody is let in.
            client = scope.get("client")
            peer = client[0] if isinstance(client, (list, tuple)) and client else None
            return isinstance(peer, str) and _is_loopback_address(peer)
        values = [value for key, value in scope.get("headers", ()) if key == b"authorization"]
        supplied: bytes = values[0] if len(values) == 1 else b""
        scheme, _, credential = supplied.partition(b" ")
        # Digests of equal length, compared in constant time.
        matches = hmac.compare_digest(hashlib.sha256(credential).digest(), self._token_digest)
        return matches and scheme.lower() == b"bearer"

    async def __call__(self, scope: _Scope, receive: _Receive, send: _Send) -> None:
        kind = scope["type"]
        if kind == "lifespan" or self._authorised(scope):
            await self._app(scope, receive, send)
        elif kind == "http":
            # No body, no reason: whoever lacks the token learns nothing here.
            # Without a token there is nothing to present, so the answer is 403.
            if self._token_digest is None:
                status, headers = 403, [(b"content-length", b"0")]
            else:
                status, headers = 401, [(b"www-authenticate", b"Bearer"), (b"content-length", b"0")]
            await send({"type": "http.response.start", "status": status, "headers": headers})
            await send({"type": "http.response.body", "body": b""})
        elif kind == "websocket":
            await send({"type": "websocket.close", "code": 1008})


def _host_list(value: object, what: str, pattern: re.Pattern[str], example: str) -> list[str]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ConfigurationError(
            f"{what} must be a list of entries, not a single value", hint=f"For example: [{example!r}]."
        )
    entries = list(value)
    for entry in entries:
        if not isinstance(entry, str) or not pattern.fullmatch(entry):
            raise ConfigurationError(
                f"{what} has an entry that is not understood: {str(entry)[:80]!r}",
                hint=f"Write entries like {example!r}: an exact name, optionally with a port, "
                "or ':*' for any port. Paths and other wildcards are not matched.",
            )
    return entries


def _is_loopback_address(address: str) -> bool:
    """Whether a peer address (as an ASGI server reports it) is this machine."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    mapped = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) else None
    return ip.is_loopback or (mapped is not None and mapped.is_loopback)


def _is_loopback(host: str) -> bool:
    name = host.rsplit(":", 1)[0] if re.search(r":(\*|[0-9]+)$", host) else host
    name = name.strip("[]")
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def http_app(
    toolset: Toolset,
    *,
    token: str | None,
    allowed_hosts: Sequence[str] = _LOOPBACK_HOSTS,
    allowed_origins: Sequence[str] = (),
    path: str = "/mcp",
    actor: str = "mcp",
    console_url: _ConsoleUrl = None,
    confirm_timeout_s: float | None = None,
) -> McpHttpApp:
    """Build the Streamable HTTP endpoint for ``toolset``.

    This binds nothing: whoever runs the returned app chooses the address.
    Bind ``127.0.0.1`` unless the lab's network is meant to reach it - and
    then always with a token: the ``Host`` check below stops a web page from
    reaching the server through the operator's browser, it does not stop a
    program on the network, which can send any ``Host`` it likes.

    :param token: bearer token every request must carry (``Authorization:
        Bearer <token>``).  It has no default on purpose.  ``None`` serves
        without one and is accepted only while every allowed host is a
        loopback name; such an app then answers only peers on this machine
        (a loopback address), whatever address it is served on, and refuses
        everybody else with 403.  Generate one with ``secrets.token_urlsafe(32)``, keep
        it out of URLs and out of files that get committed.
    :param allowed_hosts: accepted ``Host`` headers (``name:port``, or
        ``name:*`` for any port); anything else is answered 421.  Loopback
        names by default.
    :param allowed_origins: accepted ``Origin`` headers; a request that
        carries any other is answered 403.  Empty by default: programs send no
        ``Origin``, browsers always do, and no web page has business here.
    :param path: where the endpoint is served.
    :raises ConfigurationError: as :func:`build_server`; also for a token that
        is none, and for host or origin entries that would not match what they
        seem to.

    The other options are those of :func:`build_server`.
    """
    _require_sdk()
    hosts = _host_list(allowed_hosts, "allowed_hosts", _HOST_RE, "127.0.0.1:*")
    origins = _host_list(allowed_origins, "allowed_origins", _ORIGIN_RE, "http://lab-pc.local:*")
    if not hosts:
        raise ConfigurationError(
            "allowed_hosts is empty, so every request would be refused",
            hint="Leave it out to accept the loopback names, or list the names clients use.",
        )
    if not isinstance(path, str) or not path.startswith("/") or not path.isprintable() or " " in path:
        raise ConfigurationError(
            "the path of the MCP endpoint must start with '/'", hint="For example '/mcp'."
        )
    if token is None:
        if not all(_is_loopback(host) for host in hosts):
            raise ConfigurationError(
                "an MCP server that answers to names other than loopback needs a token",
                hint="Pass token=secrets.token_urlsafe(32) and give the same token to the client, "
                "or keep allowed_hosts to the loopback names.",
            )
    elif (
        not isinstance(token, str)
        or len(token) < _MIN_TOKEN_CHARS
        or not all(33 <= ord(char) <= 126 for char in token)
    ):
        raise ConfigurationError(
            f"the token is not usable: it needs at least {_MIN_TOKEN_CHARS} printable ASCII characters "
            "without spaces",
            hint="Generate one with: python -c 'import secrets; print(secrets.token_urlsafe(32))'",
        )
    server = build_server(toolset, actor=actor, console_url=console_url, confirm_timeout_s=confirm_timeout_s)
    app = server.streamable_http_app(
        streamable_http_path=path,
        # Both stay off: either one takes away the handshake era's way to ask
        # the user, and changes when a client's cancellation reaches a handler.
        json_response=False,
        stateless_http=False,
        # Always explicit: left to the SDK, the checks are silently off for any
        # host argument that is not a loopback address.
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=origins
        ),
    )
    return McpHttpApp(server, app, token)
