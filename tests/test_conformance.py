"""The conformance kit (labmux.testing): it passes good drivers and catches the usual mistakes."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Annotated, Any

import pytest
from pydantic import BaseModel

from labmux import Device, Maturity, Q, Risk, command, prop, run_for
from labmux.capabilities import Shaking, TemperatureControl, Weighing, WeightReading
from labmux.errors import DeviceError, InterlockError
from labmux.sim.base import SimDevice
from labmux.testing import ConformanceReport, check_driver, static_findings
from labmux.transports.base import BaseTransport
from labmux.transports.emulated import EmulatedTransport, ScriptedEmulator

pytestmark = pytest.mark.anyio


class _Shaker(Shaking, SimDevice):
    """A small simulated shaker that does everything the capability asks."""

    driver = "test.shaker"

    def sim_init(self) -> None:
        self.sim_speed = 0.0
        self.sim_stops = 0

    async def sim_stop(self) -> None:
        self.sim_speed = 0.0
        self.sim_stops += 1

    async def start_shaking(self, speed_rpm: float, duration_s: float | None = None) -> None:
        self.sim_speed = speed_rpm
        if duration_s is not None:
            await run_for(duration_s, then=self.stop_shaking, sleep=self.clock.sleep, what="shaking")

    async def stop_shaking(self) -> None:
        self.sim_speed = 0.0

    async def shaking_speed_rpm(self) -> float:
        return self.sim_speed


def _errors(report: ConformanceReport) -> str:
    return "\n".join(str(f) for f in report.errors)


async def test_a_good_simulated_driver_conforms() -> None:
    report = await check_driver(_Shaker, exercise={"start_shaking": {"speed_rpm": 300, "duration_s": 2}})
    assert report.ok, report.summary()
    assert report.simulated
    assert report.exercised == ["stop_shaking", "start_shaking"]
    assert report.not_exercised == []
    assert "conforms" in report.summary()
    report.raise_if_failed()


async def test_commands_that_act_and_were_not_run_are_listed() -> None:
    report = await check_driver(_Shaker)
    assert report.ok, report.summary()
    assert report.not_exercised == ["start_shaking"]
    assert "not exercised" in report.summary()


async def test_an_instance_can_be_checked_and_keeps_its_state() -> None:
    device = _Shaker("shaker_1", options={"time_scale": 1000.0}, simulated=True)
    report = await check_driver(device, exercise={"start_shaking": {"speed_rpm": 500}})
    assert report.ok, report.summary()
    assert device.sim_stops >= 3  # twice when idle, and again after the command


class _BenchShaker(Shaking, Device):
    """A shaker driver for a real instrument (it only counts what it is asked to do)."""

    driver = "test.bench_shaker"
    limits = {"start_shaking": {"speed_rpm": {"min": 100, "max": 1500}}}

    def setup(self) -> None:
        self.calls = 0

    async def start_shaking(self, speed_rpm: float, duration_s: float | None = None) -> None:
        self.calls += 1

    async def stop_shaking(self) -> None:
        self.calls += 1

    async def stop(self) -> None:
        self.calls += 1

    async def shaking_speed_rpm(self) -> float:
        self.calls += 1
        return 0.0


async def test_a_device_on_real_hardware_is_never_exercised() -> None:
    device = _BenchShaker("shaker_1")
    assert not device.simulated
    report = await check_driver(device, exercise={"start_shaking": {"speed_rpm": 300}})
    assert not report.ok
    assert "never run against real hardware" in _errors(report)
    assert device.calls == 0


def test_static_findings_for_something_that_is_not_a_driver() -> None:
    findings = static_findings(dict)
    assert [f.level for f in findings] == ["error"]
    assert "not a subclass of labmux.Device" in findings[0].message


class _NoStop(Shaking, Device):
    """Starts things and has no way to make them safe."""

    driver = "test.no_stop"

    async def start_shaking(self, speed_rpm: float, duration_s: float | None = None) -> None:
        return None

    async def stop_shaking(self) -> None:
        return None

    async def shaking_speed_rpm(self) -> float:
        return 0.0


async def test_a_driver_without_stop_is_refused_before_anything_runs() -> None:
    report = await check_driver(_NoStop)
    assert not report.ok
    assert "does not define stop()" in _errors(report)
    assert not report.simulated and report.exercised == []
    with pytest.raises(AssertionError, match="does NOT conform"):
        report.raise_if_failed()


class _BadName(_Shaker):
    """A shaker whose registry name breaks the rules."""

    driver = "Shaker 3000"


def test_driver_names_must_be_lowercase_and_dotted() -> None:
    findings = static_findings(_BadName)
    assert any(f.level == "error" and "lowercase and dot-separated" in f.message for f in findings)


class _WrongType(_Shaker):
    """Reports its speed as text."""

    driver = "test.wrong_type"

    async def shaking_speed_rpm(self) -> float:
        return "fast"  # type: ignore[return-value]


async def test_a_property_of_the_wrong_type_is_an_error() -> None:
    report = await check_driver(_WrongType)
    assert not report.ok
    assert "shaking_speed_rpm" in _errors(report) and "could not be read" in _errors(report)


class _StopOnce(_Shaker):
    """Its stop() fails when the instrument is already idle."""

    driver = "test.stop_once"

    async def stop(self) -> None:
        if self.sim_stops:
            raise DeviceError("already stopped")
        self.sim_stops += 1


async def test_stop_must_be_idempotent() -> None:
    report = await check_driver(_StopOnce)
    assert not report.ok
    assert "a second time" in _errors(report) and "idempotent" in _errors(report)


class _OneStopAtATime(_Shaker):
    """Its stop() falls over when a second call arrives while the first is still at work."""

    driver = "test.one_stop_at_a_time"

    def sim_init(self) -> None:
        self.sim_speed = 0.0
        self.sim_stops = 0
        self.sim_stopping = False

    async def sim_stop(self) -> None:
        if self.sim_stopping:
            raise DeviceError("already stopping")
        self.sim_stopping = True
        try:
            await asyncio.sleep(0.01)
            self.sim_speed = 0.0
        finally:
            self.sim_stopping = False


async def test_stop_must_tolerate_overlapping_calls() -> None:
    report = await check_driver(_OneStopAtATime)
    assert not report.ok
    assert "two calls at the same time" in _errors(report) and "overlapping" in _errors(report)


class _Stubborn(_Shaker):
    """Its timed command swallows cancellation."""

    driver = "test.stubborn"

    async def start_shaking(self, speed_rpm: float, duration_s: float | None = None) -> None:
        self.sim_speed = speed_rpm
        if duration_s is None:
            return
        waited = 0.0
        while waited < 0.6:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(0.02)
            waited += 0.02


async def test_a_command_that_ignores_cancellation_is_caught() -> None:
    report = await check_driver(
        _Stubborn, exercise={"start_shaking": {"speed_rpm": 300, "duration_s": 1}}, limit_s=0.2
    )
    assert not report.ok
    assert "carried on after being cancelled" in _errors(report)


class _Swallower(_Shaker):
    """Its timed command stops when cancelled, but then returns as if it had finished."""

    driver = "test.swallower"

    async def start_shaking(self, speed_rpm: float, duration_s: float | None = None) -> None:
        self.sim_speed = speed_rpm
        if duration_s is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self.clock.sleep(duration_s)
            self.sim_speed = 0.0


async def test_a_command_that_swallows_its_cancellation_is_caught() -> None:
    report = await check_driver(_Swallower, exercise={"start_shaking": {"speed_rpm": 300, "duration_s": 60}})
    assert not report.ok
    assert "swallowed its cancellation" in _errors(report)


async def test_an_open_ended_start_has_nothing_to_cancel() -> None:
    report = await check_driver(_Shaker, exercise={"start_shaking": {"speed_rpm": 300}})
    assert report.ok, report.summary()


class _OneShot(_Shaker):
    """A timed command that cannot start again until something else has happened (think: a gripper
    that holds the plate after a pick)."""

    driver = "test.one_shot"

    def sim_init(self) -> None:
        self.sim_speed = 0.0
        self.sim_stops = 0
        self.sim_used = False

    async def start_shaking(self, speed_rpm: float, duration_s: float | None = None) -> None:
        if self.sim_used:
            raise InterlockError("already used once", hint="Reload the device first.")
        self.sim_used = True
        await super().start_shaking(speed_rpm, duration_s)


async def test_a_command_that_refuses_its_second_run_is_not_a_cancellation_defect() -> None:
    report = await check_driver(_OneShot, exercise={"start_shaking": {"speed_rpm": 300, "duration_s": 2}})
    assert report.ok, report.summary()
    assert report.exercised == ["stop_shaking", "start_shaking"]
    assert report.not_cancelled == ["start_shaking"]
    assert any("cancelling it was not tested" in str(f) for f in report.warnings)


async def test_exercising_a_command_the_device_does_not_have_is_an_error() -> None:
    report = await check_driver(_Shaker, exercise={"launch": {}})
    assert "no such command" in _errors(report)


class _Extras(_Shaker):
    """Adds commands of its own that break the conventions."""

    driver = "test.extras"

    @command(risk=Risk.LOW)
    async def start_fan(self, speed: Annotated[float, Q(ge=0, le=100)]) -> None:
        """Start the cooling fan."""

    @prop
    async def weight_g(self) -> float:
        """Not what it says."""
        return 0.0


def test_a_drivers_own_commands_are_linted() -> None:
    findings = static_findings(_Extras)
    text = "\n".join(str(f) for f in findings)
    assert "number without a unit" in text  # 'speed' says nothing about its unit
    assert "standard member of capability 'weighing'" in text  # the name is taken by the standard


class _BathOptions(BaseModel):
    with_simulator: bool = True


class _Bath(TemperatureControl, Device):
    """A circulating bath that talks over a serial line."""

    driver = "test.bath"
    transport_kind = "stream"
    Options = _BathOptions
    limits = {"set_temperature": {"temperature_c": {"min": -20, "max": 150}}}

    @classmethod
    def simulator(cls, options: BaseModel) -> BaseTransport | None:
        if not getattr(options, "with_simulator", True):
            return None
        state = {"target": "OFF"}

        def set_target(line: str) -> str:
            state["target"] = line.split()[1]
            return "OK"

        def stop(_line: str) -> str:
            state["target"] = "OFF"
            return "OK"

        replies: dict[str, Any] = {
            "T?": "21.50",
            "S?": lambda _line: state["target"],
            "STOP": stop,
        }

        class _Emulator(ScriptedEmulator):
            def handle(self, line: str) -> str | None:
                if line.startswith("S "):
                    self.received.append(line)
                    return set_target(line)
                return super().handle(line)

        return EmulatedTransport(_Emulator(replies))

    async def set_temperature(self, temperature_c: float, ramp_rate_c_min: float | None = None) -> None:
        reply = await self.transport.ask(f"S {temperature_c:.2f}")
        if reply != "OK":
            raise DeviceError(f"unexpected reply {reply!r}")

    async def stop_temperature_control(self) -> None:
        await self.transport.ask("STOP")

    async def stop(self) -> None:
        await self.transport.ask("STOP")

    async def temperature_c(self) -> float:
        return float(await self.transport.ask("T?"))

    async def target_temperature_c(self) -> float | None:
        reply = await self.transport.ask("S?")
        return None if reply == "OFF" else float(reply)


async def test_a_transport_driver_runs_against_its_own_emulator() -> None:
    report = await check_driver(_Bath, exercise={"set_temperature": {"temperature_c": 37}})
    assert report.ok, report.summary()
    assert "set_temperature" in report.exercised and "stop_temperature_control" in report.exercised
    # 'ramp_rate_c_min' was not narrowed and the bath does not say it lacks ramps: advice, not an error.
    assert any("ramp_rate_c_min" in f.where for f in report.warnings)
    assert not any(f.where.endswith("set_temperature.temperature_c") for f in report.warnings)


async def test_a_transport_driver_without_emulator_cannot_be_run() -> None:
    report = await check_driver(_Bath, options={"with_simulator": False})
    assert report.ok  # nothing wrong with the class...
    assert not report.simulated  # ...but nothing was proven either
    assert "has no simulator()" in "\n".join(str(f) for f in report.warnings)
    assert "nothing was run" in report.summary()


async def test_bad_options_are_reported_not_raised() -> None:
    report = await check_driver(_Bath, options={"with_simulator": "perhaps"})
    assert not report.ok
    assert "could not be created" in _errors(report)


class _Scale(Weighing, SimDevice):
    """A simulated balance whose reading command returns the wrong shape."""

    driver = "test.scale"

    async def read_weight(self, stable_only: bool = True, timeout_s: float = 15.0) -> WeightReading:
        return {"weight": 1.0}  # type: ignore[typeddict-item,typeddict-unknown-key]

    async def tare(self) -> None:
        return None

    async def zero(self) -> None:
        return None

    async def weight_g(self) -> float:
        return 1.0


async def test_read_only_commands_run_without_being_asked_and_results_are_checked() -> None:
    report = await check_driver(_Scale)
    assert not report.ok
    assert "read_weight" in _errors(report)


def test_maturity_decides_whether_unnarrowed_ranges_are_reported() -> None:
    class _Hot(_Bath):
        """The same bath, accepting whatever the capability allows."""

        driver = "test.hot"
        limits = {}

    assert any(
        "accepts the whole range" in f.message and f.where.endswith("set_temperature.temperature_c")
        for f in static_findings(_Hot)
    )

    class _TwinHot(_Hot, SimDevice):
        """A simulation has no ranges of its own to narrow."""

        driver = "test.twin_hot"
        transport_kind = None
        maturity = Maturity.SIMULATED  # valid only for a SimDevice without a transport (fix list H7)

    assert not any("accepts the whole range" in f.message for f in static_findings(_TwinHot))
