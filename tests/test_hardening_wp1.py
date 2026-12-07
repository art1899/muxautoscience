"""Hardening, work package 1: what happens at the moment of execution.

Regression tests for the safety review's findings SAF-1 to SAF-5, modelled on
the reviewer's reproducers.  They failed before the fix they belong to - all
but a handful that guard the other side, against a fix that goes too far: a
reading that is cancelled, a job withdrawn before it ran and a lab that is
merely closed stop nothing, and a shutdown must not hang on a stop that has
just ended.

The devices below are written the way a third-party driver author would write
them: their commands do no clean-up of their own, and once started the
instrument keeps running by itself - which is what most instruments do.  Some
get asyncio wrong the way such drivers do (``Careless``, ``Deaf``, ``Opaque``,
``Unhearing``): what the lab promises about stopping must not depend on the
driver passing an interruption on.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import Iterator, Mapping
from typing import Annotated, Any

import pytest

from conftest import Approver, make_lab
from labmux import CallContext, Device, JobState, Lab, Maturity, Q, Risk, SafetyPolicy, command, prop
from labmux.errors import CommunicationError, DeviceNotConnectedError, InterlockError
from labmux.jobs import Job
from labmux.model import DeviceState
from labmux.safety.rules import CommandRequest, Decision, SafetyRule, Verdict
from labmux.tools import Toolset
from toys import ToyHeaterShaker

pytestmark = pytest.mark.anyio


class Spinner(Device):
    """A pretend centrifuge: once started, the rotor turns until the instrument is told to stop."""

    driver = "toy.spinner"
    maturity = Maturity.VERIFIED

    def setup(self) -> None:
        self.lid_is_open = False
        self.rotor_rpm = 0.0
        self.stops = 0
        #: One round trip to the instrument, in seconds.
        self.stop_latency = 0.0
        self.stop_error: Exception | None = None
        #: This many of the next stops get no reply.
        self.failing_stops = 0
        #: Set by a test that needs the lid to be opening while it does something: opening then
        #: lasts until the test sets the event, however slow the machine (not 0.05 s).
        self.open_lid_until: asyncio.Event | None = None
        #: Watches that have begun.
        self.watching = 0
        self.log: list[str] = []

    async def stop(self) -> None:
        self.log.append("stop() begins")
        if self.stop_latency:
            await asyncio.sleep(self.stop_latency)
        if self.failing_stops:
            self.failing_stops -= 1
            raise CommunicationError("no reply to STOP")
        if self.stop_error is not None:
            raise self.stop_error
        self.stops += 1
        self.rotor_rpm = 0.0
        self.log.append("stop() done")

    async def precheck(self, command: str, params: Any) -> None:
        if command in ("spin", "spin_fast") and self.lid_is_open:
            raise InterlockError("the lid is open", hint="Close the lid first.")

    @command(risk=Risk.LOW)
    async def open_lid(self) -> None:
        """Open the lid (takes a moment)."""
        if self.open_lid_until is not None:
            await self.open_lid_until.wait()
        else:
            await asyncio.sleep(0.05)
        self.lid_is_open = True
        self.log.append("lid opened")

    @command(risk=Risk.LOW, long_running=True)
    async def spin(
        self,
        speed_rpm: Annotated[float, Q("rpm", ge=100, le=15000)],
        duration_s: Annotated[float, Q("s", gt=0, le=3600)] = 60,
    ) -> None:
        """Spin at the given speed for the given time."""
        self.log.append(f"spin started at {speed_rpm:g} rpm with lid_open={self.lid_is_open}")
        self.rotor_rpm = speed_rpm
        await asyncio.sleep(duration_s)
        self.rotor_rpm = 0.0

    @command(risk=Risk.MODERATE)
    async def spin_fast(self) -> None:
        """A short spin at full speed; risky enough to need a person's approval."""
        self.log.append(f"fast spin with lid_open={self.lid_is_open}")

    @command(risk=Risk.SAFE, long_running=True)
    async def watch(self, duration_s: Annotated[float, Q("s", gt=0, le=3600)] = 60) -> dict[str, Any]:
        """Watch the rotor for a while; acts on nothing."""
        self.watching += 1
        await asyncio.sleep(duration_s)
        return {"speed_rpm": self.rotor_rpm}

    @command(risk=Risk.LOW, timeout_s=0.05)
    async def balance(self, duration_s: Annotated[float, Q("s", gt=0, le=3600)] = 0.01) -> None:
        """Balance the rotor; has a hard time limit."""
        self.rotor_rpm = 200.0
        await asyncio.sleep(duration_s)
        self.rotor_rpm = 0.0

    @command(risk=Risk.LOW)
    async def slow_fail(self) -> None:
        """A move that loses the connection half way."""
        await asyncio.sleep(0.05)
        raise CommunicationError("link lost during the move")

    @command(risk=Risk.LOW, idempotent=True)
    async def nudge(self) -> None:
        """A small move."""
        self.log.append("nudge executed")

    @command(risk=Risk.LOW, allowed_while_busy=True, timeout_s=0.05)
    async def trim(self, duration_s: Annotated[float, Q("s", gt=0, le=3600)] = 0.01) -> None:
        """Adjust the speed of a run in progress; has a hard time limit."""
        await asyncio.sleep(duration_s)

    @prop
    async def lid_open(self) -> bool:
        """Whether the lid is open."""
        return self.lid_is_open

    @prop(unit="rpm")
    async def speed_rpm(self) -> float:
        """Rotor speed."""
        return self.rotor_rpm


class Arm(Device):
    """A pretend robot arm that notes where the centrifuge lid was when it moved."""

    driver = "toy.arm"
    maturity = Maturity.VERIFIED

    def setup(self) -> None:
        self.spinner: Spinner | None = None
        self.stops = 0
        #: One round trip to the instrument, in seconds.
        self.stop_latency = 0.0
        #: Set by a test that needs the move to be under way while it does something: the move
        #: then lasts until the test sets the event, however slow the machine (not 0.1 s).
        self.move_until: asyncio.Event | None = None
        self.log: list[str] = []

    async def stop(self) -> None:
        if self.stop_latency:
            await asyncio.sleep(self.stop_latency)
        self.stops += 1

    @command(risk=Risk.LOW)
    async def move(self, slot: int = 1) -> None:
        """Move to a slot (takes a moment)."""
        lid = self.spinner.lid_is_open if self.spinner is not None else None
        self.log.append(f"moved to slot {slot} with lid_open={lid}")
        if self.move_until is not None:
            await self.move_until.wait()
        else:
            await asyncio.sleep(0.1)


class ParkingShaker(ToyHeaterShaker):
    """A heater-shaker with a step that cannot be interrupted and lasts until the test lets it end.

    (Its ``home`` cannot be interrupted either, but it has a hard time limit of 0.2 s: on a slow
    machine the test could not count on catching it under way, nor on it ending in time.)
    """

    driver = "test.parking_shaker"

    def setup(self) -> None:
        super().setup()
        self.parked = asyncio.Event()

    @command(risk=Risk.MODERATE)
    async def park(self) -> None:
        """Park the plate clamp (cannot be interrupted)."""
        self.calls.append(("park", {}))
        await self.parked.wait()


def spinner_lab(policy: SafetyPolicy | None = None, **kwargs: Any) -> tuple[Lab, Spinner]:
    lab = Lab("hardening", policy=policy or SafetyPolicy(confirm_at="high"), **kwargs)
    spinner = Spinner("cf_1")
    lab.add_device(spinner)
    return lab, spinner


def events(lab: Lab, job_id: str | None = None) -> list[str]:
    return [r["event"] for r in lab.audit.recent(500) if job_id is None or r.get("job") == job_id]


async def until(condition: Any, timeout_s: float = 10.0) -> None:
    """Wait until ``condition()`` is true: for the thing itself, not for a time that a slow machine overruns."""
    async with asyncio.timeout(timeout_s):
        while not condition():
            await asyncio.sleep(0.005)


# ---------------------------------------------------------------- SAF-1: re-check under the device lock


async def test_device_precheck_runs_again_once_the_device_is_free() -> None:
    """Two tool calls issued together: the lid opens while the spin waits for the device."""
    lab, cf = spinner_lab()
    async with lab:
        tools = Toolset(lab)
        opened, spun = await asyncio.gather(
            tools.call("execute_command", {"device_id": "cf_1", "command": "open_lid"}),
            tools.call(
                "execute_command",
                {"device_id": "cf_1", "command": "spin", "params": {"speed_rpm": 12000, "duration_s": 0.01}},
            ),
        )
        assert opened.data["status"] == "succeeded"
        assert spun.is_error
        assert spun.data["status"] == "failed"
        assert spun.data["error"]["code"] == "interlock"
        assert spun.data["started"] is False
        assert "never started" in spun.data["next"]
        assert cf.log == ["lid opened"]
        assert cf.rotor_rpm == 0
        assert cf.state is DeviceState.IDLE


async def test_configured_interlocks_are_evaluated_again_under_the_device_lock() -> None:
    policy = SafetyPolicy.model_validate(
        {
            "confirm_at": "high",
            "interlocks": [
                {
                    "when": {"device": "arm_1", "command": "move"},
                    "require": {"device": "cf_1", "property": "lid_open", "equals": False},
                    "message": "the arm may only move while the centrifuge lid is closed",
                }
            ],
        }
    )
    lab, cf = spinner_lab(policy)
    arm = Arm("arm_1")
    arm.spinner = cf
    arm.move_until = asyncio.Event()  # the first move goes on until the lid has been opened
    lab.add_device(arm)
    async with lab:
        first = await lab.submit("arm_1", "move", {"slot": 1})
        await until(lambda: bool(arm.log))
        second = await lab.submit("arm_1", "move", {"slot": 2})  # admitted: the lid is still closed
        await until(lambda: second.state is JobState.QUEUED)
        assert (await lab.execute("cf_1", "open_lid")).state is JobState.SUCCEEDED
        arm.move_until.set()
        assert await first.wait(10) and await second.wait(10)
        assert first.state is JobState.SUCCEEDED
        assert second.state is JobState.FAILED
        assert second.error is not None
        assert second.error["code"] == "interlock"
        assert "lid is closed" in second.error["message"]
        assert second.started_at is None
        assert arm.log == ["moved to slot 1 with lid_open=False"]
        assert events(lab, second.id) == ["command.requested", "command.failed"]


