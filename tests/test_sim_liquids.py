"""Tests of the simulated liquid-handling, dispensing, pumping, syringe, valve and balance mixins.

No test here races a real timer.  Most replace the device's clock by
:class:`_ManualClock`, whose time moves only when something sleeps on it or the
test advances it: processes can then be checked at exact simulated times, and
two devices with the same seed give identical readings.  Concurrency -
cancelling a command halfway, a stop arriving while a command runs - uses
:class:`_SteppedClock`, on which a sleeping command wakes only when the test
lets simulated time pass: "20 s into a 60 s run" is then a fact, not a hope
about how busy the machine is.  The device's own clock (real time, scaled) is
used only where nothing depends on how long a real sleep takes: the
conformance kit, and one test that a different ``time_scale`` changes the
speed and nothing else.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Mapping
from typing import Any, ClassVar, TypeVar

import pytest
from pydantic import ConfigDict

from labmux.capabilities.bulk_dispensing import BulkDispensing
from labmux.capabilities.liquid_handling import DeckEntry, LiquidHandling, TransferResult
from labmux.capabilities.pumping import Pumping, PumpingResult
from labmux.capabilities.syringe_pumping import SyringePumping, SyringeResult
from labmux.capabilities.types import plate_wells
from labmux.capabilities.valve_switching import ValveSwitching
from labmux.capabilities.weighing import Weighing, WeightReading
from labmux.capability import capability_spec, class_interface
from labmux.device import Device
from labmux.errors import (
    CommandStoppedError,
    CommandTimeoutError,
    ConfigurationError,
    DeviceError,
    InterlockError,
    InvalidParametersError,
)
from labmux.registry import Registry
from labmux.sim.base import SimClock, SimDevice, SimOptions
from labmux.sim.bulk_dispensing import SimBulkDispensing
from labmux.sim.liquid_handling import SimLiquidHandling
from labmux.sim.pumping import SimPumping
from labmux.sim.syringe_pumping import SimSyringePumping
from labmux.sim.twin import build_twin
from labmux.sim.valve_switching import SimValveSwitching
from labmux.sim.weighing import SimWeighing
from labmux.testing import check_driver

pytestmark = pytest.mark.anyio


class _ManualClock(SimClock):
    """Simulated time that moves only when slept on or advanced.

    ``factor`` and ``extra`` make every sleep end early or late, as timers do
    on a coarse clock or a loaded machine: a sleep of ``s`` seconds moves time
    on by ``s * factor + extra``.
    """

    def __init__(self, start: float = 0.0, factor: float = 1.0, extra: float = 0.0) -> None:
        super().__init__(1.0)
        self.t = start
        self.factor = factor
        self.extra = extra

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds) * self.factor + self.extra
        await asyncio.sleep(0)

    def advance(self, seconds: float) -> None:
        self.t += seconds


async def _settle() -> None:
    """Let every task run until it waits for something again (no real time passes)."""
    for _ in range(10):
        await asyncio.sleep(0)


class _SteppedClock(SimClock):
    """Simulated time that passes only in :meth:`run`; sleepers wake, in order, as their time comes."""

    def __init__(self) -> None:
        super().__init__(1.0)
        self.t = 0.0
        self._sleepers: list[tuple[float, asyncio.Future[None]]] = []

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        entry = (self.t + max(0.0, seconds), asyncio.get_running_loop().create_future())
        self._sleepers.append(entry)
        try:
            await entry[1]
        finally:
            self._sleepers.remove(entry)

    async def run(self, seconds: float) -> None:
        """Let ``seconds`` of simulated time pass, waking each sleeper at its own time."""
        end = self.t + seconds
        while True:
            await _settle()
            due = [when for when, future in self._sleepers if when <= end and not future.done()]
            if not due:
                break
            self.t = max(self.t, min(due))
            for when, future in self._sleepers:
                if when <= self.t and not future.done():
                    future.set_result(None)
        self.t = end
        await _settle()


class _Options(SimOptions):
    """SimOptions that also accept the mixins' tunables."""

    model_config = ConfigDict(extra="allow")


class _Robot(SimLiquidHandling, SimDevice):
    """Test pipetting robot."""

    driver = "test.robot"
    Options = _Options


class _Dispenser(SimBulkDispensing, SimDevice):
    """Test reagent dispenser."""

    driver = "test.dispenser"
    Options = _Options


class _Pump(SimPumping, SimDevice):
    """Test peristaltic pump."""

    driver = "test.pump"
    Options = _Options


class _Syringe(SimSyringePumping, SimDevice):
    """Test syringe pump."""

    driver = "test.syringe"
    Options = _Options


class _Valve(SimValveSwitching, SimDevice):
    """Test selector valve."""

    driver = "test.valve"
    Options = _Options


class _Balance(SimWeighing, SimDevice):
    """Test balance."""

    driver = "test.balance"
    Options = _Options


class _Everything(
    SimLiquidHandling,
    SimBulkDispensing,
    SimPumping,
    SimSyringePumping,
    SimValveSwitching,
    SimWeighing,
    SimDevice,
):
    """All six mixins of this group in one instrument."""

    driver = "test.everything"
    Options = _Options


_MIXINS = [
    SimLiquidHandling,
    SimBulkDispensing,
    SimPumping,
    SimSyringePumping,
    SimValveSwitching,
    SimWeighing,
]

_D = TypeVar("_D", bound=Device)
_C = TypeVar("_C", bound=SimClock)


def _on_clock(device: Device, clock: _C) -> _C:
    """Put a device's models on ``clock``, restarting them as ``SimDevice.setup`` does at construction."""
    assert isinstance(device, SimDevice)
    device.clock = clock
    for klass in reversed(type(device).__mro__):
        init = vars(klass).get("sim_init")
        if init is not None:
            init(device)
    return clock


async def _make(cls: type[_D], clock: _ManualClock | None = None, **options: Any) -> tuple[_D, _ManualClock]:
    """A connected device whose models run on a manual clock (returned as well)."""
    device = cls("dev", options={"time_scale": 1000, "seed": 7, **options})
    manual = _on_clock(device, clock or _ManualClock())
    await device.connect()
    return device, manual


async def _stepped(cls: type[_D], **options: Any) -> tuple[_D, _SteppedClock]:
    """A connected device whose models run on a stepped clock (returned as well)."""
    device = cls("dev", options={"time_scale": 1000, "seed": 7, **options})
    clock = _on_clock(device, _SteppedClock())
    await device.connect()
    return device, clock


async def _cancelled(task: asyncio.Future[Any]) -> None:
    """Cancel a running command and wait until it has given way."""
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def _robot_with_deck(cls: type[_D], **options: Any) -> _D:
    robot = cls("robot", options={"time_scale": 1000, "seed": 1, **options})
    model: Any = robot
    model.sim_pipette_deck = {"1": ("tiprack_96_300ul", None), "2": ("plate_96_flat_360ul", "src")}
    return robot


# -- conformance and completeness ------------------------------------------------

_CASES: list[tuple[type[Device], type, dict[str, dict[str, Any]]]] = [
    (
        _Balance,
        Weighing,
        {"tare": {}, "zero": {}, "read_weight": {"stable_only": True, "timeout_s": 5}},
    ),
    (_Valve, ValveSwitching, {"set_valve_position": {"position": "buffer"}}),
    (_Pump, Pumping, {"start_pumping": {"flow_rate_ml_min": 50, "duration_s": 60}}),
    (
        _Syringe,
        SyringePumping,
        {
            "withdraw": {"volume_ml": 1, "flow_rate_ml_min": 10},
            "infuse": {"volume_ml": 0.5, "flow_rate_ml_min": 10},
            "home_syringe": {},
        },
    ),
    (
        _Dispenser,
        BulkDispensing,
        {
            "prime_dispenser": {"volume_ul": 6000},
            "dispense_plate": {"volume_ul": 50, "plate_format": 96},
            "purge_dispenser": {},
        },
    ),
]


@pytest.mark.parametrize(("cls", "capability", "exercise"), _CASES, ids=lambda v: getattr(v, "__name__", ""))
async def test_conformance(cls: type[Device], capability: type, exercise: dict[str, dict[str, Any]]) -> None:
    report = await check_driver(cls, exercise=exercise)
    assert report.ok, report.summary()
    assert report.not_exercised == [], report.summary()


_ROBOT_EXERCISE: dict[str, dict[str, Any]] = {
    "load_labware": {"slot": "3", "labware_type": "plate_96_flat_360ul"},
    "remove_labware": {"slot": "3"},
    "pick_up_tips": {"slot": "1"},
    "aspirate": {"slot": "2", "wells": ["A1"], "volume_ul": 10},
    "dispense": {"slot": "2", "wells": ["B1"], "volume_ul": 5},
    "drop_tips": {},
    "transfer": {
        "source_slot": "2",
        "source_wells": ["A1"],
        "dest_slot": "2",
        "dest_wells": ["C1"],
        "volume_ul": 20,
    },
}


async def test_conformance_of_the_robot() -> None:
    # A robot only works on declared labware: start from a deck set up for the exercise.
    report = await check_driver(_robot_with_deck(_Robot), exercise=_ROBOT_EXERCISE)
    assert report.ok, report.summary()
    assert report.not_exercised == [], report.summary()
    # Picking up twice in a row is refused by design (tips attached), so the kit could not start
    # it again to cancel it; cancelling a pick-up is covered by the tests below.
    assert report.not_cancelled == ["pick_up_tips"], report.summary()


async def test_all_six_mixins_compose_into_one_conforming_instrument() -> None:
    exercise: dict[str, dict[str, Any]] = {
        **_ROBOT_EXERCISE,
        **{name: params for _, _, case in _CASES for name, params in case.items()},
    }
    report = await check_driver(_robot_with_deck(_Everything), exercise=exercise)
    assert report.ok, report.summary()
    assert report.not_exercised == [], report.summary()
    assert report.not_cancelled == ["pick_up_tips"], report.summary()


def test_no_two_mixins_share_a_name() -> None:
    # A composed instrument is one class: a helper two mixins both define is silently replaced.
    hooks = {"sim_init", "sim_stop", "sim_precheck", "sim_connect"}
    owners: dict[str, list[str]] = {}
    for mixin in _MIXINS:
        members = set(class_interface(mixin).commands) | set(class_interface(mixin).properties)
        for name in vars(mixin):
            if name.startswith("__") or name == "_abc_impl" or name in hooks or name in members:
                continue
            assert name.lstrip("_").startswith("sim_"), f"{mixin.__name__}.{name} lacks the sim_ prefix"
            owners.setdefault(name, []).append(mixin.__name__)
    shared = {name: classes for name, classes in owners.items() if len(classes) > 1}
    assert not shared


