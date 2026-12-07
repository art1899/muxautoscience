"""The safety pipeline: the ordered checks every command passes before it can run.

Each :class:`SafetyRule` looks at a request and may allow it, refuse it, or
demand a human's approval.  One refusal is final; any number of rules may ask
for approval and their reasons are shown together.  Labs add their own rules by
subclassing :class:`SafetyRule` and registering them under the
``labmux.safety_rules`` entry-point group.
"""

from __future__ import annotations

import enum
import time
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar

from labmux.context import CallContext
from labmux.errors import (
    ConfigurationError,
    EmergencyStopActiveError,
    InterlockError,
    LabmuxError,
    RateLimitedError,
    SafetyViolationError,
)
from labmux.history import fingerprint
from labmux.model import CommandSpec, Maturity, Risk
from labmux.safety.policy import SafetyPolicy

if TYPE_CHECKING:
    from labmux.device import Device
    from labmux.lab import Lab

__all__ = [
    "CommandRequest",
    "Decision",
    "DenyListRule",
    "EmergencyStopRule",
    "InterlockRule",
    "RateLimitRule",
    "RepeatRule",
    "RiskRule",
    "SafetyPipeline",
    "SafetyRule",
    "Verdict",
    "declined_error",
    "driver_maturity",
    "emergency_stop_error",
]


class Verdict(enum.Enum):
    """What a safety rule says about a request: let it run, ask a person, or refuse it."""

    ALLOW = "allow"
    CONFIRM = "confirm"
    DENY = "deny"


@dataclass(frozen=True)
class CommandRequest:
    """A validated request, as the safety rules see it."""

    device: Device
    spec: CommandSpec
    #: Resolved parameters (schema-valid, defaults filled in).
    params: dict[str, Any]
    #: Effective risk for these parameters.
    risk: Risk
    risk_reasons: tuple[str, ...]
    ctx: CallContext
    #: ``True`` when the request is a step of a protocol.
    in_protocol: bool = False
    #: ``True`` when the request is only being checked (planning a protocol,
    #: re-checking after an approval).  Rules must not consume quota or change
    #: state for a dry run.
    dry_run: bool = False
    #: ``True`` while a protocol is being planned: the request is checked
    #: against rules that hold regardless of the lab's momentary state, because
    #: earlier steps of the protocol may change that state before this one runs.
    planning: bool = False
    #: Fingerprint of device, command and parameters, taken when the request
    #: was built.  :attr:`params` belongs to the request alone - approvers,
    #: jobs and audit records get copies - and rules, like a driver's
    #: ``precheck``, must only read it.  Should it change all the same, the
    #: request no longer is what was checked and shown: see :meth:`intact`.
    sealed: str = ""

    def __post_init__(self) -> None:
        if not self.sealed:
            object.__setattr__(self, "sealed", self.fingerprint())

    def fingerprint(self) -> str:
        """Digest of what this request would do right now: device, command, parameters."""
        return fingerprint(self.device.id, self.spec.name, self.params)

    def intact(self) -> bool:
        """Whether the parameters are still the ones the request was built with."""
        return self.fingerprint() == self.sealed

    @property
    def label(self) -> str:
        return f"{self.device.id}.{self.spec.name}"

    @property
    def read_only(self) -> bool:
        """Whether *this request* only reads.

        True only if the command's base risk is ``SAFE`` and the effective
        risk of these parameters is ``SAFE`` as well.  A reading needs no
        approval, does not take the device to itself, is not rate-limited or
        checked for repeats, and still runs during an emergency stop - so a
        command declared ``SAFE`` whose parameters escalate it (a measurement
        that needs the UV lamp) must not pass as one: it is treated as the
        action its effective risk says it is.
        """
        return self.spec.risk is Risk.SAFE and self.risk is Risk.SAFE