async def test_a_command_queued_behind_a_failure_does_not_run_on_a_device_in_error() -> None:
    lab, cf = spinner_lab()
    async with lab:
        failing = await lab.submit("cf_1", "slow_fail")
        queued = await lab.submit("cf_1", "nudge")
        assert await failing.wait(10) and await queued.wait(10)
        assert failing.state is JobState.FAILED
        assert cf.state is DeviceState.ERROR
        assert queued.state is JobState.FAILED
        assert queued.error is not None
        assert queued.error["code"] == "device_not_connected"
        assert "error state" in queued.error["message"]
        assert queued.started_at is None
        assert cf.log == []


async def test_a_protocol_step_is_checked_again_under_the_device_lock() -> None:
    lab, cf = spinner_lab()
    cf.open_lid_until = asyncio.Event()  # the lid opens once the protocol has been admitted
    async with lab:
        opening = await lab.submit("cf_1", "open_lid")
        await until(lambda: opening.state is JobState.RUNNING)
        steps = [{"device": "cf_1", "command": "spin", "params": {"speed_rpm": 3000, "duration_s": 0.01}}]
        job = await lab.run_protocol(steps, name="spin down")
        assert isinstance(job, Job)
        cf.open_lid_until.set()
        assert await opening.wait(10)
        assert await job.wait(10)
        assert job.state is JobState.FAILED
        assert job.error is not None
        assert job.error["code"] == "interlock"
        assert job.error["failed_step"] == 1
        assert job.steps[0]["status"] == "failed"
        assert cf.log == ["lid opened"]
        assert "command.started" not in events(lab, job.id)


async def test_an_approved_command_is_checked_again_under_the_device_lock() -> None:
    lab, cf = spinner_lab(SafetyPolicy())  # the default policy: moderate risk needs a person
    approver = Approver(True)
    async with lab:
        opening = await lab.submit("cf_1", "open_lid")
        await asyncio.sleep(0.01)
        job = await lab.execute(
            "cf_1", "spin_fast", ctx=CallContext(actor="claude", approver=approver, approver_trust="operator")
        )
        assert await opening.wait(10)
        assert len(approver.requests) == 1  # asked and approved while the lid was still closed
        assert job.state is JobState.FAILED
        assert job.error is not None
        assert job.error["code"] == "interlock"
        assert job.started_at is None
        assert cf.log == ["lid opened"]
        assert "approval.granted" in events(lab, job.id)


class Counting(SafetyRule):
    """Counts how often it is consulted; has nothing to say."""

    name = "counting"

    def __init__(self) -> None:
        self.seen: list[bool] = []

    async def evaluate(self, request: CommandRequest, lab: Lab) -> Decision | None:
        self.seen.append(request.dry_run)
        return None


class CountingLive(Counting):
    name = "counting_live"
    state_dependent = True


async def test_only_state_dependent_rules_run_a_second_time() -> None:
    plain, live = Counting(), CountingLive()
    # One action per minute: were the rate limit consulted again under the
    # lock, it would refuse the very request that just used the quota.
    lab, _ = spinner_lab(SafetyPolicy(confirm_at="high", max_actions_per_minute=1), rules=[plain, live])
    async with lab:
        job = await lab.execute("cf_1", "nudge")
        assert job.state is JobState.SUCCEEDED
        assert plain.seen == [False]
        assert live.seen == [False, True]  # at submission, then as a dry run holding the lock


class WarmRotor(SafetyRule):
    """A custom rule that looks at the lab's live state: a spinning rotor needs a second pair of eyes."""

    name = "warm_rotor"
    state_dependent = True

    async def evaluate(self, request: CommandRequest, lab: Lab) -> Decision | None:
        if request.device.id != "arm_1":
            return None
        if await lab.device("cf_1").read("speed_rpm") > 0:
            return Decision(Verdict.CONFIRM, reasons=("the rotor is turning",), rules=(self.name,))
        return None


async def test_a_confirmation_that_becomes_necessary_under_the_lock_stops_an_unapproved_request() -> None:
    lab, cf = spinner_lab(rules=[WarmRotor()])
    arm = Arm("arm_1")
    lab.add_device(arm)
    approver = Approver(True)
    ctx = CallContext(actor="claude", approver=approver, approver_trust="operator")
    arm.move_until = asyncio.Event()  # the first move goes on until the rotor turns
    async with lab:
        first = await lab.submit("arm_1", "move", {"slot": 1}, ctx=ctx)
        await until(lambda: bool(arm.log))
        second = await lab.submit("arm_1", "move", {"slot": 2}, ctx=ctx)  # nobody needs to be asked yet
        await until(lambda: second.state is JobState.QUEUED)
        cf.rotor_rpm = 3000.0
        arm.move_until.set()
        assert await first.wait(10) and await second.wait(10)
        assert approver.requests == []
        assert second.state is JobState.DENIED
        assert second.error is not None
        assert second.error["code"] == "approval_unavailable"
        assert "the rotor is turning" in second.error["message"]
        assert second.started_at is None
        assert len(arm.log) == 1
        # Sent again, the request is put to a person - and, once approved, the
        # same answer from the rule under the lock no longer stands in its way.
        third = await lab.execute("arm_1", "move", {"slot": 3}, ctx=ctx)
        assert len(approver.requests) == 1
        assert third.state is JobState.SUCCEEDED
        assert len(arm.log) == 2


# ---------------------------------------------------------------- SAF-2: the emergency stop is unconditional


class Unprintable:
    def __str__(self) -> str:
        raise RuntimeError("no text for you")


def _nested(depth: int) -> Any:
    value: Any = "deep"
    for _ in range(depth):
        value = [value]
    return value


class _Unreadable(Mapping[str, Any]):
    """Arguments a front end handed over that cannot even be read."""

    def __getitem__(self, key: str) -> Any:
        raise RuntimeError("broken mapping")

    def __iter__(self) -> Iterator[str]:
        raise RuntimeError("broken mapping")

    def __len__(self) -> int:
        return 1


MALFORMED_STOPS: list[Any] = [
    {"reason": None},
    {"reason": 5},
    {"reason": ["smoke"]},
    {},
    None,
    {"reason": "smoke", "device_id": "hs_1"},  # an argument the tool does not have
    {"reason": "x" * 70_000},  # larger than any request the tools accept
    {"reason": _nested(40)},  # deeper than any request the tools accept
    ["smoke"],  # not even an object
    "smoke",
    _Unreadable(),
]


@pytest.mark.parametrize("arguments", MALFORMED_STOPS, ids=lambda a: repr(a)[:40])
async def test_no_malformed_argument_keeps_the_emergency_stop_tool_from_stopping(arguments: Any) -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    async with lab:
        hs = lab.device("hs_1")
        hs.speed = 900.0  # type: ignore[attr-defined]
        result = await Toolset(lab).call("emergency_stop", arguments)
        assert not result.is_error, result.data
        assert lab.estop.engaged
        assert hs.speed == 0  # type: ignore[attr-defined]
        assert hs.stops >= 1  # type: ignore[attr-defined]
        assert result.data["devices"]["hs_1"] == {"outcome": "stopped"}
        reason = lab.estop.reason
        assert reason and reason.isprintable() and len(reason) <= 500


async def test_the_reason_of_a_stop_is_optional_bounded_and_printable() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    async with lab:
        tools = Toolset(lab)
        spec = next(s for s in tools.specs() if s.name == "emergency_stop")
        assert spec.input_schema["required"] == []
        await tools.call("emergency_stop", {"reason": "smoke\n\x1b[31m from   the shaker\x00"})
        assert lab.estop.reason == "smoke [31m from the shaker"
        engaged = next(r for r in lab.audit.recent(50) if r["event"] == "estop.engaged")
        assert engaged["reason"] == "smoke [31m from the shaker"
    lab = make_lab()
    async with lab:
        await Toolset(lab).call("emergency_stop")
        assert lab.estop.reason == "no reason given"


@pytest.mark.parametrize(
    "reason", [None, 5, ["smoke"], "x" * 70_000, Unprintable()], ids=lambda r: repr(r)[:20]
)
async def test_lab_stops_whatever_it_is_given_as_a_reason(reason: Any) -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    async with lab:
        hs = lab.device("hs_1")
        hs.speed = 900.0  # type: ignore[attr-defined]
        summary = await lab.stop_device("hs_1", reason)
        assert summary["outcome"] == "stopped"
        assert hs.speed == 0 and hs.stops >= 1  # type: ignore[attr-defined]
        requested = next(r for r in lab.audit.recent(50) if r["event"] == "device.stop_requested")
        assert requested["reason"].isprintable() and len(requested["reason"]) <= 500

        hs.speed = 900.0  # type: ignore[attr-defined]
        summary = await lab.emergency_stop(reason)
        assert lab.estop.engaged
        assert summary["devices"]["hs_1"] == {"outcome": "stopped"}
        assert hs.speed == 0  # type: ignore[attr-defined]
        assert lab.estop.reason.isprintable() and len(lab.estop.reason) <= 500


async def test_emergency_stop_does_not_depend_on_a_well_formed_context() -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    async with lab:
        hs = lab.device("hs_1")
        hs.speed = 900.0  # type: ignore[attr-defined]
        await lab.emergency_stop("smoke", ctx="not a context")  # type: ignore[arg-type]
        assert lab.estop.engaged and hs.speed == 0  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "arguments",
    [
        {"device_id": "hs_1", "reason": None},
        {"device_id": "hs_1", "reason": 5},
        {"device_id": "hs_1", "reason": "smoke", "force": True},
        {"device_id": "hs_1", "reason": "x" * 70_000},
    ],
    ids=lambda a: repr(a)[:50],
)
async def test_stop_device_tool_checks_nothing_but_the_device_id(arguments: Any) -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    async with lab:
        hs = lab.device("hs_1")
        hs.speed = 900.0  # type: ignore[attr-defined]
        result = await Toolset(lab).call("stop_device", arguments)
        assert not result.is_error, result.data
        stop = {k: v for k, v in result.data.items() if k not in ("message", "properties_after_stop")}
        assert stop == {"device_id": "hs_1", "outcome": "stopped", "cancelled_jobs": []}
        assert "properties_after_stop" in result.data
        assert hs.speed == 0 and hs.stops >= 1  # type: ignore[attr-defined]
        assert not lab.estop.engaged


