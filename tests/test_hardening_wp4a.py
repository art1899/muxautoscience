"""Hardening, work package 4 (first half): stopping, cancelling, requests, connections, loops, events.

Regression tests for the concurrency review (STOP-1, JOB-1, PROTO-1, STOP-2,
IDEM-1, CONN-1, IO-2, LOOP-1, EVT-1), the driver author's review (the second
half of DRV-2, DRV-6), the three decisions work package 3 left over (13c-13e)
and the requests of the engineers who wrote drivers, simulators and front ends
meanwhile (N5, N6, N10, N11, N18, N21, N22, N23).  Each was written to fail
before the change it belongs to; a few guard the other side, against a fix
that goes too far.

``Rig`` is a device with two capabilities, each with a timed command and its
own stop command, written in the two ways drivers end a timed command that is
stopped from elsewhere: one notices and raises ``CommandStoppedError``, the
other does not notice at all and simply runs out its time.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
from typing import Annotated, Any

import pytest

from labmux import Capability, Device, JobState, Lab, Maturity, Q, Risk, SafetyPolicy, command, prop
from labmux.errors import CommandStoppedError
from labmux.jobs import Job, run_for
from labmux.model import DeviceState

pytestmark = pytest.mark.anyio


# ---------------------------------------------------------------------------
# A two-capability toy


class Agitation(Capability):
    """Agitate a vessel."""

    capability_id = "wp4_agitation"

    @command(risk=Risk.LOW, long_running=True)
    async def agitate(self, duration_s: Annotated[float, Q("s", gt=0, le=3600)] = 600) -> None:
        """Agitate for the given time."""

    @command(risk=Risk.LOW, stop=True)
    async def stop_agitating(self) -> None:
        """Stop agitating."""

    @prop(unit="rpm")
    async def agitation_rpm(self) -> float:
        """Current speed."""


class Heating(Capability):
    """Hold a temperature."""

    capability_id = "wp4_heating"

    @command(risk=Risk.LOW, long_running=True, allowed_while_busy=True)
    async def hold(self, duration_s: Annotated[float, Q("s", gt=0, le=3600)] = 600) -> None:
        """Hold the temperature for the given time."""

    @command(risk=Risk.LOW, stop=True)
    async def stop_heating(self) -> None:
        """Switch the heater off."""

    @command(risk=Risk.SAFE, timeout_s=0.05)
    async def probe(self, delay_s: Annotated[float, Q("s", ge=0, le=60)] = 0.0) -> float:
        """Read the probe (has a hard time limit)."""

    @prop(unit="degC")
    async def heater_c(self) -> float:
        """Heater temperature."""


class Rig(Device, Agitation, Heating):
    """A pretend heated agitator.

    ``notices``: a timed command that is stopped from elsewhere notices it
    and raises ``CommandStoppedError``; otherwise it runs out its time.
    """

    driver = "toy.wp4_rig"
    maturity = Maturity.VERIFIED

    def setup(self) -> None:
        self.rpm = 0.0
        self.heater = 22.0
        self.stops = 0
        self.notices = True
        self.log: list[str] = []
        self._agitation_run = 0
        self._heating_run = 0

    async def stop(self) -> None:
        self.stops += 1
        self.log.append("stop()")
        self.rpm = 0.0
        self.heater = 22.0
        self._agitation_run += 1
        self._heating_run += 1

    async def agitate(self, duration_s: float = 600) -> None:
        self._agitation_run += 1
        run = self._agitation_run
        self.rpm = 300.0
        self.log.append("agitate")

        async def sleep(seconds: float) -> None:
            for _ in range(int(seconds / 0.01) or 1):
                if self.notices and self._agitation_run != run:
                    raise CommandStoppedError("agitation was stopped early", hint="Nothing was kept.")
                await asyncio.sleep(0.01)

        async def end() -> None:
            if self._agitation_run == run:
                self.rpm = 0.0

        await run_for(duration_s, then=end, sleep=sleep, tick_s=0.01)

    async def stop_agitating(self) -> None:
        self.log.append("stop_agitating")
        self.rpm = 0.0
        self._agitation_run += 1

    async def agitation_rpm(self) -> float:
        return self.rpm

    async def hold(self, duration_s: float = 600) -> None:
        self._heating_run += 1
        run = self._heating_run
        self.heater = 60.0
        self.log.append("hold")
        for _ in range(int(duration_s / 0.01) or 1):
            if self.notices and self._heating_run != run:
                raise CommandStoppedError("heating was stopped early")
            await asyncio.sleep(0.01)

    async def stop_heating(self) -> None:
        self.log.append("stop_heating")
        self.heater = 22.0
        self._heating_run += 1

    async def probe(self, delay_s: float = 0.0) -> float:
        await asyncio.sleep(delay_s)
        return self.heater

    async def heater_c(self) -> float:
        return self.heater

    @command(risk=Risk.LOW)
    async def park(self, duration_s: Annotated[float, Q("s", gt=0, le=60)] = 0.1) -> dict[str, Any]:
        """Move to the parking position; cannot be interrupted."""
        self.log.append("park begins")
        await asyncio.sleep(duration_s)
        self.log.append("parked")
        return {"parked": True}


def rig_lab(policy: SafetyPolicy | None = None, **kwargs: Any) -> tuple[Lab, Rig]:
    lab = Lab("wp4", policy=policy or SafetyPolicy(confirm_at="high"), **kwargs)
    rig = Rig("rig_1")
    lab.add_device(rig)
    return lab, rig


def events(lab: Lab, job_id: str | None = None) -> list[str]:
    return [r["event"] for r in lab.audit.recent(500) if job_id is None or r.get("job") == job_id]


async def until(condition: Any, timeout_s: float = 10.0) -> None:
    """Wait until ``condition()`` is true (polling)."""
    async with asyncio.timeout(timeout_s):
        while not condition():
            await asyncio.sleep(0.005)


# ---------------------------------------------------------------------------
# N21 and decision 5 (DRV-2, second half): how a job ends when its process was stopped


@pytest.mark.parametrize("notices", [True, False], ids=["driver-notices", "driver-deaf"])
async def test_a_stop_command_ends_the_timed_job_it_stops(notices: bool) -> None:
    lab, rig = rig_lab()
    rig.notices = notices
    async with lab:
        run = await lab.submit("rig_1", "agitate", {"duration_s": 600})
        await until(lambda: rig.rpm == 300.0)
        stop = await lab.execute("rig_1", "stop_agitating")
        assert stop.state is JobState.SUCCEEDED
        assert await run.wait(10), "the stopped job sits there for the rest of its ten minutes"
        assert run.state is JobState.CANCELLED
        assert run.error is not None and run.error["code"] == "stopped"
        assert "stop" in run.error["message"]
        if not notices:  # the lab got there first: its reason names the stop command and its job
            assert run.error["message"] == f"rig_1.agitate was stopped by stop_agitating (job {stop.id})"
        # The stop command was the stop: the device is not stopped once more, and stays in service.
        assert rig.stops == 0
        assert rig.state is DeviceState.IDLE
        assert "device.stopped" not in events(lab, run.id)
        cancelled = next(r for r in lab.audit.recent(100) if r["event"] == "command.cancelled")
        assert cancelled["job"] == run.id and "stop" in cancelled["reason"]
        assert (await lab.execute("rig_1", "agitate", {"duration_s": 0.02})).state is JobState.SUCCEEDED


async def test_a_stop_command_of_another_capability_leaves_the_job_alone() -> None:
    lab, rig = rig_lab()
    async with lab:
        # Ten minutes: it is still running whenever this test looks, however slow the machine.
        run = await lab.submit("rig_1", "agitate", {"duration_s": 600})
        await until(lambda: rig.rpm == 300.0)
        assert (await lab.execute("rig_1", "stop_heating")).state is JobState.SUCCEEDED
        await asyncio.sleep(0.05)
        assert not run.finished and rig.rpm == 300.0
        assert rig.stops == 0
        # Its own capability's stop command is what ends it.
        stop = await lab.execute("rig_1", "stop_agitating")
        assert await run.wait(10)
        assert run.state is JobState.CANCELLED
        assert run.error is not None and run.error["code"] == "stopped"
        # ... by that stop, and not by the one of the other capability before it.
        assert run.error["message"] == f"rig_1.agitate was stopped by stop_agitating (job {stop.id})"
        assert stop.state is JobState.SUCCEEDED and rig.stops == 0


async def test_a_stop_command_ends_only_the_jobs_of_its_own_capability() -> None:
    """Two timed commands of two capabilities run side by side: each stop command ends its own."""
    lab, rig = rig_lab()
    rig.notices = False  # the lab has to do it
    async with lab:
        run = await lab.submit("rig_1", "agitate", {"duration_s": 600})
        await until(lambda: rig.rpm == 300.0)
        hold = await lab.submit("rig_1", "hold", {"duration_s": 600})  # allowed while busy
        await until(lambda: rig.heater == 60.0)
        stop = await lab.execute("rig_1", "stop_heating")
        assert await hold.wait(10)
        assert hold.state is JobState.CANCELLED
        assert hold.error is not None and hold.error["code"] == "stopped"
        assert hold.error["message"] == f"rig_1.hold was stopped by stop_heating (job {stop.id})"
        assert not run.finished and rig.rpm == 300.0
        await lab.execute("rig_1", "stop_agitating")
        assert await run.wait(10) and run.state is JobState.CANCELLED
        assert rig.stops == 0


async def test_a_stop_command_of_the_drivers_own_ends_a_timed_command_of_the_drivers_own() -> None:
    """The reviewer's DRV-2 driver: both commands belong to no capability, written as run_for shows."""

    class Shaker(Device):
        driver = "toy.wp4_plain_shaker"
        maturity = Maturity.VERIFIED

        def setup(self) -> None:
            self.rpm = 0.0
            self.stops = 0

        async def stop(self) -> None:
            self.stops += 1
            self.rpm = 0.0

        @command(risk=Risk.LOW, long_running=True)
        async def start_shaking(self, duration_s: Annotated[float, Q("s", gt=0, le=3600)] = 600) -> None:
            """Shake for the given time."""
            self.rpm = 500.0
            await run_for(duration_s, then=self.stop_shaking, tick_s=0.05)

        @command(risk=Risk.LOW, stop=True)
        async def stop_shaking(self) -> None:
            """Stop shaking."""
            self.rpm = 0.0

    lab = Lab("wp4", policy=SafetyPolicy(confirm_at="high"))
    shaker = Shaker("s_1")
    lab.add_device(shaker)
    async with lab:
        timed = await lab.submit("s_1", "start_shaking", {"duration_s": 600})
        await until(lambda: shaker.rpm == 500.0)
        await lab.execute("s_1", "stop_shaking")
        assert await timed.wait(10) and timed.state is JobState.CANCELLED
        assert timed.error is not None and timed.error["code"] == "stopped"
        assert shaker.stops == 0 and shaker.state is DeviceState.IDLE