@dataclass(frozen=True)
class Decision:
    """A verdict with the reasons and the rules behind it (and, for a refusal, the error to raise)."""

    verdict: Verdict
    reasons: tuple[str, ...] = ()
    #: Names of the rules that produced the verdict.
    rules: tuple[str, ...] = ()
    #: For ``DENY``: the error to raise.
    error: LabmuxError | None = None
    #: For ``ALLOW``: notes for the audit log (e.g. the standing approval used).
    notes: tuple[str, ...] = ()

    def refusal(self) -> LabmuxError:
        """The error a ``DENY`` stands for - also when a rule forgot to give one."""
        if self.error is not None:
            return self.error
        named = ", ".join(self.rules) or "a safety rule"
        return SafetyViolationError(
            f"the request was refused by {named}, which gave no reason",
            hint="The rule refused without saying why; that is a defect to report to its author. "
            "Nothing was sent to the instrument.",
            details={"rules": list(self.rules)},
        )


class SafetyRule(ABC):
    """One check in the pipeline.

    A rule is consulted several times about the same request: when a protocol
    containing it is planned, when it is submitted (a protocol step: when its
    turn comes), again after a human has approved it, and - if the rule
    declares :attr:`state_dependent` - once more at the moment of execution.
    Only the consultation at submission counts; the others are dry runs
    (``request.dry_run``).
    """

    name: ClassVar[str] = ""
    #: ``True`` when the verdict depends on the lab's live state (what a device
    #: reads right now) and on nothing else.  Such a rule is
    #:
    #: * skipped while a protocol is planned, and evaluated when each step runs;
    #: * evaluated a second time, as a dry run, at the moment of execution.  A
    #:   request may have waited for its device for a while; the state it was
    #:   admitted in can be gone.  By then the lab holds the device (unless the
    #:   command is one that runs alongside others: a reading, a command
    #:   declared ``allowed_while_busy``), so no other command that needs the
    #:   *same* device to itself can change what the rule sees.
    #:
    #: The second evaluation delays every command, so a state-dependent rule
    #: must be cheap, free of side effects, and must give the same answer when
    #: asked twice about the same state.  A rule that consumes quota or looks
    #: at the request history is not state-dependent in this sense: asked again
    #: it would count, or find, the very request it is judging.
    #:
    #: What the second evaluation cannot do: a condition on *another* device
    #: is read without holding that device, so it can still change while the
    #: command runs.  A hazard that must be excluded for the whole duration of
    #: an action needs an interlock in hardware.
    state_dependent: ClassVar[bool] = False

    @classmethod
    def from_config(cls, options: Mapping[str, Any]) -> SafetyRule:
        """Build the rule from its ``options`` in the lab configuration.

        The default passes them to the constructor as keyword arguments.
        """
        try:
            return cls(**dict(options))
        except LabmuxError:
            raise
        except Exception as exc:  # plugin code: whatever it raises is a configuration problem
            raise ConfigurationError(
                f"safety rule {cls.name or cls.__name__!r}: its options {dict(options)!r} were not "
                f"accepted: {type(exc).__name__}: {exc}",
                hint="Correct the rule's 'options' in the lab configuration (see the rule's documentation).",
            ) from exc

    @abstractmethod
    async def evaluate(self, request: CommandRequest, lab: Lab) -> Decision | None:
        """Return a decision, or ``None`` when this rule has nothing to say.

        Return ``Decision(Verdict.DENY, error=SomeLabmuxError(...))`` to refuse,
        ``Decision(Verdict.CONFIRM, reasons=("why",))`` to require a human's
        approval.  When ``request.dry_run`` is set the request is only being
        checked: do not consume quota or record anything.

        A state-dependent rule that answers ``CONFIRM`` at the moment of
        execution stops a request that no human has approved: the caller is
        told to send it again, so that it can be put to a person.
        """


def emergency_stop_error(lab: Lab) -> EmergencyStopActiveError:
    """The refusal of an action while the emergency stop is engaged.

    What still works depends on how the lab came to be stopped: engaged while
    it ran, its devices stay connected and can be read; started with the stop
    already engaged, it has connected none of them (see ``Lab.start``), and
    the hint says that nothing can be read until the reset either.
    """
    held_back = lab.held_back
    if held_back:
        reading = (
            f"The lab started while the stop was engaged, so {', '.join(held_back)} "
            f"{'was' if len(held_back) == 1 else 'were'} not connected: nothing can be read from "
            f"{'it' if len(held_back) == 1 else 'them'} until the reset either."
        )
    else:
        reading = "Reading device state still works."
    return EmergencyStopActiveError(
        "the lab is in emergency stop; no command that acts on hardware will run",
        hint="Only a human operator can reset it, from the labmux console or CLI, "
        f"after checking the lab. {reading} "
        "Do not retry until the operator confirms the reset.",
        details=lab.estop.to_dict(),
    )