async def test_stop_reaches_every_mixin_of_a_composed_instrument() -> None:
    device, clock = await _stepped(_Everything)
    assert await device.syringe_volume_ml() == 5.0  # each model answers for itself
    assert await device.capacity_g() == 220.0
    await device.start_pumping(60.0)  # open-ended
    stroke = asyncio.ensure_future(device.withdraw(4.0, 4.0))  # 60 s
    await clock.run(15)
    assert await device.pump_flow_rate_ml_min() == 60.0
    await device.stop()
    await device.stop()
    await clock.run(60)
    with pytest.raises(CommandStoppedError, match=r"withdraw was stopped after 1\.000 ml of 4 ml"):
        await stroke
    assert await device.pump_flow_rate_ml_min() == 0.0
    assert await device.pumped_volume_ml() == pytest.approx(15.0)
    assert await device.syringe_contents_ml() == pytest.approx(1.0)


_ALL = [(cls, capability) for cls, capability, _ in _CASES] + [(_Robot, LiquidHandling)]


@pytest.mark.parametrize(("cls", "capability"), _ALL, ids=lambda v: getattr(v, "__name__", ""))
def test_every_member_is_implemented(cls: type[Device], capability: type) -> None:
    spec = capability_spec(capability)
    interface = class_interface(cls)
    assert set(spec.commands) <= set(interface.commands)
    assert set(spec.properties) <= set(interface.properties)


# -- weighing ----------------------------------------------------------------------


async def test_balance_settles_after_a_load_change_and_not_before() -> None:
    balance, clock = await _make(_Balance)
    assert await balance.weight_g() == pytest.approx(0.0, abs=0.0003)
    balance.sim_pan_load_g = 10.0
    assert await balance.weight_stable() is False
    live = await balance.read_weight(stable_only=False)
    assert live["is_stable"] is False
    assert clock.t == 0.0
    clock.advance(0.4)  # one time constant: 63 % of the way
    assert await balance.weight_g() == pytest.approx(10 * (1 - 1 / math.e), abs=0.01)
    reading = await balance.read_weight()
    assert reading["is_stable"] is True
    assert reading["weight_g"] == pytest.approx(10.0, abs=0.0005)
    assert clock.t == pytest.approx(0.4 * math.log(10 / 0.0002), abs=0.01)
    assert round(reading["weight_g"] / 0.0001) * 0.0001 == pytest.approx(reading["weight_g"])


async def test_tare_and_zero() -> None:
    balance, clock = await _make(_Balance)
    balance.sim_pan_load_g = 25.0
    await balance.tare()  # waits for the reading to settle first
    assert clock.t > 3
    assert await balance.tare_weight_g() == pytest.approx(25.0, abs=0.001)
    assert (await balance.read_weight())["weight_g"] == pytest.approx(0.0, abs=0.0005)
    balance.sim_pan_load_g = 30.0
    assert (await balance.read_weight())["weight_g"] == pytest.approx(5.0, abs=0.0005)
    with pytest.raises(InterlockError, match="not empty"):
        await balance.zero()
    with pytest.raises(InterlockError):
        await balance.precheck("zero", {})
    balance.sim_pan_load_g = 0.003  # a little dust
    await balance.zero()
    assert await balance.tare_weight_g() == 0.0
    assert (await balance.read_weight())["weight_g"] == pytest.approx(0.0, abs=0.0005)


async def test_unsettled_reading_times_out_and_tare_fails() -> None:
    balance, clock = await _make(_Balance)
    balance.sim_balance_draft = True
    with pytest.raises(CommandTimeoutError, match="did not settle"):
        await balance.read_weight(timeout_s=3)
    assert clock.t == pytest.approx(3.0)
    assert (await balance.read_weight(stable_only=False))["is_stable"] is False
    with pytest.raises(DeviceError, match="could not tare"):
        await balance.tare()
    assert await balance.tare_weight_g() == 0.0


@pytest.mark.parametrize(
    "option", [{"readability_g": 0.0}, {"capacity_g": -1.0}, {"readability_g": float("nan")}]
)
def test_a_balance_without_a_positive_capacity_and_readability_is_refused_at_construction(
    option: dict[str, float],
) -> None:
    # A readability of 0 used to surface as a ZeroDivisionError at the first load change.
    with pytest.raises(ConfigurationError, match="must be positive"):
        _Balance("balance", options=option)


async def test_overload_and_underload_are_errors_not_numbers() -> None:
    balance, clock = await _make(_Balance)
    balance.sim_pan_load_g = 250.0  # the swing starts now, whether or not anyone reads the display
    clock.advance(30)
    with pytest.raises(DeviceError, match="overload"):
        await balance.weight_g()
    with pytest.raises(DeviceError, match="overload"):
        await balance.read_weight()
    balance.sim_pan_load_g = -50.0  # the pan lifted off
    with pytest.raises(DeviceError, match="overload"):
        await balance.weight_g()  # still swinging down from the overload
    clock.advance(30)
    with pytest.raises(DeviceError, match="underload"):
        await balance.read_weight()


async def test_cancelling_a_read_changes_nothing() -> None:
    balance, clock = await _stepped(_Balance)
    balance.sim_pan_load_g = 5.0
    balance.sim_balance_draft = True
    task = asyncio.ensure_future(balance.read_weight(timeout_s=600))
    await clock.run(100)
    await _cancelled(task)
    assert balance.sim_balance_tare_g == 0.0 and balance.sim_balance_zero_g == 0.0
    assert balance.sim_pan_load_g == 5.0
    assert (await balance.read_weight(stable_only=False))["weight_g"] == pytest.approx(5.0, abs=0.01)


async def test_the_swing_starts_when_the_load_changes_not_when_somebody_looks() -> None:
    # Two balances, loaded at the same moment; only one is watched while it settles.
    watched, watched_clock = await _make(_Balance)
    unwatched, unwatched_clock = await _make(_Balance)
    for balance in (watched, unwatched):
        balance.sim_pan_load_g = 10.0
    for _ in range(30):
        watched_clock.advance(1.0)
        await watched.weight_g()
        await watched.weight_stable()
    unwatched_clock.advance(30.0)
    assert await unwatched.weight_stable() is True  # 75 time constants after the load went on
    assert await unwatched.weight_g() == pytest.approx(10.0, abs=0.0005)
    assert await watched.weight_stable() is True
    # Looking does not restart the swing either: the noise-free cell value is the same on both.
    assert watched._sim_balance_load() == pytest.approx(unwatched._sim_balance_load(), abs=1e-12)
    # Setting the load it already has is not a change.
    unwatched.sim_pan_load_g = 10.0
    assert await unwatched.weight_stable() is True


async def test_a_load_added_while_a_reading_waits_restarts_the_wait() -> None:
    balance, clock = await _stepped(_Balance)
    balance.sim_pan_load_g = 10.0
    task = asyncio.ensure_future(balance.read_weight())
    await clock.run(2.0)  # still settling (it takes about 4.3 s)
    balance.sim_pan_load_g = 12.0  # more is added
    await clock.run(2.5)
    assert not task.done()  # the first load alone would have settled by now
    await clock.run(3.0)
    reading = await task
    assert reading == {"weight_g": pytest.approx(12.0, abs=0.0005), "is_stable": True}


async def test_balance_readings_are_deterministic() -> None:
    async def readings() -> list[float]:
        balance, clock = await _make(_Balance)
        balance.sim_pan_load_g = 1.5
        out = []
        for _ in range(10):
            clock.advance(0.3)
            out.append(await balance.weight_g())
        return out

    first = await readings()
    assert first == await readings()
    assert len(set(first)) > 5  # it moves, and it is noisy


# -- valve switching ---------------------------------------------------------------


async def test_valve_takes_the_shorter_way_round() -> None:
    valve, clock = await _make(_Valve)
    assert await valve.valve_position() == "waste"
    assert await valve.valve_positions() == ["waste", "sample", "reagent_a", "reagent_b", "buffer", "column"]
    await valve.set_valve_position("reagent_b")  # three ports either way
    assert clock.t == pytest.approx(3 * 0.15 + 0.1)
    assert await valve.valve_position() == "reagent_b"
    start = clock.t
    await valve.set_valve_position("reagent_b")  # already there: nothing happens
    assert clock.t == start
    await valve.set_valve_position("column")  # two ports forward
    assert clock.t - start == pytest.approx(2 * 0.15 + 0.1)
    await valve.set_valve_position("waste")  # one port across the end
    assert clock.t - start == pytest.approx(3 * 0.15 + 0.2)


async def test_valve_refuses_unknown_names() -> None:
    valve, _ = await _make(_Valve)
    with pytest.raises(InvalidParametersError, match="no position 'port_3'"):
        await valve.set_valve_position("port_3")
    with pytest.raises(InvalidParametersError):
        await valve.precheck("set_valve_position", {"position": "port_3"})
    assert await valve.valve_position() == "waste"


async def test_valve_position_unknown_while_turning_and_after_an_interrupted_move() -> None:
    valve, clock = await _stepped(_Valve)
    task = asyncio.ensure_future(valve.set_valve_position("reagent_b"))  # 0.55 s
    await clock.run(0.3)
    assert await valve.valve_position() is None
    await _cancelled(task)
    assert await valve.valve_position() is None  # stopped between ports: never guess
    assert valve.sim_valve_position is None
    await clock.run(10)
    assert await valve.valve_position() is None  # and it stays unknown until it is set again
    task = asyncio.ensure_future(valve.set_valve_position("sample"))
    await clock.run(0.9)
    assert not task.done()  # homing first: a full turn, 1.0 s
    await clock.run(0.2)
    await task
    assert await valve.valve_position() == "sample"


async def test_set_valve_position_returns_only_when_the_valve_has_arrived() -> None:
    # A timer that fires early (a coarse clock) must not make the command return early.
    valve, clock = await _make(_Valve, clock=_ManualClock(start=12345.678, factor=0.9))
    await valve.set_valve_position("reagent_b")
    assert await valve.valve_position() == "reagent_b"
    assert clock.t - 12345.678 >= 3 * 0.15 + 0.1 - 1e-6


async def test_valve_homes_from_an_unknown_position() -> None:
    valve, clock = await _make(_Valve)
    valve.sim_valve_position = None
    await valve.set_valve_position("sample")
    assert clock.t == pytest.approx(6 * 0.15 + 0.1)
    assert await valve.valve_position() == "sample"


