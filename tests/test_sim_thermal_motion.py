"""Tests of the simulated temperature, shaking, stirring, centrifugation, thermocycling and
atmosphere mixins.

No test waits for real time, apart from the conformance kit, which runs the
devices on their own scaled clocks.  The models run on one of three clocks:

* :class:`_ManualClock` moves when something sleeps on it or the test advances
  it - for curves at exact simulated times and commands that run to their end;
* :class:`_SteppedClock` moves only when the test runs it, and wakes sleepers
  in the order they are due - for everything concurrent: a command cancelled
  halfway, a stop arriving while a timed command runs, a timer that is late;
* :class:`_LateClock` overshoots every sleep by a fixed amount, as real timers
  do, which at a large ``time_scale`` is a lot of simulated time.
"""

from __future__ import annotations

import asyncio
import heapq
import math
import time
from collections.abc import Coroutine
from typing import Any, TypeVar

import pytest
from pydantic import ConfigDict

from labmux import CallContext, JobState, Lab
from labmux.capabilities.atmosphere_control import AtmosphereControl
from labmux.capabilities.centrifugation import Centrifugation, SpinResult
from labmux.capabilities.shaking import Shaking
from labmux.capabilities.stirring import Stirring
from labmux.capabilities.temperature import TemperatureControl, TemperatureSensing
from labmux.capabilities.thermocycling import ProfileStage, Thermocycling
from labmux.capability import capability_spec, class_interface
from labmux.device import Device
from labmux.errors import (
    CommandStoppedError,
    DeviceBusyError,
    DeviceError,
    InterlockError,
    InvalidParametersError,
)
from labmux.events import Event
from labmux.registry import Registry
from labmux.registry import registry as default_registry
from labmux.safety.approval import ApprovalDecision, ApprovalRequest
from labmux.sim.atmosphere_control import SimAtmosphereControl
from labmux.sim.base import SimClock, SimDevice, SimOptions
from labmux.sim.centrifugation import SimCentrifugation
from labmux.sim.shaking import SimShaking
from labmux.sim.stirring import SimStirring
from labmux.sim.temperature import SimTemperatureControl, SimTemperatureSensing
from labmux.sim.thermocycling import SimThermocycling
from labmux.sim.twin import build_twin
from labmux.testing import check_driver

pytestmark = pytest.mark.anyio


# -- clocks ---------------------------------------------------------------------------


class _ManualClock(SimClock):
    """Simulated time that moves only when slept on or advanced."""

    def __init__(self) -> None:
        super().__init__(1.0)
        self.t = 0.0

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds)
        await asyncio.sleep(0)

    def advance(self, seconds: float) -> None:
        self.t += seconds


class _LateClock(_ManualClock):
    """A manual clock on which every sleep ends ``late_s`` simulated seconds late."""

    def __init__(self, late_s: float) -> None:
        super().__init__()
        self.late_s = late_s

    async def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds) + self.late_s
        await asyncio.sleep(0)


async def _settle() -> None:
    """Let every task run until it waits for the clock again."""
    for _ in range(10):
        await asyncio.sleep(0)


class _SteppedClock(SimClock):
    """Simulated time that moves only when the test runs it.

    Whoever sleeps on it waits until the test lets that much time pass with
    :meth:`run`.  Setting ``t`` directly moves time without waking anybody:
    that is a timer firing late.
    """

    def __init__(self) -> None:
        super().__init__(1.0)
        self.t = 0.0
        self._sleepers: list[tuple[float, int, asyncio.Future[None]]] = []
        self._count = 0

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        woken: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._count += 1
        heapq.heappush(self._sleepers, (self.t + seconds, self._count, woken))
        await woken

    async def run(self, seconds: float) -> None:
        """Let ``seconds`` pass, waking each sleeper when it is due."""
        end = self.t + seconds
        await _settle()
        while self._sleepers and self._sleepers[0][0] <= end:
            due, _, woken = heapq.heappop(self._sleepers)
            self.t = max(self.t, due)
            if not woken.done():  # its task may have been cancelled meanwhile
                woken.set_result(None)
                await _settle()
        self.t = end
        await _settle()


# -- devices ---------------------------------------------------------------------------


class _Options(SimOptions):
    """SimOptions that also accept the mixins' tunables."""

    model_config = ConfigDict(extra="allow")


class _Thermometer(SimTemperatureSensing, SimDevice):
    """Test thermometer."""

    driver = "test.thermometer"
    Options = _Options


class _Heater(SimTemperatureControl, SimDevice):
    """Test heating block."""

    driver = "test.heater"
    Options = _Options


class _Shaker(SimShaking, SimDevice):
    """Test shaker."""

    driver = "test.shaker"
    Options = _Options


class _Stirrer(SimStirring, SimDevice):
    """Test stirrer."""

    driver = "test.stirrer"
    Options = _Options


class _HotplateStirrer(SimTemperatureControl, SimStirring, SimDevice):
    """Test hotplate stirrer."""

    driver = "test.hotplate_stirrer"
    Options = _Options


class _ShakerStirrer(SimShaking, SimStirring, SimDevice):
    """Test device that shakes and stirs."""

    driver = "test.shaker_stirrer"
    Options = _Options


class _StirrerShaker(SimStirring, SimShaking, SimDevice):
    """Test device that stirs and shakes: the same mixins, the other way round."""

    driver = "test.stirrer_shaker"
    Options = _Options


class _Centrifuge(SimCentrifugation, SimDevice):
    """Test centrifuge."""

    driver = "test.centrifuge"
    Options = _Options


class _Cycler(SimThermocycling, SimDevice):
    """Test thermal cycler."""

    driver = "test.cycler"
    Options = _Options


class _Incubator(SimAtmosphereControl, SimDevice):
    """Test incubator chamber."""

    driver = "test.incubator"
    Options = _Options


class _Everything(
    SimTemperatureControl,
    SimShaking,
    SimStirring,
    SimCentrifugation,
    SimThermocycling,
    SimAtmosphereControl,
    SimDevice,
):
    """Every mixin of this group on one device."""

    driver = "test.everything"
    Options = _Options


_D = TypeVar("_D", bound=Device)
_T = TypeVar("_T")


async def _on(cls: type[_D], clock: SimClock, **options: Any) -> _D:
    """A connected device whose models run on ``clock``."""
    device = cls("dev", options={"seed": 7, **options})
    assert isinstance(device, SimDevice)
    device.clock = clock
    # Restart every model on the new clock, as SimDevice.setup does at construction.
    for klass in reversed(type(device).__mro__):
        init = vars(klass).get("sim_init")
        if init is not None:
            init(device)
    await device.connect()
    return device


async def _make(cls: type[_D], **options: Any) -> tuple[_D, _ManualClock]:
    """A connected device on a manual clock, and that clock."""
    clock = _ManualClock()
    return await _on(cls, clock, **options), clock


async def _start(command: Coroutine[Any, Any, _T]) -> asyncio.Task[_T]:
    """Start a command and let it run until it waits for the clock."""
    task = asyncio.ensure_future(command)
    await _settle()
    return task


def _outcome(task: asyncio.Task[_T]) -> _T:
    """What a command returned (or raise what it raised); it must have ended."""
    assert task.done(), "the command is still waiting for the clock"
    return task.result()


def _state(device: object, name: str) -> Any:
    """A simulation attribute as it is now.

    Read through a function, so that the type checker does not pin the value between asserts.
    """
    return getattr(device, name)


async def _approve(request: ApprovalRequest) -> ApprovalDecision:
    """The person at the bench, who says yes."""
    return ApprovalDecision(True, "pat", "test", "")


async def _cancel(task: asyncio.Task[Any]) -> None:
    """Cancel a running command; it must give way without waiting for the clock."""
    assert not task.done()
    task.cancel()
    await _settle()
    assert task.cancelled(), "the command did not give way at once"


# -- conformance and completeness ------------------------------------------------------

# The kit runs each of these to its end, then starts it again and cancels it after 10 ms: at its
# time scale of 1000 that is 10 simulated seconds, so the timed commands last about 40 of them.
# Commands that need the motor at rest come before the one that the kit leaves running down.
_SHAKE: dict[str, Any] = {"speed_rpm": 500, "duration_s": 40}
_STIR: dict[str, Any] = {"speed_rpm": 300, "duration_s": 40}
_SPIN: dict[str, Any] = {"duration_s": 40, "speed_rpm": 3000}
_PROFILE: dict[str, Any] = {
    "stages": [
        {"steps": [{"temperature_c": 50, "hold_s": 5}, {"temperature_c": 40, "hold_s": 5}], "repeat_count": 2}
    ],
    "lid_temperature_c": 100,
    "sample_volume_ul": 25,
}

_CASES: list[tuple[type[Device], type, dict[str, dict[str, Any]]]] = [
    (_Thermometer, TemperatureSensing, {}),
    (_Heater, TemperatureControl, {"set_temperature": {"temperature_c": 37, "ramp_rate_c_min": 5}}),
    (_Shaker, Shaking, {"unlock_plate": {}, "lock_plate": {}, "start_shaking": _SHAKE}),
    (_Stirrer, Stirring, {"start_stirring": _STIR}),
    (_Centrifuge, Centrifugation, {"present_bucket": {"bucket_index": 2}, "spin": _SPIN}),
    (_Cycler, Thermocycling, {"run_profile": _PROFILE}),
    (_Incubator, AtmosphereControl, {"set_atmosphere": {"co2_pct": 5, "o2_pct": 5, "humidity_pct": 90}}),
]


@pytest.mark.parametrize(("cls", "capability", "exercise"), _CASES, ids=lambda v: getattr(v, "__name__", ""))
async def test_conformance(cls: type[Device], capability: type, exercise: dict[str, dict[str, Any]]) -> None:
    report = await check_driver(cls, exercise=exercise)
    assert report.ok, report.summary()
    assert report.warnings == [], report.summary()
    assert report.not_exercised == [], report.summary()


@pytest.mark.parametrize(("cls", "capability", "exercise"), _CASES, ids=lambda v: getattr(v, "__name__", ""))
def test_every_member_is_implemented(cls: type[Device], capability: type, exercise: object) -> None:
    spec = capability_spec(capability)
    interface = class_interface(cls)
    assert set(spec.commands) <= set(interface.commands)
    assert set(spec.properties) <= set(interface.properties)


# -- composition -------------------------------------------------------------------------

_SIMULATORS: dict[str, type] = {
    "temperature_sensing": SimTemperatureSensing,
    "temperature_control": SimTemperatureControl,
    "shaking": SimShaking,
    "stirring": SimStirring,
    "centrifugation": SimCentrifugation,
    "thermocycling": SimThermocycling,
    "atmosphere_control": SimAtmosphereControl,
}
_MIXINS = list(_SIMULATORS.values())
_HOOKS = {"sim_init", "sim_stop", "sim_precheck", "sim_connect"}


async def test_all_mixins_compose_on_one_device_and_conform() -> None:
    exercise: dict[str, dict[str, Any]] = {
        "set_temperature": {"temperature_c": 37},
        "unlock_plate": {},
        "lock_plate": {},
        "start_shaking": _SHAKE,
        "start_stirring": _STIR,
        "present_bucket": {"bucket_index": 2},
        "spin": _SPIN,
        "run_profile": _PROFILE,
        "set_atmosphere": {"co2_pct": 5, "o2_pct": 5, "humidity_pct": 90},
    }
    # Twice the kit's time scale: what is new here is the composition, and the test is half as long.
    report = await check_driver(_Everything, options={"time_scale": 2000}, exercise=exercise)
    assert report.ok, report.summary()
    assert report.warnings == [], report.summary()
    assert report.not_exercised == [], report.summary()