class EmergencyStopRule(SafetyRule):
    """While the emergency stop is engaged, refuse everything that is not read-only."""

    name = "emergency_stop"

    async def evaluate(self, request: CommandRequest, lab: Lab) -> Decision | None:
        if not lab.estop.engaged or request.read_only:
            return None
        return Decision(Verdict.DENY, rules=(self.name,), error=emergency_stop_error(lab))


class DenyListRule(SafetyRule):
    """Refuse the commands the lab's policy forbids (``safety.deny``)."""

    name = "deny_list"

    def __init__(self, policy: SafetyPolicy) -> None:
        self.policy = policy

    async def evaluate(self, request: CommandRequest, lab: Lab) -> Decision | None:
        for rule in self.policy.deny:
            if rule.matches(request.device.id, request.spec.name):
                why = f": {rule.reason}" if rule.reason else ""
                return Decision(
                    Verdict.DENY,
                    rules=(self.name,),
                    error=SafetyViolationError(
                        f"{request.label} is forbidden by this lab's safety policy{why}",
                        hint="This is a standing decision of the lab; do not look for a way around it.",
                        details={"rule": str(rule)},
                    ),
                )
        return None


class RateLimitRule(SafetyRule):
    """A brake on runaway loops: caps commands per minute, per session and across the lab.

    Action commands are counted against ``max_actions_per_minute``.
    Read-only commands are exempt from that and have a limit of their own,
    much higher (``max_readings_per_minute``): they need no approval, but
    each one is written to the audit log, and a loop of them must not be
    able to fill the disk.  Dry runs are not counted; stop commands never
    reach the rules.

    The session's own count is looked at first, against its own - lower -
    limit (``SafetyPolicy.session_actions_per_minute``,
    ``session_readings_per_minute``): a session that runs away is stopped by
    that, before it has used up the lab-wide budget that everybody else's
    requests are counted against as well.
    """

    name = "rate_limit"

    def __init__(self, policy: SafetyPolicy) -> None:
        self.policy = policy
        #: (when, whose) for every action command admitted in the last minute.
        self._stamps: deque[tuple[float, str]] = deque()
        #: The same for read-only commands.
        self._readings: deque[tuple[float, str]] = deque()

    async def evaluate(self, request: CommandRequest, lab: Lab) -> Decision | None:
        if request.read_only:
            stamps = self._readings
            lab_limit = self.policy.max_readings_per_minute
            session_limit = self.policy.session_readings_per_minute
        else:
            stamps = self._stamps
            lab_limit = self.policy.max_actions_per_minute
            session_limit = self.policy.session_actions_per_minute
        if lab_limit is None and session_limit is None:
            return None
        now = time.monotonic()
        while stamps and now - stamps[0][0] > 60.0:
            stamps.popleft()
        owner = lab.history.owner(request.ctx)
        refusal: RateLimitedError | None = None
        if session_limit is not None and sum(1 for _, who in stamps if who == owner) >= session_limit:
            refusal = self._refusal(request, "session", session_limit)
        elif lab_limit is not None and len(stamps) >= lab_limit:
            refusal = self._refusal(request, "lab", lab_limit)
        if refusal is not None:
            return Decision(Verdict.DENY, rules=(self.name,), error=refusal)
        if request.dry_run:
            return None
        stamps.append((now, owner))
        return None

    @staticmethod
    def _refusal(request: CommandRequest, scope: str, limit: int) -> RateLimitedError:
        kind = "read-only" if request.read_only else "action"
        what = (
            f"this session has sent more than {limit} {kind} commands in the last minute"
            if scope == "session"
            else f"more than {limit} {kind} commands across the lab in the last minute"
        )
        if not request.read_only:
            setting = "max_actions_per_minute_per_session" if scope == "session" else "max_actions_per_minute"
            return RateLimitedError(
                f"rate limit reached: {what}",
                hint="Slow down. If the work really needs this many actions, the operator can raise "
                f"safety.{setting}.",
                details={"scope": scope, "limit": limit},
            )
        return RateLimitedError(
            f"rate limit reached: {what}",
            hint="Read-only commands have a limit of their own, much higher than that of actions, because "
            "each one is written to the audit log. Wait a little before reading again (the wait tool "
            "waits without sending anything); read_properties is not limited. If the work really needs "
            "this many readings, the operator can raise safety.max_readings_per_minute_per_session and "
            "safety.max_readings_per_minute.",
            details={"scope": scope, "limit": limit, "counts": "readings"},
        )


