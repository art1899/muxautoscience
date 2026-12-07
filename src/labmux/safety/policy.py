"""The safety policy: a lab's own rules, loaded from the ``safety:`` section of its configuration."""

from __future__ import annotations

import fnmatch
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, PlainSerializer, model_validator

from labmux.errors import ConfigurationError
from labmux.model import Risk

__all__ = [
    "Bound",
    "Condition",
    "Deny",
    "Interlock",
    "Match",
    "RiskLevel",
    "RuleRef",
    "SafetyPolicy",
    "StandingApproval",
]


def _parse_risk(value: Any) -> Any:
    if not isinstance(value, (str, int)):
        return value
    try:
        return Risk.parse(value)
    except ConfigurationError as exc:
        # pydantic reports ValueErrors with the location of the offending field
        raise ValueError(f"{exc.message}; {exc.hint}" if exc.hint else exc.message) from None


def _parse_threshold(value: Any) -> Any:
    if value is None or (isinstance(value, str) and value.strip().lower() in ("never", "none", "off")):
        return None
    return _parse_risk(value)


#: A risk level that reads and writes as ``safe`` / ``low`` / ``moderate`` / ``high``.
RiskLevel = Annotated[
    Risk,
    BeforeValidator(_parse_risk),
    PlainSerializer(lambda risk: risk.label, return_type=str),
]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Match(_Model):
    """Selects commands by device id and command name; both accept ``*`` wildcards."""

    device: str = "*"
    command: str = "*"

    def matches(self, device_id: str, command: str) -> bool:
        return fnmatch.fnmatchcase(device_id, self.device) and fnmatch.fnmatchcase(command, self.command)

    def __str__(self) -> str:
        return f"{self.device}.{self.command}"


class Bound(_Model):
    """The values of one parameter that a standing approval covers."""

    min: float | None = None
    max: float | None = None
    allowed: list[Any] | None = None

    def covers(self, value: Any) -> bool:
        if self.allowed is not None and value not in self.allowed:
            return False
        if self.min is None and self.max is None:
            return True
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        # Written so that NaN is never covered.
        if self.min is not None and not value >= self.min:
            return False
        return self.max is None or value <= self.max


class StandingApproval(Match):
    """A human's advance approval: matching commands run without asking each time.

    ::

        allow:
          - device: shaker_1
            command: start_shaking
            params: {speed_rpm: {max: 600}}     # only up to 600 rpm
            reason: routine mixing, validated SOP-12
            expires: 2027-01-31

    ``device`` and ``command`` must both be written out - as ``"*"`` if the
    approval is really meant for all of them; a lab reports such a catch-all
    with what it covers.  A standing approval is scoped on purpose: it covers
    requests up to
    ``max_risk`` only (so approving "set the temperature" in advance never
    covers a request escalated to high risk by its parameters), only within
    its parameter bounds, and only until it expires.  Commands marked
    ``always_confirm`` are never covered.  A high-risk standing approval must
    carry an expiry date.
    """

    max_risk: RiskLevel = Risk.MODERATE
    #: ``{parameter: {min, max, allowed}}``: the approval applies only while
    #: every listed parameter is given and within its bound.
    params: dict[str, Bound] = Field(default_factory=dict)
    #: Why this is acceptable; shown in the audit log next to each use.
    reason: str = ""
    #: The approval lapses at this time (ISO 8601).  Omit for no expiry.
    expires: datetime | None = None

    @model_validator(mode="after")
    def _names_what_it_covers(self) -> StandingApproval:
        # An entry with only a reason would approve everything on every device.
        missing = [name for name in ("device", "command") if name not in self.model_fields_set]
        if missing:
            raise ValueError(
                "a standing approval must name its device and its command "
                f'({" and ".join(missing)} missing); write "*" if it is really meant for all of them'
            )
        return self

    @model_validator(mode="after")
    def _high_risk_needs_expiry(self) -> StandingApproval:
        if self.max_risk >= Risk.HIGH and self.expires is None:
            raise ValueError(
                "a standing approval for high-risk commands needs an 'expires' date: "
                "nobody should pre-approve hazardous actions forever"
            )
        return self

    def active(self, now: datetime | None = None) -> bool:
        if self.expires is None:
            return True
        expires = self.expires if self.expires.tzinfo else self.expires.replace(tzinfo=UTC)
        return (now or datetime.now(UTC)) < expires

    def covers(self, params: Mapping[str, Any]) -> bool:
        return all(
            name in params and params[name] is not None and bound.covers(params[name])
            for name, bound in self.params.items()
        )

    def __str__(self) -> str:
        bounds = "".join(
            f" [{name}: "
            + ", ".join(f"{k}={v}" for k, v in bound.model_dump(exclude_none=True).items())
            + "]"
            for name, bound in self.params.items()
        )
        return f"{self.device}.{self.command}{bounds}"


class Deny(Match):
    """Matching commands are refused outright, whatever their risk."""

    reason: str = ""