async def test_valve_stop_leaves_it_or_returns_to_the_safe_position() -> None:
    valve, _ = await _make(_Valve)
    await valve.set_valve_position("column")
    await valve.stop()
    await valve.stop()
    assert await valve.valve_position() == "column"
    safe, clock = await _make(_Valve, valve_safe_position="waste")
    await safe.set_valve_position("column")
    start = clock.t
    await safe.stop()
    await safe.stop()
    assert clock.t == start  # a stop does not wait for the rotor
    assert await safe.valve_position() is None  # on its way
    clock.advance(0.15 + 0.1)
    assert await safe.valve_position() == "waste"


async def test_valve_stop_sends_a_turning_valve_to_its_safe_position() -> None:
    valve, clock = await _stepped(_Valve, valve_safe_position="waste")
    task = asyncio.ensure_future(valve.set_valve_position("reagent_b"))
    await clock.run(0.3)
    await valve.stop()  # arrives while the command still waits for the rotor
    await clock.run(0.5)
    with pytest.raises(
        CommandStoppedError, match="move to 'reagent_b' was stopped: the valve was sent to 'waste'"
    ):
        await task
    assert await valve.valve_position() is None  # from between two ports it homes: a full turn
    await clock.run(1.0)
    assert await valve.valve_position() == "waste"


async def test_valve_stop_halts_a_turning_rotor_and_stops_the_move() -> None:
    # Used directly, without a lab to cancel the command first: stop() must still halt the rotor
    # ("halt ... where it is"), not let it finish the move as if nothing had happened.
    valve, clock = await _stepped(_Valve)
    task = asyncio.ensure_future(valve.set_valve_position("reagent_b"))  # 0.55 s
    await clock.run(0.3)
    await valve.stop()
    await valve.stop()  # idempotent
    await clock.run(1.0)
    with pytest.raises(
        CommandStoppedError, match="stopped between ports before it reached 'reagent_b'"
    ) as caught:
        await task
    assert caught.value.code == "stopped"
    assert await valve.valve_position() is None  # between ports: never guess
    assert valve.sim_valve_position is None


def test_a_safe_position_the_valve_does_not_have_is_refused_at_construction() -> None:
    with pytest.raises(ConfigurationError, match="not a position of the valve"):
        _Valve("valve", options={"valve_safe_position": "wsate"})


# -- pumping -----------------------------------------------------------------------


async def test_metered_pumping_moves_the_volume_and_stops() -> None:
    pump, clock = await _make(_Pump)
    result = await pump.start_pumping(60.0, volume_ml=10.0)
    assert result == {"pumped_volume_ml": 10.0}
    assert clock.t == pytest.approx(10.0)
    assert await pump.pump_flow_rate_ml_min() == 0.0
    clock.advance(100)
    assert await pump.pumped_volume_ml() == 10.0  # keeps its value after stopping


async def test_timed_pumping_in_reverse() -> None:
    pump, clock = await _make(_Pump)
    result = await pump.start_pumping(30.0, direction="reverse", duration_s=20.0)
    assert result["pumped_volume_ml"] == pytest.approx(10.0)
    assert clock.t == pytest.approx(20.0)
    assert pump.sim_pump_direction == "reverse"


async def test_open_ended_pumping_runs_until_stopped() -> None:
    pump, clock = await _make(_Pump)
    assert await pump.start_pumping(30.0) == {"pumped_volume_ml": 0.0}
    assert clock.t == 0.0  # returns as soon as the pump runs
    clock.advance(30)
    assert await pump.pump_flow_rate_ml_min() == 30.0
    assert await pump.pumped_volume_ml() == pytest.approx(15.0)
    await pump.stop_pumping()
    await pump.stop_pumping()
    clock.advance(30)
    assert await pump.pump_flow_rate_ml_min() == 0.0
    assert await pump.pumped_volume_ml() == pytest.approx(15.0)
    await pump.start_pumping(10.0)  # a new run counts from zero
    assert await pump.pumped_volume_ml() == 0.0
    await pump.stop()
    assert await pump.pump_flow_rate_ml_min() == 0.0


async def test_pumping_refusals() -> None:
    pump, _ = await _make(_Pump, max_flow_rate_ml_min=200.0)
    with pytest.raises(InvalidParametersError, match="not both"):
        await pump.start_pumping(10.0, volume_ml=1.0, duration_s=5.0)
    with pytest.raises(InvalidParametersError, match="at most 200"):
        await pump.start_pumping(500.0)
    with pytest.raises(InvalidParametersError):
        await pump.precheck("start_pumping", {"flow_rate_ml_min": 500.0})
    assert await pump.pump_flow_rate_ml_min() == 0.0
    # Without the option the pump has no ceiling of its own: the device's limits are the limit.
    unlimited, _ = await _make(_Pump)
    assert (await unlimited.start_pumping(5000.0, duration_s=6.0))["pumped_volume_ml"] == 500.0


async def test_cancelling_metered_pumping_stops_the_pump_early() -> None:
    pump, clock = await _stepped(_Pump)
    task = asyncio.ensure_future(pump.start_pumping(60.0, volume_ml=60.0))  # 60 s
    await clock.run(20)
    assert await pump.pump_flow_rate_ml_min() == 60.0
    await _cancelled(task)
    assert await pump.pump_flow_rate_ml_min() == 0.0
    assert await pump.pumped_volume_ml() == pytest.approx(20.0)
    await clock.run(100)
    assert await pump.pumped_volume_ml() == pytest.approx(20.0)  # what it has moved stays moved


async def test_a_stop_from_elsewhere_ends_the_running_metered_command_as_stopped() -> None:
    pump, clock = await _stepped(_Pump)
    task = asyncio.ensure_future(pump.start_pumping(60.0, volume_ml=60.0))
    await clock.run(20)
    await pump.stop_pumping()
    await pump.stop()
    await clock.run(5)
    with pytest.raises(CommandStoppedError, match=r"stopped after 20\.000 ml of 60 ml") as caught:
        await task
    assert caught.value.code == "stopped"
    assert await pump.pump_flow_rate_ml_min() == 0.0
    assert await pump.pumped_volume_ml() == pytest.approx(20.0)


async def test_a_stop_after_the_run_has_ended_does_not_fail_the_command() -> None:
    # The pump stops by itself at its end time; the command that waits for it wakes 5 s late (a
    # loaded machine), and a stop arrives in between.  The whole volume was moved: say so.
    pump, clock = await _make(_Pump, clock=_ManualClock(extra=5.0))
    task = asyncio.ensure_future(pump.start_pumping(60.0, volume_ml=0.5))  # 0.5 s
    await asyncio.sleep(0)
    assert clock.t == 5.5 and pump.sim_pump_end_at == 0.5
    await pump.stop_pumping()
    assert await task == {"pumped_volume_ml": 0.5}


async def test_starting_again_replaces_the_run_and_stops_the_command_that_waited() -> None:
    pump, clock = await _stepped(_Pump)
    task = asyncio.ensure_future(pump.start_pumping(60.0, volume_ml=60.0))
    await clock.run(20)
    assert await pump.start_pumping(30.0, direction="reverse") == {"pumped_volume_ml": 0.0}
    await clock.run(10)
    with pytest.raises(CommandStoppedError, match="stopped by a new start") as caught:
        await task
    assert caught.value.code == "stopped"
    assert await pump.pump_flow_rate_ml_min() == 30.0  # the newer run is untouched
    assert await pump.pumped_volume_ml() == pytest.approx(5.0)
    await pump.stop()


# -- syringe pumping ---------------------------------------------------------------


async def test_syringe_strokes_take_their_time_and_track_the_level() -> None:
    syringe, clock = await _make(_Syringe)
    assert await syringe.syringe_volume_ml() == 5.0
    assert await syringe.syringe_contents_ml() == 0.0
    assert await syringe.withdraw(2.0, 12.0) == {"syringe_contents_ml": 2.0}
    assert clock.t == pytest.approx(10.0)
    assert (await syringe.infuse(0.5, 6.0))["syringe_contents_ml"] == 1.5
    assert clock.t == pytest.approx(15.0)


async def test_syringe_refuses_strokes_that_do_not_fit() -> None:
    syringe, _ = await _make(_Syringe, syringe_start_ml=2.0, syringe_max_flow_ml_min=50.0)
    with pytest.raises(InvalidParametersError, match="does not fit"):
        await syringe.withdraw(3.5, 10.0)
    with pytest.raises(InvalidParametersError, match="holds 2"):
        await syringe.infuse(2.5, 10.0)
    with pytest.raises(InvalidParametersError, match="at most 50"):
        await syringe.infuse(1.0, 100.0)
    with pytest.raises(InvalidParametersError):
        await syringe.precheck("withdraw", {"volume_ml": 3.5, "flow_rate_ml_min": 10.0})
    assert await syringe.syringe_contents_ml() == 2.0
    await syringe.withdraw(3.0, 50.0)  # exactly fills it
    assert await syringe.syringe_contents_ml() == 5.0


async def test_unknown_level_stall_and_homing() -> None:
    syringe, clock = await _make(_Syringe, syringe_start_ml=None)
    syringe.sim_syringe_level_ml = 4.0  # what is really in it, unknown to the pump
    assert await syringe.syringe_contents_ml() is None
    with pytest.raises(InvalidParametersError):
        await syringe.withdraw(6.0, 10.0)  # more than the capacity: refused even now
    with pytest.raises(DeviceError, match="stalled") as caught:
        await syringe.withdraw(2.0, 6.0)  # runs into the end stop after 1 ml
    assert caught.value.device_code == "STALL"
    assert clock.t == pytest.approx(10.0)
    assert syringe.sim_syringe_level_ml == pytest.approx(5.0)
    assert await syringe.syringe_contents_ml() is None
    await syringe.home_syringe()  # expels 5 ml at 25 ml/min
    assert clock.t == pytest.approx(22.0)
    assert await syringe.syringe_contents_ml() == 0.0


async def test_blocked_outlet_stalls_the_infuse() -> None:
    syringe, _ = await _make(_Syringe, syringe_start_ml=3.0)
    syringe.sim_syringe_blocked = True
    with pytest.raises(DeviceError, match="stalled"):
        await syringe.infuse(2.0, 10.0)
    assert await syringe.syringe_contents_ml() is None