class InterlockRule(SafetyRule):
    """Configured cross-device interlocks; fails closed when the property cannot be read."""

    name = "interlock"
    state_dependent = True

    def __init__(self, policy: SafetyPolicy) -> None:
        self.policy = policy

    async def evaluate(self, request: CommandRequest, lab: Lab) -> Decision | None:
        for interlock in self.policy.interlocks:
            if not interlock.when.matches(request.device.id, request.spec.name):
                continue
            condition = interlock.require
            try:
                value = await lab.device(condition.device).read(condition.property)
            except Exception as exc:
                return Decision(
                    Verdict.DENY,
                    rules=(self.name,),
                    error=InterlockError(
                        f"cannot verify the interlock for {request.label} ({condition}): {exc}",
                        hint="The interlock could not be checked, so the command was refused.",
                    ),
                )
            if not condition.holds(value):
                message = interlock.message or f"requires {condition}"
                return Decision(
                    Verdict.DENY,
                    rules=(self.name,),
                    error=InterlockError(
                        f"interlock for {request.label}: {message} "
                        f"(currently {condition.device}.{condition.property} = {value!r})",
                        hint="Bring the lab into the required state first, then retry.",
                        details={"require": str(condition), "actual": value},
                    ),
                )
        return None


def declined_error(lab: Lab, request: CommandRequest) -> SafetyViolationError | None:
    """The refusal for a command this session was just refused by a person, if it was.

    During the cool-down (``SafetyPolicy.denial_cooldown_s``) the "no" covers
    the command on that device as such: other parameters, or the same call
    wrapped in a protocol, do not get the person asked again.  Readings and
    stop commands are never held back by it.
    """
    spec, policy = request.spec, lab.policy
    if request.read_only or spec.stop:
        return None
    declined = lab.history.declined(request.ctx, request.device.id, spec.name, policy.denial_cooldown_s)
    if declined is None:
        return None
    ago, who = declined
    left = max(0.0, policy.denial_cooldown_s - ago)
    # A person's time is real time.  In a simulation that runs faster, the wait tool
    # counts lab time: say how much of that the rest of the cool-down is.
    scale = lab.time_scale
    clock = (
        f" of real time ({left * scale:.0f} s of lab time, as the wait tool counts)" if scale != 1.0 else ""
    )
    return SafetyViolationError(
        f"{who} declined {request.label} {ago:.0f} s ago; requests of this session for it are not "
        f"put to anyone again for another {left:.0f} s{clock}",
        hint="Do not repeat or rephrase a declined request: other parameters, or wrapping it in a "
        "protocol, make no difference. Tell the user it was declined and ask how they want to "
        "proceed.",
        details={
            "declined_s_ago": round(ago, 1),
            "cooldown_s": policy.denial_cooldown_s,
            "device": request.device.id,
            "command": spec.name,
        },
    )


def driver_maturity(device: Device) -> Maturity:
    """Maturity of the driver behind a device - for a simulated twin, of the real driver.

    Whether a device is simulated is decided by how labmux built it
    (``device.simulated``), never by what its class claims.  A device that is
    not simulated whose class says ``simulated`` all the same is a driver
    talking to something real: it is taken for ``experimental``, the
    maturity that is supervised.
    """
    cls = type(device)
    origin = getattr(cls, "twin_of", None)
    maturity: Maturity = (origin or cls).maturity
    if maturity is Maturity.SIMULATED and not device.simulated:
        return Maturity.EXPERIMENTAL
    return maturity