def test_mixins_leave_the_hooks_of_the_device_alone() -> None:
    # setup, stop, precheck and the options belong to the composed device; a mixin has sim_ hooks.
    reserved = {"__init__", "setup", "stop", "precheck", "on_connect", "Options", "driver"}
    for mixin in _MIXINS:
        assert not reserved & set(vars(mixin)), mixin.__name__


def test_mixins_share_no_helper_and_no_state_names() -> None:
    # Composed on one device, two mixins that define the same private helper or keep their
    # state under the same name silently use each other's (the conformance kit cannot tell).
    owners: dict[str, type] = {}
    for mixin in _MIXINS:
        composed = type(
            f"_Only{mixin.__name__}", (mixin, SimDevice), {"__doc__": "One mixin.", "driver": "t.one"}
        )
        device = composed("dev", options={})
        related = [klass for klass in mixin.__mro__ if klass in _MIXINS]  # a mixin and those it builds on
        names = {name for klass in related for name in vars(klass) if "sim_" in name and name not in _HOOKS}
        names |= {name for name in vars(device) if name.startswith("sim_")}
        for name in sorted(names):
            other = owners.setdefault(name, mixin)
            assert other in related or mixin in other.__mro__, (
                f"{mixin.__name__} and {other.__name__} both use the name {name}"
            )


async def _check_both_motors(device: _ShakerStirrer | _StirrerShaker, clock: _ManualClock) -> None:
    await device.start_stirring(1000.0)
    clock.advance(1.0)
    assert await device.stirring_speed_rpm() == 500.0  # the stirrer's 500 rpm/s, not the shaker's 1000
    await device.start_shaking(800.0)
    clock.advance(0.4)
    assert await device.shaking_speed_rpm() == 400.0  # the shaker's 1000 rpm/s, not the stirrer's 500
    clock.advance(10)
    before = clock.t
    await device.stop_stirring()
    assert clock.t - before == pytest.approx(2.0, abs=0.01)  # waited for its own magnet to stop
    assert await device.stirring_speed_rpm() == 0.0
    assert await device.shaking_speed_rpm() == 800.0  # and left the shaker alone
    before = clock.t
    await device.stop_shaking()
    assert clock.t - before == pytest.approx(0.8, abs=0.01)  # waited for its own platform
    assert await device.shaking_speed_rpm() == 0.0


async def test_shaker_and_stirrer_on_one_device_each_keep_their_own_motor() -> None:
    quiet = {"shaking_noise_rpm": 0.0, "stirring_noise_rpm": 0.0}
    first, first_clock = await _make(_ShakerStirrer, **quiet)
    await _check_both_motors(first, first_clock)
    second, second_clock = await _make(_StirrerShaker, **quiet)
    await _check_both_motors(second, second_clock)


async def test_noise_does_not_depend_on_whether_a_motor_happens_to_be_at_rest() -> None:
    # All mixins of a device draw from one generator: a reading that drew noise only while its
    # motor moved would shift every later reading of the device with the timing of the run.
    async def temperatures(moving: bool) -> list[float]:
        device, clock = await _make(_Everything)
        if moving:
            await device.start_shaking(500.0)
            await device.start_stirring(300.0)
        clock.advance(5)
        await device.shaking_speed_rpm()
        await device.stirring_speed_rpm()
        await device.rotor_speed_rpm()
        return [await device.temperature_c() for _ in range(3)]

    assert await temperatures(moving=True) == await temperatures(moving=False)


# -- generic twins --------------------------------------------------------------------------


class _FakeHotplate(Device, TemperatureControl, Stirring):
    """A real driver as a twin sees it: a hotplate stirrer that reaches 310 degC and cannot ramp."""

    driver = "fake.hotplate"
    limits = {
        "set_temperature": {"temperature_c": {"min": 0, "max": 310}},
        "start_stirring": {"speed_rpm": {"min": 50, "max": 1500}},
    }
    unsupported_params = {"set_temperature": ["ramp_rate_c_min"]}

    async def stop(self) -> None:
        return None

    async def temperature_c(self) -> float:
        return 0.0

    async def set_temperature(self, temperature_c: float, ramp_rate_c_min: float | None = None) -> None:
        return None

    async def stop_temperature_control(self) -> None:
        return None

    async def target_temperature_c(self) -> float | None:
        return None

    async def start_stirring(self, speed_rpm: float, duration_s: float | None = None) -> None:
        return None

    async def stop_stirring(self) -> None:
        return None

    async def stirring_speed_rpm(self) -> float:
        return 0.0


class _FakeSpinner(Device, Centrifugation, Shaking):
    """A real driver as a twin sees it: a fast centrifuge that also shakes, with no clamp and no buckets."""

    driver = "fake.spinner"
    limits = {"spin": {"speed_rpm": {"max": 100_000}, "rcf_xg": {"max": 800_000}}}

    async def stop(self) -> None:
        return None

    async def spin(
        self,
        duration_s: float,
        rcf_xg: float | None = None,
        speed_rpm: float | None = None,
        temperature_c: float | None = None,
        acceleration_pct: float | None = None,
        brake_pct: float | None = None,
    ) -> SpinResult:
        return SpinResult(elapsed_s=duration_s)

    async def stop_spin(self) -> None:
        return None

    async def rotor_speed_rpm(self) -> float:
        return 0.0

    async def rotor_at_rest(self) -> bool:
        return True

    async def start_shaking(self, speed_rpm: float, duration_s: float | None = None) -> None:
        return None

    async def stop_shaking(self) -> None:
        return None

    async def shaking_speed_rpm(self) -> float:
        return 0.0


_registries: list[Registry] = []


def _registry() -> Registry:
    """A registry that knows this group's simulators and nothing else; one for the whole module."""
    if not _registries:
        registry = Registry(load_entry_points=False)
        for name in registry.names("simulators"):
            registry.unregister("simulators", name)
        for capability_id, mixin in _SIMULATORS.items():
            registry.register("simulators", capability_id, mixin)
        _registries.append(registry)
    return _registries[0]


def test_the_simulators_are_registered_for_generic_twins() -> None:
    for capability_id, mixin in _SIMULATORS.items():
        assert default_registry.get("simulators", capability_id) is mixin


async def test_generic_twin_of_a_hotplate_stirrer_conforms_and_accepts_what_the_driver_accepts() -> None:
    twin_cls, missing = build_twin(_FakeHotplate, registry=_registry())
    assert missing == []
    report = await check_driver(
        twin_cls, exercise={"set_temperature": {"temperature_c": 60}, "start_stirring": _STIR}
    )
    assert report.ok, report.summary()
    assert report.warnings == [], report.summary()
    assert report.not_exercised == [], report.summary()

    twin = twin_cls("twin", options={"seed": 1})
    assert sorted(twin.commands) == sorted(class_interface(_FakeHotplate).commands)
    await twin.connect()
    for wanted in (150, 250, 310):  # all within the driver's limits: a twin without options must not object
        params = twin.resolve("set_temperature", {"temperature_c": wanted})
        await twin.precheck("set_temperature", params)
        await twin.run_resolved("set_temperature", params)
        assert await twin.read("target_temperature_c") == wanted
    with pytest.raises(InvalidParametersError):  # the driver's own limit still holds
        twin.resolve("set_temperature", {"temperature_c": 311})


async def test_generic_twin_of_a_fast_centrifuge_conforms_and_accepts_what_the_driver_accepts() -> None:
    twin_cls, missing = build_twin(_FakeSpinner, registry=_registry())
    assert missing == []
    report = await check_driver(twin_cls, exercise={"start_shaking": _SHAKE, "spin": _SPIN})
    assert report.ok, report.summary()
    assert report.warnings == [], report.summary()
    assert report.not_exercised == [], report.summary()

    twin = twin_cls("twin", options={"seed": 1})
    assert "present_bucket" not in twin.commands and "unlock_plate" not in twin.commands
    await twin.connect()
    for wanted in ({"speed_rpm": 20_000}, {"rcf_xg": 250_000}, {"speed_rpm": 100_000}):
        await twin.precheck("spin", twin.resolve("spin", {"duration_s": 60, **wanted}))
    # No clamp commands: the simulated clamp must not be in the way of shaking.
    await twin.precheck("start_shaking", twin.resolve("start_shaking", {"speed_rpm": 500}))


# -- temperature -------------------------------------------------------------------


async def test_heating_curve_ramps_then_settles_and_not_before() -> None:
    heater, clock = await _make(_Heater, temperature_noise_c=0.0)
    assert await heater.temperature_c() == 22.0
    await heater.set_temperature(60.0)  # returns at once: time has not moved
    assert clock.t == 0.0
    assert await heater.target_temperature_c() == 60.0
    clock.advance(10)
    assert await heater.temperature_c() == pytest.approx(27.0)  # full speed, 30 degC/min
    clock.advance(36)  # the knee: 15 degC (rate * tau) short of the setpoint
    assert await heater.temperature_c() == pytest.approx(45.0)
    clock.advance(30)  # then first order
    assert await heater.temperature_c() == pytest.approx(60 - 15 / math.e, abs=0.01)
    clock.advance(300)
    assert await heater.temperature_c() == pytest.approx(60.0, abs=0.01)


async def test_requested_ramp_is_slower_and_readings_do_not_depend_on_read_frequency() -> None:
    often, clock_a = await _make(_Heater, temperature_noise_c=0.0)
    rarely, clock_b = await _make(_Heater, temperature_noise_c=0.0)
    for heater in (often, rarely):
        await heater.set_temperature(80.0, ramp_rate_c_min=6.0)
    for _ in range(60):
        clock_a.advance(1)
        await often.temperature_c()
    clock_b.advance(60)
    assert await often.temperature_c() == pytest.approx(await rarely.temperature_c())
    assert await rarely.temperature_c() == pytest.approx(28.0)  # 6 degC/min for a minute


async def test_a_requested_ramp_faster_than_the_block_can_go_is_capped() -> None:
    heater, clock = await _make(_Heater, temperature_noise_c=0.0)
    await heater.set_temperature(80.0, ramp_rate_c_min=600.0)
    clock.advance(10)
    assert await heater.temperature_c() == pytest.approx(27.0)  # 30 degC/min, the block's own maximum