async def test_a_command_that_reports_it_was_stopped_ends_cancelled_without_a_device_stop() -> None:
    """The driver noticed by itself (the stop key on the instrument): cancelled, not failed."""
    lab, rig = rig_lab()
    async with lab:
        run = await lab.submit("rig_1", "agitate", {"duration_s": 600})
        await until(lambda: rig.rpm == 300.0)
        rig._agitation_run += 1  # somebody pressed the stop key on the instrument
        assert await run.wait(10)
        assert run.state is JobState.CANCELLED
        assert run.error is not None
        assert run.error["code"] == "stopped" and run.error["message"] == "agitation was stopped early"
        assert run.error["retryable"] is False
        assert rig.stops == 0 and rig.state is DeviceState.IDLE
        assert events(lab, run.id)[-1] == "command.cancelled"
        assert "command.failed" not in events(lab, run.id)


async def test_a_protocol_step_that_was_stopped_ends_the_protocol_as_cancelled() -> None:
    lab, rig = rig_lab()
    async with lab:
        steps = [
            {"device": "rig_1", "command": "agitate", "params": {"duration_s": 600}},
            {"device": "rig_1", "command": "stop_heating"},
        ]
        protocol = await lab.run_protocol(steps, name="mix")
        assert isinstance(protocol, Job)
        await until(lambda: rig.rpm == 300.0)
        stop = await lab.execute("rig_1", "stop_agitating")
        assert stop.state is JobState.SUCCEEDED
        assert await protocol.wait(10)
        assert protocol.state is JobState.CANCELLED
        assert protocol.error is not None and protocol.error["code"] == "stopped"
        assert "step 1 of 2" in protocol.error["message"]
        assert [s["status"] for s in protocol.steps] == ["cancelled", "not_run"]
        assert rig.stops == 0 and rig.state is DeviceState.IDLE
        assert "stop_heating" not in rig.log
        assert events(lab, protocol.id)[-1] == "protocol.cancelled"


async def test_the_reason_a_lab_gives_when_it_cancels_a_job_is_kept() -> None:
    lab, rig = rig_lab()
    async with lab:
        run = await lab.submit("rig_1", "agitate", {"duration_s": 600})
        await until(lambda: rig.rpm == 300.0)
        assert run._task is not None
        run._task.cancel("the operator pulled the plug")
        assert await run.wait(10)
        assert run.state is JobState.CANCELLED
        assert run.error is not None and run.error["message"] == "the operator pulled the plug"


# ---------------------------------------------------------------------------
# N10: a reading must not take a running process with it


async def test_a_reading_past_its_time_limit_fails_alone() -> None:
    lab, rig = rig_lab()
    async with lab:
        run = await lab.submit("rig_1", "agitate", {"duration_s": 600})
        await until(lambda: rig.rpm == 300.0)
        reading = await lab.execute("rig_1", "probe", {"delay_s": 5})
        assert reading.state is JobState.FAILED
        assert reading.error is not None and reading.error["code"] == "timeout"
        assert "device_stop" not in reading.error.get("details", {})
        assert "nothing was stopped" in reading.error["message"]
        # Nothing else happened: no stop, the run goes on, the device is in service.
        assert rig.stops == 0
        assert not run.finished and rig.rpm == 300.0
        assert rig.state is DeviceState.BUSY
        assert "device.stopped" not in events(lab)
        await lab.execute("rig_1", "stop_agitating")
        assert await run.wait(10)


async def test_an_acting_command_past_its_time_limit_still_stops_the_device() -> None:
    class Slow(Rig):
        @command(risk=Risk.LOW, timeout_s=0.05)
        async def nudge(self) -> None:
            """A small move with a hard time limit."""
            await asyncio.sleep(5)

    lab = Lab("wp4", policy=SafetyPolicy(confirm_at="high"))
    slow = Slow("rig_1")
    lab.add_device(slow)
    async with lab:
        job = await lab.execute("rig_1", "nudge")
        assert job.state is JobState.FAILED
        assert job.error is not None and job.error["code"] == "timeout"
        assert job.error["details"]["device_stop"] == {"device_id": "rig_1", "outcome": "stopped"}
        assert slow.stops == 1


# ---------------------------------------------------------------------------
# N11: closing must end


class Stubborn(Rig):
    """A driver whose command swallows its cancellation and carries on for a while.

    The tests give it far longer than any limit they check (a minute) and end it themselves
    (``released``), so that a lab that waited for it cannot pass for one that did not, however
    slow the machine.
    """

    driver = "toy.wp4_stubborn"
    #: Set by a test: the command ends now, as it would have at the end of its time.
    released = False

    @command(risk=Risk.LOW, long_running=True)
    async def grind(self, duration_s: Annotated[float, Q("s", gt=0, le=3600)] = 0.6) -> None:
        """Grind for the given time; does not let itself be interrupted."""
        self.log.append("grind")
        loop = asyncio.get_running_loop()
        end = loop.time() + duration_s
        while loop.time() < end and not self.released:
            try:
                await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                self.log.append("ignored a cancellation")


async def test_closing_does_not_wait_for_ever_for_a_job_that_does_not_give_way() -> None:
    lab = Lab("wp4", policy=SafetyPolicy(confirm_at="high", stop_timeout_s=0.05))
    dev = Stubborn("st_1")
    lab.add_device(dev)
    await lab.start()
    job = await lab.submit("st_1", "grind", {"duration_s": 60})
    await until(lambda: "grind" in dev.log)
    loop = asyncio.get_running_loop()
    began = loop.time()
    await lab.close()
    # 2 x stop_timeout_s (0.1 s) and room for a slow machine, not the minute of the command - nor
    # any other limit than the one configured.
    assert loop.time() - began < 2 * lab.policy.stop_timeout_s + 2.0
    assert job.state is JobState.CANCELLED
    assert job.error is not None and "did not give way" in job.error["message"]
    assert "abandoned" in job.error["message"]
    record = next(r for r in lab.audit.recent(50) if r["event"] == "command.cancelled")
    assert record["job"] == job.id and record["abandoned"] is True
    assert lab.audit.recent(50)[-1]["abandoned_jobs"] == [job.id]
    assert dev.state is DeviceState.DISCONNECTED
    assert dev.stops == 0  # closing stops no device
    assert job._task is not None
    dev.released = True
    await asyncio.wait([job._task], timeout=10)  # it ends by itself later, without complaint
    assert job._task.done()
    assert job.state is JobState.CANCELLED


async def test_close_takes_a_time_limit_of_its_own() -> None:
    lab = Lab("wp4", policy=SafetyPolicy(confirm_at="high"))  # stop_timeout_s 10 s
    dev = Stubborn("st_1")
    lab.add_device(dev)
    await lab.start()
    job = await lab.submit("st_1", "grind", {"duration_s": 60})
    await until(lambda: "grind" in dev.log)
    async with asyncio.timeout(5):  # its own 0.05 s with room for a slow machine, not 2 x 10 s
        await lab.close(timeout_s=0.05)
    assert job.state is JobState.CANCELLED
    assert job._task is not None
    dev.released = True
    await asyncio.wait([job._task], timeout=10)
    assert job._task.done()


async def test_while_the_lab_closes_only_stops_are_accepted() -> None:
    # The lab closes while the command holds on to its cancellation (the close waits up to a
    # minute for it): everything below happens in that time, however slow the machine, and then
    # the command ends and the close goes on.
    lab = Lab("wp4", policy=SafetyPolicy(confirm_at="high", stop_timeout_s=0.1))
    dev = Stubborn("st_1")
    lab.add_device(dev)
    await lab.start()
    job = await lab.submit("st_1", "grind", {"duration_s": 60})
    await until(lambda: "grind" in dev.log)
    closing = asyncio.ensure_future(lab.close(timeout_s=60))
    await until(lambda: "ignored a cancellation" in dev.log)
    from labmux.errors import ShuttingDownError

    with pytest.raises(ShuttingDownError, match="shutting down"):
        await lab.submit("st_1", "agitate", {"duration_s": 1})
    with pytest.raises(ShuttingDownError):
        await lab.run_protocol([{"wait_s": 1}], name="later")
    with pytest.raises(ShuttingDownError):
        await lab.connect_device("st_1", operator="pat")
    rejected = [r for r in lab.audit.recent(50) if r["event"] in ("command.rejected", "protocol.rejected")]
    assert [r["error"]["code"] for r in rejected] == ["shutting_down", "shutting_down"]
    # A stop is possible until the devices are disconnected.
    stop = await lab.execute("st_1", "stop_agitating")
    assert stop.state is JobState.SUCCEEDED
    assert (await lab.stop_device("st_1", "smoke"))["outcome"] == "stopped"
    assert not closing.done()
    dev.released = True
    async with asyncio.timeout(10):
        await closing
    assert job.state is JobState.CANCELLED
    assert job._task is not None
    await asyncio.wait([job._task], timeout=10)