class RepeatRule(SafetyRule):
    """Catches a model repeating itself: acting twice, or re-asking after a "no".

    * An identical, non-idempotent action from the same session while the
      first is still running, or within ``duplicate_window_s`` of its end, is
      put to a human - even where a standing approval would let it through.
    * After a human has declined a command, the same session's requests for
      that command on that device are refused without asking again for
      ``denial_cooldown_s`` - whatever their parameters.

    The steps of a protocol get the same two checks from :mod:`labmux.protocol`,
    which knows what the approved plan showed: when the plan is checked (a step
    that repeats a recent action goes to a person, a declined command refuses
    the plan) and again when each step's turn comes.
    """

    name = "repeat"
    # Not state-dependent: this rule looks at the history of requests, not at
    # the instruments, so it is not asked again at the moment of execution.
    # Steps of a protocol are exempt below: labmux.protocol checks them itself.

    def __init__(self, policy: SafetyPolicy) -> None:
        self.policy = policy

    async def evaluate(self, request: CommandRequest, lab: Lab) -> Decision | None:
        spec = request.spec
        if request.read_only or spec.stop or request.in_protocol:
            return None
        if request.device.simulated and not self.policy.confirm_simulated:
            return None
        refusal = declined_error(lab, request)
        if refusal is not None:
            return Decision(Verdict.DENY, rules=(self.name,), error=refusal)
        if spec.idempotent:
            return None
        key = lab.history.key(request.ctx, request.device.id, spec.name, request.params)
        earlier = lab.history.repeated(key, self.policy.duplicate_window_s)
        if earlier is None:
            return None
        return Decision(
            Verdict.CONFIRM,
            rules=(self.name,),
            reasons=(f"{earlier.describe()} - running it again acts a second time",),
        )


class RiskRule(SafetyRule):
    """Decides which requests a human must approve.

    A request needs approval when its risk is at or above the policy's
    threshold, or when it would act through an ``experimental`` driver that
    the lab still supervises.  A standing approval covers both.  Commands
    marked ``always_confirm`` need approval every time; nothing covers them.
    """

    name = "risk"

    def __init__(self, policy: SafetyPolicy) -> None:
        self.policy = policy

    async def evaluate(self, request: CommandRequest, lab: Lab) -> Decision | None:
        policy, spec, device = self.policy, request.spec, request.device
        if request.read_only:
            return None
        coverable: list[str] = []
        threshold = policy.confirm_at
        if threshold is not None and request.risk >= threshold:
            coverable.append(f"{request.risk.label} risk")
            coverable += request.risk_reasons
        # The supervision of experimental drivers is about hardware: a driver run
        # against its own simulation (or a self-simulating one) has nothing to damage.
        if (
            policy.supervise_experimental
            and not device.simulated
            and driver_maturity(device) is Maturity.EXPERIMENTAL
        ):
            coverable.append(
                f"driver {device.driver_name!r} is experimental: it has not been verified on real hardware"
            )
        always = ["this command always needs a person's confirmation"] if spec.always_confirm else []
        if not coverable and not always:
            return None
        if device.simulated and not policy.confirm_simulated:
            return Decision(Verdict.ALLOW, rules=(self.name,), notes=("simulated device",))
        if not always:
            standing = policy.standing_approval(device.id, spec.name, request.risk, request.params)
            if standing is not None:
                note = f"standing approval {standing}"
                if standing.reason:
                    note += f" ({standing.reason})"
                return Decision(Verdict.ALLOW, rules=(self.name,), notes=(note,))
        return Decision(Verdict.CONFIRM, reasons=tuple(always + coverable), rules=(self.name,))