async def test_cancelling_a_withdraw_keeps_what_was_drawn() -> None:
    syringe, clock = await _stepped(_Syringe)
    task = asyncio.ensure_future(syringe.withdraw(4.0, 4.0))  # 60 s
    await clock.run(15)
    await _cancelled(task)
    assert await syringe.syringe_contents_ml() == pytest.approx(1.0)
    await clock.run(100)
    assert await syringe.syringe_contents_ml() == pytest.approx(1.0)
    await syringe.precheck("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 4.0})  # the pump still knows


async def test_cancelling_homing_stops_part_way_and_keeps_the_level_as_it_was_known() -> None:
    syringe, clock = await _stepped(_Syringe, syringe_start_ml=5.0)
    task = asyncio.ensure_future(syringe.home_syringe())  # 5 ml at 25 ml/min: 12 s
    await clock.run(6)
    await _cancelled(task)
    assert await syringe.syringe_contents_ml() == pytest.approx(2.5)


async def test_stop_halts_a_running_stroke_and_is_idempotent() -> None:
    syringe, clock = await _stepped(_Syringe)
    task = asyncio.ensure_future(syringe.withdraw(4.0, 4.0))
    await clock.run(15)
    await syringe.stop_syringe()
    await clock.run(5)
    with pytest.raises(CommandStoppedError, match=r"withdraw was stopped after 1\.000 ml of 4 ml") as caught:
        await task
    assert caught.value.code == "stopped"
    assert await syringe.syringe_contents_ml() == pytest.approx(1.0)
    await syringe.stop_syringe()
    await syringe.stop()
    await clock.run(100)
    assert await syringe.syringe_contents_ml() == pytest.approx(1.0)  # the syringe keeps what it holds


async def test_a_stop_after_the_stroke_has_ended_does_not_fail_it() -> None:
    syringe, clock = await _make(_Syringe, clock=_ManualClock(extra=5.0))  # every wake-up 5 s late
    task = asyncio.ensure_future(syringe.withdraw(0.5, 30.0))  # 1 s
    await asyncio.sleep(0)
    assert clock.t > 6.0 and syringe.sim_syringe_end_at == 1.0
    await syringe.stop_syringe()
    assert await task == {"syringe_contents_ml": 0.5}


async def test_idle_time_between_strokes_moves_nothing() -> None:
    syringe, clock = await _make(_Syringe)
    await syringe.withdraw(1.0, 6.0)
    clock.advance(1000)  # the pump sits idle
    assert await syringe.syringe_contents_ml() == 1.0
    task = asyncio.ensure_future(syringe.withdraw(1.0, 6.0))  # 10 s, in ticks of 1 s
    await asyncio.sleep(0)
    assert await syringe.syringe_contents_ml() == pytest.approx(1.1)  # one tick into the stroke, not 100 ml
    assert await task == {"syringe_contents_ml": 2.0}


@pytest.mark.parametrize("rate", [7.0, 13.0, 19.0, 37.0])
async def test_a_completed_stroke_moves_exactly_its_volume_late_in_a_long_session(rate: float) -> None:
    # At 3e8 simulated seconds a float resolves 60 ns: level = rate * time would be off by more
    # than the pump's tolerance, and the infuse of "everything" would stall against the end stop.
    syringe, _ = await _make(_Syringe, clock=_ManualClock(start=3.0e8))
    await syringe.withdraw(2.0, rate)
    assert syringe.sim_syringe_level_ml == 2.0
    assert await syringe.infuse(2.0, rate) == {"syringe_contents_ml": 0.0}
    assert syringe.sim_syringe_level_ml == 0.0


async def test_syringe_reports_progress_up_to_the_end(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[float | None] = []
    monkeypatch.setattr(
        "labmux.sim.syringe_pumping.report_progress",
        lambda fraction=None, message=None: seen.append(fraction),
    )
    syringe, _ = await _make(_Syringe)
    await syringe.withdraw(4.0, 48.0)  # 5 s, a report every second
    assert seen == pytest.approx([0.2, 0.4, 0.6, 0.8, 1.0], abs=1e-6)


# -- bulk dispensing ---------------------------------------------------------------


async def test_priming_fills_the_line_and_dispensing_needs_it() -> None:
    dispenser, clock = await _make(_Dispenser, dispenser_channel_count=1)
    assert await dispenser.dispenser_primed() is False
    with pytest.raises(InterlockError, match="not primed"):
        await dispenser.dispense_plate(50.0, 96)
    with pytest.raises(InterlockError):
        await dispenser.precheck(
            "dispense_plate", {"volume_ul": 50.0, "plate_format": 96, "channel_index": 1}
        )
    await dispenser.prime_dispenser(3000.0)  # less than the tubing holds
    assert clock.t == pytest.approx(3.0)
    assert dispenser.sim_dispenser_fill_ul == [3000.0]
    assert await dispenser.dispenser_primed() is False
    await dispenser.prime_dispenser(3000.0)
    assert await dispenser.dispenser_primed() is True
    assert dispenser.sim_dispenser_reagent_used_ul == [6000.0]


async def test_dispense_plate_fills_the_chosen_columns() -> None:
    dispenser, clock = await _make(_Dispenser)
    await dispenser.prime_dispenser(5000.0, channel_index=2)
    assert await dispenser.dispenser_primed() is False  # lines 1, 3 and 4 are not
    start = clock.t
    await dispenser.dispense_plate(50.0, 96, columns=[1, 3], channel_index=2)
    assert clock.t - start == pytest.approx(2 * (0.2 + 50 / 250))
    assert dispenser.sim_dispenser_wells_ul == {f"{r}{c}": 50.0 for c in (1, 3) for r in "ABCDEFGH"}
    dispenser.sim_dispenser_wells_ul.clear()
    await dispenser.dispense_plate(5.0, 384, channel_index=2)  # 16 rows: two passes of 8 nozzles
    assert len(dispenser.sim_dispenser_wells_ul) == 384


async def test_dispense_refusals() -> None:
    dispenser, _ = await _make(_Dispenser)
    await dispenser.prime_dispenser(5000.0)
    with pytest.raises(InvalidParametersError, match="no column 13"):
        await dispenser.dispense_plate(50.0, 96, columns=[1, 13])
    with pytest.raises(InvalidParametersError, match="does not fit"):
        await dispenser.dispense_plate(2500.0, 96)  # more than even a deep-well plate takes
    with pytest.raises(InvalidParametersError, match="not a plate format"):
        await dispenser.dispense_plate(50.0, 100)  # called directly, past the schema: no KeyError
    with pytest.raises(InvalidParametersError, match="no column 0"):
        await dispenser.dispense_plate(50.0, 96, columns=[0])
    with pytest.raises(InvalidParametersError, match="no line 5"):
        await dispenser.dispense_plate(50.0, 96, channel_index=5)
    with pytest.raises(InvalidParametersError, match="no line 5"):
        await dispenser.precheck("purge_dispenser", {"channel_index": 5})
    assert dispenser.sim_dispenser_wells_ul == {}


async def test_purging_unprimes_the_line_even_when_cut_short() -> None:
    dispenser, clock = await _make(_Dispenser, dispenser_channel_count=1)
    await dispenser.prime_dispenser(6000.0)
    start = clock.t
    await dispenser.purge_dispenser()
    assert clock.t - start == pytest.approx(5.0)
    assert dispenser.sim_dispenser_fill_ul == [0.0]
    assert dispenser.sim_dispenser_reagent_used_ul == [
        1000.0
    ]  # the tubing's contents went back to the bottle
    assert await dispenser.dispenser_primed() is False

    live, stepped = await _stepped(_Dispenser, dispenser_channel_count=1, dispenser_prime_rate_ul_s=50.0)
    live.sim_dispenser_fill_ul, live.sim_dispenser_primed = [5000.0], [True]
    task = asyncio.ensure_future(live.purge_dispenser())  # 100 s
    await stepped.run(30)
    await _cancelled(task)
    assert live.sim_dispenser_fill_ul[0] == pytest.approx(3500.0)
    assert await live.dispenser_primed() is False
    await stepped.run(100)
    assert live.sim_dispenser_fill_ul[0] == pytest.approx(3500.0)
    with pytest.raises(InterlockError, match="not primed"):
        await live.precheck("dispense_plate", {"volume_ul": 50.0, "plate_format": 96})


async def test_cancelling_a_dispense_leaves_the_plate_partly_filled() -> None:
    dispenser, clock = await _stepped(_Dispenser)
    dispenser.sim_dispenser_fill_ul[0], dispenser.sim_dispenser_primed[0] = 5000.0, True
    task = asyncio.ensure_future(dispenser.dispense_plate(100.0, 96))  # 12 columns of 0.6 s
    await clock.run(1.5)
    await _cancelled(task)
    filled = dict(dispenser.sim_dispenser_wells_ul)
    assert filled == {f"{r}{c}": 100.0 for c in (1, 2) for r in "ABCDEFGH"}  # whole columns only
    assert dispenser.sim_dispenser_reagent_used_ul[0] == pytest.approx(16 * 100.0)
    await clock.run(100)
    assert (
        dispenser.sim_dispenser_wells_ul == filled
    )  # what is in the wells stays there, and nothing is added
    assert dispenser.sim_dispenser_head_busy is False


async def test_a_stop_interrupts_dispensing_between_columns() -> None:
    dispenser, clock = await _stepped(_Dispenser)
    dispenser.sim_dispenser_fill_ul[0], dispenser.sim_dispenser_primed[0] = 5000.0, True
    task = asyncio.ensure_future(dispenser.dispense_plate(100.0, 96))
    await clock.run(1.5)
    await dispenser.stop()
    await clock.run(1.0)
    with pytest.raises(CommandStoppedError, match="stopped after 2 of 12 column") as caught:
        await task
    assert caught.value.code == "stopped"
    assert len(dispenser.sim_dispenser_wells_ul) == 16


async def test_a_stop_interrupts_priming() -> None:
    dispenser, clock = await _stepped(_Dispenser, dispenser_prime_rate_ul_s=50.0)
    task = asyncio.ensure_future(dispenser.prime_dispenser(5000.0))  # 100 s
    await clock.run(30)
    await dispenser.stop_dispensing()
    await dispenser.stop_dispensing()
    await clock.run(5)
    with pytest.raises(CommandStoppedError, match="stopped part-way; its tubing holds 1500 of") as caught:
        await task
    assert caught.value.code == "stopped"
    assert dispenser.sim_dispenser_fill_ul[0] == pytest.approx(1500.0)
    await clock.run(100)
    assert dispenser.sim_dispenser_fill_ul[0] == pytest.approx(1500.0)
    assert dispenser.sim_dispenser_primed[0] is False


async def test_a_stop_after_priming_has_ended_does_not_fail_it() -> None:
    dispenser, clock = await _make(_Dispenser, clock=_ManualClock(extra=5.0), dispenser_channel_count=1)
    task = asyncio.ensure_future(dispenser.prime_dispenser(5000.0))  # 5 s; every wake-up 5 s late
    for _ in range(5):
        await asyncio.sleep(0)
    assert clock.t > 5.0 and not task.done()
    await dispenser.stop_dispensing()
    await task
    assert await dispenser.dispenser_primed() is True


async def test_idle_time_before_priming_pumps_nothing() -> None:
    dispenser, clock = await _make(_Dispenser, dispenser_channel_count=1)
    clock.advance(100)  # switched on, then left alone for a while
    await dispenser.prime_dispenser(1000.0)  # a fifth of the tubing
    assert dispenser.sim_dispenser_fill_ul == [1000.0]
    assert dispenser.sim_dispenser_reagent_used_ul == [1000.0]
    assert await dispenser.dispenser_primed() is False


async def test_priming_exactly_the_tubing_volume_primes_late_in_a_long_session() -> None:
    dispenser, _ = await _make(
        _Dispenser,
        clock=_ManualClock(start=3.0e8),
        dispenser_channel_count=1,
        dispenser_prime_rate_ul_s=700.0,
    )
    await dispenser.prime_dispenser(5000.0)
    assert dispenser.sim_dispenser_fill_ul == [5000.0]
    assert await dispenser.dispenser_primed() is True
    await dispenser.dispense_plate(50.0, 96, columns=[1])


async def test_reagent_is_accounted_for() -> None:
    dispenser, _ = await _make(_Dispenser, dispenser_channel_count=2)
    await dispenser.prime_dispenser(6500.0, channel_index=2)  # 5000 into the tubing, 1500 into the trough
    await dispenser.dispense_plate(1000.0, 96, columns=[1, 2], channel_index=2)  # a deep-well plate
    assert sum(dispenser.sim_dispenser_wells_ul.values()) == pytest.approx(16 * 1000.0)
    assert dispenser.sim_dispenser_reagent_used_ul == [0.0, pytest.approx(6500.0 + 16_000.0)]
    await dispenser.purge_dispenser(channel_index=2)
    assert dispenser.sim_dispenser_reagent_used_ul[1] == pytest.approx(1500.0 + 16_000.0)  # trough + wells
    assert dispenser.sim_dispenser_fill_ul == [0.0, 0.0]


# -- liquid handling ---------------------------------------------------------------


async def test_deck_declarations() -> None:
    robot, clock = await _make(_Robot)
    assert await robot.deck_slots() == [str(i) for i in range(1, 12)]
    assert await robot.deck() == []
    assert "tiprack_96_300ul" in await robot.labware_types()
    assert await robot.pipette_channel_count() == 1
    await robot.load_labware("1", "tiprack_96_300ul")
    await robot.load_labware("2", "plate_96_flat_360ul", "assay-17")
    await robot.load_labware("2", "plate_96_flat_360ul", "assay-17")  # idempotent
    assert clock.t == 0.0  # nothing moves
    assert await robot.deck() == [
        {"slot": "1", "labware_type": "tiprack_96_300ul", "labware_id": None},
        {"slot": "2", "labware_type": "plate_96_flat_360ul", "labware_id": "assay-17"},
    ]
    with pytest.raises(InvalidParametersError, match="already declared"):
        await robot.load_labware("2", "plate_384_flat_112ul")
    with pytest.raises(InvalidParametersError, match="unknown labware type"):
        await robot.load_labware("3", "beaker")
    with pytest.raises(InvalidParametersError, match="no slot '12'"):
        await robot.precheck("load_labware", {"slot": "12", "labware_type": "tiprack_96_300ul"})
    await robot.remove_labware("2")
    await robot.remove_labware("2")
    assert [entry["slot"] for entry in await robot.deck()] == ["1"]


async def test_tips_are_taken_in_order_and_needed_for_pipetting() -> None:
    robot, clock = await _make(_Robot)
    await robot.load_labware("1", "tiprack_96_300ul")
    await robot.load_labware("2", "plate_96_flat_360ul")
    with pytest.raises(InterlockError, match="no tips"):
        await robot.aspirate("2", ["A1"], 50.0)
    await robot.pick_up_tips("1")
    assert clock.t == pytest.approx(3.0)
    assert await robot.tips_attached() is True
    assert robot.sim_pipette_tips_used["1"] == {"A1"}
    with pytest.raises(InterlockError, match="already on"):
        await robot.pick_up_tips("1")
    with pytest.raises(InterlockError):
        await robot.precheck("pick_up_tips", {"slot": "1"})
    await robot.drop_tips()
    await robot.drop_tips()  # nothing on the head: nothing happens
    await robot.pick_up_tips("1")
    assert robot.sim_pipette_tips_used["1"] == {"A1", "B1"}  # down the column
    await robot.drop_tips("1")  # back where it came from
    assert robot.sim_pipette_tips_used["1"] == {"A1"}
    assert robot.sim_pipette_tips_returned["1"] == {"B1"}
    with pytest.raises(InvalidParametersError, match="no tip at A1"):
        await robot.pick_up_tips("1", ["A1"])
    with pytest.raises(InvalidParametersError, match="cannot be used to pick up tips"):
        await robot.pick_up_tips("2")


async def test_aspirate_and_dispense_move_liquid() -> None:
    robot, clock = await _make(_Robot)
    await robot.load_labware("1", "tiprack_96_300ul")
    await robot.load_labware("2", "plate_96_flat_360ul")
    await robot.pick_up_tips("1")
    start = clock.t
    await robot.aspirate("2", ["A1"], 100.0, flow_rate_ul_s=50.0)
    assert clock.t - start == pytest.approx(1.0 + 2.0)  # a move, then the stroke
    assert robot.sim_pipette_tips == [100.0]
    with pytest.raises(InvalidParametersError, match="does not fit"):
        await robot.aspirate("2", ["A1"], 250.0)
    with pytest.raises(InvalidParametersError, match="one well per tip"):
        await robot.aspirate("2", ["A1", "A2"], 10.0)
    with pytest.raises(InvalidParametersError, match="has no well A13"):
        await robot.aspirate("2", ["A13"], 10.0)
    with pytest.raises(InvalidParametersError, match="cannot be dispensed"):
        await robot.dispense("2", ["B1"], 150.0)
    await robot.dispense("2", ["B1"], 60.0)
    await robot.dispense("2", ["B2"], 30.0, blow_out=True)  # pushes out the rest as well
    assert robot.sim_pipette_tips == [0.0]
    assert robot.sim_pipette_well_change_ul["2"] == {"A1": -100.0, "B1": 60.0, "B2": 40.0}


async def test_transfer_handles_tips_and_splits_large_volumes() -> None:
    robot, _ = await _make(_Robot)
    await robot.load_labware("1", "tiprack_96_300ul")
    await robot.load_labware("2", "plate_96_deepwell_2000ul")
    result = await robot.transfer("2", ["A1"], "2", ["B1", "B2", "B3"], 500.0, mix_after_count=2)
    assert result == {"transfer_count": 3, "tips_used_count": 3}
    assert await robot.tips_attached() is False
    changes = robot.sim_pipette_well_change_ul["2"]
    assert changes["A1"] == pytest.approx(-1500.0)
    assert [changes[w] for w in ("B1", "B2", "B3")] == pytest.approx([500.0] * 3)
    once = await robot.transfer("2", ["A2", "A3"], "2", ["C2", "C3"], 10.0, new_tip="once")
    assert once == {"transfer_count": 2, "tips_used_count": 1}
    assert len(robot.sim_pipette_tips_used["1"]) == 4
    with pytest.raises(InterlockError, match="needs tips"):
        await robot.transfer("2", ["A1"], "2", ["D1"], 10.0, new_tip="never")
    with pytest.raises(InvalidParametersError, match="cannot be paired"):
        await robot.transfer("2", ["A1", "A2"], "2", ["D1", "D2", "D3"], 10.0)


async def test_multichannel_head_takes_a_column_of_tips() -> None:
    robot, _ = await _make(_Robot, pipette_channel_count=8)
    await robot.load_labware("1", "tiprack_96_300ul")
    await robot.load_labware("2", "plate_96_flat_360ul")
    with pytest.raises(InvalidParametersError, match="more than once"):
        await robot.pick_up_tips("1", ["C1", "C1"])
    await robot.pick_up_tips("1")
    assert robot.sim_pipette_tips_used["1"] == {f"{r}1" for r in "ABCDEFGH"}
    column = [f"{r}1" for r in "ABCDEFGH"]
    await robot.aspirate("2", column, 20.0)
    await robot.dispense("2", [f"{r}2" for r in "ABCDEFGH"], 20.0)
    await robot.drop_tips()
    result = await robot.transfer("2", ["A1"], "2", [f"{r}3" for r in "ABCDEFGH"] + ["A4"], 10.0)
    assert result == {"transfer_count": 9, "tips_used_count": 9}


async def test_a_returned_tip_is_never_handed_out_as_a_fresh_one() -> None:
    robot, _ = await _make(_Robot)
    await robot.load_labware("1", "tiprack_96_300ul")
    await robot.load_labware("2", "plate_96_flat_360ul")
    await robot.pick_up_tips("1")  # A1
    await robot.aspirate("2", ["A1"], 50.0)
    await robot.dispense("2", ["B1"], 50.0)
    await robot.drop_tips("1")  # the used tip goes back to A1
    await robot.pick_up_tips("1")  # "the next unused tips"
    assert robot.sim_pipette_tip_origin == ("1", ["B1"])
    await robot.drop_tips()
    result = await robot.transfer("2", ["A1"], "2", ["C1", "C2"], 10.0)
    assert result == {"transfer_count": 2, "tips_used_count": 2}
    assert robot.sim_pipette_tips_used["1"] == {"B1", "C1", "D1"}  # A1 was left alone
    assert robot.sim_pipette_tips_returned["1"] == {"A1"}
    # Only the 92 untouched tips count as fresh.
    with pytest.raises(InvalidParametersError, match="fresh tip"):
        await robot.precheck(
            "transfer",
            {
                "source_slot": "2",
                "source_wells": ["A1"],
                "dest_slot": "2",
                "dest_wells": plate_wells(96)[:93],
                "volume_ul": 10.0,
                "new_tip": "always",
            },
        )
    await robot.pick_up_tips("1", ["A1"])  # asked for by position: the caller knows what it is
    assert robot.sim_pipette_tips_returned["1"] == set()
    await robot.drop_tips("1", ["A1"])
    await robot.load_labware("3", "tiprack_96_300ul")
    await robot.remove_labware("1")  # a rack taken away takes its history with it
    await robot.load_labware("1", "tiprack_96_300ul")
    assert "1" not in robot.sim_pipette_tips_returned and "1" not in robot.sim_pipette_tips_used


async def test_tips_cannot_go_back_to_a_rack_that_has_been_replaced() -> None:
    robot, _ = await _make(_Robot)
    await robot.load_labware("1", "tiprack_96_300ul")
    await robot.pick_up_tips("1")
    await robot.remove_labware("1")
    await robot.load_labware("1", "tiprack_96_300ul")  # a full rack: A1 holds a fresh tip again
    with pytest.raises(InvalidParametersError, match="did not come from slot '1'"):
        await robot.drop_tips("1")
    with pytest.raises(InvalidParametersError, match="still hold a tip"):
        await robot.drop_tips("1", ["A1"])
    await robot.drop_tips()


async def test_transfer_is_refused_before_it_moves_if_no_rack_can_supply_a_set_of_tips() -> None:
    robot, clock = await _make(_Robot, pipette_channel_count=8)
    await robot.load_labware("1", "tiprack_96_300ul")
    await robot.load_labware("3", "tiprack_96_300ul")
    await robot.load_labware("2", "plate_96_flat_360ul")
    for slot in ("1", "3"):  # four tips left in each rack: eight in all, but no set of eight
        robot.sim_pipette_tips_used[slot] = set(plate_wells(96)) - {"A12", "B12", "C12", "D12"}
    dests = [f"{row}2" for row in "ABCDEFGH"]
    params = {
        "source_slot": "2",
        "source_wells": ["A1"],
        "dest_slot": "2",
        "dest_wells": dests,
        "volume_ul": 10.0,
    }
    with pytest.raises(InvalidParametersError, match="from one rack"):
        await robot.precheck("transfer", params)
    with pytest.raises(InvalidParametersError, match="from one rack"):
        await robot.transfer("2", ["A1"], "2", dests, 10.0)
    assert clock.t == 0.0 and "2" not in robot.sim_pipette_well_change_ul
    # Four wells at a time is possible: one set from each rack.
    result = await robot.transfer("2", ["A1"], "2", dests[:4], 10.0)
    assert result == {"transfer_count": 4, "tips_used_count": 4}


def _fullest_tip(robot: _Robot) -> list[float]:
    """Record, at every step of every stroke, how full the fullest tip is (as a fraction of a tip)."""
    seen: list[float] = [0.0]
    advance = robot._sim_pipette_advance_stroke

    def spy(complete: bool = False) -> None:
        advance(complete)
        if robot.sim_pipette_tips:
            seen[0] = max(seen[0], max(robot.sim_pipette_tips) / robot.sim_pipette_tip_ul)

    robot._sim_pipette_advance_stroke = spy  # type: ignore[method-assign]
    return seen


async def test_transfer_takes_the_smallest_tips_that_hold_the_volume() -> None:
    robot, _ = await _make(_Robot)
    for slot, labware in (("1", "tiprack_96_300ul"), ("2", "tiprack_96_20ul"), ("4", "tiprack_96_20ul")):
        await robot.load_labware(slot, labware)
    await robot.load_labware("3", "plate_96_flat_360ul")

    async def rack_for(volume_ul: float) -> str:
        before = {slot: set(used) for slot, used in robot.sim_pipette_tips_used.items()}
        await robot.transfer("3", ["A1"], "3", ["B1"], volume_ul)
        (slot,) = [s for s, used in robot.sim_pipette_tips_used.items() if used != before.get(s, set())]
        return slot

    assert await rack_for(5.0) == "2"  # the smallest tips that hold it; of two such racks, the lower slot
    assert await rack_for(20.0) == "2"
    assert await rack_for(150.0) == "1"
    assert await rack_for(340.0) == "1"  # no tip holds it in one stroke: the tips that need the fewest
    robot.sim_pipette_tips_used["2"] = set(plate_wells(96))  # the rack of small tips is empty
    assert await rack_for(5.0) == "4"


async def test_transfer_never_overfills_a_tip() -> None:
    # The first rack has one 300 uL tip left; the next tips come from a rack of 20 uL tips.
    robot, _ = await _make(_Robot)
    await robot.load_labware("1", "tiprack_96_300ul")
    await robot.load_labware("3", "tiprack_96_20ul")
    await robot.load_labware("2", "plate_96_flat_360ul")
    robot.sim_pipette_tips_used["1"] = set(plate_wells(96)) - {"H12"}
    fullest = _fullest_tip(robot)
    result = await robot.transfer("2", ["A1"], "2", ["B1", "B2"], 200.0)
    assert result == {"transfer_count": 2, "tips_used_count": 2}
    assert fullest[0] <= 1.0 + 1e-9
    assert [robot.sim_pipette_well_change_ul["2"][w] for w in ("A1", "B1", "B2")] == pytest.approx(
        [-400.0, 200.0, 200.0]
    )

    # Tips that already hold liquid have less room: the strokes are sized for what is left.
    robot, _ = await _make(_Robot)
    await robot.load_labware("1", "tiprack_96_300ul")
    await robot.load_labware("2", "plate_96_flat_360ul")
    await robot.pick_up_tips("1")
    await robot.aspirate("2", ["A1"], 250.0)
    fullest = _fullest_tip(robot)
    result = await robot.transfer("2", ["A2"], "2", ["B1"], 300.0, new_tip="never", mix_after_count=1)
    assert result == {"transfer_count": 1, "tips_used_count": 0}
    assert fullest[0] <= 1.0 + 1e-9
    assert robot.sim_pipette_tips == [pytest.approx(250.0)]  # what was in the tips is still there
    assert robot.sim_pipette_well_change_ul["2"]["B1"] == pytest.approx(300.0)
    await robot.aspirate("2", ["A1"], 50.0)  # now they are full
    with pytest.raises(InvalidParametersError, match="tips on the head are full"):
        await robot.transfer("2", ["A2"], "2", ["B2"], 10.0, new_tip="never")


async def test_liquid_is_conserved() -> None:
    robot, _ = await _make(_Robot, pipette_channel_count=8)
    await robot.load_labware("1", "tiprack_96_300ul")
    await robot.load_labware("2", "plate_96_deepwell_2000ul")
    await robot.load_labware("3", "plate_96_flat_360ul")
    await robot.transfer("2", ["A1"], "3", plate_wells(96)[:20], 333.0, mix_after_count=1)
    await robot.pick_up_tips("1")
    await robot.aspirate("2", [f"{row}3" for row in "ABCDEFGH"], 123.4)
    await robot.dispense("3", [f"{row}5" for row in "ABCDEFGH"], 23.4)
    moved = sum(sum(wells.values()) for wells in robot.sim_pipette_well_change_ul.values())
    assert moved + sum(robot.sim_pipette_tips) == pytest.approx(0.0, abs=1e-6)
    assert robot.sim_pipette_tips == [pytest.approx(100.0)] * 8


async def test_cancelling_a_transfer_finishes_the_transfer_under_way() -> None:
    robot, clock = await _stepped(_Robot)
    await robot.load_labware("1", "tiprack_96_300ul")
    await robot.load_labware("2", "plate_96_flat_360ul")
    dests = ["B1", "B2", "B3", "B4", "B5", "B6"]
    task = asyncio.ensure_future(robot.transfer("2", ["A1"], "2", dests, 50.0))  # 9 s each
    await clock.run(9 + 4.25)  # the second transfer has aspirated half its volume
    assert robot.sim_pipette_well_change_ul["2"]["B1"] == pytest.approx(50.0)
    task.cancel()
    await clock.run(1.0)
    assert not task.done()  # "cancelling stops between two transfers": this one is being finished
    await clock.run(5.0)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert clock.t < 27  # it gave way when the second transfer was done (18 s), not after a third
    changes = robot.sim_pipette_well_change_ul["2"]
    assert [changes.get(w, 0.0) for w in dests] == pytest.approx([50.0, 50.0, 0.0, 0.0, 0.0, 0.0])
    assert changes["A1"] == pytest.approx(-100.0)
    assert await robot.tips_attached() is False  # 'always': the finished transfer dropped its tips
    await clock.run(100)
    assert (
        robot.sim_pipette_well_change_ul["2"] == changes
    )  # what has been moved stays moved; nothing more moves


async def test_a_stop_ends_a_cancelled_transfer_at_once() -> None:
    # The lab stops the device after cancelling; the transfer being finished must give way to that.
    robot, clock = await _stepped(_Robot)
    await robot.load_labware("1", "tiprack_96_300ul")
    await robot.load_labware("2", "plate_96_flat_360ul")
    task = asyncio.ensure_future(robot.transfer("2", ["A1"], "2", ["B1", "B2"], 50.0, new_tip="once"))
    await clock.run(4.25)  # tips on (3 s), moved to A1 (1 s), 25 uL aspirated
    task.cancel()
    await robot.stop()
    await clock.run(1.0)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert robot.sim_pipette_tips == [pytest.approx(25.0)]  # liquid already in the tips stays there
    assert robot.sim_pipette_well_change_ul["2"] == {"A1": pytest.approx(-25.0)}
    assert await robot.tips_attached() is True


async def test_cancelling_a_stroke_leaves_what_it_had_moved() -> None:
    robot, clock = await _stepped(_Robot)
    await robot.load_labware("1", "tiprack_96_300ul")
    await robot.load_labware("2", "plate_96_flat_360ul")
    pick = asyncio.ensure_future(robot.pick_up_tips("1"))
    await clock.run(1.5)
    await _cancelled(pick)  # interrupted before the tips were on
    assert await robot.tips_attached() is False and "1" not in robot.sim_pipette_tips_used
    pick = asyncio.ensure_future(robot.pick_up_tips("1"))
    await clock.run(3.0)
    await pick
    task = asyncio.ensure_future(robot.aspirate("2", ["A1"], 200.0, flow_rate_ul_s=2.0))  # 1 s + 100 s
    await clock.run(1 + 30)
    await _cancelled(task)
    assert robot.sim_pipette_tips == [pytest.approx(60.0)]
    assert robot.sim_pipette_well_change_ul["2"]["A1"] == pytest.approx(-60.0)
    await clock.run(100)
    assert robot.sim_pipette_tips == [pytest.approx(60.0)]


async def test_stop_pipetting_halts_a_stroke_and_keeps_the_liquid_in_the_tips() -> None:
    robot, clock = await _stepped(_Robot, pipette_move_s=0.0)
    await robot.load_labware("1", "tiprack_96_300ul")
    await robot.load_labware("2", "plate_96_flat_360ul")
    pick = asyncio.ensure_future(robot.pick_up_tips("1"))
    await clock.run(2.0)
    await pick
    task = asyncio.ensure_future(robot.aspirate("2", ["A1"], 200.0, flow_rate_ul_s=2.0))  # 100 s
    await clock.run(40)
    await robot.stop_pipetting()
    await clock.run(100)
    with pytest.raises(
        CommandStoppedError, match=r"aspirate in slot 2 was stopped after 80\.0 of 200 uL"
    ) as caught:
        await task
    assert caught.value.code == "stopped"
    assert robot.sim_pipette_tips == [pytest.approx(80.0)]
    assert robot.sim_pipette_well_change_ul["2"]["A1"] == pytest.approx(-80.0)
    await robot.stop_pipetting()
    await robot.stop()
    await clock.run(100)
    assert robot.sim_pipette_tips == [pytest.approx(80.0)]
    assert await robot.tips_attached() is True


async def test_a_transfer_stopped_from_elsewhere_says_how_many_wells_it_had_done() -> None:
    robot, clock = await _stepped(_Robot)
    await robot.load_labware("1", "tiprack_96_300ul")
    await robot.load_labware("2", "plate_96_flat_360ul")
    task = asyncio.ensure_future(robot.transfer("2", ["A1"], "2", ["B1", "B2", "B3"], 50.0))
    await clock.run(10.5)  # one well takes 9.5 s: tips, two strokes, drop
    await robot.stop_pipetting()
    await clock.run(5)
    with pytest.raises(CommandStoppedError, match="transfer was stopped after 1 of 3 well") as caught:
        await task
    assert caught.value.code == "stopped"
    assert caught.value.hint


# -- time: closed form, whatever the timers do --------------------------------------


async def _a_day_at_the_bench(clock: _ManualClock) -> dict[str, Any]:
    """Run one process of every model on ``clock`` and return what came of it."""
    pump, _ = await _make(_Pump, clock=clock)
    syringe, _ = await _make(_Syringe, clock=clock)
    dispenser, _ = await _make(_Dispenser, clock=clock, dispenser_channel_count=1)
    valve, _ = await _make(_Valve, clock=clock)
    robot, _ = await _make(_Robot, clock=clock)
    balance, _ = await _make(_Balance, clock=clock)
    out: dict[str, Any] = {"metered": await pump.start_pumping(90.0, volume_ml=7.5)}
    out["timed"] = await pump.start_pumping(90.0, direction="reverse", duration_s=3.0)
    out["withdraw"] = await syringe.withdraw(3.3, 11.0)
    out["infuse"] = await syringe.infuse(1.1, 7.0)
    await dispenser.prime_dispenser(5000.0)
    out["primed"] = await dispenser.dispenser_primed()
    await dispenser.dispense_plate(20.0, 384, columns=[1, 24])
    out["wells"] = dict(dispenser.sim_dispenser_wells_ul)
    await dispenser.purge_dispenser()
    out["tubing"], out["reagent"] = (
        list(dispenser.sim_dispenser_fill_ul),
        list(dispenser.sim_dispenser_reagent_used_ul),
    )
    await valve.set_valve_position("buffer")
    out["valve"] = await valve.valve_position()
    await robot.load_labware("1", "tiprack_96_300ul")
    await robot.load_labware("2", "plate_96_deepwell_2000ul")
    out["transfer"] = await robot.transfer("2", ["A1"], "2", ["B1", "B2"], 450.0, mix_after_count=1)
    out["moved"] = {well: round(ul, 6) for well, ul in robot.sim_pipette_well_change_ul["2"].items()}
    balance.sim_pan_load_g = 42.0
    out["stable"] = (await balance.read_weight())["is_stable"]
    return out


@pytest.mark.parametrize(
    "clock",
    [
        pytest.param(_ManualClock(factor=0.9), id="timers-fire-early"),
        pytest.param(_ManualClock(factor=1.5, extra=3.0), id="timers-fire-late"),
        pytest.param(_ManualClock(start=3.0e8), id="late-in-a-long-session"),
    ],
)
async def test_outcomes_do_not_depend_on_when_the_timers_fire(clock: _ManualClock) -> None:
    expected = await _a_day_at_the_bench(_ManualClock())
    assert expected["metered"] == {"pumped_volume_ml": 7.5}
    assert expected["timed"] == {"pumped_volume_ml": 4.5}
    assert expected["withdraw"] == {"syringe_contents_ml": 3.3}
    assert expected["infuse"] == {"syringe_contents_ml": 2.2}
    assert expected["primed"] is True and expected["tubing"] == [0.0]
    assert expected["reagent"] == [pytest.approx(32 * 20.0)]
    assert expected["valve"] == "buffer" and expected["stable"] is True
    assert expected["moved"] == {"A1": -900.0, "B1": 450.0, "B2": 450.0}
    assert await _a_day_at_the_bench(clock) == expected


async def test_time_scale_changes_the_speed_and_nothing_else() -> None:
    # On the devices' own clocks (real time, scaled).  Only lower bounds on time are asserted: a
    # busy machine makes a command return late, never early, and never changes what it did.
    async def run(time_scale: float) -> tuple[list[Any], float]:
        options = {"time_scale": time_scale, "seed": 5}
        pump, syringe = _Pump("pump", options=options), _Syringe("syringe", options=options)
        dispenser, valve = _Dispenser("dispenser", options=options), _Valve("valve", options=options)
        for device in (pump, syringe, dispenser, valve):
            await device.connect()
        started = pump.clock.now()
        results: list[Any] = [await pump.start_pumping(120.0, volume_ml=20.0)]  # 10 s
        assert pump.clock.now() - started >= 10.0
        started = syringe.clock.now()
        results.append(await syringe.withdraw(2.0, 24.0))  # 5 s
        assert syringe.clock.now() - started >= 5.0
        started = dispenser.clock.now()
        await dispenser.prime_dispenser(5000.0)  # 5 s
        assert dispenser.clock.now() - started >= 5.0
        results.append((await dispenser.dispenser_primed(), dispenser.sim_dispenser_reagent_used_ul[0]))
        started = valve.clock.now()
        await valve.set_valve_position("reagent_b")  # 0.55 s
        assert valve.clock.now() - started >= 0.55 - 1e-6
        results.append(await valve.valve_position())
        return results, pump.clock.now()

    slow, _ = await run(500.0)
    fast, _ = await run(20_000.0)
    assert (
        slow
        == fast
        == [{"pumped_volume_ml": 20.0}, {"syringe_contents_ml": 2.0}, (False, 5000.0), "reagent_b"]
    )


async def test_reading_does_not_change_what_happens() -> None:
    async def run(watch: bool) -> list[Any]:
        clock = _SteppedClock()
        pump, syringe = _Pump("pump", options={"seed": 1}), _Syringe("syringe", options={"seed": 1})
        dispenser = _Dispenser("dispenser", options={"seed": 1, "dispenser_channel_count": 1})
        for device in (pump, syringe, dispenser):
            _on_clock(device, clock)
            await device.connect()
        tasks = [
            asyncio.ensure_future(pump.start_pumping(33.0, volume_ml=11.0)),  # 20 s
            asyncio.ensure_future(syringe.withdraw(3.0, 7.0)),  # 25.7 s
            asyncio.ensure_future(dispenser.prime_dispenser(5500.0)),  # 5.5 s
        ]
        seen: list[Any] = []
        for _ in range(60):
            await clock.run(0.5)
            if watch:
                for _ in range(3):  # reading twice at one moment gives the same answer twice
                    seen.append(
                        (
                            await pump.pumped_volume_ml(),
                            await pump.pump_flow_rate_ml_min(),
                            await syringe.syringe_contents_ml(),
                            await dispenser.dispenser_primed(),
                        )
                    )
                assert seen[-1] == seen[-2] == seen[-3]
        if watch:  # read at 0.5 s, 1.0 s, ...: three readings each
            assert seen[8 * 3] == (pytest.approx(33.0 / 60 * 4.5), 33.0, pytest.approx(0.525), False)
            assert seen[10 * 3][3] is True  # at 5.5 s: primed since 5000 uL had gone through, at 5 s
        return [
            [await task for task in tasks],
            await pump.pumped_volume_ml(),
            syringe.sim_syringe_level_ml,
            dispenser.sim_dispenser_fill_ul,
            dispenser.sim_dispenser_reagent_used_ul,
        ]

    watched = await run(True)
    assert watched[0] == [{"pumped_volume_ml": 11.0}, {"syringe_contents_ml": 3.0}, None]
    assert watched == await run(False)
    assert watched[2:] == [3.0, [5000.0], [5500.0]]


# -- generic twins ---------------------------------------------------------------------

_ACME_SLOTS = ["A1", "A2", "B1", "B2"]
_ACME_LABWARE = ["acme_96_tiprack_1000ul", "acme_96_wellplate_2ml_deep", "acme_384_wellplate_50ul"]
_ACME_VALVE = ["bottle_to_syringe", "syringe_to_reactor", "syringe_to_waste"]


class _AcmeStation(LiquidHandling, SyringePumping, ValveSwitching, Device):
    """A made-up real pipetting station with a 50 ml wash syringe behind a three-way valve."""

    driver = "acme.station"
    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "load_labware": {"slot": {"allowed": _ACME_SLOTS}, "labware_type": {"allowed": _ACME_LABWARE}},
        "remove_labware": {"slot": {"allowed": _ACME_SLOTS}},
        "aspirate": {"volume_ul": {"max": 1000}},
        "dispense": {"volume_ul": {"max": 1000}},
        "transfer": {"volume_ul": {"max": 2000}},
        "withdraw": {"volume_ml": {"max": 50}, "flow_rate_ml_min": {"max": 300}},
        "infuse": {"volume_ml": {"max": 50}, "flow_rate_ml_min": {"max": 300}},
        "set_valve_position": {"position": {"allowed": _ACME_VALVE}},
    }
    unsupported_params: ClassVar[Mapping[str, list[str]]] = {"dispense": ["blow_out"]}

    async def stop(self) -> None:
        return None

    async def load_labware(self, slot: str, labware_type: str, labware_id: str | None = None) -> None:
        return None

    async def remove_labware(self, slot: str) -> None:
        return None

    async def pick_up_tips(self, slot: str, wells: list[str] | None = None) -> None:
        return None

    async def drop_tips(self, slot: str | None = None, wells: list[str] | None = None) -> None:
        return None

    async def aspirate(
        self,
        slot: str,
        wells: list[str],
        volume_ul: float,
        flow_rate_ul_s: float | None = None,
        height_from_bottom_mm: float | None = None,
    ) -> None:
        return None

    async def dispense(
        self,
        slot: str,
        wells: list[str],
        volume_ul: float,
        flow_rate_ul_s: float | None = None,
        height_from_bottom_mm: float | None = None,
        blow_out: bool = False,
    ) -> None:
        return None

    async def transfer(
        self,
        source_slot: str,
        source_wells: list[str],
        dest_slot: str,
        dest_wells: list[str],
        volume_ul: float,
        new_tip: str = "always",
        mix_after_count: int = 0,
    ) -> TransferResult:
        return TransferResult(transfer_count=0, tips_used_count=0)

    async def stop_pipetting(self) -> None:
        return None

    async def deck_slots(self) -> list[str]:
        return _ACME_SLOTS

    async def deck(self) -> list[DeckEntry]:
        return []

    async def tips_attached(self) -> bool:
        return False

    async def labware_types(self) -> list[str]:
        return _ACME_LABWARE

    async def withdraw(self, volume_ml: float, flow_rate_ml_min: float) -> SyringeResult:
        return SyringeResult(syringe_contents_ml=None)

    async def infuse(self, volume_ml: float, flow_rate_ml_min: float) -> SyringeResult:
        return SyringeResult(syringe_contents_ml=None)

    async def stop_syringe(self) -> None:
        return None

    async def syringe_volume_ml(self) -> float:
        return 50.0

    async def syringe_contents_ml(self) -> float | None:
        return None

    async def set_valve_position(self, position: str) -> None:
        return None

    async def valve_position(self) -> str | None:
        return None

    async def valve_positions(self) -> list[str]:
        return _ACME_VALVE


class _AcmeFiller(BulkDispensing, Pumping, Weighing, Device):
    """A made-up real deep-well filler: 16 lines, a 2 l/min transfer pump and a platform balance."""

    driver = "acme.filler"
    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "dispense_plate": {
            "volume_ul": {"min": 5, "max": 2500},
            "channel_index": {"max": 16},
            "plate_format": {"allowed": [24, 96, 384]},
        },
        "prime_dispenser": {"volume_ul": {"max": 50_000}, "channel_index": {"max": 16}},
        "purge_dispenser": {"channel_index": {"max": 16}},
        "start_pumping": {"flow_rate_ml_min": {"min": 1, "max": 2000}},
    }
    unsupported_params: ClassVar[Mapping[str, list[str]]] = {
        "dispense_plate": ["columns"],
        "start_pumping": ["direction"],
    }

    async def stop(self) -> None:
        return None

    async def dispense_plate(
        self, volume_ul: float, plate_format: int, columns: list[int] | None = None, channel_index: int = 1
    ) -> None:
        return None

    async def prime_dispenser(self, volume_ul: float, channel_index: int = 1) -> None:
        return None

    async def purge_dispenser(self, channel_index: int = 1) -> None:
        return None

    async def stop_dispensing(self) -> None:
        return None

    async def start_pumping(
        self,
        flow_rate_ml_min: float,
        direction: str = "forward",
        volume_ml: float | None = None,
        duration_s: float | None = None,
    ) -> PumpingResult:
        return PumpingResult(pumped_volume_ml=0.0)

    async def stop_pumping(self) -> None:
        return None

    async def pump_flow_rate_ml_min(self) -> float:
        return 0.0

    async def read_weight(self, stable_only: bool = True, timeout_s: float = 15.0) -> WeightReading:
        return WeightReading(weight_g=0.0, is_stable=True)

    async def tare(self) -> None:
        return None

    async def zero(self) -> None:
        return None

    async def weight_g(self) -> float:
        return 0.0


