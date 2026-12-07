"""Short-term memory of what was asked: the basis for three protections.

* **Idempotency.**  A request carrying a ``request_id`` that was seen before
  returns the first request's job instead of acting twice.  The same id with
  a *different* request is a conflict, not a replay.  The key is reserved
  before the request is checked (:meth:`RequestHistory.reserve`), so that a
  retry that overlaps with the first attempt - both still being checked -
  waits for it and gets the same job, or the same refusal, instead of acting
  a second time.  A ``request_id`` is remembered for ``request_id_ttl_s``
  (an hour by default); after that it may be used again.
* **Duplicate detection.**  An identical action from the same session while
  the first is still running, or shortly after it ended, is noticed (see
  :class:`labmux.safety.rules.RepeatRule`).
* **Denial cool-down.**  What a human just declined is remembered per
  session, device and command - not per exact request - so that it is not put
  to them again a moment later with another value or in another wrapping.

Nothing here is persisted: the memory covers the running process only.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from labmux.context import CallContext
from labmux.errors import InvalidParametersError, LabmuxError
from labmux.schema import value_excerpt

if TYPE_CHECKING:
    from labmux.jobs import Job

__all__ = ["Earlier", "RequestHistory", "fingerprint"]


#: Containers below this depth are not followed (a request that deep is refused
#: by validation; its fingerprint, taken before that, must not exhaust the stack).
_MAX_DEPTH = 64


def _normalise(value: Any, _depth: int = 0) -> Any:
    """Make ``300`` and ``300.0`` the same thing, recursively (64 levels deep)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, (Mapping, list, tuple)) and _depth >= _MAX_DEPTH:
        return "(nested too deeply)"
    if isinstance(value, Mapping):
        return {str(k): _normalise(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalise(v, _depth + 1) for v in value]
    return value


def fingerprint(*parts: Any) -> str:
    """A stable digest of a request's content."""
    text = json.dumps(_normalise(list(parts)), sort_keys=True, separators=(",", ":"), default=repr)
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class Earlier:
    """An identical action that ran a moment ago, or is running still."""

    job_id: str
    #: Seconds since it ended; ``None`` while it has not ended (it waits, or it runs).
    ended_s_ago: float | None
    #: Whether it completed normally.  After a failure or an interruption the
    #: instrument may or may not have acted.
    completed: bool

    def describe(self) -> str:
        if self.ended_s_ago is None:
            return f"identical to {self.job_id}, which has not finished yet"
        if self.completed:
            return f"identical to {self.job_id}, which finished {self.ended_s_ago:.0f} s ago"
        return (
            f"identical to {self.job_id}, which did not complete {self.ended_s_ago:.0f} s ago "
            "(the instrument may or may not have acted)"
        )


@dataclass
class _Action:
    job_id: str
    started: float
    finished: float | None = None
    completed: bool = False


class RequestHistory:
    """Recent requests, per session.  All methods are synchronous and cheap.

    :param request_id_ttl_s: how long a ``request_id`` is remembered.
    """

    def __init__(self, *, keep: int = 2000, request_id_ttl_s: float = 3600.0) -> None:
        self._keep = keep
        self.request_id_ttl_s = request_id_ttl_s
        #: (owner, request id) -> (content, job, when it was remembered).
        self._requests: OrderedDict[tuple[str, str], tuple[str, Job, float]] = OrderedDict()
        #: (owner, request id) -> (content, outcome to come): requests being checked right now.
        self._inflight: dict[tuple[str, str], tuple[str, asyncio.Future[Job | LabmuxError | None]]] = {}
        self._actions: OrderedDict[str, _Action] = OrderedDict()
        #: (owner, device id, command) -> (when, who declined).
        self._declined: OrderedDict[tuple[str, str, str], tuple[float, str]] = OrderedDict()

    @staticmethod
    def owner(ctx: CallContext) -> str:
        """Whose requests are compared with each other: the session, else the actor.

        The two are kept apart - ``"session:<id>"``, ``"actor:<name>"`` - so
        that a caller without a session whose actor name is spelled like
        another caller's session id is not taken for that session: it does
        not cancel that session's jobs, share its budgets or end its
        cool-downs.  Everything that keys on the owner (jobs' ``session``,
        the budgets, the refusal brake, request ids, repeats and denials)
        uses this one spelling.
        """
        return f"session:{ctx.session_id}" if ctx.session_id else f"actor:{ctx.actor}"

    def key(self, ctx: CallContext, *parts: Any) -> str:
        """Identity of a request for duplicate detection (same session, same content)."""
        return fingerprint(self.owner(ctx), *parts)

    def _trim(self, table: OrderedDict[Any, Any]) -> None:
        while len(table) > self._keep:
            table.popitem(last=False)

    # -- idempotency ------------------------------------------------------

    def recall(self, ctx: CallContext, content: str) -> Job | None:
        """The job of an earlier request with the same ``request_id``, if any.

        A ``request_id`` older than ``request_id_ttl_s`` is forgotten.

        :param content: :func:`fingerprint` of the request as it was given.
        :raises InvalidParametersError: the id was used for a different request.
        """
        if not ctx.request_id:
            return None
        key = (self.owner(ctx), ctx.request_id)
        entry = self._requests.get(key)
        if entry is None:
            return None
        seen, job, at = entry
        if time.monotonic() - at > self.request_id_ttl_s:
            del self._requests[key]
            return None
        if seen != content:
            raise self._conflict(ctx, job.id)
        return job

    def remember(self, ctx: CallContext, content: str, job: Job) -> None:
        if not ctx.request_id:
            return
        key = (self.owner(ctx), ctx.request_id)
        self._requests.pop(key, None)
        self._requests[key] = (content, job, time.monotonic())
        self._trim(self._requests)

    def reserve(
        self, ctx: CallContext, content: str
    ) -> Job | asyncio.Future[Job | LabmuxError | None] | None:
        """Claim the ``request_id`` of a request before anything about it is checked.

        Returns ``None`` if the caller now holds the reservation (or the
        request has no ``request_id``): it must end it with :meth:`resolve`
        as soon as its job exists, or with :meth:`release` if the request is
        refused or given up.  Returns the job if an earlier request with this
        id and content has one (a replay), and a future if such a request is
        being checked right now: its holder will resolve it to the job, the
        refusal, or ``None`` (gone without either: claim again).

        :raises InvalidParametersError: the id is in use for a different request.
        """
        if not ctx.request_id:
            return None
        key = (self.owner(ctx), ctx.request_id)
        flying = self._inflight.get(key)
        if flying is not None:
            seen, future = flying
            if seen != content:
                raise self._conflict(ctx, None)
            return future
        earlier = self.recall(ctx, content)
        if earlier is not None:
            return earlier
        self._inflight[key] = (content, asyncio.get_running_loop().create_future())
        return None

    def resolve(self, ctx: CallContext, content: str, job: Job) -> None:
        """The reserved request has its job: remember it, and hand it to whoever waits."""
        if not ctx.request_id:
            return
        self.remember(ctx, content, job)
        self._settle(ctx, job)

    def release(self, ctx: CallContext, error: LabmuxError | None) -> None:
        """The reserved request was refused (``error``) or given up (``None``): forget the reservation."""
        if ctx.request_id:
            self._settle(ctx, error)

    def _settle(self, ctx: CallContext, outcome: Job | LabmuxError | None) -> None:
        flying = self._inflight.pop((self.owner(ctx), ctx.request_id or ""), None)
        if flying is not None and not flying[1].done():
            flying[1].set_result(outcome)

    def _conflict(self, ctx: CallContext, job_id: str | None) -> InvalidParametersError:
        which = f" ({job_id})" if job_id else ", which is still being checked"
        return InvalidParametersError(
            f"request_id {value_excerpt(ctx.request_id)} was already used for a different request{which}",
            hint="Use a new request_id for a new request; reuse one only to retry the very same request.",
            details={"job_id": job_id, "request_id": ctx.request_id},
        )

    # -- duplicates -------------------------------------------------------

    def started(self, key: str, job_id: str) -> None:
        self._actions.pop(key, None)
        self._actions[key] = _Action(job_id, time.monotonic())
        self._trim(self._actions)

    def finished(self, key: str, job_id: str, completed: bool) -> None:
        """The action of ``job_id`` has ended; the first report counts."""
        action = self._actions.get(key)
        if action is not None and action.job_id == job_id and action.finished is None:
            action.finished = time.monotonic()
            action.completed = completed

    def forget(self, key: str, job_id: str) -> None:
        """The job of ``job_id`` ended without starting: it did nothing that a repeat would do again."""
        action = self._actions.get(key)
        if action is not None and action.job_id == job_id:
            del self._actions[key]

    def repeated(self, key: str, window_s: float) -> Earlier | None:
        """The identical action that is running or ended within ``window_s``, if any."""
        if window_s <= 0:
            return None
        action = self._actions.get(key)
        if action is None:
            return None
        if action.finished is None:  # waiting, or running
            return Earlier(action.job_id, None, False)
        ago = time.monotonic() - action.finished
        return Earlier(action.job_id, ago, action.completed) if ago <= window_s else None

    # -- denials ----------------------------------------------------------

    def decline(self, ctx: CallContext, commands: Iterable[tuple[str, str]], who: str) -> None:
        """Remember that ``who`` said no to these ``(device id, command)`` pairs of this session.

        The memory is keyed on the command, not on its parameters: a "no" to
        mixing at 1500 rpm is not an invitation to ask about 1499.
        """
        now = time.monotonic()
        owner = self.owner(ctx)
        for device_id, command in commands:
            entry = (owner, device_id, command)
            self._declined.pop(entry, None)
            self._declined[entry] = (now, who)
        self._trim(self._declined)

    def declined(
        self, ctx: CallContext, device_id: str, command: str, cooldown_s: float
    ) -> tuple[float, str] | None:
        """``(seconds ago, who)`` if a human declined this command of this session within the cool-down."""
        if cooldown_s <= 0:
            return None
        entry = self._declined.get((self.owner(ctx), device_id, command))
        if entry is None:
            return None
        at, who = entry
        ago = time.monotonic() - at
        return (ago, who) if ago <= cooldown_s else None