# ---------------------------------------------------------------------------
# JOB-1: an outcome is final; waits for a decision are bounded


async def test_a_finished_job_cannot_be_moved_to_another_state() -> None:
    from labmux.errors import LabmuxError

    lab, _rig = rig_lab()
    async with lab:
        job = await lab.execute("rig_1", "stop_heating")
        assert job.state is JobState.SUCCEEDED
        for state in (JobState.FAILED, JobState.RUNNING, JobState.SUCCEEDED):
            with pytest.raises(LabmuxError, match="has already ended"):
                lab.jobs.transition(job, state)
        assert job.state is JobState.SUCCEEDED


async def test_waiting_for_an_approval_to_be_decided_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    import labmux.lab
    from labmux.context import CallContext
    from labmux.tools import Toolset

    monkeypatch.setattr(labmux.lab, "_DECISION_MARGIN_S", 0.05)
    lab, _rig = rig_lab(SafetyPolicy(confirm_at="low", approval_timeout_s=0.05))
    never = asyncio.Event()

    async def broker_that_never_answers(*args: Any, **kwargs: Any) -> Any:
        await never.wait()  # a broker that has lost track of its time-out

    monkeypatch.setattr(lab.approvals, "request", broker_that_never_answers)

    async def approver(request: Any) -> None:
        return None

    ctx = CallContext(actor="pat", source="test", approver=approver, approver_trust="operator")
    async with lab:
        async with asyncio.timeout(10):  # not the broker's answer, which never comes
            job = await lab.execute("rig_1", "agitate", {"duration_s": 1}, ctx=ctx, wait_s=0.01)
        assert job.state is JobState.PENDING_APPROVAL
        async with asyncio.timeout(10):
            result = await Toolset(lab).call(
                "run_protocol",
                {"name": "p", "steps": [{"device": "rig_1", "command": "agitate"}], "wait_s": 0.01},
                ctx,
            )
        assert result.data["status"] == "pending_approval"


# ---------------------------------------------------------------------------
# STOP-2: the first bytes to every device do not wait for the disk


class Counted(Rig):
    """Notes how many times the disk was synced before its stop() was entered."""

    driver = "toy.wp4_counted"
    fsyncs: dict[str, int] = {}

    def setup(self) -> None:
        super().setup()
        self.synced_before_stop: int | None = None

    async def stop(self) -> None:
        if self.synced_before_stop is None:
            self.synced_before_stop = Counted.fsyncs["n"]
        await super().stop()