def _twin_of(driver: type[Device]) -> type[SimDevice]:
    """The generic twin of ``driver``, built from this group's mixins only."""
    registry = Registry(load_entry_points=False)
    for name in registry.names("simulators"):
        registry.unregister("simulators", name)
    for mixin in _MIXINS:
        registry.register("simulators", capability_spec(mixin.__mro__[1]).id, mixin)
    twin, missing = build_twin(driver, registry=registry)
    assert missing == []
    return twin


async def test_twin_of_a_pipetting_station_has_its_drivers_deck_labware_syringe_and_valve() -> None:
    twin_cls = _twin_of(_AcmeStation)
    twin, clock = await _make(twin_cls)
    assert await twin.read("deck_slots") == _ACME_SLOTS
    assert await twin.read("labware_types") == sorted(_ACME_LABWARE)
    assert await twin.read("valve_positions") == _ACME_VALVE
    assert await twin.read("syringe_volume_ml") == 50.0
    assert "pipette_channel_count" not in twin.properties  # the real driver does not offer it
    # Everything its interface accepts, the twin can do.
    await twin.invoke("load_labware", {"slot": "A1", "labware_type": "acme_96_tiprack_1000ul"})
    await twin.invoke("load_labware", {"slot": "B1", "labware_type": "acme_96_wellplate_2ml_deep"})
    await twin.invoke("load_labware", {"slot": "B2", "labware_type": "acme_384_wellplate_50ul"})
    moved = await twin.invoke(
        "transfer",
        {
            "source_slot": "B1",
            "source_wells": ["A1"],
            "dest_slot": "B1",
            "dest_wells": ["H12"],
            "volume_ul": 1500,
        },
    )
    assert moved == {"transfer_count": 1, "tips_used_count": 1}  # two strokes of 750 uL with a 1000 uL tip
    assert isinstance(twin, SimLiquidHandling)
    assert twin.sim_pipette_well_change_ul["B1"] == {
        "A1": pytest.approx(-1500.0),
        "H12": pytest.approx(1500.0),
    }
    # What the names say about the labware is believed: a 384-well plate of 50 uL wells.
    with pytest.raises(InvalidParametersError, match="holds at most 50 uL"):
        await twin.invoke(
            "transfer",
            {
                "source_slot": "B1",
                "source_wells": ["A1"],
                "dest_slot": "B2",
                "dest_wells": ["P24"],
                "volume_ul": 60,
            },
        )
    with pytest.raises(InvalidParametersError, match="cannot be used to pick up tips"):
        await twin.invoke("pick_up_tips", {"slot": "B1"})
    start = clock.t
    assert await twin.invoke("withdraw", {"volume_ml": 20, "flow_rate_ml_min": 200}) == {
        "syringe_contents_ml": 20.0
    }
    assert clock.t - start == pytest.approx(6.0, abs=0.01)
    with pytest.raises(InvalidParametersError, match="does not fit"):
        await twin.invoke("withdraw", {"volume_ml": 40, "flow_rate_ml_min": 200})
    await twin.invoke("set_valve_position", {"position": "syringe_to_waste"})
    assert await twin.read("valve_position") == "syringe_to_waste"
    # ... and what its interface refuses never reaches the model.
    with pytest.raises(InvalidParametersError):
        await twin.invoke("load_labware", {"slot": "1", "labware_type": "acme_96_tiprack_1000ul"})
    with pytest.raises(InvalidParametersError):
        await twin.invoke("set_valve_position", {"position": "waste"})

    report = await check_driver(
        twin_cls,
        exercise={
            "load_labware": {"slot": "A1", "labware_type": "acme_96_tiprack_1000ul"},
            "pick_up_tips": {"slot": "A1"},
            "drop_tips": {},
            "remove_labware": {"slot": "A1"},
            "withdraw": {"volume_ml": 20, "flow_rate_ml_min": 200},
            "infuse": {"volume_ml": 10, "flow_rate_ml_min": 200},
            "set_valve_position": {"position": "syringe_to_reactor"},
        },
    )
    assert report.ok, report.summary()
    assert report.not_exercised == ["aspirate", "dispense", "transfer"], report.summary()


