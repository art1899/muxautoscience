"""Protocols: several steps, checked as a whole, approved once, run as one job.

Asking a human to approve thirty pipetting steps one at a time teaches them to
click "yes" without reading.  A protocol puts the whole plan in front of them
instead: every step is validated before anything runs, one approval covers the
plan exactly as shown, and execution stops at the first step that fails.

A protocol is a list of steps.  Each step is one of::

    {"device": "shaker_1", "command": "start_shaking", "params": {"speed_rpm": 300}}
    {"wait_s": 60}
    {"wait_until": {"device": "shaker_1", "property": "temperature_c",
                    "op": ">=", "value": 36.5, "timeout_s": 900}}
    {"read": {"device": "reader_1", "properties": ["temperature_c"]}}

Steps run strictly in order.  There is no branching and no data flow between
steps on purpose: a protocol is a plan a person can read top to bottom.  For
anything conditional, the caller looks at the results and submits the next
protocol.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import operator
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field
from pydantic import ValidationError as PydanticValidationError

from labmux.context import CallContext
from labmux.errors import (
    ApprovalDeniedError,
    ApprovalTimeoutError,
    ApprovalUnavailableError,
    AuditError,
    CommandStoppedError,
    CommandTimeoutError,
    InvalidParametersError,
    LabmuxError,
    ProtocolValidationError,
    SafetyViolationError,
    error_to_dict,
)
from labmux.history import Earlier, fingerprint
from labmux.jobs import Job, JobState, cancel_message
from labmux.model import Risk
from labmux.safety.approval import (
    ApprovalItem,
    ApprovalRequest,
    duration_text,
    format_call,
    one_line,
    show_value,
)
from labmux.safety.rules import CommandRequest, Decision, Verdict, declined_error
from labmux.schema import value_excerpt

if TYPE_CHECKING:
    from labmux.lab import Lab

__all__ = ["COMPARISONS", "MAX_STEPS", "check_condition", "check_step_shapes", "run_protocol"]

#: Upper bound on protocol length; longer plans cannot be reviewed meaningfully.
MAX_STEPS = 500

#: The comparison operators of ``wait_until``.
COMPARISONS: dict[str, Callable[[Any, Any], bool]] = {
    ">": operator.gt,
    ">=": operator.ge,
    "<": operator.lt,
    "<=": operator.le,
    "==": operator.eq,
    "!=": operator.ne,
}
_APPROVAL_ERRORS = (ApprovalDeniedError, ApprovalTimeoutError, ApprovalUnavailableError)
#: The comparisons that order values: they compare numbers only.
_ORDERING = frozenset({">", ">=", "<", "<="})


def _json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (list, tuple)):
        return "array"
    return "object" if isinstance(value, Mapping) else type(value).__name__


def _schema_types(schema: Mapping[str, Any]) -> set[str]:
    """The JSON types a value of ``schema`` can have; empty when the schema does not say."""
    found: set[str] = set()
    given = schema.get("type")
    for name in [given] if isinstance(given, str) else given if isinstance(given, list) else []:
        found.add("number" if name == "integer" else str(name))
    for key in ("anyOf", "oneOf"):
        branches = schema.get(key)
        if isinstance(branches, list):
            for branch in branches:
                if isinstance(branch, Mapping):
                    more = _schema_types(branch)
                    if not more:
                        return set()  # a branch that says nothing: anything goes
                    found |= more
    return found


def check_condition(lab: Lab, device_id: str, name: str, op: str, value: Any) -> str | None:
    """The property's unit if ``device.name op value`` can be evaluated; raises if it never can.

    A condition is checked against the property's schema before anything
    waits on it: an ordering (``>``, ``>=``, ``<``, ``<=``) needs a number
    on both sides, an equality a value of a type the property can have.  A
    condition that could never be evaluated - ``temperature_c >= "39.5"`` -
    would otherwise fail half-way through a protocol, after earlier steps
    have acted.

    :raises InvalidParametersError: with a hint that names the property's type.
    """
    spec = lab.device(device_id).property_spec(name)
    unit = f" in {spec.unit}" if spec.unit else ""
    types = _schema_types(spec.schema)
    if not types:
        return spec.unit
    given = _json_type(value)
    kinds = " or ".join(sorted(types - {"null"}) or sorted(types))
    what = f"{device_id}.{name} is a {kinds}{unit}"
    if op in _ORDERING:
        if "number" not in types:
            raise InvalidParametersError(
                f"{device_id}.{name} {op} {value_excerpt(value)} can never be evaluated: {op} compares "
                f"numbers, and {what}",
                hint="Use == or != to wait for a value of this property.",
            )
        if given != "number":
            try:
                example = f"{float(value):g}" if isinstance(value, str) else ""
            except ValueError:
                example = ""
            raise InvalidParametersError(
                f"{device_id}.{name} {op} {value_excerpt(value)} can never be evaluated: {what}, "
                f"and {value_excerpt(value)} is a {given}",
                hint=f"Give the value as a number: {example}, not {value_excerpt(value)}."
                if example
                else f"Give the value as a number{unit}.",
            )
        return spec.unit
    if given not in types:
        raise InvalidParametersError(
            f"{device_id}.{name} {op} {value_excerpt(value)} can never be evaluated as meant: {what}, "
            f"and {value_excerpt(value)} is a {given}",
            hint=f"Give a value of the property's own type ({kinds}); describe_device shows its schema.",
        )
    return spec.unit


class _Step(BaseModel):
    model_config = ConfigDict(extra="forbid")


#: A step names its device as ``device`` or, as every tool does, ``device_id``.
_DEVICE = Field(validation_alias=AliasChoices("device", "device_id"))


class CommandStep(_Step):
    device: str = _DEVICE
    command: str
    params: dict[str, Any] = Field(default_factory=dict)
    #: Optional short note from the requester.  Shown to the approver marked
    #: as the requester's words, and kept in the results.
    label: str = Field(default="", max_length=200)


class WaitStep(_Step):
    wait_s: float = Field(ge=0, le=86_400)


class Until(_Step):
    device: str = _DEVICE
    property: str
    op: Literal[">", ">=", "<", "<=", "==", "!="]
    value: Any
    #: Give up - and fail the protocol - after this long.
    timeout_s: float = Field(gt=0, le=86_400)
    poll_s: float = Field(default=1.0, ge=0.05, le=3600)


class WaitUntilStep(_Step):
    wait_until: Until


class Read(_Step):
    device: str = _DEVICE
    #: Property names; all of the device's properties when omitted.
    properties: list[str] | None = None


class ReadStep(_Step):
    read: Read


_KINDS: list[tuple[str, type[_Step]]] = [
    ("command", CommandStep),
    ("wait_s", WaitStep),
    ("wait_until", WaitUntilStep),
    ("read", ReadStep),
]


_SHAPES = (
    'A step is one of: {"device", "command", "params"}, {"wait_s"}, '
    '{"wait_until": {"device", "property", "op", "value", "timeout_s"}}, '
    '{"read": {"device", "properties"}} ("device_id" may be written for "device").'
)


def _problem(error: Mapping[str, Any]) -> str:
    """One field's problem in the words of the other tools, not pydantic's."""
    where = ".".join(str(p) for p in error["loc"]) or "step"
    kind = error.get("type")
    if kind == "missing":
        return f"{where} is missing"
    if kind == "extra_forbidden":
        return f"{where} is not a field of this kind of step"
    return f"{where}: {error['msg']}"


def _parse(raw: Any) -> _Step:
    if not isinstance(raw, Mapping):
        raise InvalidParametersError("a step must be an object", hint=_SHAPES)
    for key, model in _KINDS:
        if key in raw:
            try:
                return model.model_validate(dict(raw))
            except PydanticValidationError as exc:
                problems = "; ".join(_problem(e) for e in exc.errors())
                raise InvalidParametersError(f"invalid step: {problems}", hint=_SHAPES) from None
    raise InvalidParametersError("unrecognised step", hint=_SHAPES)


def check_step_shapes(steps: Any) -> list[dict[str, Any]]:
    """Check that ``steps`` has the shape ``run_protocol`` takes, without a lab; return them normalised.

    Only the shape is checked - each step is one of the four kinds with the
    right fields - not whether the devices, commands or values exist: that
    is for ``run_protocol`` (and its dry run) against a real lab.  The result
    is the steps as JSON-compatible dicts in the form ``run_protocol`` takes
    (``device``, never ``device_id``; defaults left out).

    :raises ProtocolValidationError: listing every step that is not a step.
    """
    if not isinstance(steps, Sequence) or isinstance(steps, (str, bytes)) or not steps:
        raise ProtocolValidationError(
            "a protocol needs a non-empty list of steps", hint="Give the steps as a JSON list. " + _SHAPES
        )
    if len(steps) > MAX_STEPS:
        raise ProtocolValidationError(
            f"a protocol may have at most {MAX_STEPS} steps, got {len(steps)}",
            hint="Split it into several protocols and review each.",
        )
    out: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for number, raw in enumerate(steps, start=1):
        try:
            out.append(_parse(raw).model_dump(mode="json", exclude_defaults=True))
        except LabmuxError as exc:
            errors.append({"step": number, "error": exc.to_dict()})
    if errors:
        first = errors[0]
        raise ProtocolValidationError(
            f"{len(errors)} of {len(steps)} steps are not valid steps. "
            f"First problem - step {first['step']}: {first['error']['message']}",
            hint="Fix every step listed in details.steps. " + _SHAPES,
            details={"steps": errors},
        )
    return out


@dataclass
class _Planned:
    step: _Step
    #: Only for command steps: the checked request and what the rules said.
    request: CommandRequest | None = None
    decision: Decision | None = None
    #: Only for wait-until steps: the unit of the watched property.
    unit: str | None = None
    #: The job whose identical action this step repeats, if planning found one
    #: (see :func:`_repeat_check`): the repeat a person is shown and asked about.
    repeat_of: str | None = None

    @property
    def needs_approval(self) -> bool:
        return self.decision is not None and self.decision.verdict is Verdict.CONFIRM

    def flag_repeat(self, earlier: Earlier) -> None:
        """This step acts again what ``earlier`` did a moment ago: it goes to a person.

        Also when a standing approval covers the command - as for a single
        command (see :class:`~labmux.safety.rules.RepeatRule`).
        """
        self._confirm(f"{earlier.describe()} - running it again acts a second time")
        self.repeat_of = earlier.job_id

    def flag_repeat_of_step(self, number: int, earlier: int) -> None:
        """This step (``number``) acts again what step ``earlier`` of the same plan does: it goes to a person.

        As :meth:`flag_repeat`, also under a standing approval: a standing
        approval bounds each step, never the sum of what a plan does.
        """
        self._confirm(f"step {number} repeats step {earlier} of this plan: it acts a second time")

    def _confirm(self, reason: str) -> None:
        decision = self.decision or Decision(Verdict.ALLOW)
        self.decision = Decision(
            Verdict.CONFIRM,
            reasons=(*decision.reasons, reason),
            rules=(*decision.rules, "repeat"),
            notes=decision.notes,
        )

    @property
    def reasons(self) -> tuple[str, ...]:
        return self.decision.reasons if self.decision is not None else ()

    def line(self) -> str:
        step = self.step
        if isinstance(step, CommandStep):
            assert self.request is not None
            call = format_call(step.device, step.command, self.request.params, self.request.spec.units())
            sim = " [SIMULATED]" if self.request.device.simulated else ""
            flag = "  <- needs approval: " + "; ".join(self.reasons) if self.needs_approval else ""
            note = f'  (requester\'s note: "{one_line(step.label)}")' if step.label else ""
            return f"{call}  [{self.request.risk.label}]{sim}{flag}{note}"
        if isinstance(step, WaitStep):
            # In the units a person thinks in; from a minute on, the seconds as well.
            exact = f" ({step.wait_s:g} s)" if step.wait_s >= 60 else ""
            return f"wait {duration_text(step.wait_s)}{exact}"
        if isinstance(step, WaitUntilStep):
            u = step.wait_until
            unit = self.unit or ""
            return (
                f"wait until {u.device}.{u.property} {u.op} {show_value(u.value)}"
                f"{' ' + unit if unit else ''} (give up after {duration_text(u.timeout_s)})"
            )
        assert isinstance(step, ReadStep)
        names = ", ".join(step.read.properties) if step.read.properties else "all properties"
        return f"read {step.read.device}: {names}"

    def content(self) -> list[Any]:
        """What this step does, for comparing one protocol with another."""
        step = self.step
        if isinstance(step, CommandStep):
            assert self.request is not None
            return ["command", step.device, step.command, self.request.params]
        return [type(step).__name__, step.model_dump()]

    @property
    def repeatable(self) -> bool:
        """``False`` for an action that has a further effect each time it runs."""
        if self.request is None:
            return True
        spec = self.request.spec
        return self.request.read_only or spec.idempotent or spec.stop

    def record(self, number: int) -> dict[str, Any]:
        step = self.step
        base: dict[str, Any] = {"step": number, "status": "pending"}
        if isinstance(step, CommandStep):
            assert self.request is not None
            base |= {
                "type": "command",
                "device_id": step.device,
                "command": step.command,
                "params": copy.deepcopy(self.request.params),
                "risk": self.request.risk.label,
            }
            if step.label:
                base["label"] = step.label
        elif isinstance(step, WaitStep):
            base |= {"type": "wait", "wait_s": step.wait_s}
        elif isinstance(step, WaitUntilStep):
            until = step.wait_until.model_dump()
            base |= {"type": "wait_until", "device_id": until.pop("device"), **until}
        else:
            assert isinstance(step, ReadStep)
            base |= {"type": "read", "device_id": step.read.device}
        return base


def _devices(planned: Sequence[_Planned]) -> frozenset[str]:
    """Ids of the devices these steps touch: by a command, by a wait on a property, by a reading."""
    ids: set[str] = set()
    for plan in planned:
        step = plan.step
        if isinstance(step, CommandStep):
            ids.add(step.device)
        elif isinstance(step, WaitUntilStep):
            ids.add(step.wait_until.device)
        elif isinstance(step, ReadStep):
            ids.add(step.read.device)
    return frozenset(ids)


async def _plan(lab: Lab, steps: Sequence[Mapping[str, Any]], ctx: CallContext) -> list[_Planned]:
    given: Any = steps  # callers pass JSON; do not trust the annotation
    if not isinstance(given, Sequence) or isinstance(given, (str, bytes)) or not given:
        raise ProtocolValidationError("a protocol needs a non-empty list of steps")
    if len(steps) > MAX_STEPS:
        raise ProtocolValidationError(
            f"a protocol may have at most {MAX_STEPS} steps, got {len(steps)}",
            hint="Split it into several protocols and review each.",
        )
    planned: list[_Planned] = []
    errors: list[dict[str, Any]] = []
    for number, raw in enumerate(steps, start=1):
        try:
            step = _parse(raw)
            if isinstance(step, CommandStep):
                pre = await lab.preflight(step.device, step.command, step.params, ctx=ctx, planning=True)
                planned.append(_Planned(step, pre.request, pre.decision))
                continue
            unit: str | None = None
            if isinstance(step, WaitUntilStep):
                u = step.wait_until
                unit = check_condition(lab, u.device, u.property, u.op, u.value)
            elif isinstance(step, ReadStep):
                device = lab.device(step.read.device)
                for name in step.read.properties or []:
                    device.property_spec(name)
            planned.append(_Planned(step, unit=unit))
        except LabmuxError as exc:
            errors.append({"step": number, "error": exc.to_dict()})
    if errors:
        first = errors[0]
        raise ProtocolValidationError(
            f"{len(errors)} of {len(steps)} steps are invalid; nothing was executed. "
            f"First problem - step {first['step']}: {first['error']['message']}",
            hint="Fix every step listed in details.steps and submit the whole protocol again.",
            details={"steps": errors},
        )
    return planned


@dataclass(frozen=True)
class _Timing:
    """How long the waits of a plan take: time is part of what is approved."""

    #: Per step: the fixed waits before it - the earliest it can start, counted
    #: from the moment the plan starts (the moment it is approved) ...
    earliest: tuple[float, ...]
    #: ... and the most the waits before it can take: fixed waits plus the
    #: time limits of conditions.
    latest: tuple[float, ...]
    #: All fixed waits of the plan.
    minimum: float
    #: All fixed waits plus all time limits of conditions.
    maximum: float


def _timing(planned: Sequence[_Planned]) -> _Timing:
    earliest: list[float] = []
    latest: list[float] = []
    fixed = limits = 0.0
    for plan in planned:
        earliest.append(fixed)
        latest.append(fixed + limits)
        if isinstance(plan.step, WaitStep):
            fixed += plan.step.wait_s
        elif isinstance(plan.step, WaitUntilStep):
            limits += plan.step.wait_until.timeout_s
    return _Timing(tuple(earliest), tuple(latest), fixed, fixed + limits)


def _check_timing(lab: Lab, planned: Sequence[_Planned]) -> _Timing:
    """Refuse a plan that takes too long, or that would use an approval long after it was given."""
    policy = lab.policy
    timing = _timing(planned)
    if timing.maximum > policy.max_protocol_duration_s:
        raise ProtocolValidationError(
            f"the waits of this protocol can take up to {duration_text(timing.maximum)}; a protocol "
            f"may take at most {duration_text(policy.max_protocol_duration_s)} in this lab. "
            "Nothing was executed",
            hint="Split it into several protocols and submit each when its time has come. (The "
            "operator sets the limit: safety.max_protocol_duration_s.)",
            details={"max_duration_s": timing.maximum, "limit_s": policy.max_protocol_duration_s},
        )
    stale = [
        (number, plan)
        for number, plan in enumerate(planned, 1)
        if plan.needs_approval and timing.earliest[number - 1] > policy.approval_valid_for_s
    ]
    if stale:
        number, plan = stale[0]
        assert plan.request is not None
        raise ProtocolValidationError(
            f"step {number} ({plan.request.label}) needs approval but cannot start until "
            f"{duration_text(timing.earliest[number - 1])} after the plan is approved; an approval "
            f"is valid for {duration_text(policy.approval_valid_for_s)}. Nothing was executed",
            hint="Split the protocol: end the first one before the wait, and submit the steps "
            "that follow as a new protocol when the time has come, so that approval is asked when "
            "it is needed - by someone who can see what is on the instrument then.",
            details={
                "steps": [{"step": n, "starts_no_earlier_than_s": timing.earliest[n - 1]} for n, _ in stale],
                "approval_valid_for_s": policy.approval_valid_for_s,
            },
        )
    return timing


def _plan_summary(
    lab: Lab, name: str, planned: list[_Planned], timing: _Timing, reasons: tuple[str, ...] = ()
) -> dict[str, Any]:
    risks = [p.request.risk for p in planned if p.request is not None]
    # A step that needs approval behind a command: how long that command takes is known only
    # when it has run, so the plan's times cannot vouch for the approval's validity.
    late = [
        number
        for number, plan in enumerate(planned, 1)
        if plan.needs_approval and any(p.request is not None for p in planned[: number - 1])
    ]
    out: dict[str, Any] = {
        "valid": True,
        "name": name,
        "steps": [
            {**p.record(n), "needs_approval": p.needs_approval, "summary": p.line()}
            for n, p in enumerate(planned, 1)
        ],
        "needs_approval": bool(reasons) or any(p.needs_approval for p in planned),
        "max_risk": max(risks, default=Risk.SAFE).label,
        # What the waits add up to, and the most they can take (conditions included).
        "min_duration_s": timing.minimum,
        "max_duration_s": timing.maximum,
    }
    if reasons:
        out["reasons"] = list(reasons)
    if late:
        out["timing_note"] = (
            "min_duration_s and max_duration_s count the waits only; commands take their own time "
            f"on top. Step(s) {', '.join(map(str, late))} need approval and come after commands: if "
            "the steps before one of them take longer than an approval is valid "
            f"({duration_text(lab.policy.approval_valid_for_s)}), it is refused when its turn comes "
            "and the plan ends there."
        )
    return out


def _repeat_check(lab: Lab, planned: list[_Planned], key: str) -> tuple[str, ...]:
    """Refuse a plan with a command a human just declined; flag what repeats a recent run.

    Each step that acts again when it runs again is compared with what this
    session did a moment ago - single commands and the steps of its other
    protocols (see :class:`~labmux.safety.rules.RepeatRule`): a step that
    repeats one goes to a person (:meth:`_Planned.flag_repeat`), whatever
    else the plan holds - another wait or reading changes the plan, not
    what the step does.  It is compared with the earlier steps of the same
    plan as well: the same transfer ten times in one plan acts ten times, so
    a step that repeats an earlier one goes to a person too
    (:meth:`_Planned.flag_repeat_of_step`) - unless fixed waits of at least
    ``duplicate_window_s`` lie between them (commands, conditions and
    readings count as taking no time: how long they take is not known yet).
    One approval of the plan covers all its repeats.  The plan as a whole is
    compared too: running the same plan again repeats every step.  What ran
    before the plan is looked at once more when each step's turn comes (see
    :func:`_history_check`).
    """
    policy = lab.policy
    if all(p.request is None or p.request.read_only for p in planned):
        return ()
    if not policy.confirm_simulated and all(p.request is None or p.request.device.simulated for p in planned):
        return ()
    earliest = _timing(planned).earliest
    # The latest step of this plan with each acting request, by its history key.
    seen: dict[str, int] = {}
    # A "no" covers the command on that device for the cool-down, also as a
    # step of a plan: wrapping a declined request does not get it asked again.
    for number, plan in enumerate(planned, 1):
        request = plan.request
        if request is None or (request.device.simulated and not policy.confirm_simulated):
            continue
        refusal = declined_error(lab, request)
        if refusal is not None:
            raise SafetyViolationError(
                f"step {number} of this protocol: {refusal.message}",
                hint=refusal.hint,
                details={**refusal.details, "step": number},
            )
        if not plan.repeatable:
            step_key = lab._history_key(request)
            earlier = lab.history.repeated(step_key, policy.duplicate_window_s)
            if earlier is not None:
                plan.flag_repeat(earlier)
            before = seen.get(step_key)
            if before is not None and earliest[number - 1] - earliest[before - 1] < policy.duplicate_window_s:
                plan.flag_repeat_of_step(number, before)
            seen[step_key] = number
    if all(p.repeatable for p in planned):
        return ()
    earlier = lab.history.repeated(key, policy.duplicate_window_s)
    if earlier is None:
        return ()
    return (f"{earlier.describe()} - running it again repeats every step",)


async def run_protocol(
    lab: Lab,
    steps: Sequence[Mapping[str, Any]],
    *,
    name: str,
    ctx: CallContext,
    dry_run: bool = False,
    notes: dict[str, Any] | None = None,
) -> Job | dict[str, Any]:
    """Check a plan as a whole, get one approval where it needs one, and run it as one job.

    The implementation of :meth:`labmux.lab.Lab.run_protocol`, which documents
    the arguments; with ``dry_run=True`` it returns the checked plan instead.
    """
    name = one_line(name, 80) or "protocol"
    if dry_run:
        return await _submit(lab, steps, name=name, ctx=ctx, dry_run=True, notes=notes)
    # The request_id is reserved before anything is checked; see Lab.submit.
    content = fingerprint("protocol", steps)
    earlier = await lab._reserved(ctx, content, "protocol", notes)
    if earlier is not None:
        return earlier
    try:
        outcome = await _submit(lab, steps, name=name, ctx=ctx, dry_run=False, notes=notes)
    except LabmuxError as exc:
        lab.history.release(ctx, exc)
        raise
    except BaseException:
        lab.history.release(ctx, None)
        raise
    assert isinstance(outcome, Job)
    lab.history.resolve(ctx, content, outcome)
    return outcome


async def _submit(
    lab: Lab,
    steps: Sequence[Mapping[str, Any]],
    *,
    name: str,
    ctx: CallContext,
    dry_run: bool,
    notes: dict[str, Any] | None,
) -> Job | dict[str, Any]:
    """:func:`run_protocol` once its ``request_id`` is reserved: check the plan, then create the job."""
    try:
        lab.check_refusals(ctx)  # a dry run too: it runs every step's checks
        if not dry_run:
            lab.check_space(f"the protocol {name!r}")
            lab._refuse_while_closing(f"the protocol {name!r}")
        planned = await _plan(lab, steps, ctx)
        if not dry_run:  # the lab may have begun to close while the plan was checked
            lab._refuse_while_closing(f"the protocol {name!r}")
        key = lab.history.key(ctx, "protocol", [p.content() for p in planned])
        reasons = _repeat_check(lab, planned, key)
        # After the repeat check: a step it sends to a person is held to the approval's validity too.
        timing = _check_timing(lab, planned)
        # Not stacked: an identical plan of this session that has not started
        # yet is the answer to this request.  Otherwise the session's budgets
        # apply - a plan that only waits is a job like any other.
        waiting = None if dry_run else lab._waiting(key)
        if waiting is None and not dry_run:
            lab.check_budget(ctx, needs_approval=bool(reasons) or any(p.needs_approval for p in planned))
    except LabmuxError as exc:
        lab.refused(
            ctx,
            exc,
            "protocol.rejected",
            name=name,
            steps=_summarise_steps(steps),
            request_id=ctx.request_id,
            error=exc.to_dict(),
        )
        raise
    summary = _plan_summary(lab, name, planned, timing, reasons)
    if dry_run:
        return summary
    if waiting is not None:
        lab.record(
            "protocol.duplicate",
            job=waiting.id,
            name=name,
            actor=ctx.actor,
            source=ctx.source,
            session=ctx.session_id,
            request_id=ctx.request_id,
        )
        if notes is not None:
            notes["duplicate_of_pending"] = True
        return waiting

    needs_approval = summary["needs_approval"]
    job = lab.jobs.create(
        kind="protocol",
        title=name,
        actor=ctx.actor,
        source=ctx.source,
        session=lab.history.owner(ctx),
        request_key=key,
        devices=_devices(planned),
        risk=summary["max_risk"],
        cancellable=True,
        steps=[p.record(n) for n, p in enumerate(planned, 1)],
        protocol_steps=[p.step.model_dump(mode="json", exclude_defaults=True) for p in planned],
        state=JobState.PENDING_APPROVAL if needs_approval else JobState.QUEUED,
    )
    try:
        lab.record(
            "protocol.requested",
            intent=True,
            job=job.id,
            name=name,
            actor=ctx.actor,
            source=ctx.source,
            session=ctx.session_id,
            request_id=ctx.request_id,
            steps=[p.line() for p in planned],
            needs_approval=needs_approval,
            reasons=list(reasons) or None,
        )
    except AuditError as exc:
        lab.fail_unrecorded(job, exc)
        raise
    # Registered as soon as it exists: an identical plan sent while this one waits is a repeat.
    lab.history.started(key, job.id)
    lab._start_job(
        job, _run(lab, job, planned, ctx, name, key=key, timing=timing, reasons=reasons), name=name, step=0
    )
    return job


def _summarise_steps(steps: object) -> Any:
    """A bounded summary of the steps of a refused protocol, for its record."""
    import json

    try:
        text = json.dumps(steps, default=repr)
    except (TypeError, ValueError, RecursionError):
        try:
            text = repr(steps)
        except RecursionError:
            return {"truncated": True, "note": "nested too deeply to record"}
    if len(text) <= 2000:
        return steps
    return {"truncated": True, "bytes": len(text), "head": text[:200]}


async def _run(
    lab: Lab,
    job: Job,
    planned: list[_Planned],
    ctx: CallContext,
    name: str,
    *,
    key: str,
    timing: _Timing,
    reasons: tuple[str, ...] = (),
) -> None:
    token = lab.jobs.bind(job)
    total = len(planned)
    current = 0
    covered: dict[int | None, str] = {}
    approved = False
    # Lab time the plan has taken since it was approved: the fixed waits as
    # planned, every other step - commands, conditions, readings - as long
    # as it really took.  A long command before a step that needs approval
    # makes that approval as old as a wait would.
    waited = 0.0
    try:
        if reasons or any(p.needs_approval for p in planned):
            commands = [
                (number, p.request, p.decision)
                for number, p in enumerate(planned, 1)
                if p.request is not None and p.decision is not None
            ]
            # What each instrument says about its step, asked all at once (each bounded).
            notes = await asyncio.gather(*(lab.instrument_context(request) for _, request, _ in commands))
            items: list[ApprovalItem] = [
                lab.approval_item(
                    request,
                    decision,
                    step=number,
                    earliest_start_s=timing.earliest[number - 1],
                    latest_start_s=timing.latest[number - 1],
                    instrument_notes=said,
                )
                for (number, request, decision), said in zip(commands, notes, strict=True)
            ]
            approval = ApprovalRequest.new(
                kind="protocol",
                title=name,
                items=items,
                actor=ctx.actor,
                source=ctx.source,
                job_id=job.id,
                timeout_s=lab.policy.approval_timeout_s,
                plan=[p.line() for p in planned],
                reasons=reasons,
                min_duration_s=timing.minimum,
                max_duration_s=timing.maximum,
            )
            job.approval_id = approval.id
            lab.jobs.transition(
                job, JobState.PENDING_APPROVAL, message="waiting for a human to approve the plan"
            )
            lab.record(
                "approval.requested", approval=approval.id, digest=approval.digest, job=job.id, protocol=name
            )
            verdict = await lab.approvals.request(approval, approver=ctx.approver, trust=ctx.approver_trust)
            # An intent record: an approval that is not on record is not acted on.
            lab.record(
                "approval.granted",
                intent=True,
                approval=approval.id,
                digest=approval.digest,
                job=job.id,
                protocol=name,
                approver=verdict.approver,
                channel=verdict.channel,
                comment=verdict.comment or None,
            )
            # What the approval covers, step by step: compared once more with
            # what is about to run when each step's turn comes.
            covered = {
                item.step: fingerprint(item.device_id, item.command, item.params) for item in approval.items
            }
            approved = True
        lab.jobs.transition(job, JobState.RUNNING, message=f"step 1 of {total}")
        lab.record("protocol.started", job=job.id, name=name)
        for current, plan in enumerate(planned, start=1):
            if approved and plan.needs_approval and waited > lab.policy.approval_valid_for_s:
                raise _stale_approval(lab, current, plan, waited)
            record = job.steps[current - 1]
            record["status"] = "running"
            job.progress = max(job.progress or 0.0, (current - 1) / total)
            lab.jobs.transition(job, JobState.RUNNING, message=f"step {current} of {total}: {plan.line()}")
            started = time.monotonic()
            # A command's progress is the step's: report_progress(f) shows (n - 1 + f) / N.
            part = lab.jobs.bind(job, base=(current - 1) / total, span=1 / total)
            try:
                outcome = await _run_step(lab, job, plan, ctx, covered.get(current))
            except _RanToItsEnd as ended:
                lab.jobs.unbind(part)
                # Not interrupted: what the step did stands, and is reported as such.
                if ended.error is None:
                    _succeeded(record, started, ended.result)
                else:
                    stopped = isinstance(ended.error, CommandStoppedError)
                    record["status"] = "cancelled" if stopped else "failed"
                    record["error"] = error_to_dict(ended.error)
                raise
            except BaseException as exc:
                lab.jobs.unbind(part)
                stopped = isinstance(exc, CommandStoppedError)
                record["status"] = (
                    "cancelled" if isinstance(exc, asyncio.CancelledError) or stopped else "failed"
                )
                if not isinstance(exc, asyncio.CancelledError):
                    record["error"] = error_to_dict(exc)
                elif job.device_stop is not None:
                    record["device_stop"] = job.device_stop
                raise
            lab.jobs.unbind(part)
            _succeeded(record, started, outcome)
            if isinstance(plan.step, WaitStep):
                waited += plan.step.wait_s
            else:
                waited += (time.monotonic() - started) * lab.time_scale
            # What is left of the plan: a stop of a device this job is done
            # with leaves it alone (see Lab.stop_device).
            job.devices = _devices(planned[current:])
        job.progress = 1.0
        job.result = {"steps_completed": total}
        lab.jobs.transition(job, JobState.SUCCEEDED, message=f"all {total} steps completed")
        lab.record("protocol.succeeded", job=job.id, name=name)
    except (asyncio.CancelledError, CommandStoppedError) as exc:
        # Cancelled, or the step in progress was stopped from elsewhere (a stop command of
        # its capability, the stop key on the instrument): the plan ends there either way.
        code = "cancelled"
        if isinstance(exc, CommandStoppedError):
            reason, code = exc.message, "stopped"
        else:
            if job.id in lab._stopped_by:
                del lab._stopped_by[job.id]
                code = "stopped"
            reason = lab._cancel_reasons.pop(job.id, "") or cancel_message(exc) or "cancelled"
        _skip_rest(job)
        where = "after" if isinstance(exc, _RanToItsEnd) and exc.error is None else "during"
        message = f"{reason} {where} step {current} of {total}" if current else reason
        job.error = job.cancellation(message, code=code)
        stopped = lab.estop.engaged or job.id in lab._forced
        if (not stopped or code == "stopped") and any(r["status"] == "succeeded" for r in job.steps):
            # Cancelling ends the plan; it does not take back what was done.
            job.error.setdefault(
                "hint",
                "The steps that completed are not undone: the devices are as those steps left "
                "them. Read their state, and use stop_device for anything that must not keep running.",
            )
        lab.jobs.transition(job, JobState.CANCELLED, message=job.error["message"])
        lab.record(
            "protocol.cancelled",
            job=job.id,
            name=name,
            step=current,
            reason=reason,
            device_stop=job.device_stop,
        )
    except _APPROVAL_ERRORS as exc:
        _skip_rest(job)
        job.error = exc.to_dict()
        if isinstance(exc, ApprovalDeniedError) and not current:
            lab.history.decline(
                ctx, _declined_commands(planned), str(exc.details.get("approver", "a person"))
            )
        lab.jobs.transition(job, JobState.DENIED, message=exc.message)
        lab.record("approval.denied", job=job.id, protocol=name, error=exc.to_dict())
    except Exception as exc:
        _skip_rest(job)
        error = error_to_dict(exc)
        if current:
            job.error = {
                **error,
                "message": f"step {current} of {total} failed: {error['message']}",
                "failed_step": current,
            }
            job.error.setdefault(
                "hint",
                "Earlier steps were carried out and later steps were not. Read the devices' "
                "state before deciding what to do next.",
            )
        else:  # it never came to the first step
            job.error = {**error, "message": f"{error['message']} (no step was run)"}
        lab.jobs.transition(job, JobState.FAILED, message=job.error["message"])
        lab.record("protocol.failed", job=job.id, name=name, step=current, error=error)
    finally:
        lab.history.finished(key, job.id, job.state is JobState.SUCCEEDED)
        lab.jobs.unbind(token)


def _stale_approval(lab: Lab, number: int, plan: _Planned, waited: float) -> ApprovalUnavailableError:
    """The refusal for a step whose approval is older than ``approval_valid_for_s`` when its turn comes.

    Validation already refuses a plan whose *fixed* waits put a step that
    needs approval beyond that time (see :func:`_check_timing`).  How long a
    command or a condition (``wait_until``) takes is known only when it is
    over; if the steps before this one took longer than that time, the
    approval does not stretch to cover it.
    """
    assert plan.request is not None
    valid_for = lab.policy.approval_valid_for_s
    return ApprovalUnavailableError(
        f"step {number} ({plan.request.label}) needs approval, and the steps since the plan was "
        f"approved took {duration_text(round(waited, 1))}; an approval is valid for "
        f"{duration_text(valid_for)}. Step {number} and the steps after it were not run",
        hint="The commands, conditions and waits before this step took longer than an approval "
        "lasts. Split the protocol there: submit the remaining steps as a new protocol once the "
        "steps before them are done, so that approval is asked when it is needed - by someone who "
        "can see what is on the instrument then.",
        details={"step": number, "waited_s": round(waited, 3), "approval_valid_for_s": valid_for},
    )


def _declined_commands(planned: Sequence[_Planned]) -> list[tuple[str, str]]:
    """What a person said no to when they declined this plan: ``(device id, command)`` pairs.

    The steps that were the reason they were asked.  If the plan as a whole
    was the reason (it repeats a recent run), every step that acts.
    """
    acting = [p.request for p in planned if p.request is not None and not p.request.read_only]
    flagged = [p.request for p in planned if p.request is not None and p.needs_approval]
    return [(r.device.id, r.spec.name) for r in (flagged or acting) if not r.spec.stop]


def _skip_rest(job: Job) -> None:
    for record in job.steps:
        if record["status"] == "pending":
            record["status"] = "not_run"


def _succeeded(record: dict[str, Any], started: float, outcome: Any) -> None:
    record["status"] = "succeeded"
    record["elapsed_s"] = round(time.monotonic() - started, 3)
    if outcome is not None:
        record["result"] = outcome


class _RanToItsEnd(asyncio.CancelledError):
    """The protocol was cancelled during a step that was not interrupted.

    The step ran to its end, so its own outcome - kept here - is what gets
    reported for it; the protocol ends all the same.
    """

    def __init__(self, result: Any = None, error: BaseException | None = None) -> None:
        super().__init__()
        self.result = result
        self.error = error


async def _see_out(lab: Lab, job: Job, request: CommandRequest, action: asyncio.Future[Any]) -> None:
    """Wait for the step of a protocol that is being cancelled to end.

    A step that can be interrupted is interrupted.  One that cannot is allowed
    to finish - unless a stop is behind the cancellation (the emergency stop,
    a device stop), which interrupts everything.  That can become true while
    we wait, so it is looked at again whenever the protocol is cancelled anew;
    being cancelled twice does not by itself interrupt anything.  A step that
    has not begun - it still waits for its device - is not started at all:
    the lab starts no command for a job that has been asked to cancel.
    """
    while not action.done():
        if request.spec.cancellable or lab.estop.engaged or job.id in lab._forced:
            action.cancel()
        try:
            await asyncio.wait([action])
        except asyncio.CancelledError:
            continue


async def _run_step(lab: Lab, job: Job, plan: _Planned, ctx: CallContext, covered: str | None = None) -> Any:
    """Run one step.  ``covered``: fingerprint of this step as the approved plan showed it."""
    step = plan.step
    if isinstance(step, WaitStep):
        await lab.sleep(step.wait_s)
        return None
    if isinstance(step, ReadStep):
        return await lab.read(step.read.device, step.read.properties)
    if isinstance(step, WaitUntilStep):
        return await _wait_until(lab, step.wait_until)

    assert isinstance(step, CommandStep)
    assert plan.request is not None
    # Check again, now against the lab's real state at this point of the run.
    request = dataclasses.replace(plan.request, ctx=ctx, dry_run=False, planning=False)
    fields: dict[str, Any] = {"job": job.id, "device": request.device.id, "command": request.spec.name}
    try:
        decision = await lab._admit(request)
        _history_check(lab, job, plan, request)
        if decision.verdict is Verdict.CONFIRM and not plan.needs_approval:
            raise ApprovalUnavailableError(
                f"{request.label} now needs approval that was not part of the approved plan",
                hint="Submit the remaining steps as a new protocol.",
            )
        action = asyncio.ensure_future(
            lab._perform(request, job, approved=plan.needs_approval, covered=covered)
        )
        try:
            result = await asyncio.shield(action)
        except asyncio.CancelledError:
            await _see_out(lab, job, request, action)
            if action.cancelled():
                # Interrupted.  If the command was running, the lab has stopped
                # its device before letting go of it (see Lab._perform).
                raise
            error = action.exception()
            if error is None:
                lab.record("command.succeeded", **fields)
            elif isinstance(error, CommandStoppedError):
                lab.record("command.cancelled", reason=error.message, **fields)
            else:
                lab.record("command.failed", error=error_to_dict(error), **fields)
            raise _RanToItsEnd(None if error is not None else action.result(), error) from None
    except asyncio.CancelledError:
        raise
    except CommandStoppedError as exc:
        # Stopped from elsewhere: not a failure, and the stop is what happened.
        lab.record("command.cancelled", reason=exc.message, **fields)
        raise
    except Exception as exc:
        lab.record("command.failed", error=error_to_dict(exc), **fields)
        raise
    lab.record("command.succeeded", **fields)
    return result


def _history_check(lab: Lab, job: Job, plan: _Planned, request: CommandRequest) -> None:
    """The repeat check of a command step when its turn comes (rule 7 of the pipeline, for a step).

    What the session did since the plan was checked counts as well:

    * a person declined this command on this device within the cool-down -
      the step is refused, as the command would be on its own
      (:func:`~labmux.safety.rules.declined_error`);
    * an identical action ran - or runs - in another job within the
      duplicate window, and it is not the one the approved plan showed as
      repeated: running the step would act a second time with nobody asked,
      so it is refused and the plan ends.  A step that repeats an earlier
      step of the same plan is part of the plan as it was read (and was put
      to a person with it, see :func:`_repeat_check`).
    """
    policy = lab.policy
    if request.device.simulated and not policy.confirm_simulated:
        return
    refusal = declined_error(lab, request)
    if refusal is not None:
        raise refusal
    if plan.repeatable:
        return
    earlier = lab.history.repeated(lab._history_key(request), policy.duplicate_window_s)
    if earlier is None or earlier.job_id in (job.id, plan.repeat_of):
        return
    raise ApprovalUnavailableError(
        f"{request.label} would act a second time: it is {earlier.describe()}. A repeat needs a "
        "person's approval, which is not part of this plan as it was approved",
        hint="Nothing was sent for this step, and the steps after it were not run. Read the device to "
        "see what the earlier action did; if the step is still needed, submit the remaining steps "
        "as a new protocol, so that the repeat is put to a person.",
        details={"repeats_job": earlier.job_id},
    )


async def _wait_until(lab: Lab, until: Until) -> dict[str, Any]:
    compare = COMPARISONS[until.op]
    deadline = time.monotonic() + until.timeout_s / lab.time_scale
    value: Any = None
    while True:
        held_back = lab._held_back_error(lab.device(until.device))
        if held_back is not None:  # not connected because of the emergency stop: say so
            raise held_back
        value = await lab.device(until.device).read(until.property)
        try:
            if compare(value, until.value):
                return {"value": value}
        except TypeError:
            raise InvalidParametersError(
                f"cannot compare {until.device}.{until.property} = {value_excerpt(value)} "
                f"with {value_excerpt(until.value)} using {until.op}",
                hint="The device returned a value of another type than its schema says; read the "
                "property (read_properties) and give a value of the type it returns.",
            ) from None
        if time.monotonic() >= deadline:
            raise CommandTimeoutError(
                f"{until.device}.{until.property} did not reach {until.op} {value_excerpt(until.value)} "
                f"within {until.timeout_s:g} s (last value: {value_excerpt(value)})",
                hint="The condition was not met, so the following steps were not run.",
            )
        pause = max(0.01, until.poll_s / lab.time_scale)
        await asyncio.sleep(min(pause, max(0.0, deadline - time.monotonic())))
