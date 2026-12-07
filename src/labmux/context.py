"""Who is asking: the context that travels with every request."""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from labmux.safety.approval import ApprovalDecision, ApprovalRequest

__all__ = ["Approver", "CallContext"]

#: An interactive approval channel bound to one caller - a terminal prompt, a
#: dialog in a web page, an MCP elicitation.  It is shown the request and
#: returns the human's decision, or ``None`` if it cannot obtain one (the
#: request then stays open for other channels, such as the operator console).
Approver = Callable[["ApprovalRequest"], Awaitable["ApprovalDecision | None"]]


@dataclass(frozen=True)
class CallContext:
    """Identifies the origin of a request for the safety pipeline and the audit log."""

    #: Who or what is asking, e.g. ``"model:claude-opus-5-5"``, ``"operator:kim"``,
    #: ``"script:nightly_qc"``.  Free text; recorded verbatim in the audit log.
    actor: str = "local"
    #: The front end the request came through: ``api``, ``chat``, ``web``, ``mcp``.
    source: str = "api"
    session_id: str | None = None
    #: Idempotency key.  A second request with the same key returns the first
    #: request's job instead of acting twice (use the model's tool-call id).
    request_id: str | None = None
    #: The interactive approval channel of this caller, if it has one.
    approver: Approver | None = None
    #: How far :attr:`approver` can be trusted to put the question to a human.
    #: ``"client"`` (the default): a third-party program relays the question
    #: (an MCP client's elicitation dialog); labmux cannot verify that a
    #: person answered, so the safety policy caps the risk such a channel may
    #: approve.  ``"operator"``: a labmux-controlled prompt answered by an
    #: authenticated person (labmux's own terminal chat, its web console).
    #: Least privilege is the default on purpose: a front end has to say
    #: ``"operator"`` explicitly, and only labmux's own operator-facing code
    #: should.
    approver_trust: Literal["operator", "client"] = "client"
    #: ``True`` when the request comes from a person at labmux's own
    #: operator-facing front end (its console, its command line) - not from a
    #: model, and not from a program relaying for one.  An operator may cancel
    #: any job; everybody else only the jobs of their own session.  Set only
    #: by labmux's own operator-facing code.
    operator: bool = False

    def replace(self, **changes: object) -> CallContext:
        return dataclasses.replace(self, **changes)  # type: ignore[arg-type]