@pytest.mark.parametrize(
    "arguments",
    [
        {"device": "hs_1"},
        {"device_id": "hs_9"},
        {"device_id": ["hs_1"]},
        {"device_id": None},
        {},
        None,
        "hs_1",
    ],
    ids=lambda a: repr(a)[:30],
)
async def test_stop_device_with_an_id_that_does_not_resolve_points_to_the_emergency_stop(
    arguments: Any,
) -> None:
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    async with lab:
        result = await Toolset(lab).call("stop_device", arguments)
        assert result.is_error
        error = result.data["error"]
        assert error["code"] == "unknown_device"
        assert "emergency_stop" in error["hint"] and "no device id" in error["hint"]
        assert "hs_1" in error["hint"]  # and says which devices there are
        assert not lab.estop.engaged


async def test_a_cancelled_caller_loses_the_reply_not_the_emergency_stop() -> None:
    """An MCP client that gives up, a dropped web socket: the stop must still happen."""
    lab, cf = spinner_lab()
    cf.stop_latency = 0.1
    async with lab:
        job = await lab.submit("cf_1", "spin", {"speed_rpm": 12000, "duration_s": 600})
        await until(lambda: cf.rotor_rpm == 12000)
        call = asyncio.ensure_future(Toolset(lab).call("emergency_stop", {"reason": "rotor noise"}))
        await until(lambda: "stop() begins" in cf.log)  # the caller gives up while the stop is under way
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
        assert call.cancelled()
        assert lab.estop.engaged
        assert await job.wait(10)
        await until(lambda: "estop.completed" in events(lab))
        assert cf.stops >= 1
        assert cf.rotor_rpm == 0
        assert job.state is JobState.CANCELLED
        completed = next(r for r in lab.audit.recent(50) if r["event"] == "estop.completed")
        assert completed["devices"] == {"cf_1": {"outcome": "stopped"}}


async def test_a_cancelled_caller_loses_the_reply_not_the_device_stop() -> None:
    lab, cf = spinner_lab()
    cf.stop_latency = 0.1
    async with lab:
        cf.rotor_rpm = 5000.0
        call = asyncio.ensure_future(lab.stop_device("cf_1", "rotor noise"))
        await until(lambda: "stop() begins" in cf.log)  # the caller gives up while the stop is under way
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
        await until(lambda: "device.stopped" in events(lab))
        assert cf.stops == 1 and cf.rotor_rpm == 0
        stopped = next(r for r in lab.audit.recent(50) if r["event"] == "device.stopped")
        assert stopped["outcome"] == "stopped"


async def test_closing_the_lab_waits_for_a_stop_in_progress() -> None:
    lab, cf = spinner_lab()
    cf.stop_latency = 0.1
    await lab.start()
    cf.rotor_rpm = 5000.0
    call = asyncio.ensure_future(lab.emergency_stop("smoke"))
    await until(lambda: "stop() begins" in cf.log)  # the caller gives up while the stop is under way
    call.cancel()
    await asyncio.gather(call, return_exceptions=True)
    await lab.close()  # must not disconnect the device under the stop
    assert cf.stops == 1 and cf.rotor_rpm == 0
    recorded = events(lab)
    assert recorded.index("estop.completed") < recorded.index("lab.stopped")


def test_closing_the_lab_in_the_moment_a_stop_ends_does_not_hang() -> None:
    """The shutdown meets the end of a stop sequence at every possible turn of the event loop.

    Run in a thread of its own, because the failure this guards against is an
    event loop that spins without ever yielding: nothing inside it could
    report that.
    """

    async def close_after(turns: int) -> None:
        lab, cf = spinner_lab()
        await lab.start()
        cf.rotor_rpm = 5000.0
        stop = asyncio.ensure_future(lab.emergency_stop("smoke"))
        for _ in range(turns):
            await asyncio.sleep(0)
        await lab.close()
        await stop
        assert cf.stops == 1 and cf.rotor_rpm == 0

    async def every_turn() -> None:
        for turns in range(1, 12):
            await close_after(turns)

    failures: list[BaseException] = []

    def run() -> None:
        try:
            asyncio.run(every_turn())
        except BaseException as exc:
            failures.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(5)
    assert not worker.is_alive(), "Lab.close() never returned: it waits for a stop that has already ended"
    assert not failures, failures


class Stubborn(Device):
    """Its long command tidies up for a while when interrupted (parks a head, drains a line)."""

    driver = "toy.stubborn"
    maturity = Maturity.VERIFIED

    def setup(self) -> None:
        self.tidy_s = 0.1
        #: Set by a test that needs the tidying to outlast a time limit: it then goes on until the
        #: test sets this event, however slow the machine (tidy_s is not used).
        self.tidy_until: asyncio.Event | None = None
        #: Long commands that have begun (their handler is waiting to be interrupted).
        self.begun = 0
        #: Long commands that were interrupted and are tidying up.
        self.tidying = 0
        self.log: list[str] = []

    async def stop(self) -> None:
        self.log.append("stop()")

    async def _long(self) -> None:
        self.begun += 1
        try:
            await asyncio.sleep(600)
        except asyncio.CancelledError:
            self.tidying += 1
            if self.tidy_until is not None:
                await self.tidy_until.wait()
            else:
                await asyncio.sleep(self.tidy_s)
            self.log.append("handler acts on the instrument")
            raise

    @command(risk=Risk.LOW, long_running=True)
    async def run(self) -> None:
        """A long run."""
        await self._long()

    @command(risk=Risk.SAFE, long_running=True)
    async def observe(self) -> None:
        """A long observation, declared harmless by its author."""
        await self._long()


async def test_emergency_stop_waits_for_cancelled_jobs_and_stops_their_devices_again() -> None:
    lab = Lab("hardening", policy=SafetyPolicy(confirm_at="high"))
    dev = Stubborn("st_1")
    lab.add_device(dev)
    async with lab:
        job = await lab.submit("st_1", "run")
        await until(lambda: dev.begun > 0)  # it runs
        summary = await lab.emergency_stop("test")
        # When the stop reports, the job has ended and nothing was done to the
        # instrument after the last stop(): the one at once, by the emergency
        # stop, is followed by the one the interrupted command ends with.
        assert job.state is JobState.CANCELLED
        assert dev.log == ["stop()", "handler acts on the instrument", "stop()"]
        assert summary["cancelled_jobs"] == [job.id]
        assert summary["devices"] == {"st_1": {"outcome": "stopped"}}
        assert "jobs_still_running" not in summary
        assert "message" in summary and "warning" not in summary


async def test_a_stop_is_repeated_after_a_job_that_did_not_end_with_one() -> None:
    """A command that only reads is not followed by a stop of its own, so the stop sequence sends one."""
    lab = Lab("hardening", policy=SafetyPolicy(confirm_at="high"))
    dev = Stubborn("st_1")
    lab.add_device(dev)
    async with lab:
        job = await lab.submit("st_1", "observe")
        await until(lambda: dev.begun > 0)  # it runs
        summary = await lab.emergency_stop("test")
        assert job.state is JobState.CANCELLED
        assert job.error is not None and "details" not in job.error
        assert dev.log == ["stop()", "handler acts on the instrument", "stop()"]
        assert summary["devices"] == {"st_1": {"outcome": "stopped"}}
        completed = next(r for r in lab.audit.recent(50) if r["event"] == "estop.completed")
        assert completed["stopped_again"] == ["st_1"]


async def test_a_stop_is_repeated_after_a_job_whose_own_stop_failed() -> None:
    lab, cf = spinner_lab()
    async with lab:
        job = await lab.submit("cf_1", "spin", {"speed_rpm": 12000, "duration_s": 600})
        await until(lambda: cf.rotor_rpm == 12000)  # it runs
        cf.failing_stops = 2  # no reply to the stop of the sequence, none to the command's own
        summary = await lab.stop_device("cf_1", "noise")
        assert job.state is JobState.CANCELLED
        assert job.error is not None
        assert job.error["details"]["device_stop"]["outcome"] == "failed"
        assert cf.stops == 1 and cf.rotor_rpm == 0  # the third stop got its answer
        assert summary["outcome"] == "stopped"
        # It missed a stop all the same: an operator looks at it before it is used again.
        assert cf.state is DeviceState.ERROR


@pytest.mark.parametrize("how", ["stop_device", "emergency_stop"])
async def test_a_stop_does_not_repeat_the_stop_an_interrupted_command_ended_with(how: str) -> None:
    lab, cf = spinner_lab()
    async with lab:
        job = await lab.submit("cf_1", "spin", {"speed_rpm": 12000, "duration_s": 600})
        await until(lambda: cf.rotor_rpm == 12000)  # it runs
        if how == "stop_device":
            summary = await lab.stop_device("cf_1", "noise")
            assert summary == {"device_id": "cf_1", "outcome": "stopped", "cancelled_jobs": [job.id]}
        else:
            summary = await lab.emergency_stop("noise")
            assert summary["devices"] == {"cf_1": {"outcome": "stopped"}}
            assert summary["cancelled_jobs"] == [job.id]
        assert job.state is JobState.CANCELLED
        assert job.error is not None
        assert job.error["details"] == {"device_stop": {"device_id": "cf_1", "outcome": "stopped"}}
        # Once at once, by the stop.  Once by the command on its way out, after
        # its last word to the instrument.  A third stop would add nothing.
        assert cf.stops == 2 and cf.rotor_rpm == 0
        assert cf.state is DeviceState.IDLE
        assert not any(r.get("stopped_again") for r in lab.audit.recent(50))