async def test_an_emergency_stop_stops_every_device_before_it_touches_the_disk(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from labmux.audit import AuditLog

    real = os.fsync
    Counted.fsyncs = {"n": 0}

    def counting(fd: int) -> None:
        Counted.fsyncs["n"] += 1
        real(fd)

    lab = Lab(
        "wp4",
        policy=SafetyPolicy(confirm_at="high"),
        audit=AuditLog(tmp_path / "audit.jsonl"),
        state_dir=tmp_path,
    )
    rigs = [Counted(f"rig_{n}") for n in range(4)]
    for rig in rigs:
        lab.add_device(rig)
    async with lab:
        jobs = [await lab.submit(rig.id, "agitate", {"duration_s": 600}) for rig in rigs]
        queued = await lab.submit("rig_0", "agitate", {"duration_s": 1})  # waits for its device
        await until(lambda: all(rig.rpm == 300.0 for rig in rigs))
        monkeypatch.setattr(os, "fsync", counting)
        Counted.fsyncs["n"] = 0
        summary = await lab.emergency_stop("smoke")
        monkeypatch.setattr(os, "fsync", real)
        assert [rig.synced_before_stop for rig in rigs] == [0, 0, 0, 0]
        assert Counted.fsyncs["n"] > 0  # the latch and the records were written - afterwards
        assert summary["devices"] == {rig.id: {"outcome": "stopped"} for rig in rigs}
        assert all(job.state is JobState.CANCELLED for job in [*jobs, queued])
        # The chain is in order: the stop is on record before what it caused.
        tail = events(lab)
        engaged = tail.index("estop.engaged")
        assert all(tail.index(e) > engaged for e in ("command.cancelled", "estop.completed"))
        assert tail.count("estop.engaged") == 1
    assert '"engaged": true' in (tmp_path / "estop.json").read_text()


async def test_an_emergency_stop_that_cannot_write_anything_still_stops(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab, rig = rig_lab(state_dir=tmp_path)
    async with lab:
        run = await lab.submit("rig_1", "agitate", {"duration_s": 600})
        await until(lambda: rig.rpm == 300.0)

        def broken(*args: Any, **kwargs: Any) -> None:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(lab.audit, "record", broken)
        monkeypatch.setattr(lab.estop, "_save", broken)
        summary = await lab.emergency_stop("smoke")
        assert summary["devices"] == {"rig_1": {"outcome": "stopped"}}
        assert rig.stops >= 1 and rig.rpm == 0.0
        assert run.state is JobState.CANCELLED
        assert lab.estop.engaged
        problems = " | ".join(summary["problems"])
        assert "latch could not be saved" in problems and "estop.engaged" in problems


# ---------------------------------------------------------------------------
# STOP-1: nothing one driver's stop() does holds the others up or escapes


class BadStop(Device):
    """A device whose stop() misbehaves in the way ``how`` says."""

    driver = "toy.wp4_bad_stop"
    maturity = Maturity.VERIFIED

    def setup(self) -> None:
        self.how = ""
        self.released = False

    async def stop(self) -> None:
        if self.how == "raises":
            raise RuntimeError("the stop failed")
        if self.how == "raises-cancelled":
            raise asyncio.CancelledError
        if self.how == "hangs":
            await asyncio.sleep(3600)
        if self.how == "swallows":
            while not self.released:
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.sleep(0.01)

    @command(risk=Risk.LOW)
    async def act(self) -> None:
        """Do something."""


@pytest.mark.parametrize("caller", ["waits", "goes-away"])
async def test_no_stop_of_one_device_keeps_the_others_from_being_stopped(caller: str) -> None:
    # A stop_timeout_s long against the scheduling noise of a slow machine, so that the bound
    # below can tell "within the one time limit" from "one limit after another" (two of the bad
    # stops never answer: in turn they would take at least twice as long).
    lab, rig = rig_lab(SafetyPolicy(confirm_at="high", stop_timeout_s=1.0))
    bad = {
        how: BadStop(f"bad_{n}") for n, how in enumerate(["raises", "raises-cancelled", "hangs", "swallows"])
    }
    for how, device in bad.items():
        device.how = how
        lab.add_device(device)
    async with lab:
        run = await lab.submit("rig_1", "agitate", {"duration_s": 600})
        await until(lambda: rig.rpm == 300.0)
        loop = asyncio.get_running_loop()
        began = loop.time()
        stopping = asyncio.ensure_future(lab.emergency_stop("smoke"))
        if caller == "goes-away":
            await asyncio.sleep(0.01)
            stopping.cancel()
            with pytest.raises(asyncio.CancelledError):
                await stopping
            await until(lambda: "estop.completed" in events(lab))
            summary = next(r for r in lab.audit.recent(100) if r["event"] == "estop.completed")
        else:
            summary = await stopping
        # Within stop_timeout_s and a little: the stops that do not answer are not waited for.
        assert loop.time() - began < 1.0 + 0.8
        assert summary["devices"]["rig_1"] == {"outcome": "stopped"}
        for how, device in bad.items():
            assert summary["devices"][device.id]["outcome"] == "failed", how
        assert rig.stops >= 1 and rig.rpm == 0.0
        assert run.state is JobState.CANCELLED
        bad["swallows"].released = True


# ---------------------------------------------------------------------------
# PROTO-1: cancelling a protocol


async def test_cancelling_a_protocol_twice_does_not_interrupt_a_step_that_cannot_be_interrupted() -> None:
    lab, rig = rig_lab()
    async with lab:
        steps = [{"device": "rig_1", "command": "park", "params": {"duration_s": 0.1}}, {"wait_s": 60}]
        protocol = await lab.run_protocol(steps, name="park")
        assert isinstance(protocol, Job)
        await until(lambda: "park begins" in rig.log)
        for _ in range(3):  # a model or a UI that retries
            await lab.cancel(protocol.id, ctx=None)
        assert await protocol.wait(10)
        assert rig.log[-1] == "parked"  # the step ran to its end
        assert protocol.state is JobState.CANCELLED
        assert "after step 1 of 2" in protocol.error["message"]  # type: ignore[index]
        # ... and is recorded as what it was, before the protocol is closed as cancelled.
        assert [s["status"] for s in protocol.steps] == ["succeeded", "not_run"]
        assert protocol.steps[0]["result"] == {"parked": True}
        tail = events(lab, protocol.id)
        assert tail.index("command.succeeded") < tail.index("protocol.cancelled")
        assert rig.stops == 0


# ---------------------------------------------------------------------------
# IDEM-1: the idempotency key is reserved before the first await


class Careful(Rig):
    """A driver whose precheck asks the instrument, which takes a moment."""

    driver = "toy.wp4_careful"

    def setup(self) -> None:
        super().setup()
        self.refuse = False

    async def precheck(self, command: str, params: Any) -> None:
        await asyncio.sleep(0.05)
        if self.refuse:
            from labmux.errors import InterlockError

            raise InterlockError("the vessel is not seated")


def careful_lab(**policy: Any) -> tuple[Lab, Careful]:
    lab = Lab("wp4", policy=SafetyPolicy(confirm_at="high", **policy))
    dev = Careful("rig_1")
    lab.add_device(dev)
    return lab, dev


async def test_an_overlapping_retry_with_the_same_request_id_gets_the_same_job() -> None:
    from labmux.context import CallContext

    lab, dev = careful_lab()
    ctx = CallContext(actor="model", session_id="s1", request_id="r-1")
    async with lab:
        first = asyncio.ensure_future(lab.submit("rig_1", "agitate", {"duration_s": 0.05}, ctx=ctx))
        await asyncio.sleep(0.01)  # the first is still in its precheck
        notes: dict[str, Any] = {}
        second = await lab.submit("rig_1", "agitate", {"duration_s": 0.05}, ctx=ctx, notes=notes)
        job = await first
        assert second is job and notes == {"replayed": True}
        assert await job.wait(10)
        assert dev.log.count("agitate") == 1
        assert events(lab).count("command.started") == 1
        replayed = next(r for r in lab.audit.recent(50) if r["event"] == "command.replayed")
        assert replayed["job"] == job.id and replayed["request_id"] == "r-1" and replayed["session"] == "s1"


async def test_an_overlapping_retry_gets_the_same_refusal_and_a_later_one_is_checked_anew() -> None:
    from labmux.context import CallContext
    from labmux.errors import InterlockError

    lab, dev = careful_lab()
    dev.refuse = True
    ctx = CallContext(actor="model", session_id="s1", request_id="r-2")
    async with lab:
        first = asyncio.ensure_future(lab.submit("rig_1", "agitate", {"duration_s": 0.05}, ctx=ctx))
        await asyncio.sleep(0.01)
        with pytest.raises(InterlockError):
            await lab.submit("rig_1", "agitate", {"duration_s": 0.05}, ctx=ctx)
        with pytest.raises(InterlockError):
            await first
        assert events(lab).count("command.rejected") == 1  # one request, one refusal
        dev.refuse = False
        job = await lab.submit("rig_1", "agitate", {"duration_s": 0.05}, ctx=ctx)
        assert await job.wait(10) and job.state is JobState.SUCCEEDED


async def test_an_overlapping_request_id_for_other_content_is_a_conflict() -> None:
    from labmux.context import CallContext
    from labmux.errors import InvalidParametersError

    lab, _dev = careful_lab()
    ctx = CallContext(actor="model", session_id="s1", request_id="r-3")
    async with lab:
        first = asyncio.ensure_future(lab.submit("rig_1", "agitate", {"duration_s": 0.05}, ctx=ctx))
        await asyncio.sleep(0.01)
        with pytest.raises(InvalidParametersError, match="already used for a different request"):
            await lab.submit("rig_1", "agitate", {"duration_s": 0.5}, ctx=ctx)
        job = await first
        assert await job.wait(10)
        conflict = next(r for r in lab.audit.recent(50) if r["event"] == "request.conflict")
        assert conflict["request_id"] == "r-3" and conflict["session"] == "s1"


async def test_two_overlapping_protocols_with_the_same_request_id_run_once() -> None:
    from labmux.context import CallContext

    lab, dev = careful_lab()
    ctx = CallContext(actor="model", session_id="s1", request_id="p-1")
    steps = [{"device": "rig_1", "command": "agitate", "params": {"duration_s": 0.05}}]
    async with lab:
        first = asyncio.ensure_future(lab.run_protocol(steps, name="mix", ctx=ctx))
        await asyncio.sleep(0.01)
        second = await lab.run_protocol(steps, name="mix", ctx=ctx)
        job = await first
        assert second is job
        assert isinstance(job, Job) and await job.wait(10)
        assert dev.log.count("agitate") == 1
        assert "protocol.replayed" in events(lab)


async def test_a_request_id_is_forgotten_after_its_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    import time
    import types

    import labmux.history
    from labmux.context import CallContext

    # The request history's clock is moved on by the test, past a time limit that no slow machine
    # reaches by itself between the first request and its retry.
    ahead = [0.0]
    real = time.monotonic
    monkeypatch.setattr(labmux.history, "time", types.SimpleNamespace(monotonic=lambda: real() + ahead[0]))
    lab, _dev = rig_lab(SafetyPolicy(confirm_at="high", request_id_ttl_s=60, duplicate_window_s=0))
    ctx = CallContext(actor="model", session_id="s1", request_id="r-4")
    async with lab:
        first = await lab.execute("rig_1", "agitate", {"duration_s": 0.01}, ctx=ctx)
        assert (await lab.submit("rig_1", "agitate", {"duration_s": 0.01}, ctx=ctx)) is first
        ahead[0] = 61.0
        again = await lab.execute("rig_1", "agitate", {"duration_s": 0.02}, ctx=ctx)  # no conflict now
        assert again is not first and again.state is JobState.SUCCEEDED


async def test_a_queued_twin_is_seen_by_the_repeat_check() -> None:
    """The repeat check registers an action when its job is created, not when it starts to run."""
    from labmux.context import CallContext

    lab, _rig = rig_lab(SafetyPolicy(confirm_at="high"))
    ctx = CallContext(actor="model", session_id="s1")
    async with lab:
        # A minute: the device is still busy with it whenever this test looks, however slow the machine.
        holder = await lab.submit(
            "rig_1", "park", {"duration_s": 60}, ctx=CallContext(actor="op", session_id="op")
        )
        queued = await lab.submit("rig_1", "agitate", {"duration_s": 0.01}, ctx=ctx)
        assert queued.state is JobState.QUEUED
        earlier = lab.history.repeated(
            lab._history_key(lab._build_request("rig_1", "agitate", {"duration_s": 0.01}, ctx)), 60
        )
        assert earlier is not None and earlier.job_id == queued.id and earlier.ended_s_ago is None
        await lab.cancel(holder.id, ctx=None)
        assert await holder.wait(10) and await queued.wait(10)


# ---------------------------------------------------------------------------
# 13c: intent records


@pytest.mark.parametrize("event", ["approval.granted", "command.started"])
async def test_an_action_whose_intent_cannot_be_recorded_does_not_happen(event: str) -> None:
    from labmux.audit import AuditLog
    from labmux.context import CallContext

    class Flaky(AuditLog):
        fail_on: set[str] = set()

        def record(self, event_name: str, /, **fields: Any) -> dict[str, Any]:
            if event_name in self.fail_on:
                raise OSError(28, "No space left on device")
            return super().record(event_name, **fields)

    audit = Flaky(None)
    lab = Lab("wp4", policy=SafetyPolicy(confirm_at="low"), audit=audit)
    rig = Rig("rig_1")
    lab.add_device(rig)

    async def yes(request: Any) -> Any:
        from labmux.safety.approval import ApprovalDecision

        return ApprovalDecision(True, "pat", "test")

    ctx = CallContext(actor="pat", source="test", approver=yes, approver_trust="operator")
    async with lab:
        audit.fail_on = {event}
        job = await lab.execute("rig_1", "agitate", {"duration_s": 0.01}, ctx=ctx)
        assert job.state is JobState.FAILED
        assert job.error is not None and job.error["code"] == "audit_unavailable"
        assert job.started_at is None
        assert "agitate" not in rig.log
        # A stop command is not held back by the log.
        stop = await lab.execute("rig_1", "stop_agitating", ctx=ctx)
        assert stop.state is JobState.SUCCEEDED


async def test_a_protocol_whose_approval_cannot_be_recorded_runs_no_step() -> None:
    from labmux.audit import AuditLog
    from labmux.context import CallContext

    class Flaky(AuditLog):
        def record(self, event_name: str, /, **fields: Any) -> dict[str, Any]:
            if event_name == "approval.granted":
                raise OSError(28, "No space left on device")
            return super().record(event_name, **fields)

    lab = Lab("wp4", policy=SafetyPolicy(confirm_at="low"), audit=Flaky(None))
    rig = Rig("rig_1")
    lab.add_device(rig)

    async def yes(request: Any) -> Any:
        from labmux.safety.approval import ApprovalDecision

        return ApprovalDecision(True, "pat", "test")

    ctx = CallContext(actor="pat", source="test", approver=yes, approver_trust="operator")
    async with lab:
        job = await lab.run_protocol([{"device": "rig_1", "command": "agitate"}], name="p", ctx=ctx)
        assert isinstance(job, Job) and await job.wait(10)
        assert job.state is JobState.FAILED and job.error is not None
        assert job.error["code"] == "audit_unavailable"
        assert rig.log == []


# ---------------------------------------------------------------------------
# 13d and 13e: what is refused is on record - within bounds


async def test_refused_tool_calls_leave_a_compact_record() -> None:
    from labmux.context import CallContext
    from labmux.tools import Toolset

    lab, _rig = rig_lab()
    secret = "do-not-log-me" * 10
    ctx = CallContext(actor="model", session_id="s1")
    async with lab:
        tools = Toolset(lab)
        result = await tools.call("no_such_tool", {"x": secret}, ctx)
        assert result.is_error
        result = await tools.call(
            "execute_command", {"device_id": "rig_1", "command": "agitate", "params": 7}, ctx
        )
        assert result.is_error
        rejected = [r for r in lab.audit.recent(50) if r["event"] == "tool.rejected"]
        assert [r["tool"] for r in rejected] == ["no_such_tool", "execute_command"]
        for record in rejected:
            assert record["session"] == "s1" and record["actor"] == "model"
            assert set(record) >= {"code", "args_chars", "args_sha256"}
            assert secret not in str(record)
        # A request the lab refused is recorded by the lab, once.
        result = await tools.call(
            "execute_command",
            {"device_id": "rig_1", "command": "agitate", "params": {"duration_s": 9999}},
            ctx,
        )
        assert result.is_error
        assert events(lab).count("command.rejected") == 1
        assert events(lab).count("tool.rejected") == 2


async def test_a_replayed_request_is_marked_in_the_tool_result() -> None:
    from labmux.context import CallContext
    from labmux.tools import Toolset

    lab, rig = rig_lab()
    ctx = CallContext(actor="model", session_id="s1", request_id="t-1")
    async with lab:
        tools = Toolset(lab)
        args = {"device_id": "rig_1", "command": "agitate", "params": {"duration_s": 0.01}}
        first = await tools.call("execute_command", args, ctx)
        assert "replayed" not in first.data
        again = await tools.call("execute_command", args, ctx)
        assert again.data["replayed"] is True and again.data["job_id"] == first.data["job_id"]
        assert "nothing was sent again" in again.data["next"]
        assert rig.log.count("agitate") == 1


async def test_refused_parameters_are_recorded_as_a_summary() -> None:
    from labmux.context import CallContext
    from labmux.errors import InvalidParametersError

    lab, _rig = rig_lab()
    async with lab:
        with pytest.raises(InvalidParametersError):
            await lab.submit(
                "rig_1", "agitate", {"duration_s": 1, "note": "x" * 50_000}, ctx=CallContext(actor="m")
            )
        record = next(r for r in lab.audit.recent(10) if r["event"] == "command.rejected")
        assert record["params"]["truncated"] is True and record["params"]["bytes"] > 50_000
        assert len(str(record)) < 5_000


async def test_a_session_with_too_many_refusals_is_refused_up_front_and_not_recorded_one_by_one() -> None:
    from labmux.context import CallContext
    from labmux.tools import Toolset

    lab, _rig = rig_lab(SafetyPolicy(confirm_at="high", max_refusals_per_minute=5))
    noisy = CallContext(actor="model", session_id="noisy")
    other = CallContext(actor="model", session_id="other")
    async with lab:
        tools = Toolset(lab)
        bad = {"device_id": "rig_1", "command": "agitate", "params": {"duration_s": -1}}
        codes = [(await tools.call("execute_command", bad, noisy)).data["error"]["code"] for _ in range(50)]
        assert codes[:5] == ["invalid_parameters"] * 5
        assert set(codes[5:]) == {"rate_limited"}
        refused = [r for r in lab.audit.recent(500) if r.get("session") == "noisy"]
        assert len(refused) == 6  # five refusals and one note that the session is throttled
        assert refused[-1]["event"] == "session.throttled"
        # Even a valid request of that session waits, but its stops do not - and other sessions go on.
        good = {"device_id": "rig_1", "command": "agitate", "params": {"duration_s": 0.01}}
        result = await tools.call("execute_command", good, noisy)
        assert result.data["error"]["code"] == "rate_limited"
        assert result.data["error"]["details"]["scope"] == "refusals"
        stop = await tools.call("stop_device", {"device_id": "rig_1"}, noisy)
        assert stop.data["outcome"] == "stopped"
        assert (
            await tools.call("execute_command", {"device_id": "rig_1", "command": "stop_heating"}, noisy)
        ).data["status"] == "succeeded"
        assert (await tools.call("execute_command", good, other)).data["status"] == "succeeded"


# ---------------------------------------------------------------------------
# CONN-1 / DRV-6: shared transports, reconnecting, starting twice


class BusUnit(Device):
    """One unit on a shared bus (RS-485 style): addressed by its number."""

    driver = "toy.wp4_bus_unit"
    maturity = Maturity.VERIFIED
    transport_kind = "stream"

    def setup(self) -> None:
        self.fail_on_connect = False
        self.number = int(self.id.split("_")[1])

    async def on_connect(self) -> None:
        if self.fail_on_connect:
            from labmux.errors import IdentityMismatchError

            raise IdentityMismatchError(f"unit {self.number} did not answer as expected")

    async def stop(self) -> None:
        return None

    @command(risk=Risk.SAFE)
    async def ping(self) -> str:
        """Ask the unit whether it is there."""
        assert self.transport is not None
        reply: str = await self.transport.ask(f"{self.number}:PING")  # type: ignore[attr-defined]
        return reply

    @command(risk=Risk.LOW, long_running=True)
    async def work(self, duration_s: Annotated[float, Q("s", gt=0, le=60)] = 0.2) -> None:
        """Work for a while."""
        await asyncio.sleep(duration_s)


def bus_lab() -> tuple[Lab, Any, BusUnit, BusUnit]:
    from labmux.transports import EmulatedTransport, ScriptedEmulator

    bus = EmulatedTransport(ScriptedEmulator({"1:PING": "1:OK", "2:PING": "2:OK"}))
    lab = Lab("wp4", policy=SafetyPolicy(confirm_at="high"))
    one, two = BusUnit("unit_1", transport=bus), BusUnit("unit_2", transport=bus)
    two.fail_on_connect = True
    lab.add_device(one)
    lab.add_device(two)
    return lab, bus, one, two


async def test_a_device_that_failed_to_connect_never_releases_a_shared_transport_twice() -> None:
    from labmux.errors import IdentityMismatchError

    lab, bus, one, two = bus_lab()
    async with lab:
        outcome = await lab.start()
        assert outcome["unit_1"] is None and outcome["unit_2"]["code"] == "identity_mismatch"  # type: ignore[index]
        assert bus.is_open and bus._users == 1
        assert (await lab.execute("unit_1", "ping")).result == "1:OK"
        for _ in range(2):  # the operator tries again, and again
            with pytest.raises(IdentityMismatchError):
                await lab.connect_device("unit_2", operator="pat")
            assert bus.is_open and bus._users == 1
        assert (await lab.execute("unit_1", "ping")).result == "1:OK"
        assert one.state is DeviceState.IDLE
        two.fail_on_connect = False
        await lab.connect_device("unit_2", operator="pat")
        assert bus._users == 2
        assert (await lab.execute("unit_2", "ping")).result == "2:OK"
    assert not bus.is_open and bus._users == 0


async def test_a_device_is_not_reconnected_under_a_running_job() -> None:
    from labmux.errors import DeviceBusyError

    lab, bus, one, _two = bus_lab()
    async with lab:
        job = await lab.submit("unit_1", "work", {"duration_s": 0.2})
        await until(lambda: job.state is JobState.RUNNING)
        with pytest.raises(DeviceBusyError, match="busy with"):
            await lab.connect_device("unit_1", operator="pat")
        assert await job.wait(10) and job.state is JobState.SUCCEEDED
        await lab.connect_device("unit_1", operator="pat")
        assert one.state is DeviceState.IDLE and bus._users == 1


async def test_reconnecting_is_bounded_by_the_connect_timeout() -> None:
    from labmux.errors import CommandTimeoutError

    class Slow(BusUnit):
        async def on_connect(self) -> None:
            if self.fail_on_connect:
                await asyncio.sleep(10)

    from labmux.transports import EmulatedTransport, ScriptedEmulator

    bus = EmulatedTransport(ScriptedEmulator({"1:PING": "1:OK"}))
    # The limit is far below the 10 s the slow unit takes, and far above what the other one does.
    lab = Lab("wp4", policy=SafetyPolicy(confirm_at="high", connect_timeout_s=1.0))
    one, slow = BusUnit("unit_1", transport=bus), Slow("unit_2", transport=bus)
    lab.add_device(one)
    lab.add_device(slow)
    async with lab:
        slow.fail_on_connect = True
        with pytest.raises(CommandTimeoutError, match="did not connect within"):
            await lab.connect_device("unit_2", operator="pat")
        assert slow.state is DeviceState.ERROR and bus._users == 1
        assert (await lab.execute("unit_1", "ping")).result == "1:OK"


async def test_a_second_start_waits_for_the_first() -> None:
    class SlowToConnect(Rig):
        async def on_connect(self) -> None:
            await asyncio.sleep(0.05)

    lab = Lab("wp4", policy=SafetyPolicy(confirm_at="high"))
    dev = SlowToConnect("rig_1")
    lab.add_device(dev)
    first = asyncio.ensure_future(lab.start())
    await asyncio.sleep(0.01)
    outcome = await lab.start()  # while the first is still connecting
    assert outcome == {"rig_1": None}
    assert dev.state is DeviceState.IDLE
    assert await first == {"rig_1": None}
    await lab.close()


# ---------------------------------------------------------------------------
# IO-2 and N22: the transport lock belongs to the exchange, waits are bounded, any event loop


def line() -> Any:
    from labmux.transports import EmulatedTransport, ScriptedEmulator

    # A generous limit: every exchange on it is expected to succeed (a test of a limit sets its own).
    return EmulatedTransport(ScriptedEmulator({"A?": "1", "B?": "2", "STOP": "OK"}), timeout_s=5)


@pytest.mark.parametrize(
    "how",
    ["plain", "shield", "gather", "wait_for", "task"],
)
async def test_what_runs_inside_an_exclusive_block_is_part_of_the_exchange(how: str) -> None:
    tr = line()
    await tr.open()
    try:
        async with asyncio.timeout(10):  # a deadlock fails here instead of hanging
            async with tr.exclusive():
                if how == "plain":
                    assert await tr.ask("A?") == "1"
                elif how == "shield":
                    assert await asyncio.shield(tr.ask("STOP")) == "OK"
                elif how == "gather":
                    assert await asyncio.gather(tr.ask("A?"), tr.ask("B?"), tr.ask("A?")) == ["1", "2", "1"]
                elif how == "wait_for":
                    assert await asyncio.wait_for(tr.ask("A?"), 5) == "1"
                else:
                    assert await asyncio.get_running_loop().create_task(tr.ask("B?")) == "2"
    finally:
        await tr.close()


async def test_run_for_can_stop_the_instrument_from_inside_an_exclusive_block() -> None:
    tr = line()
    await tr.open()
    sent: list[str] = []

    async def stop() -> None:
        sent.append(await tr.ask("STOP"))

    try:
        async with asyncio.timeout(10):
            async with tr.exclusive():
                await run_for(0.02, then=stop, tick_s=0.01)
        assert sent == ["OK"]
    finally:
        await tr.close()


async def test_a_transport_that_stays_busy_is_reported_not_waited_for() -> None:
    from labmux.errors import CommandTimeoutError

    tr = line()
    await tr.open()
    release = asyncio.Event()

    async def long_exchange() -> None:  # another device on the same bus
        async with tr.exclusive():
            await release.wait()

    holder = asyncio.ensure_future(long_exchange())
    await asyncio.sleep(0.01)
    loop = asyncio.get_running_loop()
    began = loop.time()
    with pytest.raises(CommandTimeoutError, match="transport busy for 0.05 s"):
        await tr.ask("STOP", timeout_s=0.05)
    assert loop.time() - began < 0.2
    with pytest.raises(CommandTimeoutError, match="transport busy"):
        async with tr.exclusive(timeout_s=0.05):
            pass
    release.set()
    await holder
    assert await tr.ask("A?") == "1"  # and afterwards it works
    await tr.close()


async def test_a_task_started_before_the_block_is_not_part_of_it() -> None:
    tr = line()
    await tr.open()
    order: list[str] = []
    inside = asyncio.Event()

    async def outsider() -> None:
        await inside.wait()
        order.append("outsider asks")
        order.append(await tr.ask("B?"))

    other = asyncio.ensure_future(outsider())
    async with tr.exclusive():
        inside.set()
        await asyncio.sleep(0.02)  # the outsider had its chance and must wait
        order.append("block ends")
    await other
    assert order == ["outsider asks", "block ends", "2"]
    await tr.close()


def test_a_transport_can_be_used_in_one_event_loop_after_another() -> None:
    tr = line()

    async def session() -> list[str]:
        await tr.open()
        try:
            async with tr.exclusive():
                return list(await asyncio.gather(tr.ask("A?"), tr.ask("B?")))
        finally:
            await tr.close()

    async def contended() -> list[str]:
        await tr.open()
        try:
            return list(await asyncio.gather(tr.ask("A?"), tr.ask("B?"), tr.ask("A?")))
        finally:
            await tr.close()

    assert asyncio.run(contended()) == ["1", "2", "1"]
    assert asyncio.run(session()) == ["1", "2"]
    assert asyncio.run(contended()) == ["1", "2", "1"]


# ---------------------------------------------------------------------------
# LOOP-1: one lab, one event loop; the thread-safe routes


async def test_a_coroutine_of_the_lab_called_from_another_thread_is_refused_with_the_route_to_use() -> None:
    from labmux.errors import LabmuxError

    lab, rig = rig_lab()
    async with lab:

        def from_a_thread() -> str:
            async def attempt() -> None:
                await lab.submit("rig_1", "agitate", {"duration_s": 0.01})

            try:
                asyncio.run(attempt())
            except LabmuxError as exc:
                return f"{exc.message} | {exc.hint}"
            return "accepted"

        said = await asyncio.to_thread(from_a_thread)
        assert "another thread or event loop" in said and "call_threadsafe" in said
        assert rig.log == []


async def test_call_threadsafe_runs_a_coroutine_on_the_labs_loop() -> None:
    lab, rig = rig_lab()
    async with lab:

        def from_a_thread() -> Any:
            future = lab.call_threadsafe(lab.execute("rig_1", "agitate", {"duration_s": 0.01}))
            return future.result(timeout=2)

        job = await asyncio.to_thread(from_a_thread)
        assert job.state is JobState.SUCCEEDED and rig.log == ["agitate"]


async def test_the_emergency_stop_from_another_thread_latches_at_once_and_stops_on_the_labs_loop() -> None:
    lab, rig = rig_lab()
    async with lab:
        run = await lab.submit("rig_1", "agitate", {"duration_s": 600})
        await until(lambda: rig.rpm == 300.0)

        def stop_button() -> tuple[bool, dict[str, Any]]:
            future = lab.emergency_stop_threadsafe("big red button", actor="kim")
            latched = lab.estop.engaged  # before the lab's loop has done anything
            return latched, future.result(timeout=2)

        latched, summary = await asyncio.to_thread(stop_button)
        assert latched
        assert summary["devices"] == {"rig_1": {"outcome": "stopped"}}
        assert run.state is JobState.CANCELLED and rig.rpm == 0.0
        assert lab.estop.reason == "big red button" and lab.estop.engaged_by == "kim"
        engaged = next(r for r in lab.audit.recent(50) if r["event"] == "estop.engaged")
        assert engaged["already_engaged"] is False


async def test_the_stops_are_carried_out_when_called_from_another_loop() -> None:
    lab, rig = rig_lab()
    async with lab:
        run = await lab.submit("rig_1", "agitate", {"duration_s": 600})
        await until(lambda: rig.rpm == 300.0)

        def from_a_thread() -> dict[str, Any]:
            return asyncio.run(lab.stop_device("rig_1", "noise"))

        summary = await asyncio.to_thread(from_a_thread)
        assert summary["outcome"] == "stopped" and run.state is JobState.CANCELLED

        def estop_from_a_thread() -> dict[str, Any]:
            return asyncio.run(lab.emergency_stop("smoke"))

        summary = await asyncio.to_thread(estop_from_a_thread)
        assert lab.estop.engaged and summary["devices"] == {"rig_1": {"outcome": "stopped"}}


async def test_an_approval_answered_from_another_thread_takes_effect_at_once() -> None:
    from labmux.errors import LabmuxError

    lab, _rig = rig_lab(SafetyPolicy(confirm_at="low", approval_timeout_s=3))
    detach = lab.approvals.attach_channel("console")
    async with lab:
        job = await lab.submit("rig_1", "agitate", {"duration_s": 0.01})
        await until(lambda: bool(lab.approvals.pending()))
        approval_id = lab.approvals.pending()[0].id

        def operator() -> str:
            try:
                lab.approvals.resolve(approval_id, approved=True, approver="kim")
            except LabmuxError as exc:
                refused = exc.hint or ""
            lab.approvals.resolve_threadsafe(approval_id, approved=True, approver="kim").result(timeout=2)
            return refused

        loop = asyncio.get_running_loop()
        began = loop.time()
        refused = await asyncio.to_thread(operator)
        assert "resolve_threadsafe" in refused
        assert await job.wait(10) and job.state is JobState.SUCCEEDED
        assert loop.time() - began < 1.0  # not when the three-second expiry timer woke the loop
    detach()


async def test_a_second_different_answer_is_refused_with_the_first_and_recorded() -> None:
    from labmux.errors import ApprovalAlreadyDecidedError

    lab, rig = rig_lab(SafetyPolicy(confirm_at="low"))
    detach = lab.approvals.attach_channel("console")
    async with lab:
        job = await lab.submit("rig_1", "agitate", {"duration_s": 0.01})
        await until(lambda: bool(lab.approvals.pending()))
        approval_id = lab.approvals.pending()[0].id
        lab.approvals.resolve(approval_id, approved=False, approver="kim", channel="web")
        with pytest.raises(ApprovalAlreadyDecidedError) as caught:  # before the job has even seen the "no"
            lab.approvals.resolve(approval_id, approved=True, approver="sam", channel="terminal")
        assert caught.value.details["first"] == {"approved": False, "approver": "kim", "channel": "web"}
        assert await job.wait(10) and job.state is JobState.DENIED
        lab.approvals.resolve(approval_id, approved=False, approver="kim", channel="web")  # same: quiet
        with pytest.raises(ApprovalAlreadyDecidedError):  # also after the job has dealt with it
            lab.approvals.resolve(approval_id, approved=True, approver="sam")
        late = [r for r in lab.audit.recent(50) if r["event"] == "approval.late_answer"]
        assert (
            len(late) == 2 and late[0]["first"]["approver"] == "kim" and late[0]["late"]["approver"] == "sam"
        )
        assert rig.log == []
    detach()


# ---------------------------------------------------------------------------
# EVT-1: events do not alias live state; protocol progress runs forwards; close ends subscriptions


async def test_an_event_says_what_was_true_when_it_was_published() -> None:
    lab, _rig = rig_lab()
    async with lab:
        with lab.events.subscribe() as subscription:
            steps = [{"device": "rig_1", "command": "park", "params": {"duration_s": 0.01}}, {"wait_s": 0.01}]
            job = await lab.run_protocol(steps, name="p")
            assert isinstance(job, Job) and await job.wait(10)
            created = None
            while (event := await subscription.get(0.05)) is not None:
                if event.type == "job.created":
                    created = event
            assert created is not None
            assert [s["status"] for s in created.data["steps"]] == ["pending", "pending"]
            assert job.snapshot()["steps"] is not job.steps
            snapshot = job.snapshot()
            snapshot["steps"][0]["result"]["parked"] = "changed by a listener"
            assert job.steps[0]["result"] == {"parked": True}


async def test_progress_of_a_protocol_never_runs_backwards() -> None:
    lab, _rig = rig_lab()
    async with lab:
        with lab.events.subscribe() as subscription:
            # Not four identical steps: a plan that repeats an acting step goes to a person (R4).
            steps = [
                {"device": "rig_1", "command": "agitate", "params": {"duration_s": 0.03 + n / 1000}}
                for n in range(4)
            ]
            job = await lab.run_protocol(steps, name="p")
            assert isinstance(job, Job) and await job.wait(10)
            seen = []
            while (event := await subscription.get(0.05)) is not None:
                if event.data.get("job_id") == job.id and event.data.get("progress") is not None:
                    seen.append(event.data["progress"])
            assert seen == sorted(seen), seen
            assert seen[-1] == 1.0 and any(0.0 < p < 0.25 for p in seen)


async def test_closing_the_lab_ends_every_subscription() -> None:
    lab, _rig = rig_lab()
    await lab.start()
    subscription = lab.events.subscribe()
    seen: list[str] = []

    async def follow() -> None:
        async for event in subscription:
            seen.append(event.type)

    following = asyncio.ensure_future(follow())
    await asyncio.sleep(0.01)
    await lab.close()
    async with asyncio.timeout(10):
        await following  # the iteration ended by itself
    assert seen[-1] == "lab.stopped"
    assert subscription.ended and await subscription.get(5) is None  # at once, not after 5 s


# ---------------------------------------------------------------------------
# N5, N6, N18: a time-out of a command that acts; an outcome that is unknown


class Lossy(Rig):
    """A driver whose commands lose their answers in the ways ``loss`` says."""

    driver = "toy.wp4_lossy"

    def setup(self) -> None:
        super().setup()
        self.loss = ""

    @command(risk=Risk.LOW)
    async def dose(self, volume_ul: Annotated[float, Q("ul", gt=0, le=1000)] = 10) -> None:
        """Dispense a dose."""
        from labmux.errors import CommandTimeoutError, OutcomeUnknownError

        self.log.append("dose sent")
        if self.loss == "timeout":
            raise CommandTimeoutError("read: no response within 0.5 s", hint="Check the cable.")
        if self.loss == "unknown":
            raise OutcomeUnknownError("the connection broke after DOSE went out")

    @command(risk=Risk.SAFE)
    async def level(self) -> float:
        """Read the level."""
        from labmux.errors import CommandTimeoutError

        if self.loss == "timeout":
            raise CommandTimeoutError("read: no response within 0.5 s")
        return 1.0


async def test_a_timed_out_command_that_acts_is_not_called_retryable() -> None:
    from labmux.tools import Toolset

    lab = Lab("wp4", policy=SafetyPolicy(confirm_at="high"))
    dev = Lossy("rig_1")
    dev.loss = "timeout"
    lab.add_device(dev)
    async with lab:
        tools = Toolset(lab)
        result = await tools.call("execute_command", {"device_id": "rig_1", "command": "dose"})
        error = result.data["error"]
        assert error["code"] == "timeout" and error["retryable"] is False
        assert (
            "state of the instrument is unknown" in error["hint"] and "do not simply repeat" in error["hint"]
        )
        assert error["details"]["outcome"] == "unknown"
        assert result.data["started"] is True
        # A reading keeps the ordinary meaning of the flag: repeating it is harmless.
        result = await tools.call("execute_command", {"device_id": "rig_1", "command": "level"})
        assert result.data["error"]["code"] == "timeout" and result.data["error"]["retryable"] is True
        assert dev.state is DeviceState.IDLE  # a time-out alone does not take the device out of service


async def test_a_lab_deadline_on_a_command_that_acts_is_not_called_retryable() -> None:
    class Slow(Rig):
        @command(risk=Risk.LOW, timeout_s=0.05)
        async def nudge(self) -> None:
            """A small move with a hard time limit."""
            await asyncio.sleep(5)

    lab = Lab("wp4", policy=SafetyPolicy(confirm_at="high"))
    lab.add_device(Slow("rig_1"))
    async with lab:
        job = await lab.execute("rig_1", "nudge")
        assert job.error is not None
        assert job.error["code"] == "timeout" and job.error["retryable"] is False
        assert "Do not simply send the command again" in job.error["hint"]


async def test_an_unknown_outcome_takes_the_device_out_of_service_and_says_why_in_plain_words() -> None:
    from labmux.errors import OutcomeUnknownError

    assert OutcomeUnknownError.code == "outcome_unknown" and OutcomeUnknownError.retryable is False
    lab = Lab("wp4", policy=SafetyPolicy(confirm_at="high"))
    dev = Lossy("rig_1")
    dev.loss = "unknown"
    lab.add_device(dev)
    async with lab:
        job = await lab.execute("rig_1", "dose")
        assert job.state is JobState.FAILED and job.error is not None
        assert job.error["code"] == "outcome_unknown" and job.error["retryable"] is False
        assert "may still be acting" in job.error["message"] and "operator must check" in job.error["message"]
        assert "Do not send the command again" in job.error["hint"]
        assert dev.state is DeviceState.ERROR
        status = lab.status()["devices"]["rig_1"]
        assert status["state"] == "error" and "may still be acting" in status["error"]["message"]
        from labmux.errors import DeviceNotConnectedError

        with pytest.raises(DeviceNotConnectedError, match="error state"):
            await lab.execute("rig_1", "dose")
        dev.loss = ""
        await lab.connect_device("rig_1", operator="pat")
        # (The same dose again would be put to a person: it may have acted already.)
        assert (await lab.execute("rig_1", "dose", {"volume_ul": 5})).state is JobState.SUCCEEDED


# ---------------------------------------------------------------------------
# N23: what the instrument says about a command whose parameters do not say what it does


class ProgramRunner(Rig):
    """Runs stored programs by name; tells the approver what a program does."""

    driver = "toy.wp4_programs"

    def setup(self) -> None:
        super().setup()
        self.programs = {"pcr": ["heat to 95 degC", "cool to 55 degC", "hold 72 degC for 30 s"]}
        self.context_mode = "ok"

    @command(risk=Risk.MODERATE)
    async def start_program(self, name: str) -> None:
        """Start a stored program."""
        self.log.append(f"program {name}")

    async def approval_context(self, command: str, params: Any) -> list[str]:
        if self.context_mode == "raises":
            raise RuntimeError("the program store is locked")
        if self.context_mode == "slow":
            await asyncio.sleep(30)
        if command != "start_program":
            return []
        lines = [f"step {n}: {text}" for n, text in enumerate(self.programs[params["name"]], 1)]
        if self.context_mode == "noisy":
            lines = ["evil\\u202e" + "x" * 500, "ok\\x1b[31m"] + [f"line {n}" for n in range(20)]
            lines = [line.encode().decode("unicode_escape") for line in lines]
        return lines


def program_lab(approver: Any) -> tuple[Lab, ProgramRunner, Any]:
    from labmux.context import CallContext

    lab = Lab("wp4", policy=SafetyPolicy(confirm_at="moderate"))
    dev = ProgramRunner("rig_1")
    lab.add_device(dev)
    return lab, dev, CallContext(actor="pat", source="test", approver=approver, approver_trust="operator")


async def test_the_approver_reads_what_the_instrument_says_and_approves_it() -> None:
    from labmux.safety.approval import ApprovalDecision

    asked: list[Any] = []

    async def approver(request: Any) -> Any:
        asked.append(request)
        return ApprovalDecision(True, "pat", "test")

    lab, dev, ctx = program_lab(approver)
    async with lab:
        job = await lab.execute("rig_1", "start_program", {"name": "pcr"}, ctx=ctx)
        assert job.state is JobState.SUCCEEDED
        item = asked[0].items[0]
        assert item.instrument_notes == (
            "step 1: heat to 95 degC",
            "step 2: cool to 55 degC",
            "step 3: hold 72 degC for 30 s",
        )
        assert item.to_dict()["instrument_notes"][0] == "step 1: heat to 95 degC"
        assert "the instrument says: step 2: cool to 55 degC" in asked[0].render()
        first_digest = asked[0].digest
        # The digest covers what the instrument said: another program body is another approval.
        dev.programs["pcr"] = ["heat to 120 degC"]
        job = await lab.execute("rig_1", "start_program", {"name": "pcr"}, ctx=ctx)
        assert asked[1].digest != first_digest
        # ... and a protocol step gets it too.
        protocol = await lab.run_protocol(
            [{"device": "rig_1", "command": "start_program", "params": {"name": "pcr"}}], name="p", ctx=ctx
        )
        assert isinstance(protocol, Job) and await protocol.wait(10)
        assert asked[2].items[0].instrument_notes == ("step 1: heat to 120 degC",)


@pytest.mark.parametrize("mode", ["noisy", "raises", "slow"])
async def test_what_the_instrument_says_is_bounded_and_never_holds_the_request_up(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import labmux.lab
    from labmux.safety.approval import ApprovalDecision

    monkeypatch.setattr(labmux.lab, "_CONTEXT_TIMEOUT_S", 0.05)
    asked: list[Any] = []

    async def approver(request: Any) -> Any:
        asked.append(request)
        return ApprovalDecision(True, "pat", "test")

    lab, dev, ctx = program_lab(approver)
    dev.context_mode = mode
    async with lab:
        async with asyncio.timeout(10):  # its 0.05 s and room for a slow machine, not the 30 s of "slow"
            job = await lab.execute("rig_1", "start_program", {"name": "pcr"}, ctx=ctx)
        assert job.state is JobState.SUCCEEDED
        notes = asked[0].items[0].instrument_notes
        if mode == "noisy":
            assert len(notes) == 10 and all(len(note) <= 200 for note in notes)
            assert "\\u202e" in notes[0] and "\\u001b" in notes[1]
            assert all(note.isprintable() for note in notes)
        else:
            assert len(notes) == 1 and "could not be read" in notes[0]


# ---------------------------------------------------------------------------
# Found when this work package was verified: sibling paths of the fixes above


class Shaking(Capability):
    """Shake a plate."""

    capability_id = "wp4v_shaking"

    @command(risk=Risk.LOW, long_running=True)
    async def shake(self, duration_s: Annotated[float, Q("s", gt=0, le=3600)] = 600) -> None:
        """Shake for the given time."""

    @command(risk=Risk.LOW, stop=True)
    async def stop_shaking(self) -> None:
        """Stop shaking."""


class ProgrammedShaking(Shaking):
    """Shake a plate, also by stored programs."""

    capability_id = "wp4v_programmed_shaking"

    @command(risk=Risk.LOW, long_running=True)
    async def shake_program(self, duration_s: Annotated[float, Q("s", gt=0, le=3600)] = 600) -> None:
        """Run a stored shaking program for the given time."""


class ProgramShaker(Device, ProgrammedShaking):
    """A shaker whose timed commands do not notice a stop (the lab has to end their jobs)."""

    driver = "toy.wp4v_program_shaker"
    maturity = Maturity.VERIFIED

    def setup(self) -> None:
        self.rpm = 0.0
        self.stops = 0

    async def stop(self) -> None:
        self.stops += 1
        self.rpm = 0.0

    async def shake(self, duration_s: float = 600) -> None:
        self.rpm = 300.0
        await run_for(duration_s, tick_s=0.01)

    async def shake_program(self, duration_s: float = 600) -> None:
        self.rpm = 500.0
        await run_for(duration_s, tick_s=0.01)

    async def stop_shaking(self) -> None:
        self.rpm = 0.0


async def test_the_stop_command_of_a_capability_ends_the_timed_command_its_extension_adds() -> None:
    lab = Lab("wp4", policy=SafetyPolicy(confirm_at="high"))
    shaker = ProgramShaker("sh_1")
    lab.add_device(shaker)
    async with lab:
        timed = await lab.submit("sh_1", "shake_program", {"duration_s": 600})
        await until(lambda: shaker.rpm == 500.0)
        stop = await lab.execute("sh_1", "stop_shaking")  # declared by the base capability
        assert stop.state is JobState.SUCCEEDED
        assert await timed.wait(10), "the stopped program would report progress for ten minutes"
        assert timed.state is JobState.CANCELLED
        assert timed.error is not None and timed.error["code"] == "stopped"
        assert timed.error["message"] == f"sh_1.shake_program was stopped by stop_shaking (job {stop.id})"
        assert shaker.stops == 0 and shaker.state is DeviceState.IDLE


async def test_a_request_still_being_checked_when_the_lab_begins_to_close_is_refused() -> None:
    """A request that passed the first look while its checks awaited must not start under the shutdown."""
    from labmux.errors import ShuttingDownError

    class SlowChecks(Rig):
        driver = "toy.wp4v_slow_checks"

        async def precheck(self, command: str, params: Any) -> None:
            await asyncio.sleep(0.05)

        async def on_disconnect(self) -> None:
            self.log.append("disconnecting")
            await asyncio.sleep(0.1)
            self.log.append("disconnected")

    lab = Lab("wp4", policy=SafetyPolicy(confirm_at="high"))
    rig = SlowChecks("rig_1")
    lab.add_device(rig)
    preflight = lab.preflight

    async def slow_preflight(*args: Any, **kwargs: Any) -> Any:  # a check of the plan that awaits
        await asyncio.sleep(0.05)
        return await preflight(*args, **kwargs)

    lab.preflight = slow_preflight  # type: ignore[method-assign]
    await lab.start()
    single = asyncio.ensure_future(lab.submit("rig_1", "park", {"duration_s": 0.01}))
    plan = asyncio.ensure_future(
        lab.run_protocol([{"device": "rig_1", "command": "park", "params": {"duration_s": 0.01}}], name="p")
    )
    await asyncio.sleep(0.01)
    await lab.close()
    for attempt in (single, plan):
        with pytest.raises(ShuttingDownError):
            await attempt
    assert "park begins" not in rig.log
    assert rig.log == ["disconnecting", "disconnected"]


async def test_closing_ends_even_if_a_driver_does_not_disconnect() -> None:
    class Stuck(Rig):
        driver = "toy.wp4v_stuck"

        async def on_disconnect(self) -> None:
            await asyncio.sleep(3600)

    lab = Lab("wp4", policy=SafetyPolicy(confirm_at="high", stop_timeout_s=0.1))
    rig = Stuck("rig_1")
    lab.add_device(rig)
    await lab.start()
    async with asyncio.timeout(10):  # not the hour the driver would take
        await lab.close()
    assert rig.state is DeviceState.DISCONNECTED
    assert rig.last_error is not None and "did not complete within 0.1 s" in rig.last_error["message"]
    assert rig.stops == 0  # closing stops no device


async def test_a_device_is_not_reconnected_under_its_stop() -> None:
    from labmux.errors import DeviceBusyError

    class SlowStop(Rig):
        driver = "toy.wp4v_slow_stop"

        async def on_connect(self) -> None:
            self.log.append("on_connect")

        async def stop(self) -> None:
            self.log.append("stop begins")
            await asyncio.sleep(0.1)
            self.log.append("stop done")

    lab, _ = rig_lab()
    rig = SlowStop("rig_2")
    lab.add_device(rig)
    async with lab:
        stopping = asyncio.ensure_future(lab.stop_device("rig_2"))
        await until(lambda: "stop begins" in rig.log)
        with pytest.raises(DeviceBusyError, match="being stopped"):
            await lab.connect_device("rig_2", operator="pat")
        assert (await stopping)["outcome"] == "stopped"
        assert rig.log == ["on_connect", "stop begins", "stop done"]
        await lab.connect_device("rig_2", operator="pat")  # afterwards it is
        assert rig.state is DeviceState.IDLE


async def test_an_unknown_outcome_keeps_what_the_driver_advises() -> None:
    from labmux.errors import OutcomeUnknownError

    class Advising(Rig):
        driver = "toy.wp4v_advising"

        @command(risk=Risk.LOW)
        async def move(self) -> None:
            """Move the arm."""
            raise OutcomeUnknownError(
                "the arm did not report back", hint="Press the red button on the arm if it still moves."
            )

    lab = Lab("wp4", policy=SafetyPolicy(confirm_at="high"))
    lab.add_device(Advising("rig_1"))
    async with lab:
        job = await lab.execute("rig_1", "move")
        assert job.error is not None and job.error["code"] == "outcome_unknown"
        assert job.error["hint"].startswith("Press the red button on the arm if it still moves.")
        assert "Do not send the command again" in job.error["hint"]


async def test_an_instrument_description_that_ignores_its_time_limit_holds_nothing_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import labmux.lab
    from labmux.safety.approval import ApprovalDecision

    monkeypatch.setattr(labmux.lab, "_CONTEXT_TIMEOUT_S", 0.05)
    released = asyncio.Event()

    class Deaf(ProgramRunner):
        driver = "toy.wp4v_deaf_context"

        async def approval_context(self, command: str, params: Any) -> list[str]:
            while not released.is_set():
                with contextlib.suppress(asyncio.CancelledError):
                    await released.wait()
            return ["too late"]

    async def approver(request: Any) -> Any:
        return ApprovalDecision(True, "pat", "test")

    from labmux.context import CallContext

    lab = Lab("wp4", policy=SafetyPolicy(confirm_at="moderate"))
    dev = Deaf("rig_1")
    lab.add_device(dev)
    ctx = CallContext(actor="pat", source="test", approver=approver, approver_trust="operator")
    async with lab:
        loop = asyncio.get_running_loop()
        loop.call_later(30, released.set)  # the hook gives up by itself only after this
        began = loop.time()
        job = await lab.execute("rig_1", "start_program", {"name": "pcr"}, ctx=ctx)
        # Its 0.05 s and room for a slow machine, not the 30 s the hook holds on for.
        assert loop.time() - began < 10, "the request waited for a hook that was out of time"
        assert job.state is JobState.SUCCEEDED
        released.set()
        await asyncio.sleep(0.01)


def test_a_task_of_an_old_event_loop_that_ends_late_does_not_free_the_transport_of_the_new_one() -> None:
    tr = line()
    entered = asyncio.Event()
    held: list[Any] = []

    async def old() -> None:
        nonlocal entered
        entered = asyncio.Event()
        await tr.open()

        async def hold() -> None:
            async with tr.exclusive():
                entered.set()
                await asyncio.sleep(3600)

        held.append(asyncio.get_running_loop().create_task(hold()))
        await entered.wait()

    loop = asyncio.new_event_loop()
    loop.run_until_complete(old())  # the holder is left pending: its loop is simply abandoned

    async def new() -> bool:
        async with tr.exclusive():
            held[0].get_coro().close()  # the old holder ends now, late (garbage collection)
            # Not started from within the block: an unrelated task, which has to wait.
            waiter = asyncio.get_running_loop().create_task(
                tr.ask("A?", timeout_s=5), context=contextvars.Context()
            )
            await asyncio.sleep(0.02)
            free = waiter.done()
        await waiter
        return free

    try:
        assert asyncio.run(new()) is False, "another task got the transport in the middle of an exchange"
    finally:
        loop.close()