async def test_a_heater_without_cooling_loses_heat_only_as_fast_as_the_room_takes_it() -> None:
    options = {"temperature_noise_c": 0.0, "temperature_active_cooling": False, "cooling_tau_s": 900.0}
    plate, clock = await _make(_Heater, **options)
    watched, watched_clock = await _make(_Heater, **options)  # the same story, read every nine seconds

    async def then(setpoint: float, seconds: int, expected: float) -> None:
        for heater in (plate, watched):
            await heater.set_temperature(setpoint)
        clock.advance(seconds)
        for _ in range(seconds // 9):
            watched_clock.advance(9)
            await watched.temperature_c()
        assert await plate.temperature_c() == pytest.approx(expected, abs=0.01)
        assert watched.sim_temperature_c == pytest.approx(plate.sim_temperature_c, abs=1e-9)

    await then(300.0, 3600, 300.0)  # heating is as it is with cooling
    # Lower: the heater goes off and the plate cools into the room - not at 30 degC/min ...
    await then(100.0, 900, 22 + 278 / math.e)
    await then(100.0, 900, 100.0)  # ... and is held when it gets down to the setpoint
    await then(100.0, 3600, 100.0)
    await then(10.0, 900, 22 + 78 / math.e)  # below the room: never reached, the plate follows the room
    await then(10.0, 19_800, 22.0)
    assert await plate.target_temperature_c() == 10.0
    await then(60.0, 9, 22 + 0.5 * 9)  # and up again at the heater's own rate

    cold, cold_clock = await _make(_Heater, **options)
    cold.sim_temperature_c = 5.0  # something from the fridge was put on it
    await cold.set_temperature(10.0)
    cold_clock.advance(20_000)
    assert await cold.temperature_c() == pytest.approx(
        22.0, abs=0.01
    )  # warmed by the room, past the setpoint


async def test_stop_drifts_to_ambient_and_is_idempotent() -> None:
    heater, clock = await _make(_Heater, temperature_noise_c=0.0)
    await heater.set_temperature(90.0)
    clock.advance(600)
    await heater.stop_temperature_control()
    await heater.stop_temperature_control()
    await heater.stop()
    assert await heater.target_temperature_c() is None
    clock.advance(600)  # one cooling time constant
    assert await heater.temperature_c() == pytest.approx(22 + 68 / math.e, abs=0.05)


async def test_a_change_of_setpoint_starts_from_where_the_block_is_by_then() -> None:
    heater, clock = await _make(_Heater, temperature_noise_c=0.0)
    await heater.set_temperature(60.0)
    clock.advance(600)  # long there by now, and nobody has read it
    await heater.set_temperature(30.0)
    assert await heater.temperature_c() == pytest.approx(60.0, abs=0.01)  # the old setpoint applied until now
    clock.advance(10)
    assert await heater.temperature_c() == pytest.approx(55.0, abs=0.01)  # cooling at 30 degC/min
    await heater.set_temperature(90.0)
    clock.advance(600)
    await heater.stop_temperature_control()  # likewise when it is switched off unread
    assert await heater.temperature_c() == pytest.approx(90.0, abs=0.01)


async def test_hold_on_stop_keeps_the_setpoint() -> None:
    freezer, _ = await _make(_Heater, temperature_hold_on_stop=True)
    await freezer.set_temperature(-5.0)
    await freezer.stop()
    assert await freezer.target_temperature_c() == -5.0
    await freezer.stop_temperature_control()  # the stop command still switches it off
    assert await freezer.target_temperature_c() is None


async def test_unreachable_setpoint_is_refused() -> None:
    heater, _ = await _make(_Heater, max_temperature_c=120.0)
    with pytest.raises(InvalidParametersError) as info:
        await heater.invoke("set_temperature", {"temperature_c": 200})
    assert "120" in (info.value.hint or "")
    assert await heater.target_temperature_c() is None


async def test_setpoint_range_comes_from_the_options_only_and_is_checked_before_approval() -> None:
    plain, _ = await _make(_Heater)
    for wanted in (-80.0, 310.0):  # a freezer's and a hotplate's: the mixin itself has no opinion
        await plain.precheck("set_temperature", {"temperature_c": wanted})
        await plain.set_temperature(wanted)
        assert await plain.target_temperature_c() == wanted

    limited, _ = await _make(_Heater, min_temperature_c=4.0, max_temperature_c=120.0)
    with pytest.raises(InvalidParametersError, match="between 4 and 120 degC"):
        await limited.precheck("set_temperature", {"temperature_c": 200})
    with pytest.raises(InvalidParametersError, match="between 4 and 120 degC"):
        await limited.precheck("set_temperature", {"temperature_c": 0})
    await limited.precheck("set_temperature", {"temperature_c": 120})
    await limited.precheck("stop_temperature_control", {})
    assert await limited.target_temperature_c() is None  # asking changed nothing

    cold_only, _ = await _make(_Heater, max_temperature_c=8.0)
    with pytest.raises(InvalidParametersError, match="of at most 8 degC"):
        await cold_only.set_temperature(20.0)


async def test_thermometer_relaxes_injected_temperature_to_ambient() -> None:
    probe, clock = await _make(_Thermometer, temperature_noise_c=0.0, cooling_tau_s=100.0)
    probe.sim_temperature_c, probe.sim_temperature_at = 72.0, clock.now()
    clock.advance(100)
    assert await probe.temperature_c() == pytest.approx(22 + 50 / math.e, abs=0.01)


async def test_temperature_readings_are_deterministic_and_noisy() -> None:
    a, _ = await _make(_Thermometer)
    b, _ = await _make(_Thermometer)
    readings_a = [await a.temperature_c() for _ in range(5)]
    readings_b = [await b.temperature_c() for _ in range(5)]
    assert readings_a == readings_b
    assert len(set(readings_a)) > 1
    assert all(abs(r - 22.0) < 0.3 for r in readings_a)


# -- shaking ------------------------------------------------------------------------


async def test_open_ended_shake_ramps_up_and_stop_waits_for_rest() -> None:
    shaker, clock = await _make(_Shaker, shaking_noise_rpm=0.0)
    await shaker.start_shaking(800.0)
    assert clock.t == 0.0  # returned as soon as the motor started
    assert await shaker.shaking_speed_rpm() == 0.0
    clock.advance(0.4)
    assert await shaker.shaking_speed_rpm() == pytest.approx(400.0)
    clock.advance(5)
    assert await shaker.shaking_speed_rpm() == pytest.approx(800.0)
    await shaker.stop_shaking()
    assert clock.t == pytest.approx(5.4 + 0.8, abs=0.01)  # decelerated before returning
    assert await shaker.shaking_speed_rpm() == 0.0
    await shaker.stop_shaking()
    await shaker.stop()
    await shaker.stop()
    assert await shaker.shaking_speed_rpm() == 0.0


async def test_timed_shake_lasts_its_duration_and_ends_at_rest() -> None:
    shaker, clock = await _make(_Shaker)
    await shaker.invoke("start_shaking", {"speed_rpm": 1000, "duration_s": 60})
    assert 60 <= clock.t <= 62  # 60 s of shaking and one second of braking
    assert await shaker.shaking_speed_rpm() == 0.0
    await shaker.unlock_plate()  # possible straight away


async def test_clamp_interlocks() -> None:
    shaker, clock = await _make(_Shaker)
    assert await shaker.plate_locked() is True
    await shaker.unlock_plate()
    with pytest.raises(InterlockError, match="clamp is open"):
        await shaker.start_shaking(500.0)
    await shaker.lock_plate()
    await shaker.lock_plate()  # idempotent
    await shaker.start_shaking(500.0)
    with pytest.raises(InterlockError):  # commanded, though the platform has not moved yet
        await shaker.unlock_plate()
    clock.advance(1)
    with pytest.raises(InterlockError) as info:
        await shaker.unlock_plate()
    assert "stop_shaking" in (info.value.hint or "")
    await shaker.stop()  # commands the stop but does not wait for it
    with pytest.raises(InterlockError):
        await shaker.unlock_plate()  # still decelerating
    clock.advance(1)
    await shaker.unlock_plate()
    assert await shaker.plate_locked() is False


async def test_clamp_interlocks_are_raised_when_the_request_is_made() -> None:
    # The lab asks precheck before anyone is asked to approve, and again before the command runs.
    shaker, clock = await _make(_Shaker)
    await shaker.precheck("start_shaking", {"speed_rpm": 500})
    await shaker.precheck("unlock_plate", {})
    await shaker.unlock_plate()
    with pytest.raises(InterlockError, match="clamp is open"):
        await shaker.precheck("start_shaking", {"speed_rpm": 500})
    await shaker.lock_plate()
    await shaker.start_shaking(500.0)
    with pytest.raises(InterlockError, match="clamp stays closed"):  # commanded, not moving yet
        await shaker.precheck("unlock_plate", {})
    clock.advance(1)
    seen = (shaker.sim_shaking_at, shaker.sim_shaking_rpm, shaker.sim_shaking_run)
    with pytest.raises(InterlockError, match="still moving"):
        await shaker.precheck("unlock_plate", {})
    assert (shaker.sim_shaking_at, shaker.sim_shaking_rpm, shaker.sim_shaking_run) == seen  # only asked
    await shaker.precheck("stop_shaking", {})
    await shaker.stop()
    with pytest.raises(InterlockError, match="still moving"):  # running down
        await shaker.precheck("unlock_plate", {})
    clock.advance(1)
    await shaker.precheck("unlock_plate", {})


async def test_cancelling_a_timed_shake_stops_the_shaker() -> None:
    clock = _SteppedClock()
    shaker = await _on(_Shaker, clock, shaking_noise_rpm=0.0)
    task = await _start(shaker.start_shaking(700.0, duration_s=3600))
    await clock.run(200)
    assert await shaker.shaking_speed_rpm() == 700.0
    await _cancel(task)  # without the clock moving: a cancellation is not held up by the run-down
    assert shaker.sim_shaking_setpoint_rpm == 0.0
    assert shaker.sim_shaking_until is None
    await clock.run(0.35)
    assert await shaker.shaking_speed_rpm() == pytest.approx(350.0)  # the stop was commanded at 200 s
    await clock.run(0.36)
    assert await shaker.shaking_speed_rpm() == 0.0
    await shaker.unlock_plate()


async def test_stop_command_ends_a_running_timed_shake_as_stopped() -> None:
    clock = _SteppedClock()
    shaker = await _on(_Shaker, clock, shaking_noise_rpm=0.0)
    task = await _start(shaker.start_shaking(700.0, duration_s=86_400))
    await clock.run(100.2)
    stop = await _start(shaker.stop_shaking())
    assert not stop.done()  # waits for the platform
    await clock.run(0.71)
    _outcome(stop)
    assert await shaker.shaking_speed_rpm() == 0.0
    assert not task.done()
    await clock.run(0.2)  # the shake of a whole day notices within a second
    with pytest.raises(CommandStoppedError, match=r"shaking was stopped after 10\d s of 86400 s") as caught:
        _outcome(task)
    assert caught.value.code == "stopped"
    assert caught.value.hint is not None and "start_shaking" in caught.value.hint


async def test_a_new_start_takes_over_and_the_old_timed_command_leaves_it_alone() -> None:
    clock = _SteppedClock()
    shaker = await _on(_Shaker, clock, shaking_noise_rpm=0.0)
    old = await _start(shaker.start_shaking(700.0, duration_s=3600))
    await clock.run(100.5)
    await shaker.start_shaking(300.0)  # open-ended: takes the shaker over
    await clock.run(1)
    with pytest.raises(CommandStoppedError, match="shaking was stopped after") as caught:
        _outcome(old)  # the old command says that it did not get its hour ...
    assert caught.value.code == "stopped"
    assert shaker.sim_shaking_setpoint_rpm == 300.0  # ... and does not stop the run that replaced it
    assert shaker.sim_shaking_until is None
    assert await shaker.shaking_speed_rpm() == 300.0
    # Likewise when the old command is cancelled before it has noticed.
    old = await _start(shaker.start_shaking(700.0, duration_s=3600))
    await clock.run(10.5)
    await shaker.start_shaking(200.0)
    await _cancel(old)
    assert shaker.sim_shaking_setpoint_rpm == 200.0
    await clock.run(1)
    assert await shaker.shaking_speed_rpm() == 200.0

    stirrer = await _on(_Stirrer, clock, stirring_noise_rpm=0.0)
    old = await _start(stirrer.start_stirring(700.0, duration_s=3600))
    await clock.run(100.5)
    await stirrer.start_stirring(300.0)
    await clock.run(1)
    with pytest.raises(CommandStoppedError, match="stirring was stopped after") as caught:
        _outcome(old)
    assert caught.value.code == "stopped"
    assert stirrer.sim_stirring_setpoint_rpm == 300.0
    assert stirrer.sim_stirring_until is None
    assert await stirrer.stirring_speed_rpm() == 300.0
    old = await _start(stirrer.start_stirring(700.0, duration_s=3600))
    await clock.run(10.5)
    await stirrer.start_stirring(200.0)
    await _cancel(old)
    assert stirrer.sim_stirring_setpoint_rpm == 200.0
    await clock.run(1)
    assert await stirrer.stirring_speed_rpm() == 200.0


async def test_a_timed_shake_stops_on_the_simulated_clock_however_late_its_timer_fires() -> None:
    clock = _SteppedClock()
    shaker = await _on(_Shaker, clock, shaking_noise_rpm=0.0)
    task = await _start(shaker.start_shaking(600.0, duration_s=60))
    await clock.run(59.5)
    assert await shaker.shaking_speed_rpm() == 600.0
    clock.t = 60.3  # nobody wakes the command
    assert await shaker.shaking_speed_rpm() == pytest.approx(300.0)  # the drive stopped by itself at 60 s
    with pytest.raises(InterlockError):
        await shaker.precheck("unlock_plate", {})
    clock.t = 75.0
    await shaker.precheck("unlock_plate", {})  # at rest, although the command has not returned yet
    assert await shaker.shaking_speed_rpm() == 0.0
    run = shaker.sim_shaking_run
    await shaker.stop()  # finds nothing to stop ...
    assert shaker.sim_shaking_run == run
    await clock.run(1)
    _outcome(task)  # ... so the shake, which ran its full time, ends normally


async def test_late_timers_do_not_add_up_in_timed_commands() -> None:
    # With time_scale 100000 a timer that is 0.3 ms late is 30 simulated seconds late.  A command
    # that counts its sleeps instead of looking at the clock stretches a ten-minute shake to hours.
    late = 30.0
    shaker = await _on(_Shaker, clock := _LateClock(late))
    await shaker.start_shaking(500.0, duration_s=600)
    assert 600 <= clock.t <= 600 + 2 * (late + 1)
    assert await shaker.shaking_speed_rpm() == 0.0

    stirrer = await _on(_Stirrer, clock := _LateClock(late))
    await stirrer.start_stirring(500.0, duration_s=600)
    assert 600 <= clock.t <= 600 + 2 * (late + 1)

    centrifuge = await _on(_Centrifuge, clock := _LateClock(late))
    result = await centrifuge.spin(duration_s=600, speed_rpm=3000)  # 3 s up, 600 s, 3 s down
    assert result["elapsed_s"] == 600
    assert 606 <= clock.t <= 606 + 2 * (late + 1)
    assert await centrifuge.rotor_at_rest()

    cycler = await _on(_Cycler, clock := _LateClock(late))
    done = await cycler.run_profile(_PCR)
    assert done["elapsed_s"] == pytest.approx(3470.0)
    assert 3470 <= clock.t <= 3470 + late + 1


def _sim_vars(device: SimDevice) -> dict[str, Any]:
    return {k: v for k, v in vars(device).items() if k.startswith("sim_")}


async def test_whether_a_motor_moves_can_be_asked_without_noise_or_side_effects() -> None:
    # What a neighbour's precheck asks: no measurement noise drawn, no model moved on.
    clock = _SteppedClock()
    device = await _on(_ShakerStirrer, clock)
    centrifuge = await _on(_Centrifuge, clock)
    cycler = await _on(_Cycler, clock)

    async def ask() -> tuple[bool, bool, bool, int | None]:
        before = [(_sim_vars(d), d.rng.getstate()) for d in (device, centrifuge, cycler)]
        answer = (
            device.sim_shaking_moving(),
            device.sim_stirring_turning(),
            await centrifuge.rotor_at_rest(),
            await cycler.profile_stage_index(),
        )
        assert [(_sim_vars(d), d.rng.getstate()) for d in (device, centrifuge, cycler)] == before
        return answer

    assert await ask() == (False, False, True, None)
    shaking = await _start(device.start_shaking(500.0, duration_s=10))
    await device.start_stirring(300.0)
    spin = await _start(centrifuge.spin(duration_s=10, speed_rpm=1000))
    profile = await _start(cycler.run_profile(_PCR))
    await clock.run(5)
    assert await ask() == (True, True, False, 1)
    clock.t = 10.2  # the timed shake has ended by itself; the platform still runs down
    assert await ask() == (True, True, False, 1)
    stopping = await _start(device.stop_stirring())
    await clock.run(25)
    _outcome(stopping)
    _outcome(shaking)
    _outcome(spin)
    assert (await ask())[:3] == (False, False, True)
    await _cancel(profile)


# -- stirring -----------------------------------------------------------------------


def _bar_coupled(stirrer: SimStirring) -> bool:
    """Read through a function, so that the type checker does not pin the value between asserts."""
    return stirrer.sim_stir_bar_coupled


async def test_stir_bar_decouples_above_its_limit_while_the_speed_reads_the_same() -> None:
    stirrer, clock = await _make(_Stirrer, stirring_noise_rpm=0.0)
    await stirrer.start_stirring(1000.0)
    clock.advance(5)
    assert await stirrer.stirring_speed_rpm() == 1000.0
    assert _bar_coupled(stirrer)
    await stirrer.start_stirring(1800.0)  # a new speed while running is accepted
    clock.advance(5)
    assert await stirrer.stirring_speed_rpm() == 1800.0
    assert not _bar_coupled(stirrer)
    await stirrer.start_stirring(800.0)
    clock.advance(5)
    assert not _bar_coupled(stirrer)  # stays off the magnet until the stirrer stops
    await stirrer.stop_stirring()
    assert await stirrer.stirring_speed_rpm() == 0.0
    assert _bar_coupled(stirrer)


async def test_a_timed_stir_that_was_too_fast_shows_in_the_stir_bar_only_while_it_ran() -> None:
    clock = _SteppedClock()
    stirrer = await _on(_Stirrer, clock, stirring_noise_rpm=0.0)
    task = await _start(stirrer.start_stirring(2000.0, duration_s=30))
    await clock.run(10)
    assert await stirrer.stirring_speed_rpm() == 2000.0
    assert not _bar_coupled(stirrer)
    clock.t = 32.0  # the stir ended by itself at 30 s; its command has not woken up yet
    assert await stirrer.stirring_speed_rpm() == pytest.approx(1000.0)
    assert not _bar_coupled(stirrer)
    await clock.run(3)
    _outcome(task)
    assert await stirrer.stirring_speed_rpm() == 0.0
    assert _bar_coupled(stirrer)  # at rest the bar is back on the magnet


async def test_timed_stir_and_cancellation() -> None:
    stirrer, manual = await _make(_Stirrer)
    await stirrer.start_stirring(400.0, duration_s=120)
    assert 120 <= manual.t <= 122
    assert await stirrer.stirring_speed_rpm() == 0.0

    clock = _SteppedClock()
    stirrer = await _on(_Stirrer, clock, stirring_noise_rpm=0.0)
    task = await _start(stirrer.start_stirring(10_000.0, duration_s=3600))
    await clock.run(100)
    assert await stirrer.stirring_speed_rpm() == 10_000.0
    await _cancel(task)  # at once, although the magnet takes 20 s to stop
    assert stirrer.sim_stirring_setpoint_rpm == 0.0
    await clock.run(10)
    assert await stirrer.stirring_speed_rpm() == pytest.approx(5000.0)
    await clock.run(10)
    assert await stirrer.stirring_speed_rpm() == 0.0
    await stirrer.stop_stirring()
    await stirrer.stop()


async def test_stop_command_ends_a_running_timed_stir_as_stopped() -> None:
    clock = _SteppedClock()
    stirrer = await _on(_Stirrer, clock)
    task = await _start(stirrer.start_stirring(500.0, duration_s=3600))
    await clock.run(50)
    await stirrer.stop()  # the lab's stop: commands the stop, does not wait
    await clock.run(1)
    with pytest.raises(CommandStoppedError, match=r"stirring was stopped after 5\d s of 3600 s") as caught:
        _outcome(task)
    assert caught.value.code == "stopped"


async def test_stopping_the_stirrer_leaves_heating_alone() -> None:
    plate, _ = await _make(_HotplateStirrer)
    await plate.set_temperature(80.0)
    await plate.start_stirring(300.0)
    await plate.stop_stirring()
    assert await plate.target_temperature_c() == 80.0
    await plate.start_stirring(300.0)
    await plate.stop()  # the device's stop: stirrer and heating
    assert await plate.target_temperature_c() is None
    assert plate.sim_stirring_setpoint_rpm == 0.0


# -- centrifugation --------------------------------------------------------------------


async def test_spin_runs_up_holds_and_brakes_to_rest() -> None:
    centrifuge, clock = await _make(_Centrifuge)
    result = await centrifuge.invoke("spin", {"duration_s": 300, "rcf_xg": 1000, "brake_pct": 50})
    radius = 8.0
    rpm = math.sqrt(1000 / (1.118e-5 * radius))
    assert result["elapsed_s"] == pytest.approx(300)
    assert result["reached_rcf_xg"] == pytest.approx(1000, abs=0.5)
    assert result["reached_speed_rpm"] == pytest.approx(rpm, abs=0.5)
    runup, braking = rpm / 1000, rpm / (50 + 950 * 0.5)
    assert clock.t == pytest.approx(runup + 300 + braking, abs=0.1)
    assert await centrifuge.rotor_at_rest()
    assert await centrifuge.rotor_speed_rpm() == 0.0
    assert await centrifuge.rotor_rcf_xg() == 0.0


async def test_rotor_speed_follows_run_up_while_spinning() -> None:
    clock = _SteppedClock()
    centrifuge = await _on(
        _Centrifuge, clock, max_accel_rpm_s=200.0, max_brake_rpm_s=200.0, rotor_noise_rpm=0.0
    )
    task = await _start(centrifuge.spin(duration_s=600, speed_rpm=12000))
    assert await centrifuge.rotor_speed_rpm() == 0.0
    assert not await centrifuge.rotor_at_rest()  # driven, though it has not moved yet
    await clock.run(10)  # 10 s into the 60 s run-up
    assert await centrifuge.rotor_speed_rpm() == 2000
    assert await centrifuge.rotor_rcf_xg() == pytest.approx(1.118e-5 * 8 * 2000**2, abs=0.1)
    assert not await centrifuge.rotor_at_rest()
    await _cancel(task)  # brakes, but cancelling does not wait for rest
    assert centrifuge.sim_rotor_setpoint_rpm == 0.0
    assert not await centrifuge.rotor_at_rest()
    with pytest.raises(InterlockError, match="still turning"):
        await centrifuge.spin(duration_s=10, speed_rpm=1000)
    await clock.run(5)
    assert await centrifuge.rotor_speed_rpm() == 1000
    await clock.run(5)
    assert await centrifuge.rotor_at_rest()
    assert await centrifuge.rotor_speed_rpm() == 0.0


async def test_stop_spin_brakes_and_ends_the_run_as_stopped() -> None:
    clock = _SteppedClock()
    centrifuge = await _on(_Centrifuge, clock, rotor_noise_rpm=0.0)
    task = await _start(centrifuge.spin(duration_s=86_400, speed_rpm=5000))
    await clock.run(100.5)
    await centrifuge.stop_spin()
    await centrifuge.stop_spin()  # idempotent
    assert not task.done()
    await clock.run(1)  # the run of a whole day notices within a second
    with pytest.raises(
        CommandStoppedError, match=r"stopped while at speed, after 9\d s of 86400 s"
    ) as caught:
        _outcome(task)
    assert caught.value.code == "stopped"
    assert await centrifuge.rotor_speed_rpm() == 4000  # braking since 100.5 s
    await centrifuge.stop()
    await clock.run(4)
    assert await centrifuge.rotor_at_rest()


async def test_a_run_brakes_on_the_simulated_clock_however_late_its_timer_fires() -> None:
    clock = _SteppedClock()
    centrifuge = await _on(_Centrifuge, clock, rotor_noise_rpm=0.0)
    task = await _start(centrifuge.spin(duration_s=60, speed_rpm=3000))  # 3 s up at 1000 rpm/s
    await clock.run(62)
    assert await centrifuge.rotor_speed_rpm() == 3000
    clock.t = 64.5  # nobody wakes the command
    assert await centrifuge.rotor_speed_rpm() == pytest.approx(1500)  # braking by itself since 63 s
    assert not await centrifuge.rotor_at_rest()
    clock.t = 70.0
    assert await centrifuge.rotor_at_rest()
    run = centrifuge.sim_rotor_run
    await centrifuge.stop_spin()  # finds nothing to stop ...
    assert centrifuge.sim_rotor_run == run
    await clock.run(1)
    assert _outcome(task)["elapsed_s"] == 60  # ... so the run, which had its full time, ends normally


async def test_brake_setting_and_coasting() -> None:
    centrifuge, clock = await _make(_Centrifuge)
    await centrifuge.spin(duration_s=10, speed_rpm=2000, acceleration_pct=50, brake_pct=0)
    # 4 s up at half of 1000 rpm/s, 10 s at speed, then coasting down at 50 rpm/s
    assert clock.t == pytest.approx(4 + 10 + 2000 / 50, abs=0.1)
    assert centrifuge.sim_rotor_brake_rpm_s == 50.0
    # The next run sets its own rates, and they must not be applied to the time before it.
    clock.advance(100)
    await centrifuge.spin(duration_s=10, speed_rpm=2000)
    assert clock.t == pytest.approx(54 + 100 + 2 + 10 + 2, abs=0.1)


async def test_a_new_run_after_a_stop_starts_from_rest_whatever_its_brake_setting() -> None:
    clock = _SteppedClock()
    centrifuge = await _on(_Centrifuge, clock, rotor_noise_rpm=0.0)
    task = await _start(centrifuge.spin(duration_s=600, speed_rpm=3000))
    await clock.run(50)
    await centrifuge.stop_spin()  # brakes at 1000 rpm/s: at rest 3 s later, and nobody reads the speed
    await clock.run(10)
    with pytest.raises(CommandStoppedError, match="stopped") as caught:
        _outcome(task)
    assert caught.value.code == "stopped"
    # The next run coasts down.  Its rates count from its start: the rotor has been at rest for
    # seven seconds, and is not still on its way down at this run's 50 rpm/s.
    task = await _start(centrifuge.spin(duration_s=10, speed_rpm=1000, brake_pct=0))
    assert centrifuge.sim_rotor_rpm == 0.0
    await clock.run(0.5)
    assert await centrifuge.rotor_speed_rpm() == 500
    await _cancel(task)
    await clock.run(9.9)  # coasting down from 500 rpm at 50 rpm/s takes 10 s
    assert await centrifuge.rotor_speed_rpm() == pytest.approx(5, abs=1)
    assert not await centrifuge.rotor_at_rest()
    await clock.run(0.2)
    assert await centrifuge.rotor_at_rest()


async def test_refusals() -> None:
    centrifuge, _ = await _make(_Centrifuge, max_speed_rpm=10000.0, bucket_count=4)
    with pytest.raises(InvalidParametersError, match="10000 rpm"):
        await centrifuge.spin(duration_s=10, speed_rpm=12000)
    with pytest.raises(InvalidParametersError):
        await centrifuge.spin(duration_s=10, rcf_xg=50_000)
    with pytest.raises(InvalidParametersError, match="no bucket 5"):
        await centrifuge.present_bucket(5)
    with pytest.raises(InvalidParametersError):  # the capability's own rule: force or speed, not both
        await centrifuge.invoke("spin", {"duration_s": 10, "rcf_xg": 100, "speed_rpm": 1000})
    # Called directly, without the lab's validation: neither, or both, is not a run either.
    with pytest.raises(InvalidParametersError, match="not by both or neither"):
        await centrifuge.spin(duration_s=10)
    with pytest.raises(InvalidParametersError, match="not by both or neither"):
        await centrifuge.spin(duration_s=10, rcf_xg=100, speed_rpm=1000)
    with pytest.raises(InvalidParametersError, match="not by both or neither"):
        await centrifuge.precheck("spin", {"duration_s": 10, "rcf_xg": None, "speed_rpm": None})
    assert await centrifuge.rotor_at_rest()
    assert centrifuge.sim_rotor_run == 0  # nothing was started
    await centrifuge.present_bucket(3)
    assert _state(centrifuge, "sim_bucket_at_loading") == 3
    assert await centrifuge.bucket_count() == 4


async def test_spin_refusals_are_raised_when_the_request_is_made() -> None:
    clock = _SteppedClock()
    centrifuge = await _on(_Centrifuge, clock, max_speed_rpm=10000.0, bucket_count=4)
    await centrifuge.precheck("spin", {"duration_s": 10, "speed_rpm": 10000, "rcf_xg": None})
    await centrifuge.precheck("present_bucket", {"bucket_index": 4})
    with pytest.raises(InvalidParametersError, match="10000 rpm"):
        await centrifuge.precheck("spin", {"duration_s": 10, "speed_rpm": 12000})
    with pytest.raises(InvalidParametersError, match="10000 rpm"):
        await centrifuge.precheck("spin", {"duration_s": 10, "rcf_xg": 50_000})
    with pytest.raises(InvalidParametersError, match="no bucket 5"):
        await centrifuge.precheck("present_bucket", {"bucket_index": 5})
    assert await centrifuge.rotor_at_rest()

    task = await _start(centrifuge.spin(duration_s=600, speed_rpm=5000))
    await clock.run(30)
    seen = (centrifuge.sim_rotor_at, centrifuge.sim_rotor_rpm, centrifuge.sim_rotor_run)
    # A run in progress is not braking: the refusal says so, and what is left of it (D5).
    with pytest.raises(DeviceBusyError, match="still turning .*a command is driving it") as busy:
        await centrifuge.precheck("spin", {"duration_s": 10, "speed_rpm": 1000})
    assert "brakes by itself in about" in busy.value.message
    assert busy.value.hint and "stop_spin" in busy.value.hint
    with pytest.raises(DeviceBusyError, match="still turning"):
        await centrifuge.precheck("present_bucket", {"bucket_index": 1})
    assert (centrifuge.sim_rotor_at, centrifuge.sim_rotor_rpm, centrifuge.sim_rotor_run) == seen
    await centrifuge.precheck("stop_spin", {})
    await _cancel(task)
    with pytest.raises(InterlockError, match="still turning .*and braking") as braking:  # braking
        await centrifuge.precheck("spin", {"duration_s": 10, "speed_rpm": 1000})
    assert (
        braking.value.hint and "rotor_at_rest" in braking.value.hint and "stop_spin" not in braking.value.hint
    )
    await clock.run(5)
    await centrifuge.precheck("spin", {"duration_s": 10, "speed_rpm": 1000})


async def test_presenting_a_bucket_turns_the_rotor() -> None:
    clock = _SteppedClock()
    centrifuge = await _on(_Centrifuge, clock)
    task = await _start(centrifuge.present_bucket(3))
    assert not await centrifuge.rotor_at_rest()  # driven, though it has not moved yet
    await clock.run(1)
    assert _state(centrifuge, "sim_bucket_at_loading") is None  # on its way
    assert not await centrifuge.rotor_at_rest()
    with pytest.raises(DeviceBusyError, match="still turning"):  # turning to the bucket
        await centrifuge.precheck("spin", {"duration_s": 10, "speed_rpm": 1000})
    await clock.run(1.5)
    _outcome(task)
    assert _state(centrifuge, "sim_bucket_at_loading") == 3
    assert await centrifuge.rotor_at_rest()

    task = await _start(centrifuge.present_bucket(1))
    assert _state(centrifuge, "sim_bucket_at_loading") is None  # bucket 3 has left the loading position
    await clock.run(0.5)
    await centrifuge.stop()
    await clock.run(1)
    with pytest.raises(CommandStoppedError, match="before bucket 1 reached") as caught:
        _outcome(task)
    assert caught.value.code == "stopped"
    assert _state(centrifuge, "sim_bucket_at_loading") is None

    task = await _start(centrifuge.present_bucket(2))
    await clock.run(0.5)
    await _cancel(task)
    assert centrifuge.sim_rotor_setpoint_rpm == 0.0
    assert _state(centrifuge, "sim_bucket_at_loading") is None
    await clock.run(1)
    assert await centrifuge.rotor_at_rest()


async def test_a_run_turns_the_rotor_away_from_the_loading_position() -> None:
    centrifuge, _ = await _make(_Centrifuge)
    await centrifuge.present_bucket(1)
    assert _state(centrifuge, "sim_bucket_at_loading") == 1
    await centrifuge.spin(duration_s=5, speed_rpm=1000, temperature_c=4)
    assert _state(centrifuge, "sim_bucket_at_loading") is None
    assert centrifuge.sim_rotor_chamber_target_c == 4


async def test_imbalance_is_detected_during_run_up() -> None:
    centrifuge, clock = await _make(_Centrifuge)
    centrifuge.sim_rotor_imbalance = True
    with pytest.raises(DeviceError) as info:
        await centrifuge.spin(duration_s=60, speed_rpm=8000)
    assert info.value.device_code == "IMBALANCE"
    assert centrifuge.sim_rotor_setpoint_rpm == 0.0
    assert clock.t == pytest.approx(2.0, abs=0.01)  # a quarter of the 8 s run-up
    assert not await centrifuge.rotor_at_rest()  # braking from 2000 rpm
    clock.advance(2)
    assert await centrifuge.rotor_at_rest()


# -- thermocycling -----------------------------------------------------------------------

_PCR: list[ProfileStage] = [
    {"steps": [{"temperature_c": 95, "hold_s": 120}], "repeat_count": 1},
    {
        "steps": [
            {"temperature_c": 95, "hold_s": 15},
            {"temperature_c": 60, "hold_s": 30, "ramp_rate_c_s": 2.0},
            {"temperature_c": 72, "hold_s": 30},
        ],
        "repeat_count": 30,
    },
    {"steps": [{"temperature_c": 72, "hold_s": 300}], "repeat_count": 1},
]


async def test_profile_runs_to_the_end_and_switches_heating_off() -> None:
    cycler, clock = await _make(_Cycler)
    result = await cycler.invoke("run_profile", {"stages": _PCR, "lid_temperature_c": 110})
    first_ramp = (95 - 22) / 4.0
    cycle = 15 + 35 / 2.0 + 30 + 12 / 4.0 + 30  # 95 hold, ramp down at 2 degC/s, 60 hold, 72 hold
    # Stage 2 starts at 95 already; each later cycle ramps 72 -> 95 first; stage 3 starts at 72.
    expected = first_ramp + 120 + 30 * cycle + 29 * 23 / 4.0 + 300
    assert result == {"elapsed_s": pytest.approx(expected), "completed_cycle_count": 32}
    assert clock.t == pytest.approx(expected)
    assert await cycler.profile_stage_index() is None
    assert await cycler.profile_cycle_index() is None
    assert await cycler.profile_remaining_s() is None
    assert _state(cycler, "sim_cycler_lid_target_c") is None
    assert cycler.sim_block_temperature_c() == pytest.approx(72.0)
    clock.advance(120)  # heating off: drifting towards ambient
    assert cycler.sim_block_temperature_c() == pytest.approx(22 + 50 / math.e)


async def test_profile_progress_follows_the_schedule() -> None:
    clock = _SteppedClock()
    cycler = await _on(_Cycler, clock)
    task = await _start(cycler.run_profile(_PCR, sample_volume_ul=50))
    assert _state(cycler, "sim_cycler_lid_target_c") == 105.0  # the default
    assert cycler.sim_cycler_sample_volume_ul == 50
    await clock.run(10)
    assert await cycler.profile_stage_index() == 1
    assert await cycler.profile_cycle_index() == 1
    assert cycler.sim_block_temperature_c() == pytest.approx(22 + 4.0 * 10)  # ramping at 4 degC/s
    # Stage 2 starts at 138.25 s; its first cycle takes 95.5 s, the others 101.25 s.
    await clock.run(240)
    assert await cycler.profile_stage_index() == 2
    assert await cycler.profile_cycle_index() == 2
    assert await cycler.profile_remaining_s() == pytest.approx(3470.0 - 250.0, abs=0.1)
    assert cycler.sim_block_temperature_c() == pytest.approx(95.0)  # 16.25 s into the cycle: holding 95
    await _cancel(task)
    assert await cycler.profile_stage_index() is None
    assert await cycler.profile_remaining_s() is None
    assert _state(cycler, "sim_cycler_lid_target_c") is None
    await clock.run(120)  # heating is off
    assert cycler.sim_block_temperature_c() == pytest.approx(22 + 73 / math.e)


def _expand(stages: list[ProfileStage], start_c: float) -> list[tuple[float, float, float, float, int, int]]:
    """Every ramp and every hold of a profile, one after the other, the slow and obvious way.

    Each entry is (begins, ends, from degC, to degC, stage, cycle).
    """
    t, temperature = 0.0, start_c
    out = []
    for stage_index, stage in enumerate(stages, start=1):
        for cycle in range(1, stage["repeat_count"] + 1):
            for step in stage["steps"]:
                target = float(step["temperature_c"])
                ramp_s = abs(target - temperature) / min(4.0, step.get("ramp_rate_c_s") or 4.0)
                out.append((t, t + ramp_s, temperature, target, stage_index, cycle))
                out.append((t + ramp_s, t + ramp_s + step["hold_s"], target, target, stage_index, cycle))
                t += ramp_s + step["hold_s"]
                temperature = target
    return out


async def test_stage_cycle_and_block_temperature_match_the_profile_written_out_in_full() -> None:
    stages: list[ProfileStage] = [
        {"steps": [{"temperature_c": 94, "hold_s": 7}], "repeat_count": 1},
        {
            "steps": [
                {"temperature_c": 94, "hold_s": 3},
                {"temperature_c": 55, "hold_s": 0, "ramp_rate_c_s": 1.5},
                {"temperature_c": 55, "hold_s": 4},
                {"temperature_c": 72, "hold_s": 6, "ramp_rate_c_s": 20.0},  # faster than the block: 4 degC/s
            ],
            "repeat_count": 7,
        },
        {
            "steps": [{"temperature_c": 30, "hold_s": 2}, {"temperature_c": 40, "hold_s": 0}],
            "repeat_count": 3,
        },
        {"steps": [{"temperature_c": 40, "hold_s": 10}], "repeat_count": 2},
    ]
    clock = _SteppedClock()
    cycler = await _on(_Cycler, clock)
    task = await _start(cycler.run_profile(stages))
    written_out = _expand(stages, 22.0)
    total = written_out[-1][1]
    for begins, ends, from_c, to_c, stage, cycle in written_out:
        if ends - begins < 1e-9:
            continue
        for fraction in (0.01, 0.5, 0.99):
            clock.t = begins + fraction * (ends - begins)  # nobody wakes the command: reads are pure
            assert await cycler.profile_stage_index() == stage
            assert await cycler.profile_cycle_index() == cycle
            assert cycler.sim_block_temperature_c() == pytest.approx(from_c + fraction * (to_c - from_c))
            assert await cycler.profile_remaining_s() == pytest.approx(total - clock.t, abs=0.06)
    clock.t = total + 60.0  # over by the schedule, whether or not the command has noticed
    assert await cycler.profile_stage_index() is None
    assert await cycler.profile_remaining_s() is None
    assert cycler.sim_block_temperature_c() == pytest.approx(22 + 18 * math.exp(-60 / 120))
    await clock.run(1)
    assert _outcome(task) == {"elapsed_s": pytest.approx(total), "completed_cycle_count": 13}


async def test_the_largest_profile_the_capability_allows_is_laid_out_and_read_at_once() -> None:
    # 50 stages of 20 steps, 999 times each, is 999000 ramps and holds.  Writing them all out took
    # ten seconds and 200 MB, and every reading walked through them with the event loop blocked.
    steps = [{"temperature_c": 40 + (i % 2) * 50, "hold_s": 30.0} for i in range(20)]
    stages = [{"steps": steps, "repeat_count": 999} for _ in range(50)]
    clock = _SteppedClock()
    cycler = await _on(_Cycler, clock)
    began = time.perf_counter()
    await cycler.precheck("run_profile", cycler.resolve("run_profile", {"stages": stages}))
    task = await _start(cycler.invoke("run_profile", {"stages": stages}))
    one_cycle = 20 * 30.0 + 20 * 50 / 4.0  # every step ramps 50 degC, except the very first: 18
    total = 50 * 999 * one_cycle - (50 - 18) / 4.0
    assert await cycler.profile_remaining_s() == pytest.approx(total, rel=1e-9)
    for _ in range(200):
        clock.t += total / 201
        assert await cycler.profile_stage_index() is not None
    clock.t = total - 4.5 * one_cycle
    assert await cycler.profile_stage_index() == 50
    assert await cycler.profile_cycle_index() == 995
    assert await cycler.profile_remaining_s() == pytest.approx(4.5 * one_cycle, abs=0.1)
    assert time.perf_counter() - began < 2.0  # in fact a few milliseconds
    await _cancel(task)


async def test_stop_profile_aborts_the_run_and_its_command_ends_as_stopped() -> None:
    clock = _SteppedClock()
    cycler = await _on(_Cycler, clock)
    task = await _start(cycler.run_profile(_PCR))
    await clock.run(100.5)
    await cycler.stop_profile()
    await cycler.stop_profile()
    assert await cycler.profile_remaining_s() is None
    assert _state(cycler, "sim_cycler_lid_target_c") is None
    assert not task.done()
    await clock.run(1)  # the run notices within a second
    with pytest.raises(
        CommandStoppedError, match=r"profile was stopped after 100 s of 3470 s \(stage 1"
    ) as caught:
        _outcome(task)
    assert caught.value.code == "stopped"
    await cycler.stop()
    await clock.run(119)
    assert cycler.sim_block_temperature_c() == pytest.approx(22 + 73 / math.e)  # off since 100.5 s


async def test_d4_after_a_stopped_run_block_and_lid_temperatures_show_the_heating_is_off() -> None:
    """A model that cancelled a PCR at 95 degC can read that the block and lid are cooling."""
    from labmux.sim.instruments import SimThermocycler

    clock = _SteppedClock()
    cycler = await _on(SimThermocycler, clock, door_travel_s=0.5)
    assert {"temperature_c", "lid_temperature_c"} <= set(cycler.properties)
    assert await cycler.read("lid_temperature_c") == pytest.approx(22, abs=0.5)
    closing = await _start(cycler.close_door())
    await clock.run(1)
    _outcome(closing)
    task = await _start(cycler.run_profile(_PCR, lid_temperature_c=105))
    await clock.run(100.5)  # well into the initial denaturation at 95 degC
    assert await cycler.read("temperature_c") == pytest.approx(95, abs=0.5)
    assert 100 < await cycler.read("lid_temperature_c") <= 105.5  # heating towards its 105 degC
    await cycler.stop_profile()
    await clock.run(1)
    with pytest.raises(CommandStoppedError):
        _outcome(task)
    block = [await cycler.read("temperature_c")]
    lid = [await cycler.read("lid_temperature_c")]
    for _ in range(3):
        await clock.run(120)
        block.append(await cycler.read("temperature_c"))
        lid.append(await cycler.read("lid_temperature_c"))
    assert block == sorted(block, reverse=True) and block[-1] < 40  # the heating is off: it cools
    assert lid == sorted(lid, reverse=True) and lid[-1] < 60


async def test_a_second_profile_is_refused_while_one_runs() -> None:
    clock = _SteppedClock()
    cycler = await _on(_Cycler, clock)
    await cycler.precheck("run_profile", {"stages": _PCR})
    task = await _start(cycler.run_profile(_PCR, lid_temperature_c=110))
    await clock.run(7)
    with pytest.raises(DeviceBusyError, match="already running") as info:
        await cycler.precheck("run_profile", {"stages": _PCR})
    assert "stop_profile" in (info.value.hint or "")
    with pytest.raises(DeviceBusyError, match="already running"):
        await cycler.run_profile(_PCR)
    assert not task.done()  # the first run was not disturbed
    assert await cycler.profile_stage_index() == 1
    assert _state(cycler, "sim_cycler_lid_target_c") == 110
    assert cycler.sim_block_temperature_c() == pytest.approx(22 + 4.0 * 7)
    await _cancel(task)
    await cycler.precheck("run_profile", {"stages": _PCR})

    # A run whose time is up no longer blocks the next, even before its own command has returned.
    short: list[ProfileStage] = [{"steps": [{"temperature_c": 30, "hold_s": 10}], "repeat_count": 1}]
    first = await _start(cycler.run_profile(short))
    clock.t += 60.0
    second = await _start(cycler.run_profile(short))
    await clock.run(1)
    assert _outcome(first)["completed_cycle_count"] == 1  # the first command returns late ...
    assert await cycler.profile_stage_index() == 1  # ... and leaves the run that followed it alone
    assert _state(cycler, "sim_cycler_lid_target_c") == 105
    await clock.run(60)
    assert _outcome(second)["completed_cycle_count"] == 1


async def test_a_profile_started_after_a_stop_is_left_alone_by_the_command_that_was_stopped() -> None:
    clock = _SteppedClock()
    cycler = await _on(_Cycler, clock)
    first = await _start(cycler.run_profile(_PCR))
    await clock.run(10.4)
    await cycler.stop_profile()  # the command that waits for this run has not noticed yet
    second = await _start(cycler.run_profile(_PCR, lid_temperature_c=100))
    await clock.run(1)
    with pytest.raises(CommandStoppedError, match="stopped after 10 s of 3470 s"):
        _outcome(first)
    assert await cycler.profile_stage_index() == 1  # the new run is still installed, and heating
    assert _state(cycler, "sim_cycler_lid_target_c") == 100
    await clock.run(20)
    assert cycler.sim_block_temperature_c() == pytest.approx(95.0)
    await _cancel(second)
    assert await cycler.profile_stage_index() is None


async def test_a_step_the_block_cannot_reach_is_refused_before_anything_starts() -> None:
    cycler, clock = await _make(_Cycler, block_min_c=4.0)
    bad: list[ProfileStage] = [*_PCR, {"steps": [{"temperature_c": 2, "hold_s": 60}], "repeat_count": 1}]
    with pytest.raises(InvalidParametersError, match="stage 4, step 1"):
        await cycler.run_profile(bad)
    with pytest.raises(InvalidParametersError, match="stage 4, step 1"):  # and before anyone approves it
        await cycler.precheck("run_profile", {"stages": bad})
    assert clock.t == 0.0
    assert await cycler.profile_stage_index() is None

    limited, _ = await _make(_Cycler, block_min_c=4.0, block_max_c=100.0)
    hot: list[ProfileStage] = [{"steps": [{"temperature_c": 105, "hold_s": 5}], "repeat_count": 1}]
    with pytest.raises(InvalidParametersError, match="between 4 and 100 degC"):
        await limited.precheck("run_profile", {"stages": hot})
    # Without the options every step the capability allows is accepted, as a generic twin needs.
    plain, _ = await _make(_Cycler)
    await plain.precheck("run_profile", {"stages": [*bad, *hot]})


async def test_zero_holds_move_on_at_once() -> None:
    cycler, _ = await _make(_Cycler)
    stages = [
        {"steps": [{"temperature_c": 22, "hold_s": 0}, {"temperature_c": 30, "hold_s": 0}], "repeat_count": 2}
    ]
    result = await cycler.invoke("run_profile", {"stages": stages})
    assert result["elapsed_s"] == pytest.approx(8 / 4.0 * 3)  # 22 -> 30, back, and up again
    assert result["completed_cycle_count"] == 2


# -- atmosphere -------------------------------------------------------------------------------


async def test_atmosphere_approaches_setpoints_at_physical_rates() -> None:
    incubator, clock = await _make(_Incubator)
    await incubator.invoke("set_atmosphere", {"co2_pct": 5.0})
    assert clock.t == 0.0
    assert await incubator.target_co2_pct() == 5.0
    assert await incubator.target_o2_pct() is None
    assert await incubator.co2_pct() < 0.3
    clock.advance(300)  # one time constant of CO2 injection
    assert await incubator.co2_pct() == pytest.approx(0.04 + 4.96 * (1 - 1 / math.e), abs=0.2)
    clock.advance(3000)
    assert await incubator.co2_pct() == pytest.approx(5.0, abs=0.2)

    await incubator.set_atmosphere(o2_pct=5.0, humidity_pct=95.0)
    assert await incubator.target_co2_pct() == 5.0  # left as it was
    clock.advance(600)
    o2, humidity = await incubator.o2_pct(), await incubator.humidity_pct()
    assert 5.0 < o2 < 12.0  # nitrogen purge: one time constant
    assert 45.0 < humidity < 70.0  # the water pan is slower
    clock.advance(6000)
    assert await incubator.o2_pct() == pytest.approx(5.0, abs=0.4)  # the setpoint, at 5 % CO2
    assert incubator.sim_o2_pct == pytest.approx(5.0, abs=0.01)  # not 5 % of the gas that is not CO2


async def test_atmosphere_cannot_be_driven_the_wrong_way() -> None:
    incubator, clock = await _make(_Incubator, atmosphere_leak_tau_s=3600.0)
    incubator.sim_co2_pct = 10.0
    await incubator.set_atmosphere(co2_pct=5.0)  # CO2 cannot be removed, only leak out
    clock.advance(300)
    assert incubator.sim_target_co2_pct == 5.0
    assert await incubator.co2_pct() == pytest.approx(0.04 + 9.96 * math.exp(-300 / 3600), abs=0.2)
    clock.advance(36_000)
    assert await incubator.co2_pct() == pytest.approx(5.0, abs=0.2)  # held once the leak got there


async def test_co2_displaces_oxygen_and_the_gases_never_exceed_the_chamber() -> None:
    incubator, clock = await _make(_Incubator)
    await incubator.set_atmosphere(co2_pct=5.0)
    clock.advance(6000)
    await incubator.o2_pct()
    assert incubator.sim_o2_pct == pytest.approx(20.9 * 95 / 99.96, abs=0.01)  # 19.9 %, not air's 20.9

    await incubator.set_atmosphere(co2_pct=80.0)
    for _ in range(60):
        clock.advance(100)
        await incubator.co2_pct()
        assert incubator.sim_co2_pct + incubator.sim_o2_pct <= 100.0
    assert incubator.sim_co2_pct == pytest.approx(80.0, abs=0.01)
    assert incubator.sim_o2_pct == pytest.approx(20.9 * 20 / 99.96, abs=0.01)

    await incubator.stop_atmosphere_control()  # both come back together as the chamber leaks
    clock.advance(36_000)
    await incubator.co2_pct()
    assert incubator.sim_co2_pct == pytest.approx(0.04, abs=0.01)
    assert incubator.sim_o2_pct == pytest.approx(20.9, abs=0.01)


async def test_oxygen_above_air_is_reached_where_it_is_accepted_and_only_there() -> None:
    # A generic twin has no options: it accepts what its driver's limits accept, and the chamber
    # must then get there, or a protocol that waits for the reading never ends.
    twin_like, clock = await _make(_Incubator)
    await twin_like.precheck("set_atmosphere", {"o2_pct": 60.0})
    await twin_like.set_atmosphere(o2_pct=60.0)
    clock.advance(6000)
    assert await twin_like.o2_pct() == pytest.approx(60.0, abs=0.5)

    # Without an oxygen supply, oxygen only comes back as fast as the chamber leaks ...
    nitrogen_only, clock = await _make(_Incubator, o2_max_pct=21.0)
    await nitrogen_only.set_atmosphere(o2_pct=5.0)
    clock.advance(12_000)
    assert await nitrogen_only.o2_pct() == pytest.approx(5.0, abs=0.4)
    await nitrogen_only.set_atmosphere(o2_pct=15.0)
    clock.advance(600)
    await nitrogen_only.o2_pct()
    assert nitrogen_only.sim_o2_pct == pytest.approx(20.9 - 15.9 * math.exp(-600 / 3600), abs=0.01)
    clock.advance(36_000)
    await nitrogen_only.o2_pct()
    assert nitrogen_only.sim_o2_pct == pytest.approx(15.0)  # held once the leak got there
    await nitrogen_only.set_atmosphere(o2_pct=21.0)  # accepted, but air has no more than 20.9 %
    clock.advance(36_000)
    await nitrogen_only.o2_pct()
    assert nitrogen_only.sim_o2_pct == pytest.approx(20.9, abs=0.01)

    # ... and with one it is let in.
    supplied, clock = await _make(_Incubator, o2_max_pct=40.0)
    await supplied.set_atmosphere(o2_pct=5.0)
    clock.advance(12_000)
    await supplied.set_atmosphere(o2_pct=15.0)
    clock.advance(600)
    await supplied.o2_pct()
    assert supplied.sim_o2_pct == pytest.approx(15.0 - 10.0 / math.e, abs=0.01)
    with pytest.raises(InvalidParametersError, match=r"above what this chamber can hold \(40 %\)") as info:
        await supplied.set_atmosphere(o2_pct=41.0)
    assert "no oxygen supply" not in info.value.message  # it has one


async def test_atmosphere_does_not_depend_on_how_often_it_is_read() -> None:
    often, clock_a = await _make(_Incubator)
    rarely, clock_b = await _make(_Incubator)
    for incubator in (often, rarely):
        await incubator.set_atmosphere(co2_pct=10.0, o2_pct=3.0, humidity_pct=90.0)
    for _ in range(300):
        clock_a.advance(7)
        await often.o2_pct()
    clock_b.advance(2100)
    await rarely.o2_pct()
    for name in ("sim_co2_pct", "sim_o2_pct", "sim_humidity_pct"):
        assert getattr(often, name) == pytest.approx(getattr(rarely, name), rel=1e-9), name
    for incubator in (often, rarely):
        await incubator.set_atmosphere(co2_pct=2.0, o2_pct=15.0)  # both the wrong way now: by leak
    for _ in range(300):
        clock_a.advance(11)
        await often.co2_pct()
    clock_b.advance(3300)
    await rarely.co2_pct()
    for name in ("sim_co2_pct", "sim_o2_pct", "sim_humidity_pct"):
        assert getattr(often, name) == pytest.approx(getattr(rarely, name), rel=1e-9), name


async def test_a_setpoint_the_chamber_cannot_hold_is_reached_and_then_left_with_the_leak() -> None:
    # A humidifier asked for 30 % in a chamber at 10 %, in a room at 45 %: it humidifies up to the
    # setpoint, and from there the leak carries the chamber on to room humidity, because nothing
    # dries it.  Likewise oxygen above its setpoint in a chamber without an oxygen supply, where
    # the setpoint is more than air gives at 5 % CO2: purged down to it, then on down with the leak.
    often, clock_a = await _make(_Incubator, o2_max_pct=21.0)
    rarely, clock_b = await _make(_Incubator, o2_max_pct=21.0)
    for incubator in (often, rarely):
        incubator.sim_humidity_pct = 10.0
        incubator.sim_o2_pct = 40.0
        await incubator.set_atmosphere(co2_pct=5.0, o2_pct=21.0, humidity_pct=30.0)

    # Humidifier and leak together head for 35 % at 1/1800 + 1/3600 = 1/1200 per second.
    reached_s = 1200 * math.log((35 - 10) / (35 - 30))  # 1931 s
    for seconds, expected in [
        (600.0, 35 - 25 * math.exp(-600 / 1200)),  # 19.8 %: on the way up
        (reached_s - 31, 35 - 25 * math.exp(-(reached_s - 31) / 1200)),  # 29.9 %: almost there
        (reached_s + 3600, 45 - 15 / math.e),  # 39.5 %: one leak time constant past the setpoint
        (reached_s + 72_000, 45.0),  # and on to the room
    ]:
        while clock_a.t < seconds:  # one of them is read every few seconds, the other four times
            clock_a.advance(min(7.0, seconds - clock_a.t))
            await often.humidity_pct()
        clock_b.advance(seconds - clock_b.t)
        await rarely.humidity_pct()
        assert rarely.sim_humidity_pct == pytest.approx(expected, abs=1e-6), seconds
        for name in ("sim_co2_pct", "sim_o2_pct", "sim_humidity_pct"):
            assert getattr(often, name) == pytest.approx(getattr(rarely, name), rel=1e-9), (seconds, name)
    assert rarely.sim_o2_pct == pytest.approx(20.9 * 95 / 99.96, abs=0.01)  # what air gives at 5 % CO2

    # In a chamber that does not leak at all there is nothing to carry it on: it settles there.
    sealed, clock = await _make(_Incubator, atmosphere_leak_tau_s=math.inf)
    sealed.sim_humidity_pct = 10.0
    await sealed.set_atmosphere(humidity_pct=30.0)
    clock.advance(1800)
    await sealed.humidity_pct()
    assert sealed.sim_humidity_pct == pytest.approx(30 - 20 / math.e)
    await sealed.stop_atmosphere_control()
    clock.advance(36_000)
    await sealed.humidity_pct()
    assert sealed.sim_humidity_pct == pytest.approx(30 - 20 / math.e)  # and stays where it was left


async def test_atmosphere_refusals_and_stop() -> None:
    incubator, clock = await _make(_Incubator, o2_max_pct=21.0)
    with pytest.raises(InvalidParametersError, match="no oxygen supply"):
        await incubator.set_atmosphere(o2_pct=40.0)
    await incubator.set_atmosphere(co2_pct=80.0)
    with pytest.raises(InvalidParametersError, match="more than 100"):
        await incubator.set_atmosphere(o2_pct=21.0)
    with pytest.raises(InvalidParametersError):  # the capability's own rule: at least one setpoint
        await incubator.invoke("set_atmosphere", {})
    clock.advance(3000)
    await incubator.stop_atmosphere_control()
    await incubator.stop()
    assert await incubator.target_co2_pct() is None
    level = await incubator.co2_pct()
    clock.advance(3600)
    assert await incubator.co2_pct() < level / 2  # leaking towards room air


async def test_atmosphere_refusals_are_raised_when_the_request_is_made() -> None:
    incubator, _ = await _make(_Incubator, o2_max_pct=21.0)
    await incubator.precheck("set_atmosphere", {"co2_pct": 80.0, "o2_pct": None, "humidity_pct": None})
    with pytest.raises(InvalidParametersError, match="no oxygen supply"):
        await incubator.precheck("set_atmosphere", {"o2_pct": 40.0})
    with pytest.raises(InvalidParametersError, match="more than 100"):
        await incubator.precheck("set_atmosphere", {"co2_pct": 85.0, "o2_pct": 20.0})
    await incubator.set_atmosphere(co2_pct=80.0)
    with pytest.raises(InvalidParametersError, match="more than 100"):  # against the active CO2 setpoint
        await incubator.precheck("set_atmosphere", {"o2_pct": 21.0})
    await incubator.precheck("set_atmosphere", {"co2_pct": 5.0, "o2_pct": 21.0})  # both change: fine
    assert await incubator.target_co2_pct() == 80.0  # asking changed nothing
    assert await incubator.target_o2_pct() is None


async def test_incubator_with_cultures_keeps_regulating_on_stop() -> None:
    incubator, _ = await _make(_Incubator, atmosphere_hold_on_stop=True)
    await incubator.set_atmosphere(co2_pct=5.0, humidity_pct=95.0)
    await incubator.stop()
    assert await incubator.target_co2_pct() == 5.0
    assert await incubator.target_humidity_pct() == 95.0


# -- through a lab ---------------------------------------------------------------------------------


async def test_timed_commands_report_their_progress_to_the_lab() -> None:
    device, clock = await _make(_Everything)
    progress: dict[str, list[float]] = {}
    messages: dict[str, list[str]] = {}
    reported_at: dict[str, list[float]] = {}

    def listen(event: Event) -> None:
        if event.type == "job.progress":
            progress.setdefault(event.data["job_id"], []).append(event.data["progress"])
            messages.setdefault(event.data["job_id"], []).append(event.data["message"])
            reported_at.setdefault(event.data["job_id"], []).append(clock.t)

    ctx = CallContext(actor="pat", source="test", approver=_approve)
    lab = Lab("bench")
    lab.add_device(device)
    lab.events.add_listener(listen)
    async with lab:
        shake = await lab.execute("dev", "start_shaking", {"speed_rpm": 500, "duration_s": 600}, ctx=ctx)
        stir = await lab.execute("dev", "start_stirring", {"speed_rpm": 300, "duration_s": 60}, ctx=ctx)
        spin = await lab.execute("dev", "spin", {"duration_s": 300, "speed_rpm": 3000}, ctx=ctx)
        coast_params = {"duration_s": 60, "speed_rpm": 4000, "brake_pct": 0}
        coast = await lab.execute("dev", "spin", coast_params, ctx=ctx)
        coasted_at = clock.t
        profile = await lab.execute("dev", "run_profile", {"stages": _PCR}, ctx=ctx)
    # Nothing but the commands' own time: the coasting run is 4 s up, 60 s at speed and 80 s down.
    assert clock.t == pytest.approx(600.5 + 60.6 + 306 + 144 + 3470, abs=1)
    for job in (shake, stir, spin, coast, profile):
        assert job.state is JobState.SUCCEEDED, job.snapshot()
        steps = progress[job.id]
        assert 50 <= len(steps) <= 502  # a look a second, but an hour is not 3600 messages
        assert steps == sorted(steps)
        assert 0 < steps[0] < 0.2
        assert steps[-1] == 1.0
    assert messages[shake.id][0].startswith("shaking: ")
    assert messages[stir.id][0].startswith("stirring: ")
    # A run counts until the rotor is at rest again: 3 s up, 300 s at speed, 3 s of braking.
    assert messages[spin.id][0] == "running up, 304 s left"  # 2 s into it
    phases = [message.split(",")[0] for message in messages[spin.id]]
    assert sorted(set(phases), key=phases.index) == ["running up", "at speed", "braking", "at rest"]
    assert messages[spin.id][-3:] == ["braking, 3 s left", "braking, 1 s left", "at rest"]
    # Coasting down takes longer than the run itself; the bar is not full while the rotor turns.
    assert reported_at[coast.id][progress[coast.id].index(1.0)] == coasted_at
    assert messages[coast.id][-1] == "at rest"
    halfway_down = messages[coast.id].index("braking, 40 s left")
    assert progress[coast.id][halfway_down] == pytest.approx(104 / 144)
    assert reported_at[coast.id][halfway_down] == pytest.approx(coasted_at - 40)
    # Cycle 15 of stage 2 runs from 1550 s to 1651.25 s of the 3470 s.
    assert "stage 2, cycle 15: 1916 s remaining" in messages[profile.id]
    assert messages[profile.id][-1].startswith("finished")


async def _until(condition: Any, what: str) -> None:
    """Let the lab's tasks run (no clock moves) until ``condition()`` holds."""
    for _ in range(2000):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError(f"never happened: {what}")


_TIMED_AND_THEIR_STOPS = [
    ("start_shaking", {"speed_rpm": 500, "duration_s": 3600}, "stop_shaking"),
    ("start_stirring", {"speed_rpm": 500, "duration_s": 3600}, "stop_stirring"),
    ("spin", {"duration_s": 3600, "speed_rpm": 3000}, "stop_spin"),
    ("run_profile", {"stages": _PCR}, "stop_profile"),
]


async def _ended_by_its_stop_command(command: str, params: dict[str, Any], stop: str) -> dict[str, Any]:
    """Run ``command`` under a lab, end it with ``stop`` 100 s in; the snapshot of its job."""
    clock = _SteppedClock()
    device = await _on(_Everything, clock)
    ctx = CallContext(actor="pat", source="test", approver=_approve)
    lab = Lab("bench")
    lab.add_device(device)
    async with lab:
        job = await lab.submit("dev", command, params, ctx=ctx)
        await _until(lambda: job.state is JobState.RUNNING, f"{command} running")
        await clock.run(100)
        assert job.state is JobState.RUNNING
        stopping = await lab.submit("dev", stop, {}, ctx=ctx)
        for _ in range(30):  # the stop commands that wait for rest need the clock to move
            await clock.run(1)
        await _until(lambda: job.state.finished and stopping.state.finished, "both jobs finished")
        assert _state(stopping, "state") is JobState.SUCCEEDED, stopping.snapshot()
        return job.snapshot()


@pytest.mark.parametrize(("command", "params", "stop"), _TIMED_AND_THEIR_STOPS)
async def test_a_timed_command_ended_by_its_stop_command_ends_as_cancelled_under_a_lab(
    command: str, params: dict[str, Any], stop: str
) -> None:
    # Each capability: "A <run> that is ended early by <its stop command> or by a stop of the device
    # never reports success: under a lab its job ends as cancelled."  The command itself says so with
    # CommandStoppedError (code "stopped"), should the lab not have ended it first.
    job = await _ended_by_its_stop_command(command, params, stop)
    assert job["status"] == JobState.CANCELLED.value, job
    assert job["error"]["code"] == "stopped", job


# -- robustness and determinism ------------------------------------------------------------------


async def test_zero_rates_and_time_constants_do_not_divide_by_zero() -> None:
    heater, clock = await _make(_Heater, cooling_tau_s=0.0, temperature_tau_s=0.0, max_ramp_c_min=0.0)
    await heater.set_temperature(60.0)
    clock.advance(60)
    assert math.isfinite(await heater.temperature_c())
    await heater.stop()
    clock.advance(60)
    assert await heater.temperature_c() == pytest.approx(22.0, abs=0.3)  # no time constant: there at once

    incubator, clock = await _make(_Incubator, atmosphere_leak_tau_s=0.0)
    await incubator.set_atmosphere(co2_pct=5.0, o2_pct=5.0)
    clock.advance(600)
    assert math.isfinite(await incubator.co2_pct()) and math.isfinite(await incubator.o2_pct())
    await incubator.stop()
    clock.advance(1)
    assert await incubator.o2_pct() == pytest.approx(20.9, abs=0.5)

    shaker, clock = await _make(_Shaker, shaking_accel_rpm_s=0.0, shaking_noise_rpm=0.0)
    await shaker.start_shaking(500.0)
    clock.advance(10)
    assert await shaker.shaking_speed_rpm() == 0.0  # a drive without torque
    await shaker.stop_shaking()
    assert clock.t < 30  # and stopping it does not take for ever

    stepped = _SteppedClock()
    cycler = await _on(_Cycler, stepped, block_max_ramp_c_s=0.0, block_cooling_tau_s=0.0)
    task = await _start(cycler.run_profile(_PCR))
    await stepped.run(5)
    assert cycler.sim_block_temperature_c() == pytest.approx(22.0, abs=0.01)  # a block that cannot ramp
    await _cancel(task)
    assert math.isfinite(cycler.sim_block_temperature_c())


async def test_infinite_rates_give_an_instant_drive_and_never_a_speed_that_is_not_a_number() -> None:
    shaker, clock = await _make(_Shaker, shaking_accel_rpm_s=math.inf, shaking_noise_rpm=0.0)
    await shaker.start_shaking(500.0)
    assert math.isfinite(await shaker.shaking_speed_rpm())  # read in the very instant it starts
    clock.advance(0.001)
    assert await shaker.shaking_speed_rpm() == 500.0
    await shaker.stop_shaking()
    assert clock.t < 0.01  # at rest at once
    assert await shaker.shaking_speed_rpm() == 0.0
    assert math.isfinite(shaker.sim_shaking_rpm)

    stirrer, clock = await _make(_Stirrer, stirring_accel_rpm_s=math.inf, stirring_noise_rpm=0.0)
    await stirrer.start_stirring(300.0)
    assert math.isfinite(await stirrer.stirring_speed_rpm())
    clock.advance(0.001)
    assert await stirrer.stirring_speed_rpm() == 300.0
    await stirrer.start_stirring(200.0, duration_s=5)
    assert clock.t == pytest.approx(5.0, abs=0.01)
    assert await stirrer.stirring_speed_rpm() == 0.0
    assert math.isfinite(stirrer.sim_stirring_rpm)

    rates = {"max_accel_rpm_s": math.inf, "max_brake_rpm_s": math.inf, "coast_rpm_s": math.inf}
    centrifuge, clock = await _make(_Centrifuge, rotor_noise_rpm=0.0, **rates)
    for brake_pct in (0, 50, 100):  # the brake setting is a mix of two rates, both infinite here
        started = clock.t
        result = await centrifuge.spin(duration_s=10, speed_rpm=3000.0, brake_pct=brake_pct)
        assert result == SpinResult(elapsed_s=10.0, reached_speed_rpm=3000.0, reached_rcf_xg=805.0)
        assert clock.t - started == pytest.approx(10.0, abs=0.01)
        assert await centrifuge.rotor_speed_rpm() == 0.0
        assert math.isfinite(centrifuge.sim_rotor_rpm)
        assert await centrifuge.rotor_at_rest() is True


async def test_readings_are_deterministic_under_a_seed() -> None:
    async def run() -> list[float]:
        incubator, clock = await _make(_Incubator)
        shaker, sclock = await _make(_Shaker)
        await incubator.set_atmosphere(co2_pct=5.0)
        await shaker.start_shaking(500.0)
        out = []
        for _ in range(5):
            clock.advance(60)
            sclock.advance(0.1)
            out += [
                await incubator.co2_pct(),
                await incubator.humidity_pct(),
                await shaker.shaking_speed_rpm(),
            ]
        return out

    first, second = await run(), await run()
    assert first == second
    assert first != [round(v) for v in first]  # noisy, not exact


async def test_a_whole_run_on_one_device_is_deterministic_under_a_seed() -> None:
    async def run() -> list[Any]:
        clock = _SteppedClock()
        device = await _on(_Everything, clock)
        await device.set_temperature(37.0)
        await device.set_atmosphere(co2_pct=5.0, humidity_pct=90.0)
        shake = await _start(device.start_shaking(600.0, duration_s=30))
        spin = await _start(device.spin(duration_s=20, speed_rpm=4000))
        profile = await _start(device.run_profile(_PCR))
        out: list[Any] = []
        for _ in range(8):
            await clock.run(5)
            out.append(await device.read_all())
        await _cancel(profile)
        out += [_outcome(shake), _outcome(spin)]
        return out

    first, second = await run(), await run()
    assert first == second