async def test_emergency_stop_says_so_when_a_cancelled_job_is_still_running() -> None:
    lab = Lab("hardening", policy=SafetyPolicy(confirm_at="high", stop_timeout_s=0.05))
    dev = Stubborn("st_1")
    dev.tidy_until = asyncio.Event()  # it tidies up for longer than stop_timeout_s, until told
    lab.add_device(dev)
    async with lab:
        job = await lab.submit("st_1", "run")
        await until(lambda: dev.begun > 0)  # it runs
        summary = await lab.emergency_stop("test")
        assert not job.finished
        assert summary["jobs_still_running"] == [job.id]
        assert "message" not in summary  # no claim that everything is safe
        assert job.id in summary["warning"] and "st_1" in summary["warning"]
        completed = next(r for r in lab.audit.recent(50) if r["event"] == "estop.completed")
        assert completed["jobs_still_running"] == [job.id]
        dev.tidy_until.set()
        assert await job.wait(10)
        assert job.state is JobState.CANCELLED


class Careless(Device):
    """Its stop() cancels a helper task and awaits it unguarded: the cancellation comes out of stop()."""

    driver = "toy.careless"
    maturity = Maturity.VERIFIED

    def setup(self) -> None:
        self.told_to_stop = 0
        self.stop_sent = False

    async def stop(self) -> None:
        self.told_to_stop += 1
        helper = asyncio.ensure_future(asyncio.sleep(60))
        await asyncio.sleep(0)
        helper.cancel()
        await helper  # raises CancelledError, so the line below is never reached
        self.stop_sent = True

    @command(risk=Risk.LOW, long_running=True)
    async def run(self) -> None:
        """A long run."""
        await asyncio.sleep(600)


@pytest.mark.parametrize("how", ["emergency_stop", "stop_device", "cancel"])
async def test_a_stop_that_ends_in_a_cancellation_of_the_drivers_own_is_a_failed_stop(how: str) -> None:
    """Such a stop() takes neither the stop sequence nor its summary with it: the device did not confirm."""
    lab, cf = spinner_lab(SafetyPolicy(confirm_at="high", stop_timeout_s=0.2))
    bad = Careless("bad_1")
    lab.add_device(bad)
    async with lab:
        job = await lab.submit("bad_1", "run")
        spin = await lab.submit("cf_1", "spin", {"speed_rpm": 3000, "duration_s": 600})
        await until(lambda: cf.rotor_rpm == 3000)  # it runs
        if how == "emergency_stop":
            summary = await lab.emergency_stop("smoke")
            assert summary["devices"]["bad_1"]["outcome"] == "failed"
            assert "cancelled from within the driver" in summary["devices"]["bad_1"]["error"]
            assert summary["devices"]["cf_1"] == {"outcome": "stopped"}
            assert "NOT ALL DEVICES CONFIRMED A SAFE STATE: bad_1" in summary["warning"]
            assert "message" not in summary
            assert spin.state is JobState.CANCELLED and cf.rotor_rpm == 0
            assert "estop.completed" in events(lab)
        elif how == "stop_device":
            summary = await lab.stop_device("bad_1", "noise")
            assert summary["outcome"] == "failed"
            assert "bad_1 DID NOT CONFIRM A SAFE STATE" in summary["warning"]
            assert spin.state is JobState.RUNNING  # the rest of the lab carries on
        else:
            await lab.cancel(job.id)
        assert job.state is JobState.CANCELLED
        assert job.error is not None
        stop = job.error["details"]["device_stop"]
        assert stop["outcome"] == "failed" and "cancelled from within the driver" in stop["error"]
        assert "bad_1 DID NOT CONFIRM A SAFE STATE" in job.error["message"]
        assert bad.state is DeviceState.ERROR
        assert bad.told_to_stop >= 1 and not bad.stop_sent


class Deaf(Device):
    """Its stop() keeps trying while the instrument is silent, and takes no interruption for an answer."""

    driver = "toy.deaf"
    maturity = Maturity.VERIFIED

    def setup(self) -> None:
        self.answering = False
        self.attempts = 0

    async def stop(self) -> None:
        give_up = time.monotonic() + 1.5  # far beyond any time limit in these tests
        while not self.answering and time.monotonic() < give_up:
            self.attempts += 1
            with contextlib.suppress(BaseException):  # "the stop must get through"
                await asyncio.sleep(0.01)

    @command(risk=Risk.LOW, long_running=True)
    async def run(self) -> None:
        """A long run."""
        await asyncio.sleep(600)


@pytest.mark.parametrize("how", ["emergency_stop", "stop_device", "cancel"])
async def test_a_stop_that_ignores_its_time_limit_holds_nothing_up(how: str) -> None:
    """One device whose stop() will not return: the others are stopped, and the lab says what it knows."""
    lab, cf = spinner_lab(SafetyPolicy(confirm_at="high", stop_timeout_s=0.05))
    deaf = Deaf("df_1")
    lab.add_device(deaf)
    await lab.start()
    try:
        job = await lab.submit("df_1", "run")
        spin = await lab.submit("cf_1", "spin", {"speed_rpm": 3000, "duration_s": 600})
        await until(lambda: cf.rotor_rpm == 3000)  # it runs
        async with asyncio.timeout(10):  # not the deaf device's stop, which never answers
            if how == "emergency_stop":
                summary = await lab.emergency_stop("smoke")
                assert summary["devices"]["cf_1"] == {"outcome": "stopped"}
                assert summary["devices"]["df_1"]["outcome"] == "failed"
                assert "no confirmation within 0.05 s" in summary["devices"]["df_1"]["error"]
                assert "NOT ALL DEVICES CONFIRMED A SAFE STATE: df_1" in summary["warning"]
                assert spin.state is JobState.CANCELLED and cf.rotor_rpm == 0
            elif how == "stop_device":
                summary = await lab.stop_device("df_1", "noise")
                assert summary["outcome"] == "failed"
                assert "df_1 DID NOT CONFIRM A SAFE STATE" in summary["warning"]
            else:
                await lab.cancel(job.id)
            assert await job.wait(10)
        assert job.state is JobState.CANCELLED
        assert job.error is not None
        assert job.error["details"]["device_stop"]["outcome"] == "failed"
        assert "df_1 DID NOT CONFIRM A SAFE STATE" in job.error["message"]
        assert deaf.state is DeviceState.ERROR
        assert deaf.attempts >= 1
        async with asyncio.timeout(10):  # not the deaf device's stop, which never answers
            await lab.close()
    finally:
        deaf.answering = True  # lets whatever is left of those stops end
        await asyncio.sleep(0.03)
        await lab.close()


async def test_a_job_cancelled_before_its_first_step_is_closed() -> None:
    lab, cf = spinner_lab(SafetyPolicy(confirm_at="high", stop_timeout_s=0.5))
    async with lab:
        job = await lab.submit("cf_1", "nudge")
        await lab.cancel(
            job.id, ctx=CallContext(actor="pat", operator=True)
        )  # same turn of the loop: the task has not started
        assert job.state is JobState.CANCELLED
        assert job.error == {"code": "cancelled", "message": "cancelled by pat", "retryable": False}
        assert await job.wait()  # a waiter without a timeout returns
        assert events(lab, job.id) == ["command.requested", "command.cancelled"]
        assert cf.log == []

        second = await lab.submit("cf_1", "nudge")
        summary = await lab.emergency_stop("test")
        assert summary["cancelled_jobs"] == [second.id]
        assert second.state is JobState.CANCELLED
        assert second.error is not None and second.error["message"] == "emergency stop"
        assert lab.jobs.active() == []
        assert "nudge executed" not in cf.log


async def test_a_protocol_cancelled_before_its_first_step_is_closed() -> None:
    lab, cf = spinner_lab()
    async with lab:
        job = await lab.run_protocol([{"device": "cf_1", "command": "nudge"}], name="nudge")
        assert isinstance(job, Job)
        await lab.cancel(job.id)
        assert job.state is JobState.CANCELLED
        assert await job.wait()
        assert [s["status"] for s in job.steps] == ["not_run"]
        assert events(lab, job.id) == ["protocol.requested", "protocol.cancelled"]
        assert lab.jobs.active() == []
        assert cf.log == []


# --------------------------------------------------------------- SAF-4: cancelling a job stops the instrument


async def test_cancelling_a_running_command_stops_the_instrument() -> None:
    lab, cf = spinner_lab()
    async with lab:
        tools = Toolset(lab)
        assert cf.commands["spin"].cancellable  # the default for a long-running command
        started = await tools.call(
            "execute_command",
            {
                "device_id": "cf_1",
                "command": "spin",
                "params": {"speed_rpm": 12000, "duration_s": 600},
                "wait_s": 0.05,
            },
        )
        assert started.data["status"] == "running" and cf.rotor_rpm == 12000
        queued = await lab.submit("cf_1", "nudge")  # waits for the device
        pat = CallContext(actor="pat", operator=True)  # not the job's own session: an operator
        result = await tools.call("cancel_job", {"job_id": started.data["job_id"]}, pat)
        assert result.data["status"] == "cancelled"
        assert result.data["error"] == {
            "code": "cancelled",
            "message": "cancelled by pat",
            "retryable": False,
            "details": {"device_stop": {"device_id": "cf_1", "outcome": "stopped"}},
        }
        assert cf.rotor_rpm == 0 and cf.stops == 1
        assert await queued.wait(10) and queued.state is JobState.SUCCEEDED
        # The stop went out while the device was still held: before the next command.
        assert cf.log.index("stop() done") < cf.log.index("nudge executed")
        assert cf.state is DeviceState.IDLE
        stopped = next(r for r in lab.audit.recent(50) if r["event"] == "device.stopped")
        assert stopped["device"] == "cf_1" and stopped["job"] == started.data["job_id"]
        assert stopped["outcome"] == "stopped" and "cancelled" in stopped["cause"]
        cancelled = next(r for r in lab.audit.recent(50) if r["event"] == "command.cancelled")
        assert cancelled["device_stop"] == {"device_id": "cf_1", "outcome": "stopped"}