async def _consult(rule: SafetyRule, request: CommandRequest, lab: Lab) -> Decision | None:
    """Ask one rule, failing closed whatever it does.

    A rule that raises something other than a labmux error, or answers with
    something other than a :class:`Decision`, refuses the request - with an
    error that names the rule, which the lab records like every refusal.  A
    broken rule can never let a request through, and never reaches the
    caller as an unhandled exception.
    """
    name = rule.name or type(rule).__name__
    decision: Any
    try:
        decision = await rule.evaluate(request, lab)
    except LabmuxError:
        raise
    except Exception as exc:
        decision = Decision(
            Verdict.DENY,
            rules=(name,),
            error=SafetyViolationError(
                f"safety rule {name!r} failed while checking {request.label}: {type(exc).__name__}: "
                f"{exc}; the request is refused",
                hint="Nothing was sent to the instrument. A rule that fails cannot vouch for the "
                "request; this is a defect to report to the rule's author.",
                details={"rule": name},
            ),
        )
    if decision is not None and not isinstance(decision, Decision):
        decision = Decision(
            Verdict.DENY,
            rules=(name,),
            error=SafetyViolationError(
                f"safety rule {name!r} answered {decision!r}, which is not a decision; the request "
                "is refused",
                hint="A rule returns a Decision or None. This is a defect to report to the rule's author.",
                details={"rule": name},
            ),
        )
    checked: Decision | None = decision
    if checked is not None and checked.verdict is Verdict.DENY and checked.error is None:
        checked = Decision(Verdict.DENY, checked.reasons, checked.rules or (name,), checked.refusal())
    if not request.intact():
        # A rule only reads a request.  One that changed it is named, whatever it answered.
        checked = Decision(
            Verdict.DENY,
            rules=(name,),
            error=SafetyViolationError(
                f"the parameters of {request.label} changed after they were checked: safety rule "
                f"{name!r} changed them while it checked the request; nothing was sent to the "
                "instrument",
                hint=f"A safety rule must only read the request it is given (request.params). That is "
                f"a defect to report to the author of the rule {name!r}; the request can only go "
                "through once the rule is fixed or taken out of the lab's safety.rules.",
                details={"rule": name},
            ),
        )
    return checked


class SafetyPipeline:
    """The safety rules in their fixed order, which judge every request that is not a stop command.

    The first refusal refuses the request; a rule that asks for a person
    sends it to a person, whatever the other rules allow.
    """

    def __init__(self, rules: list[SafetyRule]) -> None:
        self.rules = rules

    @classmethod
    def default(cls, policy: SafetyPolicy, extra: list[SafetyRule] | None = None) -> SafetyPipeline:
        """The built-in rules in their fixed order, followed by any custom rules."""
        return cls(
            [
                EmergencyStopRule(),
                DenyListRule(policy),
                RateLimitRule(policy),
                InterlockRule(policy),
                RepeatRule(policy),
                *(extra or []),
                RiskRule(policy),
            ]
        )

    async def evaluate(
        self, request: CommandRequest, lab: Lab, *, only_state_dependent: bool = False
    ) -> Decision:
        """Run every rule in order; the first refusal wins.

        Stop commands are not put to the rules at all: nothing - no built-in
        rule, no plugin, no emergency-stop latch - may keep an instrument from
        being brought toward its safe state.

        :param only_state_dependent: consult only the rules that declare
            ``state_dependent``.  This is the second look the lab takes at the
            moment of execution (see :attr:`SafetyRule.state_dependent`); the
            rules that count requests or remember them have had their say.
        """
        if request.spec.stop:
            return Decision(Verdict.ALLOW, notes=("stop command",))
        reasons: list[str] = []
        rules: list[str] = []
        notes: list[str] = []
        for rule in self.rules:
            if request.planning and rule.state_dependent:
                continue
            if only_state_dependent and not rule.state_dependent:
                continue
            decision = await _consult(rule, request, lab)
            if decision is None:
                continue
            if decision.verdict is Verdict.DENY:
                return decision
            if decision.verdict is Verdict.CONFIRM:
                reasons += decision.reasons
                rules += decision.rules
            else:
                notes += decision.notes
        if reasons:
            return Decision(Verdict.CONFIRM, reasons=tuple(reasons), rules=tuple(rules), notes=tuple(notes))
        return Decision(Verdict.ALLOW, notes=tuple(notes))