class Condition(_Model):
    """A check on one property of one device."""

    device: str
    property: str
    equals: Any = None
    above: float | None = None
    below: float | None = None

    @model_validator(mode="after")
    def _one_operator(self) -> Condition:
        given = sum(x is not None for x in (self.equals, self.above, self.below))
        if given != 1:
            raise ValueError("a condition needs exactly one of: equals, above, below")
        return self

    def holds(self, value: Any) -> bool:
        if self.equals is not None:
            return bool(value == self.equals)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        if self.above is not None:
            return value > self.above
        assert self.below is not None
        return value < self.below

    def __str__(self) -> str:
        if self.equals is not None:
            return f"{self.device}.{self.property} == {self.equals!r}"
        if self.above is not None:
            return f"{self.device}.{self.property} > {self.above}"
        return f"{self.device}.{self.property} < {self.below}"


class Interlock(_Model):
    """Refuse matching commands unless a property of some device has the required value.

    ::

        interlocks:
          - when: {device: arm_1, command: "move_*"}
            require: {device: centrifuge_1, property: lid_open, equals: false}
            message: The arm may only move while the centrifuge lid is closed.

    This is a *software* interlock: a convenience that catches mistakes early.
    It is never a substitute for the instrument's own hardware interlocks.

    The condition is checked when the command is requested and once more at
    the moment it starts, when the lab holds the device that is about to act
    (``when``) - a request may have waited, and what was true when it was
    made can be gone.  The device the condition is read from (``require``) is
    not held: its state can still change while the command runs.  The lid can
    be opened while the arm is moving.
    """

    when: Match
    require: Condition
    message: str = ""


class RuleRef(_Model):
    """A custom safety rule to add to the pipeline.

    ::

        safety:
          rules:
            - use: working_hours            # a registered name, or 'package.module:Class'
              options: {start: "08:00", end: "18:00"}
    """

    use: str
    options: dict[str, Any] = Field(default_factory=dict)