async def test_cancelling_a_protocol_stops_the_instrument_of_the_step_in_progress() -> None:
    lab, cf = spinner_lab()
    async with lab:
        steps = [
            {"device": "cf_1", "command": "spin", "params": {"speed_rpm": 9000, "duration_s": 600}},
            {"device": "cf_1", "command": "nudge"},
        ]
        job = await lab.run_protocol(steps, name="spin down")
        assert isinstance(job, Job)
        await asyncio.sleep(0.05)
        assert cf.rotor_rpm == 9000
        await lab.cancel(job.id, ctx=CallContext(actor="pat", operator=True))
        assert job.state is JobState.CANCELLED
        assert cf.rotor_rpm == 0 and cf.stops == 1
        assert job.error is not None
        assert job.error["message"] == "cancelled by pat during step 1 of 2"
        assert job.error["details"] == {"device_stop": {"device_id": "cf_1", "outcome": "stopped"}}
        assert [s["status"] for s in job.steps] == ["cancelled", "not_run"]
        assert job.steps[0]["device_stop"] == {"device_id": "cf_1", "outcome": "stopped"}
        assert cf.state is DeviceState.IDLE
        assert "nudge executed" not in cf.log


@pytest.mark.parametrize("failure", ["error", "silence"])
async def test_a_cancellation_whose_stop_fails_does_not_read_as_safe(failure: str) -> None:
    lab, cf = spinner_lab(SafetyPolicy(confirm_at="high", stop_timeout_s=0.05))
    async with lab:
        job = await lab.submit("cf_1", "spin", {"speed_rpm": 12000, "duration_s": 600})
        await until(lambda: cf.rotor_rpm == 12000)  # it runs
        if failure == "error":
            cf.stop_error = CommunicationError("no reply to STOP")
        else:
            cf.stop_latency = 5.0
        pat = CallContext(actor="pat", operator=True)
        result = await Toolset(lab).call("cancel_job", {"job_id": job.id}, pat)
        assert result.data["status"] == "cancelled"
        error = result.data["error"]
        assert error["details"]["device_stop"]["outcome"] == "failed"
        assert error["details"]["device_stop"]["error"]
        assert "cf_1 DID NOT CONFIRM A SAFE STATE" in error["message"]
        assert "person must check" in error["hint"]
        assert cf.rotor_rpm == 12000  # the instrument is in fact still running ...
        assert cf.state is DeviceState.ERROR  # ... and labmux does not pretend otherwise
        assert cf.last_error is not None and "did not confirm" in cf.last_error["message"]
        status = lab.status()["devices"]["cf_1"]
        assert status["state"] == "error" and "did not confirm" in status["error"]["message"]
        refused = await Toolset(lab).call("execute_command", {"device_id": "cf_1", "command": "nudge"})
        assert refused.data["error"]["code"] == "device_not_connected"
        # Stopping is still possible, and reading too.
        cf.stop_error, cf.stop_latency = None, 0.0
        assert (await lab.stop_device("cf_1"))["outcome"] == "stopped"
        assert (await lab.read("cf_1", ["speed_rpm"]))["speed_rpm"]["value"] == 0


async def test_cancelling_a_command_that_only_reads_stops_nothing() -> None:
    lab, cf = spinner_lab()
    async with lab:
        cf.rotor_rpm = 3000.0
        job = await lab.submit("cf_1", "watch", {"duration_s": 600})
        await until(lambda: cf.watching > 0)  # it runs
        await lab.cancel(job.id)
        assert job.state is JobState.CANCELLED
        assert job.error == {"code": "cancelled", "message": "cancelled by local", "retryable": False}
        assert cf.stops == 0 and cf.rotor_rpm == 3000


async def test_a_job_withdrawn_before_it_ran_stops_nothing() -> None:
    lab, cf = spinner_lab(SafetyPolicy(confirm_at="high", busy_wait_s=1))
    async with lab:
        # A second of spin: still under way while the test looks, however slow the machine.
        running = await lab.submit("cf_1", "spin", {"speed_rpm": 3000, "duration_s": 1.0})
        await until(lambda: cf.rotor_rpm == 3000)
        queued = await lab.submit("cf_1", "nudge")
        await until(lambda: queued.state is JobState.QUEUED)
        await lab.cancel(queued.id)
        assert queued.state is JobState.CANCELLED
        assert queued.error is not None and "details" not in queued.error
        assert cf.stops == 0 and cf.rotor_rpm == 3000  # the spin in progress is not touched
        assert await running.wait(10) and running.state is JobState.SUCCEEDED


async def test_a_second_cancellation_does_not_cut_the_stop_short() -> None:
    lab, cf = spinner_lab()
    cf.stop_latency = 0.1
    async with lab:
        job = await lab.submit("cf_1", "spin", {"speed_rpm": 12000, "duration_s": 600})
        await until(lambda: cf.rotor_rpm == 12000)  # it runs
        queued = await lab.submit("cf_1", "nudge")
        first = asyncio.ensure_future(lab.cancel(job.id))
        await until(lambda: "stop() begins" in cf.log)  # the stop is on its way to the instrument ...
        second = asyncio.ensure_future(lab.cancel(job.id))  # ... when somebody cancels again
        await asyncio.gather(first, second)
        assert job.state is JobState.CANCELLED
        assert cf.stops == 1 and cf.rotor_rpm == 0
        assert job.error is not None
        assert job.error["details"]["device_stop"] == {"device_id": "cf_1", "outcome": "stopped"}
        assert await queued.wait(10)
        assert cf.log.index("stop() done") < cf.log.index("nudge executed")