async def test_twin_of_a_filler_has_its_drivers_lines_and_accepts_its_flow_rates() -> None:
    twin_cls = _twin_of(_AcmeFiller)
    twin, clock = await _make(twin_cls)
    assert isinstance(twin, SimBulkDispensing)
    assert len(twin.sim_dispenser_fill_ul) == 16
    assert "columns" not in twin.commands["dispense_plate"].params["properties"]
    await twin.invoke("prime_dispenser", {"volume_ul": 8000, "channel_index": 12})
    await twin.invoke("dispense_plate", {"volume_ul": 1000, "plate_format": 96, "channel_index": 12})
    assert len(twin.sim_dispenser_wells_ul) == 96 and set(twin.sim_dispenser_wells_ul.values()) == {1000.0}
    with pytest.raises(InterlockError, match="line 3 is not primed"):
        await twin.precheck("dispense_plate", {"volume_ul": 50, "plate_format": 96, "channel_index": 3})
    start = clock.t
    moved = await twin.invoke("start_pumping", {"flow_rate_ml_min": 1500, "duration_s": 2})
    assert moved == {"pumped_volume_ml": 50.0}
    assert clock.t - start == pytest.approx(2.0, abs=0.01)
    assert await twin.invoke("read_weight", {}) == {
        "weight_g": pytest.approx(0.0, abs=0.0005),
        "is_stable": True,
    }

    report = await check_driver(
        twin_cls,
        exercise={
            "prime_dispenser": {"volume_ul": 8000, "channel_index": 12},
            "dispense_plate": {"volume_ul": 1000, "plate_format": 96, "channel_index": 12},
            "purge_dispenser": {"channel_index": 12},
            "start_pumping": {"flow_rate_ml_min": 1500, "duration_s": 60},
            "tare": {},
            "zero": {},
        },
    )
    assert report.ok, report.summary()
    assert report.not_exercised == [], report.summary()


def test_labware_known_by_name_only_is_described_from_its_name() -> None:
    from labmux.sim.liquid_handling import _guess_labware

    def guess(name: str) -> tuple[int, float, bool]:
        labware = _guess_labware(name, 300.0)
        return labware.well_count, labware.capacity_ul, labware.tiprack

    assert guess("hamilton_96_tiprack_300uL_filter") == (96, 300.0, True)
    assert guess("opentrons_96_filtertiprack_20ul") == (96, 20.0, True)
    assert guess("cor_96_wellplate_360uL_Fb") == (96, 360.0, False)
    assert guess("nest_12_reservoir_15ml") == (12, 15_000.0, False)
    assert guess("biorad_384_wellplate_50ul") == (384, 50.0, False)
    assert guess("tuberack_24_1.5ml") == (24, 1500.0, False)
    # What the name does not say is assumed: 96 positions, the usual well, tips of the pipette's size.
    assert guess("mystery_plate") == (96, 360.0, False)
    assert guess("deep_384") == (384, 112.0, False)
    assert guess("tips") == (96, 300.0, True)