class SafetyPolicy(_Model):
    """How cautious this lab is.  The defaults are deliberately conservative."""

    #: Requests at or above this risk need a human's approval.
    #: ``never`` disables approvals - only sensible for a fully simulated lab.
    confirm_at: Annotated[Risk | None, BeforeValidator(_parse_threshold)] = Risk.MODERATE
    #: Apply the approval rules to simulated devices too.  On by default so
    #: that a simulated run behaves exactly like the real one will.
    confirm_simulated: bool = True
    #: Highest risk that may be approved through a *client-attested* channel,
    #: i.e. a dialog shown by a third-party program such as an MCP client,
    #: where labmux cannot verify that a person answered.  Requests above it
    #: need a labmux-controlled channel (its terminal chat or web console).
    #: ``never`` accepts no client-attested approvals at all.
    client_approval_max_risk: Annotated[Risk | None, BeforeValidator(_parse_threshold)] = Risk.MODERATE
    #: Ask a human before every action on a real device whose driver is still
    #: ``experimental`` (never verified on real hardware), whatever its risk
    #: level.  Standing approvals can cover such commands once a lab trusts
    #: the driver; set to ``false`` to switch the extra caution off entirely.
    supervise_experimental: bool = True
    #: A repeat of an identical, non-idempotent action from the same session,
    #: while the first is running or within this many seconds of its end, is
    #: put to a human even where a standing approval would cover it - a retry
    #: that acts twice is a classic failure of language-model agents.
    #: ``0`` disables.
    duplicate_window_s: float = Field(default=60.0, ge=0)
    #: After a human declines a request, every request of the same session
    #: for the same command on the same device - with whatever parameters,
    #: alone or as a step of a protocol - is refused without asking again for
    #: this many seconds, so that a model cannot wear a person down by
    #: repeating or rephrasing itself.  ``0`` disables.
    denial_cooldown_s: float = Field(default=60.0, ge=0)
    #: How long to wait for an answer before treating silence as "no".
    approval_timeout_s: float = Field(default=300.0, gt=0)
    #: How long an approval is good for.  Time is part of what a person
    #: approves: a "yes" given now is not a "yes" to whatever is on the
    #: instrument tomorrow.  A protocol in which a step that needs approval
    #: cannot start within this time after the plan was approved - the fixed
    #: waits before it add up to more - is refused when it is validated; the
    #: requester is told to split it, so that approval is asked when it is
    #: needed.  If conditions (``wait_until``) make the waits before such a
    #: step take longer than this when the plan runs, the step is not started
    #: (``approval_unavailable``).
    approval_valid_for_s: float = Field(default=3600.0, gt=0)
    #: Longest time the waits of one protocol may take: its fixed waits plus
    #: the time limits of its conditions (``wait_until``).  A longer plan is
    #: refused when it is validated.
    max_protocol_duration_s: float = Field(default=86_400.0, gt=0)
    allow: list[StandingApproval] = Field(default_factory=list)
    deny: list[Deny] = Field(default_factory=list)
    interlocks: list[Interlock] = Field(default_factory=list)
    #: Custom rules (plugins), evaluated after the built-in ones.
    rules: list[RuleRef] = Field(default_factory=list)
    #: Upper bound on action commands per minute across the lab; a brake on
    #: runaway loops.  ``null`` disables it.
    max_actions_per_minute: int | None = Field(default=120, gt=0)
    #: The same per session, and counted first: no single session can use up
    #: the lab's budget and leave the others - the operator among them -
    #: refused.  Default (``null``): half of ``max_actions_per_minute``.
    max_actions_per_minute_per_session: int | None = Field(default=None, gt=0)
    #: Upper bound on read-only commands (``read_weight``, ``measure``) per
    #: minute across the lab.  They are not counted against
    #: ``max_actions_per_minute`` and need no approval, but each one is
    #: written to the audit log: this much higher limit keeps a loop of
    #: readings from filling the disk.  Stop commands and dry runs are not
    #: counted, and neither is ``read_properties``, which writes no record.
    #: ``null`` disables it.
    max_readings_per_minute: int | None = Field(default=1200, gt=0)
    #: The same per session, and counted first.  Default (``null``): half of
    #: ``max_readings_per_minute``.
    max_readings_per_minute_per_session: int | None = Field(default=None, gt=0)
    #: Free space, in MB, below which the volume of the state directory is
    #: kept for stops: every request that is not a stop is refused
    #: (``audit_unavailable``) while less is free, so that an emergency stop
    #: can still be saved and recorded.  Stop commands, ``stop_device``,
    #: ``emergency_stop``, ``cancel_job``, answers to approvals and the reset
    #: of the emergency stop are not held back.  ``0`` switches the check off;
    #: a lab without a state directory has none.
    min_free_state_mb: float = Field(default=32.0, ge=0)
    #: How many requests of one session may wait for a person's approval at
    #: the same time.  A person can only read so many prompts; one more is
    #: refused until one of them has been answered.
    max_pending_approvals_per_session: int = Field(default=3, gt=0)
    #: How many requests may wait for approval at the same time across the
    #: whole lab, all sessions together: many sessions with a few requests
    #: each would bury the operators as surely as one session with many.
    #: Beyond it a new request that needs approval is refused
    #: (``rate_limited``, scope ``lab``) until the backlog shrinks.  Stop
    #: commands never need approval and are never held back.
    max_pending_approvals: int = Field(default=20, gt=0)
    #: How many unfinished jobs one session may have at the same time,
    #: protocols that only wait included.  Stop commands are not counted and
    #: never refused.
    max_active_jobs_per_session: int = Field(default=10, gt=0)
    #: How many requests of one session may be refused within a minute - by
    #: validation, by a safety rule, by the tool layer.  Beyond it, the
    #: session's requests are refused up front (``rate_limited``, scope
    #: ``refusals``) and no longer written to the audit log one by one, so
    #: that a loop of invalid calls cannot fill the disk.  Stop commands,
    #: ``stop_device`` and ``emergency_stop`` are never held back.  ``null``
    #: disables the limit (every refusal is then recorded).
    max_refusals_per_minute: int | None = Field(default=60, gt=0)
    #: How long a ``request_id`` is remembered: within this time a request
    #: with the same id returns the first one's job instead of acting again.
    request_id_ttl_s: float = Field(default=3600.0, gt=0)
    #: How long a request waits for a busy device before giving up.
    busy_wait_s: float = Field(default=5.0, ge=0)
    #: Time each device is given to reach its safe state on emergency stop.
    stop_timeout_s: float = Field(default=10.0, gt=0)
    #: Time each device is given to connect when the lab starts.
    connect_timeout_s: float = Field(default=20.0, gt=0)

    @property
    def session_actions_per_minute(self) -> int | None:
        """The rate limit of one session: as configured, else half of the lab's (``None``: no limit)."""
        if self.max_actions_per_minute_per_session is not None:
            return self.max_actions_per_minute_per_session
        if self.max_actions_per_minute is None:
            return None
        return max(1, self.max_actions_per_minute // 2)

    @property
    def session_readings_per_minute(self) -> int | None:
        """The reading limit of one session: as configured, else half of the lab's (``None``: no limit)."""
        if self.max_readings_per_minute_per_session is not None:
            return self.max_readings_per_minute_per_session
        if self.max_readings_per_minute is None:
            return None
        return max(1, self.max_readings_per_minute // 2)

    def standing_approval(
        self,
        device_id: str,
        command: str,
        risk: Risk,
        params: Mapping[str, Any] | None = None,
        now: datetime | None = None,
    ) -> StandingApproval | None:
        """The standing approval that covers this request, if any."""
        for rule in self.allow:
            if (
                rule.matches(device_id, command)
                and risk <= rule.max_risk
                and rule.active(now)
                and rule.covers(params or {})
            ):
                return rule
        return None