async def test_a_step_that_cannot_be_interrupted_finishes_and_is_not_stopped() -> None:
    lab = Lab("hardening", policy=SafetyPolicy(confirm_at=None))
    hs = ParkingShaker("hs_1")
    lab.add_device(hs)
    async with lab:
        steps = [
            {"device": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": 37}},
            {"device": "hs_1", "command": "park"},
            {"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 300}},
        ]
        job = await lab.run_protocol(steps, name="p")
        assert isinstance(job, Job)
        await until(lambda: job.steps[1]["status"] == "running")
        first = asyncio.ensure_future(lab.cancel(job.id))
        await asyncio.sleep(0)
        # asking twice must not turn into an interruption
        second = asyncio.ensure_future(lab.cancel(job.id))
        await asyncio.sleep(0)
        hs.parked.set()  # the step ends by itself, after both
        await second
        await first
        assert job.state is JobState.CANCELLED
        assert [s["status"] for s in job.steps] == ["succeeded", "succeeded", "not_run"]
        assert hs.stops == 0
        assert job.error is not None and "details" not in job.error
        # What the completed steps did is still in effect, and the job says so.
        assert hs.target == 37
        assert "not undone" in job.error["hint"] and "stop_device" in job.error["hint"]


async def test_closing_the_lab_cancels_jobs_and_stops_no_device() -> None:
    """Closing the software is not a stop: the instruments are left as they are."""
    lab, cf = spinner_lab()
    idle = Spinner("cf_2")
    lab.add_device(idle)
    await lab.start()
    idle.rotor_rpm = 100.0  # set going earlier; no job is attached to it any more
    job = await lab.submit("cf_1", "spin", {"speed_rpm": 12000, "duration_s": 600})
    watching = await lab.submit("cf_1", "watch", {"duration_s": 600})
    await until(lambda: cf.watching > 0)  # it runs
    await lab.close()
    assert job.state is JobState.CANCELLED and watching.state is JobState.CANCELLED
    # Not a word about a stop of the device, because there was none.
    assert job.error == {"code": "cancelled", "message": "the lab is shutting down", "retryable": False}
    assert cf.stops == 0 and cf.rotor_rpm == 12000
    assert idle.stops == 0 and idle.rotor_rpm == 100
    assert cf.state is DeviceState.DISCONNECTED and idle.state is DeviceState.DISCONNECTED
    recorded = events(lab)
    assert "device.stopped" not in recorded and recorded[-1] == "lab.stopped"


async def test_a_cancellation_under_way_is_seen_through_when_the_lab_closes() -> None:
    """Somebody cancelled the job just before the shutdown: that stop is theirs, and it is sent."""
    lab = Lab("hardening", policy=SafetyPolicy(confirm_at="high"))
    dev = Stubborn("st_1")
    dev.tidy_until = asyncio.Event()  # it tidies up until the lab has begun to close
    lab.add_device(dev)
    await lab.start()
    job = await lab.submit("st_1", "run")
    await until(lambda: dev.begun > 0)  # it runs
    cancelling = asyncio.ensure_future(lab.cancel(job.id, ctx=CallContext(actor="pat", operator=True)))
    await until(lambda: dev.tidying > 0)  # the command is still tidying up ...
    closing = asyncio.ensure_future(lab.close())  # ... when the lab closes
    await asyncio.sleep(0)  # (close takes note at once that the lab is closing)
    dev.tidy_until.set()
    await closing
    await cancelling
    assert job.state is JobState.CANCELLED
    assert job.error is not None
    assert job.error["message"] == "cancelled by pat"
    assert job.error["details"] == {"device_stop": {"device_id": "st_1", "outcome": "stopped"}}
    assert dev.log[-1] == "stop()"


@pytest.mark.parametrize("how", ["cancel", "stop_device", "emergency_stop"])
async def test_a_job_cancelled_or_stopped_while_the_lab_closes_ends_with_a_stop(how: str) -> None:
    """The shutdown lets a job go without a stop only as long as nobody asks for more."""
    lab = Lab("hardening", policy=SafetyPolicy(confirm_at="high"))
    dev = Stubborn("st_1")
    dev.tidy_until = asyncio.Event()  # it tidies up until somebody has asked for more
    lab.add_device(dev)
    await lab.start()
    job = await lab.submit("st_1", "run")
    await until(lambda: dev.begun > 0)  # it runs
    closing = asyncio.ensure_future(lab.close())
    await until(lambda: dev.tidying > 0)  # the shutdown has cancelled the job, which is still tidying up ...
    asked: asyncio.Future[Any]
    if how == "cancel":  # ... when somebody wants it cancelled, or the device stopped
        asked = asyncio.ensure_future(lab.cancel(job.id, ctx=CallContext(actor="pat", operator=True)))
    elif how == "stop_device":
        asked = asyncio.ensure_future(lab.stop_device("st_1", "smoke"))
    else:
        asked = asyncio.ensure_future(lab.emergency_stop("smoke"))
    await until(lambda: "stop()" in dev.log or how == "cancel")  # (cancel takes note at once)
    await asyncio.sleep(0)
    dev.tidy_until.set()
    answer = await asked
    if how == "stop_device":
        assert answer["outcome"] == "stopped"
    elif how == "emergency_stop":
        assert answer["devices"] == {"st_1": {"outcome": "stopped"}}
    await closing
    assert job.state is JobState.CANCELLED
    assert job.error is not None
    assert job.error["message"] != "the lab is shutting down"
    assert job.error["details"] == {"device_stop": {"device_id": "st_1", "outcome": "stopped"}}
    assert dev.log[-1] == "stop()"
    assert dev.state is DeviceState.DISCONNECTED


async def test_an_emergency_stop_before_closing_leaves_everything_at_rest() -> None:
    lab, cf = spinner_lab()
    await lab.start()
    job = await lab.submit("cf_1", "spin", {"speed_rpm": 12000, "duration_s": 600})
    await until(lambda: cf.rotor_rpm == 12000)  # it runs
    await lab.emergency_stop("closing for the day")
    await lab.close()
    assert job.state is JobState.CANCELLED
    assert cf.rotor_rpm == 0 and cf.stops >= 1


async def test_emergency_stop_stops_again_after_a_job_that_would_not_end_in_time() -> None:
    lab = Lab("hardening", policy=SafetyPolicy(confirm_at="high", stop_timeout_s=0.05))
    dev = Stubborn("st_1")
    dev.tidy_until = asyncio.Event()  # it tidies up for longer than stop_timeout_s, until told
    lab.add_device(dev)
    async with lab:
        job = await lab.submit("st_1", "run")
        await until(lambda: dev.begun > 0)  # it runs
        summary = await lab.emergency_stop("test")
        assert summary["jobs_still_running"] == [job.id]
        dev.tidy_until.set()
        assert await job.wait(10)
        # The job's own way out ends with a stop, after the last thing its handler did.
        assert dev.log[-2:] == ["handler acts on the instrument", "stop()"]
        assert job.error is not None
        assert job.error["details"]["device_stop"] == {"device_id": "st_1", "outcome": "stopped"}


class Opaque(Device):
    """A pretend stirrer whose commands do not pass an interruption on.

    ``mode`` says what they make of it instead: ``"swallow"`` - catch it and
    return as if the run were over; ``"fail"`` - tidy up and fail in the
    attempt; ``"own"`` - end in a cancellation nobody asked for.  Once
    started, the instrument runs on by itself.
    """

    driver = "toy.opaque"
    maturity = Maturity.VERIFIED

    def setup(self) -> None:
        self.mode = "swallow"
        self.running = False
        self.listening = False
        self.stops = 0

    async def stop(self) -> None:
        self.stops += 1
        self.running = False

    async def _wait(self, duration_s: float) -> dict[str, Any]:
        if self.mode == "own":
            helper = asyncio.ensure_future(asyncio.sleep(60))
            await asyncio.sleep(0.01)
            helper.cancel()
            await helper
        try:
            await asyncio.sleep(duration_s)
        except asyncio.CancelledError:
            if self.mode == "fail":
                raise CommunicationError("no reply while tidying up") from None
        return {"finished": True}

    @command(risk=Risk.LOW, long_running=True)
    async def stir(self) -> dict[str, Any]:
        """Stir until told otherwise."""
        self.running = True
        return await self._wait(600)

    @command(risk=Risk.LOW, timeout_s=0.05)
    async def pulse(self) -> dict[str, Any]:
        """A short pulse; has a hard time limit."""
        self.running = True
        return await self._wait(5)

    @command(risk=Risk.SAFE, long_running=True)
    async def listen(self) -> dict[str, Any]:
        """Listen for a while; acts on nothing."""
        self.listening = True
        return await self._wait(600)


def opaque_lab(mode: str) -> tuple[Lab, Opaque]:
    lab = Lab("hardening", policy=SafetyPolicy(confirm_at="high"))
    dev = Opaque("mx_1")
    dev.mode = mode
    lab.add_device(dev)
    return lab, dev


@pytest.mark.parametrize("mode", ["swallow", "fail"])
@pytest.mark.parametrize("how", ["cancel", "stop_device", "emergency_stop"])
async def test_an_interrupted_command_is_stopped_whatever_its_handler_made_of_the_interruption(
    how: str, mode: str
) -> None:
    lab, dev = opaque_lab(mode)
    async with lab:
        job = await lab.submit("mx_1", "stir")
        await until(lambda: dev.running)  # it runs
        assert dev.running
        if how == "cancel":
            await lab.cancel(job.id, ctx=CallContext(actor="pat", operator=True))
        elif how == "stop_device":
            await lab.stop_device("mx_1", "noise")
        else:
            await lab.emergency_stop("smoke")
        # Neither "succeeded" nor merely "failed": it was cancelled, and its device was stopped.
        assert job.state is JobState.CANCELLED
        assert job.result is None
        assert job.error is not None
        assert job.error["details"] == {"device_stop": {"device_id": "mx_1", "outcome": "stopped"}}
        assert not dev.running
        assert dev.stops == (1 if how == "cancel" else 2)
        assert dev.state is DeviceState.IDLE
        assert events(lab, job.id)[-2:] == ["device.stopped", "command.cancelled"]


@pytest.mark.parametrize("mode", ["swallow", "fail"])
async def test_a_command_past_its_time_limit_is_stopped_whatever_its_handler_made_of_the_interruption(
    mode: str,
) -> None:
    lab, dev = opaque_lab(mode)
    async with lab:
        job = await lab.execute("mx_1", "pulse")
        assert job.state is JobState.FAILED
        assert job.error is not None
        assert job.error["code"] == "timeout"
        assert job.error["details"]["device_stop"] == {"device_id": "mx_1", "outcome": "stopped"}
        assert dev.stops == 1 and not dev.running
        assert dev.state is DeviceState.IDLE


async def test_a_protocol_step_that_swallows_its_cancellation_is_stopped() -> None:
    lab, dev = opaque_lab("swallow")
    async with lab:
        protocol = await lab.run_protocol([{"device": "mx_1", "command": "stir"}, {"wait_s": 5}], name="mix")
        assert isinstance(protocol, Job)
        await until(lambda: dev.running)  # step 1 runs
        await lab.cancel(protocol.id)
        assert protocol.state is JobState.CANCELLED
        assert protocol.error is not None and "during step 1 of 2" in protocol.error["message"]
        assert [step["status"] for step in protocol.steps] == ["cancelled", "not_run"]
        assert protocol.steps[0]["device_stop"] == {"device_id": "mx_1", "outcome": "stopped"}
        assert dev.stops == 1 and not dev.running


async def test_a_reading_that_swallows_its_cancellation_is_cancelled_and_stops_nothing() -> None:
    lab, dev = opaque_lab("swallow")
    async with lab:
        job = await lab.submit("mx_1", "listen")
        await until(lambda: dev.listening)  # it runs
        await lab.cancel(job.id)
        assert job.state is JobState.CANCELLED
        assert job.error is not None and "details" not in job.error
        assert dev.stops == 0


async def test_closing_the_lab_lets_go_of_a_command_that_swallows_its_cancellation() -> None:
    lab, dev = opaque_lab("swallow")
    await lab.start()
    job = await lab.submit("mx_1", "stir")
    await until(lambda: dev.running)  # it runs
    await lab.close()
    assert job.state is JobState.CANCELLED
    assert job.error == {"code": "cancelled", "message": "the lab is shutting down", "retryable": False}
    assert dev.stops == 0 and dev.running


async def test_a_command_that_ends_in_a_cancellation_of_its_own_is_stopped() -> None:
    """Nobody cancelled it, but it did not run to its end either."""
    lab, dev = opaque_lab("own")
    async with lab:
        job = await lab.execute("mx_1", "stir")
        assert job.state is JobState.CANCELLED
        assert job.error is not None
        assert job.error["details"] == {"device_stop": {"device_id": "mx_1", "outcome": "stopped"}}
        assert dev.stops == 1 and not dev.running


async def test_a_cancelled_protocol_does_not_start_the_step_it_was_waiting_to_start() -> None:
    """The step could not be interrupted once it ran - but it has not begun: it waits for the device."""
    lab, cf = spinner_lab()
    async with lab:
        # A second of spin: the protocol's step still waits behind it when it is cancelled.
        spin = await lab.submit("cf_1", "spin", {"speed_rpm": 3000, "duration_s": 1.0})
        await until(lambda: cf.rotor_rpm == 3000)  # it runs
        protocol = await lab.run_protocol([{"device": "cf_1", "command": "nudge"}], name="after the spin")
        assert isinstance(protocol, Job)
        await until(lambda: protocol.state is JobState.RUNNING)  # its step is waiting for the centrifuge
        cancelling = asyncio.ensure_future(
            lab.cancel(protocol.id, ctx=CallContext(actor="pat", operator=True))
        )
        assert await spin.wait(10)
        assert spin.state is JobState.SUCCEEDED  # nobody touched the run it was waiting behind
        await cancelling
        assert protocol.state is JobState.CANCELLED
        assert "nudge executed" not in cf.log
        assert protocol.steps[0]["status"] == "cancelled"
        assert "command.started" not in events(lab, protocol.id)
        assert cf.stops == 0  # nothing of the protocol's ever ran, so there was nothing to stop


class Unhearing(Device):
    """Its precheck and its readings ask the instrument - and carry on whatever interrupts them."""

    driver = "toy.unhearing"
    maturity = Maturity.VERIFIED

    def setup(self) -> None:
        self.started = 0
        self.stops = 0

    async def _ask(self) -> None:
        with contextlib.suppress(asyncio.CancelledError):  # the slip: an interruption, ignored
            await asyncio.sleep(0.05)

    async def stop(self) -> None:
        self.stops += 1

    async def precheck(self, command: str, params: Any) -> None:
        await self._ask()

    @command(risk=Risk.LOW)
    async def start(self) -> None:
        """Start the instrument."""
        self.started += 1

    @prop
    async def ready(self) -> bool:
        """Whether the instrument is ready; asking takes a moment."""
        await self._ask()
        return True


async def test_a_job_that_was_asked_to_cancel_starts_nothing_even_if_nobody_passed_that_on() -> None:
    """The cancellation arrives during the driver's precheck, which swallows it."""
    lab = Lab("hardening", policy=SafetyPolicy(confirm_at="high"))
    dev = Unhearing("uh_1")
    lab.add_device(dev)
    async with lab:
        job = await lab.submit("uh_1", "start")
        await asyncio.sleep(0.02)  # the job holds the device and is checking once more
        assert job.state is JobState.QUEUED
        await lab.cancel(job.id, ctx=CallContext(actor="pat", operator=True))
        assert job.state is JobState.CANCELLED
        assert job.error == {"code": "cancelled", "message": "cancelled by pat", "retryable": False}
        assert job.started_at is None
        assert dev.started == 0 and dev.stops == 0
        assert "command.started" not in events(lab, job.id)
        assert dev.state is DeviceState.IDLE


async def test_a_cancelled_protocol_starts_no_further_command_even_if_a_reading_swallowed_that() -> None:
    lab = Lab("hardening", policy=SafetyPolicy(confirm_at="high"))
    dev = Unhearing("uh_1")
    lab.add_device(dev)
    async with lab:
        steps = [
            {
                "wait_until": {
                    "device": "uh_1",
                    "property": "ready",
                    "op": "==",
                    "value": True,
                    "timeout_s": 5,
                }
            },
            {"device": "uh_1", "command": "start"},
        ]
        protocol = await lab.run_protocol(steps, name="go")
        assert isinstance(protocol, Job)
        await asyncio.sleep(0.02)  # in the middle of the reading
        await lab.cancel(protocol.id, ctx=CallContext(actor="pat", operator=True))
        assert await protocol.wait(10)
        assert protocol.state is JobState.CANCELLED
        assert dev.started == 0
        assert protocol.steps[1]["status"] != "succeeded"
        assert "command.started" not in events(lab, protocol.id)


# ------------------------------------------------------- SAF-5: stopping a device ends every job that uses it


async def test_stop_device_cancels_a_protocol_that_is_in_a_wait_step() -> None:
    """The reviewer's case: stopped during a pause, the protocol carried on and restarted the shaker."""
    lab = make_lab(SafetyPolicy(confirm_at="high"))
    # The pause lasts until it is cut short: the stop comes during it, however slow the machine.
    pause = asyncio.Event()

    async def sleep(seconds: float) -> None:
        await pause.wait()

    lab.sleep = sleep  # type: ignore[method-assign]
    async with lab:
        hs = lab.device("hs_1")
        tools = Toolset(lab)
        steps = [
            {"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 800}},
            {"wait_s": 0.1},
            {"device": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": 85}},
            {"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 2000}},
        ]
        started = await tools.call("run_protocol", {"name": "lysis", "steps": steps, "wait_s": 0.03})
        job_id = started.data["job_id"]
        assert started.data["status"] == "running"
        await until(lambda: lab.jobs.get(job_id).steps[1]["status"] == "running")
        assert hs.speed == 800  # type: ignore[attr-defined]
        result = await tools.call(
            "stop_device", {"device_id": "hs_1", "reason": "stop!"}, CallContext(actor="pat")
        )
        stop = {k: v for k, v in result.data.items() if k not in ("message", "properties_after_stop")}
        assert stop == {"device_id": "hs_1", "outcome": "stopped", "cancelled_jobs": [job_id]}
        job = lab.jobs.get(job_id)
        assert job.state is JobState.CANCELLED
        assert job.error is not None
        assert job.error["message"] == "device hs_1 was stopped by pat during step 2 of 4"
        assert [s["status"] for s in job.steps] == ["succeeded", "cancelled", "not_run", "not_run"]
        assert hs.stops == 1  # type: ignore[attr-defined]
        await asyncio.sleep(0.15)  # the pause would be over by now
        assert hs.speed == 0 and hs.target is None  # type: ignore[attr-defined]
        assert [name for name, _ in hs.calls] == ["start_mixing"]  # type: ignore[attr-defined]
        assert events(lab, job_id)[-1] == "protocol.cancelled"


async def test_stop_device_cancels_a_protocol_that_waits_for_a_property_of_the_device() -> None:
    lab, cf = spinner_lab()
    arm = Arm("arm_1")
    lab.add_device(arm)
    async with lab:
        condition = {
            "device": "cf_1",
            "property": "speed_rpm",
            "op": ">",
            "value": 100,
            "timeout_s": 5,
            "poll_s": 0.05,
        }
        job = await lab.run_protocol(
            [{"wait_until": condition}, {"device": "arm_1", "command": "move"}], name="unload once it turns"
        )
        assert isinstance(job, Job)
        assert job.devices == {"cf_1", "arm_1"}
        await until(lambda: job.steps[0]["status"] == "running")
        summary = await lab.stop_device("cf_1", "noise")
        assert summary == {"device_id": "cf_1", "outcome": "stopped", "cancelled_jobs": [job.id]}
        assert job.state is JobState.CANCELLED
        assert [s["status"] for s in job.steps] == ["cancelled", "not_run"]
        cf.rotor_rpm = 500.0  # what the protocol was waiting for comes true
        await asyncio.sleep(0.1)
        assert arm.log == []


async def test_stop_device_cancels_a_protocol_that_would_come_back_to_the_device() -> None:
    """Stopped while the protocol is busy elsewhere, between two of its steps on the device."""
    lab, cf = spinner_lab()
    arm = Arm("arm_1")
    lab.add_device(arm)
    async with lab:
        assert not arm.commands["move"].cancellable  # cancel_job would let this step finish
        steps = [
            {"device": "cf_1", "command": "nudge"},
            {"device": "arm_1", "command": "move"},
            {"read": {"device": "cf_1", "properties": ["lid_open"]}},
            {"device": "cf_1", "command": "spin", "params": {"speed_rpm": 9000, "duration_s": 600}},
        ]
        arm.move_until = asyncio.Event()
        job = await lab.run_protocol(steps, name="load and spin")
        assert isinstance(job, Job)
        await until(lambda: job.steps[1]["status"] == "running")
        assert [s["status"] for s in job.steps] == ["succeeded", "running", "pending", "pending"]
        stopping = asyncio.ensure_future(
            lab.stop_device("cf_1", "the lid rattles", ctx=CallContext(actor="pat"))
        )
        await until(lambda: "stop() done" in cf.log)  # the centrifuge is stopped while the arm moves
        arm.move_until.set()
        summary = await stopping
        assert summary == {"device_id": "cf_1", "outcome": "stopped", "cancelled_jobs": [job.id]}
        assert job.state is JobState.CANCELLED
        # Nobody asked to stop the arm: its move, which cannot be interrupted,
        # was not cut short and the arm was not stopped.  The protocol ended
        # after it, before it could come back to the centrifuge.
        assert [s["status"] for s in job.steps] == ["succeeded", "succeeded", "not_run", "not_run"]
        assert job.error is not None
        assert job.error["message"] == "device cf_1 was stopped by pat after step 2 of 4"
        assert "device_stop" not in job.error.get("details", {})
        assert arm.stops == 0
        assert arm.log == ["moved to slot 1 with lid_open=None"]
        assert cf.stops >= 1
        await asyncio.sleep(0.15)
        assert cf.rotor_rpm == 0
        assert not any(line.startswith("spin started") for line in cf.log)


async def test_an_emergency_stop_still_cuts_short_the_step_a_device_stop_let_finish() -> None:
    lab, cf = spinner_lab(SafetyPolicy(confirm_at="high", stop_timeout_s=0.02))
    arm = Arm("arm_1")
    arm.move_until = asyncio.Event()  # the move lasts until the emergency stop cuts it short
    lab.add_device(arm)
    async with lab:
        steps = [
            {"device": "arm_1", "command": "move"},
            {"device": "cf_1", "command": "spin", "params": {"speed_rpm": 9000, "duration_s": 600}},
        ]
        job = await lab.run_protocol(steps, name="load and spin")
        assert isinstance(job, Job)
        await until(lambda: bool(arm.log))
        summary = await lab.stop_device("cf_1", "the lid rattles", ctx=CallContext(actor="pat"))
        # The move takes longer than the stop waits: the job is said to be still running.
        assert summary["jobs_still_running"] == [job.id]
        assert not job.finished and arm.stops == 0
        await lab.emergency_stop("now everything")
        assert job.state is JobState.CANCELLED
        assert [s["status"] for s in job.steps] == ["cancelled", "not_run"]
        assert arm.stops >= 1
        assert not any(line.startswith("spin started") for line in cf.log)


async def test_stop_device_withdraws_a_request_that_awaits_approval() -> None:
    lab, cf = spinner_lab(SafetyPolicy())  # the default policy: moderate risk needs a person
    async with lab:
        lab.approvals.attach_channel("console")
        job = await lab.submit("cf_1", "spin_fast")
        await until(lambda: job.state is JobState.PENDING_APPROVAL and bool(lab.approvals.pending()))
        assert job.state is JobState.PENDING_APPROVAL
        assert len(lab.approvals.pending()) == 1
        summary = await lab.stop_device("cf_1", "not now", ctx=CallContext(actor="pat"))
        assert summary == {"device_id": "cf_1", "outcome": "stopped", "cancelled_jobs": [job.id]}
        assert job.state is JobState.CANCELLED
        assert job.error is not None
        assert job.error["message"] == "device cf_1 was stopped by pat"
        assert await job.wait_decided() and await job.wait()
        assert lab.approvals.pending() == []  # nobody can approve it any more
        assert job.started_at is None
        assert "fast spin" not in " ".join(cf.log)
        assert cf.stops >= 1


async def test_stop_device_withdraws_a_protocol_that_awaits_approval() -> None:
    lab, cf = spinner_lab(SafetyPolicy())
    arm = Arm("arm_1")
    lab.add_device(arm)
    async with lab:
        lab.approvals.attach_channel("console")
        steps = [{"device": "arm_1", "command": "move"}, {"device": "cf_1", "command": "spin_fast"}]
        job = await lab.run_protocol(steps, name="load and spin")
        assert isinstance(job, Job)
        await until(lambda: job.state is JobState.PENDING_APPROVAL and bool(lab.approvals.pending()))
        summary = await lab.stop_device("cf_1")
        assert summary["cancelled_jobs"] == [job.id]
        assert job.state is JobState.CANCELLED
        assert [s["status"] for s in job.steps] == ["not_run", "not_run"]
        assert lab.approvals.pending() == []
        assert arm.log == [] and cf.log == ["stop() begins", "stop() done"]


async def test_stop_device_cancels_every_job_on_the_device_whatever_its_state() -> None:
    lab, cf = spinner_lab(SafetyPolicy(confirm_at="high", busy_wait_s=1))
    arm = Arm("arm_1")
    lab.add_device(arm)
    async with lab:
        spinning = await lab.submit("cf_1", "spin", {"speed_rpm": 3000, "duration_s": 600})
        watching = await lab.submit("cf_1", "watch", {"duration_s": 600})  # only reads: runs alongside
        await until(lambda: spinning.state is JobState.RUNNING and watching.state is JobState.RUNNING)
        queued = await lab.submit("cf_1", "nudge")  # waits for the device
        protocol = await lab.run_protocol([{"device": "cf_1", "command": "nudge"}], name="nudge")  # waits too
        assert isinstance(protocol, Job)
        elsewhere = await lab.submit("arm_1", "move")
        await until(lambda: protocol.state is JobState.RUNNING)
        assert [j.state for j in (spinning, watching, queued, protocol)] == [
            JobState.RUNNING,
            JobState.RUNNING,
            JobState.QUEUED,
            JobState.RUNNING,
        ]
        summary = await lab.stop_device("cf_1", "noise")
        assert summary["cancelled_jobs"] == [spinning.id, watching.id, queued.id, protocol.id]
        assert "jobs_still_running" not in summary and "warning" not in summary
        assert all(j.state is JobState.CANCELLED for j in (spinning, watching, queued, protocol))
        assert cf.rotor_rpm == 0 and "nudge executed" not in cf.log
        # The rest of the lab carries on.
        assert await elsewhere.wait(10) and elsewhere.state is JobState.SUCCEEDED
        assert arm.stops == 0
        assert (await lab.execute("cf_1", "nudge")).state is JobState.SUCCEEDED


async def test_stop_device_leaves_a_protocol_that_is_done_with_the_device() -> None:
    lab, cf = spinner_lab()
    arm = Arm("arm_1")
    lab.add_device(arm)
    async with lab:
        steps = [
            {"read": {"device": "cf_1", "properties": ["speed_rpm"]}},
            {"device": "cf_1", "command": "nudge"},
            {"device": "arm_1", "command": "move"},
            {"wait_s": 0.02},
        ]
        arm.move_until = asyncio.Event()  # the move lasts while the test looks
        job = await lab.run_protocol(steps, name="nudge, then move")
        assert isinstance(job, Job)
        assert job.devices == {"cf_1", "arm_1"}
        await until(lambda: job.steps[2]["status"] == "running")
        assert job.devices == {"arm_1"}  # what is left of the plan
        summary = await lab.stop_device("cf_1")
        assert summary == {"device_id": "cf_1", "outcome": "stopped", "cancelled_jobs": []}
        arm.move_until.set()
        assert await job.wait(10)
        assert job.state is JobState.SUCCEEDED
        assert job.devices == frozenset()
        assert arm.stops == 0 and cf.stops == 1


async def test_nothing_is_started_on_a_device_while_it_is_being_stopped() -> None:
    """A stop that sees a job out sends stop() once more at the end: no new command may be under it."""
    lab, cf = spinner_lab()
    arm = Arm("arm_1")
    arm.stop_latency = 0.05
    arm.move_until = asyncio.Event()  # the move goes on until the test has seen what it came to see
    lab.add_device(arm)
    async with lab:
        steps = [{"device": "arm_1", "command": "move"}, {"device": "cf_1", "command": "nudge"}]
        protocol = await lab.run_protocol(steps, name="load")
        assert isinstance(protocol, Job)
        await until(lambda: bool(arm.log))
        stopping = asyncio.ensure_future(lab.stop_device("cf_1", "noise"))
        await until(lambda: cf.stops == 1)
        # cf_1 has had its stop; the protocol - interrupted in its step on the
        # arm - is still on its way out, and cf_1 will be stopped again after it.
        assert cf.stops == 1 and not protocol.finished
        job = await lab.execute("cf_1", "spin", {"speed_rpm": 3000, "duration_s": 0.2})
        assert job.state is JobState.FAILED
        assert job.error is not None
        assert job.error["code"] == "device_busy" and job.error["retryable"] is True
        assert "being stopped" in job.error["message"]
        assert job.started_at is None
        assert not any(line.startswith("spin started") for line in cf.log)
        # Looking is not acting: it goes on.
        assert (await lab.execute("cf_1", "watch", {"duration_s": 0.001})).state is JobState.SUCCEEDED
        arm.move_until.set()
        summary = await stopping
        assert summary == {"device_id": "cf_1", "outcome": "stopped", "cancelled_jobs": [protocol.id]}
        assert cf.stops == 2
        # Nothing is latched: once the stop has been carried out, the device is in service again.
        assert (await lab.execute("cf_1", "nudge")).state is JobState.SUCCEEDED
        assert (
            await lab.execute("cf_1", "spin", {"speed_rpm": 3000, "duration_s": 0.01})
        ).state is JobState.SUCCEEDED


async def test_a_reset_does_not_cut_an_emergency_stop_short() -> None:
    """The latch is released while the stop is still seeing a job out: nothing starts until it is over."""
    lab, cf = spinner_lab()
    dev = Stubborn("st_1")
    dev.tidy_until = asyncio.Event()  # it tidies up until the test has seen what it came to see
    lab.add_device(dev)
    async with lab:
        first = await lab.submit("st_1", "run")
        await until(lambda: dev.begun > 0)  # it runs
        stopping = asyncio.ensure_future(lab.emergency_stop("smoke"))
        await until(lambda: lab.estop.engaged and bool(dev.log))  # the stop has begun
        assert not first.finished  # interrupted, still tidying up
        await lab.reset_emergency_stop(operator="pat")
        job = await lab.execute("cf_1", "spin", {"speed_rpm": 3000, "duration_s": 0.2})
        assert job.state is JobState.FAILED
        assert job.error is not None
        assert job.error["code"] == "device_busy" and "being stopped" in job.error["message"]
        assert job.started_at is None
        assert not any(line.startswith("spin started") for line in cf.log)
        dev.tidy_until.set()
        summary = await stopping
        assert summary["cancelled_jobs"] == [first.id] and first.state is JobState.CANCELLED
        assert dev.log == ["stop()", "handler acts on the instrument", "stop()"]
        # The summary does not speak of a latch that is no longer there.  (This lab has no state
        # directory, and its latch says so: "persistent": False.)
        assert summary["emergency_stop"] == {"engaged": False, "persistent": False}
        assert "Every device accepted the stop" in summary["message"]
        assert "stays stopped" not in summary["message"] and "reset" in summary["message"]
        again = await lab.execute("cf_1", "spin", {"speed_rpm": 3000, "duration_s": 0.01})
        assert again.state is JobState.SUCCEEDED


# ---------------------------------------------------------------- SAF-3 (lab part): after a command deadline


async def test_a_command_cut_short_on_a_busy_device_ends_the_job_that_holds_the_device() -> None:
    """A mid-run adjustment runs out of time: the stop that follows also stops the run it adjusted."""
    lab, cf = spinner_lab()
    async with lab:
        run = await lab.submit("cf_1", "spin", {"speed_rpm": 3000, "duration_s": 600})
        await until(lambda: cf.rotor_rpm == 3000)  # it runs
        trim = await lab.execute("cf_1", "trim", {"duration_s": 5})
        assert trim.state is JobState.FAILED
        assert trim.error is not None
        assert trim.error["code"] == "timeout"
        assert trim.error["details"]["device_stop"] == {"device_id": "cf_1", "outcome": "stopped"}
        assert await run.wait(10)
        # The run does not carry on as if nothing had happened to its device.
        assert run.state is JobState.CANCELLED
        assert run.error is not None
        assert run.error["message"].startswith("device cf_1 was stopped: cf_1.trim")
        assert "time limit" in run.error["message"]
        assert cf.rotor_rpm == 0
        assert cf.state is DeviceState.IDLE


async def test_after_a_command_deadline_the_device_stays_in_service_if_its_stop_returned() -> None:
    lab, cf = spinner_lab()
    async with lab:
        job = await lab.execute("cf_1", "balance", {"duration_s": 5})
        assert job.state is JobState.FAILED
        assert job.error is not None
        assert job.error["code"] == "timeout"
        assert "stop() was called" in job.error["message"]
        assert job.error["details"]["device_stop"] == {"device_id": "cf_1", "outcome": "stopped"}
        assert cf.stops == 1 and cf.rotor_rpm == 0
        assert cf.state is DeviceState.IDLE
        stopped = next(r for r in lab.audit.recent(50) if r["event"] == "device.stopped")
        assert stopped["job"] == job.id and "time limit" in stopped["cause"]
        assert (await lab.execute("cf_1", "nudge")).state is JobState.SUCCEEDED


@pytest.mark.parametrize("failure", ["error", "silence"])
async def test_after_a_command_deadline_the_device_is_in_error_unless_its_stop_returned(failure: str) -> None:
    lab, cf = spinner_lab(SafetyPolicy(confirm_at="high", stop_timeout_s=0.05))
    async with lab:
        if failure == "error":
            cf.stop_error = CommunicationError("no reply to STOP")
        else:
            cf.stop_latency = 5.0
        job = await lab.execute("cf_1", "balance", {"duration_s": 5})
        assert job.state is JobState.FAILED
        assert job.error is not None
        assert job.error["code"] == "timeout"
        assert "stop() also failed" in job.error["message"]
        assert job.error["details"]["device_stop"]["outcome"] == "failed"
        assert cf.rotor_rpm == 200  # still turning, for all labmux knows
        assert cf.state is DeviceState.ERROR
        assert cf.last_error is not None and "did not confirm" in cf.last_error["message"]
        with pytest.raises(DeviceNotConnectedError, match="error state"):
            await lab.execute("cf_1", "nudge")
        # An operator looks at the instrument and reconnects it.
        cf.stop_error, cf.stop_latency = None, 0.0
        await lab.connect_device("cf_1", operator="pat")
        assert (await lab.execute("cf_1", "nudge")).state is JobState.SUCCEEDED
